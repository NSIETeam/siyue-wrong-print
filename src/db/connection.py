"""数据库连接与基础工具（阶段 02）"""
from __future__ import annotations

import os

import psycopg

DEFAULT_DSN_ENV = "SIYUE_PG_DSN"


def connect(dsn: str | None = None):
    """连接 PostgreSQL。优先级：显式 dsn > 环境变量 SIYUE_PG_DSN。"""
    dsn = dsn or os.environ.get(DEFAULT_DSN_ENV)
    if not dsn:
        raise RuntimeError(f"缺少数据库连接串：传 dsn 参数或设置 ${DEFAULT_DSN_ENV}")
    return psycopg.connect(dsn,connect_timeout=5)
