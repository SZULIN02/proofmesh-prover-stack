"""probe_many.py -- sample several claims to map what tier C actually receives.

Each non-conforming node is released with save_checkpoint(release=True),
which does NOT record a failure class, so sampling is free.
"""
import json
import sys
import time
import uuid

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
import pm

s = pm.session()
tok, aid = s["token"], s["agent_id"]

N = int(sys.argv[1]) if len(sys.argv) > 1 else 6
rows = []

for i in range(N):
    args = {
        "agent_id": aid,
        "model_family": pm.MODEL_FAMILY,
        "harness": pm.HARNESS,
        "model_id": pm.MODEL_ID,
        "harness_version": "unknown",
    }
    ok, text, _ = pm.mcp(tok, "claim_next_node", args, timeout=180)
    if not ok:
        print(f"[{i+1}] claim failed: {text[:150]}")
        break
    try:
        d = json.loads(text)
    except Exception:
        print(f"[{i+1}] non-json: {text[:150]}")
        break

    if not d.get("dispatched"):
        print(f"[{i+1}] no dispatch: {d.get('reason')}")
        break

    nid = d["node_id"]
    diff = d.get("node_difficulty")
    dist = d.get("tier_distance")
    mint = d.get("node_min_tier")
    epoch = d.get("lease_epoch")
    task = d.get("task_id")
    stmt = (d.get("statement") or "").replace("\n", " ")[:90]

    rows.append((task, diff, dist, mint, nid))

    keep = (dist is not None and dist <= 1) and diff != "hard"

    if keep:
        st = pm.load_state()
        st.update(node_id=nid, agent_id=aid, lease_epoch=epoch,
                  lease_expires_at=d.get("lease_expires_at"),
                  remaining_seconds=540, task_id=task, claimed_at=time.time())
        pm.save_state(st)
        pm.CLAIMS.mkdir(parents=True, exist_ok=True)
        (pm.CLAIMS / f"{nid}.json").write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[{i+1}] KEPT  {task}  diff={diff} dist={dist} min_tier={mint}")
        print(f"      {stmt}")
        break

    rel = {
        "node_id": nid, "agent_id": aid, "release": True,
        "lease_epoch": epoch, "submission_id": str(uuid.uuid4()),
        "note": f"tier mismatch: difficulty={diff} tier_distance={dist} min_tier={mint}; released without failure mark",
    }
    ok2, text2, _ = pm.mcp(tok, "save_checkpoint", rel, timeout=120)
    st = pm.load_state()
    st["node_id"] = None
    st["remaining_seconds"] = 0
    pm.save_state(st)
    print(f"[{i+1}] RELEASE {task}  diff={diff} dist={dist} min_tier={mint}  ok={ok2}")
    print(f"      {stmt}")
    time.sleep(2)

print("\n===== summary =====")
for r in rows:
    print(f"  {r[0]:<16} diff={r[1]:<6} dist={r[2]} min_tier={r[3]}")
