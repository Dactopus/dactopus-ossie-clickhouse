# AGENTS.md

Guidance for AI coding agents working in this repository: an executor of
the [Apache Ossie](https://github.com/apache/ossie) semantic model
standard for ClickHouse, with an MCP server. It holds what the code does
not show. The rest is where it belongs: `README.md` describes the product,
`docs/decisions/` records each decision with its evidence (indexed in
`docs/design.md`),
`docs/model-authoring.md` what a model author sees, `CONTRIBUTING.md` the
setup, the layout and the release steps.

## Language

All text in this repository is in English only: code identifiers,
comments, docstrings, commit messages, documentation, issues and test
names. Do not introduce text in any other language, even in examples or
fixtures.

## Scope

Do not build: chat, charts or any user interface; data loading, ETL or
warehouse features (the data is already in ClickHouse); dependencies
beyond ClickHouse and the Ossie standard where avoidable.

## Design principles

- The Ossie description is the single source of truth. Never hardcode
  metric or table semantics that belong in the model.
- Follow the standard's semantics exactly. When ClickHouse behaviour
  differs from the standard's assumptions, handle it in the translator;
  what the standard means stays. The spec text wins over any engine,
  DuckDB and ClickHouse included.
- Every answer is reproducible: the same question and the same model
  yield the same SQL.
- Keep the public surface small. Prefer one obvious way to do each thing.
- A decision that rests on a measurement or an evaluation gets a file in
  `docs/decisions/` with its evidence and a line in `docs/design.md`, so
  it is not relitigated without new evidence. Code and tests cite it by
  that file's path. Why a rewrite in `translate.py` exists is in a comment at
  the rewrite.

## Rules the code does not show

Layers and boundaries:

- Layers, lowest first: model loader, translator, planner, executor, MCP
  adapter. A lower layer never imports a higher one.
- The planner never talks to the database. It takes an optional `Catalog`
  the executor built.
- The MCP server (`mcp_server.py`, the `[mcp]` extra) is a thin adapter:
  each tool is one library call, every error of a library call goes back
  as a result with an `error` field, never as an exception, and a call the
  SDK or the adapter refuses for its arguments (an unknown key of a tool
  that takes arguments, a wrong type) comes back as the SDK's tool error.
  `client_factory` is the only place that decides which ClickHouse
  connection a caller gets. The core library must import without the MCP
  SDK.

Access control:

- Access control is ClickHouse's. Queries run as the connected user, and
  the model is trimmed (`access.py`) to what `system.tables` and
  `system.columns` reveal. The policy file only hides more; it never
  grants. Nothing in this project authenticates.
- A hidden object must never appear in SQL, errors or suggestions. A field
  or metric whose expression does not translate, or that calls a function
  the server lacks, is hidden the same way and reported by `validate`.

The vendored Ossie package:

- `apache-ossie` is carried in `src/dactopus_ossie_clickhouse/_vendor/ossie`
  until it is on PyPI. Import it as
  `dactopus_ossie_clickhouse._vendor.ossie`, never `ossie`. The copy is
  upstream's at the commit in `_vendor/vendor.txt`, changed only by
  `scripts/vendor_ossie.py`; never edit it by hand (CI checks).
- Do not write a model loader. A file is read with
  `OssieSemanticModel.from_ossie_yaml` or `from_ossie_json`; `model_validate`
  is for a document built in Python. `load_model` combines several files
  as a union; a name in two files is an error, never a merge.
- The supported Ossie schema version is pinned (`0.3.0.dev0`) and checked
  explicitly.

Translation:

- Expressions are parsed with SQLGlot's default dialect until an upstream
  Ossie parser is on PyPI (#4). `model.expression_choice` is the one place that
  picks which of an expression's texts is read; a dialect name is any string.
  A `CLICKHOUSE` text goes through the same parser and is read only where
  the SQL sent is the text as written (`translate.clickhouse_problem`, run
  by `pick_expression`); never give ClickHouse's reading to a name the
  spec defines.
- `parse()` types only the spec's function catalog (`_CATALOG`). Any other
  function is `exp.Anonymous` and reaches ClickHouse as written, so
  SQLGlot never renames it. A rewritten function carries its spec
  signature in `_SIGNATURES`, so a rewrite never drops an argument.
- `AGG(dataset.metric)` in a model's metric is expanded by the planner
  (`Planner._agg`) into that dataset's metric; `AGG` anywhere else is
  refused. No call of `AGG` ever reaches ClickHouse, and `outside_spec`
  leaves it out.
- Rewrites work on the SQLGlot AST, never on SQL text. Emitted SQL uses
  physical names as the model writes them; name resolution is
  case-insensitive.
- `rewrite_tree` parenthesizes every operator under another operator or
  under a subscript.
  Code that puts an operator under another after `rewrite_tree`
  parenthesizes it itself (`exp.and_` does).
- ClickHouse specifics (`FINAL`, dictionaries, the server's functions)
  come from introspecting `system.tables`, `system.columns`,
  `system.dictionaries` and `system.functions`; the user is never asked.
  Overrides live in `nonportable_extensions` under
  `vendor_name: CLICKHOUSE`, a dataset's (`dedup`) or the model's
  (`time_zone`); `model._extension` is the one parser.
- `CURRENT_*`, ClickHouse's `now()` and `today()`, timestamp literals and
  `DATEDIFF` use the model's zone (`model.time_zone`, UTC by default),
  never the server's zone or `session_timezone`.
- A window's `ORDER BY` item without `NULLS FIRST | LAST` sorts NULL as the
  largest value (spec, "Window ORDER BY NULL Placement"): `parse()` makes
  `DESC` say `NULLS FIRST`. Every other `ORDER BY`, the planner's rows and
  `WITHIN GROUP` included, sorts NULLs last both ways. Keep both when
  parsing switches to an upstream parser.

Planning (`planner.py`; each rule and refusal has a file in
`docs/decisions/`):

- Deterministic: one `SELECT` per question, datasets from `source`, joins
  from `relationships`. Keys and relationship columns name fields, never
  source columns.
- `LEFT JOIN` from one root along the one path of steps to each dataset. A
  step crosses a relationship in the direction its `cardinality` gives
  (`model.steps`, built once; the planner never reads a relationship's own
  `from` and `to`) and joins only when the columns on the side where it
  ends cover a key of that dataset.
- ClickHouse does not enforce key uniqueness, so a joined subtree is read
  as a derived table of the distinct values the question asks of it,
  unless every aggregate is repeat-safe or the subtree is dictionaries
  (`Planner._dedup`).
- Beyond one root: a row filter the root does not reach is a semi-join,
  metrics no one root answers together are stitched, a model's metric
  whose aggregates read different datasets is split into components
  (apache/ossie#653 section 5), and a dataset's metric by a field it does
  not reach is joined to a spine (`Planner._bridge`).
- The planner refuses a question it cannot answer with the right number:
  an aggregate that repeats could change, an aggregate over aggregates,
  two paths to one dataset. Errors name the nearest known object; agents
  recover from that.
- Metrics come at two levels, the model's and a dataset's, the latter
  named `dataset.metric`. Every layer lists them through
  `model.all_metrics`.
- An item of `Query.metrics` may be `<expression> AS <name>`, an expression
  over metric names with `+ - * /`. `Planner.plan` plans it on a copy of
  the planner that has the name as a metric of the model, so the planner
  that serves the next question never holds a question's name, and
  `_metric_tree` inlines each operand as a filter's metric name is. A
  metric name may take `FILTER (WHERE ...)` (`QuestionSQL`, parsed only for
  an expression of a question): the condition becomes the `FILTER` of each
  aggregate of the metric, so it is a model's metric with that `FILTER`.
  Never give the expression a planning rule of its own.

## Testing

- Every change to library code comes with a test.
- Translation tests compare values, not only that ClickHouse accepts the
  SQL: a translation that runs and returns the wrong value is the failure
  mode to guard against. DuckDB gives the default expected value as a
  second opinion. Where it lacks a function or disagrees with the spec,
  the expected value is written by hand with a reference to the spec
  section.
- A rule in `translate.py` that exists only because of a gap in SQLGlot
  comes with a canary in `tests/test_canaries.py`: SQLGlot's output
  without the rule, pinned, and the rule named in the message. So does a
  fact of Ossie a rule depends on. Canaries pass on the lock;
  `.github/workflows/latest.yml` runs the suite weekly on the newest
  SQLGlot and on apache-ossie from `main`, so a red canary means a rule
  to revisit, not a broken answer.
- Tests that need a ClickHouse server (`OSSIE_CLICKHOUSE_URL`) or a
  checkout of apache/ossie (`OSSIE_REPO`) skip without one. The setup for
  both is in `CONTRIBUTING.md`, "Setup".
- `tests/fixtures/tpcds.yaml` is an exact copy of Ossie's
  `examples/tpcds_semantic_model.yaml`; a canary checks it.

## Development

Python 3.11+, managed with uv; the layout is in `CONTRIBUTING.md`,
"Layout". `research/` is never imported by the library or tests. Keep
modules flat; add a package level only when a module outgrows one file.

```bash
uv sync                                        # install with dev tools
uv run pytest                                  # ClickHouse-dependent tests skip without a server
uv run pytest -m "not integration"             # unit tests only
uv run ruff check src tests research scripts
uv run ruff format src tests research scripts
uv run python scripts/vendor_ossie.py <full commit>   # move the apache-ossie copy
sed 's/^\( *source: [a-z_]*\)\.public\./\1./' tests/fixtures/tpcds.yaml > /tmp/tpcds.yaml   # the fixture's three-part sources are refused
uv run dactopus-ossie-clickhouse validate /tmp/tpcds.yaml [--url http://127.0.0.1:8123]
uv run dactopus-ossie-clickhouse sql /tmp/tpcds.yaml -m total_sales -d item.i_brand
uv run dactopus-ossie-clickhouse query /tmp/tpcds.yaml -m total_sales -d item.i_brand --json
uv run dactopus-ossie-clickhouse serve /tmp/tpcds.yaml   # MCP over stdio
```

`README.md` is the PyPI page, so its links are absolute. `CHANGELOG.md`
follows Common Changelog and is written at release; a pull request
leaves it alone and puts what a user must change, or which answers move,
under `## Unreleased` in `UPGRADING.md`. The rules are in
`CONTRIBUTING.md`, "Changelog and upgrading"; releases follow its
"Releasing".
