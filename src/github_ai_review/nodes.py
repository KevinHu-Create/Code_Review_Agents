"""Executable workflow nodes used by the GitHub AI review graph."""

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from github_ai_review.context_builder import build_pr_review_context
from github_ai_review.chunking import build_review_chunks
from github_ai_review.exporters import export_changes_to_csv, export_json, export_markdown, export_summary_to_csv
from github_ai_review.github_service import GitHubChangeService
from github_ai_review.openai_client import OpenAIReviewClient
from github_ai_review.prompts import (
    AGGREGATE_INSTRUCTIONS,
    CHUNK_LIGHTWEIGHT_REVIEW_INSTRUCTIONS,
    CHUNK_REVIEW_INSTRUCTIONS,
    PR_AGGREGATE_INSTRUCTIONS,
    PR_LIGHTWEIGHT_REVIEW_INSTRUCTIONS,
)
from github_ai_review.repo_context import build_repo_context
from github_ai_review.review_policy import (
    minimum_recommendation_from_findings,
    normalize_review_recommendation,
    stricter_recommendation,
)
from github_ai_review.review_rendering import render_user_review_markdown
from github_ai_review.review_schemas import (
    CHUNK_LIGHTWEIGHT_REVIEW_SCHEMA,
    CHUNK_REVIEW_SCHEMA,
    PR_LIGHTWEIGHT_REVIEW_SCHEMA,
    PR_REVIEW_SCHEMA,
    USER_REPORT_SCHEMA,
)
from github_ai_review.thread_pool import ThreadPoolTask, run_thread_pool_tasks
from github_ai_review.workflow_utils import (
    build_query_params,
    detail_output_path,
    is_bot_user,
    month_bounds,
    parse_month_values,
    safe_repo,
    summarize_changes,
    summary_output_path,
)

LOGGER = logging.getLogger(__name__)


@dataclass
class SinglePRContextNode:
    """Fetch one PR and generate the dry-run review context."""

    service: GitHubChangeService
    args: argparse.Namespace

    def run(self) -> Path:
        if self.args.pr is None:
            raise ValueError("args.pr is required")

        change = self.service.get_pull_request(self.args.pr)
        files = self.service.get_change_files(self.args.pr)
        context = build_pr_review_context(
            change,
            files,
            max_patch_chars=self.args.max_patch_chars,
            max_chunk_chars=self.args.max_chunk_chars,
            max_subchunks_per_hunk=self.args.max_subchunks_per_hunk,
            max_file_chunks=self.args.max_file_chunks,
        )
        output_path = Path(self.args.output_dir) / "contexts" / f"{safe_repo(self.args.repo)}_pr_{self.args.pr}_context.md"
        return export_markdown(context, output_path)


@dataclass
class ContributionAnalysisNode:
    """Process one or more user/month contribution windows."""

    service: GitHubChangeService
    args: argparse.Namespace

    def run(self) -> list[dict[str, Any]]:
        months = parse_month_values(self.args.month)
        if not months:
            return self.process_period(period=None)

        summaries: list[dict[str, Any]] = []
        for month in months:
            after, before = month_bounds(month)
            summaries.extend(self.process_period(period={"month": month, "after": after, "before": before}))

        summary_path = summary_output_path(
            Path(self.args.output_dir),
            repo=self.args.repo,
            first_month=months[0],
            last_month=months[-1] if len(months) > 1 else None,
        )
        export_summary_to_csv(summaries, summary_path)
        return summaries

    def process_period(self, period: dict[str, str] | None) -> list[dict[str, Any]]:
        if self.args.all_users:
            query_params = build_query_params(self.args, owner=None, period=period)
            users = self.service.discover_users(query_params, limit=self.args.limit)
            if not self.args.include_bots:
                users = [user for user in users if not is_bot_user(user)]
            summaries = [self.process_single_user(owner=user, period=period) for user in users]
        else:
            summaries = [self.process_single_user(owner=self.args.owner, period=period)]

        if period is None:
            summary_path = summary_output_path(Path(self.args.output_dir), repo=self.args.repo, first_month=None)
            export_summary_to_csv(summaries, summary_path)
        return summaries

    def process_single_user(
        self,
        owner: str | None = None,
        period: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        query_params = build_query_params(self.args, owner=owner, period=period)
        LOGGER.info("Searching changes with query params: %s", query_params)
        changes = self.service.search_changes(query_params, limit=self.args.limit)
        changes_with_lines = self.service.enrich_changes_with_lines(changes)
        summary = summarize_changes(changes_with_lines, query_params)

        output_path = detail_output_path(Path(self.args.output_dir), self.args.repo, summary["owner"], period, summary)
        export_changes_to_csv(changes_with_lines, output_path)
        LOGGER.info("Summary: %s", summary)
        return summary


@dataclass
class ReviewPlanNode:
    """Search PR candidates and rank them for one user/time-window review."""

    service: GitHubChangeService
    args: argparse.Namespace
    llm_client: OpenAIReviewClient
    repo_context: dict[str, Any]

    def run(self) -> dict[str, Any]:
        if not self.args.owner:
            raise ValueError("--owner is required when --review is enabled for a period report")
        if self.args.all_users:
            raise ValueError("--review currently supports one user at a time; omit --all-users")

        period = self._period()
        query_params = build_query_params(self.args, owner=self.args.owner, period=period)
        changes = self.service.search_changes(query_params, limit=self.args.limit)
        fanout = run_thread_pool_tasks(
            tasks=[
                ThreadPoolTask(
                    task_id=f"pr-{change['number']}:lightweight",
                    fn=lambda change=change: self._build_candidate(change),
                    metadata={"pr_number": change.get("number"), "title": change.get("title")},
                )
                for change in changes
            ],
            task_group="pr_lightweight",
            max_workers=self.args.pr_review_workers,
            max_retries=self.args.max_review_retries,
            max_failed_tasks=self.args.max_failed_review_tasks,
            retry_base_seconds=self.args.review_retry_base_seconds,
            attempt_timeout_seconds=getattr(self.args, "review_attempt_timeout_seconds", None),
        )
        candidates = [envelope["result"] for envelope in fanout["successes"]]
        candidates.extend(_fallback_pr_candidates(changes, fanout))
        ranked_candidates = _rank_pr_candidates(candidates)
        selected_candidates = list(ranked_candidates)
        return {
            "query_params": query_params,
            "ranked_candidates": ranked_candidates,
            "selected_candidates": selected_candidates,
            "selection_policy": {
                "priority_score_reference": self.args.min_pr_review_score,
                "candidate_limit": self.args.limit,
                "selection": "review_all_candidates_score_priority",
                "thread_pool": _fanout_summary(fanout),
            },
            "failed_candidates": _public_failures(fanout),
        }

    def _period(self) -> dict[str, str] | None:
        months = parse_month_values(self.args.month)
        if months:
            after, before = month_bounds(months[0])
            return {"month": months[0], "after": after, "before": before}
        return None

    def _build_candidate(self, change: dict[str, Any]) -> dict[str, Any]:
        pr_number = int(change["number"])
        service = _clone_service(self.service)
        files = service.get_change_files(pr_number)
        file_summary = [_file_summary(item) for item in files]
        lightweight_review = PRLightweightReviewNode(self.llm_client, self.args).run(
            change=change,
            repo_context=self.repo_context,
            file_summary=file_summary,
        )
        return {
            "change": change,
            "pull_request": _pr_metadata(change),
            "files": files,
            "file_summary": file_summary,
            "lightweight_review": lightweight_review,
        }


@dataclass
class PRLightweightReviewNode:
    """Score one PR candidate before loading full patch chunks."""

    llm_client: OpenAIReviewClient
    args: argparse.Namespace

    def run(
        self,
        change: dict[str, Any],
        repo_context: dict[str, Any],
        file_summary: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return self.llm_client.complete_json(
            name="pr_lightweight_review",
            schema=PR_LIGHTWEIGHT_REVIEW_SCHEMA,
            instructions=PR_LIGHTWEIGHT_REVIEW_INSTRUCTIONS,
            payload={
                "pull_request": _pr_metadata(change),
                "repository_context": repo_context,
                "file_summary": file_summary,
                "priority_score_reference": self.args.min_pr_review_score,
            },
            max_output_tokens=1200,
        )


@dataclass
class MetadataTriageNode:
    """Score chunks for one PR and order generated chunks for full review."""

    llm_client: OpenAIReviewClient
    args: argparse.Namespace

    def run(
        self,
        change: dict[str, Any],
        repo_context: dict[str, Any],
        file_summary: list[dict[str, Any]],
        chunk_summary: list[dict[str, Any]],
        chunks_by_id: dict[str, dict[str, Any]],
        chunk_warnings: list[str],
    ) -> dict[str, Any]:
        fanout = run_thread_pool_tasks(
            tasks=[
                ThreadPoolTask(
                    task_id=str(item.get("chunk_id") or ""),
                    fn=lambda item=item: ChunkLightweightReviewNode(self.llm_client, self.args).run(
                        change=change,
                        repo_context=repo_context,
                        file_summary=file_summary,
                        chunk_summary=item,
                        chunk_warnings=chunk_warnings,
                    ),
                    metadata={"chunk_id": item.get("chunk_id"), "file": item.get("file")},
                )
                for item in chunk_summary
            ],
            task_group="chunk_lightweight",
            max_workers=self.args.chunk_score_workers,
            max_retries=self.args.max_review_retries,
            max_failed_tasks=self.args.max_failed_review_tasks,
            retry_base_seconds=self.args.review_retry_base_seconds,
            attempt_timeout_seconds=getattr(self.args, "review_attempt_timeout_seconds", None),
        )
        lightweight_reviews = [envelope["result"] for envelope in fanout["successes"]]
        ranked_chunk_summaries = _rank_chunk_lightweight_reviews(lightweight_reviews, chunks_by_id)
        selected_ids = _select_all_reviewable_chunk_ids(ranked_chunk_summaries, chunks_by_id)
        return {
            "ranked_chunk_summaries": ranked_chunk_summaries,
            "final_selected_chunk_ids": selected_ids,
            "selection_policy": {
                "priority_score_reference": self.args.min_review_score,
                "selection": "review_all_chunks_score_priority",
                "thread_pool": _fanout_summary(fanout),
            },
            "failed_chunk_scores": _public_failures(fanout),
            "chunk_warnings": chunk_warnings,
        }


@dataclass
class ChunkLightweightReviewNode:
    """Score one patch chunk before loading its full patch into review."""

    llm_client: OpenAIReviewClient
    args: argparse.Namespace

    def run(
        self,
        change: dict[str, Any],
        repo_context: dict[str, Any],
        file_summary: list[dict[str, Any]],
        chunk_summary: dict[str, Any],
        chunk_warnings: list[str],
    ) -> dict[str, Any]:
        return self.llm_client.complete_json(
            name="chunk_lightweight_review",
            schema=CHUNK_LIGHTWEIGHT_REVIEW_SCHEMA,
            instructions=CHUNK_LIGHTWEIGHT_REVIEW_INSTRUCTIONS,
            payload={
                "pull_request": _pr_metadata(change),
                "repository_context": repo_context,
                "file_summary": file_summary,
                "chunk_summary": chunk_summary,
                "chunk_warnings": chunk_warnings,
                "priority_score_reference": self.args.min_review_score,
            },
            max_output_tokens=1000,
        )


@dataclass
class ChunkReviewNode:
    """Review one generated patch chunk."""

    llm_client: OpenAIReviewClient

    def run(
        self,
        change: dict[str, Any],
        repo_context: dict[str, Any],
        file_summary: list[dict[str, Any]],
        ranked_chunk_summaries: list[dict[str, Any]],
        chunk: dict[str, Any],
    ) -> dict[str, Any]:
        chunk_id = str(chunk.get("chunk_id") or "")
        return self.llm_client.complete_json(
            name="chunk_review",
            schema=CHUNK_REVIEW_SCHEMA,
            instructions=CHUNK_REVIEW_INSTRUCTIONS,
            payload={
                "pull_request": _pr_metadata(change),
                "repository_context": repo_context,
                "file_summary": file_summary,
                "ranked_chunk_summaries": ranked_chunk_summaries,
                "chunk_priority": _find_ranked_item(ranked_chunk_summaries, "chunk_id", chunk_id),
                "chunk": chunk,
            },
            max_output_tokens=2500,
        )


@dataclass
class PRAggregationNode:
    """Aggregate chunk reviews into one PR-level review."""

    llm_client: OpenAIReviewClient

    def run(
        self,
        change: dict[str, Any],
        repo_context: dict[str, Any],
        file_summary: list[dict[str, Any]],
        chunk_warnings: list[str],
        triage_result: dict[str, Any],
        chunk_reviews: list[dict[str, Any]],
    ) -> dict[str, Any]:
        report = self.llm_client.complete_json(
            name="pr_review_report",
            schema=PR_REVIEW_SCHEMA,
            instructions=PR_AGGREGATE_INSTRUCTIONS,
            payload={
                "pull_request": _pr_metadata(change),
                "repository_context": repo_context,
                "file_summary": file_summary,
                "chunk_warnings": chunk_warnings,
                "ranked_chunk_summaries": triage_result.get("ranked_chunk_summaries", []),
                "chunk_selection_policy": triage_result.get("selection_policy", {}),
                "failed_chunk_scores": triage_result.get("failed_chunk_scores", []),
                "chunk_reviews": chunk_reviews,
            },
            max_output_tokens=3000,
        )
        return normalize_review_recommendation(
            report,
            minimum_recommendation=_minimum_recommendation_from_chunk_reviews(chunk_reviews),
        )


@dataclass
class PRReviewNode:
    """Process one pull request from files through PR-level aggregation."""

    service: GitHubChangeService
    args: argparse.Namespace
    llm_client: OpenAIReviewClient

    def run(self, candidate: dict[str, Any], repo_context: dict[str, Any]) -> dict[str, Any]:
        change = candidate.get("change") or candidate
        pr_number = int(change["number"])
        files = candidate.get("files") or self.service.get_change_files(pr_number)
        chunks, chunk_warnings = build_review_chunks(
            files,
            pr_number=pr_number,
            max_chunk_chars=self.args.max_chunk_chars,
            max_subchunks_per_hunk=self.args.max_subchunks_per_hunk,
            max_chunks_per_file=self.args.max_file_chunks,
        )
        file_summary = candidate.get("file_summary") or [_file_summary(item) for item in files]
        chunk_summary = [_chunk_summary(item) for item in chunks]
        chunks_by_id = {str(item["chunk_id"]): item for item in chunks}

        triage_result = MetadataTriageNode(self.llm_client, self.args).run(
            change=change,
            repo_context=repo_context,
            file_summary=file_summary,
            chunk_summary=chunk_summary,
            chunks_by_id=chunks_by_id,
            chunk_warnings=chunk_warnings,
        )

        chunk_reviews: list[dict[str, Any]] = []
        for chunk_id in triage_result["final_selected_chunk_ids"]:
            review = ChunkReviewNode(self.llm_client).run(
                change=change,
                repo_context=repo_context,
                file_summary=file_summary,
                ranked_chunk_summaries=triage_result["ranked_chunk_summaries"],
                chunk=chunks_by_id[chunk_id],
            )
            chunk_reviews.append(review)

        pr_report = PRAggregationNode(self.llm_client).run(
            change=change,
            repo_context=repo_context,
            file_summary=file_summary,
            chunk_warnings=chunk_warnings,
            triage_result=triage_result,
            chunk_reviews=chunk_reviews,
        )
        return {
            "pull_request": _pr_metadata(change),
            "pull_request_priority": candidate.get("lightweight_review"),
            "file_summary": file_summary,
            "chunk_warnings": chunk_warnings,
            "triage_result": triage_result,
            "chunk_reviews": chunk_reviews,
            "pr_report": pr_report,
        }


@dataclass
class UserWindowAggregationNode:
    """Aggregate multiple PR-level reviews into one user/window report."""

    llm_client: OpenAIReviewClient
    args: argparse.Namespace

    def run(
        self,
        query_params: dict[str, Any],
        repo_context: dict[str, Any],
        pr_reviews: list[dict[str, Any]],
        ranked_pull_request_summaries: list[dict[str, Any]],
        failed_pr_reviews: list[dict[str, Any]],
        pr_review_fanout: dict[str, Any],
    ) -> dict[str, Any]:
        report = self.llm_client.complete_json(
            name="user_code_review_report",
            schema=USER_REPORT_SCHEMA,
            instructions=AGGREGATE_INSTRUCTIONS,
            payload={
                "repo": self.args.repo,
                "owner": self.args.owner,
                "after": query_params.get("after"),
                "before": query_params.get("before"),
                "repository_context": repo_context,
                "ranked_pull_request_summaries": ranked_pull_request_summaries,
                "pull_request_reviews": [item["pr_report"] for item in pr_reviews],
                "failed_pull_request_reviews": failed_pr_reviews,
                "review_coverage": _coverage_summary(pr_review_fanout),
            },
            max_output_tokens=3500,
        )
        normalized = normalize_review_recommendation(
            report,
            minimum_recommendation=_minimum_recommendation_from_pr_reviews(pr_reviews),
        )
        return _add_failure_context(
            normalized,
            coverage=_coverage_summary(pr_review_fanout),
            failures=failed_pr_reviews,
        )


@dataclass
class UserLLMReviewNode:
    """Run LLM review for one user over one time window."""

    service: GitHubChangeService
    args: argparse.Namespace
    llm_client: OpenAIReviewClient

    def run(self) -> dict[str, Any]:
        repo_context = build_repo_context(
            self.service,
            include_readme=self.args.include_readme_context,
            max_readme_chars=self.args.max_readme_chars,
        )
        plan = ReviewPlanNode(self.service, self.args, self.llm_client, repo_context).run()
        query_params = plan["query_params"]

        pr_fanout = run_thread_pool_tasks(
            tasks=[
                ThreadPoolTask(
                    task_id=f"pr-{candidate['pull_request']['number']}:review",
                    fn=lambda candidate=candidate: PRReviewNode(_clone_service(self.service), self.args, self.llm_client).run(candidate, repo_context),
                    metadata={"pr_number": candidate["pull_request"].get("number"), "title": candidate["pull_request"].get("title")},
                )
                for candidate in plan["selected_candidates"]
            ],
            task_group="pr_review",
            max_workers=self.args.pr_review_workers,
            max_retries=self.args.max_review_retries,
            max_failed_tasks=self.args.max_failed_review_tasks,
            retry_base_seconds=self.args.review_retry_base_seconds,
            attempt_timeout_seconds=getattr(self.args, "review_attempt_timeout_seconds", None),
        )
        pr_reviews = [envelope["result"] for envelope in pr_fanout["successes"]]
        failed_pr_reviews = _public_failures(pr_fanout)
        ranked_pull_request_summaries = [candidate["lightweight_review"] for candidate in plan["ranked_candidates"]]
        if pr_reviews:
            report = UserWindowAggregationNode(self.llm_client, self.args).run(
                query_params,
                repo_context,
                pr_reviews,
                ranked_pull_request_summaries,
                failed_pr_reviews,
                pr_fanout,
            )
        else:
            report = _fallback_user_report(
                repo=self.args.repo,
                owner=self.args.owner,
                query_params=query_params,
                failures=failed_pr_reviews,
                coverage=_coverage_summary(pr_fanout),
            )

        metadata = {
            "repo": self.args.repo,
            "owner": self.args.owner,
            "after": query_params.get("after"),
            "before": query_params.get("before"),
        }
        output_base = _review_output_base(Path(self.args.output_dir), self.args.repo, self.args.owner, query_params.get("after"), query_params.get("before"))
        markdown_path = export_markdown(render_user_review_markdown(report, metadata), output_base.with_suffix(".md"))
        json_path = export_json(
            {
                "metadata": metadata,
                "repository_context": repo_context,
                "review_plan": _public_review_plan(plan),
                "report": report,
                "pr_reviews": pr_reviews,
                "failed_pr_reviews": failed_pr_reviews,
                "pr_review_thread_pool": _fanout_summary(pr_fanout),
            },
            output_base.with_suffix(".json"),
        )
        return {"metadata": metadata, "report": report, "outputs": [markdown_path, json_path]}


@dataclass
class UserLLMReviewBatchNode:
    """Run LLM review for discovered users with user-level fan-out."""

    service: GitHubChangeService
    args: argparse.Namespace
    llm_client: OpenAIReviewClient

    def run(self) -> dict[str, Any]:
        period = _period_from_args(self.args)
        query_params = build_query_params(self.args, owner=None, period=period)
        users = self.service.discover_users(query_params, limit=self.args.limit)
        if not self.args.include_bots:
            users = [user for user in users if not is_bot_user(user)]

        fanout = run_thread_pool_tasks(
            tasks=[
                ThreadPoolTask(
                    task_id=f"user-{user}",
                    fn=lambda user=user: UserLLMReviewNode(
                        _clone_service(self.service),
                        _args_for_owner(self.args, user),
                        self.llm_client,
                    ).run(),
                    metadata={"owner": user},
                )
                for user in users
            ],
            task_group="user_review",
            max_workers=self.args.user_review_workers,
            max_retries=self.args.max_review_retries,
            max_failed_tasks=self.args.max_failed_review_tasks,
            retry_base_seconds=self.args.review_retry_base_seconds,
            attempt_timeout_seconds=getattr(self.args, "review_attempt_timeout_seconds", None),
        )
        results = [envelope["result"] for envelope in fanout["successes"]]
        outputs = [output for result in results for output in result.get("outputs", [])]
        batch_metadata = {
            "repo": self.args.repo,
            "owner": "all_users",
            "after": query_params.get("after"),
            "before": query_params.get("before"),
        }
        batch_base = _review_output_base(
            Path(self.args.output_dir),
            self.args.repo,
            "all_users",
            query_params.get("after"),
            query_params.get("before"),
        )
        batch_path = export_json(
            {
                "metadata": batch_metadata,
                "user_review_thread_pool": _fanout_summary(fanout),
                "failed_user_reviews": _public_failures(fanout),
                "successful_users": [result.get("metadata", {}).get("owner") for result in results],
                "output_files": [str(output) for output in outputs],
            },
            batch_base.with_name(f"{batch_base.name}_batch.json"),
        )
        outputs.append(batch_path)
        return {
            "outputs": outputs,
            "reports": [result.get("report") for result in results],
            "results": results,
            "failed_user_reviews": _public_failures(fanout),
            "user_review_thread_pool": _fanout_summary(fanout),
        }


def _minimum_recommendation_from_chunk_reviews(chunk_reviews: list[dict[str, Any]]) -> str | None:
    minimum: str | None = None
    for review in chunk_reviews:
        finding_requirement = minimum_recommendation_from_findings(review.get("findings") or [])
        if finding_requirement:
            minimum = stricter_recommendation(minimum, finding_requirement)
    return minimum


def _minimum_recommendation_from_pr_reviews(pr_reviews: list[dict[str, Any]]) -> str | None:
    minimum: str | None = None
    for item in pr_reviews:
        pr_report = item.get("pr_report") or {}
        recommendation = pr_report.get("recommendation")
        if recommendation:
            minimum = stricter_recommendation(minimum, str(recommendation))
    return minimum


def _args_for_owner(args: argparse.Namespace, owner: str) -> argparse.Namespace:
    values = vars(args).copy()
    values["owner"] = owner
    values["all_users"] = False
    return argparse.Namespace(**values)


def _period_from_args(args: argparse.Namespace) -> dict[str, str] | None:
    months = parse_month_values(args.month)
    if months:
        after, before = month_bounds(months[0])
        return {"month": months[0], "after": after, "before": before}
    return None


def _clone_service(service: GitHubChangeService) -> GitHubChangeService:
    clone = getattr(service, "clone", None)
    if callable(clone):
        return clone()
    return service


def _public_failures(fanout: dict[str, Any]) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    for item in fanout.get("failures", []):
        failures.append(
            {
                "task_group": item.get("task_group"),
                "task_id": item.get("task_id"),
                "attempts": item.get("attempts"),
                "metadata": item.get("metadata") or {},
                "error": item.get("error") or {},
            }
        )
    return failures


def _fanout_summary(fanout: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_group": fanout.get("task_group"),
        "status": fanout.get("status"),
        "success_count": fanout.get("success_count"),
        "failed_count": fanout.get("failed_count"),
        "aborted_count": fanout.get("aborted_count"),
        "total_count": fanout.get("total_count"),
        "attempt_count": fanout.get("attempt_count"),
        "retry_count": fanout.get("retry_count"),
        "timed_out_attempt_count": fanout.get("timed_out_attempt_count"),
        "abandoned_attempt_count": fanout.get("abandoned_attempt_count"),
        "late_discarded_attempt_count": fanout.get("late_discarded_attempt_count"),
        "max_failed_tasks": fanout.get("max_failed_tasks"),
        "threshold_exceeded": fanout.get("threshold_exceeded"),
        "controller": fanout.get("controller") or {},
    }


def _coverage_summary(fanout: dict[str, Any]) -> dict[str, Any]:
    total = int(fanout.get("total_count") or 0)
    success = int(fanout.get("success_count") or 0)
    failed = int(fanout.get("failed_count") or 0)
    if failed == 0:
        status = "complete"
    elif success > 0:
        status = "partial"
    else:
        status = "failed"
    return {
        "status": status,
        "total_tasks": total,
        "successful_tasks": success,
        "failed_tasks": failed,
        "threshold_exceeded": bool(fanout.get("threshold_exceeded")),
    }


def _add_failure_context(report: dict[str, Any], coverage: dict[str, Any], failures: list[dict[str, Any]]) -> dict[str, Any]:
    output = dict(report)
    output["review_coverage_details"] = coverage
    output["review_failures"] = failures
    return output


def _fallback_user_report(
    *,
    repo: str,
    owner: str,
    query_params: dict[str, Any],
    failures: list[dict[str, Any]],
    coverage: dict[str, Any],
) -> dict[str, Any]:
    return {
        "overall_summary": "No pull request review completed successfully for this window.",
        "project_context": f"Repository {repo} was selected for review, but the threaded PR review stage produced no successful PR reports.",
        "change_intent": "Unavailable because all PR review tasks failed or no reviewable PR was found.",
        "risk_level": "high",
        "risk_rationale": "The report has no successful PR-level evidence and should be treated as incomplete.",
        "reviewed_prs": [],
        "key_changes": [],
        "module_impact": [],
        "findings": [],
        "test_assessment": "Unavailable because no PR review completed successfully.",
        "reviewed_evidence": [],
        "open_questions": ["Review failed tasks and rerun the report after the underlying errors are resolved."],
        "contribution_summary": f"No reliable contribution summary is available for {owner} in {query_params.get('after')} to {query_params.get('before')}.",
        "recommendation": "needs_human_review",
        "review_coverage_details": coverage,
        "review_failures": failures,
    }


def _rank_pr_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ranked = sorted(
        candidates,
        key=lambda item: (
            -float(item.get("lightweight_review", {}).get("score") or 0),
            int(item.get("pull_request", {}).get("number") or 0),
        ),
    )
    output: list[dict[str, Any]] = []
    for rank, candidate in enumerate(ranked, start=1):
        item = dict(candidate)
        lightweight_review = dict(candidate.get("lightweight_review") or {})
        lightweight_review["rank"] = rank
        item["lightweight_review"] = lightweight_review
        output.append(item)
    return output


def _fallback_pr_candidates(changes: list[dict[str, Any]], fanout: dict[str, Any]) -> list[dict[str, Any]]:
    failed_by_pr: dict[str, dict[str, Any]] = {}
    for envelope in fanout.get("failures", []):
        metadata = envelope.get("metadata") or {}
        pr_number = str(metadata.get("pr_number") or "")
        if pr_number:
            failed_by_pr[pr_number] = envelope

    candidates: list[dict[str, Any]] = []
    for change in changes:
        pr_number = str(change.get("number") or "")
        failure = failed_by_pr.get(pr_number)
        if not failure:
            continue
        candidates.append(
            {
                "change": change,
                "pull_request": _pr_metadata(change),
                "lightweight_review": _fallback_pr_lightweight_review(change, failure),
            }
        )
    return candidates


def _fallback_pr_lightweight_review(change: dict[str, Any], failure: dict[str, Any]) -> dict[str, Any]:
    error = failure.get("error") or {}
    error_type = error.get("type") or "unknown"
    return {
        "pr_number": change.get("number"),
        "summary": "Lightweight priority scoring failed; this PR remains included for full review.",
        "score": 0.0,
        "risk_level": "unknown",
        "reason": f"Priority signal unavailable because pr_lightweight failed with error_type={error_type}.",
        "key_files": [],
        "recommended_focus": ["Run full PR review; priority score is unavailable."],
        "priority_unavailable": True,
    }


def _rank_chunk_lightweight_reviews(
    lightweight_reviews: list[dict[str, Any]],
    chunks_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    valid_reviews = [item for item in lightweight_reviews if str(item.get("chunk_id") or "") in chunks_by_id]
    ranked = sorted(
        valid_reviews,
        key=lambda item: (
            -float(item.get("score") or 0),
            str(item.get("chunk_id") or ""),
        ),
    )
    output: list[dict[str, Any]] = []
    for rank, item in enumerate(ranked, start=1):
        ranked_item = dict(item)
        ranked_item["rank"] = rank
        chunk = chunks_by_id[str(ranked_item["chunk_id"])]
        ranked_item["file"] = chunk.get("file")
        ranked_item["chars"] = chunk.get("chars")
        ranked_item["chunk_type"] = chunk.get("chunk_type")
        output.append(ranked_item)
    return output


def _select_all_reviewable_chunk_ids(ranked_items: list[dict[str, Any]], chunks_by_id: dict[str, dict[str, Any]]) -> list[str]:
    selected: list[str] = []
    seen: set[str] = set()
    for item in ranked_items:
        chunk_id = str(item.get("chunk_id") or "")
        if chunk_id in chunks_by_id and chunk_id not in seen:
            selected.append(chunk_id)
            seen.add(chunk_id)
    for chunk_id in chunks_by_id:
        if chunk_id not in seen:
            selected.append(chunk_id)
    return selected


def _find_ranked_item(items: list[dict[str, Any]], key: str, value: str) -> dict[str, Any] | None:
    for item in items:
        if str(item.get(key) or "") == value:
            return item
    return None


def _public_review_plan(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "query_params": plan.get("query_params"),
        "selection_policy": plan.get("selection_policy"),
        "candidate_count": len(plan.get("ranked_candidates", [])),
        "selected_count": len(plan.get("selected_candidates", [])),
        "ranked_pull_request_summaries": [candidate.get("lightweight_review") for candidate in plan.get("ranked_candidates", [])],
        "selected_pull_requests": [candidate.get("pull_request") for candidate in plan.get("selected_candidates", [])],
        "failed_candidates": plan.get("failed_candidates", []),
    }


def _file_summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "filename": item.get("filename"),
        "status": item.get("status"),
        "additions": item.get("additions", 0),
        "deletions": item.get("deletions", 0),
        "changes": item.get("changes", 0),
        "path_classification": _classify_path(str(item.get("filename") or "")),
    }


def _chunk_summary(item: dict[str, Any]) -> dict[str, Any]:
    patch = str(item.get("patch") or "")
    diff_signal = _diff_signal(patch)
    return {
        "chunk_id": item.get("chunk_id"),
        "file": item.get("file"),
        "status": item.get("status"),
        "hunk_index": item.get("hunk_index"),
        "subchunk_index": item.get("subchunk_index"),
        "chunk_type": item.get("chunk_type"),
        "chars": item.get("chars"),
        "is_oversized": item.get("is_oversized"),
        "path_classification": _classify_path(str(item.get("file") or "")),
        **diff_signal,
    }


def _classify_path(path: str) -> dict[str, bool]:
    lowered = path.lower()
    return {
        "is_test": lowered.startswith("test") or "/test" in lowered or lowered.startswith("tests/"),
        "is_docs": lowered.startswith("doc") or lowered.startswith("docs/") or lowered.endswith(".md") or lowered.endswith(".rst"),
        "is_config": any(lowered.endswith(suffix) for suffix in (".toml", ".ini", ".cfg", ".yaml", ".yml", ".json")),
        "is_source": lowered.endswith(".py") and not (lowered.startswith("tests/") or "/test" in lowered),
    }


def _diff_signal(patch: str) -> dict[str, Any]:
    header = ""
    added: list[str] = []
    deleted: list[str] = []
    context: list[str] = []
    for line in patch.splitlines():
        if line.startswith("@@ ") and not header:
            header = _truncate_line(line)
            continue
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+") and len(added) < 6:
            added.append(_truncate_line(line))
        elif line.startswith("-") and len(deleted) < 4:
            deleted.append(_truncate_line(line))
        elif line and not line.startswith(("+", "-")) and len(context) < 3:
            context.append(_truncate_line(line))
    return {
        "hunk_header": header,
        "added_line_samples": added,
        "deleted_line_samples": deleted,
        "context_line_samples": context,
    }


def _truncate_line(line: str, max_chars: int = 220) -> str:
    if len(line) <= max_chars:
        return line
    return f"{line[:max_chars]}..."


def _pr_metadata(change: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": change.get("number"),
        "title": change.get("title") or change.get("subject"),
        "description": change.get("description") or "",
        "owner": change.get("owner"),
        "status": change.get("status"),
        "url": change.get("url"),
        "created_at": change.get("created_at"),
        "merged_at": change.get("merged_at"),
    }


def _review_output_base(output_dir: Path, repo: str, owner: str, after: object, before: object) -> Path:
    repo_part = safe_repo(repo)
    after_part = str(after or "latest")
    before_part = str(before or "open")
    return output_dir / "reviews" / f"github_{repo_part}_{owner}_{after_part}_to_{before_part}_ai_review"
