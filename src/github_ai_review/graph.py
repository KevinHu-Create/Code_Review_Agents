"""Top-level orchestration graph for GitHub change analytics and AI review prep."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from github_ai_review.github_service import GitHubChangeService
from github_ai_review.nodes import ContributionAnalysisNode, SinglePRContextNode, UserLLMReviewBatchNode, UserLLMReviewNode
from github_ai_review.openai_client import OpenAIReviewClient


@dataclass(frozen=True)
class GraphResult:
    """Result envelope returned by the top-level graph run."""

    mode: str
    outputs: list[Path] = field(default_factory=list)
    summaries: list[dict[str, Any]] = field(default_factory=list)


class GitHubAIReviewGraph:
    """Route CLI requests to the concrete workflow node."""

    def __init__(self, service: GitHubChangeService, args: argparse.Namespace) -> None:
        self.service = service
        self.args = args

    def run(self) -> GraphResult:
        """Run the selected graph branch."""
        if self.args.review:
            llm_client = OpenAIReviewClient(
                api_key=self.args.openai_api_key,
                model=self.args.review_model,
                input_cost_per_1m=getattr(self.args, "openai_input_cost_per_1m", 0.0),
                output_cost_per_1m=getattr(self.args, "openai_output_cost_per_1m", 0.0),
            )
            if self.args.all_users:
                result = UserLLMReviewBatchNode(self.service, self.args, llm_client).run()
                return GraphResult(mode="multi_user_llm_review", outputs=result["outputs"], summaries=result["reports"])
            result = UserLLMReviewNode(self.service, self.args, llm_client).run()
            return GraphResult(mode="user_llm_review", outputs=result["outputs"], summaries=[result["report"]])

        if self.args.pr:
            output_path = SinglePRContextNode(self.service, self.args).run()
            return GraphResult(mode="single_pr_context", outputs=[output_path])

        summaries = ContributionAnalysisNode(self.service, self.args).run()
        return GraphResult(mode="period_contribution_analysis", summaries=summaries)
