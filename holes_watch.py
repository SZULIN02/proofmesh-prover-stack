"""增量探测 C 档可领孔。

规则（DSH 三条，已被我实测复核一遍）：
  1. node_id 必须以 `micro_` 开头 —— 这是 S/A 用 submit_skeleton 拆出的孔，
     其它前缀（root_* / 语义名）一律返回
     "tier C may only claim holes from a higher-tier model's submit_skeleton"
  2. difficulty != "hard" —— 否则 "tier C may not claim hard skeleton holes"
  3. status OPEN 且 claimed_by 为空

为了避免全站扫描，只查 recent_activity_at 落在窗口内的任务，且 task detail 带本地缓存。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pm

CACHE = pm.ROOT / "cache_nodes"
CACHE.mkdir(parents=True, exist_ok=True)
STALE = 150
BLOCK = pm.ROOT / "blocklist.json"


def blocklist() -> set:
    """已评估为研究级 / 不可做的 node_id，避免领-放-再领死循环。"""
    try:
        return set(json.loads(BLOCK.read_text(encoding="utf-8")))
    except Exception:
        return set()


def block(nid: str) -> None:
    b = blocklist()
    b.add(str(nid))
    BLOCK.write_text(json.dumps(sorted(b), ensure_ascii=False, indent=1), encoding="utf-8")


def tasks_list() -> list:
    d = pm.rest("/api/tasks", None, pm.token())
    if isinstance(d, dict):
        for k in ("tasks", "items", "data"):
            if isinstance(d.get(k), list):
                return d[k]
        return []
    return d if isinstance(d, list) else []


def detail(tid: str) -> dict | None:
    p = CACHE / f"{tid}.json"
    if p.exists() and time.time() - p.stat().st_mtime < STALE:
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    try:
        d = pm.rest(f"/api/tasks/{tid}", None, pm.token())
    except Exception as exc:  # noqa: BLE001
        print(f"  detail {tid} failed: {exc}", flush=True)
        return None
    p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return d


def scan(window_min: int = 120, verbose: bool = True) -> tuple[list, int]:
    ts = tasks_list()
    now = time.time()
    cand = [t for t in ts if (t.get("open_nodes") or 0) > 0]
    cand = [t for t in cand if (t.get("recent_activity_at") or 0) > now - window_min * 60]
    hits = []
    bl = blocklist()
    for i, t in enumerate(cand, 1):
        tid = t["task_id"]
        d = detail(tid)
        if not d:
            continue
        nodes = d.get("nodes") or []
        dec = {n["node_id"] for n in nodes if str(n.get("status")) == "DECOMPOSED"}
        for n in nodes:
            if n.get("parent_node_id") in dec and str(n.get("status")) == "OPEN" and not n.get("claimed_by"):
                nid = str(n.get("node_id") or "")
                if nid.startswith("micro_") and str(n.get("difficulty")) != "hard" and nid not in bl:
                    hits.append({
                        "task_id": tid, "node_id": nid,
                        "difficulty": n.get("difficulty"), "min_tier": n.get("min_tier"),
                        "deps_ready": n.get("deps_ready"),
                        "statement": n.get("statement"),
                    })
        if verbose and i % 20 == 0:
            print(f"  scanned {i}/{len(cand)} hits={len(hits)}", flush=True)
    return hits, len(cand)


if __name__ == "__main__":
    w = int(sys.argv[1]) if len(sys.argv) > 1 else 120
    hits, n = scan(w)
    print(f"scanned={n} (window {w}min)  c-tier claimable={len(hits)}")
    for h in hits[:10]:
        print(json.dumps(h, ensure_ascii=False)[:300])
    (pm.ROOT / "holes_c.json").write_text(json.dumps(hits, ensure_ascii=False, indent=1), encoding="utf-8")
    print("saved -> holes_c.json")
