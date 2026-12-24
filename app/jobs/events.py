"""
Real-Time Server-Sent Events (SSE) Event Bus for Research Intelligence Assistant V2.
Streams authentic backend execution events without simulated timers or fake progress.
Enforces data sanitization so secrets, environment variables, and credentials are never emitted.
"""

import asyncio
import json
import time
import threading
import uuid
from collections import defaultdict, OrderedDict
from typing import Any, AsyncGenerator, Dict, List, Optional

from app.core.logging import SECRET_PATTERNS, logger


def sanitize_event_payload(payload: Any) -> Any:
    """Recursively scrubs strings for secret patterns and sensitive infrastructure keys."""
    if isinstance(payload, str):
        sanitized = payload
        for pattern in SECRET_PATTERNS:
            if pattern.groups >= 3:
                sanitized = pattern.sub(r"\1***REDACTED***\3", sanitized)
            elif pattern.groups == 1:
                sanitized = pattern.sub(r"\1***REDACTED***", sanitized)
            else:
                sanitized = pattern.sub("***REDACTED***", sanitized)
        return sanitized
    elif isinstance(payload, dict):
        scrubbed = {}
        for k, v in payload.items():
            # Block sensitive internal metadata keys
            if k.lower() in {"gemini_api_key", "password", "hashed_password", "jwt_secret_key", "secret"}:
                continue
            scrubbed[k] = sanitize_event_payload(v)
        return scrubbed
    elif isinstance(payload, list):
        return [sanitize_event_payload(item) for item in payload]
    return payload


class JobEventBus:
    """
    Per-job event bus broadcasting real execution transitions to SSE subscribers.
    Maintains bounded event history per job to support reconnecting clients.
    """

    def __init__(self):
        self._subscribers = defaultdict(list)
        self._event_history = OrderedDict()
        self._lock = threading.RLock()

    async def publish(self, job_id, event_type, data=None):
        self.publish_sync(job_id, event_type, data)

    def publish_sync(self, job_id, event_type, data=None):
        record = {"id": f"{job_id}_{uuid.uuid4().hex}", "job_id": job_id,
                  "event": event_type, "data": sanitize_event_payload(data or {}),
                  "timestamp": time.time()}
        with self._lock:
            history = self._event_history.setdefault(job_id, [])
            self._event_history.move_to_end(job_id)
            history.append(record)
            del history[:-50]
            while len(self._event_history) > 256:
                self._event_history.popitem(last=False)
            for loop, queue in self._subscribers.get(job_id, []):
                try:
                    loop.call_soon_threadsafe(self._offer, queue, record)
                except RuntimeError:
                    pass

    @staticmethod
    def _offer(queue, record):
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(record)

    def get_history(self, job_id):
        with self._lock:
            return list(self._event_history.get(job_id, []))

    async def subscribe(self, job_id, last_event_id=None):
        queue = asyncio.Queue(maxsize=64)
        subscriber = (asyncio.get_running_loop(), queue)
        terminal = {"research_completed", "research_failed", "research_cancelled"}
        with self._lock:
            self._subscribers[job_id].append(subscriber)
            prior = list(self._event_history.get(job_id, []))
        try:
            if last_event_id:
                index = next((i for i, ev in enumerate(prior) if ev["id"] == last_event_id), -1)
                if index >= 0:
                    if prior[index]["event"] in terminal:
                        return
                    prior = prior[index + 1:]
            for ev in prior:
                yield {"id": ev["id"], "event": ev["event"], "data": json.dumps(ev["data"])}
                if ev["event"] in terminal:
                    return
            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield {"id": ev["id"], "event": ev["event"], "data": json.dumps(ev["data"])}
                    if ev["event"] in terminal:
                        return
                except asyncio.TimeoutError:
                    yield {"event": "ping", "data": json.dumps({"timestamp": time.time()})}
        finally:
            with self._lock:
                self._subscribers[job_id].remove(subscriber)
                if not self._subscribers[job_id]:
                    self._subscribers.pop(job_id, None)


# Global event bus singleton
job_event_bus = JobEventBus()
