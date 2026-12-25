import unittest
from unittest.mock import patch

from app.models.domain import (
    EvidenceChunk, ResearchClaim, ClaimSupportStatus, ResearchLoopState,
    ResearchFinding, PaperComparison,
)
from app.intelligence.engine import ResearchIntelligenceEngine
from app.intelligence.provenance_guard import ProvenanceGuard
from app.loop.evaluator import EvidenceSufficiencyEvaluator
from app.rag.claim_support_verifier import ClaimSupportVerifier
from app.services.llm_service import research_provider_budget, _consume_budget
from app.core.exceptions import LLMGenerationError
from app.search.engine import ResearchSearchEngine
from app.models.domain import NormalizedPaper


class LiveQualityRegressionTests(unittest.TestCase):
    def setUp(self):
        self.evidence = [
            EvidenceChunk(evidence_id="E001", paper_id="p1", chunk_id="a", title="Model size on arithmetic",
                          text="Smaller 4B models outperform larger models on the arithmetic benchmark; relative accuracy increases by 12.5%."),
            EvidenceChunk(evidence_id="E002", paper_id="p2", chunk_id="b", title="Model size on translation",
                          text="Larger models outperform smaller models on the translation dataset, with a 3% gain in BLEU."),
        ]
        self.claims = [ResearchClaim(claim_id=f"C{i}", claim_text=e.text, evidence_ids=[e.evidence_id],
                       source_paper_ids=[e.paper_id], exact_quotes=[e.text], support_status=ClaimSupportStatus.SUPPORTED)
                       for i, e in enumerate(self.evidence, 1)]
        self.papers = [{"paper_id": e.paper_id, "title": e.title} for e in self.evidence]

    @patch("app.intelligence.contradiction_detector.generate_structured_output", side_effect=RuntimeError("unavailable"))
    @patch("app.intelligence.research_gap_detector.generate_structured_output", side_effect=RuntimeError("unavailable"))
    def test_provider_outage_preserves_numeric_findings_and_contrasts(self, *_):
        result = ResearchIntelligenceEngine().analyze("Do larger models always outperform smaller models?",
                                                       self.papers, self.evidence, self.claims)
        self.assertEqual(len(result["findings"]), 2)
        summary = result["consensus"]["synthesis_statement"]
        self.assertIn("12.5%", summary)
        self.assertIn("3%", summary)
        self.assertNotIn("generally report consistent", summary)
        self.assertEqual(len(result["contradictions"]), 1)
        self.assertFalse(result["contradictions"][0]["is_genuine_contradiction"])
        self.assertEqual(set(result["contradictions"][0]["evidence_ids"]), {"E001", "E002"})

    def test_no_claim_cannot_become_consensus(self):
        from app.intelligence.cross_paper_analyzer import CrossPaperAnalyzer
        self.assertEqual(CrossPaperAnalyzer(self.evidence).analyze_cross_paper([], [], []), [])

    def test_partial_claim_cannot_be_promoted(self):
        from app.intelligence.cross_paper_analyzer import CrossPaperAnalyzer
        self.claims[0].support_status = ClaimSupportStatus.PARTIALLY_SUPPORTED
        findings = CrossPaperAnalyzer(self.evidence).analyze_cross_paper(self.claims, [], [])
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].claim_ids, ["C2"])

    def test_enum_status_counting_and_empty_sufficiency(self):
        evaluator = EvidenceSufficiencyEvaluator()
        state = ResearchLoopState(original_query="Question", current_iteration=1, max_iterations=2)
        result, _ = evaluator.evaluate("Question", self.papers, [e.model_dump() for e in self.evidence],
                                      [c.model_dump() for c in self.claims], {"evidence_strength": {"rating": "LIMITED"}}, state, [])
        self.assertEqual(result.supported_claim_count, 2)
        result, _ = evaluator.evaluate("Question", self.papers, [e.model_dump() for e in self.evidence],
                                      [], {}, state, [])
        self.assertEqual(result.status.value, "INSUFFICIENT")

    def test_wrong_paper_citation_rejected(self):
        guard = ProvenanceGuard(self.evidence, self.claims, self.papers)
        finding = ResearchFinding(finding_id="F001", finding_text="Claim", claim_ids=["C1"],
                                    evidence_ids=["E001"], paper_ids=["p2"])
        self.assertFalse(guard.verify_finding(finding)[0])
        self.assertFalse(guard.verify_comparison(PaperComparison(paper_id="p2", evidence_ids=["E001"]))[0])

    def test_numeric_units_not_invented(self):
        claim = ResearchClaim(claim_id="C3", claim_text="The reported relative accuracy rises by 12.5x.", evidence_ids=["E001"])
        verdict = ClaimSupportVerifier().verify_support(claim, self.evidence[:1])
        self.assertEqual(verdict.verdict.value, "UNSUPPORTED")

    def test_budget_rejects_extra_attempt(self):
        with research_provider_budget(1, 10):
            _consume_budget()
            with self.assertRaises(LLMGenerationError):
                _consume_budget()
        _consume_budget()  # context restored

    def test_targeted_refinement_excludes_old_papers_and_uses_added_concept(self):
        class Provider:
            name = "test"
            queries = []
            def is_available(self): return True
            def search(self, query, limit):
                self.queries.append(query)
                return [NormalizedPaper(id=p, paper_id=p, title="language models reasoning",
                                         abstract="language models reasoning comparison", source="test")
                        for p in ("p1", "p2")]
        provider = Provider()
        result = ResearchSearchEngine(providers=[provider]).search(
            "language models reasoning", search_query="language models reasoning arithmetic", exclude_paper_ids=["p1"])
        self.assertIn("arithmetic", provider.queries[0])
        self.assertNotIn("p1", [p.paper_id for p in result["papers"]])
        self.assertEqual(result["plan"].primary_query, provider.queries[0])

    def test_persisted_live_latency_fields(self):
        from datetime import datetime, timedelta
        from app.api.schemas import ResearchJobResponse
        start = datetime(2026, 1, 1)
        response = ResearchJobResponse(job_id="job_test", session_id="session_test", status="COMPLETED",
                                       created_at=start, started_at=start + timedelta(seconds=3),
                                       completed_at=start + timedelta(seconds=12))
        self.assertEqual(response.queue_seconds, 3.0)
        self.assertEqual(response.end_to_end_seconds, 12.0)
