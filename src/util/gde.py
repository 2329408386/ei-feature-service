#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) Sicarrier Technologies Co., Ltd. 2026. All rights reserved.
"""GDE 适配层：服务内部只依赖 GdeClient 协议。

- SdkGdeClient：对接真实 GDE SDK（函数名待数据底座确认，目前是 TODO）。
- FakeGdeClient：内存实现，数据按 run_id 确定性生成，供本地开发和测试使用。
所有方法都是同步的；在 async 代码里用 asyncio.to_thread 调用。
"""

import itertools
import random
import re
import threading
import zlib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from functools import cache
from typing import Literal, Protocol

from src.util.config import GdeConfig, settings
from src.util.timeutil import ZONE


class GdeError(Exception):
    pass


class GdeUnavailable(GdeError):
    """网络错误、5xx、超时：可以重试。"""


class GdeNotFound(GdeError):
    """run_id、信号、腔室不存在：重试没有意义。"""


@dataclass(frozen=True)
class Step:
    id: int
    start_s: float  # 相对执行开始的秒数
    end_s: float


@dataclass(frozen=True)
class Run:
    run_id: str
    tool: str
    chamber: str
    recipe: str
    lot: str | None
    wafer: str | None
    start_at: datetime
    end_at: datetime
    steps: list[Step] = field(default_factory=list)


SubStatus = Literal["running", "paused", "cancelled"]


ToolChamber = tuple[str, str]  # (机台, 腔室)


class GdeClient(Protocol):
    """GDE 客户端协议。元数据方法供绑定页面（经 /api/gde 转发）和绑定校验使用。"""

    @property
    def raw(self) -> object:
        """原生 SDK 客户端：算子经 eifeature.gde 直接调用它的只读函数（见 RAW_READONLY）。"""

    # ---- 元数据
    def list_fleets(self) -> list[str]:
        """全部 fleet。"""

    def fleet_chambers(self, fleet: str, start: datetime, end: datetime) -> list[ToolChamber]:
        """fleet 下在 [start, end) 内有执行的机台、腔室；fleet 不存在抛 GdeNotFound。"""

    def list_recipes(self) -> list[str]:
        """全部 recipe。"""

    def recipe_chambers(self, recipe: str) -> list[ToolChamber]:
        """跑过该 recipe 的全部机台、腔室；recipe 不存在抛 GdeNotFound。"""

    def chamber_recipes(self, chamber: str, start: datetime, end: datetime) -> list[str]:
        """腔室在 [start, end) 内跑过的 recipe；腔室不存在抛 GdeNotFound。"""

    # ---- 订阅（按 recipe：GDE 自动推送该 recipe 在所有机台 / 腔室上的执行，包括以后新增的腔室）
    def subscribe(self, recipe: str) -> str:
        """订阅一个 recipe，返回订阅 ID。"""

    def pause_subscription(self, sub_id: str) -> None:
        """暂停订阅。"""

    def resume_subscription(self, sub_id: str) -> None:
        """恢复订阅。"""

    def cancel_subscription(self, sub_id: str) -> None:
        """取消订阅。"""

    def subscription_status(self, sub_id: str) -> SubStatus:
        """查询订阅状态。"""

    # ---- 执行与数据
    def list_runs(self, recipe: str, start: datetime, end: datetime, chamber: str | None = None) -> list[Run]:
        """列出 recipe 在 [start, end) 内的执行（按结束时间升序）；指定 chamber 时只列该腔室的。"""

    def run_info(self, run_id: str) -> Run:
        """查询单次执行的元数据；不存在抛 GdeNotFound。"""

    def trace(
        self, run_id: str, signal: str, unit: str | None, timeout_s: float
    ) -> tuple[list[float], list[float]]:
        """取信号曲线 (t, v)，t 为相对执行开始的秒数且升序。"""


# 算子可以经 eifeature.gde 直接调用的原生 SDK 函数（只读）。订阅等写操作不在此列。
# 目前与 FakeSdk 对齐；接入真实 SDK 后改成它的只读函数名，FakeSdk 同步改名。
RAW_READONLY = frozenset({"get_run", "get_runs", "get_trace"})


def sdk_error(e: BaseException) -> GdeError | None:
    """把原生 SDK 抛出的异常翻译成 GdeUnavailable / GdeNotFound；不认识的返回 None（记为 FETCH_ERROR）。

    TODO: 接入 SDK 后按其异常类型补全：网络错误 / 5xx / 超时 -> GdeUnavailable，资源不存在 -> GdeNotFound。
    """
    if isinstance(e, GdeError):
        return e
    if isinstance(e, (ConnectionError, TimeoutError)):
        return GdeUnavailable(str(e))
    return None


# ====================================================================== 真实 SDK
class SdkGdeClient:
    """对接 GDE SDK。

    TODO: 数据底座确认 SDK 包名和函数后实现。约定：
      - 网络错误 / 5xx / 超时 统一转成 GdeUnavailable；
      - 资源不存在转成 GdeNotFound；
      - trace 返回 (t, v)，t 为相对执行开始的秒数且升序；
      - 在 __init__ 中创建原生客户端：self.sdk = gde_sdk.Client(**sdk_config)，raw 返回它。
    """

    def __init__(self, sdk_config: dict):
        self.sdk_config = sdk_config
        self.sdk = None  # 原生 SDK 客户端，接入后在此创建（见类说明）

    def __getattr__(self, name: str):
        raise NotImplementedError(f"TODO: GDE SDK 尚未接入，无法调用 {name}；本地开发请在 config.json 设置 gde.fake=true")

    @property
    def raw(self):
        """原生 SDK 客户端，供算子直接调用。"""
        if self.sdk is None:
            raise NotImplementedError("TODO: GDE SDK 尚未接入；本地开发请在 config.json 设置 gde.fake=true")
        return self.sdk


# ====================================================================== 内存实现
FAKE_TOOLS = {
    "ETCH-01": {"CH-A01": ["RCP-0432", "RCP-0433", "RCP-0500"], "CH-A02": ["RCP-0432", "RCP-0433"]},
    "ETCH-02": {"CH-B02": ["RCP-1107", "RCP-1108"]},
}
FAKE_FLEETS = {"FLEET-ETCH-A": ["ETCH-01"], "FLEET-ETCH-B": ["ETCH-02"]}
FAKE_STEPS = [Step(210, 0, 30), Step(212, 30, 60), Step(220, 60, 75)]
_RUN_ID = re.compile(r"^RUN-(CH-[A-Z0-9]+)-(\d{12})$")  # list_runs 生成的 run_id：RUN-{腔室}-{yyyymmddHHMM}


def _seed(*parts: str) -> int:
    return zlib.crc32("|".join(parts).encode())  # 跨进程稳定（不用内置 hash）


def _run_times(start: datetime, end: datetime):
    """[start, end) 内每个整点的 :15 和 :45。"""
    t = start.astimezone(ZONE).replace(minute=15, second=0, microsecond=0)
    while t < end:
        for minute in (15, 45):
            at = t.replace(minute=minute)
            if start <= at < end:
                yield at
        t += timedelta(hours=1)


class FakeGdeClient:
    """确定性的假 GDE：

    - run_id 为 RUN-{腔室}-{yyyymmddHHMM} 时按其解析；其他 run_id（如 RUN-0338）按哈希分配腔室和时间。
    - 以 RUN-MISSING 开头的 run_id 不存在；以 MISSING 开头的信号不存在。
    - 约 1/10 的执行数据稀疏（点数不足），用来产生 LOW_COVERAGE 之类的空值。
    - fail_next = n 时，接下来 n 次数据调用抛 GdeUnavailable（测试重试用）。
    """

    def __init__(self):
        self.chambers = {
            c: (t, rs)
            for t, cs in FAKE_TOOLS.items()
            for c, rs in cs.items()
        }
        self.subs: dict[str, dict] = {}
        self.fail_next = 0
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._raw = FakeSdk(self)

    @property
    def raw(self) -> "FakeSdk":
        """见 GdeClient.raw。"""
        return self._raw

    # ---- 元数据
    @staticmethod
    def list_fleets():
        """见 GdeClient.list_fleets。"""
        return sorted(FAKE_FLEETS)

    def fleet_chambers(self, fleet, start, end):
        """见 GdeClient.fleet_chambers。假数据不区分时间范围。"""
        if fleet not in FAKE_FLEETS:
            raise GdeNotFound(f"fleet {fleet} 不存在")
        return sorted((t, c) for c, (t, _) in self.chambers.items() if t in FAKE_FLEETS[fleet])

    def list_recipes(self):
        """见 GdeClient.list_recipes。"""
        return sorted({r for _, rs in self.chambers.values() for r in rs})

    def recipe_chambers(self, recipe):
        """见 GdeClient.recipe_chambers。"""
        out = sorted((t, c) for c, (t, rs) in self.chambers.items() if recipe in rs)
        if not out:
            raise GdeNotFound(f"recipe {recipe} 不存在")
        return out

    def chamber_recipes(self, chamber, start, end):
        """见 GdeClient.chamber_recipes。假数据不区分时间范围。"""
        if chamber not in self.chambers:
            raise GdeNotFound(f"腔室 {chamber} 不存在")
        return sorted(self.chambers[chamber][1])

    # ---- 订阅
    def subscribe(self, recipe):
        """见 GdeClient.subscribe。"""
        sub_id = f"gde-sub-{next(self._ids):04d}"
        self.subs[sub_id] = {"recipe": recipe, "status": "running"}
        return sub_id

    def pause_subscription(self, sub_id):
        """见 GdeClient.pause_subscription。"""
        self._sub(sub_id)["status"] = "paused"

    def resume_subscription(self, sub_id):
        """见 GdeClient.resume_subscription。"""
        self._sub(sub_id)["status"] = "running"

    def cancel_subscription(self, sub_id):
        """见 GdeClient.cancel_subscription。"""
        self._sub(sub_id)["status"] = "cancelled"

    def subscription_status(self, sub_id):
        """见 GdeClient.subscription_status。"""
        return self._sub(sub_id)["status"]

    # ---- 执行与数据
    def list_runs(self, recipe, start, end, chamber=None):
        """每个腔室每个整点的 :15 和 :45 各生成一次执行（不晚于当前时间），只保留属于该 recipe 的。"""
        self._maybe_fail()
        if chamber is not None and chamber not in self.chambers:
            raise GdeNotFound(f"腔室 {chamber} 不存在")
        names = [chamber] if chamber else sorted(c for c, (_, rs) in self.chambers.items() if recipe in rs)
        end = min(end, datetime.now(ZONE))  # 还没发生的执行不返回
        runs = [
            self._make_run(f"RUN-{c}-{at:%Y%m%d%H%M}", c, at)
            for c in names
            for at in _run_times(start, end)
        ]
        return sorted((r for r in runs if r.recipe == recipe), key=lambda r: (r.end_at, r.chamber))

    def run_info(self, run_id):
        """见 GdeClient.run_info。"""
        self._maybe_fail()
        if run_id.startswith("RUN-MISSING"):
            raise GdeNotFound(f"执行 {run_id} 不存在")
        m = _RUN_ID.match(run_id)
        if m:
            end_at = datetime.strptime(m.group(2), "%Y%m%d%H%M").replace(tzinfo=ZONE)
            return self._make_run(run_id, m.group(1), end_at)
        n = _seed(run_id)
        chamber = sorted(self.chambers)[n % len(self.chambers)]
        end_at = datetime(2026, 11, 24, 8, tzinfo=ZONE) + timedelta(minutes=n % 600)
        return self._make_run(run_id, chamber, end_at)

    def trace(self, run_id, signal, unit, timeout_s):
        """按 (run_id, signal) 生成确定性的线性 + 噪声曲线；稀疏执行的点数为 1/3。"""
        self.run_info(run_id)  # 不存在时抛 GdeNotFound
        if signal.startswith("MISSING"):
            raise GdeNotFound(f"信号 {signal} 不存在")
        rnd = random.Random(_seed(run_id, signal))
        sparse = _seed(run_id) % 10 == 0
        step = 3 if sparse else 1
        base, slope = rnd.uniform(50, 150), rnd.uniform(0.5, 1.0)
        t = [i / 10 for i in range(0, int(FAKE_STEPS[-1].end_s * 10) + 1, step)]
        v = [base + slope * x + rnd.gauss(0, 0.5) for x in t]
        return t, v

    # ---- 内部辅助
    def _maybe_fail(self) -> None:
        with self._lock:
            if self.fail_next > 0:
                self.fail_next -= 1
                raise GdeUnavailable("fake: 模拟 GDE 不可用")

    def _sub(self, sub_id) -> dict:
        # 假数据只在内存里，服务重启后丢失；库里留下的 gde-sub-* 视为仍在运行，避免调度页显示“未知”
        if sub_id not in self.subs:
            if not str(sub_id).startswith("gde-sub-"):
                raise GdeNotFound(f"订阅 {sub_id} 不存在")
            self.subs[sub_id] = {"recipe": None, "status": "running"}
        return self.subs[sub_id]

    def _make_run(self, run_id: str, chamber: str, end_at: datetime) -> Run:
        tool, recipes = self.chambers[chamber]
        n = _seed(run_id)
        return Run(
            run_id=run_id, tool=tool, chamber=chamber, recipe=recipes[n % len(recipes)],
            lot=f"L{n % 900 + 100}", wafer=f"W{n % 10000:04d}",
            start_at=end_at - timedelta(seconds=FAKE_STEPS[-1].end_s), end_at=end_at, steps=list(FAKE_STEPS),
        )


class FakeSdk:
    """模拟“原生 GDE SDK”的只读接口，供算子经 eifeature.gde 直接调用。

    故意使用与 GdeClient 不同的函数名和返回结构（dict，而不是 Run / Series），
    以便和真实 SDK 一样区分“原生接口”和 eifeature 的封装函数。数据来自 FakeGdeClient。
    """

    def __init__(self, client: "FakeGdeClient"):
        self._c = client

    def get_run(self, run_id: str) -> dict:
        """单次执行的元数据。"""
        return asdict(self._c.run_info(run_id))

    def get_runs(self, recipe: str, start: datetime, end: datetime, chamber: str | None = None) -> list[dict]:
        """recipe 在 [start, end) 内的执行，按结束时间升序。"""
        return [asdict(r) for r in self._c.list_runs(recipe, start, end, chamber)]

    def get_trace(self, run_id: str, signal: str, unit: str | None = None) -> dict:
        """整次执行的信号曲线 {"t": [...], "v": [...]}，不按步骤截取。"""
        t, v = self._c.trace(run_id, signal, unit, 30.0)
        return {"t": t, "v": v}


# ====================================================================== 获取客户端
def make_gde(cfg: GdeConfig) -> GdeClient:
    """按配置创建客户端：fake=true 用内存实现，否则用 SDK。"""
    return FakeGdeClient() if cfg.fake else SdkGdeClient(cfg.sdk)


@cache
def get_gde() -> GdeClient:
    """进程内单例。"""
    return make_gde(settings.gde)
