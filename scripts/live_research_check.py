"""Bounded opt-in end-to-end API checks. Uses an existing test-account JWT.

Example:
 RIA_TOKEN=... python scripts/live_research_check.py --base-url https://your-api.example \
   --query "Research question" --query "Second distinct question" --execute
Each query consumes actual provider quota. Never treat these as real customers.
"""
import argparse
import json
import os
import time
import uuid
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor

import requests


def run(base, token, query):
    headers = {"Authorization": f"Bearer {token}"}
    started = time.monotonic()
    with requests.Session() as session:
        def request(method, path, **kwargs):
            r = session.request(method, base + path, headers=headers, timeout=20,
                                allow_redirects=False, **kwargs)
            r.raise_for_status()
            return r.json()
        job = request("POST", "/research", json={"query": query, "idempotency_key": str(uuid.uuid4())})
        submit = time.monotonic() - started
        jid = job["job_id"]
        deadline = started + 420
        while time.monotonic() < deadline:
            job = request("GET", f"/jobs/{jid}")
            if job["status"] in ("COMPLETED", "FAILED", "CANCELLED"):
                output = {"job_id": jid, "status": job["status"], "submit_seconds": round(submit, 3),
                          "client_observed_seconds": round(time.monotonic() - started, 3),
                          "server_queue_seconds": job.get("queue_seconds"),
                          "server_end_to_end_seconds": job.get("end_to_end_seconds")}
                if job["status"] == "COMPLETED":
                    report = request("GET", f"/sessions/{job['session_id']}")
                    data = report.get("result_data") or {}
                    output.update({"papers": len(data.get("papers", [])), "evidence": len(data.get("evidence_registry", [])),
                                   "claims": len(data.get("claims", [])), "grounding": data.get("grounding_status"),
                                   "findings": len(data.get("cross_paper_findings", []) or []),
                                   "sufficiency": data.get("sufficiency_evaluation")})
                return output
            time.sleep(4)
        return {"job_id": jid, "status": "CLIENT_TIMEOUT", "client_observed_seconds": round(time.monotonic()-started, 3)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--query", action="append", required=True)
    parser.add_argument("--execute", action="store_true", help="Explicitly authorize actual research API calls and provider quota use")
    args = parser.parse_args()
    if not args.execute or not 1 <= len(args.query) <= 2 or len(set(args.query)) != len(args.query):
        parser.error("Use --execute with one or two distinct questions, only within your confirmed free quota.")
    parsed = urlparse(args.base_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        parser.error("Provide the HTTPS API base URL without credentials or query parameters.")
    token = os.getenv("RIA_TOKEN")
    if not token:
        parser.error("Set RIA_TOKEN to an existing test-account JWT. Never commit it.")
    with ThreadPoolExecutor(max_workers=len(args.query)) as pool:
        futures = [pool.submit(run, args.base_url.rstrip("/"), token, q) for q in args.query]
        results = []
        for future in futures:
            try:
                results.append(future.result())
            except requests.RequestException as exc:
                results.append({"status": "HTTP_OR_TRANSPORT_ERROR", "error_type": type(exc).__name__,
                                "http_status": exc.response.status_code if exc.response is not None else None})
    print(json.dumps({"workload": "controlled synthetic queries through the live API", "jobs": results}, indent=2))
    return 0 if all(r["status"] == "COMPLETED" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
