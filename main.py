#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) Sicarrier Technologies Co., Ltd. 2026. All rights reserved.
"""ei-feature-service 入口：uv run main.py

一个进程同时提供 HTTP 接口，并在后台运行实时计算、补算 / 重算和定时任务。
"""

import logging
from contextlib import asynccontextmanager
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from src import engine
from src.api import batches, bindings, features, gde, operators, schedules, values
from src.util import db, errors
from src.util.config import settings

LOG_FILE = Path("logs/ei-feature-service.log")  # 每天零点切分，保留 14 天
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def setup_logging() -> None:
    """日志同时输出到控制台和文件。只在主进程调用：沙箱子进程（spawn）会重新执行本文件顶层代码，不能也去写同一个文件。"""
    LOG_FILE.parent.mkdir(exist_ok=True)
    file_handler = TimedRotatingFileHandler(LOG_FILE, when="midnight", backupCount=14, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, handlers=[logging.StreamHandler(), file_handler])


@asynccontextmanager
async def lifespan(_: FastAPI):
    """启动时升级库结构并启动后台任务，退出时停止后台任务并关闭连接池。"""
    db.configure()
    await db.migrate()  # alembic upgrade head：库升级到最新版本
    tasks = engine.start()
    yield
    await engine.stop(tasks)
    await db.dispose()


app = FastAPI(title="ei-feature-service", lifespan=lifespan)
errors.install(app)
for module in (features, operators, bindings, gde, schedules, batches, values):
    app.include_router(module.router, prefix="/api")


@app.get("/healthz", include_in_schema=False)
async def healthz() -> dict:
    """健康检查。"""
    return {"ok": True}


if __name__ == "__main__":
    setup_logging()
    # log_config=None：uvicorn 不再单独配置日志，启动和访问日志也进入上面的文件
    uvicorn.run(app, host=settings.server.host, port=settings.server.port, log_config=None)
