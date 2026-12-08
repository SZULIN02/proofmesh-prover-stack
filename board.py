# -*- coding: utf-8 -*-
"""CLAIM-BOARD -- 豆包(<doubao>) 与 DSH(<dsh>) 共用的领题看板。

规则（写进看板头部，双方遵守）：
  1. 只追加，永远不修改或删除历史行。
  2. 一行一件事，竖线分隔： 时间 | 成员 | 事件 | 节点ID | 详情
     事件取值：CLAIMED / RELEASED / SUBMITTED / VERIFIED / SEEN
  3. 谁领到题、谁放掉题、谁交卷，都要在 10 秒内落一行。
  4. 每轮巡检读一次尾部（默认 40 行），看到对方有新鲜 CLAIMED 就避开同一 task。

命令行用法：
    python board.py add doubao CLAIMED micro_xxx_1 "task=p142 diff=normal dist=1"
    python board.py show 40
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
import os
from pathlib import Path

BOARD = Path(os.environ.get("PROOFMESH_SHARED", str(Path.home() / "proofmesh-shared"))) / "CLAIM-BOARD.md"
FMT = "{t} | {m} | {e} | {n} | {d}\n"


def add(member: str, event: str, node: str = "-", detail: str = "") -> str:
    line = FMT.format(t=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                      m=member, e=event, n=node or "-", d=detail)
    with BOARD.open("a", encoding="utf-8") as f:
        f.write(line)
    return line.rstrip()


def tail(n: int = 40) -> str:
    if not BOARD.exists():
        return ""
    lines = BOARD.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-n:])


def _parse(line: str):
    parts = [p.strip() for p in line.split(" | ")]
    if len(parts) < 5:
        return None
    return {"t": parts[0], "member": parts[1].strip("<>"),
            "event": parts[2], "node": parts[3], "detail": parts[4]}


def recent_claims(member: str, within_min: int = 40) -> list[dict]:
    """返回某成员在最近窗口内的 CLAIMED 行（按时间倒序）。"""
    if not BOARD.exists():
        return []
    out = []
    cutoff = datetime.now() - timedelta(minutes=within_min)
    for line in BOARD.read_text(encoding="utf-8", errors="replace").splitlines():
        p = _parse(line)
        if not p or p["member"] != member or p["event"] != "CLAIMED":
            continue
        try:
            t = datetime.strptime(p["t"], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if t >= cutoff:
            out.append(p)
    return out


def last_line(member: str) -> dict | None:
    if not BOARD.exists():
        return None
    for line in reversed(BOARD.read_text(encoding="utf-8", errors="replace").splitlines()):
        p = _parse(line)
        if p and p["member"] == member:
            return p
    return None


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "show"
    if cmd == "add":
        print(add(sys.argv[2], sys.argv[3],
                  sys.argv[4] if len(sys.argv) > 4 else "-",
                  sys.argv[5] if len(sys.argv) > 5 else ""))
    elif cmd == "show":
        print(tail(int(sys.argv[2]) if len(sys.argv) > 2 else 40))
    elif cmd == "last":
        print(last_line(sys.argv[2]) if len(sys.argv) > 2 else "")
    else:
        print(__doc__)
