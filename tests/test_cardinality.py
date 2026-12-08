"""Steps from a relationship's declared cardinality (docs/decisions/many-to-one.md).

apache/ossie#794 added ``cardinality`` to a relationship; Layer 3 section 4 gives a
step from ``from`` to ``to`` for ManyToOne (the default) and OneToOne, and from ``to`` to
``from`` for OneToMany and OneToOne. The model is the compliance retail model of
apache/ossie with ``customers_to_visits`` declared from customers as OneToMany, plus
``profiles``, one to one with customers. Questions that touch a database are compared
with DuckDB on the same rows; the rest read the SQL or the refusal.
"""

import copy
from pathlib import Path

import pytest
import yaml

from dactopus_ossie_clickhouse import load_model
from dactopus_ossie_clickhouse.access import Hidden, restrict
from dactopus_ossie_clickhouse.cli import main
from dactopus_ossie_clickhouse.executor import Executor
from dactopus_ossie_clickhouse.mcp_server import describe, summary
from dactopus_ossie_clickhouse.model import join_problems, relationship_steps, split_steps, steps
from dactopus_ossie_clickhouse.planner import PlanError, Planner, Query

FIXTURE = Path(__file__).parent / "fixtures" / "cardinality.yaml"
DATABASE = "ossie_cardinality"
CUST_N = "COUNT(customers.customer_id)"
HAVING_MANY = "COUNT(customers.customer_id) > 1"
HAVING_TWO = "COUNT(customers.customer_id) = 2"

# The rows of the compliance retail data (retail.sql), and profiles: C2 has none, and
# C9 is no customer.
ROWS = {
    "customers": "('C1', 'EAST'), ('C2', 'EAST'), ('C3', 'WEST'), ('C4', 'NORTH')",
    "orders": "('O1', 'C1', 100), ('O2', 'C1', 200), ('O3', 'C2', 50), ('O4', 'C3', 300)",
    "returns": "('R1', 'C1', 25), ('R2', 'C4', 10)",
    "visits": "('V1', 'C4'), ('V2', 'C4'), ('V3', 'C3')",
    "profiles": "('C1', 'gold'), ('C3', 'silver'), ('C4', 'gold'), ('C9', 'bronze')",
}
COLUMNS = {
    "customers": ("customer_id String, region String", "customer_id VARCHAR, region VARCHAR"),
    "orders": (
        "order_id String, customer_id String, amount Int32",
        "order_id VARCHAR, customer_id VARCHAR, amount INTEGER",
    ),
    "returns": (
        "return_id String, customer_id String, amount Int32",
        "return_id VARCHAR, customer_id VARCHAR, amount INTEGER",
    ),
    "visits": (
        "visit_id String, customer_id String",
        "visit_id VARCHAR, customer_id VARCHAR",
    ),
    "profiles": ("customer_id String, tier String", "customer_id VARCHAR, tier VARCHAR"),
}
# The same, but profiles holds C3 twice (silver and gold): ClickHouse does not enforce the key.
TWICE_ROWS = {**ROWS, "profiles": ROWS["profiles"] + ", ('C3', 'gold')"}


def data() -> dict:
    return yaml.safe_load(FIXTURE.read_text())


def build(tmp_path, document: dict, name: str = "m.yaml"):
    path = tmp_path / name
    path.write_text(yaml.safe_dump(document))
    return load_model(path)


def relationship(document: dict, name: str) -> dict:
    return next(r for r in document["relationships"] if r["name"] == name)


def many_to_one(document: dict) -> dict:
    """The same model with ``customers_to_visits`` declared from visits, ManyToOne."""
    document = copy.deepcopy(document)
    r = relationship(document, "customers_to_visits")
    r.update({"from": "visits", "to": "customers"})
    r.pop("cardinality")
    return document


def outcome(planner: Planner, query: Query) -> str:
    try:
        return planner.sql(query)
    except PlanError as e:
        return f"refused: {e}"


def _key(row: tuple) -> tuple:
    return tuple((v is None, v if v is not None else 0) for v in row)


@pytest.fixture(scope="module")
def model():
    return load_model(FIXTURE)


@pytest.fixture(scope="module")
def ex(clickhouse, model):
    clickhouse.command(f"CREATE DATABASE IF NOT EXISTS {DATABASE}")
    for table, (columns, _) in COLUMNS.items():
        clickhouse.command(f"DROP TABLE IF EXISTS {DATABASE}.{table}")
        clickhouse.command(
            f"CREATE TABLE {DATABASE}.{table} ({columns}) ENGINE = MergeTree ORDER BY tuple()"
        )
        clickhouse.command(f"INSERT INTO {DATABASE}.{table} VALUES {ROWS[table]}")
    yield Executor(clickhouse, model)
    clickhouse.command(f"DROP DATABASE {DATABASE}")


def duckdb_of(rows: dict):
    """A DuckDB connection of its own: the shared one has other tables named alike."""
    import duckdb

    con = duckdb.connect()
    for table, (_, columns) in COLUMNS.items():
        con.execute(f"CREATE TABLE {table} ({columns})")
        con.execute(f"INSERT INTO {table} VALUES {rows[table]}")
    return con


@pytest.fixture(scope="module")
def duck():
    con = duckdb_of(ROWS)
    yield con
    con.close()


@pytest.fixture(scope="module")
def duck_twice():
    con = duckdb_of(TWICE_ROWS)
    yield con
    con.close()


# --- steps and key coverage, no server -------------------------------------------


def _relationship(cardinality, from_columns=("id",), to_columns=("id",)) -> dict:
    return {
        "name": "a_to_b",
        "from": "a",
        "to": "b",
        "from_columns": list(from_columns),
        "to_columns": list(to_columns),
        **({"cardinality": cardinality} if cardinality else {}),
    }


def pair_document(cardinality, *, a_key=("id",), b_key=("id",), from_columns=("id",),
                  to_columns=("id",)) -> dict:  # fmt: skip
    """Datasets a and b related by ``a_to_b``; each has the key given, none when empty,
    and a metric ``n``, COUNT(*)."""

    def dataset(name, key):
        out = {
            "name": name,
            "source": f"db.{name}",
            "fields": [{"name": f, "expression": {"sql": f}} for f in ("id", "ref")],
            "metrics": [{"name": "n", "expression": {"sql": "COUNT(*)"}}],
        }
        if key:
            out["primary_key"] = list(key)
        return out

    return {
        "version": "0.3.0.dev0",
        "name": "pair",
        "datasets": [dataset("a", a_key), dataset("b", b_key)],
        "relationships": [_relationship(cardinality, from_columns, to_columns)],
    }


def pair(tmp_path, cardinality, **keys):
    return build(tmp_path, pair_document(cardinality, **keys))


def seen(doc) -> list[tuple[str, str, str]]:
    return [(s.name, s.start, s.end) for s in steps(doc)]


def test_the_steps_of_the_model_follow_each_declared_cardinality(model):
    assert seen(model) == [
        ("orders_to_customers", "orders", "customers"),
        ("returns_to_customers", "returns", "customers"),
        ("customers_to_visits", "visits", "customers"),
        ("customers_to_profiles", "customers", "profiles"),
        ("customers_to_profiles", "profiles", "customers"),
    ]


@pytest.mark.parametrize(
    ("cardinality", "wanted"),
    [
        (None, [("a", "b")]),
        ("ManyToOne", [("a", "b")]),
        ("OneToMany", [("b", "a")]),
        ("OneToOne", [("a", "b"), ("b", "a")]),
    ],
)
def test_a_relationship_gives_the_steps_its_cardinality_says(tmp_path, cardinality, wanted):
    doc = pair(tmp_path, cardinality)
    assert [(s.start, s.end) for s in steps(doc)] == wanted
    assert join_problems(doc) == []


def test_a_step_keeps_the_columns_of_the_side_it_starts_and_ends_at(tmp_path):
    doc = pair(tmp_path, "OneToOne", from_columns=("id",), to_columns=("ref",), b_key=("ref",))
    # The model writes id on a and ref on b; the key of a is id, and b is joined on ref.
    forward, reverse = steps(doc)
    assert (forward.start_columns, forward.end_columns) == (["id"], ["ref"])
    assert (reverse.start_columns, reverse.end_columns) == (["ref"], ["id"])
    assert doc.relationships[0].from_columns == ["id"]  # the model is never rewritten


@pytest.mark.parametrize("cardinality", ["OneToMany", "OneToOne", "ManyToOne", None])
def test_a_self_relationship_gives_no_step_and_no_problem(tmp_path, cardinality):
    """No question can cross it (section 4: it takes no part in paths), so validate has
    nothing to report even where its columns cover no key, declared or not."""
    document = pair_document(cardinality)
    document["relationships"][0].update({"to": "a", "from_columns": ["ref"], "to_columns": ["ref"]})
    doc = build(tmp_path, document)
    assert steps(doc) == []
    assert join_problems(doc) == []


@pytest.mark.parametrize("cardinality", [None, "ManyToOne"])
def test_many_to_one_is_checked_on_to(tmp_path, cardinality):
    doc = pair(tmp_path, cardinality, b_key=("ref",))
    (problem,) = join_problems(doc)
    assert problem == (
        "relationship 'a_to_b' is not many-to-one: to_columns ['id'] "
        "do not cover a primary or unique key of 'b'"
    )
    # The key of from does not matter to a step that ends at to.
    assert join_problems(pair(tmp_path, cardinality, a_key=())) == []


def test_one_to_many_is_checked_on_from(tmp_path):
    doc = pair(tmp_path, "OneToMany", a_key=("ref",))
    (problem,) = join_problems(doc)
    assert problem == (
        "relationship 'a_to_b' is not one-to-many: from_columns ['id'] "
        "do not cover a primary or unique key of 'a'"
    )
    # to is the many side: a key of it is not asked for.
    assert join_problems(pair(tmp_path, "OneToMany", b_key=())) == []
    # The only step stays, so a question that crosses it is refused with the problem.
    assert [s.problem for s in steps(doc)] == [problem]


def test_a_one_to_many_relationship_whose_from_has_no_key_says_so(tmp_path):
    (problem,) = join_problems(pair(tmp_path, "OneToMany", a_key=()))
    assert problem == (
        "cannot prove relationship 'a_to_b' is one-to-many: 'a' declares no primary_key or "
        "unique_keys; declare the key its from_columns cover"
    )


@pytest.mark.parametrize(
    ("keys", "problem", "kept"),
    [
        (
            {"b_key": ("ref",)},
            "relationship 'a_to_b' is not joined from 'a' to 'b': to_columns ['id'] do not "
            "cover a primary or unique key of 'b'; the relationship declares cardinality "
            "OneToOne, so a step ends at a key of its end: declare a unique_keys entry of "
            "'b' that to_columns cover",
            ("b", "a"),
        ),
        (
            {"a_key": ("ref",)},
            "relationship 'a_to_b' is not joined from 'b' to 'a': from_columns ['id'] do not "
            "cover a primary or unique key of 'a'; the relationship declares cardinality "
            "OneToOne, so a step ends at a key of its end: declare a unique_keys entry of "
            "'a' that from_columns cover",
            ("a", "b"),
        ),
        (
            {"b_key": ()},
            "cannot prove relationship 'a_to_b' can be joined from 'a' to 'b': 'b' declares "
            "no primary_key or unique_keys; declare the key its to_columns cover",
            ("b", "a"),
        ),
    ],
)
def test_a_one_to_one_side_that_fails_removes_only_its_step(tmp_path, keys, problem, kept):
    doc = pair(tmp_path, "OneToOne", **keys)
    assert join_problems(doc) == [problem]
    # The other direction still joins.
    assert [(s.start, s.end) for s in steps(doc)] == [kept]


def test_a_one_to_one_relationship_with_no_key_at_all_keeps_both_steps_and_says_both(tmp_path):
    doc = pair(tmp_path, "OneToOne", a_key=(), b_key=())
    assert len(join_problems(doc)) == 2
    assert [(s.start, s.end) for s in steps(doc)] == [("a", "b"), ("b", "a")]
    assert all(s.problem for s in steps(doc))


def test_the_problem_of_a_step_is_the_one_join_problems_lists(tmp_path):
    doc = pair(tmp_path, "OneToOne", b_key=("ref",))
    both = relationship_steps(doc.relationships[0], {d.name.upper(): d for d in doc.datasets})
    assert [s.problem is None for s in both] == [False, True]
    assert both[0].problem == join_problems(doc)[0]


def test_a_declared_unique_key_is_a_key_on_either_side(tmp_path):
    document = data()
    profiles = next(d for d in document["datasets"] if d["name"] == "profiles")
    profiles["unique_keys"] = [profiles.pop("primary_key")]
    assert join_problems(build(tmp_path, document)) == []


# --- the planner walks steps ----------------------------------------------------------


def test_customers_never_join_visits_as_a_step(model):
    planner = Planner(model)
    assert planner._paths("customers", "visits") == []
    assert all(s.end != "visits" for s in planner._outgoing("customers"))
    assert [s.end for s in planner._outgoing("visits")] == ["customers"]
    assert planner._reachable("customers") == {"customers", "profiles"}
    assert planner._reachable("visits") == {"visits", "customers", "profiles"}


def test_a_visits_by_customer_region_is_one_branch_from_visits(model):
    sql = Planner(model).sql(Query(("visits.visit_count",), ("customers.region",)))
    # The values of customers are read as distinct rows (docs/decisions/key-stored-twice.md).
    assert "FROM ossie_cardinality.visits AS visits LEFT JOIN (SELECT DISTINCT" in sql
    assert "FROM ossie_cardinality.customers AS customers) AS customers" in sql
    assert "ON visits.customer_id = customers.__k0" in sql
    assert "UNION" not in sql


QUESTIONS = [
    Query(("visits.visit_count",), ("customers.region",)),
    Query(("customers.customer_count",), ("visits.visit_id",)),
    Query(("visits.visit_count",), (), ("customers.region = 'NORTH'",)),
    Query(("orders.total_revenue", "visits.visit_count"), ("customers.region",)),
    Query(
        ("orders.total_revenue", "returns.total_returns", "visits.visit_count"),
        ("customers.region",),
    ),  # fmt: skip
    Query(("customers.customer_count",), (), ("visits.visit_id = 'V1'",)),
    Query(("customers.customer_count",), ("customers.region",), ("visits.visit_id = 'V1'",)),
    Query((), ("customers.region", "visits.visit_id")),
    Query(("orders.total_revenue",), ("visits.visit_id",)),
    Query(("visits.visit_count",), ("orders.order_id",)),
]


@pytest.mark.parametrize("query", QUESTIONS, ids=lambda q: " | ".join([*q.metrics, *q.dimensions]))
def test_a_one_to_many_declaration_plans_as_the_many_to_one_one_does(tmp_path, model, query):
    """OneToMany customers -> visits and ManyToOne visits -> customers are one graph:
    the same SQL, or the same refusal."""
    other = build(tmp_path, many_to_one(data()))
    assert [s.end for s in Planner(other)._outgoing("customers")] == ["profiles"]
    assert outcome(Planner(model), query) == outcome(Planner(other), query)


PAIR_QUESTIONS = [
    Query(("b.n",), ("a.id",)),  # b rows by the one side a
    Query(("a.n",), ("b.ref",)),  # a metric of the one side by the many side: the bridge
    Query(("b.n",), (), ("a.id = 'x'",)),
    Query(("a.n",), (), ("b.ref = 'x'",)),  # a filter on the many side: a semi-join
]


@pytest.mark.parametrize(
    "query", PAIR_QUESTIONS, ids=lambda q: " | ".join([*q.metrics, *q.dimensions])
)
def test_swapping_the_columns_with_the_direction_changes_no_sql(tmp_path, query):
    """The columns of a relationship name fields of its own sides: written from a as
    OneToMany (a.id, b.ref) or from b as ManyToOne (b.ref, a.id) they join the same."""
    document = pair_document("OneToMany", from_columns=("id",), to_columns=("ref",))
    one_to_many = build(tmp_path, document, "one_to_many.yaml")
    document["relationships"] = [
        {
            "name": "a_to_b",
            "from": "b",
            "to": "a",
            "from_columns": ["ref"],
            "to_columns": ["id"],
        }
    ]
    other = build(tmp_path, document, "swapped.yaml")
    assert outcome(Planner(one_to_many), query) == outcome(Planner(other), query)
    assert "refused" not in outcome(Planner(other), query)


# --- values against ClickHouse, compared with DuckDB ------------------------------------

REGION_OF_VISITS = """SELECT c.region, COUNT(*) FROM visits v
    LEFT JOIN customers c ON v.customer_id = c.customer_id GROUP BY c.region"""
REGION_OF_PROFILES = """SELECT c.region, COUNT(*) FROM profiles p
    LEFT JOIN customers c ON p.customer_id = c.customer_id GROUP BY c.region"""
TIER_OF_CUSTOMERS = """SELECT p.tier, COUNT(*) FROM customers c
    LEFT JOIN profiles p ON c.customer_id = p.customer_id GROUP BY p.tier"""
GOLD_ALONE = """SELECT COUNT(c.customer_id) FILTER (WHERE p.tier = 'gold') FROM customers c
    LEFT JOIN profiles p ON c.customer_id = p.customer_id"""
GOLD_BY_REGION = """SELECT c.region, COUNT(c.customer_id) FILTER (WHERE p.tier = 'gold')
    FROM customers c LEFT JOIN profiles p ON c.customer_id = p.customer_id GROUP BY c.region"""
GOLD_BY_TIER = """SELECT p.tier, COUNT(c.customer_id) FILTER (WHERE p.tier = 'gold')
    FROM customers c LEFT JOIN profiles p ON c.customer_id = p.customer_id GROUP BY p.tier"""
CASES = [
    # a22: one branch from visits. EAST has no visits, so it is not a group.
    ("visits by region", Query(("visits.visit_count",), ("customers.region",)), REGION_OF_VISITS),
    # The profiles of customers, from profiles: the orphan profile C9 is a NULL group.
    (
        "profiles by region",
        Query(("profiles.profile_count",), ("customers.region",)),
        REGION_OF_PROFILES,
    ),
    # The customers by their profile, from customers: C2 has none, a NULL group.
    (
        "customers by tier",
        Query(("customers.customer_count",), ("profiles.tier",)),
        TIER_OF_CUSTOMERS,
    ),
    # Both metrics by a field of customers: two branches, merged (section 5.5). The
    # orphan profile's NULL region has no customer to count.
    (
        "both by region",
        Query(("customers.customer_count", "profiles.profile_count"), ("customers.region",)),
        f"""SELECT COALESCE(a.region, b.region), COALESCE(a.n, 0), b.n
            FROM (SELECT region, COUNT(*) AS n FROM customers GROUP BY region) a
            FULL OUTER JOIN ({REGION_OF_PROFILES}) b(region, n)
            ON a.region IS NOT DISTINCT FROM b.region""",
    ),
    # A FILTER on the other side of a OneToOne pair does not move the home: the customers
    # stay the rows, and C2, who has no profile, is a customer the filter drops.
    (
        "customers filtered by their profile",
        Query(
            ("customers.customer_count FILTER (WHERE profiles.tier = 'gold') AS gold",),
            ("customers.region",),
        ),
        GOLD_BY_REGION,
    ),
]


@pytest.mark.parametrize(("name", "query", "gold"), CASES, ids=[c[0] for c in CASES])
def test_steps_match_the_reference(ex, duck, name, query, gold):
    got = ex.execute(query).rows
    assert sorted(got, key=_key) == sorted(duck.sql(gold).fetchall(), key=_key)


def test_a_model_metric_filtered_by_the_other_side_is_answered_from_its_own_rows(
    ex, duck, tmp_path
):
    """gold_n counts customers; its FILTER reads profiles. Alone and by either side."""
    other = Executor(ex.client, with_gold_n(tmp_path))
    for query, gold in [
        (Query(("gold_n",)), GOLD_ALONE),
        (Query(("gold_n",), ("customers.region",)), GOLD_BY_REGION),
        (Query(("gold_n",), ("profiles.tier",)), GOLD_BY_TIER),
    ]:
        got = other.execute(query).rows
        assert sorted(got, key=_key) == sorted(duck.sql(gold).fetchall(), key=_key)


TWICE_DATABASE = "ossie_cardinality_twice"


@pytest.fixture(scope="module")
def twice(clickhouse, tmp_path_factory):
    """TWICE_ROWS: executors of the model with customers_to_profiles OneToOne and
    ManyToOne, both on these rows."""
    clickhouse.command(f"CREATE DATABASE IF NOT EXISTS {TWICE_DATABASE}")
    for table, (columns, _) in COLUMNS.items():
        clickhouse.command(f"DROP TABLE IF EXISTS {TWICE_DATABASE}.{table}")
        clickhouse.command(
            f"CREATE TABLE {TWICE_DATABASE}.{table} ({columns}) ENGINE = MergeTree ORDER BY tuple()"
        )
        clickhouse.command(f"INSERT INTO {TWICE_DATABASE}.{table} VALUES {TWICE_ROWS[table]}")
    out = []
    for many in (False, True):
        tmp = tmp_path_factory.mktemp("twice")
        document = data()
        for d in document["datasets"]:
            d["source"] = d["source"].replace(DATABASE, TWICE_DATABASE)
        document["metrics"] = [
            {"name": "gold_n", "expression": {"sql": GOLD_N}},
            {"name": "cust_n", "expression": {"sql": CUST_N}},
            {"name": "gold_rows", "expression": {"sql": GOLD_ROWS}},
        ]
        if many:
            relationship(document, "customers_to_profiles").pop("cardinality")
        out.append(Executor(clickhouse, build(tmp, document)))
    yield out
    clickhouse.command(f"DROP DATABASE {TWICE_DATABASE}")


@pytest.mark.parametrize(
    ("query", "rows"),
    [
        # WEST has one customer, C3, who has two profiles and counts once.
        (Query(("gold_n",), ("customers.region",), (HAVING_TWO,)), [("EAST", 1)]),
        (Query(("gold_n", "cust_n"), (), (HAVING_MANY,)), [(3, 4)]),
        (
            Query(("gold_n", "cust_n"), ("customers.region",), (HAVING_MANY,)),
            [("EAST", 1, 2)],
        ),
    ],
    ids=["having-by-region", "having-alone", "having-by-region-two-metrics"],
)
def test_a_one_to_one_filter_on_a_key_stored_twice_counts_the_customer_once(twice, query, rows):
    """The same rows as the ManyToOne declaration answers, the HAVING stitched over the
    customers' rows."""
    one_to_one, many_to_one_ = twice
    assert sorted(one_to_one.execute(query).rows, key=_key) == rows
    assert sorted(many_to_one_.execute(query).rows, key=_key) == rows


EAST_ROWS_BY_TIER = """SELECT p.tier, COUNT(*) FILTER (WHERE c.region = 'EAST') FROM customers c
    LEFT JOIN profiles p ON c.customer_id = p.customer_id GROUP BY p.tier"""


def test_count_star_filtered_by_a_dataset_counts_that_datasets_rows(ex, duck, tmp_path):
    """east_rows counts the customers of EAST, by the tier of their profile: the customers
    are the rows, C2 who has no profile is a NULL group, and C4 (NORTH) a zero."""
    other = Executor(ex.client, with_counts(tmp_path, extra=READS_NO_DATASET))
    got = other.execute(Query(("east_rows",), ("profiles.tier",))).rows
    assert sorted(got, key=_key) == sorted(duck.sql(EAST_ROWS_BY_TIER).fetchall(), key=_key)
    assert sorted(got, key=_key) == [("gold", 1), ("silver", 0), (None, 1)]


GOLD_ROWS_BY_REGION = """SELECT c.region, COUNT(*) FILTER (WHERE p.tier = 'gold') FROM profiles p
    LEFT JOIN customers c ON p.customer_id = c.customer_id GROUP BY c.region"""
# Both metrics by region: two branches, merged. The orphan profile's NULL region is a group
# the customers' branch counts 0 in.
GOLD_ROWS_AND_CUST_N_BY_REGION = f"""SELECT COALESCE(a.region, b.region), COALESCE(b.n, 0),
    COALESCE(a.n, 0) FROM ({GOLD_ROWS_BY_REGION}) b(region, n) FULL OUTER JOIN
    (SELECT region, COUNT(*) FROM customers GROUP BY region) a(region, n)
    ON a.region IS NOT DISTINCT FROM b.region"""


def test_count_star_filtered_by_profiles_counts_profiles_by_customer_region(ex, duck, tmp_path):
    """gold_rows counts the profiles that are gold, so the profiles are the rows and the
    customers are joined after them: the orphan profile C9 is a NULL region."""
    other = Executor(ex.client, with_counts(tmp_path, extra=[("gold_rows", GOLD_ROWS)]))
    for metrics, gold in [
        (("gold_rows",), GOLD_ROWS_BY_REGION),
        (("gold_rows", "cust_n"), GOLD_ROWS_AND_CUST_N_BY_REGION),
    ]:
        result = other.execute(Query(metrics, ("customers.region",)))
        assert sorted(result.rows, key=_key) == sorted(duck.sql(gold).fetchall(), key=_key)
    plain = other.execute(Query(("gold_rows",), ("customers.region",)))
    assert sorted(plain.rows, key=_key) == [("EAST", 1), ("NORTH", 1), ("WEST", 0), (None, 0)]
    assert "FROM ossie_cardinality.profiles AS profiles LEFT JOIN" in plain.sql


@pytest.mark.parametrize(
    ("metrics", "gold", "west"),
    [
        (("gold_rows",), GOLD_ROWS_BY_REGION, ("WEST", 1)),
        (("gold_rows", "cust_n"), GOLD_ROWS_AND_CUST_N_BY_REGION, ("WEST", 1, 1)),
    ],
    ids=["gold-rows", "gold-rows-cust-n"],
)
def test_count_star_filtered_by_profiles_counts_a_key_stored_twice_as_the_rows_it_has(
    twice, duck_twice, metrics, gold, west
):
    """C3 has two profiles, silver and gold: WEST has one gold profile, where the data of
    one profile each has none, and its one customer counts once."""
    one_to_one, _ = twice
    rows = one_to_one.execute(Query(metrics, ("customers.region",))).rows
    assert sorted(rows, key=_key) == sorted(duck_twice.sql(gold).fetchall(), key=_key)
    assert west in rows


def test_a22_a_region_without_visits_is_not_a_group(ex):
    rows = ex.execute(Query(("visits.visit_count",), ("customers.region",))).rows
    assert sorted(rows) == [("NORTH", 2), ("WEST", 1)]  # EAST has no visits


def test_a03_three_branches_with_visits_by_customer_region(ex):
    """a03_three_branches of the compliance cases: NORTH is in two branches and appears
    once; EAST has no visits, which count 0 as the empty-input value of COUNT(*)."""
    q = Query(
        ("orders.total_revenue", "returns.total_returns", "visits.visit_count"),
        ("customers.region",),
    )
    rows = ex.execute(q).rows
    assert sorted(rows, key=_key) == sorted(
        [("WEST", 300, None, 1), ("EAST", 350, 25, 0), ("NORTH", None, 10, 2)], key=_key
    )


def test_e26_customers_per_visit_is_answered_by_the_bridge_not_by_a_step(ex, model, tmp_path):
    """The compliance case refuses it (E_NO_PATH): no step from customers to visits. This
    executor answers it as it always answered a metric of the one side by a field of
    the many side (docs/decisions/one-side-by-many-side.md), the same for a
    relationship declared ManyToOne from visits."""
    q = Query(("customers.customer_count",), ("visits.visit_id",))
    planner = Planner(model)
    assert planner._paths("customers", "visits") == []
    rows = ex.execute(q).rows
    assert sorted(rows) == [("V1", 1), ("V2", 1), ("V3", 1)]
    declared = Executor(ex.client, build(tmp_path, many_to_one(data())))
    assert declared.execute(q).rows == rows
    assert declared.execute(q).sql == ex.execute(q).sql
    # The customers are the ones the visit references, so none is joined to visits.
    assert "LEFT JOIN ossie_cardinality.visits" not in ex.execute(q).sql


def test_a_one_to_one_metric_is_answered_from_its_own_dataset_both_ways(model):
    """The FROM dataset is the metric's home, and the other one is joined after it,
    through a derived table of distinct values or not (Planner._dedup)."""
    planner = Planner(model)
    for query, home, other in [
        (Query(("profiles.profile_count",), ("customers.region",)), "profiles", "customers"),
        (Query(("customers.customer_count",), ("profiles.tier",)), "customers", "profiles"),
    ]:
        sql = planner.sql(query)
        assert f"FROM ossie_cardinality.{home} AS {home} LEFT JOIN" in sql
        after_home = sql.partition(f"FROM ossie_cardinality.{home} AS {home}")[2]
        assert f"ossie_cardinality.{other} AS {other}" in after_home
        assert f"ossie_cardinality.{home} AS {home}" not in after_home


def test_a_one_to_one_row_is_counted_once(ex):
    """Neither side repeats the other's rows: customers by tier, profiles by region."""
    assert (
        sum(r[1] for r in ex.execute(Query(("customers.customer_count",), ("profiles.tier",))).rows)
        == 4
    )
    rows = ex.execute(Query(("profiles.profile_count",), ("customers.region",))).rows
    assert sum(r[1] for r in rows) == 4


# --- refusals and validate ----------------------------------------------------------------


def one_to_many_on_region(tmp_path):
    document = data()
    relationship(document, "customers_to_visits")["from_columns"] = ["region"]
    return document


def test_a_one_to_many_that_covers_no_key_of_from_is_refused_and_validate_lists_it(
    tmp_path, capsys
):
    document = one_to_many_on_region(tmp_path)
    path = tmp_path / "m.yaml"
    path.write_text(yaml.safe_dump(document))
    problem = (
        "relationship 'customers_to_visits' is not one-to-many: from_columns ['region'] "
        "do not cover a primary or unique key of 'customers'"
    )
    assert main(["validate", str(path)]) == 1
    assert f"error: {problem}\n" in capsys.readouterr().err
    with pytest.raises(PlanError) as e:
        Planner(load_model(path)).sql(Query(("visits.visit_count",), ("customers.region",)))
    assert str(e.value) == problem
    # A question that does not cross it is answered.
    Planner(load_model(path)).sql(Query(("orders.total_revenue",), ("customers.region",)))


def test_the_problem_of_a_step_names_no_hidden_object(tmp_path):
    """The key of visits is hidden: the relationship stays (it joins on customer_id), and
    its problem names the datasets it joins and no field the caller cannot see."""
    model = build(tmp_path, one_to_many_on_region(tmp_path))
    visible = restrict(model, Hidden(fields=frozenset({"visits.visit_id"})))
    (problem,) = join_problems(visible)
    assert "visit_id" not in problem
    with pytest.raises(PlanError) as e:
        Planner(visible).sql(Query(("visits.visit_count",), ("customers.region",)))
    assert "visit_id" not in str(e.value)


def test_a_model_without_cardinality_plans_and_validates_as_it_did(tmp_path, model, capsys):
    document = data()
    # The model of the executor before it read cardinality: relationships that say none.
    document["relationships"] = [r for r in document["relationships"] if "cardinality" not in r]
    plain = build(tmp_path, document)
    assert len(plain.relationships) == 2
    # No relationship says otherwise: every step goes from `from` to `to`.
    assert [(s.start, s.end) for s in steps(plain)] == [
        (r.from_dataset, r.to) for r in plain.relationships
    ]
    assert join_problems(plain) == []
    sql = Planner(plain).sql(Query(("orders.total_revenue",), ("customers.region",)))
    assert sql == Planner(model).sql(Query(("orders.total_revenue",), ("customers.region",)))
    path = tmp_path / "plain.yaml"
    path.write_text(yaml.safe_dump(document))
    assert main(["validate", str(path)]) == 0


def test_a_question_across_a_one_to_one_pair_asks_for_a_metric_to_start_from(model):
    """Section 5.6: rows come from an anchor, a dimension's dataset that reaches every
    other; two of them are ambiguous (E_AMBIGUOUS_PATH)."""
    with pytest.raises(PlanError) as e:
        Planner(model).sql(Query((), ("customers.region", "profiles.tier")))
    assert str(e.value) == (
        "ambiguous root dataset among ['customers', 'profiles']: each reaches the others "
        "through OneToOne relationships, and nothing says whose rows to start from; ask for "
        "a metric of the dataset to start from, and of that one alone"
    )


GOLD_N = "COUNT(customers.customer_id) FILTER (WHERE profiles.tier = 'gold')"


def with_gold_n(tmp_path):
    document = data()
    document["metrics"] = [{"name": "gold_n", "expression": {"sql": GOLD_N}}]
    return build(tmp_path, document)


ROOTS = [
    # Section 5.6: the anchor is a dimension's dataset; a filter does not pick it.
    ("customers", Query((), ("customers.region",), ("profiles.tier = 'gold'",))),
    ("profiles", Query((), ("profiles.tier",), ("customers.region = 'WEST'",))),
    # Section 5.2: the FILTER clause does not determine the home dataset.
    (
        "customers",
        Query(
            ("customers.customer_count FILTER (WHERE profiles.tier = 'gold') AS g",),
            ("customers.region",),
        ),
    ),
    ("customers", Query(("gold_n",))),
    ("customers", Query(("gold_n",), ("customers.region",))),
    ("customers", Query(("gold_n",), ("profiles.tier",))),
]


@pytest.mark.parametrize(
    ("root", "query"),
    ROOTS,
    ids=["a", "b", "c", "d-alone", "d-by-customers", "d-by-profiles"],
)
def test_the_rows_of_a_one_to_one_pair_come_from_the_aggregate_or_the_dimension(
    tmp_path, root, query
):
    """A metric's home is the dataset its aggregates take arguments from, never one its
    FILTER reads; a question with no metric starts from its dimension's dataset."""
    sql = Planner(with_gold_n(tmp_path)).sql(query)
    assert sql.split(" FROM ", 1)[1].startswith(f"ossie_cardinality.{root} AS {root}")


STITCH_QUESTIONS = [
    Query(("gold_n",), ("customers.region",), (HAVING_TWO,)),
    Query(("gold_n", "cust_n"), (), (HAVING_MANY,)),
    Query(("gold_n", "cust_n"), ("customers.region",), (HAVING_MANY,)),
    Query(("gold_n", "cust_n"), ("profiles.tier",), (HAVING_MANY,)),
]


def with_counts(tmp_path, *, profiles_many_to_one: bool = False, extra=()):
    """gold_n and cust_n count customers, gold_n by the FILTER on profiles, and
    ``extra`` metrics (name, sql); ``customers_to_profiles`` ManyToOne when asked."""
    document = data()
    document["metrics"] = [
        {"name": n, "expression": {"sql": sql}}
        for n, sql in [("gold_n", GOLD_N), ("cust_n", CUST_N), *extra]
    ]
    if profiles_many_to_one:
        relationship(document, "customers_to_profiles").pop("cardinality")
    return build(tmp_path, document, "many.yaml" if profiles_many_to_one else "one.yaml")


@pytest.mark.parametrize(
    "query", STITCH_QUESTIONS, ids=lambda q: " | ".join([*q.metrics, *q.dimensions, *q.filters])
)
def test_a_unit_that_filters_on_the_other_side_of_a_one_to_one_pair_is_rooted_on_its_arguments(
    tmp_path, query
):
    """The FILTER of gold_n reads profiles, and does not make profiles its rows (section
    5.2): the stitch roots it on customers as the same question is rooted over a
    ManyToOne relationship, and answers what that answers."""
    one = Planner(with_counts(tmp_path))
    many = Planner(with_counts(tmp_path, profiles_many_to_one=True))
    assert "refused" not in outcome(many, query)
    assert outcome(one, query) == outcome(many, query)


EAST_ROWS = "COUNT(*) FILTER (WHERE customers.region = 'EAST')"
READS_NO_DATASET = [("now_ts", "CURRENT_TIMESTAMP"), ("east_rows", EAST_ROWS)]
NO_ARGUMENT_QUESTIONS = [
    # An aggregate that reads no dataset takes no home; the dimension's dataset decides.
    Query(("now_ts",), ("customers.region",), ("profiles.tier = 'gold'",)),
    Query(("now_ts",), ("profiles.tier",), ("customers.region = 'WEST'",)),
    # COUNT(*) takes the datasets of its FILTER, which names the rows it counts.
    Query(("east_rows",), ("profiles.tier",)),
    Query(("east_rows",), ("customers.region",)),
]


@pytest.mark.parametrize(
    ("query", "root"),
    list(
        zip(NO_ARGUMENT_QUESTIONS, ["customers", "profiles", "customers", "customers"], strict=True)
    ),
    ids=["now-by-customers", "now-by-profiles", "east-rows-by-tier", "east-rows-by-region"],
)
def test_a_metric_that_reads_no_dataset_roots_a_one_to_one_pair_on_its_filter_or_dimension(
    tmp_path, query, root
):
    sql = Planner(with_counts(tmp_path, extra=READS_NO_DATASET)).sql(query)
    assert sql.split(" FROM ", 1)[1].startswith(f"ossie_cardinality.{root} AS {root}")
    many = Planner(with_counts(tmp_path, profiles_many_to_one=True, extra=READS_NO_DATASET))
    if root == "customers":  # ManyToOne reaches profiles from customers only
        assert outcome(many, query) == sql


def test_dimensions_of_both_sides_of_a_one_to_one_pair_stay_ambiguous_with_a_filter(model):
    with pytest.raises(PlanError, match="ambiguous root dataset among"):
        Planner(model).sql(
            Query((), ("customers.region", "profiles.tier"), ("customers.region = 'WEST'",))
        )


def test_an_ambiguous_path_names_the_start_of_a_step_that_runs_from_to_to_from(tmp_path):
    """orders reaches customers by orders_to_customers, or by orders_to_profiles and
    then customers_to_profiles from profiles to customers (section 4: even if one path
    is shorter)."""
    document = data()
    document["relationships"].append(
        {
            "name": "orders_to_profiles",
            "from": "orders",
            "to": "profiles",
            "from_columns": ["customer_id"],
            "to_columns": ["customer_id"],
            "cardinality": "ManyToOne",
        }
    )
    with pytest.raises(PlanError) as e:
        Planner(build(tmp_path, document)).sql(
            Query(("orders.total_revenue",), ("customers.region",))
        )
    assert str(e.value) == (
        "ambiguous join from 'orders' to 'customers': relationship paths "
        "'orders_to_customers' and "
        "'orders_to_profiles' -> 'customers_to_profiles' (from profiles); "
        "this version cannot choose between them"
    )


def test_a_failing_one_to_one_side_still_answers_the_other_direction(tmp_path):
    document = data()
    profiles = next(d for d in document["datasets"] if d["name"] == "profiles")
    del profiles["primary_key"]
    model = build(tmp_path, document)
    (problem,) = join_problems(model)
    assert problem.startswith("cannot prove relationship 'customers_to_profiles' can be joined")
    planner = Planner(model)
    assert planner._paths("customers", "profiles") == []
    sql = planner.sql(Query(("profiles.profile_count",), ("customers.region",)))
    assert "FROM ossie_cardinality.profiles AS profiles LEFT JOIN (SELECT DISTINCT" in sql
    # The question that needs the other direction is refused with the problem of its step.
    with pytest.raises(PlanError) as e:
        planner.sql(Query(("orders.total_revenue",), ("profiles.tier",)))
    assert str(e.value) == (
        "datasets ['orders', 'profiles'] are not joined through many-to-one relationships "
        f"from one root; {problem}"
    )
    # One that needs no dropped step says nothing of it.
    with pytest.raises(PlanError) as e:
        planner.sql(Query(("orders.total_revenue",), ("visits.visit_id", "returns.return_id")))
    assert "customers_to_profiles" not in str(e.value)


def keyless_profiles(tmp_path, *, stores: bool = False, tiers: bool = False):
    """The fixture with no key on profiles, so customers -> profiles is set aside;
    ``stores`` adds a dataset no relationship reaches, ``tiers`` one that profiles
    reaches (ManyToOne)."""
    document = data()
    del next(d for d in document["datasets"] if d["name"] == "profiles")["primary_key"]

    def dataset(name, key, column):
        return {
            "name": name,
            "source": f"ossie_cardinality.{name}",
            "primary_key": [key],
            "fields": [{"name": f, "expression": {"sql": f}} for f in (key, column)],
        }

    if stores:
        document["datasets"].append(dataset("stores", "store_id", "city"))
    if tiers:
        document["datasets"].append(dataset("tiers", "tier_id", "label"))
        document["relationships"].append(
            {
                "name": "profiles_to_tiers",
                "from": "profiles",
                "to": "tiers",
                "from_columns": ["tier"],
                "to_columns": ["tier_id"],
            }
        )
    return build(tmp_path, document)


SET_ASIDE = (
    "cannot prove relationship 'customers_to_profiles' can be joined from 'customers' to "
    "'profiles': 'profiles' declares no primary_key or unique_keys; declare the key its "
    "to_columns cover"
)


@pytest.mark.parametrize(
    ("query", "datasets"),
    [
        (Query(("profiles.profile_count",), ("stores.store_id",)), ["profiles", "stores"]),
        (
            Query(("orders.total_revenue",), ("profiles.tier", "visits.visit_id")),
            ["orders", "profiles", "visits"],
        ),
    ],
    ids=["unrelated-dataset", "no-dataset-reaches-all"],
)
def test_a_step_set_aside_is_named_only_when_walking_it_would_answer(tmp_path, query, datasets):
    """Declaring the key of profiles would not join stores, or make one of orders,
    profiles and visits reach the others."""
    with pytest.raises(PlanError) as e:
        Planner(keyless_profiles(tmp_path, stores=True)).sql(query)
    assert str(e.value) == (
        f"datasets {datasets} are not joined through many-to-one relationships from one root"
    )


def test_a_step_set_aside_is_named_when_walking_it_would_reach_the_dataset(tmp_path):
    """orders reaches tiers through customers -> profiles -> tiers, a step short."""
    with pytest.raises(PlanError) as e:
        Planner(keyless_profiles(tmp_path, tiers=True)).sql(
            Query(("orders.total_revenue",), ("tiers.label",))
        )
    assert str(e.value) == (
        "datasets ['orders', 'tiers'] are not joined through many-to-one relationships "
        f"from one root; {SET_ASIDE}"
    )


def test_the_steps_a_planner_walks_and_sets_aside_are_built_once(tmp_path):
    doc = pair(tmp_path, "OneToOne", b_key=("ref",))
    walked, set_aside = split_steps(doc)
    assert [(s.start, s.end) for s in walked] == [("b", "a")]
    assert [(s.start, s.end) for s in set_aside] == [("a", "b")]
    assert set_aside[0].problem == join_problems(doc)[0]
    assert steps(doc) == walked
    # A step that fails and has no partner stays, and is not set aside.
    walked, set_aside = split_steps(pair(tmp_path, "OneToMany", a_key=("ref",)))
    assert len(walked) == 1 and set_aside == []


MIX = "COUNT(DISTINCT customers.region || profiles.tier)"


def test_an_aggregate_that_reads_both_datasets_of_a_one_to_one_pair_says_so(tmp_path):
    """Section 5.2 refuses it: its rows are those of neither dataset. The advice is to
    use a metric of one dataset, or to split it; a metric to start from cannot help."""
    document = data()
    document["metrics"] = [{"name": "mix", "expression": {"sql": MIX}}]
    with pytest.raises(PlanError) as e:
        Planner(build(tmp_path, document)).sql(Query(("mix",)))
    assert str(e.value) == (
        "ambiguous root dataset among ['customers', 'profiles']: each reaches the others "
        "through OneToOne relationships, and one aggregate reads 'customers' and 'profiles', "
        "so nothing says whose rows it aggregates; use a metric of one of the datasets, or "
        "split the aggregate into one that reads each"
    )


GOLD_ROWS = "COUNT(*) FILTER (WHERE profiles.tier = 'gold')"
HAVING_GOLD_ROWS = f"{GOLD_ROWS} > 0"
HAVING_PROFILES = "COUNT(profiles.customer_id) > 1"
HAVING_CUSTOMERS = "COUNT(customers.customer_id) > 0"


@pytest.mark.parametrize(
    ("metric", "filter_", "text"),
    [
        (
            "cust_n",
            HAVING_GOLD_ROWS,
            "filter \"COUNT(*) FILTER (WHERE profiles.tier = 'gold') > 0\" aggregates profiles "
            "rows, but this question is answered over customers rows (because of dimension "
            "'customers.region', metric 'cust_n'): it would see only profiles rows that "
            "customers references. Filter or group a profiles metric only by fields of "
            "profiles or of datasets profiles joins to",
        ),
        (
            "cust_n",
            HAVING_PROFILES,
            "filter 'COUNT(profiles.customer_id) > 1' aggregates profiles rows, but this "
            "question is answered over customers rows (because of dimension "
            "'customers.region', metric 'cust_n'): it would see only profiles rows that "
            "customers references. Filter or group a profiles metric only by fields of "
            "profiles or of datasets profiles joins to",
        ),
        (
            "gold_rows",
            HAVING_CUSTOMERS,
            "filter 'COUNT(customers.customer_id) > 0' aggregates customers rows, but this "
            "question is answered over profiles rows (because of metric 'gold_rows'): it "
            "would see only customers rows that profiles references. Filter or group a "
            "customers metric only by fields of customers or of datasets customers joins to",
        ),
    ],
    ids=["filter-on-profiles-rows", "profiles-argument", "metric-of-profiles-rows"],
)
def test_a_having_over_the_other_side_of_a_one_to_one_pair_is_refused_as_over_many_to_one(
    tmp_path, metric, filter_, text
):
    """The metric picks the rows (customers for cust_n, profiles for gold_rows), and the
    HAVING that aggregates the other dataset's rows gets the refusal the ManyToOne
    model gives it, not advice to ask for a metric: the question has one."""
    planner = Planner(with_counts(tmp_path, extra=[("gold_rows", GOLD_ROWS)]))
    query = Query((metric,), ("customers.region",), (filter_,))
    with pytest.raises(PlanError) as e:
        planner.sql(query)
    assert str(e.value) == text


# --- what an agent sees -----------------------------------------------------------------


def test_list_model_shows_a_declared_cardinality_next_to_the_relationship(model):
    assert summary(model)["relationships"] == [
        "orders -> customers",
        "returns -> customers",
        "customers -> visits (OneToMany)",
        "customers -> profiles (OneToOne)",
    ]


def test_describe_object_shows_it_on_each_edge(model):
    assert describe(model, "visits")["relationships"] == [
        "customers(customer_id) -> visits(customer_id) (OneToMany)"
    ]
    assert describe(model, "orders")["relationships"] == [
        "orders(customer_id) -> customers(customer_id)"
    ]
    assert describe(model, "customers")["relationships"][-1] == (
        "customers(customer_id) -> profiles(customer_id) (OneToOne)"
    )
