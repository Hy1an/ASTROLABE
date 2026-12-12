#!/usr/bin/env python3
"""ops/lib/lock.py —— 单实例 flock（2026-11-24 P1 收敛）。

此前 autoapply / farm_worker / hermes_wake / opbus 各写一套。语义：拿不到锁
立即返回 False（不阻塞、不排队），由调用方决定是「跳过本轮」还是「告警」。
"""
from __future__ import annotations

import contextlib
import fcntl
import os


@contextlib.contextmanager
def single_instance(path: str):
    """with single_instance("/srv/ft-dryrun/opbus/.lock") as ok: ...

    yield True 表示拿到锁；False 表示已有实例在跑（此时不要执行副作用）。
    """
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fh = open(path, "a+")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            acquired = False
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        fh.close()
