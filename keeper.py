"""keeper.py -- keeps the doubao ProofMesh session + node lease alive.

Runs forever (until STOP file). Doubao does not need to be online for this.

Every 30 s:
  1. heartbeat (REST) -> keeps the agent session alive
  2. if state.json has node_id -> MCP renew_lease
  3. write remaining seconds back into state.json

Stop: create C:\\Users\\19260\\proofmesh-doubao\\STOP
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import pm  # noqa: E402

INTERVAL = 15
ROOT = Path(__file__).parent
STOP = ROOT / "STOP"


def main() -> int:
    pm.log("keeper", "start")
    agent_token = None
    agent_id = None
    while not STOP.exists():
        sess = pm.session()
        if sess:
            agent_token, agent_id = sess.get("token"), sess.get("agent_id")

        # (re)attach when the token is missing or dead
        if not agent_token:
            try:
                r = pm.attach(2)  # DSH 占 slot 1，这边固定 slot 2
                agent_token, agent_id = r["token"], r["agent_id"]
                pm.log("keeper", f"attach ok agent={agent_id}")
            except Exception as exc:  # noqa: BLE001
                body = b""
                try:
                    body = exc.read()  # type: ignore[attr-defined]
                except Exception:
                    pass
                pm.log("keeper", f"attach fail {type(exc).__name__} {str(exc)[:60]} "
                                 f"{body[:100].decode('utf-8','replace')}")
                time.sleep(INTERVAL)
                continue

        # 1) session heartbeat
        try:
            st = pm.heartbeat(agent_token)
            pm.log("keeper", f"heartbeat ok node={st.get('node_id')} stop={st.get('stop')}")
            if st.get("stop"):
                pm.log("keeper", "server asked stop")
                break
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", None)
            pm.log("keeper", f"heartbeat FAIL {code or type(exc).__name__}")
            agent_token = None
            try:
                pm.SESSION.unlink(missing_ok=True)
            except Exception:
                pass
            time.sleep(2)
            continue

        # 2) node lease renewal
        state = pm.load_state()
        nid = state.get("node_id")
        if nid:
            ok, text, _raw = pm.mcp(agent_token, "renew_lease",
                                    {"node_id": nid, "agent_id": agent_id}, timeout=45)
            if ok:
                try:
                    payload = json.loads(text)
                    state["remaining_seconds"] = int(payload.get("remaining_lease_seconds") or 0)
                    state["lease_expires_at"] = payload.get("lease_expires_at")
                except Exception:
                    pass
                pm.save_state(state)
                pm.log("keeper", f"renew ok {nid} remaining={state.get('remaining_seconds')}s")
            else:
                # lease is gone -> clear it so patrol can claim a new node
                if "lease" in text.lower() or "not found" in text.lower():
                    state["node_id"] = None
                    state["remaining_seconds"] = 0
                    pm.save_state(state)
                    pm.log("keeper", f"lease lost, cleared state ({text[:80]})")
                else:
                    pm.log("keeper", f"renew FAIL {text[:120]}")
        time.sleep(INTERVAL)
    pm.log("keeper", "end")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
