"""Executor against a ClickHouse test database with a ReplacingMergeTree fact
table and a dictionary dimension, created here."""

import json
import re
import socket
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from clickhouse_connect.driver.exceptions import OperationalError

from dactopus_ossie_clickhouse import executor, load_model
from dactopus_ossie_clickhouse._vendor.ossie import OssieSemanticModel
from dactopus_ossie_clickhouse.cli import main
from dactopus_ossie_clickhouse.executor import Executor, ServerFunctions
from dactopus_ossie_clickhouse.model import overrides
from dactopus_ossie_clickhouse.planner import (
    _CLICKHOUSE_REPEAT_SAFE,
    _CLICKHOUSE_REPEAT_SAFE_ANY_CASE,
    PlanError,
    Query,
)
from dactopus_ossie_clickhouse.translate import parse
from tests.conftest import FakeClickHouse, connect, dictionary_credentials, server_url
from tests.tpcds_model import EXACT as EXACT_TPCDS
from tests.tpcds_model import TWO_PART

FIXTURE = Path(__file__).parent / "fixtures" / "history.yaml"
# The server loads a dictionary as the source's USER, default without a password.
COUNTRY_SOURCE = (
    f"SOURCE(CLICKHOUSE(TABLE 'country_src' DB 'ossie_test' {dictionary_credentials()})) "
    "LAYOUT(COMPLEX_KEY_HASHED()) LIFETIME(0)"
)
SETUP = f"""
CREATE DATABASE IF NOT EXISTS ossie_test;
DROP DICTIONARY IF EXISTS ossie_test.country;
DROP DICTIONARY IF EXISTS ossie_test.`country names`;
DROP DICTIONARY IF EXISTS ossie_test.`country.v2`;
DROP TABLE IF EXISTS ossie_test.orders;
DROP TABLE IF EXISTS ossie_test.esc;
DROP TABLE IF EXISTS ossie_test.country_src;
CREATE TABLE ossie_test.orders (order_id UInt32, amount Float64, country_code String, ver UInt32)
  ENGINE = ReplacingMergeTree(ver) ORDER BY order_id;
INSERT INTO ossie_test.orders VALUES (1, 10, 'DE', 1), (2, 20, 'FR', 1), (3, 30, 'XX', 1);
INSERT INTO ossie_test.orders VALUES (1, 15, 'DE', 2);
CREATE TABLE ossie_test.country_src (code String, name String) ENGINE = Memory;
INSERT INTO ossie_test.country_src VALUES ('DE', 'Germany'), ('FR', 'France');
CREATE DICTIONARY ossie_test.country (code String, name String) PRIMARY KEY code
  {COUNTRY_SOURCE};
CREATE DICTIONARY ossie_test.`country names` (code String, name String) PRIMARY KEY code
  {COUNTRY_SOURCE};
CREATE DICTIONARY ossie_test.`country.v2` (code String, name String) PRIMARY KEY code
  {COUNTRY_SOURCE};
"""


@pytest.fixture(scope="module")
def ex(clickhouse):
    for stmt in filter(None, (s.strip() for s in SETUP.split(";"))):
        clickhouse.command(stmt)
    yield Executor(clickhouse, load_model(FIXTURE))
    clickhouse.command("DROP DATABASE ossie_test")


def test_introspection(ex):
    assert ex.catalog["orders"].engine == "ReplacingMergeTree" and ex.catalog["orders"].dedup
    assert not ex.catalog["orders_raw"].dedup  # overridden
    assert ex.catalog["country"].engine == "Dictionary"
    assert ex.catalog["country"].dictionary_key == "code"
    assert overrides(ex.model.datasets[1]) == {"dedup": "none"}


ORDERS = {"order_id", "amount", "country_code"}
REPLICATED = ("ReplicatedReplacingMergeTree", "", ("", ""), ORDERS)
PLAIN = ("MergeTree", "", ("", ""), ORDERS)


def distributed(table: str) -> tuple:
    return ("Distributed", f"Distributed('c', 'ossie_test', '{table}', rand())", ("", ""), ORDERS)


def view(target: str) -> tuple:
    return ("MaterializedView", "", ("ossie_test", target), ORDERS)


@pytest.mark.parametrize(
    "orders, under, final",
    [
        (("ReplacingMergeTree", "", ("", ""), ORDERS), None, True),
        (REPLICATED, None, True),  # a cluster with replication
        (("SharedReplacingMergeTree", "", ("", ""), ORDERS), None, True),  # ClickHouse Cloud
        (PLAIN, None, False),
        (("ReplicatedMergeTree", "", ("", ""), ORDERS), None, False),
        # A cluster's Distributed table over the replicated table on each shard.
        (distributed("orders_local"), REPLICATED, True),
        (distributed("orders_local"), PLAIN, False),  # FINAL would be an error
        (view("orders_local"), REPLICATED, True),
        (view("orders_local"), PLAIN, False),
        (distributed("orders_local"), view("orders_store"), True),  # store: Replacing
        (distributed("orders_local"), None, False),  # local table hidden: undecided
    ],
)
def test_final_follows_the_engine_of_the_stored_rows(orders, under, final):
    """Engines as system.tables reports them; no server needed."""
    tables = {
        ("ossie_test", "orders"): orders,
        ("ossie_test", "orders_store"): REPLICATED,
        ("ossie_test", "country"): ("Memory", "", ("", ""), {"code", "name"}),
    }
    if under:
        tables["ossie_test", "orders_local"] = under
    ex = Executor(FakeClickHouse(tables), load_model(FIXTURE))
    assert ex.catalog["orders"].dedup is final
    assert ("FINAL" in ex.planner.sql(Query(metrics=("revenue",)))) is final
    assert not ex.catalog["orders_raw"].dedup  # overridden
    undecided = [p for p in ex.check() if "cannot see" in p]
    if orders[0] == "Distributed" and not under:
        # orders_raw says "none": only orders is undecided, and the hidden
        # table's name stays out of the message.
        assert len(undecided) == 1 and "'orders'" in undecided[0]
        assert "orders_local" not in undecided[0]
    else:
        assert undecided == []


@pytest.mark.parametrize("limit", [None, 5])
@pytest.mark.parametrize("dimensions", [("country.name",), ("orders.country_code",)])
def test_an_answer_with_no_rows_has_the_columns_and_types_of_one_with_rows(ex, dimensions, limit):
    """The Native response of a query with no row has no header, so the client reports no
    columns (GitHub issue 121); the executor asks the server what the query returns, with
    its SETTINGS: join_use_nulls makes the joined country.name Nullable."""
    with_rows = ex.execute(Query(metrics=("revenue",), dimensions=dimensions, limit=limit))
    empty = ex.execute(
        Query(
            metrics=("revenue",),
            dimensions=dimensions,
            filters=("orders.amount < 0",),
            limit=limit,
        )
    )
    assert with_rows.rows
    assert empty.rows == [] and not empty.truncated
    assert empty.columns and (empty.columns, empty.types) == (with_rows.columns, with_rows.types)
    if dimensions == ("country.name",):
        assert empty.types[0] == "Nullable(String)"


def test_an_answer_with_no_rows_has_no_column_for_a_subcolumn(ex):
    """With the user's setting describe_include_subcolumns, DESCRIBE TABLE lists the
    subcolumns, such as country.name.null, as columns of their own."""
    client = connect()
    try:
        client.set_client_setting("describe_include_subcolumns", 1)
        own = Executor(client, load_model(FIXTURE))
        dimensions = ("country.name",)
        full = own.execute(Query(("revenue",), dimensions))
        empty = own.execute(Query(("revenue",), dimensions, ("orders.amount < 0",)))
    finally:
        client.close()
    assert full.rows and empty.rows == []
    assert (empty.columns, empty.types) == (full.columns, full.types)


def test_an_answer_with_no_rows_types_a_named_tuple_as_one_with_rows(ex, tmp_path):
    """DESCRIBE TABLE prints a named Tuple over several lines and without backticks,
    where the Native header of an answer with rows has one line with them."""
    ex.client.command("DROP TABLE IF EXISTS ossie_test.named")
    ex.client.command(
        "CREATE TABLE ossie_test.named (id UInt32, t Tuple(a Int32, `b c` String), "
        "ts Array(Tuple(a Int32, `b c` String))) ENGINE = MergeTree ORDER BY id"
    )
    ex.client.command("INSERT INTO ossie_test.named VALUES (1, (1, 'x'), [(2, 'y')])")
    fields = [{"name": n, "expression": {"sql": n}} for n in ("id", "t", "ts")]
    dataset = {
        "name": "named",
        "source": "ossie_test.named",
        "primary_key": ["id"],
        "fields": fields,
        "metrics": [{"name": "total", "expression": {"sql": "SUM(id)"}}],
    }
    path = tmp_path / "named.yaml"
    path.write_text(json.dumps({"version": "0.3.0.dev0", "name": "named", "datasets": [dataset]}))
    named = Executor(ex.client, load_model(path))
    dimensions = ("named.t", "named.ts")
    full = named.execute(Query(("named.total",), dimensions))
    empty = named.execute(Query(("named.total",), dimensions, ("named.id > 1",)))
    assert full.rows and empty.rows == []
    assert full.types[:2] == ["Tuple(`a` Int32, `b c` String)", f"Array({full.types[0]})"]
    assert (empty.columns, empty.types) == (full.columns, full.types)


def test_an_answer_with_rows_asks_the_server_once(ex, monkeypatch):
    asked = []
    query = ex.client.query

    def spy(sql, *args, **kwargs):
        asked.append(sql)
        return query(sql, *args, **kwargs)

    monkeypatch.setattr(ex.client, "query", spy)
    assert ex.execute(Query(metrics=("revenue",), dimensions=("country.name",))).rows
    assert len(asked) == 1 and not asked[0].startswith("DESCRIBE")
    ex.execute(
        Query(metrics=("revenue",), dimensions=("country.name",), filters=("orders.amount < 0",))
    )
    assert len(asked) == 3
    assert asked[2].startswith(f"DESCRIBE TABLE ({asked[1]}) SETTINGS ")


def test_view_target_unknown_before_clickhouse_26_6():
    class Older(FakeClickHouse):
        def query(self, sql, parameters=None):
            if "target_table" in sql:
                raise RuntimeError("Unknown expression identifier `target_database`")
            return super().query(sql, parameters)

    tables = {
        ("ossie_test", "orders"): view("orders_local"),
        ("ossie_test", "orders_local"): REPLICATED,
    }
    ex = Executor(Older(tables), load_model(FIXTURE))
    assert not ex.catalog["orders"].dedup and ex.undecided == {"orders"}


def test_dedup_final_forces_final(tmp_path):
    # For a source whose stored rows this user cannot see.
    p = tmp_path / "forced.yaml"
    text = FIXTURE.read_text()
    assert "{dedup: none}" in text
    p.write_text(text.replace("{dedup: none}", "{dedup: final}"))
    tables = {("ossie_test", "orders"): distributed("orders_local")}
    ex = Executor(FakeClickHouse(tables), load_model(p))
    assert ex.catalog["orders_raw"].dedup and not ex.catalog["orders"].dedup


def test_dedup_with_final(ex):
    r = ex.execute(Query(metrics=("revenue",)))
    assert "FROM ossie_test.orders AS orders FINAL" in r.sql
    assert r.rows == [(65.0,)]  # 15 + 20 + 30, not 10 + 15 + 20 + 30
    raw = ex.execute(Query(metrics=("raw_revenue",)))
    assert "FINAL" not in raw.sql and raw.rows == [(75.0,)]


VIEW = "MATERIALIZED VIEW ossie_test.wrapped TO ossie_test.{} AS SELECT * FROM ossie_test.feed"
MERGE = "TABLE ossie_test.wrapped AS ossie_test.orders ENGINE = Merge({}, '^{}$')"


@pytest.mark.parametrize(
    "wrapped, revenue",
    [
        (VIEW.format("orders"), 65.0),
        (MERGE.format("ossie_test", "orders"), 65.0),
        (MERGE.format("REGEXP('^ossie_t')", "orders"), 65.0),
        # FINAL over a plain MergeTree would be an error on the view.
        (VIEW.format("plain"), 75.0),
        (MERGE.format("ossie_test", "plain"), 75.0),
    ],
)
def test_final_through_a_view_or_merge_table(ex, tmp_path, wrapped, revenue):
    ex.client.command("DROP TABLE IF EXISTS ossie_test.wrapped")
    ex.client.command(
        "CREATE TABLE IF NOT EXISTS ossie_test.feed AS ossie_test.orders ENGINE = Null"
    )
    ex.client.command(
        "CREATE TABLE IF NOT EXISTS ossie_test.plain ENGINE = MergeTree ORDER BY order_id"
        " AS SELECT * FROM ossie_test.orders"  # every version: 75
    )
    ex.client.command(f"CREATE {wrapped}")
    r = _with_sources(ex, tmp_path, orders="ossie_test.wrapped").execute(
        Query(metrics=("revenue",))
    )
    assert r.rows == [(revenue,)] and ("FINAL" in r.sql) is (revenue == 65.0)


def test_dictionary_read_with_dictget(ex):
    r = ex.execute(Query(metrics=("revenue",), dimensions=("country.name",)))
    assert "dictGetOrNull('ossie_test.country', 'name', orders.country_code)" in r.sql
    assert "JOIN" not in r.sql
    assert set(r.rows) == {(None, 30.0), ("France", 20.0), ("Germany", 15.0)}


def test_dictionary_key_column_is_the_join_key(ex):
    # dictGet* cannot read the key; unknown keys are NULL as with a LEFT JOIN.
    r = ex.execute(Query(metrics=("revenue",), dimensions=("country.code",)))
    assert "dictGetOrNull('ossie_test.country', 'code'" not in r.sql
    assert set(r.rows) == {(None, 30.0), ("FR", 20.0), ("DE", 15.0)}


def _with_sources(ex, tmp_path, **sources):
    """Executor over the fixture with datasets' sources replaced."""
    text = FIXTURE.read_text()
    for old, new in sources.items():
        text = text.replace(f"source: ossie_test.{old}\n", f"source: '{new}'\n")
    p = tmp_path / "quoted.yaml"
    p.write_text(text)
    return Executor(ex.client, load_model(p))


def test_quoted_source(ex, tmp_path):
    # dbt-clickhouse writes every source quoted.
    q = _with_sources(ex, tmp_path, orders="`ossie_test`.`orders`", country='"ossie_test".country')
    r = q.execute(Query(metrics=("revenue",), dimensions=("country.name",)))
    assert 'FROM "ossie_test"."orders" AS orders FINAL' in r.sql
    assert "dictGetOrNull('ossie_test.country', 'name'" in r.sql
    assert set(r.rows) == {(None, 30.0), ("France", 20.0), ("Germany", 15.0)}


@pytest.mark.parametrize("name", ["country names", "country.v2"])
def test_dictionary_with_special_name(ex, tmp_path, name):
    # dictGet* takes the name unquoted and cannot address one with a dot: join it. The
    # planner does not know its key then, so it reads the table once for each distinct value.
    q = _with_sources(ex, tmp_path, country=f"ossie_test.`{name}`")
    r = q.execute(Query(metrics=("revenue",), dimensions=("country.name",)))
    if "." in name:
        assert f'FROM ossie_test."{name}" AS country' in r.sql and "dictGet" not in r.sql
    else:
        assert f"dictGetOrNull('ossie_test.{name}', 'name'" in r.sql
    assert set(r.rows) == {(None, 30.0), ("France", 20.0), ("Germany", 15.0)}


def test_dictionary_keyed_by_fields_named_unlike_their_columns(ex, tmp_path):
    # Keys and relationships name fields (spec, "Name Resolution"); dictGet* takes
    # the column the field reads, and the key field still reads as the join key.
    text = FIXTURE.read_text().replace("- name: country_code\n", "- name: country\n")
    text = text.replace("- name: code\n", "- name: iso\n").replace(
        "primary_key: [code]", "primary_key: [iso]"
    )
    text = text.replace("from_columns: [country_code]", "from_columns: [country]")
    p = tmp_path / "renamed.yaml"
    p.write_text(text.replace("to_columns: [code]", "to_columns: [iso]"))
    q = Executor(ex.client, load_model(p))
    r = q.execute(Query(metrics=("revenue",), dimensions=("country.name",)))
    assert "dictGetOrNull('ossie_test.country', 'name', orders.country_code)" in r.sql
    assert set(r.rows) == {(None, 30.0), ("France", 20.0), ("Germany", 15.0)}
    r = q.execute(Query(metrics=("revenue",), dimensions=("country.iso",)))
    assert set(r.rows) == {(None, 30.0), ("FR", 20.0), ("DE", 15.0)}


def test_dictionary_joined_on_superset_of_its_key(ex, tmp_path):
    # The extra column narrows the match: no order's code equals a country name,
    # so every row is unmatched. dictGet by the key alone would find DE and FR.
    p = tmp_path / "superset.yaml"
    text = FIXTURE.read_text().replace(
        "from_columns: [country_code]", "from_columns: [country_code, country_code]"
    )
    p.write_text(text.replace("to_columns: [code]", "to_columns: [code, name]"))
    r = Executor(ex.client, load_model(p)).execute(
        Query(metrics=("revenue",), dimensions=("country.name",))
    )
    assert "LEFT JOIN ossie_test.country AS country" in r.sql and "dictGet" not in r.sql
    assert r.rows == [(None, 65.0)]


def test_inlined_expressions_keep_their_precedence(ex, tmp_path):
    # A field or metric named inside an operator is inlined as one operand.
    p = tmp_path / "inline.yaml"
    text = FIXTURE.read_text().replace(
        "      - name: country_code\n",
        "      - name: net\n"
        "        expression:\n"
        "          nonportable_dialects: [{dialect: ANSI_SQL, expression: amount - 5}]\n"
        "      - name: country_code\n",
        1,
    )
    text += (
        "  - name: avg_order\n"
        "    expression: {nonportable_dialects: [{dialect: ANSI_SQL, "
        "expression: SUM(orders.amount) / COUNT(orders.order_id)}]}\n"
    )
    p.write_text(text)
    e = Executor(ex.client, load_model(p))
    # Amounts 15, 20, 30: (amount - 5) * 2 > 25 keeps 20 and 30, not amount - 5 * 2.
    assert e.execute(Query(metrics=("revenue",), filters=("orders.net * 2 > 25",))).rows == [
        (50.0,)
    ]
    # 100 / (65 / 3) is 4.6, not 100 / 65 / 3.
    r = e.execute(Query(metrics=("revenue",), filters=("100 / avg_order > 4",)))
    assert r.rows == [(65.0,)]


def test_nan_and_inf_become_none(ex):
    r = ex.execute(Query(metrics=("spread",), dimensions=("orders.order_id",), limit=1))
    assert r.rows[0][1] is None
    assert ex.execute(Query(metrics=("zero_ratio",))).rows == [(None,)]


def test_aggregate_over_no_rows_is_null(ex):
    """SQL's SUM over no rows is NULL; ClickHouse's is 0 unless told otherwise."""
    q = Query(metrics=("revenue",), filters=("orders.amount > 1000",))
    assert ex.execute(q).rows == [(None,)]


@pytest.mark.parametrize(
    "source, problem",
    [
        ("ossie_test.`o'brien x`", "not found in ClickHouse"),
        ("ossie_test.o'brien\\x", "cannot map source"),
        ("numbers(10)", "query sources are not supported yet: 'numbers(10)'"),
    ],
)
def test_odd_sources_do_not_break_introspection(ex, tmp_path, source, problem):
    p = tmp_path / "odd.yaml"
    text = FIXTURE.read_text().replace("source: ossie_test.country\n", f"source: {source}\n")
    p.write_text(text)
    odd = Executor(ex.client, load_model(p))
    assert any(problem in x for x in odd.check())
    assert odd.execute(Query(metrics=("revenue",))).rows == [(65.0,)]


def test_check_reports_database_level_problems(ex, tmp_path):
    assert ex.check() == []
    text = FIXTURE.read_text().replace("expression: amount}", "expression: amnt}", 1)
    text = text.replace("source: ossie_test.country", "source: ossie_test.countries")
    p = tmp_path / "bad.yaml"
    p.write_text(text)
    problems = Executor(ex.client, load_model(p)).check()
    assert any("column 'amnt' (field 'amount') not in ossie_test.orders" in x for x in problems)
    assert any("source 'ossie_test.countries' not found" in x for x in problems)
    assert main(["validate", str(p), "--url", server_url()]) == 1


def test_bare_source_reads_the_url_database(ex, tmp_path, capsys):
    p = tmp_path / "bare.yaml"
    p.write_text(FIXTURE.read_text().replace("source: ossie_test.", "source: "))
    url = server_url("ossie_test")
    assert main(["validate", str(p), "--url", url]) == 0
    assert capsys.readouterr().out.endswith(f" against {ex.client.url} (database ossie_test)\n")
    assert main(["query", str(p), "-m", "revenue", "-d", "country.name", "--url", url]) == 0
    assert "Germany\t15.0" in capsys.readouterr().out  # deduplicated, dictionary found
    # A database without the tables: the refusal names it.
    ex.client.command("CREATE DATABASE IF NOT EXISTS ossie_empty")
    try:
        assert main(["query", str(p), "-m", "revenue", "--url", server_url("ossie_empty")]) == 1
    finally:
        ex.client.command("DROP DATABASE ossie_empty")
    assert "(database ossie_empty); check" in capsys.readouterr().err


def test_backslash_in_a_column_name(ex, tmp_path):
    # ClickHouse reads `\` in a quoted name as an escape: emitted as written,
    # "a\x41" would read column aA.
    ex.client.command(r"CREATE TABLE ossie_test.esc (aA Float64, `a\\x41` Float64) ENGINE = Memory")
    ex.client.command("INSERT INTO ossie_test.esc VALUES (1, 2)")
    p = tmp_path / "esc.yaml"
    p.write_text(
        'version: "0.3.0.dev0"\nname: esc\ndatasets:\n'
        "  - name: esc\n    source: ossie_test.esc\n    fields:\n"
        "      - name: v\n"
        "        expression:\n"
        "          nonportable_dialects: [{dialect: ANSI_SQL, expression: '\"a\\x41\"'}]\n"
        "metrics:\n"
        "  - name: total\n"
        "    expression: {nonportable_dialects: [{dialect: ANSI_SQL, expression: SUM(esc.v)}]}\n"
    )
    r = Executor(ex.client, load_model(p)).execute(Query(metrics=("total",)))
    assert r.rows == [(2.0,)]
    assert 'SUM(esc."a\\\\x41")' in r.sql


def _object_sources(text: str, **sources) -> str:
    """The fixture with a dataset's source as an object, `kind: table` and its parts."""
    for old, parts in sources.items():
        block = "source:\n      kind: table\n      identifier: " + json.dumps(parts)
        text = text.replace(f"source: ossie_test.{old}\n", block + "\n")
    return text


def test_a_source_as_an_object_reads_the_table(ex, tmp_path):
    """The object form of `source`, `kind: table` and its parts (apache/ossie 225f0d1), reads
    what the string form reads: database and table, quoted as one identifier each."""
    text = _object_sources(
        FIXTURE.read_text(), orders=["ossie_test", "orders"], country=["ossie_test", "country"]
    )
    p = tmp_path / "object.yaml"
    p.write_text(text)
    r = Executor(ex.client, load_model(p)).execute(
        Query(metrics=("revenue",), dimensions=("country.name",))
    )
    assert 'FROM "ossie_test"."orders" AS orders FINAL' in r.sql
    assert "dictGetOrNull('ossie_test.country', 'name'" in r.sql
    assert set(r.rows) == {(None, 30.0), ("France", 20.0), ("Germany", 15.0)}


def test_each_part_of_an_object_source_is_one_identifier(ex, tmp_path):
    """A dot inside a part is part of the name, not a separator: `a.b` is a table of that
    name, quoted as one identifier, where the string form would split it."""
    ex.client.command("DROP TABLE IF EXISTS ossie_test.`orders.v2`")
    ex.client.command(
        "CREATE TABLE ossie_test.`orders.v2` ENGINE = MergeTree ORDER BY order_id"
        " AS SELECT * FROM ossie_test.orders FINAL"
    )
    try:
        text = _object_sources(FIXTURE.read_text(), orders=["ossie_test", "orders.v2"])
        p = tmp_path / "dot.yaml"
        p.write_text(text)
        r = Executor(ex.client, load_model(p)).execute(Query(metrics=("revenue",)))
        assert 'FROM "ossie_test"."orders.v2" AS orders' in r.sql
        assert r.rows == [(65.0,)]
    finally:
        ex.client.command("DROP TABLE IF EXISTS ossie_test.`orders.v2`")


def test_a_source_of_three_parts_is_not_read_with_one_dropped(ex, tmp_path):
    """Both forms: ClickHouse has a database and a table, and no schema between them. The
    dataset is not readable and `check` says why; it is never read as `db.table`."""
    string = FIXTURE.read_text().replace(
        "source: ossie_test.country\n", "source: ossie_test.public.country\n"
    )
    objects = _object_sources(FIXTURE.read_text(), country=["ossie_test", "public", "country"])
    for name, text in (("string", string), ("object", objects)):
        p = tmp_path / f"{name}.yaml"
        p.write_text(text)
        e = Executor(ex.client, load_model(p))
        problems = e.check()
        assert any(
            "dataset 'country': ClickHouse has only a database and a table, 3 parts given in "
            "source 'ossie_test.public.country': if the first part is the database and the last "
            "the table, write 'ossie_test.country'" in x
            for x in problems
        ), (name, problems)
        assert "country" not in {d.name for d in e.model.datasets}, name


def test_a_model_of_sources_with_a_schema_says_to_drop_it(ex):
    """The TPC-DS example of Ossie as it is, `tpcds.public.store_sales`: no dataset is
    readable, and the error says why, not only that the connection may be wrong."""
    with pytest.raises(PlanError) as e:
        Executor(ex.client, load_model(EXACT_TPCDS))
    assert "none of the model's datasets is readable" in str(e.value)
    # every such dataset, not the first
    for name in ("store_sales", "date_dim", "customer", "item", "store"):
        assert f"dataset {name!r}: ClickHouse has only a database and a table" in str(e.value)


def test_query_sources_are_not_introspected(ex, tmp_path):
    p = tmp_path / "query.yaml"
    p.write_text(re.sub(r"source: ossie_test\.\w+", "source: SELECT 1", FIXTURE.read_text()))
    with pytest.raises(PlanError, match="none of the model's datasets is readable"):
        Executor(ex.client, load_model(p))


def test_cli_query(ex, capsys):
    assert (
        main(
            [
                "query",
                str(FIXTURE),
                "-m",
                "revenue",
                "-d",
                "country.name",
                "--url",
                server_url(),
                "--json",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert '"revenue": 15.0' in out and '"name": null' in out
    assert main(["query", str(FIXTURE), "-m", "revenue", "--url", server_url()]) == 0
    assert capsys.readouterr().out == "revenue\n65.0\n"
    assert main(["sql", str(FIXTURE), "-m", "revenue", "--url", server_url()]) == 0
    assert "FINAL" in capsys.readouterr().out


@pytest.mark.parametrize("name", sorted(_CLICKHOUSE_REPEAT_SAFE | _CLICKHOUSE_REPEAT_SAFE_ANY_CASE))
def test_listed_clickhouse_aggregates_ignore_repeated_rows(clickhouse, name):
    """The planner's list, checked on the server: the same value over rows
    repeated up to five times as over the rows once."""
    args = "x, x % 7" if name.lower() in ("argmin", "argmax", "min_by", "max_by") else "x"
    agg = f"arraySort({name}({args}))" if name == "groupUniqArray" else f"{name}({args})"
    x = "5" if name == "singleValueOrNull" else "number % 13"
    once = f"SELECT {agg} FROM (SELECT {x} AS x FROM numbers(100))"
    repeated = (
        f"SELECT {agg} FROM (SELECT {x} AS x FROM numbers(100) "
        "ARRAY JOIN range(1 + number % 5) AS r)"
    )
    sql = f"SELECT toString(({once})) = toString(({repeated})), toString(({once}))"
    same, value = clickhouse.query(sql).result_rows[0]
    assert same and value not in ("", "\\N")


def test_server_functions_match_as_clickhouse_does():
    rows = [("toString", 0, 0), ("DAYOFWEEK", 1, 0), ("sum", 1, 1), ("uniqExact", 0, 1)]
    fns = ServerFunctions(rows, ["If", "OrNull", "Array"])
    found = ["toString", "DAYOFWEEK", "dayofweek", "DayOfWeek", "sum", "SUM", "sumIf"]
    found += ["sumIfOrNull", "SUMIf", "uniqExact", "uniqExactArray"]
    assert all(fns.has(n) for n in found)
    missing = ["tostring", "SUMIF", "sumif", "uniqexact", "If", "DAY_OF_WEEK", "toStringIf"]
    assert not any(fns.has(n) for n in missing)
    assert fns.problem(parse("SUM(x) + sumIf(y, z) + DAYOFWEEK(d)")) is None
    problem = fns.problem(parse("DAYOFWEEK(d) + NO_SUCH(x) + DAY_OF_WEEK(d)"))
    assert problem.startswith(
        "calls DAY_OF_WEEK(), a function this ClickHouse server does not have"
    )
    assert "did you mean: DAYOFWEEK" in problem


def test_functions_outside_the_spec_run_as_written_or_are_hidden(ex, tmp_path, capsys):
    # ClickHouse's own DAYOFWEEK, an aggregate with a combinator, and two the
    # server lacks: a misspelling and a combinator in the wrong case.
    text = FIXTURE.read_text().replace(
        "      - name: country_code\n",
        "      - name: weekday\n        expression: {nonportable_dialects: [{dialect: ANSI_SQL, "
        "expression: DAYOFWEEK(toDate('2024-03-15'))}]}\n"
        "      - name: label\n        expression: {nonportable_dialects: [{dialect: ANSI_SQL, "
        "expression: NO_SUCH_FUNCTION(order_id)}]}\n"
        "      - name: country_code\n",
        1,
    )
    text = text.replace(
        "metrics:\n",
        "metrics:\n  - name: big\n    expression: {nonportable_dialects: [{dialect: ANSI_SQL, "
        'expression: "sumIf(orders.amount, orders.amount > 15)"}]}\n'
        "  - name: big_upper\n    expression: {nonportable_dialects: [{dialect: ANSI_SQL, "
        'expression: "SUMIF(orders.amount, orders.amount > 15)"}]}\n',
        1,
    )
    p = tmp_path / "passthrough.yaml"
    p.write_text(text)
    other = Executor(ex.client, load_model(p))
    # as written: 2024-03-15 is a Friday, ISO 5; amounts above 15 are 20 and 30
    assert other.execute(Query(("big",), ("orders.weekday",))).rows == [(5, 50.0)]
    # the server says sumIf aggregates, so a filter on it goes to HAVING
    assert other.catalog.aggregate("sumIf") and not other.catalog.aggregate("toString")
    assert other.execute(Query(("big",), ("orders.weekday",), ("big > 40",))).rows == [(5, 50.0)]
    assert other.execute(Query(("big",), ("orders.weekday",), ("big > 60",))).rows == []
    assert other.check() == []
    # the others are hidden like untranslatable ones
    with pytest.raises(PlanError, match="unknown field"):
        other.planner.sql(Query(("revenue",), ("orders.label",)))
    with pytest.raises(PlanError, match="unknown metric"):
        other.planner.sql(Query(("big_upper",)))
    # only a server can tell: validate reports them with --url, and nothing without
    assert main(["validate", str(p)]) == 0
    assert main(["validate", str(p), "--url", server_url()]) == 1
    err = capsys.readouterr().err
    assert (
        "field orders.label: calls NO_SUCH_FUNCTION(), a function this ClickHouse server "
        "does not have" in err
    )
    assert "metric 'big_upper': calls SUMIF(), a function this ClickHouse server" in err
    assert "weekday" not in err and "'big'" not in err


def test_a_server_without_a_function_list_is_reported(ex, monkeypatch):
    """Without system.functions nothing checks functions outside the spec, and
    only SQLGlot's list types their aggregates: validate says so instead of passing."""
    monkeypatch.setattr(Executor, "_server_functions", lambda self: None)
    other = Executor(ex.client, load_model(FIXTURE))
    assert other.catalog.aggregate is None
    assert other.check() == [
        "system.functions cannot be read: functions outside the spec are not checked, "
        "and an aggregate among them that SQLGlot's list of ClickHouse aggregates lacks "
        "(medianExact, a user-defined one) is planned as a plain function, so nothing "
        "refuses it over joined rows that repeat"
    ]


def test_untranslatable_expressions_are_hidden_and_reported(ex, tmp_path, capsys):
    # Snowflake's four-argument REGEXP_COUNT is outside the spec signature.
    bad = "REGEXP_COUNT(country_code, 'e', 1, 'i')"
    text = FIXTURE.read_text().replace(
        "      - name: country_code\n",
        f"      - name: e_count\n        expression: {{nonportable_dialects: [{{dialect: ANSI_SQL, "
        f'expression: "{bad}"}}]}}\n      - name: country_code\n',
        1,
    )
    text = text.replace(
        "metrics:\n",
        "metrics:\n  - name: e_total\n    expression: {nonportable_dialects: [{dialect: ANSI_SQL, "
        "expression: SUM(orders.e_count)}]}\n  - name: bad_total\n    expression: "
        f'{{nonportable_dialects: [{{dialect: ANSI_SQL, expression: "SUM({bad})"}}]}}\n',
        1,
    )
    p = tmp_path / "untranslatable.yaml"
    p.write_text(text)
    other = Executor(ex.client, load_model(p))
    # the rest of the model still answers
    assert other.execute(Query(("revenue",))).rows == [(65.0,)]
    assert other.check() == []
    # the field, a metric over it and the bad metric are gone, like hidden objects
    with pytest.raises(PlanError, match="unknown field"):
        other.planner.sql(Query(("revenue",), ("orders.e_count",)))
    for name in ("e_total", "bad_total"):
        with pytest.raises(PlanError, match="unknown metric"):
            other.planner.sql(Query((name,)))
    # validate names each one, with or without a server
    for args in (["validate", str(p)], ["validate", str(p), "--url", server_url()]):
        assert main(args) == 1
        err = capsys.readouterr().err
        assert "field orders.e_count: cannot parse" in err
        assert "metric 'bad_total': cannot parse" in err
        assert err.count("expected REGEXP_COUNT(str, pattern), got 4") == 2


def test_a_key_field_that_does_not_translate_hides_its_relationship(ex, tmp_path, capsys):
    p = tmp_path / "bad_key.yaml"
    bad = '"IFF(country_code, 1)"'  # IFF takes three arguments
    p.write_text(
        FIXTURE.read_text().replace("expression: country_code}", f"expression: {bad}}}", 1)
    )
    other = Executor(ex.client, load_model(p))
    assert other.execute(Query(("revenue",))).rows == [(65.0,)]
    with pytest.raises(PlanError, match="unknown field 'orders.country_code'"):
        other.planner.sql(Query(("revenue",), ("orders.country_code",)))
    with pytest.raises(PlanError, match="not joined"):
        other.planner.sql(Query(("revenue",), ("country.name",)))
    assert main(["validate", str(p), "--url", server_url()]) == 1
    assert "field orders.country_code: cannot parse" in capsys.readouterr().err


def test_check_reports_a_time_zone_the_server_lacks(tmp_path):
    """Python's zone database and the server's are kept apart; the server's word wins."""

    class Older(FakeClickHouse):
        def query(self, sql, parameters=None):
            if "system.time_zones" in sql:
                self.asked = parameters["zone"]
                return SimpleNamespace(result_rows=[(0,)])
            return super().query(sql, parameters)

    p = tmp_path / "zone.yaml"
    entry = (
        "nonportable_extensions:\n  - vendor_name: CLICKHOUSE\n"
        "    data: {time_zone: Asia/Makassar}\n"
    )
    p.write_text(FIXTURE.read_text().replace("datasets:\n", entry + "datasets:\n", 1))
    client = Older(
        {
            ("ossie_test", "orders"): ("MergeTree", "", ("", ""), {"order_id", "amount"}),
            ("ossie_test", "country"): ("Memory", "", ("", ""), {"code", "name"}),
        }
    )
    problems = Executor(client, load_model(p)).check()
    assert client.asked == "Asia/Makassar"
    assert "model: time zone 'Asia/Makassar' is not in system.time_zones" in problems
    # The zone in effect: one given at load time replaces the model's (#54).
    problems = Executor(client, load_model(p, time_zone="Europe/Berlin")).check()
    assert client.asked == "Europe/Berlin"
    assert "model: time zone 'Europe/Berlin' is not in system.time_zones" in problems


def test_clock_is_current_date_and_time_in_the_model_zone(tpcds):
    """What list_model shows as today is what CURRENT_DATE is (#56)."""
    from tests.test_model import FIXTURE as TPCDS

    ex = Executor(tpcds, load_model(TPCDS, time_zone="Pacific/Kiritimati"))
    today = "SELECT toString(toDate(now('Pacific/Kiritimati')))"
    before = tpcds.query(today).result_rows[0][0]
    clock = ex.clock()
    after = tpcds.query(today).result_rows[0][0]
    assert clock["today"] in {before, after}
    # Shown as times in results are, with the offset; the date is the same instant's.
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\+14:00", clock["now"])
    assert clock["now"].startswith(clock["today"])


@pytest.mark.parametrize(
    "url, interface",
    [
        ("https://u:pw@h:9443/db", "https"),
        ("https://h", "https"),  # port 8443
        ("http://h:8443", "http"),
        ("http://h", "http"),
    ],
)
def test_connect_takes_tls_from_the_scheme(monkeypatch, url, interface):
    """clickhouse-connect reads TLS from the port, so the scheme goes as `interface` (#60)."""
    asked = {}
    monkeypatch.setattr(executor.clickhouse_connect, "get_client", lambda **kw: asked.update(kw))
    executor.connect(url)
    assert asked["dsn"] == url and asked["interface"] == interface


@pytest.mark.parametrize(
    "url",
    [
        "ftp://h",
        "h:8123",
        "localhost:8123",
        "clickhouse://u:pw@h:9000",
        "user:pw@h:8123",
        # No host: clickhouse-connect would connect to localhost.
        "https:/h:9443",
        "https://",
        "http://u:pw@:8123",
    ],
)
def test_connect_refuses_other_schemes_and_no_host(monkeypatch, url):
    monkeypatch.setattr(executor.clickhouse_connect, "get_client", lambda **kw: pytest.fail())
    with pytest.raises(ValueError, match="http://host or https://host") as e:
        executor.connect(url)
    assert "pw" not in str(e.value) and "user" not in str(e.value)
    assert "localhost" not in str(e.value)


def test_https_to_a_plain_server_fails(clickhouse):
    """https on a port other than 443 or 8443 used to connect in the clear (#60)."""
    if not clickhouse.url.startswith("http://"):
        pytest.skip("the test server is not plain HTTP")
    with pytest.raises(OperationalError):
        executor.connect("https://" + clickhouse.url.removeprefix("http://"))


# --- connecting (#62) --------------------------------------------------------------

FIXTURE_MODEL = TWO_PART


def _connect_error(capsys, url: str) -> str:
    assert main(["validate", str(FIXTURE_MODEL), "--url", url]) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1, err  # one line: no retry trace or server advice
    assert "query_id" not in err and "attempt" not in err
    return err


def test_refused_connection_is_one_line(capsys):
    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    err = _connect_error(capsys, f"http://u:secret@127.0.0.1:{port}/db")
    assert err == (
        f"error: cannot connect to ClickHouse at http://127.0.0.1:{port}: connection refused; "
        "check the URL (--url or $OSSIE_CLICKHOUSE_URL) and that the server is running\n"
    )


def test_unknown_user_is_named(clickhouse, capsys):
    url = server_url(user="ossie_no_such_user:secret")
    err = _connect_error(capsys, url)
    host = urlsplit(url).netloc.rpartition("@")[2]
    assert err == (
        f"error: ClickHouse at {urlsplit(url).scheme}://{host} refused user ossie_no_such_user: "
        "authentication failed; check the user and password in the URL\n"
    )


def test_unknown_database_is_named(clickhouse, capsys):
    err = _connect_error(capsys, server_url("ossie_no_such_db"))
    assert "has no database ossie_no_such_db; check the database in the URL's path" in err


def test_window_desc_ranks_a_null_key_first_and_results_keep_nulls_last(tpcds):
    """Sales without a date form a group whose d_year is NULL.

    Spec, "Window ORDER BY NULL Placement": a window's ORDER BY without NULLS FIRST |
    LAST puts NULL first for DESC and last for ASC. The rows of a query keep NULLs last
    both ways, which the MCP query tool promises."""
    from tests.test_model import FIXTURE as TPCDS

    data = load_model(TPCDS).model_dump(by_alias=True)
    for name, text in {
        "year_rank_desc": "RANK() OVER (ORDER BY date_dim.d_year DESC)",
        "year_rank_asc": "RANK() OVER (ORDER BY date_dim.d_year)",
        "year_rank_desc_last": "RANK() OVER (ORDER BY date_dim.d_year DESC NULLS LAST)",
    }.items():
        data["metrics"].append({"name": name, "expression": {"sql": text}})
    ex = Executor(tpcds, OssieSemanticModel.model_validate(data))

    q = Query(
        metrics=("total_sales", "year_rank_desc", "year_rank_asc", "year_rank_desc_last"),
        dimensions=("date_dim.d_year",),
        order_by=("d_year asc",),
    )
    rows = ex.execute(q).rows
    years = [r[0] for r in rows]
    assert years[-1] is None and None not in years[:-1]
    by_year = {r[0]: r[2:] for r in rows}
    n = len(rows)
    # (descending, ascending, descending with NULLS LAST) ranks of the NULL key and of
    # the greatest and the least year
    assert by_year[None] == (1, n, n)
    assert by_year[max(y for y in years if y)] == (2, n - 1, 1)
    assert by_year[min(y for y in years if y)] == (n, 1, n - 1)

    # the same rows, ordered descending: NULL still last
    q = Query(metrics=("total_sales",), dimensions=("date_dim.d_year",), order_by=("d_year desc",))
    years = [r[0] for r in ex.execute(q).rows]
    assert years[-1] is None and years[0] == max(y for y in years if y)


def test_a_field_that_aggregates_is_hidden_and_reported(ex, tmp_path, capsys):
    """A field's expression is scalar (spec, "Fields"; apache/ossie#792): a filter on
    SUM(amount) was a condition on groups, and gave another number
    (docs/decisions/field-aggregates.md). A window in a field is the spec's."""
    fields = {
        "total": "SUM(amount)",
        "big": "sumIf(amount, amount > 15)",  # an aggregate only the server names
        "share": "amount / SUM(amount) OVER ()",
    }
    text = FIXTURE.read_text().replace(
        "      - name: country_code\n",
        "".join(
            f"      - name: {name}\n        expression:\n"
            f"          nonportable_dialects: [{{dialect: ANSI_SQL, "
            f'expression: "{expr}"}}]\n'
            for name, expr in fields.items()
        )
        + "      - name: country_code\n",
        1,
    )
    p = tmp_path / "field_aggregates.yaml"
    p.write_text(text)
    other = Executor(ex.client, load_model(p))
    assert other.execute(Query(("revenue",))).rows == [(65.0,)]
    for name in ("total", "big"):
        with pytest.raises(PlanError, match=f"unknown field 'orders.{name}'"):
            other.planner.sql(
                Query(("revenue",), ("orders.country_code",), (f"orders.{name} > 15",))
            )
    with pytest.raises(PlanError, match="field orders.share is a window function"):
        other.planner.sql(Query(("revenue",), ("orders.share",)))
    # without a server only the spec's aggregate is known; the window stays valid
    for args, hidden in (
        (["validate", str(p)], ["total"]),
        (["validate", str(p), "--url", server_url()], ["total", "big"]),
    ):
        assert main(args) == 1
        err = capsys.readouterr().err
        for name in hidden:
            assert (
                f"field orders.{name}: a field's expression is scalar, without an aggregate "
                f'outside a window (spec, "Fields"); add OVER to make the aggregate a window '
                f"function, or write it as a metric: {fields[name]!r}"
            ) in err
        assert "orders.share" not in err and ("orders.big" in err) == ("big" in hidden)
