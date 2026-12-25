"""Bounded, process-wide admission, retries and circuit breakers for public APIs."""
import random
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

from app.core.metrics import metrics


class ProviderError(RuntimeError):
    """A source could not be searched; never equivalent to an empty search."""


class ProviderGate:
    def __init__(self, name, interval, cooldown=60):
        self.name = name
        self.interval = interval
        self.cooldown = cooldown
        self.lock = threading.Lock()
        self.next_request = 0.0
        self.open_until = 0.0
        self.failures = 0

    def request(self, url, *, params, headers, timeout):
        # Limit lock waiting and attempts; a busy source triggers fallback rather
        # than an unbounded queue. A single lock covers every variant and job.
        if not self.lock.acquire(timeout=min(timeout, 5)):
            raise ProviderError("provider_busy")
        try:
            for attempt in range(2):
                now = time.monotonic()
                if now < self.open_until:
                    raise ProviderError("circuit_open")
                wait = max(0.0, self.next_request - now)
                if wait > 5:
                    raise ProviderError("provider_busy")
                time.sleep(wait)
                self.next_request = time.monotonic() + self.interval
                retry_after = 0.0
                try:
                    response = requests.get(url, params=params, headers=headers, timeout=timeout)
                    response.raise_for_status()
                    self.failures = 0
                    return response
                except requests.RequestException as exc:
                    status = getattr(exc.response, "status_code", None) if exc.response is not None else None
                    retryable = status in (429, 500, 502, 503, 504) or status is None
                    reason = f"http_{status}" if status is not None else "network_error"
                    raw = exc.response.headers.get("Retry-After") if exc.response is not None else None
                    if raw:
                        try:
                            retry_after = max(0.0, float(raw))
                        except ValueError:
                            try:
                                retry_after = max(0.0, (parsedate_to_datetime(raw) - datetime.now(timezone.utc)).total_seconds())
                            except (ValueError, TypeError, OverflowError):
                                pass
                    metrics.record_provider_failure(self.name, reason)
                    self.failures += 1
                    delay = max(retry_after, 2 ** attempt + random.uniform(0, 0.25))
                    # A 429 with no Retry-After should cool down rather than hit
                    # an already throttled shared IP a second time immediately.
                    if status == 429 and not raw:
                        delay = max(delay, self.cooldown)
                    if not retryable or attempt == 1 or delay > 5:
                        self.open_until = time.monotonic() + max(self.cooldown, retry_after)
                        raise ProviderError(reason) from None
                    self.next_request = max(self.next_request, time.monotonic() + delay)
            raise ProviderError("retry_exhausted")
        finally:
            self.lock.release()


ARXIV_GATE = ProviderGate("arxiv", 3.1)
SEMANTIC_GATE = ProviderGate("semantic_scholar", 1.1)
CROSSREF_GATE = ProviderGate("crossref", 1.1)
