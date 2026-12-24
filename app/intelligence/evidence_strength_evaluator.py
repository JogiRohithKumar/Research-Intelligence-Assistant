"""
Evidence Strength Evaluator for Research Intelligence Assistant V2 (Stage 4).
Calculates interpretable, explainable evidence strength ratings.
Strictly eliminates unvalidated numerical confidence percentages (e.g. 97% or 0.85).
"""

from typing import Any, Dict, List, Set
from app.core.logging import logger
from app.models.domain import (
    ContradictionFinding,
    EvidenceChunk,
    EvidenceStrength,
    EvidenceStrengthRating,
    ResearchClaim,
    ResearchFinding,
)


class EvidenceStrengthEvaluator:
    """
    Evaluates collective evidence strength using explainable criteria:
    - Number of independent papers retrieved
    - Degree of empirical agreement vs contradiction
    - Directness of available excerpts
    - Source replication signals
    """

    def evaluate_strength(
        self,
        claims: List[ResearchClaim],
        evidence_chunks: List[EvidenceChunk],
        contradictions: List[ContradictionFinding],
        findings: List[ResearchFinding],
    ) -> EvidenceStrength:
        """
        Determines interpretable evidence rating and grounded rationale.
        """
        # Count only excerpts attached to supported claims, not every retrieved paper.
        supported_ids = {eid for claim in claims if claim.support_status.value == "SUPPORTED"
                         for eid in claim.evidence_ids}
        supported = [chunk for chunk in evidence_chunks if chunk.evidence_id in supported_ids]
        paper_count = len({chunk.paper_id for chunk in supported if chunk.paper_id})
        genuine = [c for c in contradictions if c.is_genuine_contradiction]
        conflict_count = len({p for c in genuine for p in (c.paper_a_id, c.paper_b_id) if p})
        if not supported:
            rating = EvidenceStrengthRating.INSUFFICIENT
            rationale = "No evidence excerpt was linked to a fully supported claim."
        elif genuine:
            rating = EvidenceStrengthRating.MIXED
            rationale = "The audited findings include contradictory evidence."
        else:
            # Paper volume and absence of detected contradictions do not establish replication.
            rating = EvidenceStrengthRating.LIMITED
            rationale = (f"{paper_count} retrieved paper(s) contain excerpts linked to supported claims. "
                         "Independent replication and comparable outcomes have not been established.")
        return EvidenceStrength(rating=rating, rationale=rationale,
                                supporting_paper_count=paper_count,
                                contradicting_paper_count=conflict_count,
                                evidence_chunks_count=len(supported),
                                consistency_assessment="Replication not independently verified")
