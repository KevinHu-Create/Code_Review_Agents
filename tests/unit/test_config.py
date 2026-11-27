import os

import pytest

from github_ai_review.config import DEFAULT_REPO, load_env_file, parse_args, sanitized_args


@pytest.mark.parametrize("flag", ["--max-file-chunks", "--max-subchunks-per-hunk"])
def test_removed_truncation_options_are_rejected(flag):
    with pytest.raises(SystemExit):
        parse_args([flag, "1"])


@pytest.mark.parametrize("limit", ["0", "-1"])
def test_chunk_size_must_be_positive(limit):
    with pytest.raises(SystemExit):
        parse_args(["--max-chunk-chars", limit])


@pytest.fixture(autouse=True)
def isolated_configuration_environment(tmp_path, monkeypatch):
    """Never read a developer's .env or inherit provider credentials in tests."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    for name in (
        "GITHUB_TOKEN", "GITHUB_REPO", "OPENAI_API_KEY", "OPENAI_MODEL",
        "OPENAI_INPUT_COST_PER_1M", "OPENAI_OUTPUT_COST_PER_1M",
        "CHECKPOINT_DATABASE_URL", "CHECKPOINT_SCHEMA", "NVIDIA_API_KEY", "DEEPSEEK_API_KEY",
        "LLM_PROVIDER", "LLM_BASE_URL", "LLM_API_KEY", "REVIEW_MODEL",
        "LLM_REASONING_EFFORT", "LLM_MAX_OUTPUT_TOKENS", "LLM_TIMEOUT_SECONDS",
        "REVIEW_ATTEMPT_TIMEOUT_SECONDS",
        "LLM_MAX_CONCURRENCY", "LLM_REQUESTS_PER_MINUTE",
        "LLM_BACKOFF_BASE_SECONDS", "LLM_BACKOFF_MAX_SECONDS",
    ):
        os.environ.pop(name, None)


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
    assert args.limit is None
    assert args.openai_input_cost_per_1m == 0
    assert args.openai_output_cost_per_1m == 0
    assert args.user_review_workers == 0
    assert args.pr_review_workers == 0
    assert args.chunk_review_workers == 0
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


def test_explicit_limit_is_a_positive_optional_safety_budget():
    assert parse_args(["--limit", "150"]).limit == 150
    for limit in ("0", "-1"):
        with pytest.raises(SystemExit):
            parse_args(["--limit", limit])


def test_openai_defaults_remain_backwards_compatible():
    args = parse_args([])
    assert args.llm_provider == "openai"
    assert args.llm_base_url == "https://api.openai.com/v1"
    assert args.llm_api_key is None
    assert args.review_model == "gpt-4o"
    assert args.llm_reasoning_effort is None
    assert args.llm_max_output_tokens is None
    assert args.llm_timeout_seconds == 300
    assert args.llm_max_concurrency == 0 and args.llm_requests_per_minute == 0


def test_provider_quota_does_not_impose_extra_worker_or_http_caps(monkeypatch):
    monkeypatch.setenv("LLM_REQUESTS_PER_MINUTE", "40")
    args = parse_args([])
    assert args.llm_requests_per_minute == 40
    assert args.llm_max_concurrency == 0
    assert args.user_review_workers == args.pr_review_workers == args.chunk_review_workers == 0


@pytest.mark.parametrize("flags", [
    ["--llm-max-concurrency", "-1"], ["--pr-review-workers", "-1"],
    ["--user-review-workers", "-1"], ["--chunk-review-workers", "-1"],
    ["--llm-requests-per-minute", "-1"], ["--llm-requests-per-minute", "nan"],
    ["--llm-requests-per-minute", "inf"], ["--llm-backoff-base-seconds", "-1"],
    ["--llm-backoff-max-seconds", "1"],
])
def test_invalid_provider_admission_config_fails_before_run(flags):
    with pytest.raises(SystemExit):
        parse_args(flags)


def test_provider_admission_env_and_cli_precedence(monkeypatch):
    monkeypatch.setenv("LLM_MAX_CONCURRENCY", "3")
    monkeypatch.setenv("LLM_REQUESTS_PER_MINUTE", "12")
    args = parse_args(["--llm-max-concurrency", "1"])
    assert args.llm_max_concurrency == 1 and args.llm_requests_per_minute == 12


def test_nvidia_uses_its_own_key_and_model_defaults(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "nvidia")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvidia-test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test-key")
    monkeypatch.setenv("OPENAI_MODEL", "openai-only-model")
    args = parse_args([])
    assert args.llm_provider == "nvidia"
    assert args.llm_base_url == "https://integrate.api.nvidia.com/v1"
    assert args.llm_api_key == "nvidia-test-key"
    assert args.review_model == "moonshotai/kimi-k3"
    assert args.llm_reasoning_effort == "max"
    assert args.llm_max_output_tokens == 16384
    assert sanitized_args(args)["llm_api_key"] == "***"
    assert "nvidia-test-key" not in str(sanitized_args(args))


@pytest.mark.parametrize(("provider", "other_key"), [
    ("nvidia", "OPENAI_API_KEY"), ("openai", "NVIDIA_API_KEY"),
    ("deepseek", "OPENAI_API_KEY"), ("deepseek", "NVIDIA_API_KEY"),
    ("nvidia", "DEEPSEEK_API_KEY"), ("openai", "DEEPSEEK_API_KEY"),
])
def test_missing_provider_key_never_falls_back_to_another_provider(monkeypatch, provider, other_key):
    monkeypatch.setenv(other_key, "wrong-provider-test-key")
    args = parse_args(["--llm-provider", provider])
    assert args.llm_api_key is None


@pytest.mark.parametrize("provider", ["openai", "nvidia", "deepseek"])
def test_shared_key_and_model_overrides_take_precedence(monkeypatch, provider):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test-key")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvidia-test-key")
    monkeypatch.setenv("OPENAI_MODEL", "openai-only-model")
    monkeypatch.setenv("LLM_API_KEY", "shared-test-key")
    monkeypatch.setenv("REVIEW_MODEL", "selected-test-model")
    args = parse_args(["--llm-provider", provider])
    assert args.llm_api_key == "shared-test-key"
    assert args.review_model == "selected-test-model"


def test_deepseek_uses_v41_flash_and_only_its_own_credentials(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "wrong-key")
    monkeypatch.setenv("NVIDIA_API_KEY", "wrong-key")
    monkeypatch.setenv("OPENAI_MODEL", "wrong-model")
    args = parse_args(["--llm-provider", "deepseek"])
    assert args.review_model == "deepseek-flash"
    assert args.llm_base_url == "https://api.deepseek.com"
    assert args.llm_api_key == "deepseek-test-key"
    assert args.llm_reasoning_effort == "high" and args.llm_max_output_tokens == 393216
    assert args.llm_max_concurrency == args.llm_requests_per_minute == 0
    assert "deepseek-test-key" not in repr(sanitized_args(args))


@pytest.mark.parametrize("effort", ["none", "low", "high", "max"])
def test_deepseek_reasoning_config(effort):
    args = parse_args(["--llm-provider", "deepseek", "--llm-reasoning-effort", effort])
    assert args.llm_reasoning_effort == effort


@pytest.mark.parametrize("flags", [
    ["--llm-reasoning-effort", "unsupported"], ["--llm-max-output-tokens", "393217"],
])
def test_deepseek_invalid_config_is_rejected(flags):
    with pytest.raises(SystemExit):
        parse_args(["--llm-provider", "deepseek", *flags])


def test_deepseek_overlay_does_not_inherit_generic_key_from_base_env(tmp_path):
    (tmp_path / ".env").write_text("LLM_API_KEY=wrong-key\nLLM_PROVIDER=nvidia\n")
    overlay = tmp_path / ".env.deepseek"
    overlay.write_text("LLM_PROVIDER=deepseek\nLLM_API_KEY=\nDEEPSEEK_API_KEY=selected-key\n")
    assert parse_args(["--env-file", str(overlay)]).llm_api_key == "selected-key"


def test_cli_overrides_provider_environment_and_legacy_openai_key(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_API_KEY", "environment-test-key")
    monkeypatch.setenv("REVIEW_MODEL", "environment-test-model")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "max")
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "16384")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "300")
    args = parse_args([
        "--llm-provider", "nvidia", "--llm-base-url", "https://example.invalid/v1",
        "--llm-api-key", "cli-test-key", "--review-model", "moonshotai/kimi-k3",
        "--llm-reasoning-effort", "low", "--llm-max-output-tokens", "1000",
        "--llm-timeout-seconds", "60", "--openai-api-key", "legacy-test-key",
    ])
    assert args.llm_provider == "nvidia"
    assert args.llm_base_url == "https://example.invalid/v1"
    assert args.llm_api_key == "cli-test-key"
    assert args.review_model == "moonshotai/kimi-k3"
    assert args.llm_reasoning_effort == "low"
    assert args.llm_max_output_tokens == 1000
    assert args.llm_timeout_seconds == 60


def test_legacy_openai_key_option_still_selects_the_openai_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "environment-test-key")
    args = parse_args(["--openai-api-key", "legacy-cli-test-key"])
    assert args.llm_api_key == "legacy-cli-test-key"


def test_explicit_env_overlay_precedes_base_file_but_follows_shell(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        "GITHUB_TOKEN=base-test-token\nLLM_PROVIDER=openai\n"
        "OPENAI_API_KEY=base-openai-test-key\nREVIEW_MODEL=base-model\n"
        "LLM_TIMEOUT_SECONDS=90\n", encoding="utf-8",
    )
    overlay = tmp_path / ".env.nvidia"
    overlay.write_text(
        "LLM_PROVIDER=nvidia\nNVIDIA_API_KEY=overlay-test-key\n"
        "REVIEW_MODEL=moonshotai/kimi-k3\nLLM_TIMEOUT_SECONDS=300\n"
        "REVIEW_ATTEMPT_TIMEOUT_SECONDS=360\n", encoding="utf-8",
    )
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "45")
    args = parse_args(["--env-file", str(overlay)])
    assert args.llm_provider == "nvidia"
    assert args.llm_api_key == "overlay-test-key"
    assert args.review_model == "moonshotai/kimi-k3"
    assert args.github_token == "base-test-token"
    assert args.llm_timeout_seconds == 45
    assert args.review_attempt_timeout_seconds == 360


def test_default_env_loading_still_works(tmp_path):
    (tmp_path / ".env").write_text("OPENAI_API_KEY=base-test-key\nOPENAI_MODEL=base-model\n", encoding="utf-8")
    args = parse_args([])
    assert args.llm_api_key == "base-test-key"
    assert args.review_model == "base-model"


@pytest.mark.parametrize("name", ["missing.env", "."])
def test_explicit_env_file_must_exist_and_be_a_regular_file(name):
    with pytest.raises(SystemExit):
        parse_args(["--env-file", name])


def test_explicit_env_file_must_be_valid_utf8(tmp_path, capsys):
    overlay = tmp_path / "invalid.env"
    overlay.write_bytes(b"LLM_API_KEY=secret-marker\xff")
    with pytest.raises(SystemExit):
        parse_args(["--env-file", str(overlay)])
    output = capsys.readouterr()
    assert "could not be read" in output.err
    assert "secret-marker" not in output.err + output.out


def test_invalid_provider_from_environment_is_rejected(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "unsupported")
    with pytest.raises(SystemExit):
        parse_args([])


@pytest.mark.parametrize("endpoint", [
    "https://user:secret-marker@example.invalid/v1",
    "https://example.invalid/v1?key=secret-marker",
    "https://example.invalid/v1#secret-marker",
    "https://example.invalid:secret-marker/v1",
    "ftp://example.invalid/v1", "https:///v1", " https://example.invalid/v1",
])
def test_invalid_endpoint_is_rejected_without_logging_its_contents(monkeypatch, capsys, endpoint):
    monkeypatch.setenv("LLM_BASE_URL", endpoint)
    with pytest.raises(SystemExit):
        parse_args([])
    output = capsys.readouterr()
    assert "secret-marker" not in output.err + output.out
    assert "--llm-base-url" in output.err


@pytest.mark.parametrize(("name", "value"), [
    ("LLM_MAX_OUTPUT_TOKENS", "0"), ("LLM_MAX_OUTPUT_TOKENS", "-1"),
    ("LLM_MAX_OUTPUT_TOKENS", "not-an-integer"),
    ("LLM_TIMEOUT_SECONDS", "0"), ("LLM_TIMEOUT_SECONDS", "-1"),
    ("LLM_TIMEOUT_SECONDS", "nan"), ("LLM_TIMEOUT_SECONDS", "inf"),
    ("REVIEW_ATTEMPT_TIMEOUT_SECONDS", "-1"),
])
def test_invalid_numeric_environment_is_rejected(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit):
        parse_args([])


@pytest.mark.parametrize(("option", "value"), [
    ("--llm-reasoning-effort", "medium"), ("--llm-max-output-tokens", "65537"),
])
def test_nvidia_kimi_rejects_unsupported_generation_parameters(option, value):
    with pytest.raises(SystemExit):
        parse_args(["--llm-provider", "nvidia", option, value])


@pytest.mark.parametrize("effort", ["low", "high", "max"])
def test_nvidia_kimi_accepts_supported_generation_parameters(effort):
    args = parse_args(["--llm-provider", "nvidia", "--llm-reasoning-effort", effort,
                       "--llm-max-output-tokens", "65536"])
    assert args.llm_reasoning_effort == effort
    assert args.llm_max_output_tokens == 65536
