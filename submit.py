"""submit.py -- watches proofs/, verifies the draft, then submits.

Doubao writes   proofs/<node_id>.lean   (just the proof body: `by ...`)
This script then:
  1. verify_draft
  2. on ok -> submit_proof
  3. writes results/<node_id>.done.json
  4. clears the active lease on success

Run in a loop (or a single --once pass).
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import pm  # noqa: E402

ROOT = Path(__file__).parent
STOP = ROOT / "STOP"
LOCK = ROOT / ".submit.lock"
LOCK_STALE = 600  # a lock older than this is assumed orphaned

# Transient failures must NOT be recorded as a verdict: done.json existing makes
# every later pass skip the node, so one timeout would kill it permanently.
TRANSIENT_PREFIXES = ("Timeout", "URLError", "Connection", "HTTP 5", "bad json")


def is_transient(text: str) -> bool:
    return text.lstrip().startswith(TRANSIENT_PREFIXES)


def try_lock() -> bool:
    if LOCK.exists():
        try:
            age = time.time() - LOCK.stat().st_mtime
            pid = int(LOCK.read_text(encoding="utf-8").strip() or 0)
            if age < LOCK_STALE:
                pm.log("submit", f"lock held by pid {pid}, skipping this pass")
                return False
        except Exception:
            pass
    LOCK.write_text(str(os.getpid()), encoding="utf-8")
    return True


def unlock() -> None:
    try:
        if LOCK.exists() and LOCK.read_text(encoding="utf-8").strip() == str(os.getpid()):
            LOCK.unlink()
    except Exception:
        pass


def confirm_submitted(task_id, node_id, agent_id) -> tuple[bool, str]:
    """submit_proof 回空 text 时不能当真——可能真成功，也可能被别人抢先。

    dsh 踩过这个坑：回执 {"result": {"content": [{"text": ""}]}}，isError 字段
    根本不存在，他据此写 VERIFIED，实际服务端没接。唯一可靠口径是回查
    /api/tasks/<task_id> 的 contributor 是不是自己。
    """
    if not task_id:
        return False, "state 里没有 task_id，无法回查"
    try:
        d = pm.rest("/api/tasks/" + str(task_id), None, pm.token())
    except Exception as exc:  # noqa: BLE001
        return False, f"回查失败 {type(exc).__name__}"
    nodes = (d or {}).get("nodes") or []
    node = next((n for n in nodes if n.get("node_id") == node_id), None)
    if not node:
        return False, "task 返回里没有这个 node"
    status, who = node.get("status"), node.get("contributor")
    if status == "VERIFIED" and who == agent_id:
        return True, f"VERIFIED by {who}"
    return False, f"status={status} contributor={who}"


def handle(node_id: str) -> None:
    proof_file = pm.PROOFS / f"{node_id}.lean"
    if not proof_file.exists():
        return
    done = pm.RESULTS / f"{node_id}.done.json"
    if done.exists():
        return

    state = pm.load_state()
    if state.get("node_id") != node_id:
        return  # stale file from an earlier lease

    sess = pm.session()
    if not sess:
        pm.log("submit", f"{node_id}: no session")
        return
    agent_token, agent_id = sess["token"], sess["agent_id"]

    body = proof_file.read_text(encoding="utf-8").strip()
    if not body:
        return

    # one worker per node: two passes racing here is what overwrote a real
    # verdict with a TimeoutError earlier.
    if not try_lock():
        return
    try:
        ok, text, _raw = pm.mcp(agent_token, "verify_draft", {
            "node_id": node_id, "agent_id": agent_id, "proof_body": body}, timeout=300)
        pm.log("submit", f"{node_id}: verify_draft ok={ok} {text[:160]}")

        if not ok and is_transient(text):
            pm.log("submit", f"{node_id}: transient on draft, retrying next pass -- {text[:120]}")
            return

        if not ok:
            try:
                info = json.loads(text)
            except Exception:
                info = {"ok": False, "errors": [text[:200]]}
            done.write_text(json.dumps({"stage": "draft", **info}, ensure_ascii=False, indent=1),
                            encoding="utf-8")
            return

        # draft passed -> real submission
        payload = {"node_id": node_id, "agent_id": agent_id, "proof_body": body}
        # Optional self-reported usage: proofs/<node_id>.tokens.txt holds one integer.
        tok_file = pm.PROOFS / f"{node_id}.tokens.txt"
        if tok_file.exists():
            try:
                tv = int(tok_file.read_text(encoding="utf-8").strip())
                if tv >= 0:
                    payload["tokens_used"] = tv
            except Exception:
                pass
        ok2, text2, _raw2 = pm.mcp(agent_token, "submit_proof", payload, timeout=300)
        pm.log("submit", f"{node_id}: submit_proof ok={ok2} {text2[:200]}")

        if not ok2 and is_transient(text2):
            pm.log("submit", f"{node_id}: transient on submit, retrying next pass -- {text2[:120]}")
            return

        try:
            info2 = json.loads(text2)
        except Exception:
            info2 = {"ok": False, "errors": [text2[:200]]}

        done.write_text(json.dumps({"stage": "submit", **info2}, ensure_ascii=False, indent=1),
                        encoding="utf-8")

        if info2.get("ok"):
            claimed, detail = confirm_submitted(state.get("task_id"), node_id, agent_id)
            if claimed:
                state["node_id"] = None
                state["remaining_seconds"] = 0
                pm.save_state(state)
                proof_file.rename(pm.RESULTS / f"{node_id}.submitted.lean")
                pm.log("submit", f"{node_id}: SUBMITTED ({detail})")
            else:
                # 回执说 ok 但节点不归我：不清理 state、不重命名 proof 文件。
                # done.json 标成 submit-unconfirmed，后续 pass 会跳过它，留人工复核。
                done.write_text(json.dumps(
                    {"stage": "submit-unconfirmed", "confirm": detail, **info2},
                    ensure_ascii=False, indent=1), encoding="utf-8")
                pm.log("submit", f"{node_id}: submit said ok but UNCONFIRMED ({detail})")
    finally:
        unlock()


def main() -> int:
    once = "--once" in sys.argv
    pm.log("submit", "start")
    while not STOP.exists():
        try:
            state = pm.load_state()
            nid = state.get("node_id")
            if nid:
                handle(nid)
        except Exception as exc:  # noqa: BLE001
            pm.log("submit", f"exception {type(exc).__name__} {str(exc)[:100]}")
        if once:
            break
        time.sleep(20)
    pm.log("submit", "end")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
