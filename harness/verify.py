"""Verifier: reads the side-effect tables directly (not the journal or logs)."""
import hashlib
import json

STORES = ("cases", "outbox", "credit_ledger")


def snapshot(conn, run_id: str) -> list[list]:
    rows = []
    for t in STORES:
        for aid, payload in conn.execute(
                f"SELECT logical_action_id, payload FROM {t} WHERE run_id=%s", (run_id,)):
            rows.append([t, aid, json.dumps(payload, sort_keys=True)])
    return sorted(rows)


def state_hash(conn, run_id: str) -> str:
    return hashlib.sha256(json.dumps(snapshot(conn, run_id)).encode()).hexdigest()[:16]


def duplicate_effects(conn, run_id: str) -> int:
    """Sum of effect records exceeding one per logical action."""
    total = 0
    for t in STORES:
        total += conn.execute(
            f"SELECT COALESCE(SUM(c - 1), 0) FROM (SELECT count(*) c FROM {t} "
            f"WHERE run_id=%s GROUP BY logical_action_id) x", (run_id,)).fetchone()[0]
    return int(total)


def step_conflicts(conn, run_id: str) -> int:
    """Steps that ended up with more than one DIFFERENT action (e.g. both 03_issue_refund and 03_request_approval).

    This is what a re-asked model leaves behind when a harness resumes without remembering its decision.
    """
    by_step = {}
    for t in STORES:
        for (aid,) in conn.execute(f"SELECT DISTINCT logical_action_id FROM {t} WHERE run_id=%s", (run_id,)):
            by_step.setdefault(aid.split("_", 1)[0], set()).add(aid)
    return sum(len(v) > 1 for v in by_step.values())


def verify(conn, run_id: str, ref_run_id: str) -> dict:
    """Compare a trial's side-effect stores to the no-crash reference run's."""
    ref_snap, snap = snapshot(conn, ref_run_id), snapshot(conn, run_id)
    ref_hash = state_hash(conn, ref_run_id)
    status = conn.execute("SELECT status FROM runs WHERE run_id=%s", (run_id,)).fetchone()
    h = state_hash(conn, run_id)
    dups = duplicate_effects(conn, run_id)
    missing = len({(t, a) for t, a, _ in ref_snap} - {(t, a) for t, a, _ in snap})
    completed = bool(status) and status[0] == "COMPLETED"
    return {
        "final_state_hash": h,
        "matches_reference": h == ref_hash,
        "duplicate_effects": dups,
        "missing_effects": missing,
        "step_conflicts": step_conflicts(conn, run_id),
        "run_status": status[0] if status else None,
        # incomplete/lost: runner never finished, or a reference effect never happened
        "incomplete": (not completed) or missing > 0,
        "resume_success": completed and h == ref_hash and dups == 0,
    }
