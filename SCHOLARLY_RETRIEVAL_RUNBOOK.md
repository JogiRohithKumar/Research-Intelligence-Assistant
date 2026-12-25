# Scholarly retrieval reliability

## Deployment

Single Uvicorn process; the database already enforces global job admission and a bounded queue. Provider gates and identical-query coalescing are process-local: don't increase WEB_CONCURRENCY or horizontally scale without a distributed rate limiter. Keep MAX_CONCURRENT_RESEARCH_JOBS_GLOBAL at 2 or lower until validated. GEMINI_REQUESTS_PER_MINUTE defaults to 10; set it to no more than the actual project quota, and observe daily/token limits separately. SEMANTIC_SCHOLAR_API_KEY is optional (free key access is subject to approval and quotas); SCHOLARLY_CONTACT_EMAIL is optional for Crossref polite pool. No new paid API is required. arXiv, Semantic Scholar and Crossref are queried in order, with fallback when earlier sources fail or yield too few relevant results. Only public metadata with abstracts is used; full text and independent factual accuracy are not implied.

The application creates the new scholarly_search_cache table on startup via create_all. The additive Alembic revision is also available if using migrations. TTL defaults to one hour; cache keys are hashes of provider, query and limit; no private session or user data is cached. Expired rows are cleared during writes. External errors aren't cached as successful empty responses. Do not drop existing tables.

## Validation and monitoring

Before merging, review tests and CI. After deployment verify /health/version matches the commit; /health/readiness must return 200. Submit the same difficult question once through the live UI. Inspect results, citations, exact quotations and Render logs. If retrieval is unavailable, allow cooldown, check provider status and retry later; don't bypass quotas. Distinguish job completion from a useful, grounded result. A grounded result still requires a human evidence audit.

For a controlled one- or two-query live evaluation within confirmed free quota, use scripts/live_research_check.py with an existing test-account token and --execute. It reports per-job elapsed time, supported claims and grounded throughput, not customers or actual independent accuracy. For historical metrics with no new provider requests, set DATABASE_URL securely and run scripts/measure_research_outcomes.py --hours 24. Both scripts exclude failed or ungrounded jobs from useful throughput. Sample uptime using a separately agreed uptime monitor and a defined observation window; readiness samples alone cannot establish long-term availability.

Rollback: redeploy the preceding known commit. The cache table is additive and can remain; do not remove production data as part of a rollback.
