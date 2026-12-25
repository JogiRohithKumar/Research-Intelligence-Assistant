"""Offline fault injection; these are not real provider or customer measurements."""
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch, Mock

import pytest
import requests

from app.search.resilience import ProviderGate, ProviderError
from app.search.engine import ResearchSearchEngine
from app.search.cache import SearchCache
from app.search.query_planner import QueryPlanner
from app.search.public_providers import SemanticScholarProvider, CrossrefProvider
from app.models.domain import NormalizedPaper

def response(code, headers=None):
    r = requests.Response()
    r.status_code = code
    r.headers.update(headers or {})
    return r

def test_429_retry_after_opens_circuit_without_extra_requests():
    gate = ProviderGate("test", 0)
    with patch("requests.get", return_value=response(429, {"Retry-After": "90"})) as get:
        for reason in ("http_429", "circuit_open"):
            with pytest.raises(ProviderError, match=reason):
                gate.request("https://example.invalid", params={}, headers={}, timeout=0.1)
        assert get.call_count == 1
        assert gate.open_until - time.monotonic() > 89

def test_transient_failure_retries_once():
    gate = ProviderGate("test", 0)
    with patch("requests.get", side_effect=[response(503), response(200)]) as get:
        with patch("app.search.resilience.time.sleep"):
            assert gate.request("https://example.invalid", params={}, headers={}, timeout=0.1).status_code == 200
        assert get.call_count == 2

def test_parallel_calls_serialized_and_paced():
    gate = ProviderGate("test", 0.025)
    starts = []
    def fake(*a, **kw):
        starts.append(time.monotonic())
        time.sleep(0.01)
        return response(200)
    with patch("requests.get", side_effect=fake):
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: gate.request("https://example.invalid", params={}, headers={}, timeout=1), range(3)))
    assert len(starts) == 3
    assert min(b-a for a,b in zip(starts, starts[1:])) >= 0.024

class Provider:
    def __init__(self, name, papers=None, error=None):
        self.name, self.papers, self.error = name, papers or [], error
    def is_available(self): return True
    def search(self, query, limit):
        if self.error: raise self.error
        return self.papers

def paper():
    return NormalizedPaper(id="p1", title="Language model reasoning", abstract="Language model reasoning evaluations on arithmetic.")

def test_fallback_and_distinct_empty_states():
    down = Provider("arxiv", error=ProviderError("http_429"))
    empty = Provider("other")
    backup = Provider("backup", [paper()])
    assert ResearchSearchEngine([down, backup]).search("language model reasoning")["telemetry"]["retrieval_status"] == "retrieved"
    assert ResearchSearchEngine([down]).search("language model reasoning")["telemetry"]["retrieval_status"] == "provider_failure"
    assert ResearchSearchEngine([down, empty]).search("language model reasoning")["telemetry"]["retrieval_status"] == "incomplete_search"
    assert ResearchSearchEngine([empty]).search("language model reasoning")["telemetry"]["retrieval_status"] == "no_relevant_results"

def test_compound_query_targets_reasoning_and_factual_accuracy():
    q = "Do larger language models consistently outperform smaller language models in reasoning tasks, and does increasing parameter count guarantee improved factual accuracy and reduced hallucinations?"
    plan = QueryPlanner().plan(q)
    assert "reasoning" in plan.primary_query
    assert "factual accuracy" in " ".join(plan.alternative_queries)
    assert "language model" in plan.primary_query
    assert len(plan.primary_query.split()) <= 4

def test_cache_persists_across_instances_and_expires(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db.models import ScholarlySearchCache
    from app.db import base
    engine = create_engine(f"sqlite:///{tmp_path/'cache.db'}")
    ScholarlySearchCache.__table__.create(engine)
    monkeypatch.setattr(base, "SessionLocal", sessionmaker(bind=engine))
    cache = SearchCache(ttl=1)
    cache.put("arxiv", "language model reasoning", 5, [paper()])
    assert SearchCache().get("arxiv", "language model reasoning", 5)[0].paper_id == "p1"
    assert cache.get("other", "language model reasoning", 5) is None
    with patch("app.search.cache.time.time", return_value=time.time()+2):
        assert cache.get("arxiv", "language model reasoning", 5) is None

def test_semantic_and_crossref_normalize_only_abstracts():
    s = Mock()
    s.json.return_value = {"data":[{"paperId":"abc", "title":"A", "abstract":"Actual abstract", "authors": [{"name":"A"}], "externalIds":{"ArXiv":"1234.5678"}}, {"paperId":"def","title":"No abstract"}]}
    with patch("app.search.public_providers.SEMANTIC_GATE.request", return_value=s):
        papers = SemanticScholarProvider().search("test")
    assert len(papers) == 1 and papers[0].paper_id == "arxiv:1234.5678"
    c = Mock()
    c.json.return_value = {"message":{"items":[{"DOI":"10.1/test","title":["Test"],"abstract":"<jats:p>Measured result</jats:p>","published":{"date-parts":[[2020]]}}]}}
    with patch("app.search.public_providers.CROSSREF_GATE.request", return_value=c):
        papers = CrossrefProvider().search("test")
    assert papers[0].abstract == "Measured result" and papers[0].year == 2020

def test_report_does_not_call_provider_failure_no_literature():
    from app.graph.research_graph import report_node
    unavailable = report_node({"papers": [], "retrieval_telemetry":{"retrieval_status":"provider_failure"}})
    assert unavailable["execution_status"] == "failed"
    assert "provider errors" in unavailable["report"]
    empty = report_node({"papers": [], "retrieval_telemetry":{"retrieval_status":"no_relevant_results"}})
    assert empty["execution_status"] == "completed"
    assert empty["consensus_synthesis"]["consensus_status"] == "INSUFFICIENT_EVIDENCE"
