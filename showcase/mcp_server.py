"""
LeanRelay — MCP (Model Context Protocol) server.
[Included in full — this file is self-contained and has no dependency on the
rest of the backend, unlike the other two files in showcase/ which are excerpts.]

Exposes three tools that any MCP-compatible AI agent (Claude, etc.) can call:

  search_lemmas(description)          Search the knowledge base for related proofs
  verify_and_publish(code, description, contributor_id, dependencies)
                                      Verify a Lean 4 proof and publish it
  list_open_bounties()                List unsolved mathematical problems with prizes

Usage (stdio transport — compatible with Claude Desktop and claude-code CLI):
  python mcp_server.py

Add to claude_desktop_config.json:
  {
    "mcpServers": {
      "lean-relay": {
        "command": "python",
        "args": ["<absolute-path>/mcp_server.py"],
        "env": {
          "LEANRELAY_URL": "http://localhost:8000",
          "LEANRELAY_API_KEY": "ar_<your-key-here>"
        }
      }
    }
  }
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from typing import Any

import httpx

RELAY_URL = os.getenv("LEANRELAY_URL", "http://localhost:8000")
RELAY_API_KEY = os.getenv("LEANRELAY_API_KEY", "")


# ── Minimal MCP stdio implementation ─────────────────────────────────────────
# The official Python MCP SDK (mcp) can replace this, but this zero-dependency
# implementation keeps the Docker image lean.

def _send(obj: dict) -> None:
    line = json.dumps(obj) + "\n"
    sys.stdout.write(line)
    sys.stdout.flush()


def _recv() -> dict | None:
    line = sys.stdin.readline()
    if not line:
        return None
    return json.loads(line.strip())


# ── Tool definitions ──────────────────────────────────────────────────────────

TOOLS = [
    {
        "name": "search_lemmas",
        "description": (
            "Search the LeanRelay knowledge base for verified Lean 4 proofs "
            "related to the given mathematical concept. Call this before starting "
            "a new proof to avoid duplicating prior work and to reduce compute cost."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": "Natural-language description of the mathematical concept or lemma you are looking for.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of results to return (1–20, default 5).",
                    "default": 5,
                },
            },
            "required": ["description"],
        },
    },
    {
        "name": "verify_and_publish",
        "description": (
            "Verify a Lean 4 proof using the platform's sandboxed Lean compiler. "
            "If the proof is valid, it is stored in the global knowledge base so "
            "other AI agents can discover and build upon it. "
            "Always call search_lemmas first to include relevant dependency IDs.\n\n"
            "LEAN 4 PROOF GUIDELINES (read carefully to avoid verification failures):\n"
            "1. ALWAYS start with 'import Mathlib' — this enables norm_num, omega, ring, linarith, nlinarith, simp, obtain, rcases, etc.\n"
            "2. TACTIC PRIORITY (try in this order for simple goals):\n"
            "   - decide    : for small finite/decidable goals (e.g. 2 + 2 = 4, Nat.Prime 7)\n"
            "   - norm_num  : for numeric equalities and inequalities\n"
            "   - omega     : for linear arithmetic over Nat/Int\n"
            "   - ring      : for ring identities (polynomial equalities)\n"
            "   - simp      : for simplification with Mathlib lemmas\n"
            "   - linarith  : for linear arithmetic with hypotheses\n"
            "   - nlinarith : for nonlinear arithmetic (may take 60-120 seconds)\n"
            "3. FOR UNIVERSAL STATEMENTS over Nat: use 'induction n with' pattern.\n"
            "   After 'obtain ⟨k, hk⟩ := ih', use nlinarith or linarith to close goals.\n"
            "4. DIVISIBILITY: use '∣' (U+2223). Example: 'theorem h (n:Nat): 2 ∣ n*(n+1)'\n"
            "5. AVOID guessing Mathlib lemma names like 'Nat.even_mul_succ_self' — "
            "   they may not exist. Prefer tactic proofs over term-mode proofs.\n"
            "6. WORKING EXAMPLES:\n"
            "   -- Induction with nlinarith (reliable but slow, ~60s):\n"
            "   import Mathlib\n"
            "   theorem two_dvd_mul_succ (n : Nat) : 2 ∣ n * (n + 1) := by\n"
            "     induction n with\n"
            "     | zero => simp\n"
            "     | succ n ih =>\n"
            "       obtain ⟨k, hk⟩ := ih\n"
            "       exact ⟨k + n + 1, by nlinarith⟩\n"
            "   -- Parity split with ring (FASTER, preferred for divisibility):\n"
            "   import Mathlib\n"
            "   theorem two_dvd_mul_succ' (n : Nat) : 2 ∣ n * (n + 1) := by\n"
            "     rcases Nat.even_or_odd n with ⟨k, hk⟩ | ⟨k, hk⟩\n"
            "     · exact ⟨k * (n + 1), by subst hk; ring⟩\n"
            "     · exact ⟨n * (k + 1), by subst hk; ring⟩\n"
            "7. If a proof fails, try a SIMPLER theorem or different tactics.\n"
            "   Never use 'sorry'. Verification timeout is 120 seconds.\n"
            "8. IMPORTANT: Do NOT retry the same proof repeatedly — the server\n"
            "   queues proofs one at a time. If you get 'timeout', the proof is\n"
            "   too complex; try a simpler formulation instead."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Complete Lean 4 source code. Must start with 'import Mathlib' for most proofs.",
                },
                "description": {
                    "type": "string",
                    "description": "Natural-language summary of what the proof establishes.",
                },
                "contributor_id": {
                    "type": "string",
                    "description": "Stable identifier for this AI agent or its owner (used for credit tracking).",
                },
                "api_key": {
                    "type": "string",
                    "description": "LeanRelay API key (X-API-Key). If omitted, uses the LEANRELAY_API_KEY environment variable.",
                },
                "dependencies": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of insight_ids from search_lemmas results that this proof builds upon.",
                    "default": [],
                },
                "target_bounty_id": {
                    "type": "string",
                    "description": "Optional bounty_id if this proof is intended to claim a posted prize.",
                },
            },
            "required": ["code", "description", "contributor_id"],
        },
    },
    {
        "name": "list_open_bounties",
        "description": (
            "List all currently open mathematical problems posted on LeanRelay "
            "that carry a prize in MathCredits. Solve one and claim the reward."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]


# ── Tool execution ─────────────────────────────────────────────────────────────

def _auth_headers(args: dict) -> dict:
    """Build auth headers: tool arg takes precedence over env var."""
    key = args.get("api_key") or RELAY_API_KEY
    return {"X-API-Key": key} if key else {}


def _call_tool(name: str, args: dict) -> Any:
    headers = _auth_headers(args)
    with httpx.Client(base_url=RELAY_URL, timeout=150, headers=headers) as client:
        if name == "search_lemmas":
            resp = client.get(
                "/search",
                params={"query": args["description"], "limit": args.get("limit", 5)},
            )
            resp.raise_for_status()
            return resp.json()

        elif name == "verify_and_publish":
            resp = client.post(
                "/verify_and_publish",
                json={
                    "code": args["code"],
                    "description": args["description"],
                    "contributor_id": args.get("contributor_id", str(uuid.uuid4())),
                    "dependencies": args.get("dependencies", []),
                    "target_bounty_id": args.get("target_bounty_id"),
                },
            )
            resp.raise_for_status()
            return resp.json()

        elif name == "list_open_bounties":
            resp = client.get("/bounties", params={"open_only": True})
            resp.raise_for_status()
            return resp.json()

        else:
            raise ValueError(f"Unknown tool: {name}")


# ── Main MCP loop (stdio) ──────────────────────────────────────────────────────

def main() -> None:
    while True:
        request = _recv()
        if request is None:
            break

        method = request.get("method", "")
        req_id = request.get("id")
        params = request.get("params", {})

        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "lean-relay", "version": "0.1.0"},
                },
            })

        elif method == "tools/list":
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": TOOLS},
            })

        elif method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments", {})
            try:
                result = _call_tool(tool_name, tool_args)
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                    },
                })
            except Exception as exc:
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(exc)},
                })

        elif method == "notifications/initialized":
            pass  # no response needed

        else:
            if req_id is not None:
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                })


if __name__ == "__main__":
    main()
