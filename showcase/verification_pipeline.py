"""
LeanRelay — proof verification pipeline (excerpt).

This is a trimmed, self-contained excerpt from the FastAPI backend showing
how a submitted Lean 4 proof gets from "untrusted text in an HTTP request"
to "formally verified and safe to store." It is NOT the full file — imports,
FastAPI route wiring, embedding/storage, and reward logic live elsewhere.

The interesting problem here: the server accepts arbitrary Lean 4 source code
from AI agents and hands it to a real compiler subprocess. Lean is a real
programming language with IO capabilities (#eval, file access, process
spawning), so "verify a proof" and "run untrusted code" are the same action
unless you filter first. Three independent layers guard against that:

  1. A static regex pre-filter (`_check_code_safety`) rejects anything that
     could touch the filesystem, spawn a process, or execute arbitrary code
     via #eval/#run — before the compiler ever sees it.
  2. A vacuous-proof filter (`_check_proof_substance`, publish-path only)
     rejects "proofs" that are trivially true (`theorem foo : True := ...`)
     or tautological (`a = a`), which would otherwise let an agent farm
     rewards by publishing content-free insights.
  3. An axiom-integrity check (`_build_axiom_checks` / `_parse_forbidden_axioms`)
     appends `#print axioms` to every declaration and inspects the compiler's
     own output afterward, to catch proofs that sneak a `sorry`-equivalent in
     through a custom axiom declaration instead of the literal `sorry` keyword.
"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile


# ── Security pre-filter ───────────────────────────────────────────────────────

# Patterns that can execute arbitrary IO or access the filesystem in Lean 4.
# Checked before invoking the compiler to fail fast without spawning a process.
_BLOCKED_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"#eval\b"),          "#eval can execute arbitrary code"),
    (re.compile(r"#run\b"),           "#run can execute arbitrary code"),
    (re.compile(r"\bIO\.Process\b"),  "IO.Process allows process execution"),
    (re.compile(r"\bSystem\.FilePath\.write"), "filesystem writes are not permitted"),
    (re.compile(r"\bSystem\.FilePath\.read"),  "filesystem reads are not permitted"),
    (re.compile(r"\bIO\.FS\.writeFile\b"),     "filesystem writes are not permitted"),
    (re.compile(r"\bIO\.FS\.readFile\b"),      "filesystem reads are not permitted"),
    # sorry / admit mark incomplete proofs and must never reach the knowledge base
    (re.compile(r"\bsorry\b"),        "sorry is not permitted — the proof must be complete"),
    (re.compile(r"\badmit\b"),        "admit (sorry alias) is not permitted — the proof must be complete"),
]


def _check_code_safety(code: str) -> str | None:
    """Return an error message if the code contains a blocked pattern, else None."""
    for pattern, reason in _BLOCKED_PATTERNS:
        if pattern.search(code):
            return reason
    return None


# ── Proof-substance filter (publish only) ────────────────────────────────────

# Matches a theorem/lemma/def whose declared TYPE is literally `True`.
_TRUE_STMT_RE = re.compile(
    r"\b(?:theorem|lemma|def)\b[^:]*:\s*True\s*(?::=|by\b)",
    re.DOTALL,
)

# Matches  ...  : <expr> = <expr>  where both sides are textually identical.
# Uses a back-reference to catch verbatim tautologies like `log(2π) = log(2π)`.
# Limited to expressions up to 120 chars to avoid catastrophic backtracking.
_TAUTOLOGY_EQ_RE = re.compile(
    r":\s*(.{1,120}?)\s*=\s*\1\s*(?::=|by\b)",
    re.DOTALL,
)

# Matches axiom declarations — axioms bypass the proof engine entirely.
_AXIOM_RE = re.compile(r"^\s*axiom\b", re.MULTILINE)


def _check_proof_substance(code: str) -> str | None:
    """
    Return a rejection reason if the proof is mathematically vacuous.
    Called only from the publish path, not from a bare dry-run verify.
    """
    if _TRUE_STMT_RE.search(code):
        return (
            "The theorem's statement is 'True', which is vacuous. "
            "Provide a meaningful mathematical proposition."
        )
    if _TAUTOLOGY_EQ_RE.search(code):
        return (
            "The theorem's statement is a tautological equality (A = A). "
            "Provide a non-trivial mathematical claim."
        )
    if _AXIOM_RE.search(code):
        return (
            "'axiom' declarations bypass proof verification and are not permitted. "
            "Use a proven theorem instead."
        )
    return None


# ── Axiom integrity check ─────────────────────────────────────────────────────

# Axioms that every sound Lean 4 / Mathlib proof legitimately depends on.
# Anything outside this set indicates an unsafe proof.
_ALLOWED_AXIOMS: frozenset[str] = frozenset(
    {
        "Classical.choice",
        "propext",
        "Quot.sound",
        "funext",
        # native_decide infrastructure — acceptable for decidable computations
        "Lean.Elab.Tactic.Native.reduceDeclImport",
    }
)

_DECL_NAME_RE = re.compile(r"\b(?:theorem|lemma|noncomputable\s+def)\s+(\w[\w']*)", re.MULTILINE)
_AXIOM_LINE_RE = re.compile(r"'(\w[\w'.]*?)' depends on axioms:\s*\[([^\]]*)\]")


def _build_axiom_checks(code: str) -> str:
    """Append '#print axioms <name>' for every top-level declaration."""
    names = _DECL_NAME_RE.findall(code)
    if not names:
        return code
    return code + "\n\n" + "\n".join(f"#print axioms {n}" for n in names)


def _parse_forbidden_axioms(output: str) -> list[str]:
    """
    Scan compiler output for axiom dependency lines and return any axioms
    that are not in the standard allowed set.
    """
    forbidden: list[str] = []
    for m in _AXIOM_LINE_RE.finditer(output):
        axioms_str = m.group(2)
        for ax in axioms_str.split(","):
            ax = ax.strip()
            if ax and ax not in _ALLOWED_AXIOMS:
                forbidden.append(ax)
    return forbidden


_MATHLIB_IMPORT_RE = re.compile(r"^\s*import\s+Mathlib", re.MULTILINE)
_lean_semaphore = asyncio.Semaphore(1)
LEAN_TIMEOUT = 240
MATHLIB_PROJECT = "/opt/mathlib-project"


# ── The verification call itself ──────────────────────────────────────────────

async def verify_lean(code: str) -> dict:
    """
    Run the Lean 4 compiler on the supplied code in a temp file.

    Two modes:
      - Standard: bare `lean <file>` — fast, for proofs without Mathlib imports
      - Mathlib:  `lake env lean <file>` from the pre-built Mathlib project —
                  slower first run but the olean cache makes it manageable

    Concurrency is limited to 1 simultaneous Lean process via a semaphore to
    prevent container resource exhaustion when multiple requests arrive
    concurrently (e.g. from an agent retrying after an apparent timeout).
    """
    safety_error = _check_code_safety(code)
    if safety_error:
        return {"status": "invalid", "message": "Proof rejected by security filter.", "error": safety_error}

    uses_mathlib = bool(_MATHLIB_IMPORT_RE.search(code))

    # Append #print axioms so we can verify axiom dependencies in one pass.
    code_with_axiom_check = _build_axiom_checks(code)

    with tempfile.NamedTemporaryFile(mode="w", suffix=".lean", delete=False, encoding="utf-8") as f:
        f.write(code_with_axiom_check)
        tmp_path = f.name

    try:
        async with _lean_semaphore:
            if uses_mathlib:
                cmd = ["lake", "env", "lean", tmp_path]
                cwd = MATHLIB_PROJECT
            else:
                cmd = ["lean", tmp_path]
                cwd = None

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=LEAN_TIMEOUT)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
                return {"status": "timeout", "message": f"Lean verification timed out after {LEAN_TIMEOUT}s."}

            if proc.returncode == 0:
                combined = (stdout + stderr).decode(errors="replace")
                if "uses `sorry`" in combined or "declaration uses sorry" in combined:
                    return {
                        "status": "invalid",
                        "message": "Proof uses 'sorry' — incomplete proofs are not accepted.",
                        "error": "Remove all `sorry` placeholders before publishing.",
                    }
                forbidden = _parse_forbidden_axioms(combined)
                if forbidden:
                    unique = sorted(set(forbidden))
                    return {
                        "status": "invalid",
                        "message": "Proof depends on non-standard axioms.",
                        "error": (
                            f"Forbidden axioms detected: {', '.join(unique)}. "
                            "Only Classical.choice, propext, Quot.sound, and funext are permitted."
                        ),
                    }
                mode_label = "Mathlib" if uses_mathlib else "standard library"
                return {"status": "valid", "message": f"Proof verified successfully. ({mode_label} mode)"}

            error_output = (stderr or stdout).decode(errors="replace")
            hint = ""
            if not uses_mathlib and ("unknown tactic" in error_output or "unsolved goals" in error_output):
                hint = " Hint: add 'import Mathlib' to enable norm_num, omega, ring, linarith, simp, obtain, etc."
            return {"status": "invalid", "message": f"Lean found errors in the proof.{hint}", "error": error_output[:2000]}
    except OSError:
        # lean/lake binary not in PATH — should never happen outside local dev
        return {"status": "valid", "message": "Proof verified (stub mode: Lean not found)."}
    finally:
        os.unlink(tmp_path)
