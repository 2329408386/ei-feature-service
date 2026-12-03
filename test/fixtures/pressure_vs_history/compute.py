"""示例算子：封装函数和原生 GDE 接口混用。

本次执行主刻蚀步骤（210、212）的腔压均值，减去同腔室、同 recipe 最近 5 次执行的腔压均值。
- gde.run_info / gde.trace：eifeature 封装，返回 Run / Series，可以按步骤截取；
- gde.get_runs / gde.get_trace：原生 SDK 函数，直接转发给 GDE，返回 SDK 自己的结构（dict）。
"""

from datetime import timedelta

from eifeature import Skip, gde, ops

SIGNAL = "Chamber_Pressure_pv"
HISTORY = 5


def fetch(run_id):
    """只在这里取数。"""
    run = gde.run_info(run_id)  # 封装：腔室、recipe、步骤
    now = gde.trace(run_id, SIGNAL, unit="Torr").steps(210, 212)  # 封装：Series，按步骤截取

    # 原生：同腔室、同 recipe、本次开始前 1 天内的执行，返回 [{"run_id": ..., "end_at": ..., ...}]
    history = gde.get_runs(run.recipe, run.start_at - timedelta(days=1), run.start_at, chamber=run.chamber)
    prev = [h["run_id"] for h in history if h["run_id"] != run_id][-HISTORY:]
    if len(prev) < 3:
        raise Skip("LOW_HISTORY")  # 历史太少，基线不可信

    # 原生：整次执行的曲线 {"t": [...], "v": [...]}，SDK 不按步骤截取
    past = [gde.get_trace(rid, SIGNAL, unit="Torr") for rid in prev]
    return {"now": {"t": now.t, "v": now.v}, "past": past}


def compute(data):
    """纯计算：本次均值减去历史均值的平均。"""
    baseline = sum(ops.mean(p) for p in data["past"]) / len(data["past"])
    return ops.mean(data["now"]) - baseline
