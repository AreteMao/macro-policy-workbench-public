"""连库：只读账号（查询、导出、复核用）。写库的命令各自用默认连接，由用户运行。"""

from __future__ import annotations

import os

import psycopg


def reader() -> psycopg.Connection:
    """只读连接：账号只有 SELECT 权限，会话再设成只读、语句超时 60 秒。"""
    return psycopg.connect(dbname=os.environ.get("POLICY_DB", "policydb"), user=os.environ.get("POLICY_DB_USER", "policy_reader"),
                           autocommit=True, options="-c default_transaction_read_only=on -c statement_timeout=60s")
