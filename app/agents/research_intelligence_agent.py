"""
Research Intelligence Coordinator Agent for Research Intelligence Assistant V2 (Stage 4).
Orchestrates deep cross-paper analysis, agreement & contradiction detection,
methodology comparison, evidence strength assessment, and grounded consensus synthesis.
"""

from typing import Any, Dict, List, Optional
from app.core.logging import logger
from app.intelligence.engine import ResearchIntelligenceEngine
from app.models.domain import EvidenceChunk, ResearchClaim


def generate_research_intelligence(
    query: str,
    summaries: Optional[List[Dict[str, Any]]] = None,
    citations: Optional[List[Dict[str, Any]]] = None,
    papers: Optional[List[Dict[str, Any]]] = None,
    evidence_registry: Optional[List[Dict[str, Any]]] = None,
    claims: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Coordinates modular Stage 4 research intelligence execution.
    Consumes Stage 3 validated claims and EvidenceChunks.
    Guarantees full backward compatibility with callers passing (query, summaries, citations).
    """
    summaries = summaries or []
    citations = citations or []
    papers = papers or []
    evidence_registry = evidence_registry or []
    claims_data = claims or []

    # If papers not explicitly provided, fall back to summaries
    if not papers and summaries:
        papers = summaries

    # Reconstruct typed EvidenceChunk objects
    parsed_evidence: List[EvidenceChunk] = []
    for item in evidence_registry:
        if isinstance(item, EvidenceChunk):
            parsed_evidence.append(item)
        elif isinstance(item, dict):
            try:
                parsed_evidence.append(EvidenceChunk.model_validate(item))
            except Exception as e:
                logger.warning(f"Failed to validate EvidenceChunk in intelligence agent: {e}")

    # Reconstruct typed ResearchClaim objects
    parsed_claims: List[ResearchClaim] = []
    for item in claims_data:
        if isinstance(item, ResearchClaim):
            parsed_claims.append(item)
        elif isinstance(item, dict):
            try:
                parsed_claims.append(ResearchClaim.model_validate(item))
            except Exception as e:
                logger.warning(f"Failed to validate ResearchClaim in intelligence agent: {e}")

    # Never manufacture claims or assign unrelated evidence to a paper.
    engine = ResearchIntelligenceEngine()
    result = engine.analyze(
        query=query,
        papers=papers,
        evidence_chunks=parsed_evidence,
        claims=parsed_claims,
    )

    # Add citations count and paper count for legacy compatibility
    result["citations_count"] = len(citations)
    result["summaries"] = summaries

    return result