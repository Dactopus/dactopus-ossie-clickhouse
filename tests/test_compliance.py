"""The query compliance cases of apache/ossie (``compliance/query``), answered
on ClickHouse.

Each case is a script for Ossie's ``ost`` test runner (``<case>.ost``,
apache/ossie#769): a Relational Query Interface query with ``AGG()``, its
expansion into a DuckDB query over the source tables, and the table that
expansion returns. This executor compiles questions of the Semantic Query
Interface straight to ClickHouse SQL and does not read ``AGG()`` SQL
(docs/decisions/questions-only.md), so each case is written here as the
question it asks, and its expected rows are the expansion run on DuckDB,
which keeps whether each value is exact or approximate. A case whose query
has a form no question has is listed with that form (``NOT_ASKED``), a
question the planner refuses is checked to be refused (``REFUSED``), and a
case the checkout has and this file does not fails until it is added. The
data and the model are the suite's own: ``scott.sql`` loaded through DuckDB,
the reference engine, and ``scott_model.ossie.yaml`` as it is. Results are
compared by the suite's README ("Comparing results").

Needs ``OSSIE_REPO``, a checkout of apache/ossie, and a ClickHouse server.
"""

from __future__ import annotations

import math
import os
import re
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest
import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType

from dactopus_ossie_clickhouse.executor import Executor
from dactopus_ossie_clickhouse.model import load_model
from dactopus_ossie_clickhouse.planner import PlanError, Query, _settings
from dactopus_ossie_clickhouse.translate import (
    OssieSQL,
    parse,
    rewrite_tree,
    to_clickhouse,
)

pytestmark = pytest.mark.skipif(
    "OSSIE_REPO" not in os.environ, reason="OSSIE_REPO: a checkout of apache/ossie"
)

# Case script -> the question its query asks.
CASES: dict[str, Query | list[Query]] = {
    "a01_grand_total": Query(("emp.sum_sal", "emp.emp_count")),
    "a02_measure_per_group": Query(
        ("emp.sum_sal", "emp.emp_count"), ("emp.deptno",), order_by=("emp.deptno",)
    ),
    "a03_where_before_measure": Query(
        ("emp.sum_sal", "emp.emp_count"),
        ("emp.deptno",),
        ("emp.job <> 'CLERK'",),
        ("emp.deptno",),
    ),
    "a04_having_on_unselected_measure": Query(
        ("emp.sum_sal",), ("emp.job",), ("emp.emp_count > 2",), ("emp.sum_sal desc",), 3
    ),
    # NULL + a number is NULL: the departments without commissions have no total.
    "a15_null_measure_propagates": Query(
        ("emp.sum_sal + emp.sum_comm AS total_pay",), ("emp.deptno",), order_by=("emp.deptno",)
    ),
    "a06_nulls_follow_aggregate": Query(
        ("emp.emp_count", "emp.comm_count", "emp.sum_comm", "emp.avg_comm"),
        ("emp.deptno",),
        order_by=("emp.deptno",),
    ),
    "a07_empty_input_set": Query(
        ("emp.emp_count", "emp.sum_sal", "emp.avg_sal"), filters=("emp.deptno = 40",)
    ),
    "b01_many_to_one_no_fan_out": Query(
        ("emp.sum_sal", "emp.emp_count"), ("dept.dname",), order_by=("dept.dname",)
    ),
    "b02_filter_on_joined_relation": Query(
        ("emp.sum_sal", "emp.emp_count"),
        ("emp.job",),
        ("dept.loc = 'NEW YORK'",),
        ("emp.job",),
    ),
    "b04_one_side_counted_once": Query(
        ("dept.dept_count", "emp.emp_count"), ("emp.job",), order_by=("emp.job",)
    ),
    "b18_filter_restricts_one_side_measure": Query(
        ("dept.dept_count", "emp.emp_count"),
        ("emp.job",),
        ("emp.sal > 1000",),
        ("emp.job",),
    ),
    "b20_having_on_one_side_measure": Query(
        ("dept.dept_count",), ("emp.job",), ("dept.dept_count > 1",), ("emp.job",)
    ),
    # A ratio of measures of two datasets is an expression over metrics in the question
    # (docs/decisions/expressions-over-metrics.md). B14 joins inner: the departments with
    # employees, which a filter on the employees asks for as a semi-join of dept_count.
    # B15 joins LEFT from dept: every department.
    "b14_ratio_across_relations": Query(
        (
            "dept.dept_count",
            "emp.emp_count",
            "emp.sum_sal",
            "emp.sum_sal / dept.dept_count AS sal_per_dept",
        ),
        filters=("emp.deptno IS NOT NULL",),
    ),
    # B16's filter is in the ON clause: dept_count counts every department, and the other
    # measures only the clerks. A question's row filter would apply to dept_count too, so
    # the condition goes on the parts that see it.
    "b16_on_filter_keeps_left_rows": Query(
        (
            "dept.dept_count",
            "emp.emp_count FILTER (WHERE emp.job = 'CLERK') AS emp_count",
            "emp.sum_sal FILTER (WHERE emp.job = 'CLERK') AS sum_sal",
            "emp.sum_sal FILTER (WHERE emp.job = 'CLERK') / dept.dept_count AS sal_per_dept",
        )
    ),
    # Two queries, each asked in turn: the metrics of emp by department, then with a filter
    # that leaves a department without a commission (MIN and MAX of NULLs are NULL).
    "min_max": [
        Query(
            ("emp.min_sal", "emp.max_sal", "emp.min_hiredate", "emp.max_hiredate"),
            ("emp.deptno",),
            order_by=("emp.deptno",),
        ),
        Query(
            ("emp.emp_count", "emp.min_comm", "emp.max_comm"),
            ("emp.deptno",),
            ("emp.sal > 1500",),
            ("emp.deptno",),
        ),
    ],
    "b15_left_join_changes_ratio": Query(
        (
            "dept.dept_count",
            "emp.emp_count",
            "emp.sum_sal",
            "emp.sum_sal / dept.dept_count AS sal_per_dept",
        )
    ),
}

# Questions this executor refuses, with why in a comment: none today. A refusal
# is not a wrong number; a case answered one day moves to CASES.
REFUSED: dict[str, Query] = {}

# Cases a question cannot ask, each with the form of its query that a question
# does not have: metrics, dimensions and filters by name, joined along the
# model's relationships from the metric's dataset.
_COALESCE = (
    "a function over measure values, COALESCE: an expression over metrics takes "
    "+ - * / and no function (docs/decisions/expressions-over-metrics.md)"
)
_TWICE = "one dataset read twice, as an employee and as a manager"
_SUBQUERY = "a join to a subquery"
_RANGE = "a join on a range, with no relationship in the model"
NOT_ASKED = {
    "a05_scalar_ops_on_measure_values": _COALESCE,
    "a08_group_by_all_skips_measures": "grouping by an expression that is not a field",
    "a09_rollup_not_average_of_averages": "ROLLUP",
    "a10_cte_passes_measures_through": "a CTE that renames measures",
    "a11_agg_in_where_subquery": "a measure in a WHERE subquery",
    "a12_aggregate_over_agg_values": "an aggregate over measure values, and UNION ALL",
    "a13_nested_ctes_pass_measures_through": "CTEs that rename and project measures",
    "a14_agg_in_correlated_subquery": "a measure in a correlated WHERE subquery",
    "b03_top_n_join_as_filter": _SUBQUERY,
    "b05_manager_counted_once": _TWICE,
    "b06_range_join_fan_out": _RANGE,
    "b07_three_way_join_fan_out": _RANGE,
    "b08_many_to_many_chasm_trap": "a join on columns that are no key, one dataset read twice",
    "b09_inner_join_matched_rows": _TWICE,
    "b10_left_join_null_padding": _TWICE,
    "b11_right_join_keeps_non_managers": "RIGHT JOIN",
    "b12_full_join_each_row_once": "FULL JOIN",
    "b13_cross_join_no_inflation": "CROSS JOIN",
    # The question with these names keeps emp rows, so it has no row for a
    # department without employees.
    "b17_left_join_empty_group": "LEFT JOIN from the one side",
    "b19_nonunique_filter_no_fan_out": _SUBQUERY,
    # The rows of one dataset with no measure: a question asks for metrics. The
    # expression is answered by test_dayofweek_is_iso, by value.
    "dayofweek_iso": "rows of a dataset, not metrics",
    # The same for the two cases below: each query selects expressions over the rows of emp
    # or dept. test_expression_case answers them by value, the query translated as a whole.
    "greatest_least_null": "rows of a dataset, not metrics",
    "numeric_semantics": "rows of a dataset, not metrics",
    # Each of these is answered the same way, by test_expression_case (the 12 added with
    # apache/ossie 438b953). Each query selects expressions over the rows of a dataset, or
    # aggregates the model has no metric for.
    "commission_percentiles": "aggregates of rows, MEDIAN and PERCENTILE_*, that no metric names",
    "date_time_construction": "rows of a dataset, and constants",
    "decimal_division": "rows of a dataset, not metrics",
    "distinct_join": (
        "aggregates over a join in FROM, COUNT(DISTINCT) and SUM(DISTINCT) of columns, "
        "that no metric names"
    ),
    "integer_true_division": "rows of a dataset, not metrics",
    "is_distinct_from": "rows of a dataset, not metrics",
    "lag_lead": "window functions over the rows of a dataset, not metrics",
    "ranking": "window functions over the rows of a dataset, not metrics",
    "sample_population": "aggregates of rows, VARIANCE and STDDEV, that no metric names",
    "starts_with_ends_with": "rows of a dataset, not metrics",
    "trim_spaces": "rows of a dataset, not metrics",
    "try_cast": "rows of a dataset, not metrics",
    # The 7 cases between apache/ossie 438b953 and ea92bb7, answered the same way.
    # test_aggregate_filter_as_a_question asks what a question can of the first.
    "aggregate_filter": "aggregates of rows with a FILTER and a CASE, that no metric names",
    "date_parts": "rows of a dataset, constants, and grouping by an expression",
    "date_trunc_parts": "rows of a dataset, and constants",
    "like_ilike": "rows of a dataset, not metrics",
    "nvl_default": "rows of a dataset, not metrics",
    "position_one_based": "rows of a dataset, not metrics",
    "round_fallback": "CTEs and a UNION ALL of constants",
    "a16_filtered_window_total": (
        "a window over a measure, SUM(AGG(m)) OVER (), and a measure in a correlated "
        "scalar subquery"
    ),
    # The error of a query that names the model in FROM: a question names no
    # relation. test_a_model_is_not_a_relation checks that none is asked.
    "e01_semantic_model_not_a_relation": "the semantic model named as a relation in FROM",
    "join_without_measures": "datasets joined in FROM, rows with no measure",
}

# DuckDB column types of scott.sql -> ClickHouse. Nullable follows DESCRIBE.
TYPES = {"INTEGER": "Int32", "VARCHAR": "String", "DATE": "Date32"}


# A call of executeExpand in a script: the query, then its expansion between {_| and |_}.
CALL = re.compile(
    r"^executeExpand\((?P<query>.*?)\);\n> \{_\|\n(?P<expansion>.*?)\n\|_\} : string\n",
    re.S | re.M,
)


def suite() -> Path:
    return Path(os.environ["OSSIE_REPO"]) / "compliance" / "query"


def cases() -> list[str]:
    found = sorted(p.stem for p in suite().glob("*.ost"))
    if not found:
        pytest.skip("this checkout of apache/ossie predates its ost scripts (#769)")
    return found


def call(case: str) -> re.Match:
    """The one query of a case's script, with its expansion."""
    cases()  # skips on a checkout without the scripts
    calls = list(CALL.finditer((suite() / f"{case}.ost").read_text()))
    assert len(calls) == 1, f"{case}.ost has {len(calls)} queries; a question asks one"
    return calls[0]


def all_calls(case: str) -> list[re.Match]:
    """Every query of a case's script, each with its expansion."""
    cases()  # skips on a checkout without the scripts
    return list(CALL.finditer((suite() / f"{case}.ost").read_text()))


def clickhouse_type(duckdb_type: str, nullable: bool) -> str:
    m = re.fullmatch(r"DECIMAL\((\d+),(\d+)\)", duckdb_type)
    t = f"Decimal({m[1]}, {m[2]})" if m else TYPES[duckdb_type]
    return f"Nullable({t})" if nullable else t


@pytest.fixture(scope="module")
def scott_duck():
    """DuckDB with scott.sql run as written: the reference engine's copy of the data."""
    import duckdb

    con = duckdb.connect()
    # The ost runner's session (ost/src/ossie_ost/runner.py): NULL is the largest value in
    # an ORDER BY that says nothing of NULLS (the spec's "Window ORDER BY NULL Placement"),
    # where DuckDB puts it last both ways, and the zone is UTC.
    con.execute("set TimeZone = 'UTC'")
    con.execute("set default_null_order = 'nulls_last_on_asc_first_on_desc'")
    con.execute((suite() / "scott" / "scott.sql").read_text())
    yield con
    con.close()


@pytest.fixture(scope="module")
def ex(clickhouse, scott_duck):
    """The executor over the suite's model, the data copied from DuckDB table by
    table so the file stays the suite's and the values stay what the file says."""
    clickhouse.command("DROP DATABASE IF EXISTS scott")
    clickhouse.command("CREATE DATABASE scott")
    tables = scott_duck.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'scott'"
    ).fetchall()
    for (table,) in tables:
        described = scott_duck.execute(f"DESCRIBE scott.{table}").fetchall()
        columns = [(name, clickhouse_type(t, null == "YES")) for name, t, null, *_ in described]
        clickhouse.command(
            f"CREATE TABLE scott.{table} ({', '.join(f'{n} {t}' for n, t in columns)}) "
            "ENGINE = MergeTree ORDER BY tuple()"
        )
        rows = scott_duck.execute(f"SELECT * FROM scott.{table}").fetchall()
        clickhouse.insert(table, rows, column_names=[n for n, _ in columns], database="scott")
    yield Executor(clickhouse, load_model(suite() / "scott" / "scott_model.ossie.yaml"))
    clickhouse.command("DROP DATABASE scott")


def expected(scott_duck, case: str, expansion: str | None = None):
    """Columns and rows of the case's expansion, run on DuckDB over scott.sql: the
    rows the script's table shows, with the types DuckDB gives them."""
    res = scott_duck.execute(expansion or call(case)["expansion"])
    return [d[0] for d in res.description], res.fetchall()


def _cents(x) -> Decimal:
    """Rounded to 2 decimal places, halves away from zero."""
    return Decimal(repr(float(x))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def values_match(actual, wanted, floats=False) -> bool:
    """README, "Comparing results": NULL matches NULL, exact numerics are equal,
    an approximate one rounded to 2 decimal places (halves away from zero) equals
    the expected value, which the script's table shows rounded so. Whether a value
    is approximate is the expansion's call: a float returned for an exact one must
    equal it exactly, unless ``floats``: the query's literals are read as Float64
    here (0.125 in ROUND(0.125, 2) is a DECIMAL in DuckDB), so the result is the
    executor's approximate numeric, matched by its rounding."""
    if actual is None or wanted is None:
        return actual is None and wanted is None
    if (isinstance(wanted, float) or floats and isinstance(actual, float)) and isinstance(
        actual, (int, float, Decimal)
    ):
        return math.isfinite(float(actual)) and _cents(actual) == _cents(wanted)
    if isinstance(actual, (int, float, Decimal)) and isinstance(wanted, (int, Decimal)):
        return Decimal(actual) == Decimal(wanted)
    return actual == wanted


def rows_match(actual: list[tuple], wanted: list[tuple], ordered: bool, floats=False) -> bool:
    """Rows as multisets, duplicates counted; in order when the query orders them."""
    if len(actual) != len(wanted):
        return False
    if ordered:
        return all(
            all(values_match(a, w, floats) for a, w in zip(ra, rw, strict=True))
            for ra, rw in zip(actual, wanted, strict=True)
        )
    left = Counter(actual)
    for row in wanted:
        match = next(
            (
                r
                for r in left
                if left[r] and all(values_match(a, w, floats) for a, w in zip(r, row, strict=True))
            ),
            None,
        )
        if match is None:
            return False
        left[match] -= 1
    return True


def test_every_case_has_its_question():
    found = cases()
    known = [*CASES, *REFUSED, *NOT_ASKED]
    assert len(known) == len(set(known)), "a case is listed twice"
    missing = [c for c in found if c not in known]
    assert not missing, f"apache/ossie added cases without a question here: {missing}"
    stale = [c for c in known if c not in found]
    assert not stale, f"cases listed here that apache/ossie no longer has: {stale}"


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_refused_case(ex, case):
    with pytest.raises(PlanError, match="aggregates dept rows"):
        ex.execute(REFUSED[case])


@pytest.mark.parametrize("case", sorted(CASES))
def test_case(ex, scott_duck, case):
    questions = CASES[case] if isinstance(CASES[case], list) else [CASES[case]]
    calls = all_calls(case)
    assert len(calls) == len(questions), f"{case}.ost has {len(calls)} queries"
    for question, match in zip(questions, calls, strict=True):
        columns, rows = expected(scott_duck, case, match["expansion"])
        result = ex.execute(question)
        # The case aliases each AGG(m) as m; this executor names a column dataset.metric.
        names = [c.lower().rpartition(".")[2] for c in result.columns]
        assert names == [c.lower() for c in columns]
        # The query's own ORDER BY, not one in a window or a subquery.
        ordered = sqlglot.parse_one(match["query"]).args.get("order") is not None
        assert rows_match(result.rows, rows, ordered), (result.rows, rows, result.sql)


def test_aggregates_over_no_rows(ex):
    """README, "Result semantics": standard SQL, so SUM over no rows is NULL and
    COUNT is 0, whatever ClickHouse's own defaults."""
    result = ex.execute(Query(("emp.sum_sal", "emp.emp_count"), filters=("emp.sal < 0",)))
    assert result.rows == [(None, 0)]


def test_a_model_is_not_a_relation(ex):
    """e01: only a dataset's metric answers a question, and it is named with its dataset;
    the model is no dataset, so a bare ``sum_sal`` or ``scott_model.sum_sal`` is unknown."""
    for name in ("sum_sal", "scott_model.sum_sal"):
        with pytest.raises(PlanError, match=f"unknown metric '{re.escape(name)}'"):
            ex.execute(Query((name,)))


@pytest.mark.parametrize("day", range(1, 8))
def test_dayofweek_is_iso(ex, scott_duck, day):
    """dayofweek_iso: DAYOFWEEK, in EXTRACT and in DATE_PART, is the ISO 8601 day
    number, Monday 1 to Sunday 7 (spec, "Alternative Extraction Syntax"). The expected
    hire dates are the script's expansion, DuckDB's ISODOW, over every employee."""
    wanted = {
        d
        for (d,) in scott_duck.execute(
            f"SELECT hiredate FROM scott.emp WHERE EXTRACT(ISODOW FROM hiredate) = {day}"
        ).fetchall()
    }
    if day in (1, 7):  # the two days that tell the numberings apart (the script's note)
        assert wanted
    for call_ in (
        f"EXTRACT(DAYOFWEEK FROM emp.hiredate) = {day}",
        f"DATE_PART('dayofweek', emp.hiredate) = {day}",
    ):
        got = ex.execute(Query(("emp.emp_count",), ("emp.hiredate",), (call_,)))
        assert {r[0] for r in got.rows} == wanted, (call_, got.sql)


# Cases whose queries select expressions over the rows of a dataset. Each expression is
# the text the case wrote, read by parse() and rewritten by rewrite_tree as a model's
# expression is, and the query is run on ClickHouse over the dataset's table; the rows are
# the script's. What this does not cover: the clauses that are not an expression of the
# select list or the WHERE condition (FROM, ORDER BY, which here name columns only), and
# the planner's own handling of a model's field or metric (the expression is not inlined
# in a question).
EXPRESSION_CASES = (
    "greatest_least_null",
    "numeric_semantics",
    "commission_percentiles",
    "date_time_construction",
    "decimal_division",
    "distinct_join",
    "integer_true_division",
    "is_distinct_from",
    "lag_lead",
    "ranking",
    "sample_population",
    "starts_with_ends_with",
    "trim_spaces",
    "try_cast",
    "aggregate_filter",
    "date_parts",
    "date_trunc_parts",
    "like_ilike",
    "nvl_default",
    "position_one_based",
    "round_fallback",
)


def expression_texts(query: str) -> tuple[list[str], str | None]:
    """The text of each item of a query's select list, and of its WHERE condition, as the
    case wrote them: cut from the query by the position of the tokens, not printed again
    from a tree, which would lose what the author wrote (a pair of parentheses).

    A token counts when it is outside every ( ) and [ ]. The WHERE condition ends at the
    first GROUP BY, HAVING, QUALIFY, WINDOW, ORDER BY, LIMIT, OFFSET or FETCH. What it
    does not do: strip an alias written without AS (`a b` stays whole), tell the SELECTs
    of a UNION or another set operation apart (the first FROM and WHERE are the ones
    read), or track { } (a map literal's commas would split the select list)."""
    tokens = sqlglot.tokenize(query, read=OssieSQL)
    depth, top = 0, []
    opening = (TokenType.L_PAREN, TokenType.L_BRACKET)
    closing = (TokenType.R_PAREN, TokenType.R_BRACKET)
    for i, token in enumerate(tokens):
        depth += token.token_type in opening
        depth -= token.token_type in closing
        if depth == 0:
            top.append(i)

    def first(*types):
        return next((i for i in top if tokens[i].token_type in types), None)

    # The FROM of IS [NOT] DISTINCT FROM is no clause.
    after_distinct = {i + 1 for i in top if tokens[i].token_type == TokenType.DISTINCT}
    select = first(TokenType.SELECT)
    from_ = next(
        (i for i in top if tokens[i].token_type == TokenType.FROM and i not in after_distinct),
        None,
    )
    assert select == 0 and from_, query
    items, begin = [], select + 1
    for i in [
        *[i for i in top if select < i < from_ and tokens[i].token_type == TokenType.COMMA],
        from_,
    ]:
        alias = [j for j in top if begin <= j < i and tokens[j].token_type == TokenType.ALIAS]
        stop = tokens[alias[-1]].start if alias else tokens[i].start
        items.append(query[tokens[begin].start : stop].strip())
        begin = i + 1
    where, condition = first(TokenType.WHERE), None
    if where is not None:
        after = first(
            TokenType.GROUP_BY,
            TokenType.HAVING,
            TokenType.QUALIFY,
            TokenType.WINDOW,
            TokenType.ORDER_BY,
            TokenType.LIMIT,
            TokenType.OFFSET,
            TokenType.FETCH,
        )
        end = tokens[after].start if after is not None and after > where else len(query)
        condition = query[tokens[where].end + 1 : end].strip()
    return items, condition


@pytest.mark.parametrize(
    "query, items, condition",
    [
        ("SELECT [1, 2] AS a, b FROM t", ["[1, 2]", "b"], None),
        ("SELECT a[1], b FROM t WHERE c[1] IN (1, 2)", ["a[1]", "b"], "c[1] IN (1, 2)"),
        ("SELECT a FROM t WHERE x = 1 QUALIFY y > 1", ["a"], "x = 1"),
        ("SELECT a FROM t WHERE x = 1 OFFSET 2", ["a"], "x = 1"),
        ("SELECT a FROM t WHERE x = 1 FETCH FIRST 1 ROWS ONLY", ["a"], "x = 1"),
        ("SELECT a FROM t WHERE x = 1 WINDOW w AS (PARTITION BY b)", ["a"], "x = 1"),
    ],
)
def test_expression_texts_cut_the_select_list_and_the_condition(query, items, condition):
    assert expression_texts(query) == (items, condition)


def selects(query: str) -> list[tuple[int, int]]:
    """Where each SELECT of a query starts and ends in its text, when the query is several:
    a WITH, whose SELECTs are in parentheses, or the sides of a UNION. A SELECT ends at the
    parenthesis that closes around it, at a UNION or with the text. What it does not do:
    find a SELECT inside another one, a subquery."""
    found, start, inside, depth = [], None, 0, 0
    for token in sqlglot.tokenize(query, read=OssieSQL):
        if token.token_type == TokenType.R_PAREN:
            depth -= 1
        if start is not None and (
            depth < inside or depth == inside and token.token_type == TokenType.UNION
        ):
            found.append((start, token.start))
            start = None
        if token.token_type == TokenType.SELECT:
            assert start is None, f"a subquery: {query}"
            start, inside = token.start, depth
        if token.token_type == TokenType.L_PAREN:
            depth += 1
    return [*found, (start, len(query))]


def on_clickhouse(query: str) -> str:
    """The case's query as ClickHouse SQL, each of its SELECTs read by one_on_clickhouse."""
    out, done = [], 0
    for start, end in selects(query):
        out += [query[done:start], one_on_clickhouse(query[start:end]), " "]
        done = end
    return "".join(out)


def one_on_clickhouse(query: str) -> str:
    """A SELECT as ClickHouse SQL: each expression of the select list and the WHERE
    condition read by parse() from its own text and rewritten as a model's is, the
    datasets of scott_model read from their tables in scott."""
    tree = sqlglot.parse_one(query, read=OssieSQL)
    for table in tree.find_all(exp.Table):
        if table.db == "scott_model":
            table.set("db", exp.to_identifier("scott"))
    items, condition = expression_texts(query)
    assert len(items) == len(tree.expressions), (items, query)
    for item, text in zip(list(tree.expressions), items, strict=True):
        rewritten = rewrite_tree(parse(text))
        item.set("this", rewritten) if isinstance(item, exp.Alias) else item.replace(rewritten)
    where = tree.args.get("where")
    assert (where is None) == (condition is None), query
    if where:
        where.set("this", rewrite_tree(parse(condition)))
    return tree.sql("clickhouse")


# Queries of the cases above that the server refuses, by (case, index of the query in the
# script): each is a refusal of the server, not a wrong value, and the test expects it, so
# the day the translator or the server changes it fails.
# - LAG(comm, 2, -1.00): a decimal literal is Float64 in ClickHouse, which has no supertype
#   with the Decimal column. The default would have to be cast to the type of the column
#   (accurateCast(-1.00, toTypeName(...))); not done, as that is a choice of how a default
#   of another type reads (0.125 into Decimal(7, 2) is 0.12).
# - TIME: ClickHouse has the type, and no extraction function reads it (toHour, formatDateTime).
SERVER_REFUSES = {
    ("date_time_construction", 3): "Illegal type Time of argument of function toHour",
    ("lag_lead", 0): "There is no supertype for the argument type 'Nullable(Decimal(7, 2))'",
}


# Cases whose decimal literals are read as Decimal by a CAST of their text. A literal
# is Float64 in ClickHouse, where 1.005 is stored below the tie, so ROUND(1.005, 2) is 1.00
# and the case's 1.01 needs an exact value (docs/decisions/round-and-mod.md). With one,
# as in a Decimal column, ROUND and the spec's fallback are checked digit for digit;
# test_round_of_a_literal_is_that_of_a_float pins the literal's own answer.
EXACT_LITERALS = {"round_fallback": (r"(?<=THEN)\s+(-?\d+\.\d+)", r" CAST('\1' AS DECIMAL(4, 3))")}

SETTINGS = ", ".join(setting.sql() for setting in _settings())


@pytest.mark.parametrize("case", EXPRESSION_CASES)
def test_expression_case(ex, scott_duck, case):
    """greatest_least_null: GREATEST and LEAST are NULL if any argument is NULL, whatever
    ClickHouse's own greatest does with a NULL. numeric_semantics: ROUND takes a tie away
    from zero and / is true division, whatever ClickHouse's round and the integer / do."""
    calls = all_calls(case)
    assert calls, f"{case}.ost has no query"
    for index, match in enumerate(calls):
        columns, rows = expected(scott_duck, case, match["expansion"])
        # With the settings of every query the planner writes: an aggregate over no rows is
        # NULL (aggregate_functions_null_for_empty), as SUM ... FILTER is in a group.
        query = match["query"]
        if case in EXACT_LITERALS:
            query, replaced = re.subn(*EXACT_LITERALS[case], query)
            assert replaced, f"{case}.ost has no decimal literal"
        sql = f"{on_clickhouse(query)} SETTINGS {SETTINGS}"
        if (case, index) in SERVER_REFUSES:
            with pytest.raises(Exception, match=re.escape(SERVER_REFUSES[case, index])):
                ex.client.query(sql)
            continue
        result = ex.client.query(sql)
        # The client names no columns when there are no rows (like_ilike's empty answers).
        names = [c.lower() for c in result.column_names]
        assert names == [c.lower() for c in columns] or not result.result_rows, sql
        ordered = sqlglot.parse_one(match["query"]).args.get("order") is not None
        assert rows_match(result.result_rows, rows, ordered, floats=True), (
            result.result_rows,
            rows,
            sql,
        )


def test_round_of_a_literal_is_that_of_a_float(ex):
    """round_fallback on a literal as written: Float64, a best-effort tie."""
    rounded = [to_clickhouse(f"ROUND({x}, 2)") for x in ("0.125", "0.285", "1.005")]
    assert ex.client.query(f"SELECT {', '.join(rounded)}").result_rows == [(0.13, 0.28, 1.0)]


def test_aggregate_filter_as_a_question(ex, scott_duck):
    """aggregate_filter's first query with FILTER on the metrics of a question: a
    department with no salesman keeps its row, with 0 for the count and NULL for the rest."""
    match = all_calls("aggregate_filter")[0]
    _, rows = expected(scott_duck, "aggregate_filter", match["expansion"])
    salesmen = "FILTER (WHERE emp.job = 'SALESMAN')"
    metrics = ("emp_count", "sum_sal", "min_sal", "max_sal", "avg_sal")
    result = ex.execute(
        Query(
            tuple(f"emp.{m} {salesmen} AS salesman_{m}" for m in metrics),
            ("emp.deptno",),
            order_by=("emp.deptno",),
        )
    )
    # A question's columns start with its dimensions, as the query's do.
    assert rows_match(result.rows, rows, ordered=True), (result.rows, rows, result.sql)
