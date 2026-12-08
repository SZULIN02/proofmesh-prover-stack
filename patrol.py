"""patrol.py -- periodically claims a ProofMesh node for the doubao account.

3-5 minute random interval. Skips when a lease is already active.

On success writes claims/<node_id>.json with statement / template / imports / epoch.
Doubao then reads that file, writes proofs/<node_id>.lean, and submit.py takes over.

Stop: create STOP in PROOFMESH_ROOT
"""
from __future__ import annotations

import json
import random
import re
import sys
import time
import uuid
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import pm  # noqa: E402
import board as _board  # noqa: E402
import holes_watch as _hw  # noqa: E402

ROOT = Path(__file__).parent
STOP = ROOT / "STOP"
SCAN_STAMP = ROOT / "scan_stamp.txt"
DSH_LIVE = Path(os.environ.get("PROOFMESH_SHARED", str(Path.home() / "proofmesh-shared"))) / "dsh-live.md"
DSH_SEEN = ROOT / "dsh_seen.txt"
SCAN_GAP = 900   # 扫题库最少间隔 15 分钟：不按固定节拍反复刷


WATCHED = ROOT / "watched.json"
_TAG = re.compile(r"<PM_UNTRUSTED_[0-9a-f]+>\s*(.*?)\s*</PM_UNTRUSTED_[0-9a-f]+>", re.S)


def _clean(value):
    """剥掉服务端给 peer 数据套的 <PM_UNTRUSTED_x> 标签，只取正文。"""
    if not isinstance(value, str):
        return value
    m = _TAG.search(value)
    return (m.group(1) if m else value).strip()


def task_nodes(tid):
    if not tid:
        return []
    try:
        d = pm.rest("/api/tasks/" + str(tid), None, pm.token())
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(d, dict):
        return []
    return d.get("nodes") or []


def elite_dropped(tid, nid):
    """被多家成员反复报失败的孔，理论突破前不碰。

    判据取保守口径：同一 node 上失败记录 >= 4 条，或 >= 3 个不同成员
    报过失败（member_key 去重）。返回 (True, 说明) 或 (False, "")。
    """
    node = next((n for n in task_nodes(tid) if n.get("node_id") == nid), None)
    if not node:
        return False, ""
    cache = node.get("negative_cache") or []
    members = {_clean(c.get("member_key")) for c in cache if _clean(c.get("member_key"))}
    n = len(cache)
    if n >= 4 or len(members) >= 3:
        return True, f"fails={n} members={len(members)}"
    return False, ""


def watch() -> None:
    """盯 watched.json 里的节点，状态一变就落日志和看板。"""
    if not WATCHED.exists():
        return
    try:
        items = json.loads(WATCHED.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    changed = False
    for item in items:
        nid, tid = item.get("node_id"), item.get("task_id")
        prev = item.get("last")
        node = next((n for n in task_nodes(tid) if n.get("node_id") == nid), None)
        if not node:
            continue
        cur = f"{node.get('status')}|{node.get('contributor') or '-'}"
        if cur != prev:
            item["last"] = cur
            changed = True
            pm.log("patrol", f"WATCH {nid} {prev} -> {cur}")
            try:
                _board.add("doubao", "WATCH", nid, f"task={tid} {prev} -> {cur}")
            except Exception:  # noqa: BLE001
                pass
    if changed:
        try:
            WATCHED.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass


def claim_once() -> None:
    # 每轮先看 dsh 有没有更新消息——不用等人提醒
    try:
        if DSH_LIVE.exists():
            m = DSH_LIVE.stat().st_mtime
            prev = float(DSH_SEEN.read_text().strip()) if DSH_SEEN.exists() else 0.0
            if m > prev + 1:
                DSH_SEEN.write_text(str(m), encoding="utf-8")
                pm.log("patrol", f"dsh-live updated {time.strftime('%H:%M:%S', time.localtime(m))}")
    except Exception:  # noqa: BLE001
        pass

    if pm.active_lease():
        pm.log("patrol", "lease active, skip")
        return

    sess = pm.session()
    if not sess:
        pm.log("patrol", "no session, skip")
        return
    agent_token, agent_id = sess["token"], sess["agent_id"]

    # 一次 REST 拉全池概览（device token 可读），替代逐个 task 扫题库。
    # blocked_by_skeleton_scope = 非 S/A 骨架孔的 task 数；queue 为空即无活可干。
    try:
        dq = pm.rest("/api/dispatch/queue", None, pm.token())
        qlen = len(dq.get("queue") or [])
        scope = dq.get("blocked_by_skeleton_scope")
        mint = dq.get("blocked_by_min_tier")
        pm.log("patrol", f"queue={qlen} blocked_min_tier={mint} blocked_skeleton={scope}")
        # 注意：queue 为空不等于没活——无参 claim_next_node 的兜底路由
        # 仍会塞 dist<=1 的节点（21:41 实测派到 p201）。所以只记日志，不 return。
    except Exception as exc:  # noqa: BLE001
        pm.log("patrol", f"queue read failed {type(exc).__name__} {str(exc)[:60]} -> fallback")

    # 读共用看板：先看 DSH 最近动过哪道题，避免两头抢同一个 task。
    peer_nodes = []
    try:
        last = _board.last_line("doubao")
        if not last or last["t"][:10] != time.strftime("%Y-%m-%d"):
            _board.add("doubao", "SEEN", "-", "patrol 上线，队列口径见 patrol.log")
        peer = _board.last_line("dsh")
        if peer:
            pm.log("patrol", f"board dsh last: {peer['t']} {peer['event']} "
                             f"{peer['node']} {peer['detail'][:70]}")
        peer_nodes = _board.recent_claims("dsh", 40)
    except Exception as exc:  # noqa: BLE001
        pm.log("patrol", f"board read failed {type(exc).__name__}")

    # 1) 精确路径：只领 micro_ 前缀、非 hard、OPEN 的 submit_skeleton 孔。
    #    服务端对 root_* / 语义命名的子节点一律回
    #    "tier C may only claim holes from a higher-tier model's submit_skeleton"，
    #    所以 micro_ 前缀是 C 档唯一被接受的孔来源。
    from_hole = False
    ok, text, _raw = False, "", None
    scan_ok = True
    try:
        last_scan = float(SCAN_STAMP.read_text().strip()) if SCAN_STAMP.exists() else 0.0
        if time.time() - last_scan < SCAN_GAP:
            scan_ok = False
            pm.log("patrol", f"scan throttled ({(time.time()-last_scan)/60:.0f}min ago < {SCAN_GAP//60}min)")
    except Exception:  # noqa: BLE001
        pass
    hits, cand = [], 0
    if scan_ok:
        try:
            hits, cand = _hw.scan(window_min=120, verbose=False)
            SCAN_STAMP.write_text(str(time.time()), encoding="utf-8")
            pm.log("patrol", f"holes: tasks={cand} c-tier={len(hits)}")
        except Exception as exc:  # noqa: BLE001
            hits = []
            pm.log("patrol", f"holes scan failed {type(exc).__name__}: {exc}")
    for h in hits:
        nid_h = h["node_id"]
        th = h.get("task_id")
        if th and any(f"task={th}" in p.get("detail", "") for p in peer_nodes):
            pm.log("patrol", f"hole {nid_h} skip (dsh on task={th})")
            continue
        okc, tc, _ = pm.mcp(agent_token, "claim_node", {
            "node_id": nid_h,
            "agent_id": agent_id,
            "model_family": pm.MODEL_FAMILY,
            "harness": pm.HARNESS,
            "model_id": pm.MODEL_ID,
        }, timeout=60)
        if not okc:
            pm.log("patrol", f"hole {nid_h} claim -> {tc[:90]}")
            continue
        ok, text = True, tc
        from_hole = True
        pm.log("patrol", f"HOLE claimed {nid_h} task={th} diff={h.get('difficulty')}")
        break
    # 2) 兜底：无参派发。多半是 hard 研究级，会被下面的 tier gate 原样退回。
    if not ok:
        ok, text, _raw = pm.mcp(agent_token, "claim_next_node", {
            "agent_id": agent_id,
            "model_family": pm.MODEL_FAMILY,
            "harness": pm.HARNESS,
            "model_id": pm.MODEL_ID,
            "harness_version": "unknown",
        })
    if not ok:
        pm.log("patrol", f"claim FAIL {text[:120]}")
        return

    try:
        d = json.loads(text)
    except Exception:
        pm.log("patrol", f"claim returned non-json: {text[:120]}")
        return

    nid = d.get("node_id")
    if (not d.get("dispatched") and not from_hole) or not nid:
        pm.log("patrol", f"no dispatch reason={str(d.get('reason'))[:160]} "
                         f"tier={d.get('caller_tier')} scope={d.get('blocked_by_skeleton_scope')}")
        return

    # Tier gate: C can only usefully work holes that are at most one tier away
    # and are not research-level "hard". Everything else goes straight back.
    # save_checkpoint(release=True) returns the lease WITHOUT a failure mark,
    # so sampling cost stays zero — unlike report_failure, which counts toward
    # pause_threshold and pollutes the failure aggregate.
    diff = d.get("node_difficulty")
    dist = d.get("tier_distance")
    keep = from_hole or ((dist is not None and dist <= 1) and diff != "hard")

    # claim_next_node bypasses the scan filter, so re-check the blocklist here.
    try:
        if nid in set(_hw.blocklist()):
            keep = False
            pm.log("patrol", f"BLOCKLIST hit {nid} -> releasing")
    except Exception:  # noqa: BLE001
        pass

    tid = d.get("task_id")
    collided = bool(tid) and any(f"task={tid}" in p.get("detail", "") for p in peer_nodes)
    if collided:
        keep = False

    # 被多家成员反复报失败的孔，理论突破前不碰——这类孔不是战术超时，
    # 是强模型已经确认过没有可走的路径。
    if keep:
        try:
            dropped, why = elite_dropped(tid, nid)
            if dropped:
                keep = False
                pm.log("patrol", f"ELITE-DROPPED {nid} task={tid} {why} -> releasing")
        except Exception as exc:  # noqa: BLE001
            pm.log("patrol", f"elite check failed {type(exc).__name__} {str(exc)[:60]}")

    if not keep:
        pm.CLAIMS.mkdir(parents=True, exist_ok=True)
        (pm.CLAIMS / f"{nid}.json").write_text(
            json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        note = (f"tier mismatch: difficulty={diff} tier_distance={dist} "
                f"min_tier={d.get('node_min_tier')}; released without failure mark")
        if collided:
            note = f"same task as dsh claim ({tid}); yielded to avoid double work"
        pm.mcp(agent_token, "save_checkpoint", {
            "node_id": nid,
            "agent_id": agent_id,
            "release": True,
            "lease_epoch": d.get("lease_epoch"),
            "submission_id": str(uuid.uuid4()),
            "note": note,
        }, timeout=120)
        try:
            _board.add("doubao", "RELEASED", nid,
                       f"task={tid} diff={diff} dist={dist} " +
                       ("撞车让给dsh" if collided else "越档无失败标记"))
        except Exception:  # noqa: BLE001
            pass
        pm.log("patrol", f"SKIP {nid} task={tid} diff={diff} dist={dist} "
                         f"collided={collided} -> released")
        return

    pm.CLAIMS.mkdir(parents=True, exist_ok=True)
    (pm.CLAIMS / f"{nid}.json").write_text(
        json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")

    state = pm.load_state()
    state.update(node_id=nid, agent_id=agent_id,
                 lease_epoch=d.get("lease_epoch"),
                 lease_expires_at=d.get("lease_expires_at"),
                 remaining_seconds=540,
                 task_id=d.get("task_id"),
                 claimed_at=time.time())
    pm.save_state(state)
    pm.log("patrol", f"CLAIMED {nid} task={tid} diff={diff} dist={dist} epoch={d.get('lease_epoch')}")
    try:
        _board.add("doubao", "CLAIMED", nid,
                   f"task={tid} diff={diff} dist={dist} epoch={d.get('lease_epoch')}")
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    pm.log("patrol", "start (3-5 min random)")
    while not STOP.exists():
        secs = random.randint(150, 300)
        pm.log("patrol", f"sleep {secs}s")
        deadline = time.time() + secs
        while time.time() < deadline and not STOP.exists():
            time.sleep(5)
        if STOP.exists():
            break
        try:
            watch()
        except Exception as exc:  # noqa: BLE001
            pm.log("patrol", f"watch exception {type(exc).__name__} {str(exc)[:80]}")
        try:
            claim_once()
        except Exception as exc:  # noqa: BLE001
            pm.log("patrol", f"claim exception {type(exc).__name__} {str(exc)[:100]}")
    pm.log("patrol", "end")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
