"""Executable workflow nodes used by the GitHub AI review graph."""

from __future__ import annotations

import argparse
import logging
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from github_ai_review.context_builder import build_pr_review_context
from github_ai_review.chunking import build_review_chunks
from github_ai_review.exporters import export_changes_to_csv, export_json, export_markdown, export_summary_to_csv
from github_ai_review.github_service import GitHubChangeService
from github_ai_review.openai_client import OpenAIReviewClient
from github_ai_review.persistence import (
    CheckpointRun,
    CheckpointStore,
    ReplayPolicy,
    SideEffectStore,
    new_run_id,
    request_digest,
)
from github_ai_review.prompts import (
    AGGREGATE_INSTRUCTIONS,
    CHUNK_REVIEW_INSTRUCTIONS,
    PR_AGGREGATE_INSTRUCTIONS,
)
from github_ai_review.repo_context import build_repo_context
from github_ai_review.review_policy import (
    minimum_recommendation_from_findings,
    normalize_review_recommendation,
    stricter_recommendation,
)
from github_ai_review.review_rendering import render_user_review_markdown
from github_ai_review.review_schemas import (
    CHUNK_REVIEW_SCHEMA,
    PR_REVIEW_SCHEMA,
    USER_REPORT_SCHEMA,
)
from github_ai_review.state import empty_review_state, exportable_state, merge_state
from github_ai_review.thread_pool import TaskFailedError, ThreadPoolTask, run_thread_pool_tasks
from github_ai_review.task_versions import MISSING, WorkflowRevisionChanged
from github_ai_review.tracing import ReviewRunTrace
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
    """Search PR candidates and build deterministic priority summaries."""

    service: GitHubChangeService
    args: argparse.Namespace
    checkpoint_run: CheckpointRun | None = None
    checkpoint_state: dict[str, Any] | None = None

    def run(self) -> dict[str, Any]:
        if not self.args.owner:
            raise ValueError("--owner is required when --review is enabled for a period report")
        if self.args.all_users:
            raise ValueError("--review currently supports one user at a time; omit --all-users")

        period = self._period()
        query_params = build_query_params(self.args, owner=self.args.owner, period=period)
        loader = lambda: self.service.search_changes(query_params, limit=self.args.limit)
        versions = self.checkpoint_run.versions if self.checkpoint_run else None
        changes = versions.source("source:search", loader) if versions else loader()
        tasks = [
            ThreadPoolTask(
                task_id=f"pr-{change['number']}:planning",
                fn=lambda change=change: self._build_candidate(change),
                metadata={
                    "pr_number": change.get("number"),
                    "title": change.get("title"),
                    "input_digest": request_digest({"change": change, "input_generation": versions.generation}) if versions else request_digest(change),
                },
            )
            for change in changes
        ]
        checkpoint_id = None
        if self.checkpoint_run:
            checkpoint_id = self.checkpoint_run.start_step(
                state=self.checkpoint_state or empty_review_state(),
                step_key="pr_planning",
                next_nodes=["review_plan"],
                task_ids=[task.task_id for task in tasks],
                replay_policy=(ReplayPolicy.safe("Rebuild planning through the controller-owned frozen source registry; changed sources require an atomic business revision")
                               if versions else ReplayPolicy(reason="PR planning reads live GitHub search/files; the original read set is not frozen")),
            )
        checkpoint_options = _fanout_checkpoint_options(
            self.checkpoint_run,
            checkpoint_id,
            channel="pr_planning",
            task_path="user/pr_planning",
            tasks=tasks,
        )
        fanout = run_thread_pool_tasks(
            tasks=tasks,
            task_group="pr_planning",
            max_workers=self.args.pr_review_workers,
            max_retries=self.args.max_review_retries,
            max_failed_tasks=self.args.max_failed_review_tasks,
            retry_base_seconds=self.args.review_retry_base_seconds,
            attempt_timeout_seconds=getattr(self.args, "review_attempt_timeout_seconds", None),
            **checkpoint_options,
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
                "priority_score_reference": "deprecated_no_filtering",
                "scoring_method": "deterministic_pr_metadata",
                "llm_scoring": False,
                "candidate_limit": self.args.limit,
                "selection": "review_all_candidates_deterministic_priority",
                "thread_pool": _fanout_summary(fanout),
            },
            "failed_candidates": _public_failures(fanout),
            "_checkpoint_id": checkpoint_id,
        }

    def _period(self) -> dict[str, str] | None:
        months = parse_month_values(self.args.month)
        if months:
            after, before = month_bounds(months[0])
            return {"month": months[0], "after": after, "before": before}
        return None

    def _build_candidate(self, change: dict[str, Any]) -> dict[str, Any]:
        versions = self.checkpoint_run.versions if self.checkpoint_run else None
        with versions.lease() if versions else nullcontext():
            return self._build_candidate_from_inputs(change)

    def _build_candidate_from_inputs(self, change: dict[str, Any]) -> dict[str, Any]:
        pr_number = int(change["number"])
        service = _clone_service(self.service)
        versions = self.checkpoint_run.versions if self.checkpoint_run else None
        loader = lambda: service.get_change_files(pr_number)
        files = versions.source(f"source:pr-{pr_number}:files", loader) if versions else loader()
        file_summary = [_file_summary(item) for item in files]
        priority_summary = _deterministic_pr_priority_summary(change, file_summary)
        return {
            "change": change,
            "pull_request": _pr_metadata(change),
            "files": files,
            "file_summary": file_summary,
            "pull_request_priority": priority_summary,
        }


@dataclass
class MetadataTriageNode:
    """Build deterministic chunk priority summaries for one PR."""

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
        ranked_chunk_summaries = _rank_chunk_summaries_deterministically(chunk_summary, chunks_by_id)
        selected_ids = _select_all_reviewable_chunk_ids(ranked_chunk_summaries, chunks_by_id)
        return {
            "ranked_chunk_summaries": ranked_chunk_summaries,
            "final_selected_chunk_ids": selected_ids,
            "selection_policy": {
                "priority_score_reference": "deprecated_no_filtering",
                "scoring_method": "deterministic_chunk_metadata",
                "llm_scoring": False,
                "generated_chunk_count": len(chunk_summary),
                "selected_chunk_count": len(selected_ids),
                "selection": "review_all_generated_chunks_deterministic_priority",
            },
            "failed_chunk_scores": [],
            "chunk_warnings": chunk_warnings,
        }


@dataclass
class ChunkReviewNode:
    """Review one generated patch chunk."""

    llm_client: OpenAIReviewClient
    checkpoint_run: CheckpointRun | None = None

    def run(
        self,
        change: dict[str, Any],
        repo_context: dict[str, Any],
        file_summary: list[dict[str, Any]],
        ranked_chunk_summaries: list[dict[str, Any]],
        chunk: dict[str, Any],
    ) -> dict[str, Any]:
        chunk_id = str(chunk.get("chunk_id") or "")
        return _versioned_completion(self.llm_client, self.checkpoint_run,
            task_id=chunk_id, pr_number=int(change["number"]), evidence=None,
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
    checkpoint_run: CheckpointRun | None = None

    def run(
        self,
        change: dict[str, Any],
        repo_context: dict[str, Any],
        file_summary: list[dict[str, Any]],
        chunk_warnings: list[str],
        triage_result: dict[str, Any],
        chunk_reviews: list[dict[str, Any]],
        failed_chunk_reviews: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        report = _versioned_completion(self.llm_client, self.checkpoint_run,
            task_id=f"pr-{change['number']}:aggregate", pr_number=int(change["number"]),
            evidence={"completed_chunks": chunk_reviews,
                      "failed_chunks": _stable_failures(failed_chunk_reviews or [])},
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
                "failed_chunk_reviews": _stable_failures(failed_chunk_reviews or []),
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
    checkpoint_run: CheckpointRun | None = None
    checkpoint_id: str | None = None

    def run(self, candidate: dict[str, Any], repo_context: dict[str, Any]) -> dict[str, Any]:
        versions = self.checkpoint_run.versions if self.checkpoint_run else None
        with versions.lease() if versions else nullcontext():
            return self._run(candidate, repo_context)

    def _run(self, candidate: dict[str, Any], repo_context: dict[str, Any]) -> dict[str, Any]:
        change = candidate.get("change") or candidate
        pr_number = int(change["number"])
        files = candidate.get("files")
        if files is None:
            if self.checkpoint_run and self.checkpoint_run.versions:
                files = self.checkpoint_run.versions.source(
                    f"source:pr-{pr_number}:files", lambda: self.service.get_change_files(pr_number),
                )
            else:
                files = self.service.get_change_files(pr_number)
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

        triage_result = MetadataTriageNode(self.args).run(
            change=change,
            repo_context=repo_context,
            file_summary=file_summary,
            chunk_summary=chunk_summary,
            chunks_by_id=chunks_by_id,
            chunk_warnings=chunk_warnings,
        )

        chunk_tasks = [
            ThreadPoolTask(
                task_id=chunk_id,
                fn=lambda chunk_id=chunk_id: ChunkReviewNode(self.llm_client, self.checkpoint_run).run(
                    change=change,
                    repo_context=repo_context,
                    file_summary=file_summary,
                    ranked_chunk_summaries=triage_result["ranked_chunk_summaries"],
                    chunk=chunks_by_id[chunk_id],
                ),
                metadata={
                    "pr_number": pr_number,
                    "chunk_id": chunk_id,
                    "input_digest": request_digest(
                        {
                            "change": change,
                            "repo_context": repo_context,
                            "file_summary": file_summary,
                            "ranked_chunk_summaries": triage_result["ranked_chunk_summaries"],
                            "chunk": chunks_by_id[chunk_id],
                            "model": getattr(self.args, "review_model", None),
                        }
                    ),
                },
            )
            for chunk_id in triage_result["final_selected_chunk_ids"]
        ]
        checkpoint_options = _fanout_checkpoint_options(
            self.checkpoint_run,
            self.checkpoint_id,
            channel="chunk_review",
            task_path=f"pr-{pr_number}/chunk_review",
            tasks=chunk_tasks,
        )
        chunk_fanout = run_thread_pool_tasks(
            tasks=chunk_tasks,
            task_group="chunk_review",
            max_workers=getattr(self.args, "chunk_review_workers", 1),
            max_retries=self.args.max_review_retries,
            max_failed_tasks=self.args.max_failed_review_tasks,
            retry_base_seconds=self.args.review_retry_base_seconds,
            attempt_timeout_seconds=getattr(self.args, "review_attempt_timeout_seconds", None),
            **checkpoint_options,
        )
        successful_chunks = {envelope["task_id"]: envelope["result"] for envelope in chunk_fanout["successes"]}
        chunk_reviews = [
            successful_chunks[chunk_id]
            for chunk_id in triage_result["final_selected_chunk_ids"]
            if chunk_id in successful_chunks
        ]
        failed_chunk_reviews = _public_failures(chunk_fanout)

        pr_report = PRAggregationNode(self.llm_client, self.checkpoint_run).run(
            change=change,
            repo_context=repo_context,
            file_summary=file_summary,
            chunk_warnings=chunk_warnings,
            triage_result=triage_result,
            chunk_reviews=chunk_reviews,
            failed_chunk_reviews=failed_chunk_reviews,
        )
        return {
            "pull_request": _pr_metadata(change),
            "pull_request_priority": candidate.get("pull_request_priority"),
            "file_summary": file_summary,
            "chunk_warnings": chunk_warnings,
            "triage_result": triage_result,
            "chunk_reviews": chunk_reviews,
            "failed_chunk_reviews": failed_chunk_reviews,
            "chunk_review_thread_pool": _fanout_summary(chunk_fanout),
            "pr_report": pr_report,
        }


@dataclass
class UserWindowAggregationNode:
    """Aggregate multiple PR-level reviews into one user/window report."""

    llm_client: OpenAIReviewClient
    args: argparse.Namespace
    checkpoint_run: CheckpointRun | None = None

    def run(
        self,
        query_params: dict[str, Any],
        repo_context: dict[str, Any],
        pr_reviews: list[dict[str, Any]],
        ranked_pull_request_summaries: list[dict[str, Any]],
        failed_pr_reviews: list[dict[str, Any]],
        pr_review_fanout: dict[str, Any],
    ) -> dict[str, Any]:
        report = _versioned_completion(self.llm_client, self.checkpoint_run,
            task_id="user-window:aggregate", pr_number=None,
            evidence={"completed_prs": [item["pr_report"] for item in pr_reviews],
                      "failed_prs": _stable_failures(failed_pr_reviews),
                      "coverage": _coverage_summary(pr_review_fanout)},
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
                "failed_pull_request_reviews": _stable_failures(failed_pr_reviews),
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
    trace: ReviewRunTrace | None = None

    def run(self) -> dict[str, Any]:
        # A revision change is control-plane work, never an old worker retry.
        for _ in range(8):
            try:
                with ExitStack() as resources:
                    return self._run(resources)
            except WorkflowRevisionChanged:
                LOGGER.info("Input generation changed; restoring durable controller state")
        raise WorkflowRevisionChanged("Inputs changed repeatedly; resume when source updates settle")

    def _run(self, resources: ExitStack) -> dict[str, Any]:
        initial_query_params = build_query_params(self.args, owner=self.args.owner, period=_period_from_args(self.args))
        thread_id = _review_thread_id(
            args=self.args,
            mode="single_user_review",
            owner=self.args.owner,
            query_params=initial_query_params,
        )
        run_id = self.trace.run_id if self.trace else new_run_id(thread_id)
        trace = self.trace or _new_review_trace(
            args=self.args,
            mode="single_user_review",
            owner=self.args.owner,
            query_params=initial_query_params,
            run_id=run_id,
            thread_id=thread_id,
        )
        checkpoint_run = _new_checkpoint_run(
            args=self.args,
            thread_id=thread_id,
            run_id=run_id,
            frozen_request=_workflow_frozen_request(
                args=self.args,
                mode="single_user_review",
                owner=self.args.owner,
                query_params=initial_query_params,
            ),
        )
        if checkpoint_run:
            resources.callback(checkpoint_run.store.close)
            checkpoint_run.enable_input_versions()
        readers = resources.enter_context(ExitStack())
        if checkpoint_run:
            readers.enter_context(checkpoint_run.versions.lease())
        _attach_trace(self.service, trace)
        _attach_trace(self.llm_client, trace)
        _configure_llm_persistence(self.llm_client, checkpoint_run)
        restored_state = checkpoint_run.restore_state() if checkpoint_run else None
        if checkpoint_run and checkpoint_run.recovery:
            trace.record_event(
                category="checkpoint", name="restore",
                status="fallback" if checkpoint_run.recovery["fallback"] else "success",
                latency_ms=0, metadata=checkpoint_run.recovery,
            )
        state = merge_state(
            empty_review_state(),
            restored_state or {},
        )
        state = merge_state(
            state,
            {
                "input": {
                    "mode": "single_user_review",
                    "repo": self.args.repo,
                    "owner": self.args.owner,
                    "status": self.args.status,
                    "after": self.args.after,
                    "before": self.args.before,
                    "month": self.args.month,
                    "limit": self.args.limit,
                    "run_id": trace.run_id,
                    "thread_id": thread_id,
                    "request_digest": checkpoint_run.request_digest if checkpoint_run else None,
                },
                "execution": {
                    "checkpoint": {
                        "enabled": checkpoint_run is not None,
                        "resumed": restored_state is not None,
                        "thread_id": thread_id,
                        "run_id": trace.run_id,
                        "database": checkpoint_run.store.endpoint if checkpoint_run else None,
                        "recovery": checkpoint_run.recovery if checkpoint_run else None,
                        "input_versioning": 1 if checkpoint_run and checkpoint_run.versions else None,
                        "input_generation": checkpoint_run.versions.generation if checkpoint_run and checkpoint_run.versions else None,
                    }
                }
            },
        )
        if restored_state is None:
            _checkpoint_boundary(checkpoint_run, state=state, step_key="initialize", next_nodes=["build_repo_context"])

        repo_context = state.get("context", {}).get("repository")
        if checkpoint_run and checkpoint_run.versions:
            had_context = repo_context is not None
            repo_context = checkpoint_run.versions.source(
                "source:context",
                lambda: build_repo_context(self.service, include_readme=self.args.include_readme_context,
                                           max_readme_chars=self.args.max_readme_chars),
                seed=repo_context if repo_context is not None else MISSING,
            )
            state = merge_state(state, {"context": {"repository": repo_context}})
            if not had_context:
                _checkpoint_boundary(checkpoint_run, state=state, step_key="build_repo_context", next_nodes=["review_plan"])
        if repo_context is None:
            with trace.span(category="node", name="build_repo_context", metadata={"repo": self.args.repo}):
                repo_context = build_repo_context(
                    self.service,
                    include_readme=self.args.include_readme_context,
                    max_readme_chars=self.args.max_readme_chars,
                )
            state = merge_state(state, {"context": {"repository": repo_context}})
            _checkpoint_boundary(checkpoint_run, state=state, step_key="build_repo_context", next_nodes=["review_plan"])

        plan = (state.get("_runtime") or {}).get("review_plan")
        if not plan:
            with trace.span(category="node", name="review_plan", metadata={"owner": self.args.owner}):
                plan = ReviewPlanNode(self.service, self.args, checkpoint_run, state).run()
        if checkpoint_run and checkpoint_run.versions:
            # Validate/repair even on the completed-report fast path. A valid
            # checkpoint copy is preferred over re-reading mutable GitHub data.
            versions = checkpoint_run.versions
            versions.source("source:search",
                lambda: self.service.search_changes(plan["query_params"], limit=self.args.limit),
                seed=[candidate["change"] for candidate in plan["ranked_candidates"]])
            def restore_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
                number = int(candidate["change"]["number"])
                files = versions.source(f"source:pr-{number}:files",
                    lambda number=number: self.service.get_change_files(number),
                    seed=candidate["files"] if candidate.get("files") is not None else MISSING)
                candidate["files"] = files
                candidate["file_summary"] = [_file_summary(item) for item in files]
                return candidate
            input_recovery = run_thread_pool_tasks(
                tasks=[ThreadPoolTask(f"pr-{item['change']['number']}:input", lambda item=item: restore_candidate(item))
                       for item in plan["ranked_candidates"]],
                task_group="input_recovery", max_workers=self.args.pr_review_workers,
                max_retries=self.args.max_review_retries, max_failed_tasks=self.args.max_failed_review_tasks,
                retry_base_seconds=self.args.review_retry_base_seconds,
                attempt_timeout_seconds=getattr(self.args, "review_attempt_timeout_seconds", None),
            )
            versions.check_current()
            if input_recovery["failures"]:
                raise TaskFailedError(input_recovery["failures"][0]["error"])
            by_number = {item["change"]["number"]: item for item in plan["ranked_candidates"]}
            plan["selected_candidates"] = [by_number[item["change"]["number"]] for item in plan["selected_candidates"]]
        query_params = plan["query_params"]
        trace.update_metadata({"query_params": query_params})
        public_plan = _public_review_plan(plan)
        state = merge_state(
            state,
            {
                "input": {
                    "query_params": query_params,
                    "after": query_params.get("after"),
                    "before": query_params.get("before"),
                    "run_id": trace.run_id,
                },
                "plan": {"review_plan": public_plan},
                "_runtime": {"review_plan": plan},
                "execution": {
                    "pr_planning_thread_pool": plan.get("selection_policy", {}).get("thread_pool", {}),
                    "failed_pr_planning": plan.get("failed_candidates", []),
                },
            },
        )
        if not restored_state or not (restored_state.get("_runtime") or {}).get("review_plan"):
            plan_checkpoint_id = plan.get("_checkpoint_id")
            if checkpoint_run and plan_checkpoint_id:
                checkpoint_run.complete_step(plan_checkpoint_id, state=state, next_nodes=["pr_review"])
            else:
                _checkpoint_boundary(checkpoint_run, state=state, step_key="review_plan", next_nodes=["pr_review"])

        execution = state.get("execution") or {}
        stored_pr_reviews = list((state.get("artifacts") or {}).get("pr_reviews") or [])
        needs_pr_resume = bool(execution.get("failed_pr_reviews")) or any(
            item.get("failed_chunk_reviews") for item in stored_pr_reviews
        )
        if "pr_review_thread_pool" in execution and not needs_pr_resume:
            pr_reviews = stored_pr_reviews
            failed_pr_reviews = list(execution.get("failed_pr_reviews") or [])
            pr_fanout = dict(execution.get("pr_review_thread_pool") or {})
        else:
            checkpoint_id: str | None = None
            pr_tasks: list[ThreadPoolTask] = []
            for candidate in plan["selected_candidates"]:
                task_id = f"pr-{candidate['pull_request']['number']}:review"
                task_input_digest = request_digest(
                    {
                        "candidate": candidate,
                        "repo_context": repo_context,
                        "model": getattr(self.args, "review_model", None),
                        "max_chunk_chars": self.args.max_chunk_chars,
                        "max_subchunks_per_hunk": self.args.max_subchunks_per_hunk,
                        "max_file_chunks": self.args.max_file_chunks,
                    }
                )
                pr_tasks.append(
                    ThreadPoolTask(
                        task_id=task_id,
                        fn=lambda candidate=candidate: PRReviewNode(
                            _clone_service(self.service),
                            self.args,
                            self.llm_client,
                            checkpoint_run,
                            checkpoint_id,
                        ).run(candidate, repo_context),
                        metadata={
                            "pr_number": candidate["pull_request"].get("number"),
                            "title": candidate["pull_request"].get("title"),
                            "input_digest": task_input_digest,
                        },
                    )
                )
            if checkpoint_run:
                checkpoint_id = checkpoint_run.start_step(
                    state=state,
                    step_key="pr_review",
                    next_nodes=["pr_review"],
                    task_ids=[task.task_id for task in pr_tasks],
                    replay_policy=_review_replay_policy("pr_review", state),
                )
            checkpoint_options = _fanout_checkpoint_options(
                checkpoint_run,
                checkpoint_id,
                channel="pr_review",
                task_path="user/pr_review",
                tasks=pr_tasks,
            )
            with trace.span(category="node", name="pr_review_fanout", metadata={"candidate_count": len(pr_tasks)}):
                pr_fanout = run_thread_pool_tasks(
                    tasks=pr_tasks,
                    task_group="pr_review",
                    max_workers=self.args.pr_review_workers,
                    max_retries=self.args.max_review_retries,
                    max_failed_tasks=self.args.max_failed_review_tasks,
                    retry_base_seconds=self.args.review_retry_base_seconds,
                    attempt_timeout_seconds=getattr(self.args, "review_attempt_timeout_seconds", None),
                    **checkpoint_options,
                )
            pr_reviews = sorted([envelope["result"] for envelope in pr_fanout["successes"]],
                                key=lambda item: int(item["pull_request"]["number"]))
            failed_pr_reviews = _public_failures(pr_fanout)
            if needs_pr_resume:
                state.setdefault("report", {})["final"] = {}
        ranked_pull_request_summaries = [candidate["pull_request_priority"] for candidate in plan["ranked_candidates"]]
        state = merge_state(
            state,
            {
                "artifacts": {"pr_reviews": pr_reviews},
                "execution": {
                    "failed_pr_reviews": failed_pr_reviews,
                    "pr_review_thread_pool": _fanout_summary(pr_fanout),
                },
            },
        )
        if ("pr_review_thread_pool" not in execution or needs_pr_resume) and checkpoint_run and checkpoint_id:
            checkpoint_run.complete_step(checkpoint_id, state=state, next_nodes=["user_window_aggregation"])

        report = (state.get("report") or {}).get("final")
        if not report:
            if pr_reviews:
                with trace.span(category="node", name="user_window_aggregation", metadata={"reviewed_prs": len(pr_reviews)}):
                    aggregation = run_thread_pool_tasks(
                        tasks=[ThreadPoolTask(
                            task_id="user-window:aggregate",
                            fn=lambda: UserWindowAggregationNode(self.llm_client, self.args, checkpoint_run).run(
                                query_params, repo_context, pr_reviews,
                                ranked_pull_request_summaries, failed_pr_reviews, pr_fanout,
                            ),
                        )],
                        task_group="user_window_aggregation", max_workers=1,
                        max_retries=self.args.max_review_retries, max_failed_tasks=0,
                        retry_base_seconds=self.args.review_retry_base_seconds,
                        attempt_timeout_seconds=getattr(self.args, "review_attempt_timeout_seconds", None),
                    )
                    if aggregation["failures"]:
                        if checkpoint_run and checkpoint_run.versions:
                            checkpoint_run.versions.check_current()
                        raise TaskFailedError(aggregation["failures"][0]["error"])
                    report = aggregation["successes"][0]["result"]
                    state = merge_state(state, {"execution": {"user_aggregation_thread_pool": _fanout_summary(aggregation)}})
            else:
                report = _fallback_user_report(
                    repo=self.args.repo,
                    owner=self.args.owner,
                    query_params=query_params,
                    failures=failed_pr_reviews,
                    coverage=_coverage_summary(pr_fanout),
                )
            state = merge_state(state, {"report": {"final": report}})
            _checkpoint_boundary(checkpoint_run, state=state, step_key="user_window_aggregation", next_nodes=["export"])

        metadata = {
            "repo": self.args.repo,
            "owner": self.args.owner,
            "after": query_params.get("after"),
            "before": query_params.get("before"),
        }
        state = merge_state(state, {"input": {"metadata": metadata}})
        if checkpoint_run and checkpoint_run.versions:
            state["_durability"] = {"input_generation": checkpoint_run.versions.generation,
                                    "pending_tasks": [item.get("task_id") for item in failed_pr_reviews]}
        output_base = _review_output_base(
            Path(self.args.output_dir),
            self.args.repo,
            self.args.owner,
            query_params.get("after"),
            query_params.get("before"),
        )
        markdown_path = output_base.with_suffix(".md")
        json_output_path = output_base.with_suffix(".json")
        trace_output_path = output_base.with_name(f"{output_base.name}_run_trace.json")
        metrics = _build_user_review_metrics(state, trace)
        trace_payload = trace.finish(status=_trace_status(metrics), metrics=metrics)
        state = merge_state(
            state,
            {
                "execution": {
                    "run_trace": {
                        "run_id": trace.run_id,
                        "status": trace_payload["status"],
                        "metrics": metrics,
                        "aggregate": trace_payload["aggregate"],
                    }
                },
                "outputs": {
                    "markdown": str(markdown_path),
                    "json": str(json_output_path),
                    "trace": str(trace_output_path),
                }
            },
        )
        versions = checkpoint_run.versions if checkpoint_run else None
        with versions.publication_guard() if versions else nullcontext():
            markdown_path = export_markdown(render_user_review_markdown(report, metadata), output_base.with_suffix(".md"))
            json_path = export_json(_review_state_export_payload(state), json_output_path)
            trace_path = export_json(trace_payload, trace_output_path)
        _checkpoint_boundary(checkpoint_run, state=state, step_key="export", next_nodes=[])
        readers.close()
        if versions:
            collection = versions.collect(state)
            trace.record_event(category="checkpoint", name="version_gc", status="success", latency_ms=0, metadata=collection)
            # GC is deliberately after the durable export boundary. Include
            # its outcome in the trace artifact, including deferred cleanup.
            with versions.publication_guard():
                export_json(trace.finish(status=_trace_status(metrics), metrics=metrics), trace_output_path)
        return {"metadata": metadata, "report": report, "outputs": [markdown_path, json_path, trace_path], "state": state}


@dataclass
class UserLLMReviewBatchNode:
    """Run LLM review for discovered users with user-level fan-out."""

    service: GitHubChangeService
    args: argparse.Namespace
    llm_client: OpenAIReviewClient
    trace: ReviewRunTrace | None = None

    def run(self) -> dict[str, Any]:
        period = _period_from_args(self.args)
        query_params = build_query_params(self.args, owner=None, period=period)
        trace = self.trace or _new_review_trace(
            args=self.args,
            mode="multi_user_review",
            owner="all_users",
            query_params=query_params,
        )
        _attach_trace(self.service, trace)
        state = merge_state(
            empty_review_state(),
            {
                "input": {
                    "mode": "multi_user_review",
                    "repo": self.args.repo,
                    "owner": "all_users",
                    "status": self.args.status,
                    "query_params": query_params,
                    "after": query_params.get("after"),
                    "before": query_params.get("before"),
                    "limit": self.args.limit,
                    "run_id": trace.run_id,
                }
            },
        )
        with trace.span(category="node", name="discover_users", metadata={"repo": self.args.repo}):
            users = self.service.discover_users(query_params, limit=self.args.limit)
        if not self.args.include_bots:
            users = [user for user in users if not is_bot_user(user)]
        state = merge_state(state, {"plan": {"discovered_users": users}})

        with trace.span(category="node", name="user_review_fanout", metadata={"user_count": len(users)}):
            fanout = run_thread_pool_tasks(
                tasks=[
                    ThreadPoolTask(
                        task_id=f"user-{user}",
                        fn=lambda user=user: UserLLMReviewNode(
                            _clone_service(self.service),
                            _args_for_owner(self.args, user),
                            _clone_llm_client(self.llm_client, None),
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
        state = merge_state(
            state,
            {
                "artifacts": {"user_results": _public_user_results(results)},
                "execution": {
                    "user_review_thread_pool": _fanout_summary(fanout),
                    "failed_user_reviews": _public_failures(fanout),
                },
            },
        )
        batch_metadata = {
            "repo": self.args.repo,
            "owner": "all_users",
            "after": query_params.get("after"),
            "before": query_params.get("before"),
        }
        state = merge_state(state, {"input": {"metadata": batch_metadata}})
        batch_base = _review_output_base(
            Path(self.args.output_dir),
            self.args.repo,
            "all_users",
            query_params.get("after"),
            query_params.get("before"),
        )
        batch_output_path = batch_base.with_name(f"{batch_base.name}_batch.json")
        trace_output_path = batch_base.with_name(f"{batch_base.name}_batch_run_trace.json")
        batch_metrics = _build_batch_review_metrics(results, fanout, trace)
        trace_payload = trace.finish(status=_trace_status(batch_metrics), metrics=batch_metrics)
        state = merge_state(
            state,
            {
                "execution": {
                    "run_trace": {
                        "run_id": trace.run_id,
                        "status": trace_payload["status"],
                        "metrics": batch_metrics,
                        "aggregate": trace_payload["aggregate"],
                    }
                },
                "outputs": {
                    "review_files": [str(output) for output in outputs],
                    "batch_json": str(batch_output_path),
                    "trace": str(trace_output_path),
                }
            },
        )
        batch_state = exportable_state(state)
        batch_path = export_json(
            {
                "state": batch_state,
                "input": batch_state["input"],
                "plan": batch_state["plan"],
                "artifacts": batch_state["artifacts"],
                "execution": batch_state["execution"],
                "outputs": batch_state["outputs"],
                "metadata": batch_metadata,
                "user_review_thread_pool": _fanout_summary(fanout),
                "failed_user_reviews": _public_failures(fanout),
                "successful_users": [result.get("metadata", {}).get("owner") for result in results],
                "output_files": [str(output) for output in outputs],
            },
            batch_output_path,
        )
        trace_path = export_json(trace_payload, trace_output_path)
        outputs.append(batch_path)
        outputs.append(trace_path)
        return {
            "outputs": outputs,
            "reports": [result.get("report") for result in results],
            "results": results,
            "failed_user_reviews": _public_failures(fanout),
            "user_review_thread_pool": _fanout_summary(fanout),
            "state": state,
        }


def _review_state_export_payload(state: dict[str, Any]) -> dict[str, Any]:
    public_state = exportable_state(state)
    return {
        "state": public_state,
        "input": public_state["input"],
        "context": public_state["context"],
        "plan": public_state["plan"],
        "artifacts": public_state["artifacts"],
        "execution": public_state["execution"],
        "report_namespace": public_state["report"],
        "outputs": public_state["outputs"],
        "metadata": public_state["input"].get("metadata", {}),
        "repository_context": public_state["context"].get("repository", {}),
        "review_plan": public_state["plan"].get("review_plan", {}),
        "report": public_state["report"].get("final", {}),
        "pr_reviews": public_state["artifacts"].get("pr_reviews", []),
        "failed_pr_reviews": public_state["execution"].get("failed_pr_reviews", []),
        "pr_review_thread_pool": public_state["execution"].get("pr_review_thread_pool", {}),
    }


def _public_user_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "metadata": result.get("metadata") or {},
            "report": result.get("report") or {},
            "outputs": [str(output) for output in result.get("outputs", [])],
        }
        for result in results
    ]


def _new_review_trace(
    *,
    args: argparse.Namespace,
    mode: str,
    owner: str | None,
    query_params: dict[str, Any],
    run_id: str | None = None,
    thread_id: str | None = None,
) -> ReviewRunTrace:
    after = query_params.get("after") or "latest"
    before = query_params.get("before") or "open"
    owner_part = owner or "all_users"
    resolved_run_id = run_id or f"github_{safe_repo(args.repo)}_{owner_part}_{after}_to_{before}_{mode}"
    return ReviewRunTrace(
        run_id=resolved_run_id,
        metadata={
            "mode": mode,
            "repo": args.repo,
            "owner": owner_part,
            "after": query_params.get("after"),
            "before": query_params.get("before"),
            "status": args.status,
            "model": getattr(args, "review_model", None),
            "thread_id": thread_id,
        },
        input_cost_per_1m=getattr(args, "openai_input_cost_per_1m", 0.0),
        output_cost_per_1m=getattr(args, "openai_output_cost_per_1m", 0.0),
    )


def _review_thread_id(
    *,
    args: argparse.Namespace,
    mode: str,
    owner: str | None,
    query_params: dict[str, Any],
) -> str:
    explicit = getattr(args, "thread_id", None)
    if explicit:
        return str(explicit)
    after = query_params.get("after") or "latest"
    before = query_params.get("before") or "open"
    owner_part = owner or "all_users"
    return f"github:{safe_repo(args.repo)}:{owner_part}:{after}:{before}:{mode}"


def _workflow_frozen_request(
    *,
    args: argparse.Namespace,
    mode: str,
    owner: str | None,
    query_params: dict[str, Any],
) -> dict[str, Any]:
    """Freeze workflow inputs that can alter business artifacts."""
    return {
        "workflow": "github_ai_review",
        "version": 1,
        "mode": mode,
        "repo": args.repo,
        "owner": owner,
        "query_params": query_params,
        "limit": args.limit,
        "review_model": getattr(args, "review_model", None),
        "review_contract_digest": request_digest(
            {
                "chunk_instructions": CHUNK_REVIEW_INSTRUCTIONS,
                "pr_instructions": PR_AGGREGATE_INSTRUCTIONS,
                "user_instructions": AGGREGATE_INSTRUCTIONS,
                "chunk_schema": CHUNK_REVIEW_SCHEMA,
                "pr_schema": PR_REVIEW_SCHEMA,
                "user_schema": USER_REPORT_SCHEMA,
            }
        ),
        "include_readme_context": args.include_readme_context,
        "max_readme_chars": args.max_readme_chars,
        "max_chunk_chars": args.max_chunk_chars,
        "max_subchunks_per_hunk": args.max_subchunks_per_hunk,
        "max_file_chunks": args.max_file_chunks,
    }


def _new_checkpoint_run(
    *,
    args: argparse.Namespace,
    thread_id: str,
    run_id: str,
    frozen_request: dict[str, Any],
) -> CheckpointRun | None:
    if not getattr(args, "checkpoint_enabled", True):
        return None
    database_url = getattr(args, "checkpoint_database_url", None)
    if not database_url:
        raise ValueError("Set CHECKPOINT_DATABASE_URL or --checkpoint-database-url for PostgreSQL persistence")
    store = CheckpointStore(
        database_url,
        schema=getattr(args, "checkpoint_schema", "github_ai_review"),
        pool_size=getattr(args, "checkpoint_pool_size", 8),
    )
    return CheckpointRun(
        store=store,
        thread_id=thread_id,
        run_id=run_id,
        frozen_request=frozen_request,
        resume=bool(getattr(args, "resume", True)),
    )


def _configure_llm_persistence(llm_client: object, checkpoint_run: CheckpointRun | None) -> None:
    configure = getattr(llm_client, "configure_persistence", None)
    if not callable(configure):
        return
    configure(
        SideEffectStore(checkpoint_run.store) if checkpoint_run else None,
        thread_id=checkpoint_run.thread_id if checkpoint_run else None,
        run_id=checkpoint_run.run_id if checkpoint_run else None,
    )


def _checkpoint_boundary(
    checkpoint_run: CheckpointRun | None,
    *,
    state: dict[str, Any],
    step_key: str,
    next_nodes: list[str],
) -> None:
    if checkpoint_run is None:
        return
    checkpoint_id = checkpoint_run.start_step(
        state=state,
        step_key=step_key,
        next_nodes=next_nodes,
        replay_policy=_review_replay_policy(step_key, state),
    )
    checkpoint_run.complete_step(checkpoint_id, state=state, next_nodes=next_nodes)


def _review_replay_policy(step_key: str, state: dict[str, Any]) -> ReplayPolicy:
    """Only opt known transitions into rollback; never infer safety from a name alone."""
    if step_key == "initialize":
        return ReplayPolicy.safe("Initialization has no external side effects")
    if ((state.get("execution") or {}).get("checkpoint", {}).get("input_versioning") == 1
            and step_key in {"build_repo_context", "review_plan", "pr_review", "user_window_aggregation", "export"}):
        return ReplayPolicy.safe(
            "Rebuild from independently committed, digest-checked source/task inputs; source drift requires a controller generation switch and provider retries retain frozen bodies"
        )
    if step_key not in {"pr_review", "user_window_aggregation", "export"}:
        return ReplayPolicy(reason="This step may read live external inputs or has no replay contract")
    context = state.get("context") or {}
    runtime = state.get("_runtime") or {}
    plan = runtime.get("review_plan") or {}
    candidates = plan.get("selected_candidates")
    if not context.get("repository") or not isinstance(candidates, list):
        return ReplayPolicy(reason="Repository context and review plan are not frozen")
    if step_key == "pr_review" and any(candidate.get("files") is None for candidate in candidates):
        return ReplayPolicy(reason="PR review would fetch live files instead of replaying frozen files")
    return ReplayPolicy.safe(
        "Reuse frozen review inputs, committed worker writes and the existing side-effect ledger; exports replace the same report files",
        frozen_channels={"context": context, "_runtime": runtime},
    )


def _fanout_checkpoint_options(
    checkpoint_run: CheckpointRun | None,
    checkpoint_id: str | None,
    *,
    channel: str,
    task_path: str,
    tasks: list[ThreadPoolTask],
) -> dict[str, Any]:
    if checkpoint_run is None or checkpoint_id is None:
        return {}
    recovered = checkpoint_run.recovered_envelopes(channel, tasks)
    if checkpoint_run.versions and channel in {"pr_review", "chunk_review"}:
        for task_id in recovered:
            checkpoint_run.versions.rebind_recovered(task_id, whole_pr=channel == "pr_review")
    return {
        "recovered_envelopes": recovered,
        "envelope_sink": lambda envelope: checkpoint_run.write_envelope(
            checkpoint_id,
            channel=channel,
            task_path=task_path,
            envelope=envelope,
        ),
    }


def _attach_trace(target: object, trace: ReviewRunTrace | None) -> None:
    setter = getattr(target, "set_trace", None)
    if callable(setter):
        setter(trace)


def _clone_llm_client(llm_client: OpenAIReviewClient, trace: ReviewRunTrace | None) -> OpenAIReviewClient:
    clone = getattr(llm_client, "clone_with_trace", None)
    if callable(clone):
        return clone(trace)
    return llm_client


def _build_user_review_metrics(state: dict[str, Any], trace: ReviewRunTrace) -> dict[str, Any]:
    public_state = exportable_state(state)
    review_plan = public_state["plan"].get("review_plan") or {}
    execution = public_state["execution"]
    pr_reviews = public_state["artifacts"].get("pr_reviews") or []
    failed_pr_reviews = execution.get("failed_pr_reviews") or []
    trace_aggregate = trace.aggregate()

    total_prs = int(review_plan.get("candidate_count") or 0)
    reviewed_prs = len(pr_reviews)
    failed_prs = len(failed_pr_reviews)
    reviewed_chunks = sum(len(item.get("chunk_reviews") or []) for item in pr_reviews)
    planned_chunks = sum(
        int(((item.get("triage_result") or {}).get("selection_policy") or {}).get("selected_chunk_count") or 0)
        for item in pr_reviews
    )
    chunk_warnings = [warning for item in pr_reviews for warning in item.get("chunk_warnings", [])]
    omission_warning_count = sum(1 for warning in chunk_warnings if "omitted" in str(warning).lower())
    selected_not_reviewed_chunks = max(planned_chunks - reviewed_chunks, 0)

    retry_count = _fanout_metric_sum(execution, "retry_count")
    timeout_count = _fanout_metric_sum(execution, "timed_out_attempt_count")
    total_latency_ms = trace.to_dict()["total_latency_ms"]
    success_rate = round(reviewed_prs / total_prs, 4) if total_prs else 0.0
    coverage_status = "complete"
    if failed_prs or selected_not_reviewed_chunks or omission_warning_count:
        coverage_status = "partial" if reviewed_prs else "failed"

    return {
        "total_prs": total_prs,
        "reviewed_prs": reviewed_prs,
        "failed_prs": failed_prs,
        "planned_chunks": planned_chunks,
        "reviewed_chunks": reviewed_chunks,
        "omitted_chunks": selected_not_reviewed_chunks,
        "chunk_omission_warning_count": omission_warning_count,
        "total_latency_ms": total_latency_ms,
        "llm_latency_ms": trace_aggregate["llm_latency_ms"],
        "github_latency_ms": trace_aggregate["github_latency_ms"],
        "total_tokens": trace_aggregate["total_tokens"],
        "input_tokens": trace_aggregate["input_tokens"],
        "output_tokens": trace_aggregate["output_tokens"],
        "estimated_cost_usd": trace_aggregate["estimated_cost_usd"],
        "retry_count": retry_count,
        "timeout_count": timeout_count,
        "success_rate": success_rate,
        "coverage_status": coverage_status,
        "llm_call_count": trace_aggregate["llm_call_count"],
        "github_call_count": trace_aggregate["github_call_count"],
    }


def _build_batch_review_metrics(
    results: list[dict[str, Any]],
    fanout: dict[str, Any],
    trace: ReviewRunTrace,
) -> dict[str, Any]:
    trace_aggregate = trace.aggregate()
    child_metrics = [
        ((result.get("state") or {}).get("execution") or {}).get("run_trace", {}).get("metrics") or {}
        for result in results
    ]
    total_prs = sum(int(metrics.get("total_prs") or 0) for metrics in child_metrics)
    reviewed_prs = sum(int(metrics.get("reviewed_prs") or 0) for metrics in child_metrics)
    failed_prs = sum(int(metrics.get("failed_prs") or 0) for metrics in child_metrics)
    reviewed_chunks = sum(int(metrics.get("reviewed_chunks") or 0) for metrics in child_metrics)
    omitted_chunks = sum(int(metrics.get("omitted_chunks") or 0) for metrics in child_metrics)
    child_tokens = sum(int(metrics.get("total_tokens") or 0) for metrics in child_metrics)
    child_cost = sum(float(metrics.get("estimated_cost_usd") or 0.0) for metrics in child_metrics)
    child_llm_latency = sum(int(metrics.get("llm_latency_ms") or 0) for metrics in child_metrics)
    child_github_latency = sum(int(metrics.get("github_latency_ms") or 0) for metrics in child_metrics)
    success_rate = round(reviewed_prs / total_prs, 4) if total_prs else 0.0
    failed_users = int(fanout.get("failed_count") or 0)

    return {
        "total_users": int(fanout.get("total_count") or 0),
        "reviewed_users": int(fanout.get("success_count") or 0),
        "failed_users": failed_users,
        "total_prs": total_prs,
        "reviewed_prs": reviewed_prs,
        "failed_prs": failed_prs,
        "reviewed_chunks": reviewed_chunks,
        "omitted_chunks": omitted_chunks,
        "total_latency_ms": trace.to_dict()["total_latency_ms"],
        "llm_latency_ms": trace_aggregate["llm_latency_ms"] + child_llm_latency,
        "github_latency_ms": trace_aggregate["github_latency_ms"] + child_github_latency,
        "total_tokens": trace_aggregate["total_tokens"] + child_tokens,
        "estimated_cost_usd": round(trace_aggregate["estimated_cost_usd"] + child_cost, 8),
        "retry_count": int(fanout.get("retry_count") or 0) + sum(int(metrics.get("retry_count") or 0) for metrics in child_metrics),
        "timeout_count": int(fanout.get("timed_out_attempt_count") or 0) + sum(int(metrics.get("timeout_count") or 0) for metrics in child_metrics),
        "success_rate": success_rate,
        "coverage_status": "failed" if failed_users and not results else "partial" if failed_users else "complete",
        "llm_call_count": trace_aggregate["llm_call_count"] + sum(int(metrics.get("llm_call_count") or 0) for metrics in child_metrics),
        "github_call_count": trace_aggregate["github_call_count"] + sum(int(metrics.get("github_call_count") or 0) for metrics in child_metrics),
    }


def _fanout_metric_sum(execution: dict[str, Any], metric: str) -> int:
    total = 0
    for value in execution.values():
        if isinstance(value, dict) and "task_group" in value:
            total += int(value.get(metric) or 0)
    return total


def _trace_status(metrics: dict[str, Any]) -> str:
    coverage_status = metrics.get("coverage_status")
    if coverage_status == "failed":
        return "failed"
    if coverage_status == "partial":
        return "partial_success"
    return "success"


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
    if values.get("thread_id"):
        values["thread_id"] = f"{values['thread_id']}:user:{owner}"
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


def _stable_failures(failures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Business coverage, not attempt timing/counts, belongs in LLM evidence."""
    return [{"task_id": item.get("task_id"), "task_group": item.get("task_group"),
             "error": {key: (item.get("error") or {}).get(key)
                       for key in ("type", "retryable", "status_code")}}
            for item in sorted(failures, key=lambda item: str(item.get("task_id")))]


def _versioned_completion(llm_client: Any, checkpoint_run: CheckpointRun | None, *,
                          task_id: str, pr_number: int | None, evidence: Any,
                          **request: Any) -> dict[str, Any]:
    versions = checkpoint_run.versions if checkpoint_run else None
    if not versions:
        return llm_client.complete_json(**request)
    source_ids = ["source:context", "source:search"]
    if pr_number is not None:
        source_ids.append(f"source:pr-{pr_number}:files")
    else:
        with versions.store._connect() as connection:
            source_ids = [row["task_id"] for row in connection.execute(
                "SELECT task_id FROM review_task_heads WHERE thread_id = %s AND request_digest = %s AND kind = 'source' ORDER BY task_id",
                versions.scope,
            )]
    sources = versions.sources(source_ids)
    inputs = {"request": request, "model": getattr(llm_client, "model", None)}
    return versions.call(task_id, inputs, sources, evidence,
                         lambda frozen: llm_client.complete_json(**frozen["request"]))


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


def _deterministic_pr_priority_summary(change: dict[str, Any], file_summary: list[dict[str, Any]]) -> dict[str, Any]:
    total_files = len(file_summary)
    additions = sum(int(item.get("additions") or 0) for item in file_summary)
    deletions = sum(int(item.get("deletions") or 0) for item in file_summary)
    total_changes = sum(int(item.get("changes") or 0) for item in file_summary)
    if total_changes == 0:
        total_changes = additions + deletions

    source_count = _classified_count(file_summary, "is_source")
    test_count = _classified_count(file_summary, "is_test")
    docs_count = _classified_count(file_summary, "is_docs")
    config_count = _classified_count(file_summary, "is_config")
    docs_only = total_files > 0 and docs_count == total_files

    score = 0.08
    score += min(total_changes / 1000, 0.30)
    score += min(total_files / 30, 0.15)
    if source_count:
        score += 0.25
    if test_count:
        score += 0.07
    if config_count:
        score += 0.08
    if _change_text_has_risk_terms(change):
        score += 0.10
    if docs_only:
        score = min(score, 0.30)

    score = round(min(1.0, max(0.05, score)), 2)
    risk_level = _risk_level_from_priority(score, total_changes=total_changes, source_count=source_count)
    key_files = [
        str(item.get("filename") or "")
        for item in sorted(file_summary, key=lambda item: int(item.get("changes") or 0), reverse=True)[:8]
        if item.get("filename")
    ]
    description_excerpt = _truncate_line(" ".join(str(change.get("description") or "").split()), 360)
    title = str(change.get("title") or change.get("subject") or "")
    summary = (
        f"{title or 'Untitled PR'} touches {total_files} file(s), "
        f"{total_changes} changed line(s), with {source_count} source, "
        f"{test_count} test, {docs_count} docs, and {config_count} config file(s)."
    )
    return {
        "pr_number": change.get("number"),
        "summary": summary,
        "score": score,
        "risk_level": risk_level,
        "reason": _priority_reason(source_count, test_count, docs_count, config_count, total_changes, docs_only),
        "key_files": key_files,
        "recommended_focus": _pr_focus_areas(source_count, test_count, docs_count, config_count, key_files),
        "description_excerpt": description_excerpt,
        "change_stats": {
            "files": total_files,
            "additions": additions,
            "deletions": deletions,
            "changes": total_changes,
            "source_files": source_count,
            "test_files": test_count,
            "docs_files": docs_count,
            "config_files": config_count,
        },
        "scoring_method": "deterministic_pr_metadata",
    }


def _deterministic_chunk_priority_summary(summary: dict[str, Any], chunk: dict[str, Any]) -> dict[str, Any]:
    path_flags = summary.get("path_classification") or {}
    chars = int(summary.get("chars") or 0)
    added_count = int(summary.get("added_line_count") or 0)
    deleted_count = int(summary.get("deleted_line_count") or 0)
    is_oversized = bool(summary.get("is_oversized"))

    score = 0.08
    score += min(chars / 18_000, 0.22)
    score += min((added_count + deleted_count) / 250, 0.18)
    if path_flags.get("is_source"):
        score += 0.28
    if path_flags.get("is_test"):
        score += 0.08
    if path_flags.get("is_config"):
        score += 0.08
    if is_oversized:
        score += 0.10
    if _chunk_has_risk_terms(summary):
        score += 0.10
    if path_flags.get("is_docs") and not path_flags.get("is_source"):
        score = min(score, 0.35)

    score = round(min(1.0, max(0.05, score)), 2)
    risk_level = "high" if score >= 0.70 else "medium" if score >= 0.35 else "low"
    file_path = str(summary.get("file") or chunk.get("file") or "")
    chunk_id = str(summary.get("chunk_id") or chunk.get("chunk_id") or "")
    hunk = summary.get("hunk_header") or "no hunk header"
    return {
        "chunk_id": chunk_id,
        "summary": f"{file_path} {summary.get('chunk_type') or 'chunk'} around {hunk}.",
        "score": score,
        "risk_level": risk_level,
        "reason": _chunk_priority_reason(summary, path_flags, is_oversized),
        "focus_areas": _chunk_focus_areas(file_path, path_flags, summary),
        "scoring_method": "deterministic_chunk_metadata",
    }


def _classified_count(file_summary: list[dict[str, Any]], key: str) -> int:
    return sum(1 for item in file_summary if (item.get("path_classification") or {}).get(key))


def _change_text_has_risk_terms(change: dict[str, Any]) -> bool:
    text = f"{change.get('title') or ''} {change.get('description') or ''}".lower()
    terms = ("security", "auth", "permission", "unsafe", "url", "parser", "cache", "retry", "timeout", "race")
    return any(term in text for term in terms)


def _chunk_has_risk_terms(summary: dict[str, Any]) -> bool:
    text = " ".join(
        [
            str(summary.get("hunk_header") or ""),
            " ".join(str(item) for item in summary.get("added_line_samples") or []),
            " ".join(str(item) for item in summary.get("deleted_line_samples") or []),
        ]
    ).lower()
    terms = ("security", "auth", "permission", "unsafe", "url", "parser", "cache", "retry", "timeout", "race")
    return any(term in text for term in terms)


def _risk_level_from_priority(score: float, *, total_changes: int, source_count: int) -> str:
    if score >= 0.75 or total_changes >= 800 or source_count >= 8:
        return "high"
    if score >= 0.40 or source_count > 0:
        return "medium"
    return "low"


def _priority_reason(
    source_count: int,
    test_count: int,
    docs_count: int,
    config_count: int,
    total_changes: int,
    docs_only: bool,
) -> str:
    if docs_only:
        return "Documentation-only change; reviewed with lower deterministic priority but not filtered out."
    signals = []
    if source_count:
        signals.append(f"{source_count} source file(s)")
    if test_count:
        signals.append(f"{test_count} test file(s)")
    if config_count:
        signals.append(f"{config_count} config file(s)")
    if docs_count:
        signals.append(f"{docs_count} docs file(s)")
    signals.append(f"{total_changes} changed line(s)")
    return "Priority is based on " + ", ".join(signals) + "."


def _pr_focus_areas(source_count: int, test_count: int, docs_count: int, config_count: int, key_files: list[str]) -> list[str]:
    focus: list[str] = []
    if source_count:
        focus.append("Review source behavior and public API impact.")
    if test_count:
        focus.append("Check whether tests assert the changed behavior.")
    elif source_count:
        focus.append("Look for missing regression coverage.")
    if config_count:
        focus.append("Check config/runtime compatibility.")
    if docs_count and not source_count:
        focus.append("Validate docs accuracy against current behavior.")
    if key_files:
        focus.append("Prioritize high-change files: " + ", ".join(key_files[:3]))
    return focus or ["Review changed files for correctness and test coverage."]


def _chunk_priority_reason(summary: dict[str, Any], path_flags: dict[str, Any], is_oversized: bool) -> str:
    reasons: list[str] = []
    if path_flags.get("is_source"):
        reasons.append("source code")
    if path_flags.get("is_test"):
        reasons.append("test code")
    if path_flags.get("is_config"):
        reasons.append("configuration")
    if path_flags.get("is_docs") and not reasons:
        reasons.append("documentation")
    if is_oversized:
        reasons.append("oversized hunk/subchunk")
    reasons.append(f"{summary.get('chars') or 0} chars")
    return "Priority is based on " + ", ".join(reasons) + "."


def _chunk_focus_areas(file_path: str, path_flags: dict[str, Any], summary: dict[str, Any]) -> list[str]:
    focus: list[str] = []
    if path_flags.get("is_source"):
        focus.append("Behavioral correctness")
    if path_flags.get("is_test"):
        focus.append("Regression coverage")
    if path_flags.get("is_config"):
        focus.append("Configuration/runtime impact")
    if path_flags.get("is_docs") and not focus:
        focus.append("Documentation accuracy")
    if summary.get("hunk_header"):
        focus.append(f"Hunk context: {summary['hunk_header']}")
    if file_path:
        focus.append(f"Changed file: {file_path}")
    return focus or ["Patch correctness"]


def _rank_pr_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ranked = sorted(
        candidates,
        key=lambda item: (
            -float(item.get("pull_request_priority", {}).get("score") or 0),
            int(item.get("pull_request", {}).get("number") or 0),
        ),
    )
    output: list[dict[str, Any]] = []
    for rank, candidate in enumerate(ranked, start=1):
        item = dict(candidate)
        priority_summary = dict(candidate.get("pull_request_priority") or {})
        priority_summary["rank"] = rank
        item["pull_request_priority"] = priority_summary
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
                "pull_request_priority": _fallback_pr_priority_summary(change, failure),
            }
        )
    return candidates


def _fallback_pr_priority_summary(change: dict[str, Any], failure: dict[str, Any]) -> dict[str, Any]:
    error = failure.get("error") or {}
    error_type = error.get("type") or "unknown"
    return {
        "pr_number": change.get("number"),
        "summary": "Deterministic PR planning failed; this PR remains included for full review.",
        "score": 0.0,
        "risk_level": "unknown",
        "reason": f"Priority signal unavailable because pr_planning failed with error_type={error_type}.",
        "key_files": [],
        "recommended_focus": ["Run full PR review; priority score is unavailable."],
        "scoring_method": "fallback_after_pr_planning_failure",
        "priority_unavailable": True,
    }


def _rank_chunk_summaries_deterministically(
    chunk_summaries: list[dict[str, Any]],
    chunks_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    valid_reviews = [
        _deterministic_chunk_priority_summary(item, chunks_by_id[str(item.get("chunk_id") or "")])
        for item in chunk_summaries
        if str(item.get("chunk_id") or "") in chunks_by_id
    ]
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
        "ranked_pull_request_summaries": [candidate.get("pull_request_priority") for candidate in plan.get("ranked_candidates", [])],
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
    added_count = 0
    deleted_count = 0
    context_count = 0
    for line in patch.splitlines():
        if line.startswith("@@ ") and not header:
            header = _truncate_line(line)
            continue
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added_count += 1
            if len(added) < 6:
                added.append(_truncate_line(line))
        elif line.startswith("-"):
            deleted_count += 1
            if len(deleted) < 4:
                deleted.append(_truncate_line(line))
        elif line and not line.startswith(("+", "-")):
            context_count += 1
            if len(context) < 3:
                context.append(_truncate_line(line))
    return {
        "hunk_header": header,
        "added_line_count": added_count,
        "deleted_line_count": deleted_count,
        "context_line_count": context_count,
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
        "repo": change.get("repo"),
        "number": change.get("number"),
        "title": change.get("title") or change.get("subject"),
        "description": change.get("description") or "",
        "owner": change.get("owner"),
        "status": change.get("status"),
        "url": change.get("url"),
        "created_at": change.get("created_at"),
        "updated_at": change.get("updated_at"),
        "closed_at": change.get("closed_at"),
        "merged_at": change.get("merged_at"),
    }


def _review_output_base(output_dir: Path, repo: str, owner: str, after: object, before: object) -> Path:
    repo_part = safe_repo(repo)
    after_part = str(after or "latest")
    before_part = str(before or "open")
    return output_dir / "reviews" / f"github_{repo_part}_{owner}_{after_part}_to_{before_part}_ai_review"
