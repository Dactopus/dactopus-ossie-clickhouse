"""A filter, and the condition of a FILTER, is a condition.

Decision: docs/decisions/filter-is-a-condition.md. Spec: wide_table_semantics.md section 3.4,
a filter is a boolean expression, and expression_language.md, FILTER (WHERE <predicate>).
ClickHouse takes a number in WHERE and HAVING, non-zero for true.
"""

import pytest

from dactopus_ossie_clickhouse._vendor.ossie import OssieSemanticModel
from dactopus_ossie_clickhouse.condition import column_kind
from dactopus_ossie_clickhouse.planner import (
    Catalog,
    PlanError,
    Planner,
    Query,
    TableInfo,
    unanswerable_metrics,
)


def field(name: str, sql: str | None = None, datatype: str | None = None) -> dict:
    found = {"name": name, "expression": {"sql": sql or name}}
    return found | ({"datatype": datatype} if datatype else {})


def metric(name: str, sql: str, datatype: str | None = None) -> dict:
    return field(name, sql, datatype)


def model(*extra: dict) -> OssieSemanticModel:
    return OssieSemanticModel.model_validate(
        {
            "version": "0.3.0.dev0",
            "name": "m",
            "datasets": [
                {
                    "name": "orders",
                    "source": "db.orders",
                    "primary_key": ["id"],
                    "fields": [
                        field("id"),
                        field("amount", datatype="Integer"),
                        field("status", datatype="String"),
                        field("day", datatype="Date"),
                        field("paid", datatype="Boolean"),
                        field("blob", datatype="Opaque"),
                        field("untyped"),
                        field("flag"),
                        field("total", "price * qty"),
                        field("large", "price > 100"),
                        field("size", "CASE WHEN price > 100 THEN 'big' ELSE 'small' END"),
                        field("clicks", "raw_clicks"),
                    ],
                    "metrics": [
                        metric("revenue", "SUM(amount)"),
                        metric("last_flag", "MAX(paid)"),
                        metric("declared", "anyLast(untyped)", "Decimal"),
                    ],
                }
            ],
            "metrics": [
                metric("n", "COUNT(orders.id)"),
                metric("through", "AGG(orders.revenue)"),
                *extra,
            ],
        }
    )


TYPES = {"untyped": "Nullable(String)", "flag": "UInt8", "raw_clicks": "LowCardinality(UInt64)"}
CATALOG = Catalog({"orders": TableInfo("MergeTree", frozenset(TYPES), types=TYPES)})


def plan(filter_: str, catalog=None, metrics=("n",)) -> str:
    return Planner(model(), catalog).sql(Query(metrics, ("orders.status",), (filter_,)))


PART = r"^orders\.amount in .* is a number, .* orders\.amount <> 0"
# filter: the part refused and what to write.
NOT_CONDITIONS = {
    "orders.amount": r"'orders\.amount' is a number, not a condition; .* orders\.amount <> 0",
    "(orders.amount)": r"as in \(orders\.amount\) <> 0",
    "CASE WHEN orders.amount > 100 THEN 1 ELSE 0 END": "END' is a number.* END <> 0",
    "IF(orders.amount > 100, 1, 0)": "is a number",
    "orders.amount - 5": r"\(orders\.amount - 5\) <> 0",
    "orders.total": r"orders\.total <> 0",
    "orders.status": r"orders\.status' is text.* orders\.status = 'value'",
    "orders.size": r"orders\.size = 'value'",
    "orders.day": r"orders\.day' is a date or time.* orders\.day >= DATE",
    "orders.day + INTERVAL '1' DAY": "is a date or time",
    "1": "1 <> 0",
    "'paid'": "is text",
    "LENGTH(orders.status)": "is a number",
    "COALESCE(orders.amount, 0)": "is a number",
    "CAST(orders.status AS INT)": "is a number",
    "TO_DATE(orders.status)": "is a date or time",
    "orders.paid AND orders.amount": PART,
    "orders.paid OR (NOT orders.amount)": PART,
    "orders.revenue": r"orders\.revenue <> 0",
    "orders.declared": r"orders\.declared <> 0",
    "n": "n <> 0",
    "SUM(orders.amount)": r"SUM\(orders\.amount\) <> 0",
    # Shown as written; SQLGlot's own name for a function is no advice.
    "POSITION('h' IN orders.status)": r"POSITION\('h' IN orders\.status\) <> 0",
    "orders.paid AND POSITION('h' IN orders.status)": "^a condition in .* is a number; compare",
    "DATEDIFF(DAY, orders.day, CURRENT_DATE)": r"CURRENT_DATE\) <> 0",
    "orders.day - orders.day": "is a number",
    "orders.day - INTERVAL '1' DAY": "is a date or time",
    "CURRENT_TIME": "a time of day, not a condition; compare it with a value$",
    "INTERVAL '1' DAY": "an interval, not a condition; compare it with a value$",
    "through": r"through <> 0",
    "SUM(orders.amount) OVER ()": "uses a window function",
    "MAX(orders.amount) FILTER (WHERE orders.paid)": "is a number",
    "SUM(orders.amount) FILTER (WHERE orders.amount) > 1": PART,
}


@pytest.mark.parametrize("filter_", NOT_CONDITIONS)
def test_a_filter_that_is_no_condition_is_refused(filter_):
    with pytest.raises(PlanError, match=NOT_CONDITIONS[filter_]):
        plan(filter_)


@pytest.mark.parametrize(
    "filter_",
    [
        "orders.amount <> 0",
        "(orders.amount - 5) <> 0",
        "CASE WHEN orders.amount > 100 THEN 1 ELSE 0 END <> 0",
        "orders.status = 'value'",
        "orders.day >= DATE '2026-01-31'",
        "orders.paid",
        "NOT orders.paid",
        "orders.large",
        "orders.last_flag",
        "COALESCE(orders.paid, FALSE)",
        "COALESCE(orders.paid, 0)",
        "CASE WHEN orders.amount > 1 THEN orders.paid ELSE NULL END",
        "CASE WHEN orders.amount > 1 THEN TRUE END",
        "TRUE",
        "NULL",
        "1 = 0",
        "orders.status IN ('a', 'b')",
        "orders.status IS NOT NULL",
        "CONTAINS(orders.status, 'a')",
        "STARTSWITH(orders.status, 'a')",
        "startsWith(orders.status, 'a')",
        "CAST(orders.amount AS BOOLEAN)",
        "MAX(orders.paid)",
        # Nothing says the type of these: they are accepted, as the server may read them.
        "orders.blob",
        "orders.untyped",
        "orders.flag",
        "orders.id",
        "match(orders.status, 'a')",
        "toUInt8(orders.amount)",
    ],
)
def test_a_condition_and_a_value_of_unknown_type_are_accepted(filter_):
    assert plan(filter_)


def test_the_servers_types_tell_of_a_field_that_declares_none():
    for name in ("orders.untyped", "orders.clicks"):
        assert plan(name)
        with pytest.raises(PlanError, match="not a condition"):
            plan(name, CATALOG)
    # UInt8 is what ClickHouse's own comparisons return.
    assert plan("orders.flag", CATALOG)


@pytest.mark.parametrize(
    ("clickhouse_type", "kind"),
    [
        ("Bool", None),
        ("UInt8", None),
        ("Nullable(Int8)", None),
        ("Int32", "a number"),
        ("Nullable(Decimal(18, 2))", "a number"),
        ("LowCardinality(Nullable(String))", "text"),
        ("DateTime64(3, 'UTC')", "a date or time"),
        ("Enum8('a' = 1)", None),
        ("Array(String)", None),
        (None, None),
    ],
)
def test_kind_of_a_column(clickhouse_type, kind):
    assert column_kind(clickhouse_type) == kind


def test_the_condition_of_a_part_of_a_question():
    planner = Planner(model())
    with pytest.raises(PlanError, match=r"orders\.amount in .* is a number, not a condition"):
        planner.sql(Query(("n FILTER (WHERE orders.amount) / n AS share",)))
    assert planner.sql(Query(("n FILTER (WHERE orders.paid) / n AS share",)))


def test_the_name_of_an_expression_in_a_filter():
    planner = Planner(model())
    ask = "orders.revenue / n AS mean"
    with pytest.raises(PlanError, match="'mean' is a number, not a condition.* mean <> 0"):
        planner.sql(Query((ask,), ("orders.status",), ("mean",)))
    assert planner.sql(Query((ask,), ("orders.status",), ("mean <> 0",)))


def test_the_filter_of_a_models_metric_is_reported():
    bad = metric("bad", "SUM(orders.amount) FILTER (WHERE orders.amount)")
    good = metric("good", "SUM(orders.amount) FILTER (WHERE orders.paid)")
    found = unanswerable_metrics(model(bad, good))
    assert list(found) == ["bad"] and "orders.amount <> 0" in found["bad"]


def test_an_unknown_name_has_its_own_error():
    with pytest.raises(PlanError, match=r"unknown field 'orders\.amont'"):
        plan("orders.amont + 1")


@pytest.mark.parametrize("joint", [" OR ", " + "])
def test_a_long_filter(joint):
    terms = joint.join(f"orders.amount{' = 1' if joint == ' OR ' else ''}" for _ in range(2000))
    if joint == " OR ":
        assert plan(terms)
        terms += " OR orders.amount"
    with pytest.raises(PlanError, match="is a number"):
        plan(terms)
