# Public Repository Selection

This document records the first-pass public repository screen for the GitHub REST based demo.

Window used for screening:

```text
2026-01-01..2026-06-30
```

Query shape:

```text
repo:OWNER/REPO is:pr is:merged merged:2026-01-01..2026-06-30
```

The goal is not to find the biggest repository. The goal is to find a project with enough merged PRs and enough distinct human authors that user/month contribution analysis is interesting, while keeping patch volume manageable for dry-run context generation.

## Recommended Candidates

### scrapy/scrapy

Observed in screen:

```text
Merged PRs in window: 182
Sampled PRs: 50
Sampled author count: 12
Top sampled authors: AdrianAtZyte, wRAR, tanishqtayade, MeGaurav4, greymoth-jp
```

Why it fits:

- Medium-sized Python project.
- Enough PR volume for monthly/user aggregation.
- Mix of core code, tests, and documentation.
- Less overwhelming than very large monorepos.

Recommended as the first public demo repo.

### python-poetry/poetry

Observed in screen:

```text
Merged PRs in window: 137
Sampled PRs: 50
Sampled author count: 13
Top sampled authors: radoering, dimbleby, dhimasardinata, theamodhshetty, Yijian6
```

Why it fits:

- Python packaging domain has clear core modules and user-facing behavior.
- Good mix of performance, dependency, and workflow changes.
- Strong fit for explaining technical contribution categories.

Recommended as the second public demo repo.

### celery/celery

Observed in screen:

```text
Merged PRs in window: 160
Sampled PRs: 50
Sampled author count: 24
Top sampled authors include dependabot[bot], diaxoaine, Nusnus, auvipy
```

Why it fits:

- Enough human contributor variety.
- Distributed systems/task queue domain makes risk ranking interesting.
- Needs bot filtering because dependency automation appears in the top sample.

Recommended after bot filtering is implemented.

## Secondary Candidates

### pallets/flask

Observed in screen:

```text
Merged PRs in window: 14
Sampled author count: 5
```

Good for a small controlled smoke test, but too small for a strong contribution-management demo.

### pytest-dev/pytest

Observed in screen:

```text
Merged PRs in window: 280
Sampled author count: 15
Top sampled authors include multiple bots
```

Useful, but bot and dependency-update noise is high. Use only after adding bot filtering and path/category filters.

### astral-sh/ruff

Observed in screen:

```text
Merged PRs in window: 2397
Sampled author count: 12
```

Very active and technically rich, but too large for a first demo. Use later when pagination, chunking, and sampling are mature.

## Rejected or Delayed

- `encode/httpx`: too few merged PRs in the screened window.
- `mkdocs/mkdocs`: no merged PRs in the screened window.
- `sphinx-doc/sphinx`: too few merged PRs for this specific window.
- `psf/requests`: useful for single-PR smoke tests, but the screened query had a transient API read error during sampling.
- `pydantic/pydantic`: likely useful, but the screened query had a transient API read error during sampling.

## Next Filters To Add

- Categorize changed paths into core code, tests, docs, config, CI, and dependencies.
- Add a maximum PR size filter for LLM context generation.
- Add author sampling for repositories with very high PR volume.

Already scaffolded:

- Bot accounts are excluded during `--all-users` discovery by default.
- Use `--include-bots` to include automation accounts.
