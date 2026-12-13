#!/usr/bin/env python3
"""Explicit archive/restore operator; API startup never calls this script.

Requires an owner-only reviewed scope JSON and exact PostgreSQL identity.
Read-only --inspect produces a checkpoint; writing needs --apply + its digest.
Credentials come only from the existing protected environment, never argv.
"""
import argparse
import json
import os
from pathlib import Path
import stat
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--scope-file',type=Path,required=True)
    p.add_argument('--expected-database',required=True)
    p.add_argument('--expected-system-id',required=True)
    mode=p.add_mutually_exclusive_group()
    mode.add_argument('--inspect',action='store_true')
    mode.add_argument('--apply',action='store_true')
    p.add_argument('--restore',action='store_true')
    p.add_argument('--expected-digest')
    p.add_argument('--actor-id',type=int)
    p.add_argument('--reason',default='历史旧资料归档隐藏')
    a=p.parse_args()
    info=a.scope_file.lstat()
    if (not stat.S_ISREG(info.st_mode) or a.scope_file.is_symlink() or info.st_mode&0o077
        or hasattr(os,'getuid') and info.st_uid!=os.getuid() or info.st_size>65536):
        raise ValueError('Scope must be a protected owner-only regular file')
    objects=json.loads(a.scope_file.read_text())
    from src.db.connection import connect
    from src.db.history_archive import inspect,apply
    with connect() as conn:
        conn.execute("SET statement_timeout='10000ms'")
        conn.execute("SET lock_timeout='3000ms'")
        conn.commit()
        actual=conn.execute('SELECT current_database(),system_identifier::text FROM pg_control_system()').fetchone()
        if actual!=(a.expected_database,a.expected_system_id):raise ValueError('Database identity mismatch')
        if not a.apply:
            conn.rollback();conn.execute('SET TRANSACTION READ ONLY')
            result=inspect(conn,objects);conn.rollback()
        else:
            if not a.expected_digest or not a.actor_id:raise ValueError('An administrator and reviewed digest are required')
            result=apply(conn,objects,a.expected_digest,a.actor_id,a.reason,restore=a.restore)
    print(json.dumps(result,ensure_ascii=False,indent=2,default=str))


if __name__=='__main__':
    try:main()
    except Exception:
        raise SystemExit('Archive operation not confirmed; no paths, credentials or business contents displayed. Retain the checkpoint and inspect the exact scope.')
