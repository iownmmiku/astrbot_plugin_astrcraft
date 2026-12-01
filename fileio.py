"""小工具：原子写文本文件。不依赖 AstrBot，inbox 这类纯逻辑模块也能直接用。

原子写 = 先写同目录临时文件、刷盘，再用 os.replace 整体替换。替换是原子操作：
写到一半崩溃（或断电）时，原文件要么还是旧的完整内容，要么已经是新的完整内容，
不会留下半截 JSON——下次启动读不出来、把整份存档当成空的。
"""

from __future__ import annotations

import os
from pathlib import Path


def atomic_write_text(path: str | os.PathLike, text: str, *, encoding: str = "utf-8") -> None:
    """原子写入；失败时清掉临时文件并把异常抛给调用方（由调用方决定怎么记日志）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    try:
        with open(tmp, "w", encoding=encoding, newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        # **有意吞掉**：清理临时文件失败不影响结果，原始异常会继续抛出
        except OSError:
            pass
        raise
