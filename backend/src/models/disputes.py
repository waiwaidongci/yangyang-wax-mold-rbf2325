"""Persistence helpers for the two-lens dispute workflow."""
from uuid import uuid4

from psycopg.types.json import Jsonb

from src.errors import Problem


# ---------------------------------------------------------------------------
# Per-run serialization lock
# ---------------------------------------------------------------------------

def advisory_lock(conn, run_id) -> None:
    """Serialize backfill vs claim commit order for one run."""
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"wax-dispute-workflow:{run_id}",),
    )


# ---------------------------------------------------------------------------
# Calibration version state
# ---------------------------------------------------------------------------

def ensure_calibration(conn, run_id, initial_rates=None):
    conn.execute(
        """INSERT INTO calibration_states(run_id, version, rates)
           VALUES (%s, 0, %s)
           ON CONFLICT (run_id) DO NOTHING""",
        (run_id, Jsonb(initial_rates or {})),
    )
    return conn.execute(
        "SELECT run_id, version, rates, updated_at FROM calibration_states WHERE run_id=%s FOR UPDATE",
        (run_id,),
    ).fetchone()


def get_calibration(conn, run_id):
    return conn.execute(
        "SELECT run_id, version, rates, updated_at FROM calibration_states WHERE run_id=%s",
        (run_id,),
    ).fetchone()


def save_calibration(conn, run_id, version, rates):
    return conn.execute(
        """INSERT INTO calibration_states(run_id, version, rates, updated_at)
           VALUES (%s, %s, %s, now())
           ON CONFLICT (run_id) DO UPDATE
               SET version=EXCLUDED.version, rates=EXCLUDED.rates, updated_at=now()
           RETURNING run_id, version, rates, updated_at""",
        (run_id, version, Jsonb(rates)),
    ).fetchone()


# ---------------------------------------------------------------------------
# Block budget and claims
# ---------------------------------------------------------------------------

def get_budget(conn, run_id, *, lock=False):
    statement = "SELECT * FROM block_budgets WHERE run_id=%s"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (run_id,)).fetchone()


def insert_budget(conn, run_id, capacity, actor_id):
    return conn.execute(
        """INSERT INTO block_budgets(run_id, capacity, created_by)
           VALUES (%s, %s, %s)
           ON CONFLICT (run_id) DO NOTHING
           RETURNING *""",
        (run_id, capacity, actor_id),
    ).fetchone()


def claimed_block_count(conn, run_id) -> int:
    return int(conn.execute(
        "SELECT count(*) AS n FROM calibration_blocks WHERE run_id=%s", (run_id,),
    ).fetchone()["n"])


def get_claim_by_key(conn, run_id, key):
    if not key:
        return None
    return conn.execute(
        "SELECT * FROM block_claims WHERE run_id=%s AND idempotency_key=%s",
        (run_id, key),
    ).fetchone()


def insert_claim(conn, run_id, actor_id, key, capacity, version, rates, summary):
    row = conn.execute(
        """INSERT INTO block_claims(id, run_id, idempotency_key, actor_id,
                                    capacity, rate_version, rates_snapshot, summary)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING *""",
        (uuid4(), run_id, key, actor_id, capacity, version, Jsonb(rates), Jsonb(summary)),
    ).fetchone()
    return row


def next_block_no(conn, run_id) -> int:
    row = conn.execute(
        "SELECT COALESCE(max(block_no), 0) + 1 AS next FROM calibration_blocks WHERE run_id=%s",
        (run_id,),
    ).fetchone()
    return int(row["next"])


def insert_block(conn, run_id, claim_id, block_no, lens, version, rates, checks,
                 actor_id=None):
    row = conn.execute(
        """INSERT INTO calibration_blocks(id, run_id, claim_id, block_no, lens,
                                          rate_version, rates_snapshot, checks_snapshot,
                                          created_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING *""",
        (uuid4(), run_id, claim_id, block_no, lens, version,
         Jsonb(rates), Jsonb(checks), actor_id),
    ).fetchone()
    return row


def insert_block_item(conn, block_id, case_id, position):
    conn.execute(
        """INSERT INTO block_items(block_id, case_id, position)
           VALUES (%s, %s, %s)""",
        (block_id, case_id, position),
    )


def list_claims(conn, run_id):
    return conn.execute(
        "SELECT * FROM block_claims WHERE run_id=%s ORDER BY created_at DESC, id DESC",
        (run_id,),
    ).fetchall()


def list_blocks(conn, run_id):
    return conn.execute(
        """SELECT b.*, c.idempotency_key AS claim_key
           FROM calibration_blocks b
           JOIN block_claims c ON c.id=b.claim_id
           WHERE b.run_id=%s ORDER BY b.block_no""",
        (run_id,),
    ).fetchall()


# ---------------------------------------------------------------------------
# Reference photos / batches
# ---------------------------------------------------------------------------

def get_batch_by_key(conn, run_id, key):
    if not key:
        return None
    return conn.execute(
        "SELECT * FROM reference_batches WHERE run_id=%s AND idempotency_key=%s",
        (run_id, key),
    ).fetchone()


def insert_batch(conn, run_id, actor_id, key, note, response):
    return conn.execute(
        """INSERT INTO reference_batches(id, run_id, idempotency_key, actor_id, note, response)
           VALUES (%s, %s, %s, %s, %s, %s)
           RETURNING *""",
        (uuid4(), run_id, key, actor_id, note, Jsonb(response)),
    ).fetchone()


def set_batch_response(conn, batch_id, response):
    conn.execute(
        "UPDATE reference_batches SET response=%s WHERE id=%s",
        (Jsonb(response), batch_id),
    )


def insert_photo(conn, run_id, batch_id, item, version, actor_id):
    return conn.execute(
        """INSERT INTO reference_photos(id, run_id, batch_id, evidence_key, source, lens,
                                         shift_name, phase, ref_key, pair_id, coupon_id,
                                         readings, predicted, peak, margin, correct,
                                         rate_version, created_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (run_id, evidence_key) DO NOTHING
           RETURNING *""",
        (uuid4(), run_id, batch_id, item["evidence_key"], item.get("source", "backfill"),
         item["lens"], item["shift_name"], item["phase"], item["ref_key"],
         item.get("pair_id"), item.get("coupon_id"), Jsonb(item["readings"]),
         item["predicted"], item["peak"], item["margin"], item["correct"],
         version, actor_id),
    ).fetchone()


def list_photos(conn, run_id, limit=200, offset=0):
    return conn.execute(
        """SELECT id, evidence_key, source, lens, shift_name, phase, ref_key,
                  pair_id, coupon_id, readings, predicted, peak, margin, correct,
                  rate_version, created_at
           FROM reference_photos WHERE run_id=%s
           ORDER BY created_at, id LIMIT %s OFFSET %s""",
        (run_id, limit, offset),
    ).fetchall()


def photo_evidence(conn, run_id):
    """All backfilled evidence as engine-shaped dicts."""
    rows = conn.execute(
        """SELECT evidence_key, source, lens, shift_name, phase, ref_key, pair_id,
                  coupon_id, readings, predicted, peak, margin, correct
           FROM reference_photos WHERE run_id=%s ORDER BY created_at, id""",
        (run_id,),
    ).fetchall()
    return [
        {
            "evidence_key": row["evidence_key"],
            "source": row["source"],
            "lens": row["lens"],
            "shift_name": row["shift_name"],
            "phase": row["phase"],
            "ref_key": row["ref_key"],
            "pair_id": row["pair_id"],
            "coupon_id": row["coupon_id"],
            "readings": row["readings"],
            "predicted": row["predicted"],
            "peak": float(row["peak"]),
            "margin": float(row["margin"]),
            "correct": bool(row["correct"]),
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Dispute cases
# ---------------------------------------------------------------------------

def insert_case_if_absent(conn, run_id, draft):
    """Materialize a derived dispute; never overwrite an existing case."""
    conn.execute(
        """INSERT INTO dispute_cases(id, run_id, mold, status, initial)
           VALUES (%s, %s, %s, 'pending', %s)
           ON CONFLICT (run_id, mold) DO NOTHING""",
        (uuid4(), run_id, draft["mold"], Jsonb({
            "mold": draft["mold"],
            "lenses": draft["lenses"],
            "observations": draft["observations"],
        })),
    )
    return get_case_by_mold(conn, run_id, draft["mold"])


def get_case_by_mold(conn, run_id, mold):
    return conn.execute(
        "SELECT * FROM dispute_cases WHERE run_id=%s AND mold=%s",
        (run_id, mold),
    ).fetchone()


def get_case_by_id(conn, case_id, *, lock=False):
    statement = "SELECT * FROM dispute_cases WHERE id=%s"
    if lock:
        statement += " FOR UPDATE"
    row = conn.execute(statement, (case_id,)).fetchone()
    if row is None:
        raise Problem(404, "dispute_case_missing", "Dispute case was not found.")
    return row


def get_case_by_ref(conn, run_id, ref, *, lock=False):
    """Resolve a case by UUID or by mold name within a run."""
    from uuid import UUID
    try:
        case_id = UUID(str(ref))
    except (ValueError, AttributeError):
        case_id = None
    if case_id is not None:
        row = conn.execute(
            "SELECT * FROM dispute_cases WHERE id=%s AND run_id=%s"
            + (" FOR UPDATE" if lock else ""),
            (case_id, run_id),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM dispute_cases WHERE run_id=%s AND mold=%s"
            + (" FOR UPDATE" if lock else ""),
            (run_id, str(ref)),
        ).fetchone()
    if row is None:
        raise Problem(404, "dispute_case_missing", "Dispute case was not found.")
    return row


def list_cases(conn, run_id, status=None):
    if status:
        return conn.execute(
            "SELECT * FROM dispute_cases WHERE run_id=%s AND status=%s ORDER BY mold",
            (run_id, status),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM dispute_cases WHERE run_id=%s ORDER BY mold", (run_id,),
    ).fetchall()


def mark_pending(conn, case_id, reason, decision, version):
    conn.execute(
        """UPDATE dispute_cases
           SET status='pending', reason=%s, winner_lens=NULL, rate_version=%s,
               decision=%s, block_id=NULL, updated_at=now()
           WHERE id=%s""",
        (reason, version, Jsonb(decision), case_id),
    )


def mark_waiting_block(conn, case_id, reason, winner, decision, version):
    conn.execute(
        """UPDATE dispute_cases
           SET status='waiting_block', reason=%s, winner_lens=%s, rate_version=%s,
               decision=%s, updated_at=now()
           WHERE id=%s""",
        (reason, winner, version, Jsonb(decision), case_id),
    )


def mark_scheduled(conn, case_id, block_id, reason, winner, decision, version):
    conn.execute(
        """UPDATE dispute_cases
           SET status='scheduled', reason=%s, winner_lens=%s, rate_version=%s,
               decision=%s, block_id=%s, updated_at=now()
           WHERE id=%s""",
        (reason, winner, version, Jsonb(decision), block_id, case_id),
    )


def save_retest_event(conn, case_id, run_id, actor_id, key, lens, readings,
                      classification, consistent):
    return conn.execute(
        """INSERT INTO dispute_retests(id, case_id, run_id, idempotency_key, actor_id,
                                        lens, readings, classification, consistent)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (case_id, idempotency_key) DO NOTHING
           RETURNING *""",
        (uuid4(), case_id, run_id, key, actor_id, lens,
         Jsonb(readings), Jsonb(classification), consistent),
    ).fetchone()


def get_retest_by_key(conn, case_id, key):
    if not key:
        return None
    return conn.execute(
        "SELECT * FROM dispute_retests WHERE case_id=%s AND idempotency_key=%s",
        (case_id, key),
    ).fetchone()


def apply_retest_result(conn, case_id, retest_snapshot, classification, consistent,
                        winner_lens):
    """Persist the retest outcome; agreement closes the case and freezes the
    accepted (more accurate lens) reading and the closure timestamp."""
    if consistent:
        conn.execute(
            """UPDATE dispute_cases
               SET status='closed', retest=%s, accepted_lens=%s,
                   accepted_phase=%s, accepted_reading=%s, closed_at=now(),
                   updated_at=now()
               WHERE id=%s""",
            (Jsonb(retest_snapshot), winner_lens,
             classification["predicted"], Jsonb(retest_snapshot["readings"]), case_id),
        )
    else:
        conn.execute(
            """UPDATE dispute_cases
               SET status='mismatch', retest=%s, updated_at=now()
               WHERE id=%s""",
            (Jsonb(retest_snapshot), case_id),
        )
