import copy
import datetime
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from dactopus_ossie_clickhouse import SUPPORTED_VERSION, ModelError, load_model
from dactopus_ossie_clickhouse._vendor.ossie import OssieSemanticModel
from dactopus_ossie_clickhouse.cli import main
from dactopus_ossie_clickhouse.executor import Executor
from dactopus_ossie_clickhouse.model import (
    check_model,
    expression_choice,
    join_problems,
    overrides,
    time_zone,
)
from dactopus_ossie_clickhouse.planner import PlanError, Planner, Query
from tests.tpcds_model import TWO_PART

FIXTURE = TWO_PART  # the example with its sources of three parts read as two, tests/tpcds_model.py
# Aggregates of two datasets and a bare column: refused in every question (#653, 5.2).
REFUSED_METRIC = {
    "name": "staff_noise",
    "expression": {
        "nonportable_dialects": [
            {
                "dialect": "ANSI_SQL",
                "expression": "SUM(store_sales.ss_ext_sales_price) / "
                "SUM(store.s_number_employees) + store.s_state",
            }
        ]
    },
}


@pytest.fixture
def tpcds() -> dict:
    return yaml.safe_load(FIXTURE.read_text())


def write(tmp_path: Path, data: dict, name: str = "m.yaml") -> Path:
    p = tmp_path / name
    p.write_text(yaml.safe_dump(data, sort_keys=False))
    return p


def test_reference_model_loads():
    doc = load_model(FIXTURE)
    assert doc.name == "tpcds_retail_model"
    assert len(doc.datasets) == 5 and len(doc.metrics) == 8


def test_reads_the_vendored_ossie_only(tmp_path):
    # No code of an apache-ossie installed next to this package, of any version, is
    # imported: the package carries its own copy (docs/decisions/vendored-ossie.md).
    (tmp_path / "ossie").mkdir()
    (tmp_path / "ossie" / "__init__.py").write_text("raise ImportError('installed ossie')\n")
    code = (
        "import sys\n"
        "from dactopus_ossie_clickhouse import cli, load_model, mcp_server\n"
        f"load_model({str(FIXTURE)!r})\n"
        "assert 'ossie' not in sys.modules\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
    )
    assert done.returncode == 0, done.stderr


def test_executor_refuses_an_installed_ossie_document(tmp_path, monkeypatch):
    # The same code as another package, as an installed apache-ossie is: its classes are
    # not ours, and model.py's isinstance checks would misread them.
    vendored = Path(sys.modules[OssieSemanticModel.__module__].__file__).parent
    shutil.copytree(vendored, tmp_path / "ossie", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        import ossie

        doc = ossie.OssieSemanticModel.from_ossie_yaml(FIXTURE.read_text())
    finally:
        for name in [n for n in sys.modules if n == "ossie" or n.startswith("ossie.")]:
            del sys.modules[name]
    with pytest.raises(TypeError, match=r"model is a ossie\.models\.OssieSemanticModel: pass"):
        Executor(None, doc)


def test_json_loads(tmp_path, tpcds):
    import json

    p = tmp_path / "m.json"
    p.write_text(json.dumps(tpcds))
    assert load_model(p).name == "tpcds_retail_model"


def problems_of(tmp_path, data) -> list[str]:
    with pytest.raises(ModelError) as e:
        load_model(write(tmp_path, data))
    return e.value.problems


def test_wrong_version(tmp_path, tpcds):
    tpcds["version"] = "9.9.9"
    assert problems_of(tmp_path, tpcds) == [
        "unsupported version '9.9.9'; this build supports '0.3.0.dev0'"
    ]


def test_a_source_as_an_object_loads(tmp_path, tpcds):
    """`source` is a string or an object of `kind: table` with its parts (apache/ossie 225f0d1).
    The model loads with any number of parts; what ClickHouse reads is the planner's to say."""
    for parts in (["store_sales"], ["tpcds", "store_sales"], ["tpcds", "public", "store_sales"]):
        tpcds["datasets"][0]["source"] = {"kind": "table", "identifier": parts}
        doc = load_model(write(tmp_path, tpcds))
        assert doc.datasets[0].source.identifier == parts


@pytest.mark.parametrize("kind", ["view", "query", "TABLE"])
def test_a_source_of_another_kind_is_refused_naming_it(tmp_path, tpcds, kind):
    tpcds["datasets"][0]["source"] = {"kind": kind, "identifier": ["tpcds", "store_sales"]}
    assert problems_of(tmp_path, tpcds) == [
        f"dataset 'store_sales': source kind {kind!r} is not supported, only 'table'"
    ]


def test_a_query_source_is_one_problem_not_three(tmp_path, tpcds):
    # {kind: query, sql: ...} is the spec's query source. Its kind is the problem; the
    # missing identifier and the unknown `sql` key follow from the kind and are not said.
    tpcds["datasets"][0]["source"] = {"kind": "query", "sql": "SELECT 1"}
    assert problems_of(tmp_path, tpcds) == [
        "dataset 'store_sales': source kind 'query' is not supported, only 'table'"
    ]
    tpcds["datasets"][0]["source"] = {"kind": "table", "sql": "SELECT 1"}
    assert problems_of(tmp_path, tpcds) == [
        "dataset 'store_sales': source object needs an identifier, the list of its parts",
        "dataset 'store_sales': source.sql: Extra inputs are not permitted",
    ]


@pytest.mark.parametrize(
    "source, problem",
    [
        ({"kind": "table", "identifier": []}, "source identifier needs at least one part"),
        ({"kind": "table", "identifier": ["tpcds", ""]}, "source identifier part 2 is empty"),
        ({"kind": "table"}, "source object needs an identifier, the list of its parts"),
        (
            {"kind": "table", "identifier": "tpcds.store_sales"},
            "source identifier must be a list of parts, not 'tpcds.store_sales'",
        ),
        ({"identifier": ["tpcds", "store_sales"]}, "source object needs a kind, 'table'"),
        ("", "source is empty"),
        (5, "source must be a string, or an object with a kind and an identifier"),
    ],
)
def test_a_source_that_is_no_table_is_refused_naming_the_dataset(tmp_path, tpcds, source, problem):
    # No index of a list, no name of the SDK's class: the dataset and what is wrong.
    tpcds["datasets"][0]["source"] = source
    assert problems_of(tmp_path, tpcds) == [f"dataset 'store_sales': {problem}"]


def test_a_source_problem_in_a_json_file_names_the_dataset(tmp_path, tpcds):
    tpcds["datasets"][1]["source"] = {"kind": "view", "identifier": ["a", "b"]}
    p = tmp_path / "m.json"
    p.write_text(json.dumps(tpcds))
    with pytest.raises(ModelError) as e:
        load_model(p)
    assert e.value.problems == [
        f"dataset {tpcds['datasets'][1]['name']!r}: source kind 'view' is not supported, "
        "only 'table'"
    ]


def test_a_source_problem_in_a_json_file_with_a_bom_names_the_dataset(tmp_path, tpcds):
    # The SDK's loader strips a leading BOM, so the file loads; the names of the datasets
    # for the message are read the same way.
    tpcds["datasets"][1]["source"] = {"kind": "view", "identifier": ["a", "b"]}
    p = tmp_path / "m.json"
    p.write_text("\ufeff" + json.dumps(tpcds), encoding="utf-8")
    with pytest.raises(ModelError) as e:
        load_model(p)
    assert e.value.problems == [
        f"dataset {tpcds['datasets'][1]['name']!r}: source kind 'view' is not supported, "
        "only 'table'"
    ]


def test_supported_version_is_the_sdk_version():
    # The SDK admits only its schema's version; this build must name the same one.
    assert OssieSemanticModel.model_fields["version"].default == SUPPORTED_VERSION


def test_missing_version(tmp_path, tpcds):
    del tpcds["version"]
    assert problems_of(tmp_path, tpcds) == ["document is missing the required property: version"]


def test_unknown_key_in_nested_object(tmp_path, tpcds):
    # The SDK once dropped these silently (apache/ossie#530); a typo changed nothing.
    tpcds["datasets"][0]["fields"][0]["descriptionn"] = "typo"
    tpcds["datasets"][1]["nonportable_extensions"] = [{"vendor_nam": "CLICKHOUSE", "data": {}}]
    ps = problems_of(tmp_path, tpcds)
    assert "datasets.0.fields.0.descriptionn: Extra inputs are not permitted" in ps
    assert "datasets.1.nonportable_extensions.0.vendor_nam: Extra inputs are not permitted" in ps
    assert "datasets.1.nonportable_extensions.0.vendor_name: Field required" in ps


def test_null_property(tmp_path, tpcds):
    tpcds["datasets"][0]["primary_key"] = None
    tpcds["metrics"][0]["description"] = None
    ps = problems_of(tmp_path, tpcds)
    assert ps == [
        "property set to null, which the schema does not allow; omit it instead: "
        "datasets[0].primary_key, metrics[0].description"
    ]


@pytest.mark.parametrize("suffix", ["yaml", "json"])
def test_duplicate_key(tmp_path, suffix):
    # The SDK refuses a repeated key since apache/ossie#618; the last one used to win.
    p = tmp_path / f"m.{suffix}"
    p.write_text(
        '{"version": "0.3.0.dev0", "name": "a", "name": "b", "datasets": []}'
        if suffix == "json"
        else "version: 0.3.0.dev0\nname: a\nname: b\ndatasets: []\n"
    )
    with pytest.raises(ModelError) as e:
        load_model(p)
    assert any("duplicate key 'name'" in problem for problem in e.value.problems)


def test_a_key_names_each_field_once_in_any_case(tmp_path, tpcds):
    # Spec, "Datasets": `[email, EMAIL]` names one field twice. The SDK compares as written.
    store = next(d for d in tpcds["datasets"] if d["name"] == "store")
    store["primary_key"] = ["s_store_sk", "S_STORE_SK"]
    store["unique_keys"] = [["s_store_id"], ["s_state", "s_city", "S_State"]]
    assert problems_of(tmp_path, tpcds) == [
        "dataset 'store': primary_key names field 'S_STORE_SK' more than once "
        "(names compare without case)",
        "dataset 'store': unique_keys names field 'S_State' more than once "
        "(names compare without case)",
    ]


def test_the_sdk_refuses_a_key_that_repeats_a_field_as_written(tmp_path, tpcds):
    tpcds["datasets"][0]["primary_key"] = [*tpcds["datasets"][0]["primary_key"] * 2]
    assert any("repeats" in p for p in problems_of(tmp_path, tpcds))


def test_empty_key(tmp_path, tpcds):
    # An empty key names no column; the SDK refuses it since apache/ossie#574.
    tpcds["datasets"][0]["primary_key"] = []
    tpcds["datasets"][1]["unique_keys"] = [[]]
    ps = problems_of(tmp_path, tpcds)
    # Pydantic's wording depends on the validators on the field: "List should have"
    # or "Value should have" (apache/ossie main, with a check for repeated columns).
    for path in ("datasets.0.primary_key: ", "datasets.1.unique_keys.0: "):
        assert any(p.startswith(path) and "should have at least 1 item" in p for p in ps), ps


def test_missing_required_field(tmp_path, tpcds):
    del tpcds["datasets"][0]["source"]
    assert problems_of(tmp_path, tpcds) == ["dataset 'store_sales': source is missing"]


def test_dangling_relationship(tmp_path, tpcds):
    tpcds["relationships"][0]["to"] = "nowhere"
    ps = problems_of(tmp_path, tpcds)
    assert any("'nowhere' does not exist" in p for p in ps)


def test_relationship_columns_differ_in_length(tmp_path, tpcds):
    # The SDK refuses it since apache/ossie#852, before any check of ours.
    tpcds["relationships"][1]["to_columns"] = ["a", "b"]
    ps = problems_of(tmp_path, tpcds)
    assert any(
        "relationship 'store_sales_to_customer': from_columns (1) and to_columns (2) must have" in p
        for p in ps
    ), ps


def test_keys_and_relationship_columns_name_fields(tmp_path, tpcds):
    # Spec, "Name Resolution": fields of their dataset, not columns of its source.
    sales = next(d for d in tpcds["datasets"] if d["name"] == "store_sales")
    sales["primary_key"] = ["ss_item_sk", "ss_ticket_numbr"]
    sales["unique_keys"] = [["ss_wholesale_cost"]]  # a column of the source, not a field
    tpcds["relationships"][0]["from_columns"] = ["SS_SOLD_DATE_SK"]  # case-insensitive
    tpcds["relationships"][0]["to_columns"] = ["d_date_key"]
    ps = problems_of(tmp_path, tpcds)
    assert any(
        p.startswith(
            "dataset 'store_sales': primary_key 'ss_ticket_numbr' is not a field of "
            "'store_sales' (did you mean: ss_ticket_number"
        )
        for p in ps
    )
    assert any("unique_keys 'ss_wholesale_cost' is not a field of 'store_sales'" in p for p in ps)
    rel = tpcds["relationships"][0]["name"]
    assert any(f"relationship {rel!r}: to_columns 'd_date_key' is not a field of" in p for p in ps)
    assert len(ps) == 3


def test_metrics_on_a_dataset_load(tpcds):
    doc = load_model(FIXTURE)
    sales = next(d for d in doc.datasets if d.name == "store_sales")
    assert [m.name for m in sales.metrics] == ["total_quantity"]


def test_a_datasets_fields_and_metrics_share_one_namespace(tmp_path, tpcds):
    sales = next(d for d in tpcds["datasets"] if d["name"] == "store_sales")
    sales["metrics"].append(copy.deepcopy(sales["metrics"][0]))
    sales["metrics"].append(copy.deepcopy(sales["metrics"][0]) | {"name": "SS_QUANTITY"})
    assert problems_of(tmp_path, tpcds) == [
        "duplicate field or metric in dataset 'store_sales' name 'total_quantity'",
        "duplicate field or metric in dataset 'store_sales' name 'SS_QUANTITY'",
    ]


def _only_dax(node):
    """``node``'s expression in a dialect nothing here reads, with no ``sql``."""
    node["expression"] = {"nonportable_dialects": [{"dialect": "DAX", "expression": "SUM([x])"}]}


def test_a_datasets_metric_needs_a_supported_dialect(tmp_path, tpcds):
    sales = next(d for d in tpcds["datasets"] if d["name"] == "store_sales")
    _only_dax(sales["metrics"][0])
    assert problems_of(tmp_path, tpcds) == [
        "metric 'store_sales.total_quantity': no expression in a supported dialect "
        "(has DAX; need sql, or a dialect ANSI_SQL or CLICKHOUSE)"
    ]


@pytest.mark.parametrize("beside", ["ANSI_SQL", "CLICKHOUSE"])
def test_an_ossie_sql_entry_beside_another_readable_entry_is_refused(tmp_path, tpcds, beside):
    # Before apache/ossie#868 the OSSIE_SQL_2026 entry was read first. Reading the other entry
    # in its place would change the answer without a word (COUNT(DISTINCT x) beside uniq(x)).
    sales = next(d for d in tpcds["datasets"] if d["name"] == "store_sales")
    sales["metrics"][0]["expression"] = {
        "nonportable_dialects": [
            {"dialect": "OSSIE_SQL_2026", "expression": "COUNT(DISTINCT ss_item_sk)"},
            {"dialect": beside, "expression": "COUNT(DISTINCT ss_item_sk)"},
        ]
    }
    assert problems_of(tmp_path, tpcds) == [
        "metric 'store_sales.total_quantity': no expression in a supported dialect "
        f"(has {', '.join(sorted(['OSSIE_SQL_2026', beside]))}; the OSSIE_SQL_2026 entry is "
        "opaque, move its text to `sql`, the entries beside it are not read in its place)"
    ]


def test_an_ossie_sql_entry_beside_sql_is_not_read(tmp_path, tpcds):
    sales = next(d for d in tpcds["datasets"] if d["name"] == "store_sales")
    sales["metrics"][0]["expression"] = {
        "sql": "SUM(ss_quantity)",
        "nonportable_dialects": [
            {"dialect": "OSSIE_SQL_2026", "expression": "COUNT(DISTINCT ss_item_sk)"},
            {"dialect": "CLICKHOUSE", "expression": "uniq(ss_item_sk)"},
        ],
    }
    doc = load_model(write(tmp_path, tpcds))
    metric = next(d for d in doc.datasets if d.name == "store_sales").metrics[0]
    assert expression_choice(metric.expression) == ("sql", "SUM(ss_quantity)")


def test_an_expression_only_in_an_ossie_sql_entry_is_refused(tmp_path, tpcds):
    # apache/ossie#868: such an entry is opaque; the portable form is sql
    sales = next(d for d in tpcds["datasets"] if d["name"] == "store_sales")
    sales["metrics"][0]["expression"] = {
        "nonportable_dialects": [{"dialect": "OSSIE_SQL_2026", "expression": "SUM(ss_quantity)"}]
    }
    assert problems_of(tmp_path, tpcds) == [
        "metric 'store_sales.total_quantity': no expression in a supported dialect "
        "(has OSSIE_SQL_2026; the OSSIE_SQL_2026 entry is opaque, move its text to `sql`; "
        "need sql, or a dialect ANSI_SQL or CLICKHOUSE)"
    ]


def _to_dialects(node):
    """``node`` with every expression in the ANSI_SQL dialect: dialects, no sql."""
    if isinstance(node, dict):
        return {
            k: (
                {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": v["sql"]}]}
                if k == "expression" and isinstance(v, dict) and set(v) == {"sql"}
                else _to_dialects(v)
            )
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_to_dialects(v) for v in node]
    return node


def test_expressions_in_dialects_answer_as_sql_does(tmp_path, tpcds):
    legacy = _to_dialects(tpcds)
    assert '"sql"' not in json.dumps(legacy)
    q = Query(metrics=("total_sales", "store_sales.total_quantity"), dimensions=("item.i_brand",))
    assert Planner(load_model(write(tmp_path, legacy))).sql(q) == Planner(load_model(FIXTURE)).sql(
        q
    )


def test_the_old_dialects_key_is_refused_with_its_new_name(tmp_path, tpcds):
    # apache/ossie#817 renamed it without an alias; the SDK says only "extra inputs".
    field = tpcds["datasets"][0]["fields"][0]
    field["expression"] = {"dialects": [{"dialect": "ANSI_SQL", "expression": "1"}]}
    metric = tpcds["metrics"][0]
    metric["expression"] = {"dialects": [{"dialect": "ANSI_SQL", "expression": "COUNT(*)"}]}
    assert problems_of(tmp_path, tpcds) == [
        "datasets.0.fields.0.expression.dialects: the key 'dialects' was renamed "
        "'nonportable_dialects' (apache/ossie#817)",
        "metrics.0.expression.dialects: the key 'dialects' was renamed "
        "'nonportable_dialects' (apache/ossie#817)",
    ]


def test_nonportable_dialects_load(tmp_path, tpcds):
    field = tpcds["datasets"][0]["fields"][0]
    field["expression"] = {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "1"}]}
    load_model(write(tmp_path, tpcds))


def test_sql_needs_no_supported_dialect(tmp_path, tpcds):
    tpcds["metrics"][0]["expression"]["nonportable_dialects"] = [
        {"dialect": "DAX", "expression": "SUM([x])"}
    ]
    load_model(write(tmp_path, tpcds))


def test_a_model_metric_may_not_take_a_datasets_metric_name(tmp_path, tpcds):
    tpcds["metrics"][0]["name"] = "Store_Sales.total_quantity"
    assert problems_of(tmp_path, tpcds) == [
        "the model's metric 'Store_Sales.total_quantity' and dataset 'store_sales' metric "
        "'total_quantity' are both asked for as 'Store_Sales.total_quantity'; "
        "names compare without case, so rename one"
    ]


def dotted(a_metric: str, b_name: str, b_metric: str, model_metric: str | None = None) -> dict:
    """Dataset ``a`` holding ``a_metric`` and dataset ``b_name`` holding ``b_metric``."""

    def dataset(name, metric):
        return {
            "name": name,
            "source": f"db.{name}",
            "fields": [{"name": "id", "expression": {"sql": "id"}}],
            "metrics": [{"name": metric, "expression": {"sql": "SUM(id)"}}],
        }

    data = {
        "version": SUPPORTED_VERSION,
        "name": "dotted",
        "datasets": [dataset("a", a_metric), dataset(b_name, b_metric)],
    }
    if model_metric:
        data["metrics"] = [{"name": model_metric, "expression": {"sql": "SUM(a.id)"}}]
    return data


def test_two_datasets_metrics_with_the_same_question_name_are_refused(tmp_path):
    # Dataset a's metric 'b.c' and dataset 'a.b''s metric 'c' are both 'a.b.c'.
    assert problems_of(tmp_path, dotted("b.c", "a.b", "c")) == [
        "dataset 'a' metric 'b.c' and dataset 'a.b' metric 'c' are both asked for as 'a.b.c'; "
        "names compare without case, so rename one"
    ]


def test_a_model_metric_against_a_datasets_metric_with_a_dot(tmp_path):
    # The model's metric 'a.b' is dataset a's metric 'b'.
    assert problems_of(tmp_path, dotted("b", "z", "y", model_metric="a.b")) == [
        "the model's metric 'a.b' and dataset 'a' metric 'b' are both asked for as 'a.b'; "
        "names compare without case, so rename one"
    ]


def test_a_model_metric_against_a_datasets_field_with_a_dot(tmp_path):
    # The model's metric 'a.b' and dataset a's field 'b' are both 'a.b': a filter or an
    # order_by on 'a.b' would read the field.
    data = dotted("m", "z", "y", model_metric="A.ID")
    assert problems_of(tmp_path, data) == [
        "the model's metric 'A.ID' and dataset 'a' field 'id' are both asked for as 'A.ID'; "
        "names compare without case, so rename one"
    ]


def test_a_model_metric_beside_a_field_of_another_name_loads(tmp_path):
    load_model(write(tmp_path, dotted("m", "z", "y", model_metric="a.total")))


def test_a_planner_refuses_a_python_built_model_with_a_shared_question_name():
    # OssieSemanticModel.model_validate skips check_model; the later metric would win.
    data = dotted("b.c", "a.b", "c")
    with pytest.raises(ModelError) as e:
        Planner(OssieSemanticModel.model_validate(data))
    assert e.value.problems == [
        "dataset 'a' metric 'b.c' and dataset 'a.b' metric 'c' are both asked for as 'a.b.c'; "
        "names compare without case, so rename one"
    ]


def _python_built(edit=None) -> OssieSemanticModel:
    """A model with one dataset ``a`` (field ``id``, metric ``m``) and one model metric
    ``n``, as ``model_validate`` builds it: ``check_model`` has not read it."""
    data = dotted("m", "z", "y", model_metric="n")
    data["datasets"] = data["datasets"][:1]
    if edit:
        edit(data)
    return OssieSemanticModel.model_validate(data)


def _add_model_metric(name):
    def edit(data):
        data["metrics"].append({"name": name, "expression": {"sql": "SUM(a.id)"}})

    return edit


def _add_dataset_metric(name):
    def edit(data):
        data["datasets"][0]["metrics"].append({"name": name, "expression": {"sql": "SUM(id)"}})

    return edit


def _add_dataset_field(name):
    def edit(data):
        data["datasets"][0]["fields"].append({"name": name, "expression": {"sql": "id"}})

    return edit


@pytest.mark.parametrize(
    ("edit", "problem"),
    [
        (_add_model_metric("N"), "duplicate metric name 'N'"),
        (_add_dataset_metric("M"), "duplicate field or metric in dataset 'a' name 'M'"),
        (_add_dataset_metric("ID"), "duplicate field or metric in dataset 'a' name 'ID'"),
        # fields come first, so the metric is the repeat
        (_add_dataset_field("M"), "duplicate field or metric in dataset 'a' name 'm'"),
        (_add_dataset_field("ID"), "duplicate field or metric in dataset 'a' name 'ID'"),
    ],
)
def test_a_planner_refuses_a_python_built_model_with_a_repeated_name(edit, problem):
    # load_model refuses these (_duplicates); the later metric of a Planner's would win.
    model = _python_built(edit)
    assert problem in check_model(model)
    with pytest.raises(ModelError) as e:
        Planner(model)
    assert e.value.problems == [problem]


def test_a_planner_refuses_a_python_built_model_with_a_repeated_dataset():
    data = dotted("m", "A", "y")
    with pytest.raises(ModelError) as e:
        Planner(OssieSemanticModel.model_validate(data))
    assert e.value.problems == ["duplicate dataset name 'A'"]


def test_a_planner_builds_on_a_python_built_model_that_load_model_accepts():
    model = _python_built()
    assert check_model(model) == []
    Planner(model)


def test_a_planner_builds_on_a_python_built_model_without_a_shared_name():
    Planner(OssieSemanticModel.model_validate(dotted("b.c", "a.b", "d")))


def test_a_question_name_collision_ignores_case(tmp_path):
    assert problems_of(tmp_path, dotted("B.c", "A.b", "C")) == [
        "dataset 'a' metric 'B.c' and dataset 'A.b' metric 'C' are both asked for as 'a.B.c'; "
        "names compare without case, so rename one"
    ]


def test_the_shared_name_is_printed_in_the_spelling_the_model_uses(tmp_path):
    # The first spelling met, not the lowercased key the names are compared by.
    for data, name in [
        (dotted("Sales.Total", "a.Sales", "Total"), "a.Sales.Total"),
        (dotted("m", "z", "y", model_metric="A.Id"), "A.Id"),
    ]:
        (problem,) = problems_of(tmp_path, data)
        assert f"are both asked for as {name!r};" in problem


def test_three_metrics_with_one_question_name_are_one_problem(tmp_path):
    data = dotted("b.c", "a.b", "c", model_metric="a.b.c")
    (problem,) = problems_of(tmp_path, data)
    assert problem == (
        "the model's metric 'a.b.c', dataset 'a' metric 'b.c' and dataset 'a.b' metric 'c' "
        "are all asked for as 'a.b.c'; names compare without case, so rename one"
    )


def test_a_collision_across_files_is_found_on_the_whole(tmp_path):
    # Neither file repeats a name of the other, so only the combined model shows it.
    data = dotted("b.c", "a.b", "c")
    first, second = copy.deepcopy(data), copy.deepcopy(data)
    first["datasets"], second["datasets"] = data["datasets"][:1], data["datasets"][1:]
    with pytest.raises(ModelError) as e:
        load_model(write(tmp_path, first, "a.yaml"), write(tmp_path, second, "b.yaml"))
    assert e.value.problems == [
        "dataset 'a' metric 'b.c' and dataset 'a.b' metric 'c' are both asked for as 'a.b.c'; "
        "names compare without case, so rename one"
    ]


def test_dotted_names_without_a_collision_load(tmp_path):
    doc = load_model(write(tmp_path, dotted("b.c", "a.b", "d")))
    assert [d.name for d in doc.datasets] == ["a", "a.b"]


def test_unsupported_dialect_only(tmp_path, tpcds):
    _only_dax(tpcds["metrics"][0])
    ps = problems_of(tmp_path, tpcds)
    assert any("metric 'total_sales': no expression in a supported dialect" in p for p in ps)


def test_duplicates(tmp_path, tpcds):
    tpcds["datasets"].append(copy.deepcopy(tpcds["datasets"][0]))
    tpcds["metrics"][0]["name"] = tpcds["metrics"][1]["name"]
    ps = problems_of(tmp_path, tpcds)
    assert any("duplicate dataset name 'store_sales'" in p for p in ps)
    assert any("duplicate metric name 'total_profit'" in p for p in ps)


@pytest.mark.parametrize("suffix", ["yaml", "json"])
def test_a_repeated_name_hides_no_other_problem(tmp_path, tpcds, suffix):
    # The SDK refuses a name written twice before the checks here run (apache/ossie#1198):
    # every repeat and every other problem is still reported, in one run.
    tpcds["datasets"].append(copy.deepcopy(tpcds["datasets"][0]))
    tpcds["relationships"].append(copy.deepcopy(tpcds["relationships"][0]))
    sales = next(d for d in tpcds["datasets"] if d["name"] == "store_sales")
    sales["fields"].append(copy.deepcopy(sales["fields"][0]))
    sales["metrics"].append(copy.deepcopy(sales["metrics"][0]) | {"name": "ss_quantity"})
    sales["primary_key"] = ["nowhere"]
    _only_dax(tpcds["metrics"][0])
    relationship = tpcds["relationships"][0]["name"]
    path = tmp_path / f"m.{suffix}"
    path.write_text(json.dumps(tpcds) if suffix == "json" else yaml.safe_dump(tpcds))
    with pytest.raises(ModelError) as e:
        load_model(path)
    assert [p.partition(" (")[0] for p in e.value.problems] == [
        "duplicate dataset name 'store_sales'",
        f"duplicate relationship name {relationship!r}",
        "dataset 'store_sales': primary_key 'nowhere' is not a field of 'store_sales'",
        "metric 'total_sales': no expression in a supported dialect",
        f"duplicate field or metric in dataset 'store_sales' name {sales['fields'][0]['name']!r}",
        "duplicate field or metric in dataset 'store_sales' name 'ss_quantity'",
    ]


def test_a_repeated_name_beside_an_error_of_the_schema(tmp_path, tpcds):
    tpcds["metrics"].append(copy.deepcopy(tpcds["metrics"][0]))
    tpcds["datasets"][0]["colour"] = "red"
    tpcds["datasets"][1]["name"] = 7
    assert problems_of(tmp_path, tpcds) == [
        "datasets.0.colour: Extra inputs are not permitted",
        "datasets.1.name: Input should be a valid string",
        "duplicate metric name 'total_sales'",
    ]


def test_a_repeated_name_of_a_yaml_alias_and_a_name_like_the_repeats(tmp_path, tpcds):
    # One object is two items of the list, and a third has the name the repeat could get.
    metric = tpcds["metrics"][0]
    third = copy.deepcopy(metric) | {"name": "total_sales (repeat 2)"}
    tpcds["metrics"] = [metric, metric, third]
    tpcds["ai_context"] = {"instructions": "x", "since": datetime.date(2026, 1, 1)}
    assert problems_of(tmp_path, tpcds) == ["duplicate metric name 'total_sales'"]


def test_duplicate_in_another_case(tmp_path, tpcds):
    tpcds["metrics"].append(copy.deepcopy(tpcds["metrics"][0]) | {"name": "TOTAL_SALES"})
    assert "duplicate metric name 'TOTAL_SALES'" in problems_of(tmp_path, tpcds)


def test_all_problems_reported_at_once(tmp_path, tpcds):
    _only_dax(tpcds["metrics"][0])
    tpcds["relationships"][0]["to"] = "nowhere"
    assert len(problems_of(tmp_path, tpcds)) == 2


def _clickhouse(data, vendor: str = "CLICKHOUSE") -> dict:
    return {"vendor_name": vendor, "data": data}


@pytest.mark.parametrize("data", [{"dedup": "none"}, {"dedup": "final"}, {}])
def test_clickhouse_extension(tmp_path, tpcds, data):
    tpcds["datasets"][0]["nonportable_extensions"] = [_clickhouse(data)]
    doc = load_model(write(tmp_path, tpcds))
    assert overrides(doc.datasets[0]) == data


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        # each of these once kept or dropped FINAL silently, or failed with a bare traceback
        ({"dedupe": "none"}, "unknown key 'dedupe'; known: dedup"),
        ({"dedup": "None"}, '\'dedup\' must be "final" or "none", got "None"'),
        ({"dedup": "Final"}, '\'dedup\' must be "final" or "none", got "Final"'),
        ({"dedup": None}, '\'dedup\' must be "final" or "none", got null'),
        ({"dedup": {"on": True}}, '\'dedup\' must be "final" or "none", got {"on": true}'),
    ],
)
def test_clickhouse_extension_refused(tmp_path, tpcds, data, problem):
    ds = tpcds["datasets"][0]
    ds["nonportable_extensions"] = [_clickhouse(data, vendor="ClickHouse")]  # any case
    assert problems_of(tmp_path, tpcds) == [f"dataset {ds['name']!r}: CLICKHOUSE entry: {problem}"]


def test_clickhouse_extension_data_not_an_object(tmp_path, tpcds):
    # data was a string holding JSON before apache/ossie#522, under the same version.
    ds = tpcds["datasets"][0]
    ds["nonportable_extensions"] = [_clickhouse('{"dedup": "none"}')]
    tpcds["nonportable_extensions"].append(_clickhouse([]))
    n = len(tpcds["nonportable_extensions"]) - 1
    assert problems_of(tmp_path, tpcds) == [
        "datasets.0.nonportable_extensions.0.data: must be an object, not a string "
        "(apache/ossie#522)",
        f"nonportable_extensions.{n}.data: Input should be a valid dictionary",
    ]


def test_clickhouse_extension_key_repeated(tmp_path):
    # The SDK's loader refuses it; a dict would keep the last one silently.
    path = tmp_path / "m.yaml"
    path.write_text(
        "version: 0.3.0.dev0\nname: m\ndatasets:\n  - name: d\n    source: t\n"
        "nonportable_extensions:\n  - vendor_name: CLICKHOUSE\n"
        "    data: {time_zone: UTC, time_zone: Europe/Berlin}\n"
    )
    with pytest.raises(ModelError, match="time_zone"):
        load_model(path)


def test_custom_extensions_renamed(tmp_path, tpcds):
    # The name before apache/ossie#522, which kept the version: say what to write instead.
    tpcds["custom_extensions"] = tpcds.pop("nonportable_extensions")
    tpcds["datasets"][0]["custom_extensions"] = [_clickhouse('{"dedup": "none"}')]
    assert problems_of(tmp_path, tpcds) == [
        "datasets.0.custom_extensions: renamed nonportable_extensions, with data an object "
        "(apache/ossie#522)",
        "custom_extensions: renamed nonportable_extensions, with data an object (apache/ossie#522)",
    ]


def test_clickhouse_extension_twice(tmp_path, tpcds):
    ds = tpcds["datasets"][0]
    ds["nonportable_extensions"] = [_clickhouse({"dedup": "none"}), _clickhouse({"dedup": "final"})]
    assert problems_of(tmp_path, tpcds) == [
        f"dataset {ds['name']!r}: CLICKHOUSE entry appears 2 times in nonportable_extensions; "
        "keep one"
    ]


def test_clickhouse_extension_read_on_the_model_and_datasets_only(tmp_path, tpcds):
    entry = _clickhouse({"dedup": "none"})
    ds, metric, rel = tpcds["datasets"][0], tpcds["metrics"][0], tpcds["relationships"][0]
    ds["fields"][0]["nonportable_extensions"] = [entry]
    metric["nonportable_extensions"] = [entry]
    rel["nonportable_extensions"] = [entry]
    ds["metrics"][0]["nonportable_extensions"] = [entry]
    tail = "a CLICKHOUSE entry in nonportable_extensions is read on the model and datasets only"
    assert problems_of(tmp_path, tpcds) == [
        f"field {ds['name']}.{ds['fields'][0]['name']}: {tail}",
        f"metric {metric['name']!r}: {tail}",
        f"metric '{ds['name']}.{ds['metrics'][0]['name']}': {tail}",
        f"relationship {rel['name']!r}: {tail}",
    ]


@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Asia/Makassar"])
def test_model_time_zone(tmp_path, tpcds, zone):
    assert time_zone(load_model(write(tmp_path, tpcds))) == "UTC"  # without an entry
    # beside other vendors' entries, which stay
    tpcds["nonportable_extensions"].append(_clickhouse({"time_zone": zone}))
    assert time_zone(load_model(write(tmp_path, tpcds))) == zone


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        ({"time_zone": "Moscow"}, '"Moscow"'),
        # ClickHouse matches zone names case-sensitively
        ({"time_zone": "utc"}, '"utc"'),
        ({"time_zone": "+03:00"}, '"+03:00"'),
        ({"time_zone": None}, "null"),
        ({"time_zone": ["UTC"]}, '["UTC"]'),
    ],
)
def test_model_time_zone_refused(tmp_path, tpcds, data, problem):
    tpcds["nonportable_extensions"] = [_clickhouse(data)]
    assert problems_of(tmp_path, tpcds) == [
        "model: CLICKHOUSE entry: 'time_zone' must be a time zone name such as \"UTC\" "
        f'or "America/New_York", got {problem}'
    ]


def test_model_and_dataset_keys_stay_apart(tmp_path, tpcds):
    ds = tpcds["datasets"][0]
    tpcds["nonportable_extensions"] = [_clickhouse({"dedup": "none"})]
    ds["nonportable_extensions"] = [_clickhouse({"time_zone": "UTC"})]
    assert problems_of(tmp_path, tpcds) == [
        "model: CLICKHOUSE entry: unknown key 'dedup'; known: time_zone",
        f"dataset {ds['name']!r}: CLICKHOUSE entry: unknown key 'time_zone'; known: dedup",
    ]


def test_time_zone_checks_a_document_built_in_python(tpcds):
    tpcds["nonportable_extensions"] = [_clickhouse({"time_zone": "Mars/Olympus"})]
    with pytest.raises(ModelError, match="'time_zone' must be"):
        time_zone(OssieSemanticModel.model_validate(tpcds))


def test_time_zone_given_replaces_the_model_s(tmp_path, tpcds):
    """A deployment's zone, from --time-zone, over the zone a shared model names (#54)."""
    others = list(tpcds["nonportable_extensions"])
    doc = load_model(write(tmp_path, tpcds), time_zone="America/New_York")
    assert time_zone(doc) == "America/New_York"
    tpcds["nonportable_extensions"].append(_clickhouse({"time_zone": "Pacific/Kiritimati"}))
    doc = load_model(write(tmp_path, tpcds), time_zone="America/New_York")
    assert time_zone(doc) == "America/New_York"  # one entry: time_zone() refuses two
    kept = [e.model_dump() for e in doc.nonportable_extensions if e.vendor_name != "CLICKHOUSE"]
    assert kept == others  # other vendors' entries stay
    assert time_zone(load_model(write(tmp_path, tpcds))) == "Pacific/Kiritimati"


def test_time_zone_given_replaces_it_in_a_model_of_several_files(tmp_path, tpcds):
    sales, rest = split(tpcds)
    rest["nonportable_extensions"] = [_clickhouse({"time_zone": "Pacific/Kiritimati"})]
    a, b = write(tmp_path, sales, "a.yaml"), write(tmp_path, rest, "b.yaml")
    assert time_zone(load_model(a, b, time_zone="Europe/Berlin")) == "Europe/Berlin"


@pytest.mark.parametrize("zone", ["Moscow", "utc", "+03:00", ""])
def test_time_zone_given_refused(tmp_path, tpcds, zone):
    tpcds["version"] = "0.1"
    with pytest.raises(ModelError) as e:
        load_model(write(tmp_path, tpcds), time_zone=zone)
    # Reported with the model's own problems.
    assert e.value.problems == [
        'time zone must be a time zone name such as "UTC" or "America/New_York", '
        f"got {json.dumps(zone)}",
        "unsupported version '0.1'; this build supports '0.3.0.dev0'",
    ]


def test_cli_time_zone(tmp_path, tpcds, capsys, monkeypatch):
    monkeypatch.delenv("OSSIE_CLICKHOUSE_TIME_ZONE", raising=False)
    tpcds["nonportable_extensions"].append(_clickhouse({"time_zone": "Pacific/Kiritimati"}))
    p = str(write(tmp_path, tpcds))
    q = ["sql", p, "-m", "total_sales", "-f", "date_dim.d_date = CURRENT_DATE"]

    def today_in(*extra: str) -> str:
        assert main([*q, *extra]) == 0
        out = capsys.readouterr().out
        return out.split("toDate(now('")[1].split("'")[0]

    assert today_in() == "Pacific/Kiritimati"
    assert today_in("--time-zone", "America/New_York") == "America/New_York"
    monkeypatch.setenv("OSSIE_CLICKHOUSE_TIME_ZONE", "Europe/Berlin")
    assert today_in() == "Europe/Berlin"
    assert today_in("--time-zone", "America/New_York") == "America/New_York"
    monkeypatch.setenv("OSSIE_CLICKHOUSE_TIME_ZONE", "")
    assert today_in() == "Pacific/Kiritimati"  # empty is unset
    for cmd in (["validate", p], q):
        for zone in ("Moscow", ""):
            assert main([*cmd, "--time-zone", zone]) == 1
            assert f"got {json.dumps(zone)}" in capsys.readouterr().err


def test_overrides_checks_a_document_built_in_python(tpcds):
    # Executor accepts an OssieSemanticModel that never went through load_model.
    tpcds["datasets"][0]["nonportable_extensions"] = [_clickhouse({"dedup": "None"})]
    doc = OssieSemanticModel.model_validate(tpcds)
    with pytest.raises(ModelError, match="'dedup' must be"):
        overrides(doc.datasets[0])


def split(tpcds: dict) -> tuple[dict, dict]:
    """The reference model as two subject areas: sales and dates in one file; customers,
    items, stores and the relationships from sales to them in the other."""
    sales = copy.deepcopy(tpcds)
    sales["datasets"] = tpcds["datasets"][:2]
    sales["metrics"] = tpcds["metrics"][:4]
    sales["relationships"] = tpcds["relationships"][:1]
    rest = {
        "version": tpcds["version"],
        "name": "tpcds_reference",
        "ai_context": {"instructions": "Stores are physical shops."},
        "datasets": tpcds["datasets"][2:],
        "relationships": tpcds["relationships"][1:],
        "metrics": tpcds["metrics"][4:],
    }
    return sales, rest


def test_several_files_answer_as_one(tmp_path, tpcds):
    sales, rest = split(tpcds)
    doc = load_model(write(tmp_path, sales, "a.yaml"), write(tmp_path, rest, "b.yaml"))
    single = load_model(FIXTURE)
    assert [d.name for d in doc.datasets] == [d.name for d in single.datasets]
    assert [m.name for m in doc.metrics] == [m.name for m in single.metrics]

    def answer(model, metric):
        q = Query(metrics=(metric,), dimensions=("store.s_state", "date_dim.d_year"))
        try:
            return Planner(model).sql(q)
        except PlanError as e:
            return str(e)

    for m in single.metrics:
        assert answer(doc, m.name) == answer(single, m.name)


def test_references_resolve_across_files(tmp_path, tpcds):
    # b.yaml's relationships start at store_sales, defined in a.yaml.
    sales, rest = split(tpcds)
    load_model(write(tmp_path, sales, "a.yaml"), write(tmp_path, rest, "b.yaml"))
    ps = problems_of(tmp_path, rest)
    assert "relationship 'store_sales_to_customer': from dataset 'store_sales' does not exist" in ps


def test_root_from_the_first_file_and_instructions_from_all(tmp_path, tpcds):
    sales, rest = split(tpcds)
    doc = load_model(write(tmp_path, sales, "a.yaml"), write(tmp_path, rest, "b.yaml"))
    assert doc.name == tpcds["name"] and doc.description == tpcds["description"]
    first = tpcds["ai_context"]["instructions"]
    assert doc.ai_context.instructions == first + "\n\nStores are physical shops."
    assert doc.ai_context.synonyms == load_model(FIXTURE).ai_context.synonyms

    # A file without instructions adds none; the first file's may be a plain string.
    rest["ai_context"] = "Stores are physical shops."
    del sales["ai_context"]
    doc = load_model(write(tmp_path, sales, "a.yaml"), write(tmp_path, rest, "b.yaml"))
    assert doc.ai_context == "Stores are physical shops."


def test_root_synonyms_and_examples_from_all_files(tmp_path, tpcds):
    # list_model and search_model serve the root's synonyms, so no file's may be lost.
    sales, rest = split(tpcds)
    sales["ai_context"] = {"synonyms": ["retail", "sales"], "examples": ["sales by year"]}
    rest["ai_context"] = {"instructions": "Stores are physical shops.", "synonyms": ["shops"]}
    doc = load_model(write(tmp_path, sales, "a.yaml"), write(tmp_path, rest, "b.yaml"))
    assert doc.ai_context.instructions == "Stores are physical shops."
    assert doc.ai_context.synonyms == ("retail", "sales", "shops")
    assert doc.ai_context.examples == ("sales by year",)


def test_name_defined_in_two_files_in_another_case(tmp_path, tpcds):
    # Names resolve case-insensitively, so 'Total_Sales' is the metric 'total_sales'.
    sales, rest = split(tpcds)
    rest["metrics"].append(copy.deepcopy(sales["metrics"][0]) | {"name": "Total_Sales"})
    a, b = write(tmp_path, sales, "a.yaml"), write(tmp_path, rest, "b.yaml")
    with pytest.raises(ModelError) as e:
        load_model(a, b)
    assert e.value.problems == [
        f"metric 'Total_Sales' is defined in both {a} (as 'total_sales') and {b}"
    ]


def test_same_file_twice_is_read_once(tmp_path, tpcds):
    a = write(tmp_path, tpcds, "a.yaml")
    assert len(load_model(a, a).datasets) == 5


def test_file_problems_reported_with_the_clashes(tmp_path, tpcds):
    # What one file breaks on its own is named with the file and reported in the same run
    # as a clash between files; the checks on the whole wait, since the whole is undefined.
    sales, rest = split(tpcds)
    rest["metrics"].append(copy.deepcopy(rest["metrics"][0]))
    rest["metrics"].append(copy.deepcopy(sales["metrics"][0]))
    rest["nonportable_extensions"] = [_clickhouse({"dedup": "none"})]
    a, b = write(tmp_path, sales, "a.yaml"), write(tmp_path, rest, "b.yaml")
    with pytest.raises(ModelError) as e:
        load_model(a, b)
    assert e.value.problems == [
        f"{b}: duplicate metric name {rest['metrics'][0]['name']!r}",
        f"{b}: model: CLICKHOUSE entry: unknown key 'dedup'; known: time_zone",
        f"metric 'total_sales' is defined in both {a} and {b}",
    ]
    # Without a clash, the whole is checked in the same run as the files.
    rest["metrics"].pop()
    rel = rest["relationships"][0]
    rel["to"] = "nowhere"
    write(tmp_path, rest, "b.yaml")
    with pytest.raises(ModelError) as e:
        load_model(a, b)
    assert e.value.problems == [
        f"{b}: duplicate metric name {rest['metrics'][0]['name']!r}",
        f"{b}: model: CLICKHOUSE entry: unknown key 'dedup'; known: time_zone",
        f"relationship {rel['name']!r}: to dataset 'nowhere' does not exist",
    ]


def test_name_defined_in_two_files(tmp_path, tpcds):
    sales, rest = split(tpcds)
    rest["metrics"].append(copy.deepcopy(sales["metrics"][0]))
    rest["datasets"].append(copy.deepcopy(sales["datasets"][1]))
    a, b = write(tmp_path, sales, "a.yaml"), write(tmp_path, rest, "b.yaml")
    with pytest.raises(ModelError) as e:
        load_model(a, b)
    assert e.value.problems == [
        f"dataset 'date_dim' is defined in both {a} and {b}",
        f"metric 'total_sales' is defined in both {a} and {b}",
    ]


def test_model_time_zone_in_one_file_of_several(tmp_path, tpcds):
    sales, rest = split(tpcds)
    rest["nonportable_extensions"] = [_clickhouse({"time_zone": "America/New_York"})]
    a, b = write(tmp_path, sales, "a.yaml"), write(tmp_path, rest, "b.yaml")
    assert time_zone(load_model(a, b)) == "America/New_York"
    # In two files, even the same zone: one of them would be edited and not the other.
    sales["nonportable_extensions"] = [_clickhouse({"time_zone": "America/New_York"})]
    write(tmp_path, sales, "a.yaml")
    with pytest.raises(ModelError) as e:
        load_model(a, b)
    assert e.value.problems == [f"the model's CLICKHOUSE entry is in both {a} and {b}; keep one"]


def test_each_file_checked_against_the_schema(tmp_path, tpcds):
    sales, rest = split(tpcds)
    rest["version"] = "9.9.9"
    sales["datasets"][0]["primary_key"] = None
    a, b, missing = (tmp_path / n for n in ("a.yaml", "b.yaml", "c.yaml"))
    write(tmp_path, sales, a.name), write(tmp_path, rest, b.name)
    with pytest.raises(ModelError) as e:
        load_model(a, b, missing)
    ps = e.value.problems
    assert ps[0].startswith(f"{a}: property set to null")
    assert ps[1] == f"{b}: unsupported version '9.9.9'; this build supports '0.3.0.dev0'"
    assert ps[2].startswith(f"cannot read {missing}: ")  # names the file once


def test_load_model_needs_a_path():
    with pytest.raises(TypeError):
        load_model()


def test_cli_several_files(tmp_path, tpcds, capsys):
    sales, rest = split(tpcds)
    rest["metrics"].append(REFUSED_METRIC)
    a, b = write(tmp_path, sales, "a.yaml"), write(tmp_path, rest, "b.yaml")
    tpcds["metrics"].append(REFUSED_METRIC)
    whole = write(tmp_path, tpcds, "whole.yaml")
    # The model has a metric validate refuses; two files report the same.
    assert main(["validate", str(whole)]) == 1
    single = capsys.readouterr().err.splitlines()
    assert main(["validate", str(a), str(b)]) == 1
    pair = capsys.readouterr().err.splitlines()
    assert pair[:-1] == single[:-1]
    assert pair[-1] == f"{a}, {b}: 1 problem(s)"
    assert main(["sql", str(a), str(b), "-m", "total_sales", "-d", "store.s_state"]) == 0
    assert "FROM tpcds.store AS store" in capsys.readouterr().out  # joins across files


def test_unreadable(tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_text("datasets: [\n")
    with pytest.raises(ModelError) as e:
        load_model(p)
    assert "cannot read" in e.value.problems[0]


def test_top_level_must_be_a_mapping(tmp_path):
    p = tmp_path / "list.yaml"
    p.write_text("- datasets\n")
    with pytest.raises(ModelError) as e:
        load_model(p)
    assert e.value.problems == ["document: top level must be a mapping"]


def test_not_utf8(tmp_path):
    p = tmp_path / "m.yaml"
    p.write_bytes(b"\xff\xfe name: x\n")
    with pytest.raises(ModelError) as e:
        load_model(p)
    assert "cannot read" in e.value.problems[0]


def test_non_finite_number(tmp_path, tpcds):
    tpcds["datasets"][0]["ai_context"] = {"weight": float("nan")}
    assert problems_of(tmp_path, tpcds) == [
        "property holds a number JSON cannot represent, so it cannot round-trip: "
        "datasets[0].ai_context.weight"
    ]


def test_cli(tmp_path, tpcds, capsys):
    # The reference model's store_productivity reads two datasets, and each aggregate
    # is answered over its own: nothing to report.
    assert main(["validate", str(FIXTURE)]) == 0
    capsys.readouterr()
    # A bare column next to aggregates of different datasets has no row to come from.
    refused = write(tmp_path, {**tpcds, "metrics": [*tpcds["metrics"], REFUSED_METRIC]}, "r.yaml")
    assert main(["validate", str(refused)]) == 1
    assert "metric 'staff_noise': metric 'staff_noise' reads store.s_state outside" in (
        capsys.readouterr().err
    )
    assert main(["validate", str(write(tmp_path, tpcds, "ok.yaml"))]) == 0
    assert "ok (tpcds_retail_model" in capsys.readouterr().out
    tpcds["version"] = "0.0.0"
    bad = write(tmp_path, tpcds)
    assert main(["validate", str(bad)]) == 1
    assert "1 problem(s)" in capsys.readouterr().err
    assert main(["serve", str(bad)]) == 1  # fails before touching ClickHouse
    assert "unsupported version" in capsys.readouterr().err


def test_cli_has_only_its_new_name():
    from importlib.metadata import entry_points

    scripts = {e.name: e.value for e in entry_points(group="console_scripts")}
    assert scripts["dactopus-ossie-clickhouse"] == "dactopus_ossie_clickhouse.cli:main"
    assert "ossie-clickhouse" not in scripts


def test_validate_reports_relationships_the_planner_refuses(tmp_path, tpcds, capsys):
    # The model still loads; only questions that join these datasets fail.
    item = next(d for d in tpcds["datasets"] if d["name"] == "item")
    item.pop("primary_key")
    item.pop("unique_keys", None)
    store = next(d for d in tpcds["datasets"] if d["name"] == "store")
    store["primary_key"] = ["s_store_id"]
    store.pop("unique_keys")
    tpcds["metrics"] = [m for m in tpcds["metrics"] if m["name"] != "store_productivity"]
    p = write(tmp_path, tpcds)
    load_model(p)
    assert main(["validate", str(p)]) == 1
    err = capsys.readouterr().err
    assert "'store_sales_to_item' is many-to-one: 'item' declares no primary_key" in err
    assert "'store_sales_to_store' is not many-to-one: to_columns ['s_store_sk']" in err
    assert "2 problem(s)" in err


def _lines_model(cardinality: str | None) -> dict:
    """``orders -> lines`` on ``orders.id = lines.order_id``: ``order_id`` is no key of
    ``lines``, so the relationship is not many-to-one."""
    rel = {
        "name": "orders_to_lines",
        "from": "orders",
        "to": "lines",
        "from_columns": ["id"],
        "to_columns": ["order_id"],
    }
    if cardinality:
        rel["cardinality"] = cardinality

    def dataset(name, key, *fields):
        return {
            "name": name,
            "source": f"db.{name}",
            "primary_key": [key],
            "fields": [{"name": f, "expression": {"sql": f}} for f in (key, *fields)],
        }

    return {
        "version": SUPPORTED_VERSION,
        "name": "lines",
        "datasets": [dataset("orders", "id", "status"), dataset("lines", "line_id", "order_id")],
        "relationships": [rel],
        "metrics": [
            {"name": "orders_n", "expression": {"sql": "COUNT(orders.id)"}},
            {"name": "lines_n", "expression": {"sql": "COUNT(lines.line_id)"}},
        ],
    }


# A relationship is read by its declared cardinality: a step ends at one side, and the
# columns of that side must cover its key (docs/decisions/many-to-one.md).
# 'lines' has a primary_key, so another key is what to declare: unique_keys.
ONE_TO_ONE_SAID = (
    "the relationship declares cardinality OneToOne, so a step ends at a key of its end: "
    "declare a unique_keys entry of 'lines' that to_columns cover"
)


def test_a_one_to_one_relationship_names_the_side_that_lacks_a_key(tmp_path, capsys):
    p = write(tmp_path, _lines_model("OneToOne"))
    doc = load_model(p)
    assert main(["validate", str(p)]) == 1
    err = capsys.readouterr().err
    assert (
        "error: relationship 'orders_to_lines' is not joined from 'orders' to 'lines': "
        "to_columns ['order_id'] do not cover a primary or unique key of 'lines'"
    ) in err
    assert ONE_TO_ONE_SAID in err
    assert "many-to-one" not in err
    # The step from lines to orders ends at the key of orders, and stays.
    planner = Planner(doc)
    assert planner._paths("orders", "lines") == []
    assert [(s.start, s.end) for s in planner._paths("lines", "orders")[0]] == [("lines", "orders")]


@pytest.mark.parametrize(
    ("keys", "advice"),
    [
        ({"primary_key": ["line_id"]}, "declare a unique_keys entry of 'lines'"),
        ({"unique_keys": [["line_id"]]}, "declare the primary_key or unique_keys of 'lines'"),
    ],
)
def test_a_one_to_one_relationship_is_told_the_key_that_is_missing(tmp_path, keys, advice):
    data = _lines_model("OneToOne")
    data["datasets"][1].pop("primary_key")
    data["datasets"][1].update(keys)
    (problem,) = join_problems(load_model(write(tmp_path, data)))
    assert advice in problem


@pytest.mark.parametrize(
    "declared", [{"unique_keys": [["order_id"]]}, {"primary_key": ["order_id"]}]
)
def test_the_key_a_one_to_one_relationship_is_told_to_declare_makes_it_join(tmp_path, declared):
    data = _lines_model("OneToOne")
    # The advice for a dataset with a primary_key is unique_keys; without one, either.
    if "primary_key" in declared:
        data["datasets"][1].pop("primary_key")
    data["datasets"][1].update(declared)
    doc = load_model(write(tmp_path, data))
    assert join_problems(doc) == []
    assert "LEFT JOIN" in Planner(doc).sql(Query(("orders_n",), ("lines.line_id",)))


@pytest.mark.parametrize("cardinality", [None, "ManyToOne"])
def test_a_refused_many_to_one_relationship_says_what_it_always_did(tmp_path, cardinality, capsys):
    p = write(tmp_path, _lines_model(cardinality))
    assert main(["validate", str(p)]) == 1
    err = capsys.readouterr().err
    assert (
        "error: relationship 'orders_to_lines' is not many-to-one: to_columns ['order_id'] "
        "do not cover a primary or unique key of 'lines'\n"
    ) in err
    assert "cardinality" not in err


def test_a_one_to_many_relationship_is_joined_from_its_to_side(tmp_path, capsys):
    """orders -> lines on orders.id = lines.order_id, declared OneToMany: from_columns
    cover the key of orders, so a step goes from lines to orders. Before this version it
    was refused, as the 'to' side is no key."""
    p = write(tmp_path, _lines_model("OneToMany"))
    assert main(["validate", str(p)]) == 0
    capsys.readouterr()
    sql = Planner(load_model(p)).sql(Query(("lines_n",), ("orders.status",)))
    assert "FROM db.lines AS lines" in sql and "db.orders AS orders" in sql


def test_a_keyless_from_of_a_one_to_many_relationship_is_told_to_declare_the_key(tmp_path):
    data = _lines_model("OneToMany")
    data["datasets"][0].pop("primary_key")
    (problem,) = join_problems(load_model(write(tmp_path, data)))
    assert problem == (
        "cannot prove relationship 'orders_to_lines' is one-to-many: 'orders' declares no "
        "primary_key or unique_keys; declare the key its from_columns cover"
    )


def test_a_one_to_many_relationship_whose_from_columns_cover_no_key_is_refused(tmp_path, capsys):
    data = _lines_model("OneToMany")
    data["relationships"][0]["from_columns"] = ["status"]
    p = write(tmp_path, data)
    assert main(["validate", str(p)]) == 1
    problem = (
        "relationship 'orders_to_lines' is not one-to-many: from_columns ['status'] "
        "do not cover a primary or unique key of 'orders'"
    )
    assert f"error: {problem}\n" in capsys.readouterr().err
    with pytest.raises(PlanError) as e:
        Planner(load_model(p)).sql(Query(("lines_n",), ("orders.status",)))
    assert str(e.value) == problem


@pytest.mark.parametrize("cardinality", [None, "ManyToOne"])
def test_a_keyless_target_of_a_many_to_one_relationship_is_told_to_declare_the_key(
    tmp_path, cardinality
):
    data = _lines_model(cardinality)
    data["datasets"][1].pop("primary_key")
    (problem,) = join_problems(load_model(write(tmp_path, data)))
    assert problem == (
        "cannot prove relationship 'orders_to_lines' is many-to-one: 'lines' declares no "
        "primary_key or unique_keys; declare the key its to_columns cover"
    )


def test_a_keyless_target_of_a_one_to_one_relationship_is_not_called_many_to_one(tmp_path):
    data = _lines_model("OneToOne")
    data["datasets"][1].pop("primary_key")
    (problem,) = join_problems(load_model(write(tmp_path, data)))
    assert problem == (
        "cannot prove relationship 'orders_to_lines' can be joined from 'orders' to 'lines': "
        "'lines' declares no primary_key or unique_keys; declare the key its to_columns cover"
    )


def test_a_one_to_one_relationship_on_a_key_joins(tmp_path):
    data = _lines_model("OneToOne")
    data["relationships"][0]["to_columns"] = ["line_id"]
    doc = load_model(write(tmp_path, data))
    assert join_problems(doc) == []
    assert "LEFT JOIN" in Planner(doc).sql(Query(("orders_n",), ("lines.line_id",)))


def test_cli_serve_without_mcp_extra(monkeypatch, capsys):
    import sys

    monkeypatch.setitem(sys.modules, "mcp.server", None)  # what a bare install looks like
    assert main(["serve", str(FIXTURE)]) == 1
    assert "pip install 'dactopus-ossie-clickhouse[mcp]'" in capsys.readouterr().err


def test_offline_validate_names_each_dataset_whose_source_is_no_clickhouse_table(capsys):
    # The TPC-DS example as Ossie has it, sources of three parts: `validate` without --url
    # reported ok, and --url named the first only (docs/model-authoring.md, "Sources").
    from tests.tpcds_model import EXACT

    assert main(["validate", str(EXACT)]) == 1
    err = capsys.readouterr().err
    for name in ("store_sales", "date_dim", "customer", "item", "store"):
        assert f"error: dataset {name!r}: ClickHouse has only a database and a table" in err
    assert err.splitlines()[-1].endswith(": 5 problem(s)")


def test_offline_validate_names_a_source_that_is_a_query(tmp_path, tpcds, capsys):
    sales = next(d for d in tpcds["datasets"] if d["name"] == "store_sales")
    sales["source"] = "SELECT 1"
    assert main(["validate", str(write(tmp_path, tpcds))]) == 1
    err = capsys.readouterr().err
    assert "error: dataset 'store_sales': query sources are not supported yet: 'SELECT 1'" in err
    assert err.splitlines()[-1].endswith(": 1 problem(s)")
