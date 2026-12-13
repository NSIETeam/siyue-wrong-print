"""Stable local file mutex + atomic JSON publication. No network or DB."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import threading

_mutexes = {}
_mutex_guard = threading.Lock()
_held = threading.local()


@contextmanager
def file_lock(path):
    key = str(Path(path).resolve())
    with _mutex_guard:
        mutex = _mutexes.setdefault(key, threading.RLock())
    with mutex:
        held = getattr(_held, 'paths', set())
        if key in held:
            yield
            return
        lock = Path(key + '.lock'); lock.parent.mkdir(parents=True, exist_ok=True)
        stream = lock.open('a+b')
        if os.name == 'nt':
            import msvcrt
            if stream.seek(0,2) == 0:stream.write(b'\0');stream.flush()
            stream.seek(0);msvcrt.locking(stream.fileno(),msvcrt.LK_LOCK,1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(),fcntl.LOCK_EX)
        _held.paths = held | {key}
        try:yield
        finally:
            _held.paths = held
            if os.name == 'nt':
                stream.seek(0);msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
            else:fcntl.flock(stream.fileno(),fcntl.LOCK_UN)
            stream.close()  # Stable lock file remains; no unlink handoff race.


def atomic_json(path, data):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    descriptor,name=tempfile.mkstemp(prefix='.'+path.name+'-',suffix='.tmp',dir=path.parent)
    try:
        with os.fdopen(descriptor,'w') as stream:
            json.dump(data,stream,ensure_ascii=False,indent=2,allow_nan=False)
            stream.flush();os.fsync(stream.fileno())
        os.replace(name,path)
    finally:
        if Path(name).exists():Path(name).unlink()


def update_json(path, mutate, default=None):
    path=Path(path)
    with file_lock(path):
        data=json.loads(path.read_text()) if path.exists() else ({} if default is None else default)
        if not isinstance(data,dict):raise ValueError('状态清单必须是对象，未覆盖原文件')
        result=mutate(data)
        atomic_json(path,data)
        return result
