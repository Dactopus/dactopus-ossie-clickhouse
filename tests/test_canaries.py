"""Canaries: rules that exist only because of a gap in SQLGlot or a fact of Ossie.

Each test pins what an upstream project does today. It fails when that changes, and
its message names the rule to look at: remove it if the gap is closed, revise it if
the path through it moved. Stable on the versions in uv.lock; the weekly workflow
(.github/workflows/latest.yml) runs them on the newest SQLGlot and on Ossie's main.
"""

import os
from pathlib import Path

import pytest
import sqlglot
from pydantic import ValidationError
from sqlglot import exp

from dactopus_ossie_clickhouse._vendor.ossie import OssieSemanticModel
from dactopus_ossie_clickhouse.model import SUPPORTED_VERSION
from dactopus_ossie_clickhouse.translate import _ANONYMOUS, _ZONED, OssieSQL, parse

pytestmark = pytest.mark.canary

FIXTURES = Path(__file__).parent / "fixtures"

# (expression, SQLGlot's ClickHouse SQL for it without rewrite_tree, the rule).
# Each output fails in ClickHouse or means something else than the spec.
GENERATED = [
    ("SPLIT_PART(s, ',', 2)", "SPLIT_PART(s, ',', 2)", "the exp.SplitPart branch of rewrite"),
    ("EXTRACT(DAYOFWEEK FROM d)", "EXTRACT(DAYOFWEEK FROM d)", "_EXTRACT_PARTS (ISO day)"),
    ("EXTRACT(DAYOFYEAR FROM d)", "EXTRACT(DAYOFYEAR FROM d)", "_EXTRACT_PARTS"),
    ("MEDIAN(x)", "median(x)", "the exp.Median branch of rewrite (exact, NULL if empty)"),
    (
        "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x)",
        "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x)",
        "the exp.WithinGroup branch of rewrite",
    ),
    (
        "PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY x)",
        "PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY x)",
        "the exp.WithinGroup branch of rewrite",
    ),
    ("LAG(x) OVER (ORDER BY d)", "lag(x) OVER (ORDER BY d)", "toNullable in rewrite"),
    ("LEAD(x) OVER (ORDER BY d)", "lead(x) OVER (ORDER BY d)", "toNullable in rewrite"),
    (
        "NTH_VALUE(x, 2) OVER (ORDER BY d)",
        "NTH_VALUE(x, 2) OVER (ORDER BY d)",
        "toNullable in rewrite",
    ),
    (
        "FIRST_VALUE(x) OVER (ORDER BY d)",
        "FIRST_VALUE(x) OVER (ORDER BY d)",
        "RESPECT NULLS in rewrite",
    ),
    (
        "LAST_VALUE(x) OVER (ORDER BY d)",
        "LAST_VALUE(x) OVER (ORDER BY d)",
        "RESPECT NULLS in rewrite",
    ),
    ("LOG(3, x)", "LOG(3, x)", "the exp.Log branch of rewrite"),
    ("LOG(2.0, x)", "LOG(2.0, x)", "the exp.Log branch of rewrite"),
    ("LOG(-2, x)", "LOG2(x)", "the exp.Log branch of rewrite"),
    ("GREATEST(a, b)", "GREATEST(a, b)", "_null_if_any_null in rewrite (NULL if any is NULL)"),
    ("LEAST(a, b, c)", "LEAST(a, b, c)", "_null_if_any_null in rewrite (NULL if any is NULL)"),
    ("REGEXP_EXTRACT(s, 'a(b)')", "REGEXP_EXTRACT(s, 'a(b)')", "the exp.RegexpExtract branch"),
    ("TO_CHAR(d, 'YYYY-MM-DD')", "CAST(d AS Nullable(String))", "the exp.ToChar branch"),
]


@pytest.mark.parametrize(("ossie", "generated", "rule"), GENERATED)
def test_sqlglot_generates(ossie, generated, rule):
    actual = parse(ossie).sql(dialect="clickhouse")
    assert actual == generated, (
        f"SQLGlot {sqlglot.__version__} prints {ossie} as {actual}, no longer as "
        f"{generated}: check whether {rule} in translate.py is still needed"
    )


# Functions the default dialect does not type, rewritten by name in _ANONYMOUS and
# _ZONED. Typed, they would skip those rules.
ANONYMOUS = [
    "APPROX_PERCENTILE(x, 0.9)",
    "IFF(a, 1, 2)",
    "ZEROIFNULL(x)",
    "NULLIFZERO(x)",
    "TO_DATE(s)",
    "TO_TIMESTAMP(s)",
]


def test_anonymous_canaries_cover_every_rule():
    names = {call.split("(")[0] for call in ANONYMOUS}
    assert names == set(_ANONYMOUS) | set(_ZONED), "add a call to ANONYMOUS for each rule"


@pytest.mark.parametrize("ossie", ANONYMOUS)
def test_sqlglot_parses_as_anonymous(ossie):
    tree = parse(ossie)
    assert isinstance(tree, exp.Anonymous), (
        f"SQLGlot {sqlglot.__version__} parses {ossie} as {type(tree).__name__}: "
        "move its rule out of _ANONYMOUS or _ZONED in translate.py"
    )


def test_sqlglot_parses_parametric_call_as_aliases():
    tree = sqlglot.parse_one("quantile(0.5)(x)", read=OssieSQL)
    assert isinstance(tree, exp.Aliases), (
        f"SQLGlot {sqlglot.__version__} parses quantile(0.5)(x) as {type(tree).__name__}: "
        "check the exp.Aliases refusal in _shape_problem in translate.py"
    )


_NESTING = (exp.EQ, exp.Paren, exp.Not, exp.Is, exp.In)


def _nesting(node: exp.Expr) -> str:
    """The comparisons, IS, IN, NOT and parentheses of ``node`` that hold one another."""
    inner = [
        _nesting(v) for k in ("this", "expression") if isinstance(v := node.args.get(k), _NESTING)
    ]
    return type(node).__name__ + (f"({', '.join(inner)})" if inner else "")


@pytest.mark.parametrize(
    ("text", "shape"),
    [
        ("a = b = c", "EQ(EQ)"),
        ("FALSE = NULL IS NULL", "EQ(Paren(Is))"),
        ("x IS NOT NULL = TRUE", "EQ(Paren(Not(Is)))"),
        ("x NOT IN (1, 2) = TRUE", "EQ(Not(In))"),
        ("FALSE = (NULL IS NULL)", "EQ(Paren(Is))"),
        ("x = y NOT IN (1, 2)", "EQ(Not(In))"),
    ],
)
def test_sqlglot_reads_a_chain_from_the_left_with_parentheses_of_its_own(text, shape):
    # `FALSE = NULL IS NULL` and `FALSE = (NULL IS NULL)` give the same tree but for
    # `meta["written"]`, which the parser sets on the author's.
    tree = sqlglot.parse_one(text, read=OssieSQL)
    assert _nesting(tree) == shape, (
        f"SQLGlot {sqlglot.__version__} reads {text!r} as {_nesting(tree)}: check "
        "_chain_problem and _OssieParser._parse_paren in translate.py"
    )
    written = [n.meta.get("written", False) for n in tree.find_all(exp.Paren)]
    assert written == ([True] if "(" in text.replace("(1, 2)", "") else [False] * len(written)), (
        f"SQLGlot {sqlglot.__version__}: the Parens of {text!r} are {written}: check "
        "_OssieParser._parse_paren in translate.py"
    )


def test_ossie_schema_version():
    version = OssieSemanticModel.model_fields["version"].default
    assert version == SUPPORTED_VERSION, (
        f"apache-ossie declares schema version {version}: accept it in "
        "SUPPORTED_VERSION (model.py) and check what changed in the spec"
    )


def test_ossie_calls_the_expression_dialects_key_nonportable_dialects():
    from dactopus_ossie_clickhouse._vendor.ossie import OssieExpression

    fields = OssieExpression.model_fields
    assert "nonportable_dialects" in fields and "dialects" not in fields, (
        f"apache-ossie's expression keys are {sorted(fields)}: check expression_choice and "
        "dialects_of in model.py, and the renamed-key message in _format"
    )


# What SQLGlot's default dialect parses that Ossie SQL's grammar has no rule for
# (compliance/expressions/invalid.txt). The tree each has is what _vendor_syntax in
# translate.py reads: the tokens for `::`, `[` and `{`, as `x::int` is the tree of
# CAST(x AS INT), the Escape node, and the place of a Star.
VENDOR_SYNTAX_TREES = [
    ("x::int", exp.Cast, "CAST(x AS INT)"),
    ("ARRAY[1, 2]", exp.Array, None),
    ("{'a': 1}", exp.Struct, None),
    ("x[1]", exp.Bracket, None),
    ("date[1]", exp.Bracket, None),
    ("CASE WHEN a THEN b END[1]", exp.Bracket, None),
    ("x[1:2]", exp.Bracket, None),
    ("x LIKE 'a!%' ESCAPE '!'", exp.Escape, None),
    ("*", exp.Star, None),
    ("t.*", exp.Column, None),
    ("COUNT(DISTINCT *)", exp.Count, None),
    ("COUNT(t.*)", exp.Count, None),
]


@pytest.mark.parametrize(
    ("text", "node", "same_as"), VENDOR_SYNTAX_TREES, ids=[t[0] for t in VENDOR_SYNTAX_TREES]
)
def test_sqlglot_parses_vendor_syntax_ossie_sql_lacks(text, node, same_as):
    tree = sqlglot.parse_one(text, read=OssieSQL)
    assert isinstance(tree, node), (
        f"SQLGlot {sqlglot.__version__} parses {text!r} as {type(tree).__name__}: "
        "check _vendor_syntax in translate.py"
    )
    if same_as:
        # The same tree as the valid CAST, so only the tokens tell them apart.
        valid = sqlglot.parse_one(same_as, read=OssieSQL)
        assert type(valid) is type(tree) and valid.sql() == tree.sql(), (
            f"SQLGlot {sqlglot.__version__} no longer reads {text!r} as {same_as!r}: "
            "_vendor_syntax in translate.py may read the tree instead of the tokens"
        )


# SQLGlot 30.41 sends the index of a container it cannot type as written: 30.40 sent an index
# it typed as an integer (1, -1, 1 + 1) plus 1, as the index of ClickHouse's arrays counts from
# 1 and the generator's offset made up for a source that counts from 0 (tobymao/sqlglot#9531).
# _subscript_problem advises arrayElement(x, i + 1) for Ossie SQL's integer index by the type
# SQLGlot gives it, and does the addition itself.
SUBSCRIPT_SENT = [
    ("x[1]", "x[1]"),
    ("x[-1]", "x[-1]"),
    ("x[1 + 1]", "x[1 + 1]"),
    ("x[n]", "x[n]"),
    ("x[n + 1]", "x[n + 1]"),
    ("m['color']", "m['color']"),
]


@pytest.mark.parametrize(("text", "sent"), SUBSCRIPT_SENT)
def test_sqlglot_sends_a_subscript_as_written(text, sent):
    assert sqlglot.transpile(text, write="clickhouse") == [sent], (
        f"SQLGlot {sqlglot.__version__} sends {text!r} otherwise: check _subscript_problem and "
        "the offset=1 of parse() in translate.py, and the subscript items of UPGRADING.md"
    )


# SQLGlot has no ternary: it reads the `?` of `a ? 1 : 2` as jsonb's operator and, in
# brackets, the colon as a slice's. _slice_problem in translate.py tells the two apart by it.
def test_sqlglot_reads_a_ternary_in_brackets_as_a_slice():
    index = sqlglot.parse_one("x[a ? 1 : 2]", read=OssieSQL).expressions[0]
    assert isinstance(index, exp.Slice) and isinstance(index.this, exp.JSONBContainsTopKey), (
        f"SQLGlot {sqlglot.__version__} reads a ternary in brackets as {index!r}: check "
        "_slice_problem in translate.py"
    )


# A container SQLGlot can type, an array literal or a cast to an Array, still has 1 added
# to an integer index. parse() in translate.py therefore sets offset=1 on every subscript of a
# CLICKHOUSE text, which counts from 1 already, so that the generator adds nothing.
@pytest.mark.parametrize(
    ("text", "sent"),
    [
        ("[1, 2][1]", "[1, 2][2]"),
        ("CAST(x AS ARRAY<INT>)[1]", "CAST(x AS Array(Nullable(Int32)))[2]"),
    ],
)
def test_sqlglot_offsets_the_index_of_a_container_it_types(text, sent):
    assert sqlglot.transpile(text, write="clickhouse") == [sent], (
        f"SQLGlot {sqlglot.__version__} sends {text!r} otherwise: check the offset=1 that "
        "parse() in translate.py sets on a CLICKHOUSE text's subscripts"
    )


def test_sqlglot_fails_on_a_brace_with_a_colon_alone():
    try:
        sqlglot.parse_one("{:}", read=OssieSQL)
    except AttributeError:
        return
    except sqlglot.errors.SqlglotError:
        pass
    pytest.fail(
        f"SQLGlot {sqlglot.__version__} reads '{{:}}' without an AttributeError: parse() in "
        "translate.py need not catch it"
    )


def test_sqlglot_reads_count_star_as_a_count_of_a_star():
    # What _vendor_syntax in translate.py allows of `*`: the Star that is the argument of a Count.
    star = sqlglot.parse_one("COUNT(*) FILTER (WHERE a > 1)", read=OssieSQL).find(exp.Star)
    assert isinstance(star.parent, exp.Count) and star.arg_key == "this", (
        f"SQLGlot {sqlglot.__version__} reads COUNT(*) another way: check _vendor_syntax"
    )


# A window's ORDER BY without NULLS FIRST | LAST has the spec's default, NULL as the largest
# value (parse() sets nulls_first on DESC). It relies on ClickHouse's own default, NULLs
# last both ways, which SQLGlot's ClickHouse generator leaves unwritten, and on NULLS FIRST
# surviving, in either direction. Without the clause, ASC needs no rule.
NULL_PLACEMENT = [
    ("k", "k"),
    ("k ASC", "k ASC"),
    ("k NULLS LAST", "k"),
    ("k DESC NULLS LAST", "k DESC"),
    ("k NULLS FIRST", "k NULLS FIRST"),
    ("k DESC NULLS FIRST", "k DESC NULLS FIRST"),
]


@pytest.mark.parametrize(("order", "generated"), NULL_PLACEMENT)
def test_sqlglot_places_nulls_as_clickhouse_does(order, generated):
    tree = sqlglot.parse_one(f"SUM(v) OVER (ORDER BY {order})", read=OssieSQL)
    actual = tree.sql(dialect="clickhouse")
    assert actual == f"SUM(v) OVER (ORDER BY {generated})", (
        f"SQLGlot {sqlglot.__version__} prints ORDER BY {order} as {actual}: check the "
        "window ORDER BY default in parse() (docs/decisions/null-placement.md) and the NULLS "
        "tests in tests/test_translate.py"
    )


@pytest.mark.skipif("OSSIE_REPO" not in os.environ, reason="OSSIE_REPO: a checkout of apache/ossie")
def test_ossie_window_order_default_is_null_largest():
    text = (Path(os.environ["OSSIE_REPO"]) / "core-spec" / "expression_language.md").read_text()
    if "## Window ORDER BY NULL Placement" not in text:
        pytest.skip("this checkout of apache/ossie predates its NULL placement rule (#587)")
    assert (
        "Without `NULLS FIRST` or `NULLS LAST`, NULL sorts as the largest value: "
        "last for `ASC`, first for `DESC`." in text
    ), (
        "apache/ossie's expression_language.md no longer says where NULL sorts in a "
        "window's ORDER BY without a clause: check the default in parse() (translate.py)"
    )


@pytest.mark.parametrize("call", ["AGG(x)", "agg(x)", "Agg(x) OVER ()"])
def test_sqlglot_parses_agg_as_an_anonymous_function(call):
    tree = sqlglot.parse_one(call, read=OssieSQL)
    node = tree.this if isinstance(tree, exp.Window) else tree
    assert isinstance(node, exp.Anonymous) and node.name.upper() == "AGG", (
        f"SQLGlot {sqlglot.__version__} parses {call} as {type(node).__name__}: check agg_call "
        "in translate.py, which looks for an anonymous function"
    )


@pytest.mark.parametrize("call", ["METRIC(x)", "metric(x)", "Metric(x)", "METRIC(SUM(x))"])
def test_sqlglot_parses_metric_as_an_anonymous_function(call):
    node = sqlglot.parse_one(call, read=OssieSQL)
    assert isinstance(node, exp.Anonymous) and node.name.upper() == "METRIC", (
        f"SQLGlot {sqlglot.__version__} parses {call} as {type(node).__name__}: check metric_call "
        "in translate.py, which looks for an anonymous function"
    )


def test_sqlglot_reads_bare_current_timestamp_in_clickhouse_as_a_column():
    tree = sqlglot.parse_one("CURRENT_TIMESTAMP", read="clickhouse")
    assert isinstance(tree, exp.Column), (
        f"SQLGlot {sqlglot.__version__} reads ClickHouse's CURRENT_TIMESTAMP as "
        f"{type(tree).__name__}: check the exp.Column branch of _canonical (translate.py)"
    )


@pytest.mark.skipif("OSSIE_REPO" not in os.environ, reason="OSSIE_REPO: a checkout of apache/ossie")
def test_ossie_lets_a_model_metric_evaluate_a_dataset_metric_with_agg():
    text = (Path(os.environ["OSSIE_REPO"]) / "core-spec" / "spec.md").read_text()
    if "AGG(dataset.metric)" not in text:
        pytest.skip("this checkout of apache/ossie predates AGG in a model's metric (#703)")
    rule = (
        "6. A model-scoped metric MAY evaluate a dataset-scoped metric with "
        "`AGG(dataset.metric)`: `AGG(orders.total_revenue) / COUNT(DISTINCT "
        "customers.customer_id)`. The argument MUST be a single reference to a dataset-scoped "
        "metric, written as `dataset.metric`, and the call MUST NOT have a `FILTER (WHERE ...)` "
        "clause."
    )
    language = (Path(os.environ["OSSIE_REPO"]) / "core-spec" / "expression_language.md").read_text()
    elsewhere = "`OSSIE_SQL_2026` expressions MUST NOT call `AGG` anywhere else"
    assert rule in text and elsewhere in language, (
        "apache/ossie no longer says what AGG takes in a model's metric (spec.md, Metric "
        "Scoping, rule 6) or that no other expression calls it (expression_language.md, "
        "Measure Evaluation: AGG): check AGG_RULE and _agg_shape_problem in translate.py, "
        "Planner._agg and docs/decisions/agg-dataset-metric.md"
    )


@pytest.mark.skipif("OSSIE_REPO" not in os.environ, reason="OSSIE_REPO: a checkout of apache/ossie")
def test_ossie_reserves_metric():
    language = (Path(os.environ["OSSIE_REPO"]) / "core-spec" / "expression_language.md").read_text()
    if "METRIC" not in language:
        pytest.skip("this checkout of apache/ossie predates the reservation of METRIC (#774)")
    assert (
        "Metric Definition: `METRIC` (RESERVED)" in language
        and "`OSSIE_SQL_2026` expressions MUST NOT call `METRIC`" in language
        and "It does not reserve `METRIC` in vendor dialects" in language
        and "a field, metric, or column can still be named `metric`" in language
    ), (
        "apache/ossie no longer says that no OSSIE_SQL_2026 expression calls METRIC, that "
        "vendor dialects are free to, or that a name may still be metric "
        "(expression_language.md, Metric Definition: METRIC (RESERVED)): check METRIC_RULE, "
        "metric_call and ClickHouseText in translate.py"
    )


@pytest.mark.parametrize("name", ["source.amount", "SOURCE.amount", "Source.amount"])
def test_sqlglot_parses_source_column_as_a_qualified_column(name):
    tree = sqlglot.parse_one(f"SUM({name})", read=OssieSQL).this
    assert isinstance(tree, exp.Column) and (tree.table, tree.name) == (name[:6], "amount"), (
        f"SQLGlot {sqlglot.__version__} parses {name} as {tree!r}: check source_columns "
        "(translate.py) and Planner._own_field, which read the qualifier of a column"
    )


@pytest.mark.skipif("OSSIE_REPO" not in os.environ, reason="OSSIE_REPO: a checkout of apache/ossie")
def test_ossie_reads_source_columns():
    spec = (Path(os.environ["OSSIE_REPO"]) / "core-spec" / "spec.md").read_text()
    if "source.column" not in spec:
        pytest.skip("this checkout of apache/ossie predates source.column (#633)")
    assert "source.quantity` and `SOURCE.quantity` name the same column" in spec, (
        "apache/ossie's spec.md no longer lets a dataset's metric read source.column: check "
        "Planner._own_field and docs/decisions/source-columns.md"
    )
    assert "the name `source` refers to that field" in spec


@pytest.mark.skipif("OSSIE_REPO" not in os.environ, reason="OSSIE_REPO: a checkout of apache/ossie")
def test_ossie_defines_a_step_by_declared_cardinality():
    text = (Path(os.environ["OSSIE_REPO"]) / "core-spec" / "wide_table_semantics.md").read_text()
    if "cardinality" not in text:
        pytest.skip("this checkout of apache/ossie predates relationship cardinality (#794)")
    assert (
        "A **step** crosses a relationship from `from` to `to` if its declared cardinality is "
        "`ManyToOne` or `OneToOne`, and from `to` to `from` if it is `OneToMany` or `OneToOne`."
    ) in text, (
        "apache/ossie's wide_table_semantics.md no longer defines a step by the declared "
        "cardinality as before: check model.relationship_steps and "
        "docs/decisions/many-to-one.md"
    )


def test_ossie_cardinality_is_absent_by_default_and_has_three_values():
    from dactopus_ossie_clickhouse._vendor.ossie import OssieRelationship
    from dactopus_ossie_clickhouse._vendor.ossie.models import OssieCardinality

    relationship = OssieRelationship.model_validate(
        {"name": "r", "from": "a", "to": "b", "from_columns": ["x"], "to_columns": ["y"]}
    )
    values = sorted(c.value for c in OssieCardinality)
    assert relationship.cardinality is None and values == ["ManyToOne", "OneToMany", "OneToOne"], (
        f"apache-ossie's relationship cardinality is {relationship.cardinality!r} when the key "
        f"is absent and its values are {values}: check model.declared_cardinality and "
        "model.relationship_steps"
    )


@pytest.mark.skipif("OSSIE_REPO" not in os.environ, reason="OSSIE_REPO: a checkout of apache/ossie")
def test_tpcds_fixture_matches_ossie_example():
    example = Path(os.environ["OSSIE_REPO"]) / "examples" / "tpcds_semantic_model.yaml"
    assert (FIXTURES / "tpcds.yaml").read_text() == example.read_text(), (
        "tests/fixtures/tpcds.yaml differs from apache/ossie's "
        "examples/tpcds_semantic_model.yaml: copy it, and fix what the change breaks"
    )


@pytest.mark.skipif("OSSIE_REPO" not in os.environ, reason="OSSIE_REPO: a checkout of apache/ossie")
def test_ossie_greatest_and_least_are_null_if_any_argument_is():
    text = (Path(os.environ["OSSIE_REPO"]) / "core-spec" / "expression_language.md").read_text()
    if "optional feature T054" not in text:
        pytest.skip("this checkout of apache/ossie predates NULL in GREATEST and LEAST (#933)")
    assert "the result is NULL if any argument is NULL" in text, (
        "apache/ossie's expression_language.md no longer says that GREATEST and LEAST are NULL "
        "if any argument is NULL (Comparison Functions): check _null_if_any_null in translate.py"
    )


# (expression with a word, a key, a comma or a parenthesis missing, SQLGlot's SQL for it, the
# rule that refuses it).
COMPLETED = [
    ("x BETWEEN 1 5", "x BETWEEN 1 AND 5", "_OssieParser._parse_between"),
    ("CASE WHEN a b END", "CASE WHEN a THEN b END", "_NO_THEN"),
    ("SUM(x) FILTER (x > 0)", "SUM(x) FILTER(WHERE x > 0)", "_OssieParser._parse_where"),
    ("SUM(x) OVER (PARTITION BY)", "SUM(x) OVER ()", "_OssieParser._parse_partition_by"),
    ("SUM(x) OVER", "SUM(x) OVER ()", "_NO_WINDOW"),
    ("CAST(x AS INT", "CAST(x AS INT)", "_closed"),
    ("CAST(x AS DECIMAL(10 2, 1))", "CAST(x AS DECIMAL(10, 1))", "_type_argument_problem"),
    ("x IN ('a' 'b')", "x IN (CONCAT('a', 'b'))", "_TWO_STRINGS"),
    ("x + 10 .5", "x + 10.5", "_two_numbers"),
    ("x NOT NULL", "NOT x IS NULL", "_NO_IS"),
    ("SUBSTRING(s FROM FOR 2)", "SUBSTRING(s, 1, 2)", "_NO_BOUND"),
    ("a > > 1", "a >> 1", "_SHIFT"),
    ("x IS NOT NOT NULL", "NOT x IS (NOT NULL)", "_TWO_NOTS"),
    ("INTERVAL 7 7 DAY", "INTERVAL '7' + INTERVAL '7' DAY", "_INTERVAL"),
    ("INTERVAL DAY 7", "CAST(7 AS INTERVAL DAY)", "_INTERVAL"),
    ("text 'a%'", "CAST('a%' AS TEXT)", "_type_before_value"),
]


@pytest.mark.parametrize(("text", "completed", "rule"), COMPLETED)
def test_sqlglot_completes_a_malformed_expression(text, completed, rule):
    try:
        actual = sqlglot.parse_one(text).sql()
    except sqlglot.errors.ParseError:
        actual = "an error"
    assert actual == completed, (
        f"SQLGlot {sqlglot.__version__} reads {text} as {actual}, no longer as {completed}: "
        f"check whether {rule} in translate.py is still needed"
    )


def test_sqlglot_reads_a_name_as_a_statement():
    assert isinstance(sqlglot.parse_one("comment"), exp.Command), (
        "check whether _parse_expression in translate.py is still needed"
    )


def test_ossie_refuses_a_repeated_name_without_the_other_problems():
    dataset = {"name": "d", "source": "s.t"}
    with pytest.raises(ValidationError) as raised:
        OssieSemanticModel.model_validate(
            {"version": SUPPORTED_VERSION, "name": "m", "datasets": [dataset, dataset]}
        )
    assert [error["type"] for error in raised.value.errors()] == ["value_error"], (
        "apache-ossie no longer refuses two datasets of one name with a ValueError of its own: "
        "check model._told_apart and docs/decisions/vendored-ossie.md"
    )
