# -*- coding: utf-8 -*-
"""跨进程单飞行锁：靠操作系统持锁，不靠猜锁文件里的内容是否完整。

旧的 `os.open(O_CREAT|O_EXCL)` 先建空文件再写 pid，第二个进程在空窗里会
把仍在运行的锁当失效抢走；靠 mtime/PID 猜死锁也会误伤长任务。这里改为
锁住文件的一个字节：进程活着就持有，崩溃/被杀由操作系统释放，文件内容只
用于诊断，不参与判活。
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_LOCAL_GUARD = threading.Lock()
_LOCAL: dict[str, threading.Lock] = {}


def _lock_dir() -> Path:
    try:
        from agentmemhub import logs
        d = logs.log_dir() / "run_locks"
    except Exception:                         # noqa: BLE001
        d = Path("logs") / "run_locks"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _lock_path(key: str) -> Path:
    name = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24] + ".lock"
    return _lock_dir() / name


def wiki_key(l1: Path | str, l2: Path | str) -> str:
    return "wiki:" + str(Path(l1).resolve()) + "|" + str(Path(l2).resolve())


@contextmanager
def exclusive_path(path: Path):
    """对指定锁文件取得 OS 互斥；打不开目录/文件时保守 yield False。"""
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        yield False
        return
    with _LOCAL_GUARD:
        local = _LOCAL.setdefault(str(p), threading.Lock())
    if not local.acquire(blocking=False):
        yield False
        return
    fd = None
    got = False
    try:
        try:
            fd = os.open(str(p), os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            # 路径是不可写文件/已被目录占位等权限错误：与 mkdir 失败同口径，
            # 保守 yield False，不能把调用方的写入流程直接炸掉。
            yield False
            return
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                # 先确保有一个字节可锁；文件内容不参与判活。
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0\n")
                    os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            got = True
        except OSError:
            got = False
        if got:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                os.ftruncate(fd, 0)
                os.write(fd, ("%d %.3f\n" % (os.getpid(), time.time())).encode("ascii"))
                os.fsync(fd)
            except OSError:
                pass
        yield got
    finally:
        if fd is not None:
            if got:
                try:
                    if os.name == "nt":
                        import msvcrt
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
        local.release()


@contextmanager
def exclusive(key: str):
    """非阻塞取得互斥；yield False 表示已有别的进程/线程持锁。"""
    with exclusive_path(_lock_path(key)) as got:
        yield got
