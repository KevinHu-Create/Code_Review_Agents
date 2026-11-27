# Read-only review tools, v1

These tools belong to the **tools** layer of
[business evaluation](../evals/business/README.md). Fixed-query tool checks,
model-driven query selection, context delivery and final review quality have
separate contracts. Fixed-query evaluation does not upgrade `query_symbol` or
measure model selection. The frozen-window evaluator supports `--with-tools`.

The DeepSeek tool-review facade connects the existing production ChunkReviewNode
and PRAggregationNode to a durable native function-call loop in frozen-window
evaluation. The live GitHub CLI is unchanged: this arm requires a trusted local
source bundle, not an arbitrary live checkout. Whether tools improve finding
quality must be measured independently; implementation tests do not establish it.

The active policy returns at most 200 lines/read, 5 search matches and 8000
serialized characters/result. Oversized reads automatically return a clipped prefix,
not a range-limit error. Truncation remains visible. Each chunk has at most 10
retrieval rounds (one assistant batch, regardless of how many tools it contains),
plus final submission. There is no individual-tool-call cap; PR aggregation does
not inherit the chunk round cap. Normalized identical queries reuse previously delivered
evidence. Parent/head are fixed to the current integration, not the latest branch.
Window aggregation consumes PR reports only. Every model round uses a distinct
persisted invocation position and exact frozen request; SQL task versions store
tool arguments/results before the next model round. Restarts replay both.
DeepSeek requires intermediate `reasoning_content` to be passed back unchanged:
it is stored privately for protocol replay but omitted from traces/reports.
See [DeepSeek thinking tools](https://api-docs.deepseek.com/guides/thinking_mode/).

DeepSeek reviews now use `/beta/chat/completions` with all functions marked
`strict: true`. `submit_review` is a terminal output function, not a source
retrieval action: its arguments contain the report schema. This also applies to
PR/window reviews without source tools. We retain `high` reasoning and automatic
tool selection (forced named/required choices are unsupported in thinking mode).
A final submission must be alone; mixed submissions/source calls and plain-text
final answers fail closed. No silent downgrade to prompt-only JSON is allowed.
The schema compiler leaves string/array-length and array-uniqueness constraints to full local validation;
other unsupported keywords fail before dispatch. Source read ranges are explicit
integers; the host clips to 200 lines inclusive and then the character budget.
`result.read_window` records the requested range, range clipping and
`next_start_line`, calculated from actual delivered lines after both limits.
`matches` contains the actual ranges; `next_start_line=null` means no remaining
requested lines in the file, not that the whole file was reviewed. Oversized requests
do not expand a small request to the maximum. Invalid paths, versions and reversed
ranges remain errors. Review schemas still enforce fields,
types, enums and no extra properties at the server and locally.
See [DeepSeek strict tool contract](https://api-docs.deepseek.com/guides/tool_calls/).

Parsing failures report JSON line/column or schema keyword/path, plus submission
length/hash. Raw invalid provider content and reasoning are not put into public
logs. The endpoint/output policy is frozen into identity; old results remain
untouched and old rounds cannot silently resume under the new protocol.

## Batch planning and evidence-progress stopping

### Compact final reports

Chunk, PR, contributor and frozen-window prompts request concise JSON without
changing concern eligibility. Evidence/concern fields normally use 1-3 short
sentences with the condition, mechanism, impact and decisive source references;
recommendations normally use one actionable sentence. Summaries and test notes
must not duplicate full findings, and reconciliation is not a per-child written
retention log. Necessary conditions, references, uncertainty, independent findings
and window lineage remain mandatory. These are soft style targets: no schema
length limits, text post-truncation, finding-count cap or extra compression call
is introduced. Prompt-contract tests do not prove shorter model output or
unchanged semantic finding coverage; those require a fresh model run.

### Retrieval control

The reviewer is instructed to read the whole supplied chunk/context before
retrieval, plan its concrete evidence questions, and emit independent queries
together in one model response. All results in that batch are returned before
the next model round. Local reads are persisted in deterministic call order;
batching model turns does not require concurrent local Git subprocesses.
Dependent reads may follow a search; there is no one-round or total-call cap.
Before continuing, the reviewer must identify a specific unresolved question
requiring new evidence, and submit when no necessary gap remains. This is model
judgment, not an independently verified semantic-relevance score.

Policy `pinned-source-review-bounded-rounds-v6` keeps source retrieval optional:
the reviewer may submit immediately when supplied evidence is sufficient. Each
additional read must address a missing fact that could materially change a
finding or safety conclusion; known locations can be read without a preliminary
search. Independent necessary reads are batched, not padded with speculative
queries. Returned evidence should be interpreted before requesting more. The
chunk prompt checks relevant behavior constraints, counterexamples to material
safety claims, and applicable state/data-flow transitions using existing evidence
first. These are not mandatory retrieval checklists. Unresolvable external
dependency assumptions remain explicit conditional concerns, not reasons to
scan indefinitely. The model need not wait for the host's no-progress stop.
The ten-round chunk ceiling is a limit, not a target; it does not encourage filling
batches or requesting the maximum range. Its quality/cost effects require a new
model run to measure.

After the tenth chunk retrieval batch, the host removes source tools and allows
only `submit_review`, with an explicit budget-exhausted instruction. A host-written
limitation is appended to the report. Budget exhaustion is not a task failure and
does not discard findings. Invalid model queries consume a batch; transient source
or provider failures follow controller retry without granting extra retrieval
rounds. SQL replay reconstructs the count from persisted rounds/results, including
a crash at the limit or a failed final submission. Trace decisions contain rounds
used/remaining, the stage limit and `stop_reason=retrieval_round_budget`.

The host separately tracks delivered source-line units keyed by repository,
commit SHA, path, line number and line-content digest within one conversation.
This measures overlap with prior TOOL evidence, not similarity to the initial
diff, whole files on disk, or other chunk conversations. Only delivered lines
count, and a complete new empty search counts as new scoped negative evidence.
Incomplete/failed searches are never treated as proof of absence. Repetition
inside the same batch is also counted. Defaults, JSON key ordering/whitespace,
and equivalent clamped search limits are normalized for exact-query replay.

Overlap ratios are diagnostic only: no percentage threshold injects a reminder
or stops retrieval, and all new evidence is retained. Two consecutive batches with zero
new source lines AND zero new complete empty-search results remove the source
tools, leaving only strict `submit_review`. A batch containing errors, incomplete
search coverage or truncation resets this streak: failed retrieval is not proof
that no useful evidence remains. Invalid requests still return explicit errors,
and infrastructure failures still go through the controller's retry path.
Stopping is not a verdict of code safety or full inspection.
The final report gets a host-written retrieval-stop note in `test_notes` or
`review_coverage`. Conditional findings and unresolved evidence gaps must remain
visible. A new line can be semantically irrelevant; this deterministic policy
does not claim to detect that. No extra LLM judge is introduced.

Per-call counts and per-batch overlap, progress streak and stop reason are
recorded in the trace. Window artifacts include `trace.retrieval_control` for
adjudication. On restart the host rebuilds this state from SQL-backed tool
results in the same order, so the final-only frozen request and close decision
are reproducible. Completed reads/model rounds are not re-executed.

## Registered tools

| Tool | Purpose | Limitations |
| --- | --- | --- |
| `read_source` | Read a line range from a tracked source, config, doc or test file, including files absent from the PR diff | Only the pinned base/head, bounded text output |
| `search_repository` | Literal case-sensitive search across snapshot text | Lexical, not BM25/embeddings; reports skipped files and truncation |
| `query_symbol` | Python AST definitions, references and call-site candidates | Syntactic name matching; not a resolved call graph or an exhaustive runtime reference list |

`query_symbol` definitions accept names such as `_update_stores` or
`FilesPipeline._update_stores`. Use a repository-relative `path_prefix` to
disambiguate candidates; the prefix names a complete file or directory, not an
arbitrary character prefix. References and calls do not establish object identity,
inheritance dispatch, import aliases or runtime configuration. Read the returned
code before treating a candidate as a dependency. Search can find string-based
configuration that an AST symbol query misses.

`read_check_result` is not registered yet: there is no version-bound check-result
store in this first tool slice. An absent CI record must not become an invented
successful test result. These tools never run target repository code.

## Version and access boundary

The host constructs `SnapshotRepository(local_git_path, repo_id=..., head_sha=...,
base_sha=...)`. Both revisions are full immutable commit SHAs. For the historical
Scrapy cases, `base_sha` is the dataset's **diff_base_sha**, not its live API base.

The model sees neither the host Git path nor a parameter that can change the
repository, select an arbitrary SHA, run Git, or open host files. Calls select
only `head` or `base`. Git objects are read without checking out code, so dirty
working-tree files cannot change results. Symlinks and submodules are not followed.
Search is not limited to changed hunks or the selected date window.

Each result includes repository identity, commit SHA, path, line range, source
text, coverage and truncation information. A file content hash authenticates
the full source blob; it is not a hash of the displayed excerpt. Parse failures,
size/scan limits, missing base revisions and absent paths must remain visible.
An empty successful search means no matches **within its reported scope**.

This is a tool-interface boundary, not an operating-system sandbox. If a future
reviewer also has unrestricted host shell or file tools, those can bypass it.
Reviewer environments must not mount grader labels or future fixes, and must not
expose a full historical Git bundle through another tool. The offline evaluator
uses that bundle only on the trusted evaluator side.

## Try it without a model or API key

From the project root:

```sh
PYTHONPATH=src python evals/tools/scrapy_v1/run_eval.py
```

The evaluator clones the existing offline Scrapy bundle into a temporary bare
repository, executes fixed development queries, and writes a JSON and Markdown
report under `reports/tools/latest/`. It reads the shared upstream source
at `evals/data/scrapy.bundle`, not any business case/chunk/label directory. The
script's `--help` describes output and budget overrides.

To call tools against a local Scrapy Git repository, use its path as
`SCRAPY_REVIEW_REPO`:

```sh
PYTHONPATH=src python -m github_ai_review.tools_cli \
  --repository "$SCRAPY_REVIEW_REPO" --repo-id scrapy/scrapy \
  --head-sha 929d665a74333434c9cede7133ea4f0707dbf9a6 \
  --base-sha bcef96570bae6f1cc4321b1da40e1fe87da75f0c \
  call query_symbol --arguments '{"symbol":"_update_stores","kind":"definitions","path_prefix":"scrapy/pipelines/files.py"}'
```

The installed console command is `github-ai-review-tools`. Replace `call ...`
with `schemas --format responses` or `schemas --format chat` to inspect the
native function definitions. `batch --requests calls.jsonl` accepts one call per
line with `call_id`, `name`, and `arguments`; `--workers 2` allows independent
reads to run concurrently while preserving input order.

## Connecting a model step

`ReviewToolRegistry.responses_tools()` returns native Responses function schemas;
`chat_completions_tools()` returns the nested Chat Completions format. Both expose
the same operations. Strict schemas require every property and disallow extras;
programmatic `.call()` also supports documented defaults for convenience.

`ToolExecutionNode.execute_responses_calls(output_items)` dispatches the model's
function calls and returns `function_call_output` items matched by `call_id`.
Serialize SDK objects with `model_dump()` first. Preserve **all** original model
output items, including reasoning items, when constructing the next request.
`execute_chat_calls(tool_calls)` returns equivalent `role: tool` messages; keep
the assistant's original tool-call message in the history. See the official
[function-calling contract](https://developers.openai.com/api/docs/guides/function-calling).

The execution node makes **zero model calls**. A controller can therefore use:

```text
ReviewStep (one model call, tools registered)
  -> ToolExecutionNode (zero model calls)
  -> bounded context assembly
  -> next ReviewStep (one model call)
```

The durable DeepSeek `complete_json()` adapter accepts only the terminal
`submit_review` call. Source function calls belong to the source-tool facade;
do not pass them to the final-report parser.
The source-tool facade implements this sequence with distinct
round/task invocation identities, persists selected queries and delivered
results, and includes the tool/context policy in frozen task inputs.
Retries of the same round and new evidence rounds are different operations.

The standalone fixed-query `ToolExecutionNode` (not the active durable facade)
can be created per chunk. It enforces a total call budget (default
8), a per-result character budget (default 16,000), unique call IDs and at most
4 workers (default 1). Independent calls can share a batch; a lookup dependent
on an earlier result needs another batch. The outer controller must impose a
global concurrency policy when integrating many chunk sessions. The active
facade instead bounds each evidence delivery and allows ten retrieval batches per
chunk followed by final submission, without a separate individual-call cap.
Character budgets are not tokenizer-exact token budgets.

The standalone execution trace stores request, delivered response, response digest and
elapsed time. It is local evidence, not a durable checkpoint or a provider
exactly-once guarantee. Never put labels in this trace's model-visible portion.

## Reading the evaluation

- Valid-request execution success: whether the tool completed its contract.
- Evidence recall: required evidence units actually present in the delivered
  result, after output truncation.
- Complete-evidence rate: cases that received every required evidence unit.
- Source integrity: SHA/path/line/text checked independently against Git blobs.
- Boundary checks: invalid paths/revisions, empty matches and truncation tested
  separately from normal retrieval success.

Queries and expected evidence are deliberately fixed to test the tools, not an
agent's ability to formulate queries. Autonomous tool selection and model review
quality are outside this suite; it emits no placeholder Business scores. The cases reuse one
known development defect family and its fix; they are not additional independent
gold defects and are not a holdout performance estimate. Keep `grader_only`
expectations outside any future reviewer environment.
