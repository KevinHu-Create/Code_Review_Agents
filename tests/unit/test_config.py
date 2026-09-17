import os

from github_ai_review.config import DEFAULT_REPO, load_env_file, parse_args, sanitized_args


def test_load_env_file_reads_key_value_pairs(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    env_path = tmp_path / ".env"
    env_path.write_text("GITHUB_TOKEN='abc123'\nIGNORED_WITHOUT_VALUE\n", encoding="utf-8")

    load_env_file(env_path)

    assert os.environ["GITHUB_TOKEN"] == "abc123"


def test_load_env_file_does_not_override_existing_environment(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "from-shell")
    env_path = tmp_path / ".env"
    env_path.write_text("GITHUB_TOKEN=from-file\n", encoding="utf-8")

    load_env_file(env_path)

    assert os.environ["GITHUB_TOKEN"] == "from-shell"


def test_parse_args_uses_github_token_from_env(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "abc123")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4o")
    monkeypatch.setenv("CHECKPOINT_DATABASE_URL", "postgresql://test:secret@127.0.0.1/test")

    args = parse_args([])

    assert args.github_token == "abc123"
    assert args.openai_api_key == "sk-test"
    assert args.review_model == "gpt-4o"
    assert args.openai_input_cost_per_1m == 0
    assert args.openai_output_cost_per_1m == 0
    assert args.user_review_workers == 2
    assert args.pr_review_workers == 2
    assert args.chunk_review_workers == 1
    assert args.max_review_retries == 2
    assert args.max_failed_review_tasks == 2
    assert args.review_attempt_timeout_seconds == 120.0
    assert args.checkpoint_enabled is True
    assert args.resume is True
    assert args.checkpoint_database_url == "postgresql://test:secret@127.0.0.1/test"
    assert args.checkpoint_schema == "github_ai_review"
    assert args.checkpoint_pool_size == 8
    assert sanitized_args(args)["checkpoint_database_url"] == "***"
    assert args.include_readme_context is True
    assert args.repo == DEFAULT_REPO
    assert sanitized_args(args)["github_token"] == "***"
    assert sanitized_args(args)["openai_api_key"] == "***"


def test_parse_args_uses_github_repo_from_env(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_REPO", "python-poetry/poetry")

    args = parse_args([])

    assert args.repo == "python-poetry/poetry"


def test_parse_args_repo_argument_overrides_default(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_REPO", "python-poetry/poetry")

    args = parse_args(["--repo", "scrapy/scrapy"])

    assert args.repo == "scrapy/scrapy"
