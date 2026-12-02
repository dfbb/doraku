"""LLM router, prompts, cold-start synthesis, rating, recommendation, wiki compiler, proposals."""

from doraku.llm.cold_start import confirm_cold_start_drafts, run_cold_start_synthesis
from doraku.llm.proposals import (
    ProposalCheckOutput,
    apply_proposal_action,
    edit_viewpoint_directly,
    generate_proposals_for_documents,
    list_due_predictions,
    review_prediction,
)
from doraku.llm.rating import (
    RatingOutput,
    ScreenBatchOutput,
    rate_document,
    screen_rss_batch,
    set_manual_rating,
    set_stance,
)
from doraku.llm.recommend import build_today_recommendations
from doraku.llm.router import LLMRouter
from doraku.llm.wiki_compiler import compile_documents_incrementally

__all__ = [
    "LLMRouter",
    "ProposalCheckOutput",
    "RatingOutput",
    "ScreenBatchOutput",
    "apply_proposal_action",
    "build_today_recommendations",
    "compile_documents_incrementally",
    "confirm_cold_start_drafts",
    "edit_viewpoint_directly",
    "generate_proposals_for_documents",
    "list_due_predictions",
    "rate_document",
    "review_prediction",
    "run_cold_start_synthesis",
    "screen_rss_batch",
    "set_manual_rating",
    "set_stance",
]
