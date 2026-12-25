"""
Background Job Execution Engine for Research Intelligence Assistant V2.
Manages asynchronous LangGraph execution outside the HTTP request lifecycle,
enforcing concurrency limits, idempotency deduplication, and safe cancellation.
"""

import hashlib
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from sqlalchemy import text
from typing import Any, Dict, Optional

def utc_now():
    return datetime.now(timezone.utc)

from app.core.config import get_settings
from app.core.correlation import set_job_context
from app.core.exceptions import AuthorizationError, ConflictError, ResourceNotFoundError
from app.core.logging import logger
from app.core.metrics import metrics
from app.db.base import SessionLocal
from app.db.models import (
    ReportModel,
    ResearchIterationModel,
    ResearchJob,
    ResearchRun,
    ResearchSession,
    User,
)
from app.graph.research_graph import research_graph
from app.jobs.events import job_event_bus
from app.services.llm_service import research_provider_budget

settings = get_settings()


class ScholarlyRetrievalUnavailable(RuntimeError):
    pass


class JobManager:
    """Thread-safe background research job orchestrator."""

    def __init__(self):
        self._executor = ThreadPoolExecutor(
            max_workers=settings.MAX_CONCURRENT_RESEARCH_JOBS_GLOBAL,
            thread_name_prefix="research_worker"
        )
        self._cancellation_flags: Dict[str, bool] = {}
        self._active_jobs_lock = threading.RLock()
        self._scheduled = set()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._dispatcher = None

    def _admission_lock(self, db):
        # Same transaction-scoped lock on all PostgreSQL processes, including
        # overlapping deployments. The local lock covers SQLite development.
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(72468193)"))

    def start(self):
        with self._active_jobs_lock:
            if self._dispatcher and self._dispatcher.is_alive():
                return
            self._ensure_executor()
            self._stop.clear()
            self._dispatcher = threading.Thread(target=self._dispatch_loop, daemon=True, name="research_dispatch")
            self._dispatcher.start()
            self._wake.set()

    def _dispatch_loop(self):
        while not self._stop.is_set():
            self._wake.clear()
            delay = None
            try:
                with SessionLocal() as db:
                    rows = db.query(ResearchJob.id, ResearchJob.session_id, ResearchJob.user_id,
                                    ResearchSession.original_query).join(ResearchSession).filter(
                        ResearchJob.status == "QUEUED"
                    ).order_by(ResearchJob.created_at, ResearchJob.id).limit(
                        settings.MAX_QUEUED_RESEARCH_JOBS + settings.MAX_CONCURRENT_RESEARCH_JOBS_GLOBAL
                    ).all()
                with self._active_jobs_lock:
                    local_work = bool(self._scheduled)
                if local_work:
                    delay = 15
                    self.recover_stale_jobs()
                if rows:
                    delay = 10  # only poll while durable work is waiting
                    if not local_work:
                        self.recover_stale_jobs()
                    with self._active_jobs_lock:
                        available = settings.MAX_CONCURRENT_RESEARCH_JOBS_GLOBAL - len(self._scheduled)
                        for row in rows:
                            if available <= 0 or self._stop.is_set():
                                break
                            if row.id in self._scheduled:
                                continue
                            self._scheduled.add(row.id)
                            try:
                                future = self._executor.submit(self._execute_worker, *tuple(row))
                                future.add_done_callback(lambda f, jid=row.id: self._worker_done(jid, f))
                                available -= 1
                            except Exception:
                                self._scheduled.discard(row.id)
                                raise
            except Exception as exc:
                logger.warning("Durable dispatcher temporarily unavailable (%s)", type(exc).__name__)
                delay = 15
            self._wake.wait(delay)

    def _worker_done(self, job_id, future):
        with self._active_jobs_lock:
            self._scheduled.discard(job_id)
        if not future.cancelled() and future.exception():
            logger.warning("Background job %s ended with an error", job_id)
        # Wake on completion; capacity-only returns use the delayed retry.
        if not future.cancelled() and (future.exception() or (future.result() or {}).get("status") != "QUEUED"):
            self._wake.set()


    def submit_job(
        self,
        query: str,
        user: User,
        session_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        sync: bool = False
    ) -> Dict[str, Any]:
        """
        Validates concurrency, enforces idempotency, enqueues background worker,
        and returns durable job metadata.
        """
        self.recover_stale_jobs()
        db = SessionLocal()
        self._active_jobs_lock.acquire()
        try:
            self._admission_lock(db)
            # 1. Idempotency Check: return existing active job if key was previously submitted
            query = query.strip()
            if idempotency_key:
                existing_key_job = db.query(ResearchJob).filter(
                    ResearchJob.user_id == user.id,
                    ResearchJob.idempotency_key == idempotency_key
                ).first()
                if existing_key_job:
                    logger.info(f"Duplicate request detected via idempotency key='{idempotency_key}', returning job='{existing_key_job.id}'")
                    return self._job_to_dict(existing_key_job)

            # Deduplicate before rejecting on capacity.
            duplicate_active = db.query(ResearchJob).filter(
                ResearchJob.user_id == user.id,
                ResearchJob.status.in_(["QUEUED", "RUNNING"])
            ).join(ResearchSession).filter(ResearchSession.original_query == query.strip()).first()
            if duplicate_active:
                return self._job_to_dict(duplicate_active)

            active_global = db.query(ResearchJob).filter(
                ResearchJob.status.in_(["QUEUED", "RUNNING"])
            ).count()
            if active_global >= settings.MAX_CONCURRENT_RESEARCH_JOBS_GLOBAL + settings.MAX_QUEUED_RESEARCH_JOBS:
                raise ConflictError("Research queue is full. Please retry shortly.")
            active_user = db.query(ResearchJob).filter(
                ResearchJob.user_id == user.id,
                ResearchJob.status.in_(["QUEUED", "RUNNING"])
            ).count()
            if active_user >= settings.MAX_CONCURRENT_RESEARCH_JOBS_PER_USER:
                raise ConflictError("You have reached the maximum allowed concurrent active research jobs.")

            # 4. Resolve or create ResearchSession
            if session_id:
                session = db.query(ResearchSession).filter(ResearchSession.id == session_id).first()
                if session:
                    if session.user_id != user.id:
                        raise AuthorizationError("Access denied: You do not own this research session.")
                    if db.query(ResearchJob).filter(
                        ResearchJob.session_id == session.id,
                        ResearchJob.status.in_(["QUEUED", "RUNNING"])
                    ).first():
                        raise ConflictError("This session already has an active job.")
                    session.original_query = query
                    session.status = "QUEUED"
                else:
                    session = ResearchSession(
                        id=session_id,
                        user_id=user.id,
                        title=query[:100],
                        original_query=query,
                        status="QUEUED"
                    )
                    db.add(session)
            else:
                query_hash = hashlib.sha256(query.encode("utf-8")).hexdigest()[:8]
                resolved_session_id = f"thread_{query_hash}_{uuid.uuid4().hex[:12]}"
                session = ResearchSession(
                    id=resolved_session_id,
                    user_id=user.id,
                    title=query[:100],
                    original_query=query,
                    status="QUEUED"
                )
                db.add(session)

            # 5. Create ResearchJob record
            job_id = f"job_{uuid.uuid4().hex[:12]}"
            job = ResearchJob(
                id=job_id,
                user_id=user.id,
                session_id=session.id,
                status="QUEUED",
                idempotency_key=idempotency_key,
                created_at=utc_now()
            )
            db.add(job)
            db.commit()
            db.refresh(job)

            metrics.record_job_lifecycle("QUEUED")
            logger.info(f"Created research job='{job_id}' for session='{session.id}', user='{user.id}'")

            response = self._job_to_dict(job)
            args = (job_id, session.id, user.id, query)
        finally:
            db.close()
            self._active_jobs_lock.release()

        # Synchronous mode is for local tests; production always queues.
        if sync and not settings.is_production():
            return self._execute_worker(*args)
        self.start()
        self._wake.set()
        return response

    def _execute_worker(self, job_id: str, session_id: str, user_id: str, query: str) -> Dict[str, Any]:
        """Background thread execution worker for LangGraph research workflow."""
        start_time = time.time()
        set_job_context(job_id=job_id, session_id=session_id, user_id=user_id)
        db = SessionLocal()

        try:
            # Atomic claim: cancelled, already claimed or terminal jobs never execute.
            with self._active_jobs_lock:
                self._admission_lock(db)
                if db.query(ResearchJob).filter(ResearchJob.status == "RUNNING").count() >= settings.MAX_CONCURRENT_RESEARCH_JOBS_GLOBAL:
                    return {"status": "QUEUED", "job_id": job_id}
                claimed = db.query(ResearchJob).filter(
                    ResearchJob.id == job_id, ResearchJob.status == "QUEUED"
                ).update({"status": "RUNNING", "started_at": utc_now()}, synchronize_session=False)
                if claimed != 1:
                    db.rollback()
                    return {"status": "not_claimed", "job_id": job_id}
                db.query(ResearchSession).filter(ResearchSession.id == session_id).update(
                    {"status": "RUNNING"}, synchronize_session=False)
                db.commit()
            # Never hold a DB transaction or connection during network/LLM work.
            db.close()

            metrics.record_job_lifecycle("RUNNING")
            job_event_bus.publish_sync(job_id, "research_started", {
                "session_id": session_id,
                "query": query,
                "timestamp": time.time()
            })

            # Check for cancellation before execution
            if self._is_cancelled(job_id):
                return {"status": "CANCELLED", "job_id": job_id}

            # Construct initial state with user-partitioned checkpoint thread_id
            checkpoint_thread_id = f"usr_{user_id}:sess_{session_id}:job_{job_id}"
            config = {"configurable": {"thread_id": checkpoint_thread_id}}
            initial_state = {
                "query": query,
                "search_query": None,
                "thread_id": session_id,
                "retry_count": 0,
                "execution_status": "in_progress",
                "supervisor": None,
                "search_plan": None,
                "papers": [],
                "retrieved_documents": [],
                "evidence_registry": [],
                "claims": [],
                "grounded_summary": "",
                "insufficient_evidence_aspects": [],
                "citation_verification": None,
                "grounding_status": "UNGROUNDED",
                "summaries": [],
                "citations": [],
                "verification": None,
                "gaps": None,
                "intelligence": None,
                "cross_paper_findings": [],
                "study_comparisons": [],
                "contradiction_findings": [],
                "evidence_strength": None,
                "research_gaps": [],
                "consensus_synthesis": None,
                "current_iteration": 1,
                "max_iterations": settings.MAX_RESEARCH_LOOP_ITERATIONS,
                "loop_state": None,
                "active_targeted_query": None,
                "sufficiency_evaluation": None,
                "actionable_gaps": [],
                "research_decision": None,
                "iterations_history": [],
                "report": "",
                "final_report": None,
                "agent_logs": [],
                "errors": []
            }

            # Execute graph
            with research_provider_budget(settings.MAX_RESEARCH_BUDGET_CALLS, settings.MAX_RESEARCH_TIMEOUT_SECONDS):
                result = research_graph.invoke(initial_state, config=config)

            # Lock the durable state before publishing a result. A cancellation
            # or stale-job recovery in another process must not be overwritten.
            job = db.query(ResearchJob).filter(ResearchJob.id == job_id).with_for_update().first()
            if not job or job.status != "RUNNING" or self._is_cancelled(job_id):
                db.rollback()
                return {"status": "not_running", "job_id": job_id}

            if (result.get("retrieval_telemetry") or {}).get("retrieval_status") in {"provider_failure", "incomplete_search"} and not result.get("papers"):
                raise ScholarlyRetrievalUnavailable("Scholarly retrieval is temporarily unavailable.")
            if result.get("execution_status") != "completed" or not result.get("report"):
                raise RuntimeError("Research pipeline stopped before producing a report.")

            # Execution successful: Persist durable results
            duration = round(time.time() - start_time, 2)
            run_id = f"run_{uuid.uuid4().hex[:12]}"
            research_run = ResearchRun(
                id=run_id,
                session_id=session_id,
                user_id=user_id,
                iteration_count=result.get("current_iteration", 1),
                status="COMPLETED",
                grounding_status=result.get("grounding_status", "UNGROUNDED"),
                created_at=utc_now(),
                completed_at=utc_now()
            )
            db.add(research_run)
            db.flush()

            # Persist iterations
            iterations = result.get("iterations_history") or []
            for it in iterations:
                it_record = ResearchIterationModel(
                    id=f"iter_{uuid.uuid4().hex[:12]}",
                    run_id=run_id,
                    iteration_number=it.get("iteration", 1),
                    query_used=it.get("query_used", query),
                    papers_count=it.get("new_papers_count", 0),
                    evidence_count=it.get("new_evidence_count", 0),
                    sufficiency_status=it.get("sufficiency_status"),
                    created_at=utc_now()
                )
                db.add(it_record)

            # Persist Report
            report_md = result.get("report") or result.get("grounded_summary") or ""
            evidence_strength = result.get("evidence_strength", {})
            rating = evidence_strength.get("rating") if isinstance(evidence_strength, dict) else str(evidence_strength)

            # Safely serialize result JSON for instantaneous reloading
            try:
                serializable_result = json.dumps(result, default=str)
            except Exception:
                serializable_result = None

            report = ReportModel(
                id=f"rep_{uuid.uuid4().hex[:12]}",
                session_id=session_id,
                user_id=user_id,
                run_id=run_id,
                markdown_content=report_md,
                evidence_strength=rating,
                claims_count=len(result.get("claims", [])),
                citations_count=len(result.get("citations", [])),
                result_json=serializable_result,
                created_at=utc_now()
            )
            db.add(report)

            # Update Job and Session status
            job = db.query(ResearchJob).filter(ResearchJob.id == job_id).first()
            if job:
                job.run_id = run_id
                job.status = "COMPLETED"
                job.completed_at = utc_now()
                job.duration_seconds = duration
                job.progress_percent = 100

            session = db.query(ResearchSession).filter(ResearchSession.id == session_id).first()
            if session:
                session.status = "COMPLETED"
                session.updated_at = utc_now()

            db.commit()

            metrics.record_job_lifecycle("COMPLETED", duration)
            job_event_bus.publish_sync(job_id, "research_completed", {
                "job_id": job_id,
                "session_id": session_id,
                "run_id": run_id,
                "duration_seconds": duration,
                "status": "COMPLETED",
                "claims_count": len(result.get("claims", [])),
                "citations_count": len(result.get("citations", []))
            })

            logger.info(f"Research job='{job_id}' completed successfully in {duration}s")
            return result

        except Exception as err:
            duration = round(time.time() - start_time, 2)
            logger.error(f"Research job='{job_id}' failed: {err}", exc_info=True)

            try:
                db.rollback()
                job = db.query(ResearchJob).filter(ResearchJob.id == job_id).with_for_update().first()
                if not job or job.status != "RUNNING":
                    db.rollback()
                    return {"status": "not_running", "job_id": job_id}
                if job:
                    job.status = "FAILED"
                    job.completed_at = utc_now()
                    job.error_message = ("Scholarly providers are temporarily unavailable. Please retry later."
                                         if isinstance(err, ScholarlyRetrievalUnavailable) else
                                         "Research execution failed before a complete report was available.")
                    job.error_code = "retrieval_unavailable" if isinstance(err, ScholarlyRetrievalUnavailable) else "execution_error"
                    job.duration_seconds = duration

                session = db.query(ResearchSession).filter(ResearchSession.id == session_id).first()
                if session:
                    session.status = "FAILED"
                    session.updated_at = utc_now()

                db.commit()
            except Exception as dberr:
                logger.error(f"Failed to persist job failure state to database: {dberr}")
                metrics.record_database_failure()

            metrics.record_job_lifecycle("FAILED", duration)
            job_event_bus.publish_sync(job_id, "research_failed", {
                "job_id": job_id,
                "session_id": session_id,
                "error": "Scholarly providers are temporarily unavailable. Please retry later." if isinstance(err, ScholarlyRetrievalUnavailable) else "Research execution encountered an unrecoverable failure",
                "error_code": "retrieval_unavailable" if isinstance(err, ScholarlyRetrievalUnavailable) else "execution_error"
            })
            raise err

        finally:
            self._cancellation_flags.pop(job_id, None)
            db.close()

    def cancel_job(self, job_id: str, user: User) -> Dict[str, Any]:
        """Safely stops an active research job and persists cancellation state."""
        db = SessionLocal()
        try:
            job = db.query(ResearchJob).filter(ResearchJob.id == job_id).with_for_update().first()
            if not job:
                raise ResourceNotFoundError(f"Research job '{job_id}' not found")
            if job.user_id != user.id:
                raise AuthorizationError("Access denied: You do not own this research job")

            if job.status in ["COMPLETED", "FAILED", "CANCELLED"]:
                return {
                    "job_id": job_id,
                    "status": job.status,
                    "message": f"Job is already {job.status.lower()}"
                }

            # Set in-memory cancellation flag
            if job.status == "RUNNING":
                self._cancellation_flags[job_id] = True

            # Mark state
            job.status = "CANCELLED"
            job.completed_at = utc_now()

            session = db.query(ResearchSession).filter(ResearchSession.id == job.session_id).first()
            if session:
                session.status = "CANCELLED"
                session.updated_at = utc_now()

            db.commit()

            metrics.record_job_lifecycle("CANCELLED")
            job_event_bus.publish_sync(job_id, "research_cancelled", {
                "job_id": job_id,
                "message": "Research job was cancelled by user"
            })

            logger.info(f"Research job='{job_id}' successfully cancelled by user='{user.id}'")
            return {
                "job_id": job_id,
                "status": "CANCELLED",
                "message": "Research job successfully cancelled"
            }
        finally:
            db.close()

    def _is_cancelled(self, job_id: str) -> bool:
        return self._cancellation_flags.get(job_id, False)

    def _handle_cancellation(self, job_id: str, session_id: str, db) -> Dict[str, Any]:
        job = db.query(ResearchJob).filter(ResearchJob.id == job_id).first()
        if job:
            job.status = "CANCELLED"
            job.completed_at = utc_now()
        session = db.query(ResearchSession).filter(ResearchSession.id == session_id).first()
        if session:
            session.status = "CANCELLED"
        db.commit()
        return {"status": "CANCELLED", "job_id": job_id}

    def _job_to_dict(self, job: ResearchJob) -> Dict[str, Any]:
        return {
            "job_id": job.id,
            "session_id": job.session_id,
            "run_id": job.run_id,
            "status": job.status,
            "current_step": job.current_step,
            "progress_percent": job.progress_percent,
            "error_message": job.error_message,
            "error_code": job.error_code,
            "duration_seconds": job.duration_seconds,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "completed_at": job.completed_at
        }

    def recover_stale_jobs(self) -> int:
        """Keep durable queued work; expire only running jobs past a conservative grace period."""
        recovered_count = 0
        with SessionLocal() as db:
            try:
                cutoff = utc_now() - timedelta(seconds=settings.JOB_STALE_GRACE_SECONDS)
                stale_jobs = db.query(ResearchJob).filter(
                    ResearchJob.status == "RUNNING", ResearchJob.started_at < cutoff
                ).with_for_update(skip_locked=True).all()
                for job in stale_jobs:
                    job.status = "FAILED"
                    job.error_code = "PROCESS_INTERRUPTED"
                    job.error_message = "Research execution exceeded the recovery grace period; please retry."
                    job.completed_at = utc_now()
                    db.query(ResearchSession).filter(ResearchSession.id == job.session_id).update(
                        {"status": "FAILED"}, synchronize_session=False)
                    recovered_count += 1
                db.commit()
            except Exception as exc:
                db.rollback()
                logger.error("Failed to recover interrupted jobs (%s)", type(exc).__name__)
        return recovered_count

    def shutdown(self, wait: bool = True) -> None:
        self._stop.set()
        self._wake.set()
        if self._dispatcher:
            self._dispatcher.join(timeout=2)
        self._executor.shutdown(wait=wait, cancel_futures=True)

    def _ensure_executor(self) -> None:
        if getattr(self._executor, "_shutdown", False):
            self._executor = ThreadPoolExecutor(
                max_workers=settings.MAX_CONCURRENT_RESEARCH_JOBS_GLOBAL,
                thread_name_prefix="research_worker"
            )


# Global job manager singleton
job_manager = JobManager()
