"""沙箱：真实子进程 + 假 GDE + 本地算子文件。"""

import pytest

from src.engine.sandbox import OperatorRef, Sandbox
from src.util import storage
from src.util.gde import GdeUnavailable

FETCH = "from eifeature import gde, Skip\n\ndef fetch(run_id):\n{fetch}\n\ndef compute(data):\n{compute}\n"


@pytest.fixture(scope="module")
def sandbox():
    sb = Sandbox(processes=2)
    yield sb
    sb.close()


@pytest.fixture
def package(tmp_path, monkeypatch):
    """把算子文件写到临时目录，返回 OperatorRef。"""
    store = storage.LocalStore(tmp_path / "store")
    monkeypatch.setattr(storage, "get_store", lambda: store)
    monkeypatch.setattr(storage, "PACKAGE_CACHE_DIR", tmp_path / "cache")

    def make(fid: str, spec: bytes, code: bytes, code_file: str = "calc_v1.py") -> OperatorRef:
        prefix = storage.operator_prefix(fid, "calc", 1)
        store.put(prefix + storage.SPEC_FILE, spec)
        store.put(prefix + code_file, code)
        return OperatorRef(fid, "calc", 1, storage.code_hash(spec, code), code_file)

    return make


async def run(sandbox, package, fetch: str, compute: str, run_id: str = "RUN-0338"):
    code = FETCH.format(fetch="    " + fetch, compute="    " + compute).encode()
    fid = f"t_{abs(hash(code)) % 10**8}"
    return await sandbox.run(package(fid, b"{}", code), run_id)


async def test_sample_operator(sandbox, package, sample):
    *_, code = sample
    r = await sandbox.run(package("gas_flow_diffmean", b"{}", code.encode(), "diffmean_v1.py"), "RUN-0338")
    assert r.reason is None and isinstance(r.value, float)
    assert set(r.data_summary) == {"actual", "setpoint"}


async def test_raw_gde_sample_operator(sandbox, package):
    """示例算子混用封装函数和原生 GDE 接口。"""
    from test.conftest import load_sample

    *_, code = load_sample("pressure_vs_history")
    r = await sandbox.run(package("pressure_vs_history", b"{}", code.encode(), "history_v1.py"), "RUN-0338")
    assert r.reason is None and isinstance(r.value, float)
    assert set(r.data_summary) == {"now"}  # past 是列表，不进摘要


async def test_raw_gde_call(sandbox, package):
    r = await run(sandbox, package, "return gde.get_trace(run_id, 'GasFlow_Ar')", "return len(data['v'])")
    assert r.reason is None and r.value > 0


@pytest.mark.parametrize(
    ("fetch", "compute", "run_id", "reason"),
    [
        ("return {}", "raise Skip('LOW_COVERAGE')", "RUN-0338", "LOW_COVERAGE"),
        ("return gde.trace(run_id, 'MISSING_X')", "return 1", "RUN-0338", "MISSING_SIGNAL"),
        ("return gde.run_info(run_id)", "return 1", "RUN-MISSING-1", "MISSING_DATA"),
        ("raise ValueError('boom')", "return 1", "RUN-0338", "FETCH_ERROR"),
        ("while True: pass", "return 1", "RUN-0338", "FETCH_TIMEOUT"),
        ("return {}", "return gde.run_info('RUN-0338')", "RUN-0338", "COMPUTE_ERROR"),  # compute 不能取数
        ("return {}", "return float('nan')", "RUN-0338", "COMPUTE_ERROR"),
        ("return {}", "raise Skip('bad reason')", "RUN-0338", "COMPUTE_ERROR"),
        ("return gde.subscribe('RCP-0432')", "return 1", "RUN-0338", "FETCH_ERROR"),  # 原生写操作不开放
        ("return gde.get_trace(run_id, 'MISSING_X')", "return 1", "RUN-0338", "MISSING_DATA"),  # 原生异常翻译
        ("return {}", "return gde.get_run('RUN-0338')", "RUN-0338", "COMPUTE_ERROR"),  # compute 不能调原生接口
    ],
)
async def test_reasons(sandbox, package, monkeypatch, fetch, compute, run_id, reason):
    monkeypatch.setattr("src.engine.sandbox.FETCH_TIMEOUT_S", 1)
    r = await run(sandbox, package, fetch, compute, run_id)
    assert r.value is None and r.reason == reason


async def test_hash_mismatch_is_rejected(sandbox, package, tmp_path):
    op = package("t_hash", b"{}", FETCH.format(fetch="    return {}", compute="    return 1").encode())
    with pytest.raises(RuntimeError, match="hash 不一致"):
        await sandbox.run(OperatorRef(op.feature_id, op.operator, op.version, "0" * 64, op.code_file), "RUN-0338")


async def test_gde_unavailable_is_raised(sandbox, package):
    with pytest.raises(GdeUnavailable):
        await run(sandbox, package, "from src.util.gde import GdeUnavailable; raise GdeUnavailable('x')", "return 1")
