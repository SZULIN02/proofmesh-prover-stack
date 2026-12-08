"""Shared ProofMesh helpers for the doubao workspace.

Handles:
  * member-token -> agent session (attach)
  * MCP JSON-RPC with correct error detection (isError in content, not just `error`)
  * REST heartbeat
  * state / claim / proof / result file conventions
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(os.environ.get("PROOFMESH_ROOT", str(Path.home() / "proofmesh-doubao")))
TOKEN_FILE = Path(os.environ.get("PROOFMESH_TOKEN_FILE", str(Path.home() / ".proofmesh" / "stardust_token.txt")))
STATE = ROOT / "state.json"
CLAIMS = ROOT / "claims"
PROOFS = ROOT / "proofs"
RESULTS = ROOT / "results"
LOGS = ROOT / "logs"
SESSION = ROOT / "session.json"

HOST = "https://proofmesh.goldbach.tech"
MCP = HOST + "/mcp"

MODEL_FAMILY = "doubao"
HARNESS = "unknown"   # 服务端只认白名单；unknown 是安全默认值
MODEL_ID = "deepseek-v4.1-flash"   # 豆包电脑版实际选的就是这个；C 档白名单命中


def log(name: str, msg: str) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    with open(LOGS / f"{name}.log", "a", encoding="utf-8") as fh:
        fh.write(time.strftime("%Y-%m-%d %H:%M:%S  ") + msg + "\n")


def token() -> str:
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


# ---------------------------------------------------------------- REST helpers
def _http(method: str, url: str, body: dict | None, bearer: str | None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json",
        **({"Authorization": "Bearer " + bearer} if bearer else {})})
    with urllib.request.urlopen(req, timeout=40) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw else {}


def rest(path: str, body: dict | None = None, bearer: str | None = None) -> dict:
    return _http("POST" if body is not None else "GET", HOST + path, body, bearer)


def attach(slot: int = 2) -> dict:
    """slot 1 归 DSH，本机豆包固定用 slot 2；显式传 slot 时以传入值为准。"""
    r = rest("/api/me/agents/attach", {"slot": slot}, token())
    SESSION.write_text(json.dumps(r), encoding="utf-8")
    return r


def session() -> dict | None:
    if not SESSION.exists():
        return None
    try:
        return json.loads(SESSION.read_text(encoding="utf-8"))
    except Exception:
        return None


def heartbeat(agent_token: str) -> dict:
    return rest("/api/me/agents/heartbeat", {}, agent_token)


# ---------------------------------------------------------------- MCP helpers
def mcp(agent_token: str, tool: str, args: dict, timeout: int = 120) -> tuple[bool, str, dict]:
    """Returns (ok, text, raw). `ok` is False on transport or business error.

    timeout must be generous for verify_draft / submit_proof: the host may queue
    the job behind a Lean clean-room build, which regularly exceeds 60 s.
    Keep it shorter for cheap calls (renew_lease) so a hung socket cannot starve
    the heartbeat loop.
    """
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": args}}).encode()
    req = urllib.request.Request(MCP, data=body, headers={
        "Authorization": "Bearer " + agent_token,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            ctype = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}: {exc.read().decode('utf-8','replace')[:200]}", {}
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}", {}

    if "text/event-stream" in ctype or raw.lstrip().startswith(("event:", "data:")):
        for line in raw.splitlines():
            if line.startswith("data:"):
                raw = line[5:].strip()
                break
    try:
        res = json.loads(raw)
    except Exception:
        return False, f"bad json: {raw[:200]}", {}

    if "error" in res:
        return False, json.dumps(res["error"], ensure_ascii=False), res

    result_obj = res.get("result") or {}
    blocks = result_obj.get("content") or [{}]
    text = blocks[0].get("text", "") or ""
    # isError 在 result 层级（也可能在 content[0]）
    if result_obj.get("isError") or blocks[0].get("isError"):
        return False, text, res
    return True, text, res


# ---------------------------------------------------------------- file helpers
def load_state() -> dict:
    if STATE.exists():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_state(d: dict) -> None:
    STATE.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def active_lease() -> bool:
    st = load_state()
    if not st.get("node_id"):
        return False
    return int(st.get("remaining_seconds") or 0) > 60
