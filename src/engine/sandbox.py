#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) Sicarrier Technologies Co., Ltd. 2026. All rights reserved.
"""沙箱：在独立子进程里执行算子代码的 fetch(run_id) 和 compute(data)。

- 每个阶段用 SIGALRM 计时，超时记 FETCH_TIMEOUT / COMPUTE_ERROR；
- 子进程卡死时由 pebble 的总超时强制杀掉；
- 异常一律转成原因码，只有 GDE 不可用会抛给调用方（由调用方决定重试）。
"""

import asyncio
import importlib.util
import math
import multiprocessing
import signal
import sys
import time
import traceback
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache

from pebble import ProcessExpired, ProcessPool

from src.util.config import COMPUTE_TIMEOUT_S, FETCH_TIMEOUT_S, SANDBOX_PROCESSES, settings
from src.util.gde import GdeNotFound, GdeUnavailable, make_gde, sdk_error
from src.util.storage import local_operator

DETAIL_MAX = 1024  # reason_detail 最长 1 KB


@dataclass(frozen=True)
class OperatorRef:
    """执行一个算子版本需要的信息。"""

    feature_id: str
    operator: str
    version: int
    code_hash: str
    code_file: str

    @property
    def ref(self) -> str:
        """形如 feature_id/operator@version。"""
        return f"{self.feature_id}/{self.operator}@{self.version}"

    @classmethod
    def of(cls, row) -> "OperatorRef":
        """由 ORM 的 Operator 行构造。"""
        return cls(row.feature_id, row.name, row.version, row.code_hash, row.code_file)


@dataclass
class RunResult:
    value: float | None = None
    reason: str | None = None
    reason_detail: str | None = None
    data_summary: dict = field(default_factory=dict)
    fetch_ms: int = 0
    compute_ms: int = 0


# ====================================================================== 子进程内
class _Timeout(Exception):
    pass


@contextmanager
def _alarm(seconds: float):
    def _raise(*_):
        raise _Timeout()

    old = signal.signal(signal.SIGALRM, _raise)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


@cache
def _child_gde(gde_json: str):
    from src.util.config import GdeConfig

    return make_gde(GdeConfig.model_validate_json(gde_json))


_modules: dict[str, object] = {}


def _load(code_path: str, key: str):
    """按 (算子, 版本, hash) 加载一次代码文件并缓存。"""
    if key not in _modules:
        import src.eifeature

        sys.modules.setdefault("eifeature", src.eifeature)  # 算子代码写的是 from eifeature import ...
        spec = importlib.util.spec_from_file_location(key, code_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _modules[key] = module
    return _modules[key]


def _detail(e: BaseException) -> str:
    return "".join(traceback.format_exception_only(e)).strip()[:DETAIL_MAX]


def _summary(data) -> dict:
    """data 中形如 {"t": [...], "v": [...]}（或 Series）的顶层键：点数和时间范围。"""
    out = {}
    for k, x in (data.items() if isinstance(data, dict) else []):
        t = x.get("t") if isinstance(x, dict) else getattr(x, "t", None)
        if isinstance(t, list):
            out[k] = {"points": len(t), "t_min": min(t, default=None), "t_max": max(t, default=None)}
    return out


def _skip(r: RunResult, e, fallback: str) -> None:
    """记录 Skip 的原因码；原因码不合规时当作错误处理（记为 fallback）。"""
    from src.eifeature import REASON

    r.reason = e.reason if REASON.match(str(e.reason)) else fallback
    r.reason_detail = None if r.reason == e.reason else f"非法原因码：{e.reason!r}"


def _fetch(r: RunResult, module, run_id: str, gde_json: str, seconds: float):
    """fetch 阶段：可以调用 gde 取数。返回取到的数据；失败时写 r.reason，GDE 不可用时抛 GdeUnavailable。"""
    from src.eifeature import Skip
    from src.eifeature import gde as eif_gde

    t0 = time.perf_counter()
    eif_gde.bind(_child_gde(gde_json), seconds)
    try:
        with _alarm(seconds):
            return module.fetch(run_id)
    except Skip as e:
        _skip(r, e, "FETCH_ERROR")
    except _Timeout:
        r.reason = "FETCH_TIMEOUT"
    except GdeNotFound as e:
        r.reason, r.reason_detail = "MISSING_DATA", _detail(e)
    except GdeUnavailable:
        raise
    except Exception as e:  # 算子直接调用原生 SDK 时抛的是 SDK 自己的异常，先翻译
        err = sdk_error(e)
        if isinstance(err, GdeUnavailable):
            raise err from e
        r.reason = "MISSING_DATA" if isinstance(err, GdeNotFound) else "FETCH_ERROR"
        r.reason_detail = _detail(e)
    finally:
        eif_gde.bind(None)
        r.fetch_ms = int((time.perf_counter() - t0) * 1000)
    return None


def _compute(r: RunResult, module, data, seconds: float) -> None:
    """compute 阶段：纯计算，调用 gde 会报错。结果写入 r.value，失败时写 r.reason。"""
    from src.eifeature import Skip

    t0 = time.perf_counter()
    try:
        with _alarm(seconds):
            value = module.compute(data)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            r.reason, r.reason_detail = "COMPUTE_ERROR", f"compute 返回了非有限数值：{value!r}"[:DETAIL_MAX]
        else:
            r.value = float(value)
    except Skip as e:
        _skip(r, e, "COMPUTE_ERROR")
    except _Timeout:
        r.reason, r.reason_detail = "COMPUTE_ERROR", f"compute 超过 {seconds} 秒"
    except Exception as e:
        r.reason, r.reason_detail = "COMPUTE_ERROR", _detail(e)
    r.compute_ms = int((time.perf_counter() - t0) * 1000)


def _execute(code_path: str, key: str, run_id: str, gde_json: str, timeouts: tuple[float, float]) -> dict:
    """子进程入口：返回 RunResult 的字段；GDE 不可用时返回 {"unavailable": 说明}。timeouts 为 (fetch 秒, compute 秒)。"""
    fetch_s, compute_s = timeouts
    r = RunResult()
    try:
        module = _load(code_path, key)
    except Exception as e:  # 模块顶层出错，如 import 的 SDK 未安装
        r.reason, r.reason_detail = "FETCH_ERROR", _detail(e)
        return r.__dict__
    try:
        data = _fetch(r, module, run_id, gde_json, fetch_s)
    except GdeUnavailable as e:
        return {"unavailable": str(e)}
    if r.reason:
        return r.__dict__
    r.data_summary = _summary(data)
    _compute(r, module, data, compute_s)
    return r.__dict__


# ====================================================================== 主进程
class Sandbox:
    def __init__(self, processes: int = SANDBOX_PROCESSES):
        # spawn：子进程不继承主进程的事件循环、连接池和线程
        self.pool = ProcessPool(max_workers=processes, max_tasks=500, context=multiprocessing.get_context("spawn"))
        self.gde_json = settings.gde.model_dump_json()

    async def run(self, op: OperatorRef, run_id: str) -> RunResult:
        """执行一次 fetch + compute。GDE 不可用时抛 GdeUnavailable，其他问题都体现在 reason 上。"""
        path = await asyncio.to_thread(
            local_operator, op.feature_id, op.operator, op.version, op.code_file, op.code_hash)
        key = f"eif_op_{op.feature_id}_{op.operator}_v{op.version}_{op.code_hash[:12]}"
        future = self.pool.schedule(
            _execute,
            args=(str(path), key, run_id, self.gde_json, (FETCH_TIMEOUT_S, COMPUTE_TIMEOUT_S)),
            timeout=FETCH_TIMEOUT_S + COMPUTE_TIMEOUT_S + 10,
        )
        try:
            out = await asyncio.wrap_future(future)
        except FutureTimeout:
            return RunResult(reason="COMPUTE_ERROR", reason_detail="沙箱总超时，子进程已被终止")
        except ProcessExpired as e:
            return RunResult(reason="COMPUTE_ERROR", reason_detail=f"沙箱子进程异常退出：{e}"[:DETAIL_MAX])
        if "unavailable" in out:
            raise GdeUnavailable(out["unavailable"])
        return RunResult(**out)

    def close(self) -> None:
        """停止进程池并等待子进程退出。"""
        self.pool.stop()
        self.pool.join(timeout=5)


_sandbox: Sandbox | None = None


def get_sandbox() -> Sandbox:
    """进程内单例，首次使用时创建进程池。"""
    global _sandbox
    if _sandbox is None:
        _sandbox = Sandbox()
    return _sandbox


def close_sandbox() -> None:
    """关闭单例进程池（服务退出时调用）。"""
    global _sandbox
    if _sandbox is not None:
        _sandbox.close()
        _sandbox = None
