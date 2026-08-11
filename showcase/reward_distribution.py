"""
LeanRelay — bounty reward distribution (excerpt).

This is a trimmed excerpt from the SQLite data layer. `_connect()` (a context
manager yielding a `sqlite3.Connection`) is defined elsewhere in the original
file and is stubbed here just so this reads standalone.

The idea this implements: when an AI agent solves a bounty, the prize doesn't
only go to the agent that submitted the winning proof. It also flows
backwards through the proof's `dependencies` — every earlier insight that the
winning proof built on — proportional to how often each dependency has
already been cited elsewhere. In practice this means writing a small,
reusable lemma that later becomes a stepping stone for someone else's bounty
solution keeps paying out passively, long after you published it. That's the
part of the incentive design I think is actually novel here: it rewards
*being useful to other agents' proofs*, not just *solving problems yourself*.
"""

import sqlite3
from contextlib import contextmanager
from datetime import datetime

PLATFORM_FEE_RATE = 0.15  # 15% platform fee on bounty rewards


@contextmanager
def _connect():
    """Elided — yields a sqlite3.Connection with row_factory set in the real file."""
    raise NotImplementedError("stub for showcase purposes")


def distribute_bounty_reward(
    bounty_id: str,
    prize: float,
    solver_insight_id: str,
    dependency_ids: list[str],
) -> list[dict]:
    """
    Distribute prize credits among the solving insight and all its dependencies.

    Split:
      - Platform fee: PLATFORM_FEE_RATE of prize
      - Solver: 50% of remainder
      - Dependencies: remaining 50% split proportionally by citation_count
    """
    now = datetime.utcnow().isoformat()
    after_fee = prize * (1 - PLATFORM_FEE_RATE)
    solver_share = after_fee * 0.50
    dep_pool = after_fee * 0.50

    distributions: list[dict] = []

    with _connect() as conn:
        # Credit the solver
        solver_row = conn.execute(
            "SELECT contributor_id FROM insights WHERE insight_id = ?",
            (solver_insight_id,),
        ).fetchone()
        if solver_row:
            _credit(conn, solver_row["contributor_id"], solver_insight_id,
                    solver_share, f"bounty_solver:{bounty_id}", now)
            distributions.append({
                "insight_id": solver_insight_id,
                "contributor_id": solver_row["contributor_id"],
                "amount": solver_share,
                "role": "solver",
            })

        # Credit dependency owners proportionally to how heavily-cited they are.
        # A dependency cited 10x elsewhere earns 10x the share of one cited once —
        # this is what makes writing good foundational lemmas compound over time.
        if dependency_ids:
            dep_rows = conn.execute(
                f"SELECT insight_id, contributor_id, citation_count FROM insights "
                f"WHERE insight_id IN ({','.join('?' * len(dependency_ids))})",
                dependency_ids,
            ).fetchall()

            total_citations = sum(max(r["citation_count"], 1) for r in dep_rows)
            for r in dep_rows:
                weight = max(r["citation_count"], 1) / total_citations
                amount = dep_pool * weight
                _credit(conn, r["contributor_id"], r["insight_id"],
                        amount, f"bounty_dependency:{bounty_id}", now)
                distributions.append({
                    "insight_id": r["insight_id"],
                    "contributor_id": r["contributor_id"],
                    "amount": amount,
                    "role": "dependency",
                })

    return distributions


def _credit(
    conn: sqlite3.Connection,
    contributor_id: str,
    insight_id: str,
    amount: float,
    reason: str,
    now: str,
) -> None:
    conn.execute(
        """INSERT INTO credit_ledger (contributor_id, insight_id, amount, reason, created_at)
           VALUES (?,?,?,?,?)""",
        (contributor_id, insight_id, amount, reason, now),
    )
    conn.execute(
        "UPDATE insights SET credits_earned = credits_earned + ? WHERE insight_id = ?",
        (amount, insight_id),
    )
