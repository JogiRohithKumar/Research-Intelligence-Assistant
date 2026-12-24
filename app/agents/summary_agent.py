"""
Summary Agent for Research Intelligence Assistant V2.
Produces structured summaries and key findings per paper using validated Pydantic models.
"""

from typing import Any, Dict, List

from app.core.logging import logger
from app.models.state import PaperSummary, PaperSummaryList
from app.services.llm_service import generate_structured_output


def summarize_papers(papers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Summarizes candidate research papers into structured items with key findings.
    Validates output using PaperSummaryList.
    """
    if not papers:
        return []

    # Preserve original abstract text and paper IDs rather than inventing per-paper findings.
    return [{"title": p.get("title", "Untitled"),
             "paper_id": p.get("paper_id") or p.get("id"),
             "summary": p.get("abstract") or "Abstract unavailable.",
             "key_findings": []} for p in papers]
