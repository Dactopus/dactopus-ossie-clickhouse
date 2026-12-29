"""The Layer 3 cases of apache/ossie (``compliance/wide_table``).

Each case is a script for Ossie's ``ost`` runner with a query in the JSON representation of
wide_table_semantics.md section 3.7. The query is read from the script and asked as the
question it is, so the executor gets the suite's own document; the expected rows are the
script's. ``query`` here is not a Layer 3 binding (docs/decisions/beyond-layer-3.md): it
answers several filters, names a dataset's metric ``dataset.metric`` and takes no alias, so a
case that asks for an error, or for an alias, is listed with what this executor does instead,
and a case the checkout has and this file does not fails until it is added.
The data and the models are the suite's own, its ``.sql`` files loaded through DuckDB, but for
the database: ``retail`` becomes ``ossie_wide_retail``, one of ours on the shared server.

Needs ``OSSIE_REPO``, a checkout of apache/ossie, and a ClickHouse server.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from dactopus_ossie_clickhouse.executor import Executor
from dactopus_ossie_clickhouse.model import load_model
from dactopus_ossie_clickhouse.planner import PlanError, Query

pytestmark = pytest.mark.skipif(
    "OSSIE_REPO" not in os.environ, reason="OSSIE_REPO: a checkout of apache/ossie"
)

TYPES = {"INTEGER": "Int32", "VARCHAR": "String"}
# Data -> the models over it.
MODELS = {
    "retail": ("retail_model", "retail_keys"),
    "stores": ("stores_model", "stores_ambiguous_model"),
    "history": ("history_model",),
}

# Cases whose rows this executor returns.
ANSWERED = """
    a01 a02 a03 a04 a05 a06 a07 a08 a10 a11 a12 a13 a14 a15 a16 a17 a18 a19 a20 a21 a22 a23
    a24 a26 a27 a28 a32 a33 a34 a42 a43 a44
""".split()
# Cases that ask for an error, and what the planner's says.
REFUSED = {
    "e03": "needs at least one metric or dimension",
    "e04": r"unknown metric 'orders\.no_such_metric'",
    "e05": r"unknown field 'orders\.total_revenue'",
    "e06": r"unknown metric 'orders\.amount': it is a field of orders",
    "e08": "uses a window function",
    "e11": "unknown metric 'amount_less_order'",  # hidden: no question can have it
    "e13": "not joined through many-to-one relationships",
    "e14": "unknown metric 'row_count'",  # hidden too
    "e16": "'tickets.ticket_count' cannot be with this question's dimensions",
    "e17": "not joined through many-to-one relationships",
    "e18": "'returns.total_returns' cannot be with this question's dimensions and row filters",
    "e20": r"unknown field 'customers\.no_such_field'",
    "e21": r"unknown field 'customers\.no_such_field'",
    "e22": "not joined through many-to-one relationships",
    "e23": "not joined through many-to-one relationships",
    "e24": "ambiguous join from 'store_sales' to 'date_dim'",
    "e25": "ambiguous join from 'store_sales' to 'date_dim'",
    "e28": r"unknown field 'customers\.no_such_field'",
    "e31": "cannot be with this question's dimensions",
    "e32": "not a condition",
    # Section 8 orders the filter's path (row 16) before the ambiguous one (row 17); the
    # planner orders no errors by that table, and names the first metric it cannot answer.
    "e34": "'store_sales.total_sales' cannot be .*ambiguous join from 'store_sales' to 'date_dim'",
}
# Cases that ask for an error and are answered (docs/decisions/beyond-layer-3.md), and the rows,
# by hand from the suite's data.
BEYOND = {
    # an aggregate in a filter is a condition on the groups
    "e07": [(650,)],
    # a filter over two datasets the metric's root joins
    "e09": [(200,)],
    # a window over the grouped rows
    "e12": [(650,)],
    # a metric of the one side by a field of the many side
    "e15": [("O1", 1), ("O2", 1), ("O3", 1), ("O4", 1)],
    # dimensions of the one side with a filter on the many side
    "e19": [("EAST",), ("WEST",)],
    # a metric of the one side by a field of the many side
    "e26": [("V1", 1), ("V2", 1), ("V3", 1)],
    # two filters
    "e27": [(200,)],
    # an alias, which a question has not
    "e29": [("EAST", 350, 25), ("NORTH", None, 10), ("WEST", 300, None)],
}
# Cases that return rows and are declined, which section 9 allows. The data has two rows of a
# customer, the model declares no key of customers, and this executor asks for one.
DECLINED = {
    "a29": "'customers' declares no primary_key or unique_keys",
    "a30": "'customers' declares no primary_key or unique_keys",
    "a31": "'customers' declares no primary_key or unique_keys",
}
NOT_ASKED = {
    "a09": "one dimension and one metric twice, told apart by aliases",
    "a25": "two columns of one name",
    "e01": "a key no Query has",
    "e02": "a null for the list of filters",
    "e30": "a metric twice: test_equal_names_are_declined_not_renamed",
}

# The queries of a case: the argument of executeLower or executeJson, and the expected result,
# an error line, a table or the JSON binding.
CALL = re.compile(
    r"^execute(?:Lower|Json)\(\"(?P<model>\w+)\", (?P<query>\{.*?\})\);\n"
    r"> (?P<expected>.*?)(?=\nexecute(?:Lower|Json)\(|\n\n# End)",
    re.S | re.M,
)


def suite() -> Path:
    return Path(os.environ["OSSIE_REPO"]) / "compliance" / "wide_table"


def scripts(case: str) -> list[re.Match]:
    path = next(suite().glob(f"{case}_*.ost"), None)
    if path is None:
        pytest.skip(f"this checkout of apache/ossie has no wide table case {case}")
    text = path.read_text()
    found = list(CALL.finditer(text))
    assert found and len(found) == len(re.findall(r"(?m)^execute", text)), (
        f"{path.name}: a query without its expected result"
    )
    return found


def script(case: str) -> re.Match:
    return scripts(case)[0]


def question(case: str, call: int = 0) -> Query:
    """The case's query document as a question. An alias is dropped: this executor takes
    none, so the columns are compared by position."""
    doc = json.loads(scripts(case)[call]["query"])

    def reference(entry) -> str:
        return entry if isinstance(entry, str) else entry.get("field") or entry["metric"]

    return Query(
        tuple(reference(m) for m in doc.get("metrics", [])),
        tuple(reference(d) for d in doc.get("dimensions", [])),
        tuple(doc.get("filters", [])),
    )


def cell(text: str):
    text = text.strip()
    if not text:
        return None
    try:
        return float(text) if "." in text else int(text)
    except ValueError:
        return text


def table_rows(expected: str) -> list[tuple]:
    """The rows of a script's table, `| EAST | 350 |`, without its header."""
    lines = [ln for ln in expected.splitlines() if ln.startswith("| ")][1:]
    return [tuple(cell(c) for c in ln.strip("|").split("|")) for ln in lines]


def json_rows(expected: str) -> list[tuple]:
    """The rows of a script's JSON result binding, each as the tuple of its columns in order."""
    block = re.search(r"\{_\|\n(.*?)\n\|_\}", expected, re.S)[1]
    result = json.loads(block)
    names = [c["name"] for c in result["columns"]]
    return [tuple(row[n] for n in names) for row in result["rows"]]


@pytest.fixture(scope="module")
def executors(clickhouse, tmp_path_factory):
    """An executor for each model of the suite, over the suite's data."""
    import duckdb

    con = duckdb.connect()
    found, databases = {}, []
    try:
        for data, models in MODELS.items():
            root, database = suite() / data, f"ossie_wide_{data}"
            con.execute((root / f"{data}.sql").read_text())
            clickhouse.command(f"DROP DATABASE IF EXISTS {database}")
            databases.append(database)
            clickhouse.command(f"CREATE DATABASE {database}")
            tables = con.execute(
                f"SELECT table_name FROM information_schema.tables WHERE table_schema = '{data}'"
            ).fetchall()
            for (table,) in tables:
                described = con.execute(f"DESCRIBE {data}.{table}").fetchall()
                columns = [
                    (name, TYPES[kind] if null == "NO" else f"Nullable({TYPES[kind]})")
                    for name, kind, null, *_ in described
                ]
                clickhouse.command(
                    f"CREATE TABLE {database}.{table} "
                    f"({', '.join(f'{n} {t}' for n, t in columns)}) "
                    "ENGINE = MergeTree ORDER BY tuple()"
                )
                rows = con.execute(f"SELECT * FROM {data}.{table}").fetchall()
                if rows:
                    clickhouse.insert(
                        table, rows, column_names=[n for n, _ in columns], database=database
                    )
            for name in models:
                model = tmp_path_factory.mktemp("wide") / f"{name}.ossie.yaml"
                text = (root / f"{name}.ossie.yaml").read_text()
                model.write_text(text.replace(f"source: {data}.", f"source: {database}."))
                found[name] = Executor(clickhouse, load_model(model))
        yield found
    finally:
        # Whatever failed after CREATE, the shared server does not keep the databases.
        con.close()
        for database in databases:
            clickhouse.command(f"DROP DATABASE IF EXISTS {database}")


@pytest.fixture(scope="module")
def ex(executors):
    return executors["retail_model"]


def numbers(rows) -> list[tuple]:
    """Rows with numbers as floats, so 175.00 matches 175, sorted: row order is undefined."""
    norm = [tuple(float(v) if isinstance(v, int | float) else v for v in r) for r in rows]
    return sorted(norm, key=str)


def test_every_case_is_listed():
    found = {path.name.partition("_")[0] for path in suite().glob("*.ost")}
    known = [*ANSWERED, *REFUSED, *BEYOND, *DECLINED, *NOT_ASKED]
    assert len(known) == len(set(known)), "a case is listed twice"
    assert not (missing := found - set(known)), f"apache/ossie added cases: {sorted(missing)}"
    assert not (stale := set(known) - found), f"apache/ossie no longer has: {sorted(stale)}"


@pytest.mark.parametrize("case", ANSWERED)
def test_case(executors, case):
    for call, found in enumerate(scripts(case)):
        rows = executors[found["model"]].execute(question(case, call)).rows
        expected = json_rows if '"columns"' in found["expected"] else table_rows
        assert numbers(rows) == numbers(expected(found["expected"]))


@pytest.mark.parametrize("case", REFUSED)
def test_refused_case(executors, case):
    for call, found in enumerate(scripts(case)):
        assert found["expected"].startswith("error: "), f"{case} returns rows"
        with pytest.raises(PlanError, match=REFUSED[case]):
            executors[found["model"]].execute(question(case, call))


@pytest.mark.parametrize("case", DECLINED)
def test_declined_case(executors, case):
    with pytest.raises(PlanError, match=DECLINED[case]):
        executors[script(case)["model"]].execute(question(case))


@pytest.mark.parametrize("case", BEYOND)
def test_case_answered_beyond_layer_3(executors, case):
    for call, found in enumerate(scripts(case)):
        assert found["expected"].startswith("error: "), f"{case} returns rows"
        rows = executors[found["model"]].execute(question(case, call)).rows
        assert numbers(rows) == numbers(BEYOND[case])


def test_an_empty_list_of_filters_is_no_filter(ex):
    """a24 (section 3.4): the result is that of a05, the order amount by region."""
    q = question("a24")
    assert q.filters == ()
    result = ex.execute(q)
    assert numbers(result.rows) == numbers(table_rows(script("a24")["expected"]))
    assert "WHERE" not in result.sql


@pytest.mark.parametrize("case", ["a27", "a28"])
def test_a_dataset_metric_is_named_by_its_dataset(ex, case):
    """a27 (section 3.8.2): orders.total_amount and returns.total_amount, both called
    total_amount in the SQL binding, are columns of their own, here by their whole reference
    as the JSON binding names them; a28 asks them with aliases, which this executor does not
    take (the question is asked without them), and in the model's spelling, ORDERS.Total_Amount,
    whose column is named as the model does."""
    result = ex.execute(question(case))
    assert numbers(result.rows) == numbers(json_rows(script(case)["expected"]))
    assert result.columns[1:3] == ["orders.total_amount", "returns.total_amount"]
    # One identifier, dot inside: ClickHouse would read orders.total_amount as a column
    # total_amount of a table orders.
    assert 'AS "orders.total_amount"' in result.sql and 'AS "returns.total_amount"' in result.sql


def test_two_filters_are_answered_beyond_layer_3(ex):
    """e27: this version of the spec rejects two filters (E_DEFERRED_MULTIPLE_FILTERS,
    section 3.4); this executor answers them as one condition, as section 9 lets an engine
    that is asked to (docs/decisions/beyond-layer-3.md). The orders over 100 of customers in
    EAST: O2 of C1, 200."""
    q = question("e27")
    assert len(q.filters) == 2
    assert ex.execute(q).rows == [(200,)]


def test_an_unknown_name_is_refused_with_two_filters(ex):
    """e28: the spec orders E_DEFERRED_MULTIPLE_FILTERS before E_NAME_NOT_FOUND. Two filters
    are no error here, so the unknown name is the one refused, and the message names it."""
    with pytest.raises(PlanError, match=r"unknown field 'customers\.no_such_field'"):
        ex.execute(question("e28"))


def test_equal_names_are_declined_not_renamed(ex):
    """e29 and e30: equal column names are no error of the SQL binding (section 3.8.1), and
    an engine that cannot return them declines (section 9, E_UNSUPPORTED_QUERY), never
    renames. The planner declines a question with two columns of one name: the metric asked
    twice, in another spelling (e30), and an expression named `region` beside the dimension
    region, the nearest this executor has to the alias of e29 (`x AS name`)."""
    twice = Query(("orders.total_amount", "ORDERS.Total_Amount"), ("customers.region",))
    with pytest.raises(PlanError, match="two selected columns named 'orders.total_amount'"):
        ex.execute(twice)
    aliased = Query(
        ("orders.total_amount", "returns.total_amount AS region"), ("customers.region",)
    )
    with pytest.raises(PlanError, match="two selected columns named 'region'"):
        ex.execute(aliased)


def test_a_filter_over_two_datasets_is_answered_when_one_metric_reaches_both(ex):
    """e31 asks for E_CROSS_DATASET_FILTER (section 3.4). With the metric of orders alone, the
    filter reads orders and customers, which the metric's root joins: one WHERE over the
    joins, EAST with the order over 100 (O2, 200). The case's own query, with returns too,
    is refused: returns does not reach orders."""
    q = question("e31")
    with pytest.raises(PlanError, match="cannot be with this question's dimensions"):
        ex.execute(q)
    orders_only = Query(("orders.total_amount",), q.dimensions, q.filters)
    assert ex.execute(orders_only).rows == [("EAST", 200)]


def test_an_answer_with_no_rows_keeps_its_columns_and_types(ex):
    """GitHub issue 121: a05 asks for the order amount by region, a13 adds the filter FALSE.
    The Native response of an empty answer has no header, so the client reports no columns;
    the executor asks the server what the query returns."""
    control = ex.execute(question("a05"))
    empty = ex.execute(question("a13"))
    assert control.rows
    assert empty.rows == []
    assert (empty.columns, empty.types) == (control.columns, control.types)
    assert empty.types == ["Nullable(String)", "Nullable(Int64)"]
