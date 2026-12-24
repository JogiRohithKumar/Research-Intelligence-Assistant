"""
Contradiction Detector for Research Intelligence Assistant V2 (Stage 4).
Distinguishes genuine substantive contradictions from differences in
datasets, populations, metrics, or experimental methodologies.
"""

import re
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field

from app.core.logging import logger
from app.models.domain import (
    ClaimSupportStatus,
    ContradictionFinding,
    ContradictionType,
    EvidenceChunk,
    PaperComparison,
    ResearchClaim,
)
from app.services.llm_service import generate_structured_output


class LLMContradictionItem(BaseModel):
    topic: str = Field(..., description="Common topic, method, or outcome being compared")
    paper_a_id: str
    paper_b_id: str
    claim_a: str
    claim_b: str
    cited_evidence_ids: List[str] = Field(default_factory=list)
    contradiction_type: ContradictionType = Field(default=ContradictionType.NOT_A_CONTRADICTION)
    is_genuine_contradiction: bool = Field(
        default=False,
        description="True ONLY if incompatible findings under the same condition. False if different datasets/methods explain it."
    )
    possible_explanations: List[str] = Field(
        default_factory=lambda: ["UNKNOWN"],
        description="Evidence-supported explanation for the difference; must be ['UNKNOWN'] if unverified"
    )


class LLMContradictionReport(BaseModel):
    contradictions: List[LLMContradictionItem] = Field(default_factory=list)


class ContradictionDetector:
    """
    Analyzes cross-paper claims and evidence to detect and classify
    substantive contradictions vs methodology/dataset differences.
    """

    def __init__(self, evidence_chunks: List[EvidenceChunk]) -> None:
        self.evidence_by_id = {c.evidence_id: c for c in evidence_chunks}

    def detect_contradictions(
        self,
        claims: List[ResearchClaim],
        comparisons: List[PaperComparison],
    ) -> List[ContradictionFinding]:
        """
        Main entrypoint: performs structured contradiction detection across papers.
        """
        # Collect papers with claims
        paper_ids = list({c.paper_id for c in self.evidence_by_id.values() if c.paper_id})
        claims = [c for c in claims if c.support_status == ClaimSupportStatus.SUPPORTED
                  and c.evidence_ids and all(e in self.evidence_by_id for e in c.evidence_ids)]
        if len(paper_ids) < 2 or len(claims) < 2:
            return []

        # First, attempt structured LLM analysis
        try:
            # Keep deterministic contrast candidates even if the model omits them.
            llm = self._llm_detect_contradictions(claims, comparisons)
            fallback = self._heuristic_detect_contradictions(claims, comparisons)
            pairs = {frozenset((c.paper_a_id, c.paper_b_id)) for c in llm}
            combined = llm + [c for c in fallback if frozenset((c.paper_a_id, c.paper_b_id)) not in pairs]
            for i, c in enumerate(combined, 1):
                c.contradiction_id = f"CT{i:03d}"
            return combined
        except Exception as e:
            logger.info(f"LLM contradiction analysis fallback: {e}")
            return self._heuristic_detect_contradictions(claims, comparisons)

    def _llm_detect_contradictions(
        self,
        claims: List[ResearchClaim],
        comparisons: List[PaperComparison],
    ) -> List[ContradictionFinding]:
        """
        Uses schema-constrained LLM to evaluate pairs of claims across papers.
        """
        claims_context = "\n".join(
            f"[{c.claim_id}] (Paper: {', '.join(c.source_paper_ids) or 'Unknown'}, Evidence: {c.evidence_ids}): {c.claim_text}"
            for c in claims
        )

        comparison_context = "\n".join(
            f"Paper: {c.paper_id} | Title: {c.paper_title} | Dataset: {c.dataset} | Method: {c.intervention_or_method} | Metrics: {c.metrics}"
            for c in comparisons
        )

        evidence_sample = "\n".join(
            f"[{c.evidence_id}] (Paper: {c.paper_id}): {c.text}"
            for c in list(self.evidence_by_id.values())[:15]
        )

        prompt = f"""
You are a senior scientific research auditor evaluating contradictions across research papers.

CRITICAL INSTRUCTIONS:
1. DO NOT CONFUSE DIFFERENCE WITH CONTRADICTION.
   - If Paper A evaluates Model X on Dataset 1, and Paper B evaluates Model Y on Dataset 2, different results are NOT a contradiction.
   - If outcomes differ because of differing populations, datasets, metrics, or baselines, classify as 'METHODOLOGY_DEPENDENT' or 'NOT_A_CONTRADICTION' and set is_genuine_contradiction=False.
2. Copy claim_a and claim_b exactly from the supplied claims. Every contrast requires both cited papers. Distinguish counterexamples to a universal proposition from genuine conflicts on the same metric/task. ONLY classify as a genuine contradiction (is_genuine_contradiction=True) with 'DIRECT_RESULT_CONFLICT' or 'DIRECTIONAL_CONFLICT' when two papers evaluate the SAME condition, intervention, or proposition and reach incompatible findings (e.g., Paper A finds improvement while Paper B finds deterioration or no effect under comparable conditions).
3. Every explanation in possible_explanations MUST be grounded in the provided text. If the evidence does not provide a reason, you MUST return ["UNKNOWN"]. Never fabricate reasons.
4. cited_evidence_ids MUST only contain valid evidence IDs present in the text ([E001], etc.).

Papers & Methodologies:
{comparison_context}

Grounded Claims:
{claims_context}

Evidence Excerpts:
{evidence_sample}
"""
        response = generate_structured_output(
            prompt=prompt,
            schema=LLMContradictionReport,
            system_instruction="You are a strict academic contradiction verifier. Distinguish differences from contradictions.",
            max_retries=1,
        )

        findings: List[ContradictionFinding] = []
        for i, item in enumerate(response.contradictions, 1):
            a = next((c for c in claims if c.claim_text == item.claim_a and item.paper_a_id in c.source_paper_ids), None)
            b = next((c for c in claims if c.claim_text == item.claim_b and item.paper_b_id in c.source_paper_ids), None)
            if not a or not b or item.paper_a_id == item.paper_b_id or item.contradiction_type == ContradictionType.NOT_A_CONTRADICTION:
                continue
            valid_eids = list(dict.fromkeys(a.evidence_ids + b.evidence_ids))
            cited_papers = {self.evidence_by_id[e].paper_id for e in valid_eids}
            if not {item.paper_a_id, item.paper_b_id}.issubset(cited_papers):
                continue
            # Never promote a direct contradiction from an LLM assertion alone.
            ca = next((c for c in comparisons if c.paper_id == item.paper_a_id), None)
            cb = next((c for c in comparisons if c.paper_id == item.paper_b_id), None)
            comparable = bool(ca and cb and all(
                getattr(ca, k) and getattr(cb, k) and getattr(ca, k).casefold() == getattr(cb, k).casefold()
                for k in ("dataset", "intervention_or_method", "metrics", "evaluation_method")
            ))
            genuine = bool(item.is_genuine_contradiction and comparable)
            ctype = item.contradiction_type if genuine else ContradictionType.CONTEXT_DEPENDENT
            explanations = ["Comparable conditions not independently established."] if not genuine else ["Matching reported methodology; verify full experimental conditions."]
            findings.append(
                ContradictionFinding(
                    contradiction_id=f"CT{i:03d}",
                    topic=item.topic,
                    paper_a_id=item.paper_a_id,
                    paper_b_id=item.paper_b_id,
                    claim_a=item.claim_a,
                    claim_b=item.claim_b,
                    evidence_ids=valid_eids,
                    contradiction_type=ctype,
                    possible_explanations=explanations,
                    is_genuine_contradiction=genuine,
                    support_status=ClaimSupportStatus.SUPPORTED,
                )
            )

        return findings

    def _heuristic_detect_contradictions(
        self,
        claims: List[ResearchClaim],
        comparisons: List[PaperComparison],
    ) -> List[ContradictionFinding]:
        """
        Deterministic contradiction analysis:
        Compares claim pairs for opposite polarity (improves vs degrades/fails)
        and checks if datasets/methods differ.
        """
        findings: List[ContradictionFinding] = []
        by_paper = {c.paper_id: c for c in comparisons}
        seen = set()

        def direction(t):
            t = t.lower()
            # Recognize orientation, not just the presence of "outperform".
            if re.search(r"\b(?:larger|bigger)\b.{0,90}\b(?:not necessarily|do not|does not|fail to)\b.{0,40}\b(?:outperform|improve)", t):
                return -1
            if re.search(r"\bsmaller\b.{0,140}\b(?:outperform|match|surpass)", t) or re.search(r"\b(?:4b|3b|2b|1b)\b.{0,100}\boutperform", t):
                return -1
            if re.search(r"\blarger\b.{0,100}\b(?:outperform|surpass|better than)\b", t):
                return 1
            if re.search(r"\b(?:fails? to|degrades?|no improvement|no significant|no effect)\b", t):
                return -1
            if re.search(r"\b(?:improves?|improved|enhances?|outperforms?)\b", t):
                return 1
            return 0

        for i, a in enumerate(claims):
            for b in claims[i+1:]:
                if a.support_status != ClaimSupportStatus.SUPPORTED or b.support_status != ClaimSupportStatus.SUPPORTED:
                    continue
                if len(a.source_paper_ids) != 1 or len(b.source_paper_ids) != 1:
                    continue
                pa, pb = a.source_paper_ids[0], b.source_paper_ids[0]
                pair = frozenset((pa, pb))
                if pa == pb or pair in seen:
                    continue
                da, db = direction(a.claim_text), direction(b.claim_text)
                if not da or not db or da == db:
                    continue
                ca, cb = by_paper.get(pa), by_paper.get(pb)
                # Require a shared comparison topic or an explicitly shared method.
                size_topic = all(re.search(r"\b(?:larger|smaller|\d+b)\b", c.claim_text, re.I) for c in (a, b))
                same_method = bool(ca and cb and ca.intervention_or_method and cb.intervention_or_method
                                   and ca.intervention_or_method.casefold() == cb.intervention_or_method.casefold())
                different_setting = bool(ca and cb and any(
                    getattr(ca, k) and getattr(cb, k) and getattr(ca, k).casefold() != getattr(cb, k).casefold()
                    for k in ("dataset", "intervention_or_method", "evaluation_method")
                ))
                if not size_topic and not same_method:
                    continue
                eids = list(dict.fromkeys(a.evidence_ids + b.evidence_ids))
                if not eids or any(e not in self.evidence_by_id for e in eids):
                    continue
                if not {pa, pb}.issubset({self.evidence_by_id[e].paper_id for e in eids}):
                    continue
                seen.add(pair)
                findings.append(ContradictionFinding(
                    contradiction_id=f"CT{len(findings)+1:03d}",
                    topic="Contrasting study outcomes" if not size_topic else "Contrasting model-size findings",
                    paper_a_id=pa, paper_b_id=pb, claim_a=a.claim_text, claim_b=b.claim_text,
                    evidence_ids=eids,
                    contradiction_type=ContradictionType.METHODOLOGY_DEPENDENT if different_setting else ContradictionType.CONTEXT_DEPENDENT,
                    possible_explanations=["Reported settings differ; the cause of the difference is not established."
                                            if different_setting else "Comparable experimental conditions are not established."],
                    is_genuine_contradiction=False,
                    support_status=ClaimSupportStatus.SUPPORTED,
                ))
        return findings
