"""Row filters on a dataset that reaches the root but that the root does not
reach, against ClickHouse, compared with DuckDB.

Orders, order lines and items are filtered for a count of customers; logins for
a count of accounts, joined on a key of two columns. Expected rows come from
DuckDB running EXISTS: a customer counts once when at least one of its orders
passes every filter on orders, and not at all without one
(docs/decisions/semi-joins.md). orders is a ReplacingMergeTree with an order
updated after it was paid, so a subquery read without FINAL counts it.

Order lines are counted by tags of their item, and of their order's customer,
which reach a dataset that lines reach too (#69): a line counts once when the
dataset it reaches has a tag row that passes every filter on tags. Orders and
customers are counted by the tags of their lines' items through a filter on
lines, which names the fact between them: one line passes every filter on
lines and has an item with a tag that passes every filter on tags."""

import copy
import re
from dataclasses import replace
from pathlib import Path

import pytest

from dactopus_ossie_clickhouse import load_model
from dactopus_ossie_clickhouse._vendor.ossie import OssieSemanticModel
from dactopus_ossie_clickhouse.executor import Executor
from dactopus_ossie_clickhouse.planner import Catalog, PlanError, Planner, Query, TableInfo

FIXTURE = Path(__file__).parent / "fixtures" / "semi_join.yaml"
MODEL = load_model(FIXTURE)
ROWS = {
    # dee has no orders; nobody has a NULL id, which only order 13 could match.
    "customers": "(1, 'ann', 'EAST'), (2, 'bob', 'EAST'), (3, 'cid', 'WEST'), "
    "(4, 'dee', 'NORTH'), (NULL, 'nobody', 'NOWHERE')",
    # ann has two paid orders; cid has a paid one of 0 and an open one of 8, so two
    # filters passed by different orders must not count cid. Order 15 is an orphan.
    "orders": "(10, 1, 'paid', 5, 1), (11, 1, 'paid', 7, 1), (12, 2, 'paid', 3, 1), "
    "(13, NULL, 'paid', 9, 1), (14, 3, 'paid', 0, 1), (15, 99, 'paid', 4, 1), "
    "(16, 3, 'open', 8, 1)",
    # Line 103 is on an order that does not exist, line 104 on none. Line 105 is
    # on an item that does not exist, line 106 on the order of a missing customer.
    # Order 14 has a line of 3 of an untagged item and one of 1 of a kids item.
    "lines": "(100, 10, 1000, 2), (101, 12, 1001, 1), (102, 16, 1000, 5), "
    "(103, 77, 1000, 1), (104, NULL, 1000, 1), (105, 11, 1002, 3), (106, 15, 1001, 1), "
    "(107, 14, 1003, 3), (108, 14, 1001, 1)",
    "items": "(1000, 'toys'), (1001, 'books'), (1003, 'games')",
    # Item 1000 has two tags; item 1002, which does not exist, has one, and so has
    # customer 99. A NULL key tags nothing.
    "item_tags": "(1000, 'sale'), (1000, 'kids'), (1001, 'kids'), (1002, 'sale'), (NULL, 'sale')",
    "customer_tags": "(1, 'vip'), (2, 'vip'), (3, 'new'), (99, 'vip'), (NULL, 'vip')",
    "accounts": "(1, 1, 'a'), (1, 2, 'b'), (2, 1, 'c'), (1, NULL, 'z')",
    # Login 4 has a NULL in one column of the key: it references no account.
    "logins": "(1, 1, 1, 'd1'), (2, 1, 1, 'd1'), (3, 2, 1, 'd2'), (4, 1, NULL, 'd1'), "
    "(5, 3, 3, 'd1')",
}
# Inserted after ROWS into ClickHouse, replacing order 12 (bob's) with an open
# one; DuckDB gets only the latest version.
UPDATE = "(12, 2, 'open', 3, 2)"
NULLABLE_INT = ("Nullable(Int32)", "INTEGER")
COLUMNS = {
    "customers": (
        ("id", NULLABLE_INT),
        ("name", ("String", "VARCHAR")),
        ("region", ("String", "VARCHAR")),
    ),
    "orders": (
        ("id", ("Int32", "INTEGER")),
        ("customer_id", NULLABLE_INT),
        ("status", ("String", "VARCHAR")),
        ("total", ("Int32", "INTEGER")),
        ("version", ("UInt32", "INTEGER")),
    ),
    "lines": (
        ("id", ("Int32", "INTEGER")),
        ("order_id", NULLABLE_INT),
        ("item_id", ("Int32", "INTEGER")),
        ("qty", ("Int32", "INTEGER")),
    ),
    "items": (("id", ("Int32", "INTEGER")), ("category", ("String", "VARCHAR"))),
    "item_tags": (("item_id", NULLABLE_INT), ("tag", ("String", "VARCHAR"))),
    "customer_tags": (("customer_id", NULLABLE_INT), ("tag", ("String", "VARCHAR"))),
    "accounts": (
        ("tenant", ("Int32", "INTEGER")),
        ("account", NULLABLE_INT),
        ("plan", ("String", "VARCHAR")),
    ),
    "logins": (
        ("id", ("Int32", "INTEGER")),
        ("tenant", ("Int32", "INTEGER")),
        ("account", NULLABLE_INT),
        ("day", ("String", "VARCHAR")),
    ),
}
ENGINES = {
    "customers": "MergeTree ORDER BY tuple()",
    "orders": "ReplacingMergeTree(version) ORDER BY id",
    "accounts": "MergeTree ORDER BY tenant",
    "item_tags": "MergeTree ORDER BY tag",
    "customer_tags": "MergeTree ORDER BY tag",
}


def _customers(where: str) -> str:
    return f"""SELECT c.region, COUNT(c.name) AS customer_count FROM customers c
        WHERE EXISTS (SELECT 1 FROM {where}) GROUP BY c.region"""


ORDERS = "orders o WHERE o.customer_id = c.id AND"
LINES = (
    "lines l LEFT JOIN orders o ON l.order_id = o.id LEFT JOIN items i ON l.item_id = i.id "
    "WHERE o.customer_id = c.id AND"
)


def _lines(where: str, dimension: str = "") -> str:
    joined, group = (
        ("LEFT JOIN items d ON l.item_id = d.id", "GROUP BY d.category") if dimension else ("", "")
    )
    return f"""SELECT {dimension} COUNT(l.id) AS line_count FROM lines l {joined}
        WHERE EXISTS (SELECT 1 FROM {where}) {group}"""


ITEM_TAGS = "items i JOIN item_tags t ON t.item_id = i.id WHERE i.id = l.item_id AND"
CUSTOMER_TAGS = (
    "orders o JOIN customers c ON o.customer_id = c.id "
    "JOIN customer_tags t ON t.customer_id = c.id WHERE o.id = l.order_id AND"
)


def _orders(where: str) -> str:
    return f"SELECT COUNT(o.id) FROM orders o WHERE EXISTS (SELECT 1 FROM {where})"


TAGGED_LINES = "lines l JOIN items i ON l.item_id = i.id JOIN item_tags t ON t.item_id = i.id"
ORDER_LINE_TAGS = f"{TAGGED_LINES} WHERE l.order_id = o.id AND"
CUSTOMER_LINE_TAGS = (
    f"{TAGGED_LINES} JOIN orders o ON l.order_id = o.id WHERE o.customer_id = c.id AND"
)

CASES = [
    # ann's two paid orders count her once; dee, without orders, and nobody, whose
    # NULL id only a NULL customer_id would match, are absent.
    (
        Query(("customer_count",), ("customers.region",), ("orders.status = 'paid'",)),
        _customers(f"{ORDERS} o.status = 'paid'"),
    ),
    # Two filters on orders: one order passes both, as a joined row would.
    (
        Query(
            ("customer_count",),
            ("customers.region",),
            ("orders.status = 'paid'", "orders.total > 4"),
        ),
        _customers(f"{ORDERS} o.status = 'paid' AND o.total > 4"),
    ),
    # NOT stays inside: customers with an order that is not paid.
    (
        Query(("customer_count",), ("customers.region",), ("NOT orders.status = 'paid'",)),
        _customers(f"{ORDERS} NOT o.status = 'paid'"),
    ),
    # Two steps, lines to orders to customers.
    (
        Query(("customer_count",), ("customers.region",), ("lines.qty >= 1",)),
        _customers(f"{LINES} l.qty >= 1"),
    ),
    # A filter on orders next to one on lines: one line and its order pass both.
    (
        Query(
            ("customer_count",),
            ("customers.region",),
            ("lines.qty > 1", "orders.status = 'paid'"),
        ),
        _customers(f"{LINES} l.qty > 1 AND o.status = 'paid'"),
    ),
    # items, which lines reach, in the same subquery as lines.
    (
        Query(
            ("customer_count",),
            ("customers.region",),
            ("lines.qty > 0", "items.category = 'books'"),
        ),
        _customers(f"{LINES} l.qty > 0 AND i.category = 'books'"),
    ),
    # A filter the root joins to stays a plain WHERE next to the semi-join.
    (
        Query(("customer_count",), (), ("orders.status = 'paid'", "customers.region = 'EAST'")),
        "SELECT COUNT(c.name) FROM customers c WHERE c.region = 'EAST' AND EXISTS "
        f"(SELECT 1 FROM {ORDERS} o.status = 'paid')",
    ),
    # Through a dataset both reach (#69): lines whose item has a tag. Item 1000's two
    # tags count its lines once; line 105's item does not exist, though tagged.
    (
        Query(("line_count",), (), ("item_tags.tag = 'sale'",)),
        _lines(f"{ITEM_TAGS} t.tag = 'sale'"),
    ),
    (
        Query(("line_count",), (), ("item_tags.tag IN ('sale', 'kids')",)),
        _lines(f"{ITEM_TAGS} t.tag IN ('sale', 'kids')"),
    ),
    # Two filters on tags: one tag row passes both, so no line counts.
    (
        Query(("line_count",), (), ("item_tags.tag = 'sale'", "item_tags.tag = 'kids'")),
        _lines(f"{ITEM_TAGS} t.tag = 'sale' AND t.tag = 'kids'"),
    ),
    # A dimension of the dataset the tags meet lines at.
    (
        Query(("line_count",), ("items.category",), ("item_tags.tag = 'kids'",)),
        _lines(f"{ITEM_TAGS} t.tag = 'kids'", "d.category,"),
    ),
    # Two steps from the root: lines whose order's customer has a tag. Line 103's
    # order and line 106's customer do not exist.
    (
        Query(("line_count",), (), ("customer_tags.tag = 'vip'",)),
        _lines(f"{CUSTOMER_TAGS} t.tag = 'vip'"),
    ),
    (
        Query(("order_count",), (), ("customer_tags.tag = 'vip'",)),
        "SELECT COUNT(o.id) FROM orders o WHERE EXISTS (SELECT 1 FROM customers c "
        "JOIN customer_tags t ON t.customer_id = c.id WHERE c.id = o.customer_id "
        "AND t.tag = 'vip')",
    ),
    # Tags of the item and of the customer: one semi-join each.
    (
        Query(("line_count",), (), ("item_tags.tag = 'sale'", "customer_tags.tag = 'vip'")),
        f"""SELECT COUNT(l.id) FROM lines l
            WHERE EXISTS (SELECT 1 FROM {ITEM_TAGS} t.tag = 'sale')
            AND EXISTS (SELECT 1 FROM {CUSTOMER_TAGS} t.tag = 'vip')""",
    ),
    # Orders by their lines' item tags, with lines named (#69 item 2). Line 105's
    # item does not exist, though tagged, so order 11 is not kept.
    (
        Query(("order_count",), (), ("lines.order_id IS NOT NULL", "item_tags.tag = 'sale'")),
        _orders(f"{ORDER_LINE_TAGS} t.tag = 'sale'"),
    ),
    # The same question without lines named: every fact that links orders to tags
    # is lines, so the planner names it.
    (
        Query(("order_count",), (), ("item_tags.tag = 'sale'",)),
        _orders(f"{ORDER_LINE_TAGS} t.tag = 'sale'"),
    ),
    (
        Query(("customer_count",), ("customers.region",), ("items.category = 'books'",)),
        _customers(f"{LINES} i.category = 'books'"),
    ),
    # One line passes both: order 14's line of 3 is of an untagged item.
    (
        Query(("order_count",), (), ("lines.qty > 1", "item_tags.tag = 'kids'")),
        _orders(f"{ORDER_LINE_TAGS} l.qty > 1 AND t.tag = 'kids'"),
    ),
    # A filter the root joins to stays a plain WHERE.
    (
        Query(
            ("order_count",),
            (),
            ("orders.status = 'paid'", "lines.qty > 0", "item_tags.tag IN ('sale', 'kids')"),
        ),
        "SELECT COUNT(o.id) FROM orders o WHERE o.status = 'paid' AND EXISTS (SELECT 1 FROM "
        f"{ORDER_LINE_TAGS} l.qty > 0 AND t.tag IN ('sale', 'kids'))",
    ),
    # A filter on orders then holds for the line's order too: an order of cid with
    # a kids line is open, the paid one has an untagged line of 3.
    (
        Query(
            ("customer_count",),
            ("customers.region",),
            ("orders.status = 'paid'", "lines.order_id IS NOT NULL", "item_tags.tag = 'kids'"),
        ),
        _customers(f"{CUSTOMER_LINE_TAGS} o.status = 'paid' AND t.tag = 'kids'"),
    ),
    # Three steps: customers through their orders' lines.
    (
        Query(
            ("customer_count",),
            ("customers.region",),
            ("lines.qty > 0", "item_tags.tag = 'kids'"),
        ),
        _customers(f"{CUSTOMER_LINE_TAGS} l.qty > 0 AND t.tag = 'kids'"),
    ),
    # A key of two columns; login 4's NULL references no account, not even (1, NULL).
    (
        Query(("account_count",), (), ("logins.day = 'd1'",)),
        "SELECT COUNT(a.plan) FROM accounts a WHERE EXISTS (SELECT 1 FROM logins g "
        "WHERE g.tenant = a.tenant AND g.account = a.account AND g.day = 'd1')",
    ),
    # Stitched: customers through the semi-join, orders with a plain WHERE, merged
    # by region with NULL-safe equality (section 5.5).
    (
        Query(
            ("customer_count", "order_count"), ("customers.region",), ("orders.status = 'paid'",)
        ),
        f"""SELECT COALESCE(a.region, b.region), COALESCE(a.customer_count, 0),
                COALESCE(b.order_count, 0)
            FROM ({_customers(f"{ORDERS} o.status = 'paid'")}) a
            FULL OUTER JOIN (SELECT c.region, COUNT(o.id) AS order_count FROM orders o
                LEFT JOIN customers c ON o.customer_id = c.id WHERE o.status = 'paid'
                GROUP BY c.region) b ON a.region IS NOT DISTINCT FROM b.region""",
    ),
]


@pytest.fixture(scope="module")
def ex(clickhouse):
    clickhouse.command("CREATE DATABASE IF NOT EXISTS ossie_semi")
    for table, columns in COLUMNS.items():
        clickhouse.command(f"DROP TABLE IF EXISTS ossie_semi.{table}")
        defs = ", ".join(f"{name} {types[0]}" for name, types in columns)
        engine = ENGINES.get(table, "MergeTree ORDER BY id")
        clickhouse.command(f"CREATE TABLE ossie_semi.{table} ({defs}) ENGINE = {engine}")
        # A merge would drop the paid version of order 12 that FINAL must hide.
        clickhouse.command(f"SYSTEM STOP MERGES ossie_semi.{table}")
        clickhouse.command(f"INSERT INTO ossie_semi.{table} VALUES {ROWS[table]}")
    clickhouse.command(f"INSERT INTO ossie_semi.orders VALUES {UPDATE}")
    yield Executor(clickhouse, MODEL)
    clickhouse.command("DROP DATABASE ossie_semi")


@pytest.fixture(scope="module")
def semi_duck():
    """Its own DuckDB connection: the shared one has other tables named alike."""
    import duckdb

    con = duckdb.connect()
    for table, columns in COLUMNS.items():
        con.execute(f"CREATE TABLE {table} ({', '.join(f'{n} {t[1]}' for n, t in columns)})")
        con.execute(f"INSERT INTO {table} VALUES {ROWS[table]}")
    con.execute("DELETE FROM orders WHERE id = 12")
    con.execute(f"INSERT INTO orders VALUES {UPDATE}")
    yield con
    con.close()


def _key(row: tuple) -> tuple:
    return tuple((v is None, v if v is not None else 0) for v in row)


@pytest.mark.parametrize(("query", "gold"), CASES)
def test_semi_joins_match_the_reference(ex, semi_duck, query, gold):
    got = ex.execute(query).rows
    assert sorted(got, key=_key) == sorted(semi_duck.sql(gold).fetchall(), key=_key)


def _key_fields() -> set[tuple[str, str]]:
    """(dataset, field) of every field a key or relationship names."""
    named = {(d.name, c) for d in MODEL.datasets for c in d.primary_key}
    for r in MODEL.relationships:
        named |= {(r.from_dataset, c) for c in r.from_columns} | {(r.to, c) for c in r.to_columns}
    return named


def _renamed(query: Query) -> Query:
    """``query`` in the field names of _keys_renamed."""
    filters = list(query.filters)
    for ds, c in _key_fields():
        filters = [re.sub(rf"\b{ds}\.{c}\b", f"{ds}.{c}_key", f) for f in filters]
    return replace(query, filters=tuple(filters))


def _keys_renamed() -> OssieSemanticModel:
    """MODEL with every field a key or relationship names renamed (id to id_key), and
    orders.customer_id read through an expression: keys and relationships name
    fields, not columns (spec, "Name Resolution"), so the SQL reads the columns the
    fields do."""
    data = MODEL.model_dump(by_alias=True, exclude_none=True)
    named = _key_fields()
    for d in data["datasets"]:
        for f in d["fields"]:
            if (d["name"], f["name"]) in named:
                f["name"] += "_key"
        d["primary_key"] = [f"{c}_key" for c in d["primary_key"]]
    for r in data["relationships"]:
        r["from_columns"] = [f"{c}_key" for c in r["from_columns"]]
        r["to_columns"] = [f"{c}_key" for c in r["to_columns"]]
    for m in data["metrics"]:
        for d in m["expression"]["nonportable_dialects"]:
            for ds, c in named:
                d["expression"] = re.sub(rf"\b{ds}\.{c}\b", f"{ds}.{c}_key", d["expression"])
    orders = next(d for d in data["datasets"] if d["name"] == "orders")
    customer = next(f for f in orders["fields"] if f["name"] == "customer_id_key")
    customer["expression"]["nonportable_dialects"][0]["expression"] = "customer_id + 0"
    return OssieSemanticModel.model_validate(data)


@pytest.mark.parametrize(("query", "gold"), CASES)
def test_keys_named_unlike_their_columns_give_the_same_answers(ex, semi_duck, query, gold):
    got = Executor(ex.client, _keys_renamed()).execute(_renamed(query)).rows
    assert sorted(got, key=_key) == sorted(semi_duck.sql(gold).fetchall(), key=_key)


def test_keys_named_unlike_their_columns_read_the_fields_columns():
    sql = Planner(_keys_renamed()).sql(
        Query(("customer_count", "order_count"), ("customers.region",), ("lines.qty > 1",))
    )
    assert "customers.id IN (SELECT (orders.customer_id + 0) FROM" in sql
    assert "orders.id IN (SELECT lines.order_id FROM" in sql
    assert "_key" not in sql


def test_the_data_tells_the_semi_join_from_wrong_plans(semi_duck):
    """Each plausible wrong plan gives another answer on this data."""
    paid = sorted(semi_duck.sql(CASES[0][1]).fetchall(), key=_key)
    assert paid == [("EAST", 1), ("WEST", 1)]
    # Joining orders counts ann once per paid order.
    joined = """SELECT c.region, COUNT(c.name) FROM orders o JOIN customers c
        ON o.customer_id = c.id WHERE o.status = 'paid' GROUP BY c.region"""
    assert sorted(semi_duck.sql(joined).fetchall(), key=_key) != paid
    # One semi-join per filter counts cid, whose paid order is of 0.
    both = sorted(semi_duck.sql(CASES[1][1]).fetchall(), key=_key)
    apart = f"""SELECT c.region, COUNT(c.name) FROM customers c
        WHERE EXISTS (SELECT 1 FROM {ORDERS} o.status = 'paid')
        AND EXISTS (SELECT 1 FROM {ORDERS} o.total > 4) GROUP BY c.region"""
    assert sorted(semi_duck.sql(apart).fetchall(), key=_key) != both


def test_the_data_tells_the_shared_semi_join_from_wrong_plans(semi_duck):
    """Through a shared dataset (#69): a join counts a line once per tag of its item,
    and a subquery that skips items or orders counts lines whose item or customer
    does not exist."""
    [[tagged]] = semi_duck.sql(_lines(f"{ITEM_TAGS} t.tag IN ('sale', 'kids')")).fetchall()
    [[joined]] = semi_duck.sql(
        "SELECT COUNT(l.id) FROM lines l JOIN item_tags t ON t.item_id = l.item_id "
        "WHERE t.tag IN ('sale', 'kids')"
    ).fetchall()
    assert joined > tagged
    [[sale]] = semi_duck.sql(_lines(f"{ITEM_TAGS} t.tag = 'sale'")).fetchall()
    [[skipped]] = semi_duck.sql(
        "SELECT COUNT(l.id) FROM lines l WHERE l.item_id IN "
        "(SELECT item_id FROM item_tags WHERE tag = 'sale')"
    ).fetchall()
    assert skipped > sale
    [[vip]] = semi_duck.sql(_lines(f"{CUSTOMER_TAGS} t.tag = 'vip'")).fetchall()
    [[no_customers]] = semi_duck.sql(
        "SELECT COUNT(l.id) FROM lines l WHERE l.order_id IN (SELECT id FROM orders "
        "WHERE customer_id IN (SELECT customer_id FROM customer_tags WHERE tag = 'vip'))"
    ).fetchall()
    assert no_customers > vip


def test_the_data_tells_the_named_fact_semi_join_from_wrong_plans(semi_duck):
    """#69 item 2: a join counts an order once per tag of its line's item; a
    subquery that skips items keeps order 11, whose line's item does not exist;
    one subquery per filter keeps order 14, whose two lines pass one each."""
    [[tagged]] = semi_duck.sql(
        _orders(f"{ORDER_LINE_TAGS} l.qty > 0 AND t.tag IN ('sale', 'kids')")
    ).fetchall()
    [[joined]] = semi_duck.sql(
        f"SELECT COUNT(o.id) FROM orders o JOIN {TAGGED_LINES} ON l.order_id = o.id "
        "WHERE l.qty > 0 AND t.tag IN ('sale', 'kids')"
    ).fetchall()
    assert joined > tagged
    [[sale]] = semi_duck.sql(_orders(f"{ORDER_LINE_TAGS} t.tag = 'sale'")).fetchall()
    [[skipped]] = semi_duck.sql(
        "SELECT COUNT(o.id) FROM orders o WHERE o.id IN (SELECT order_id FROM lines "
        "WHERE item_id IN (SELECT item_id FROM item_tags WHERE tag = 'sale'))"
    ).fetchall()
    assert skipped > sale
    [[kids]] = semi_duck.sql(_orders(f"{ORDER_LINE_TAGS} l.qty > 1 AND t.tag = 'kids'")).fetchall()
    [[apart]] = semi_duck.sql(
        "SELECT COUNT(o.id) FROM orders o WHERE o.id IN (SELECT order_id FROM lines "
        "WHERE qty > 1) AND EXISTS (SELECT 1 FROM "
        f"{ORDER_LINE_TAGS} t.tag = 'kids')"
    ).fetchall()
    assert apart > kids


def test_a_named_fact_carries_the_shared_semi_join():
    """#69 item 2: the filter on tags is planned in the question over lines."""
    sql = Planner(MODEL).sql(
        Query(("order_count",), (), ("lines.qty > 1", "item_tags.tag = 'kids'"))
    )
    assert (
        "WHERE orders.id IN (SELECT lines.order_id FROM ossie_semi.lines AS lines "
        "WHERE lines.qty > 1 AND lines.item_id IN (SELECT items.id FROM ossie_semi.items "
        "AS items WHERE items.id IN (SELECT item_tags.item_id FROM ossie_semi.item_tags AS "
        "item_tags WHERE item_tags.tag = 'kids')))"
    ) in sql


def test_order_read_without_final_would_count_bob(ex, clickhouse):
    result = ex.execute(CASES[0][0])
    assert dict(result.rows) == {"EAST": 1, "WEST": 1}
    assert "FROM ossie_semi.orders AS orders FINAL WHERE" in result.sql
    plain = clickhouse.query(
        "SELECT COUNT() FROM ossie_semi.customers WHERE id IN "
        "(SELECT customer_id FROM ossie_semi.orders WHERE status = 'paid' AND id = 12)"
    )
    assert plain.result_rows == [(1,)]  # the paid version is still stored


@pytest.mark.parametrize("transform_null_in", [0, 1])
def test_a_null_key_references_nothing_only_with_transform_null_in_off(
    clickhouse, transform_null_in
):
    """Why SETTINGS carries transform_null_in = 0: with 1, NULL IN (NULL) is true."""
    sql = (
        "SELECT CAST(NULL, 'Nullable(Int32)') IN (SELECT CAST(NULL, 'Nullable(Int32)')), "
        "(1, CAST(NULL, 'Nullable(Int32)')) IN (SELECT 1, CAST(NULL, 'Nullable(Int32)')) "
        f"SETTINGS transform_null_in = {transform_null_in}"
    )
    got = clickhouse.query(sql).result_rows[0]
    assert got == ((None, 0) if transform_null_in == 0 else (1, 1))


def test_the_comment_questions_have_sql():
    """The two questions of Dactopus/dactopus-ossie-clickhouse#10, in this model's terms."""
    sql = Planner(MODEL).sql(Query(("customer_count",), (), ("orders.total > 0",)))
    assert sql == (
        "SELECT COUNT(customers.name) AS customer_count FROM ossie_semi.customers AS customers "
        "WHERE customers.id IN (SELECT orders.customer_id FROM ossie_semi.orders AS orders "
        "WHERE orders.total > 0) "
        "SETTINGS join_use_nulls = 1, aggregate_functions_null_for_empty = 1, transform_null_in = 0"
    )


def test_two_steps_nest_one_in_per_relationship():
    sql = Planner(MODEL).sql(Query(("customer_count",), (), ("lines.qty > 1",)))
    assert (
        "WHERE customers.id IN (SELECT orders.customer_id FROM ossie_semi.orders AS orders "
        "WHERE orders.id IN (SELECT lines.order_id FROM ossie_semi.lines AS lines "
        "WHERE lines.qty > 1))"
    ) in sql


def test_a_shared_dataset_is_read():
    """#69: order lines by the tags of their item, which lines and tags both reach.
    items is read, so a tag of an item that does not exist keeps no line."""
    sql = Planner(MODEL).sql(Query(("line_count",), (), ("item_tags.tag = 'sale'",)))
    assert (
        "WHERE lines.item_id IN (SELECT items.id FROM ossie_semi.items AS items "
        "WHERE items.id IN (SELECT item_tags.item_id FROM ossie_semi.item_tags AS item_tags "
        "WHERE item_tags.tag = 'sale'))"
    ) in sql


def test_a_shared_dataset_two_steps_from_the_root_reads_each_with_final(ex):
    result = ex.execute(Query(("line_count",), (), ("customer_tags.tag = 'vip'",)))
    assert (
        "WHERE lines.order_id IN (SELECT orders.id FROM ossie_semi.orders AS orders FINAL "
        "WHERE orders.customer_id IN (SELECT customers.id FROM ossie_semi.customers AS "
        "customers WHERE customers.id IN (SELECT customer_tags.customer_id FROM "
        "ossie_semi.customer_tags AS customer_tags WHERE customer_tags.tag = 'vip')))"
    ) in result.sql


def _field(name: str) -> dict:
    return {"name": name, "expression": {"sql": name}}


def _with_refunds() -> Planner:
    """MODEL with refund lines, a second fact between orders and items."""
    m = MODEL.model_dump(by_alias=True, exclude_none=True)
    m["datasets"].append(
        {
            "name": "refunds",
            "source": "ossie_semi.refunds",
            "primary_key": ["id"],
            "fields": [_field("id"), _field("order_id"), _field("item_id")],
        }
    )
    for to in ("orders", "items"):
        m["relationships"].append(
            {
                "name": f"refunds_to_{to}",
                "from": "refunds",
                "to": to,
                "from_columns": [f"{to[:-1]}_id"],
                "to_columns": ["id"],
            }
        )
    return Planner(OssieSemanticModel.model_validate(m))


def _with_favorites(*, drop_lines_to_order: bool = False) -> Planner:
    """MODEL with favorite items of customers, a fact that meets orders at customers."""
    m = MODEL.model_dump(by_alias=True, exclude_none=True)
    m["datasets"].append(
        {
            "name": "favorites",
            "source": "ossie_semi.favorites",
            "primary_key": ["customer_id", "item_id"],
            "fields": [_field("customer_id"), _field("item_id"), _field("since")],
        }
    )
    for to in ("customers", "items"):
        m["relationships"].append(
            {
                "name": f"favorites_to_{to}",
                "from": "favorites",
                "to": to,
                "from_columns": [f"{to[:-1]}_id" if to == "items" else "customer_id"],
                "to_columns": ["id"],
            }
        )
    if drop_lines_to_order:
        m["relationships"] = [r for r in m["relationships"] if r["name"] != "lines_to_order"]
    return Planner(OssieSemanticModel.model_validate(m))


def test_a_named_fact_that_meets_the_root_at_a_shared_dataset_carries_the_filter():
    """favorites meets orders at customers; item_tags rides in its subquery."""
    sql = _with_favorites(drop_lines_to_order=True).sql(
        Query(("order_count",), (), ("favorites.since > 0", "item_tags.tag = 'kids'"))
    )
    assert (
        "WHERE orders.customer_id IN (SELECT customers.id FROM ossie_semi.customers AS "
        "customers WHERE customers.id IN (SELECT favorites.customer_id FROM "
        "ossie_semi.favorites AS favorites WHERE favorites.since > 0 AND favorites.item_id IN "
        "(SELECT items.id FROM ossie_semi.items AS items WHERE items.id IN (SELECT "
        "item_tags.item_id FROM ossie_semi.item_tags AS item_tags WHERE item_tags.tag = "
        "'kids'))))"
    ) in sql


def _with_line_promos(planner: Planner | None = None) -> Planner:
    """The model with the promotions of each line: rows of lines, one per promotion,
    a fact that links orders to items through lines."""
    m = (planner.model if planner else MODEL).model_dump(by_alias=True, exclude_none=True)
    m["datasets"].append(
        {
            "name": "line_promos",
            "source": "ossie_semi.line_promos",
            "primary_key": ["line_id", "promo"],
            "fields": [_field("line_id"), _field("promo")],
        }
    )
    m["relationships"].append(
        {
            "name": "line_promos_to_lines",
            "from": "line_promos",
            "to": "lines",
            "from_columns": ["line_id"],
            "to_columns": ["id"],
        }
    )
    return Planner(OssieSemanticModel.model_validate(m))


@pytest.mark.parametrize(
    "query",
    [
        Query(("order_count",), (), ("item_tags.tag = 'sale'",)),
        Query(("customer_count",), ("customers.region",), ("items.category = 'books'",)),
    ],
)
def test_a_fact_every_link_passes_through_is_named_by_the_planner(query):
    """line_promos links orders to items through lines, so lines is the one
    reading, as in a model without line_promos; naming it in a filter gives the
    same subquery with that filter."""
    sql = _with_line_promos().sql(query)
    assert sql == Planner(MODEL).sql(query)
    named = replace(query, filters=(*query.filters, "lines.id IS NOT NULL"))
    unnamed = re.sub(
        r"NOT \(lines\.id IS NULL\) AND | AND NOT \(lines\.id IS NULL\)",
        "",
        Planner(MODEL).sql(named),
    )
    assert unnamed == sql


def test_the_one_fact_that_meets_the_root_at_a_shared_dataset_is_named():
    """favorites, the only fact between orders and item tags, meets orders at
    customers; the tags ride in its subquery as if a filter named it."""
    sql = _with_favorites(drop_lines_to_order=True).sql(
        Query(("order_count",), (), ("item_tags.tag = 'kids'",))
    )
    assert (
        "WHERE orders.customer_id IN (SELECT customers.id FROM ossie_semi.customers AS "
        "customers WHERE customers.id IN (SELECT favorites.customer_id FROM "
        "ossie_semi.favorites AS favorites WHERE favorites.item_id IN "
        "(SELECT items.id FROM ossie_semi.items AS items WHERE items.id IN (SELECT "
        "item_tags.item_id FROM ossie_semi.item_tags AS item_tags WHERE item_tags.tag = "
        "'kids'))))"
    ) in sql


def test_named_fact_subquery_reads_its_own_dictionaries_only():
    """A dictionary the fact joins is read with dictGetOrNull in the fact's own
    filters; the subquery of the dataset it carries reads items as a table."""
    catalog = Catalog({"items": TableInfo("Dictionary", frozenset(), dictionary_key="id")})
    q = Query(
        ("order_count",),
        (),
        ("lines.qty > 0 AND items.category = 'toys'", "item_tags.tag = 'kids'"),
    )
    sql = Planner(MODEL, catalog).sql(q)
    assert (
        "dictGetOrNull('ossie_semi.items', 'category', lines.item_id) = 'toys')) AND "
        "lines.item_id IN (SELECT items.id FROM ossie_semi.items AS items WHERE items.id IN"
    ) in sql


def _with_returns(primary_key: list[str] | None) -> Planner:
    """MODEL with returns of customers, which no relationship ties to orders."""
    m = MODEL.model_dump(by_alias=True, exclude_none=True)

    returns = {
        "name": "returns",
        "source": "ossie_semi.returns",
        "fields": [_field("id"), _field("customer_id"), _field("reason")],
    }
    if primary_key:
        returns["primary_key"] = primary_key
    m["datasets"].append(returns)
    m["relationships"].append(
        {
            "name": "returns_to_customer",
            "from": "returns",
            "to": "customers",
            "from_columns": ["customer_id"],
            "to_columns": ["id"],
        }
    )
    return Planner(OssieSemanticModel.model_validate(m))


DAMAGED = Query(("order_count",), (), ("returns.reason = 'damaged'",))


@pytest.mark.parametrize("primary_key", [["id"], None])
def test_a_sibling_fact_is_not_read_through_what_both_reference(primary_key):
    """A return may be a fact of its own about a customer: orders of customers with
    a damaged return are not the orders returned, so the filter is refused, as is
    one on a dataset that declares no key (#69)."""
    with pytest.raises(PlanError) as e:
        _with_returns(primary_key).sql(DAMAGED)
    assert str(e.value) == (
        "filter \"returns.reason = 'damaged'\" reads returns, which meets orders only at "
        "customers, and no key of returns holds customer_id: its rows may be facts of "
        "their own rather than properties of a customers row, so orders filtered by them "
        "could mean other rows. Relate returns to orders, or, if each returns row "
        "describes its customers row, declare a key of returns that includes customer_id"
    )


def test_a_key_that_holds_the_reference_makes_rows_properties():
    """Declared so, each returns row describes one customer, as a tag does."""
    sql = _with_returns(["customer_id", "id"]).sql(DAMAGED)
    assert (
        "WHERE orders.customer_id IN (SELECT customers.id FROM ossie_semi.customers AS "
        "customers WHERE customers.id IN (SELECT returns.customer_id FROM "
        "ossie_semi.returns AS returns WHERE returns.reason = 'damaged'))"
    ) in sql


def test_a_key_of_two_columns_is_a_tuple():
    sql = Planner(MODEL).sql(Query(("account_count",), (), ("logins.day = 'd1'",)))
    assert (
        "WHERE (accounts.tenant, accounts.account) IN "
        "(SELECT logins.tenant, logins.account FROM ossie_semi.logins AS logins "
        "WHERE logins.day = 'd1')"
    ) in sql


def test_subquery_reads_final_and_its_own_dictionaries():
    """The subquery is a question over its dataset: FINAL on a deduplicated table,
    dictGetOrNull on a dictionary it joins, keyed by its own column."""
    catalog = Catalog(
        {
            "orders": TableInfo("ReplacingMergeTree", frozenset(), dedup=True),
            "items": TableInfo("Dictionary", frozenset(), dictionary_key="id"),
        }
    )
    sql = Planner(MODEL, catalog).sql(
        Query(("customer_count",), (), ("lines.qty > 0", "items.category = 'books'"))
    )
    assert "FROM ossie_semi.orders AS orders FINAL WHERE orders.id IN" in sql
    assert (
        "FROM ossie_semi.lines AS lines WHERE lines.qty > 0 AND "
        "dictGetOrNull('ossie_semi.items', 'category', lines.item_id) = 'books'"
    ) in sql


def test_a_metric_filtered_on_the_other_dataset_stays_over_its_rows():
    """FILTER (WHERE orders.x) in a metric makes orders one of its datasets, so
    the question is answered over orders rows as before, not with a semi-join."""
    sql = Planner(MODEL).sql(Query(("paid_customers",), (), ("orders.total > 0",)))
    assert "FROM ossie_semi.orders AS orders LEFT JOIN (SELECT DISTINCT" in sql
    assert "FROM ossie_semi.customers AS customers" in sql
    assert " IN (" not in sql


def test_the_same_question_gives_the_same_sql():
    q = Query(("customer_count", "order_count"), ("customers.region",), ("lines.qty > 1",))
    assert Planner(MODEL).sql(q) == Planner(load_model(FIXTURE)).sql(q)


def _variant(*relationships: dict, metrics: dict | None = None) -> Planner:
    m = copy.deepcopy(MODEL.model_dump(by_alias=True))
    m["relationships"] += list(relationships)
    for name, e in (metrics or {}).items():
        m["metrics"].append(
            {
                "name": name,
                "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": e}]},
            }
        )
    return Planner(OssieSemanticModel.model_validate(m))


@pytest.mark.parametrize(
    ("planner", "query", "message"),
    [
        # One expression over the root and the filtered dataset.
        (
            Planner(MODEL),
            Query(
                ("customer_count",), (), ("orders.status = 'paid' OR customers.region = 'EAST'",)
            ),
            "filter \"orders.status = 'paid' OR customers.region = 'EAST'\" reads customers "
            "and orders in one expression, but customers is read with each customers row "
            "and orders only searched for a row that matches. Split it into one filter per "
            "side; an OR across the sides cannot be split, and this version cannot answer it",
        ),
        # items does not reach customers; lines, which links them, is not named.
        # item_tags meets lines at items and at customers (#69 item 3).
        (
            _variant(
                {
                    "name": "item_tags_to_customer",
                    "from": "item_tags",
                    "to": "customers",
                    "from_columns": ["item_id"],
                    "to_columns": ["id"],
                }
            ),
            Query(("line_count",), (), ("item_tags.tag = 'sale'",)),
            "filter \"item_tags.tag = 'sale'\" reads item_tags, which meets lines at customers "
            "and items: a lines row could be kept through either, and this version cannot "
            "choose between them",
        ),
        # customer_tags meets lines at orders and at customers, which orders reaches: a
        # tag row names a customer directly and another through its order.
        (
            _variant(
                {
                    "name": "customer_tags_to_order",
                    "from": "customer_tags",
                    "to": "orders",
                    "from_columns": ["customer_id"],
                    "to_columns": ["id"],
                }
            ),
            Query(("line_count",), (), ("customer_tags.tag = 'vip'",)),
            "filter \"customer_tags.tag = 'vip'\" reads customer_tags, which meets lines at "
            "customers and orders: a lines row could be kept through either",
        ),
        # Orders by their lines' or their refunds' item tags: two facts link them
        # apart, a choice of meaning, so the question names one (#69 item 2).
        (
            _with_refunds(),
            Query(("order_count",), (), ("item_tags.tag = 'sale'",)),
            "name one of the datasets that link them (lines, refunds) in a filter, such as "
            "lines.order_id IS NOT NULL or refunds.order_id IS NOT NULL",
        ),
        # A fact that meets the root at a shared dataset is named too.
        (
            _with_favorites(),
            Query(("order_count",), (), ("item_tags.tag = 'kids'",)),
            "name one of the datasets that link them (favorites, lines) in a filter, such as "
            "favorites.customer_id IS NOT NULL or lines.order_id IS NOT NULL",
        ),
        # Lines by promotion are lines, but refunds link orders to tags apart.
        (
            _with_line_promos(_with_refunds()),
            Query(("order_count",), (), ("item_tags.tag = 'sale'",)),
            "name one of the datasets that link them (line_promos, lines, refunds) in a filter",
        ),
        # Both facts named: an order could be kept through a line or a refund.
        (
            _with_refunds(),
            Query(
                ("order_count",),
                (),
                ("lines.qty > 0", "refunds.id > 0", "item_tags.tag = 'sale'"),
            ),
            "filter \"item_tags.tag = 'sale'\" reads item_tags, which meets orders through "
            "lines and refunds, which the other filters name: a orders row could be kept "
            "through either, and this version cannot choose between them",
        ),
        # Two paths from lines to customers: naming lines would be refused, so the
        # message does not suggest it.
        (
            _variant(
                {
                    "name": "lines_to_customer",
                    "from": "lines",
                    "to": "customers",
                    "from_columns": ["order_id"],
                    "to_columns": ["id"],
                }
            ),
            Query(("customer_count",), (), ("item_tags.tag = 'kids'",)),
            "filter \"item_tags.tag = 'kids'\" reads item_tags, which customers does not join "
            "to and which does not reach customers through many-to-one relationships$",
        ),
        # Two paths from lines to customers, which customer_tags meets lines at.
        (
            _variant(
                {
                    "name": "lines_to_customer",
                    "from": "lines",
                    "to": "customers",
                    "from_columns": ["order_id"],
                    "to_columns": ["id"],
                }
            ),
            Query(("line_count",), (), ("customer_tags.tag = 'vip'",)),
            "ambiguous join from 'lines' to 'customers': relationship paths "
            "'lines_to_customer' and 'lines_to_order' -> 'orders_to_customer'",
        ),
        # Two paths from lines to customers (apache/ossie#653 section 4).
        (
            _variant(
                {
                    "name": "lines_to_customer",
                    "from": "lines",
                    "to": "customers",
                    "from_columns": ["order_id"],
                    "to_columns": ["id"],
                }
            ),
            Query(("customer_count",), (), ("lines.qty > 1",)),
            "ambiguous join from 'lines' to 'customers': relationship paths "
            "'lines_to_customer' and 'lines_to_order' -> 'orders_to_customer'",
        ),
        # orders reaches customers, and customers reaches orders.
        (
            _variant(
                {
                    "name": "customer_to_last_order",
                    "from": "customers",
                    "to": "orders",
                    "from_columns": ["id"],
                    "to_columns": ["id"],
                }
            ),
            Query(("customer_count",), (), ("orders.status = 'paid'",)),
            "ambiguous root dataset among ['customers', 'orders']",
        ),
    ],
)
def test_refusals(planner, query, message):
    with pytest.raises(PlanError) as e:
        planner.sql(query)
    if message.endswith("$"):  # the whole message, nothing after it
        assert str(e.value).endswith(message[:-1])
    else:
        assert message in str(e.value)


WEB = load_model(Path(__file__).parent / "fixtures" / "web_analytics.yaml")
SESSIONS_WITH_REVENUE = Query(("sessions",), (), ("purchases.revenue > 0",))


def test_the_question_of_issue_10_has_sql():
    """Sessions with a purchase of a value, refused until #10."""
    assert Planner(WEB).sql(SESSIONS_WITH_REVENUE) == (
        "SELECT COUNT(sessions.session_key) AS sessions FROM sessions AS sessions "
        "WHERE sessions.session_key IN (SELECT purchases.session_key FROM purchases AS "
        "purchases WHERE purchases.revenue > 0) "
        "SETTINGS join_use_nulls = 1, aggregate_functions_null_for_empty = 1, transform_null_in = 0"
    )


def test_the_question_of_issue_10_on_the_ga4_sample(dactopus):
    """As many sessions as a join counts with uniqExact; fewer than has_purchase,
    which counts purchases without a revenue too."""
    [[sessions]] = Executor(dactopus, WEB).execute(SESSIONS_WITH_REVENUE).rows
    [[joined]] = dactopus.query(
        "SELECT uniqExact(s.session_key) FROM sessions s INNER JOIN purchases p "
        "ON p.session_key = s.session_key WHERE p.revenue > 0"
    ).result_rows
    [[flagged]] = dactopus.query("SELECT countIf(has_purchase = 1) FROM sessions").result_rows
    assert sessions == joined == 4446 < flagged
