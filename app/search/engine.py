"""
Research Search Engine Orchestrator for Research Intelligence Assistant V2.
Coordinates Query Planning -> Multi-Provider Retrieval -> Deduplication -> Ranking -> Limiting.
"""

import time
from contextlib import nullcontext
from typing import Any, Dict, List, Optional

from app.core.config import get_settings
from app.core.logging import logger
from app.models.domain import NormalizedPaper, SearchPlan
from app.search.arxiv_provider import ArxivSearchProvider
from app.search.base import SearchProvider
from app.search.deduplication import Deduplicator
from app.search.public_providers import SemanticScholarProvider, CrossrefProvider
from app.search.cache import SearchCache
from app.search.query_planner import QueryPlanner, topical_terms, scope_terms
from app.search.ranker import QueryRanker


class ResearchSearchEngine:
    """
    Main orchestration facade for research search and retrieval in Stage 2.
    Guarantees deterministic limits, provenance preservation, and graceful failure handling.
    """

    def __init__(
        self,
        providers: Optional[List[SearchProvider]] = None,
        planner: Optional[QueryPlanner] = None,
        deduplicator: Optional[Deduplicator] = None,
        ranker: Optional[QueryRanker] = None,
    ):
        self.settings = get_settings()
        self.planner = planner or QueryPlanner()
        self.deduplicator = deduplicator or Deduplicator()
        self.ranker = ranker or QueryRanker()

        self.cache = SearchCache(self.settings.SCHOLARLY_CACHE_TTL_SECONDS) if providers is None else None
        if providers is not None:
            self.providers = providers
        else:
            self.providers = [
                ArxivSearchProvider(),
                SemanticScholarProvider(),
                CrossrefProvider(),
            ]

    def search(
        self,
        query: str,
        plan: Optional[SearchPlan] = None,
        limit: Optional[int] = None,
        search_query: Optional[str] = None,
        exclude_paper_ids: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """
        Executes complete search and retrieval workflow for a user research query.
        Returns a dictionary containing 'plan', 'papers', and 'telemetry'.
        """
        start_time = time.perf_counter()
        final_limit = limit or self.settings.MAX_FINAL_RETRIEVAL_PAPERS

        # 1. Query Planning
        if plan is None:
            plan = self.planner.plan(query)

        queries_to_execute = [plan.primary_query]
        if search_query and search_query != query:
            original = topical_terms(query)
            additions = [t for t in topical_terms(search_query) if t not in original]
            if additions:
                scope = scope_terms(query)
                anchored = list(dict.fromkeys(scope + [t for t in original if t not in scope][:2] + additions[:2] + original))[:8]
                queries_to_execute = [' '.join(anchored)]
        for alt in plan.alternative_queries[:self.settings.MAX_SEARCH_VARIANTS]:
            if alt and alt.lower() not in [q.lower() for q in queries_to_execute]:
                queries_to_execute.append(alt)

        # 2. Multi-Provider Retrieval
        all_candidates: List[NormalizedPaper] = []
        provider_telemetry: Dict[str, Any] = {}

        successful_queries = 0
        total_retrieved_raw = 0
        actually_executed = set()
        discarded = 0
        for provider in self.providers:
            p_name = provider.name
            provider_telemetry[p_name] = {"retrieved": 0, "status": "ok", "latency_ms": 0, "successful_queries": 0, "cache_hits": 0}
            p_start = time.perf_counter()

            if not provider.is_available():
                provider_telemetry[p_name]["status"] = "unavailable"
                continue

            provider_retrieved_count = 0
            for q_str in queries_to_execute:
                remaining_total = self.settings.MAX_TOTAL_CANDIDATES - len(all_candidates)
                if remaining_total <= 0:
                    break

                q_limit = min(self.settings.MAX_RESULTS_PER_PROVIDER, remaining_total)
                try:
                    actually_executed.add(q_str)
                    with self.cache.single_flight(p_name, q_str, q_limit) if self.cache else nullcontext():
                        results = self.cache.get(p_name, q_str, q_limit) if self.cache else None
                        if results is None:
                            results = provider.search(query=q_str, limit=q_limit)
                            if self.cache:
                                self.cache.put(p_name, q_str, q_limit, results)
                        else:
                            provider_telemetry[p_name]["cache_hits"] += 1
                    successful_queries += 1
                    provider_telemetry[p_name]["successful_queries"] += 1
                    accepted = results[:q_limit]
                    all_candidates.extend(accepted)
                    total_retrieved_raw += len(accepted)
                    provider_retrieved_count += len(accepted)
                except Exception as p_err:
                    from app.search.resilience import ProviderError
                    reason = str(p_err) if isinstance(p_err, ProviderError) else type(p_err).__name__
                    provider_telemetry[p_name]["status"] = f"error: {reason}"
                    logger.warning("Provider %s failed: %s", p_name, reason)
                    break

            p_latency = int((time.perf_counter() - p_start) * 1000)
            provider_telemetry[p_name]["latency_ms"] = p_latency
            provider_telemetry[p_name]["retrieved"] = provider_retrieved_count

            preliminary = self.ranker.rank(self.deduplicator.deduplicate(all_candidates), plan)
            if sum(p.relevance_score > 0 and p.paper_id not in set(exclude_paper_ids or []) for p in preliminary) >= final_limit:
                break
            # Irrelevant candidates must not consume the entire fallback budget.
            if len(all_candidates) >= self.settings.MAX_TOTAL_CANDIDATES:
                retained = [p for p in preliminary if p.relevance_score > 0 and p.paper_id not in set(exclude_paper_ids or [])]
                discarded += len(all_candidates) - len(retained)
                all_candidates = retained


        # 3. Deduplication
        deduped_candidates = self.deduplicator.deduplicate(all_candidates)
        dedup_count = len(all_candidates) - len(deduped_candidates)

        # 4. Query-Dependent Ranking
        ranked_candidates = self.ranker.rank(deduped_candidates, plan)

        # 5. Result Limiting
        excluded = set(exclude_paper_ids or [])
        relevant_candidates = [p for p in ranked_candidates if p.relevance_score > 0 and p.paper_id not in excluded]
        final_papers = relevant_candidates[:final_limit]
        total_latency_ms = int((time.perf_counter() - start_time) * 1000)

        # Structured Telemetry
        telemetry = {
            "retrieval_status": ("retrieved" if final_papers else
                                 "provider_failure" if not successful_queries else
                                 "incomplete_search" if any(v["status"] != "ok" for v in provider_telemetry.values()) else "no_relevant_results"),
            "query": query,
            "primary_query": queries_to_execute[0],
            "executed_queries": [q for q in queries_to_execute if q in actually_executed],
            "variants_executed": len(actually_executed),
            "raw_candidates_count": total_retrieved_raw,
            "duplicates_removed": dedup_count,
            "ranked_count": len(ranked_candidates),
            "rejected_irrelevant_count": discarded + len(ranked_candidates) - len(relevant_candidates),
            "final_selected_count": len(final_papers),
            "provider_telemetry": provider_telemetry,
            "total_latency_ms": total_latency_ms,
        }

        top_score = final_papers[0].relevance_score if final_papers else 0.0
        logger.info(
            f"SearchEngine completed: raw={total_retrieved_raw}, deduped={len(deduped_candidates)}, "
            f"selected={len(final_papers)}, top_score={top_score}, latency={total_latency_ms}ms"
        )

        return {
            "plan": plan.model_copy(update={"primary_query": queries_to_execute[0], "alternative_queries": queries_to_execute[1:]}),
            "papers": final_papers,
            "telemetry": telemetry,
        }
