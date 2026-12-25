"""Read-only inspection of stored job outcomes. Run against an authorized database.
No queries submitted to research providers. Reports no individual user or query data.
"""
import argparse
import json
from datetime import datetime, timedelta, timezone
import math

from sqlalchemy import create_engine, text
import os


def quantile(values, q):
    return round(sorted(values)[max(0, math.ceil(len(values)*q)-1)], 3) if values else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=int, default=24)
    args = parser.parse_args()
    if not 1 <= args.hours <= 168:
        parser.error("hours must be between 1 and 168")
    url = os.environ.get("DATABASE_URL")
    if not url:
        parser.error("Set DATABASE_URL securely; never commit credentials.")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql":
        parser.error("This operational report expects PostgreSQL.")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with engine.connect() as conn:
        rows = list(conn.execute(text("""
            SELECT j.status, j.created_at, j.started_at, j.completed_at, r.result_json
            FROM research_jobs j LEFT JOIN reports r ON r.run_id = j.run_id
            WHERE j.created_at >= :start AND j.created_at < :end
        """), {"start": now-timedelta(hours=args.hours), "end": now}).mappings())
    done = [r for r in rows if r["status"] in ("COMPLETED", "FAILED", "CANCELLED")]
    grounded, latency = 0, []
    failures, ungrounded = 0, 0
    for r in done:
        if r["status"] != "COMPLETED":
            failures += 1
            continue
        try:
            result = json.loads(r["result_json"] or "{}")
        except (ValueError, TypeError):
            result = {}
        valid = bool(result.get("papers") and result.get("evidence_registry") and
                     any(c.get("support_status") == "SUPPORTED" for c in result.get("claims", [])))
        if valid:
            grounded += 1
            if r["completed_at"] and r["created_at"]:
                latency.append((r["completed_at"]-r["created_at"]).total_seconds())
        else:
            ungrounded += 1
    print(json.dumps({"window_hours": args.hours, "jobs_submitted": len(rows),
                      "terminal_jobs": len(done), "grounded_jobs": grounded,
                      "completed_without_verified_claims": ungrounded, "failed_or_cancelled": failures,
                      "grounded_jobs_per_hour": round(grounded/args.hours, 3),
                      "grounded_latency_sample_count": len(latency),
                      "grounded_latency_p50_seconds": quantile(latency,.5),
                      "grounded_latency_p95_seconds": quantile(latency,.95),
                      "note": "Includes live test jobs; not unique users or independent factual accuracy. Does not measure uptime."}, indent=2))

if __name__ == "__main__":
    main()
