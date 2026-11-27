"""The four independent evaluation blocks and their offline contract checks."""
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
DOMAINS = {
    "system": {"question": "Does persisted work recover safely?", "reports": "reports/recovery",
        "checks": ["tests/unit/test_checkpoint_contracts.py", "tests/unit/test_recovery_report.py"],
        "measurement": "Existing isolated PostgreSQL/process fault-injection suite; unchanged."},
    "tools": {"question": "Do fixed queries return the expected source?", "reports": "reports/tools",
        "checks": ["tests/unit/test_source_tools.py", "tests/unit/test_review_tools.py", "tests/unit/test_retrieval_eval.py", "tests/unit/test_tool_review.py"],
        "measurement": "Existing Scrapy fixed-query runner; no LLM or production chunking."},
    "trajectory": {"question": "What actually ran, retried, consumed tokens and crossed aggregation boundaries?",
        "reports": "reports/trajectory", "checks": ["tests/unit/test_tracing.py", "tests/unit/test_eval_domains.py"],
        "measurement": "Read-only trace diagnostics; semantic aggregation retention is optional future judging."},
    "business": {"question": "Which reference findings were covered, and how much input was reviewed?",
        "reports": "reports/business", "checks": [
            "tests/unit/test_chunking.py", "tests/unit/test_context_builder.py", "tests/unit/test_repo_context.py",
            "tests/unit/test_review_selection.py", "tests/unit/test_review_policy.py",
            "tests/unit/test_business_inputs.py", "tests/unit/test_business_execution.py",
            "tests/unit/test_business_scoring.py", "tests/unit/test_business_end_to_end.py",
            "tests/unit/test_business_runner_cli.py", "tests/integration/test_tool_review.py",
            "tests/unit/test_window_dataset.py"],
        "measurement": "Finding Quality + Scope Coverage + Execution Coverage; semantic match supplied independently."},
}


def check_owners():
    owners = {}
    for domain, spec in DOMAINS.items():
        for path in spec["checks"]:
            if path in owners or not (PROJECT / path).is_file():
                raise ValueError("Missing or duplicate eval check ownership: " + path)
            owners[path] = domain
    return owners
