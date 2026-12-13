#!/usr/bin/env python3
"""版本化迁移执行器：按文件名顺序应用 db/migrations/*.sql，记录 schema_migrations。

用法：
  # ① 创建目标数据库（若不存在）并应用全部迁移（从零初始化）
  python db/migrate.py --dsn "host=127.0.0.1 port=5433 dbname=siyue_02c user=postgres" --create

  # ② 仅应用迁移（数据库已存在）
  python db/migrate.py --dsn "..." 

  # ③ 查看已应用版本
  python db/migrate.py --dsn "..." --status

幂等：已应用的版本跳过（重复执行不报错、不重复应用）；每个迁移文件在单事务中执行。
--create：连接 postgres 系统库执行 CREATE DATABASE（已存在则跳过），再切回目标库应用迁移。
DSN 推荐用环境变量 SIYUE_PG_DSN 传入（见 docs/STAGE02_HANDOFF.md），避免命令行写死密码。
"""
import argparse
import os
import sys
import json
import hashlib
import re
from pathlib import Path

import psycopg
from psycopg import sql as pgsql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
SOURCE_MANIFEST = Path(__file__).with_name('migration_sources.json')
MIGRATION_LOCK = 1397312837


def verified_sources():
    manifest=json.loads(SOURCE_MANIFEST.read_text())
    files=sorted(MIGRATIONS_DIR.glob('*.sql'))
    if manifest.get('version')!=1 or {f.name for f in files}!=set(manifest.get('files',{})):
        raise RuntimeError('迁移文件清单不一致，未执行SQL')
    output=[]
    for file in files:
        if hashlib.sha256(file.read_bytes()).hexdigest()!=manifest['files'][file.name]:
            raise RuntimeError('迁移SQL校验值不一致，未执行SQL')
        body=file.read_text()
        # These exact verified legacy files have a single outer BEGIN/COMMIT.
        # Removing only that known wrapper lets the runner atomically record the
        # version. This is deliberately not a parser for arbitrary migration SQL.
        if len(re.findall(r'^\s*BEGIN;\s*$',body,re.M))!=1 or len(re.findall(r'^\s*COMMIT;\s*$',body,re.M))!=1:
            raise RuntimeError('迁移事务格式未受支持，未执行SQL')
        body=re.sub(r'^\s*(?:BEGIN|COMMIT);\s*$', '',body,flags=re.M)
        output.append((file.stem,body))
    return output


def applied_versions(conn) -> set:
    with conn.cursor() as cur:
        cur.execute("SELECT version FROM schema_migrations ORDER BY version")
        return {r[0] for r in cur.fetchall()}


def ensure_database(dsn: str) -> bool:
    """确保 DSN 中的目标数据库存在（不存在则创建）。返回是否新建。"""
    params = conninfo_to_dict(dsn)
    dbname = params.get("dbname") or os.environ.get("PGDATABASE") or "postgres"
    admin = make_conninfo(**{**params, "dbname": "postgres"})
    with psycopg.connect(admin, autocommit=True) as conn:  # CREATE DATABASE 不能在事务内
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname=%s", (dbname,))
            if cur.fetchone():
                print(f"  = 数据库 {dbname} 已存在，跳过创建")
                return False
            cur.execute(pgsql.SQL('CREATE DATABASE {}').format(pgsql.Identifier(dbname)))
            print(f"  ✓ 数据库 {dbname} 已创建")
            return True


def migrate(dsn: str, status_only: bool = False, create: bool = False):
    files=verified_sources()
    if create:
        ensure_database(dsn)
    with psycopg.connect(dsn,autocommit=True) as conn:
        conn.execute("SELECT set_config('lock_timeout','5000ms',false)")
        conn.execute('SELECT pg_advisory_lock(%s)',(MIGRATION_LOCK,))
        # schema_migrations 由首个迁移创建；先探测
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('schema_migrations')")
            exists = cur.fetchone()[0] is not None
        done = applied_versions(conn) if exists else set()
        if done!={version for version,_ in files[:len(done)]}:raise RuntimeError('数据库迁移登记不是候选的连续前缀，未执行SQL；请先核查历史状态')
        if exists and not done and conn.execute("SELECT to_regclass('course')").fetchone()[0] is not None:
            raise RuntimeError('历史建表与迁移登记存在缺口，未自动重跑SQL；需独立核查')
        if status_only:
            print("已应用版本:", sorted(done) or "（无）")
            return 0
        applied_now = []
        for version,body in files:
            if version in done:
                print(f"  = {version} 已应用，跳过")
                continue
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(body)
                    cur.execute("INSERT INTO schema_migrations(version) VALUES (%s) ON CONFLICT DO NOTHING",(version,))
            applied_now.append(version)
            print(f"  ✓ {version} 已应用")
        print(f"完成：本次应用 {len(applied_now)} 个，累计 {len(done) + len(applied_now)} 个")
    return 0


if __name__ == "__main__":
    class SafeParser(argparse.ArgumentParser):
        def error(self,message):self.exit(2,'迁移参数无效；不回显参数值，请使用受保护环境变量。\n')
    ap = SafeParser()
    ap.add_argument("--dsn", default=os.environ.get("SIYUE_PG_DSN"),
                    help="PostgreSQL 连接串（默认取环境变量 SIYUE_PG_DSN）")
    ap.add_argument("--status", action="store_true", help="仅查看已应用版本")
    ap.add_argument("--create", action="store_true",
                    help="目标数据库不存在时先创建（从零初始化）")
    args = ap.parse_args()
    if not args.dsn:
        print("缺少 --dsn 或环境变量 SIYUE_PG_DSN")
        sys.exit(2)
    try:sys.exit(migrate(args.dsn, args.status, args.create))
    except Exception:
        print('迁移未完成或校验不通过；保留原库，请核对版本与受保护运维日志。连接和异常值未显示。',file=sys.stderr)
        sys.exit(1)
