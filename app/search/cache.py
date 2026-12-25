"""Persistent TTL cache of public provider results; never cache errors."""
import hashlib
import json
import time
import threading
from contextlib import contextmanager

from app.core.logging import logger
from app.models.domain import NormalizedPaper


# Fixed stripes avoid a lock-per-query memory leak. Same-process duplicate
# requests share one cache fill. Different Render instances remain independent.
_LOCKS = [threading.Lock() for _ in range(64)]

class SearchCache:
    def __init__(self, ttl=3600):
        self.ttl = ttl

    @staticmethod
    def key(provider, query, limit):
        return hashlib.sha256(json.dumps(["v1", provider, " ".join(query.lower().split()), limit]).encode()).hexdigest()

    @contextmanager
    def single_flight(self, provider, query, limit):
        lock = _LOCKS[int(self.key(provider, query, limit)[:8], 16) % len(_LOCKS)]
        if not lock.acquire(timeout=25):
            from app.search.resilience import ProviderError
            raise ProviderError("cache_fill_busy")
        try:
            yield
        finally:
            lock.release()

    def get(self, provider, query, limit):
        from app.db.base import SessionLocal
        from app.db.models import ScholarlySearchCache
        try:
            with SessionLocal() as db:
                row = db.get(ScholarlySearchCache, self.key(provider, query, limit))
                if row and row.expires_at > time.time():
                    return [NormalizedPaper.model_validate(p) for p in json.loads(row.payload)]
        except Exception:
            logger.warning("Scholarly cache read failed; continuing uncached")
        return None

    def put(self, provider, query, limit, papers):
        if not papers:
            return
        from app.db.base import SessionLocal
        from app.db.models import ScholarlySearchCache
        try:
            payload = []
            for paper in papers:
                row = paper.model_dump(mode="json")
                row["provenance"].pop("query", None)
                payload.append(row)
            values = dict(cache_key=self.key(provider, query, limit), payload=json.dumps(payload),
                          expires_at=time.time() + self.ttl)
            with SessionLocal() as db:
                dialect = db.get_bind().dialect.name
                if dialect == "postgresql":
                    from sqlalchemy.dialects.postgresql import insert
                elif dialect == "sqlite":
                    from sqlalchemy.dialects.sqlite import insert
                else:
                    return
                # Atomic upsert is safe across workers; expired rows are removed.
                stmt = insert(ScholarlySearchCache).values(**values)
                db.execute(stmt.on_conflict_do_update(index_elements=["cache_key"],
                    set_={"payload": stmt.excluded.payload, "expires_at": stmt.excluded.expires_at}))
                db.query(ScholarlySearchCache).filter(ScholarlySearchCache.expires_at <= time.time()).delete()
                db.commit()
        except Exception:
            logger.warning("Scholarly cache write failed; continuing uncached")
