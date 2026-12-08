"""A space in a dataset's or metric's name, in the default order and in order_by."""

import pytest

from dactopus_ossie_clickhouse._vendor.ossie import OssieSemanticModel
from dactopus_ossie_clickhouse.executor import Executor
from dactopus_ossie_clickhouse.planner import Query
from tests.test_planner import SPACED

DATABASE = "ossie_order_names"
ROWS = "('east', 5), ('west', 30), ('north', 12), ('south', 12)"


@pytest.fixture(scope="module")
def ex(clickhouse):
    clickhouse.command(f"CREATE DATABASE IF NOT EXISTS {DATABASE}")
    clickhouse.command(f"DROP TABLE IF EXISTS {DATABASE}.lines")
    clickhouse.command(
        f"CREATE TABLE {DATABASE}.lines (region String, amount Int64) "
        "ENGINE = MergeTree ORDER BY region"
    )
    clickhouse.command(f"INSERT INTO {DATABASE}.lines VALUES {ROWS}")
    yield Executor(clickhouse, OssieSemanticModel.model_validate(SPACED))
    clickhouse.command(f"DROP DATABASE {DATABASE}")


def regions(ex, **kw):
    q = Query(("Order Lines.total",), ("Order Lines.region",), **kw)
    return [row[0] for row in ex.execute(q).rows]


def test_the_default_order_ranks_a_metric_whose_name_has_a_space(ex):
    # Biggest first; the tie between north and south breaks by the dimension.
    assert regions(ex) == ["west", "north", "south", "east"]


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ("Order Lines.total", ["east", "north", "south", "west"]),
        ("Order Lines.total asc", ["east", "north", "south", "west"]),
        ("Order Lines.total DESC", ["west", "north", "south", "east"]),
    ],
)
def test_order_by_a_metric_whose_name_has_a_space(ex, item, expected):
    assert regions(ex, order_by=(item,)) == expected
