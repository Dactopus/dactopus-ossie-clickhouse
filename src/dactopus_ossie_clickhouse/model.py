"""Load an Ossie model from one or more files and check what the upstream package does not.

The ``apache-ossie`` package validates the document against the schema: its
loaders refuse an unknown property, a property set to null, a missing or
unsupported ``version``. Everything the later layers rely on beyond that
(names that resolve, expressions in a dialect we can translate) is checked
here, and all problems are reported at once rather than one per run.
"""

from __future__ import annotations

import difflib
import json
import zoneinfo
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import yaml
from pydantic import ValidationError

from dactopus_ossie_clickhouse._vendor.ossie import (
    OssieAIContextObject,
    OssieCardinality,
    OssieDataset,
    OssieExpression,
    OssieMetric,
    OssieNonportableExtension,
    OssieRelationship,
    OssieSemanticModel,
)

SUPPORTED_VERSION = "0.3.0.dev0"
# Dialects of a `nonportable_dialects` entry this executor reads, in order of preference. The
# expression's own `sql`, the only portable form, comes before them (expression_choice). An
# OSSIE_SQL_2026 entry is opaque like any other since apache/ossie#868, so it is not listed:
# its text belongs in `sql`. An expression without `sql` that has one is refused, whatever
# else it has (expression_choice). ANSI_SQL stays readable as the portable reading, though the spec
# leaves it opaque. CLICKHOUSE is ClickHouse's own SQL, read only where it means what the
# spec's reading means (translate.clickhouse_problem, docs/decisions/clickhouse-dialect.md).
CLICKHOUSE_DIALECT = "CLICKHOUSE"
OSSIE_SQL_DIALECT = "OSSIE_SQL_2026"
SUPPORTED_DIALECTS = ("ANSI_SQL", CLICKHOUSE_DIALECT)
# The nonportable_extensions namespace this project owns (docs/model-authoring.md):
# a data object on a dataset or on the model, with these keys and values.
VENDOR = "CLICKHOUSE"
DEFAULT_TIME_ZONE = "UTC"
# In a dataset's metric, `source.column` reads a column of the dataset's source (spec,
# "Metric Scoping"), unless the dataset declares a field of this name. Upper case: names
# resolve case-insensitively.
SOURCE_QUALIFIER = "SOURCE"


class ModelError(ValueError):
    """A model that cannot be used. ``problems`` lists every issue found."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("\n".join(problems))


def load_model(*paths: str | Path, time_zone: str | None = None) -> OssieSemanticModel:
    """Read one or more YAML or JSON Ossie files as one model and validate it.

    Ossie has no way to split a model across files, so several are combined
    here as a union: each file is checked against the schema on its own, and
    names and references on the whole, so a relationship may join datasets of
    two files. A name defined in two files is an error. The root's name and
    description come from the first file; every file's root ``ai_context`` is
    kept: instructions joined in file order, synonyms and examples united.

    ``time_zone``, when given, replaces the zone the model names (see
    ``time_zone()``): a model shared by deployments whose data was built in
    different zones names none, or a default, and each deployment gives its own.
    Raises ``ModelError``.
    """
    if not paths:
        raise TypeError("load_model() needs at least one path")
    paths = tuple(dict.fromkeys(map(Path, paths)))  # a path given twice is read once
    read: list[tuple[Path, OssieSemanticModel]] = []
    problems: list[str] = []
    if time_zone is not None and (must := _zone(time_zone)):
        problems.append(f"time zone must be {must}, got {json.dumps(time_zone)}")
    for path in paths:
        label = f"{path}: " if len(paths) > 1 else ""
        try:
            doc = _read(path, label)
        except ModelError as e:
            problems += e.problems
            continue
        read.append((path, doc))
        problems += [label + p for p in _check_file(doc)]
    clashes = _clashes(read)
    if clashes or len(read) < len(paths):
        # The whole is not defined: a file is missing, or a name means two things.
        raise ModelError(problems + clashes)
    doc = _combine([d for _, d in read])
    problems += _check_whole(doc)
    if problems:
        raise ModelError(problems)
    return doc if time_zone is None else _with_zone(doc, time_zone)


def _with_zone(doc: OssieSemanticModel, zone: str) -> OssieSemanticModel:
    """``doc`` with ``zone`` in its CLICKHOUSE entry, whatever zone that entry names."""
    data, _ = _extension(doc)  # load_model() checked it
    entry = OssieNonportableExtension(vendor_name=VENDOR, data=data | {"time_zone": zone})
    others = [e for e in doc.nonportable_extensions or [] if e.vendor_name.upper() != VENDOR]
    return doc.model_copy(update={"nonportable_extensions": [*others, entry]})


def _read(path: Path, label: str) -> OssieSemanticModel:
    """One file checked against the schema; ``label`` starts each problem but a read error."""
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError) as e:
        raise ModelError([f"cannot read {path}: {e}"]) from e
    # The SDK's document loaders, not model_validate: they also refuse what the
    # schema refuses but the field types cannot express (a null, a missing version).
    parse = (
        OssieSemanticModel.from_ossie_json
        if path.suffix == ".json"
        else OssieSemanticModel.from_ossie_yaml
    )
    try:
        return parse(text)
    except ValidationError as e:
        data = _data(text, path.suffix == ".json")
        errors, repeated = e.errors(), _repeated_names(data)
        if repeated:
            # The SDK refuses a name written twice, and says nothing of what only the checks
            # here find. With the repeats told apart it reads the file, and _check_file and
            # _check_whole report them with everything else.
            try:
                return _named_as_written(
                    OssieSemanticModel.from_ossie_json(_told_apart(data)), data
                )
            except ValidationError as other:
                errors = other.errors()
        problems = [_format(err, _dataset_names(data)) for err in _relevant(errors)] + repeated
        raise ModelError([label + p for p in problems]) from e
    except (json.JSONDecodeError, yaml.YAMLError) as e:
        raise ModelError([f"cannot read {path}: {e}"]) from e
    except ValueError as e:  # a document rule, with the paths that break it
        raise ModelError([label + str(e)]) from e


def _clashes(read: list[tuple[Path, OssieSemanticModel]]) -> list[str]:
    """Names defined in two files. Merging same-named objects is not supported."""
    problems: list[str] = []
    for kind, attr in _NAMED:
        first: dict[str, tuple[str, Path]] = {}
        for path, doc in read:
            # Names resolve case-insensitively; a repeat within one file is _check_file's.
            names: dict[str, str] = {}
            for o in getattr(doc, attr) or []:
                names.setdefault(o.name.upper(), o.name)
            for key, name in names.items():
                if key not in first:
                    first[key] = (name, path)
                    continue
                spelled, where = first[key]
                also = f" (as {spelled!r})" if spelled != name else ""
                problems.append(f"{kind} {name!r} is defined in both {where}{also} and {path}")
    declaring = [path for path, doc in read if _entries(doc)]
    if len(declaring) > 1:
        problems.append(
            f"the model's {VENDOR} entry is in both {declaring[0]} and {declaring[1]}; keep one"
        )
    return problems


def _combine(docs: list[OssieSemanticModel]) -> OssieSemanticModel:
    if len(docs) == 1:
        return docs[0]

    def union(attr: str) -> list | None:
        return [o for d in docs for o in getattr(d, attr) or []] or None

    return docs[0].model_copy(
        update={
            "datasets": union("datasets"),
            "relationships": union("relationships"),
            "metrics": union("metrics"),
            "nonportable_extensions": union("nonportable_extensions"),
            "ai_context": _ai_context(docs),
        }
    )


def _ai_context(docs: list[OssieSemanticModel]) -> str | OssieAIContextObject | None:
    """Every file's root ``ai_context`` as one: instructions joined in file order,
    synonyms and examples united. A string when no file has the object form."""
    objects = [d.ai_context for d in docs if isinstance(d.ai_context, OssieAIContextObject)]
    texts = [t for d in docs if (t := _instructions(d.ai_context))]
    joined = "\n\n".join(texts) or None
    if not objects:
        return joined

    def united(attr: str) -> tuple[str, ...] | None:
        return tuple(dict.fromkeys(v for o in objects for v in getattr(o, attr) or ())) or None

    return OssieAIContextObject(
        instructions=joined, synonyms=united("synonyms"), examples=united("examples")
    )


def _instructions(ai) -> str | None:
    return ai.instructions if isinstance(ai, OssieAIContextObject) else ai


_NAMED = (("dataset", "datasets"), ("metric", "metrics"), ("relationship", "relationships"))


def check_model(doc: OssieSemanticModel) -> list[str]:
    """Semantic checks beyond the schema. Returns human-readable problems."""
    return _check_file(doc) + _check_whole(doc)


def _check_file(doc: OssieSemanticModel) -> list[str]:
    """What holds for one file on its own, so load_model can name the file."""
    problems: list[str] = []
    # The SDK admits only its schema's version, so this holds unless it widens
    # the field again; test_model.py checks the two constants agree.
    if doc.version != SUPPORTED_VERSION:
        problems.append(
            f"unsupported version {doc.version!r}; this build supports {SUPPORTED_VERSION!r}"
        )
    problems += _repeated_in_a_list(doc)
    # Per file, so a problem names its file; _clashes refuses an entry in two files.
    problems += _extension(doc)[1]
    return problems


def _check_whole(doc: OssieSemanticModel) -> list[str]:
    """What needs every file: references resolve across them."""
    problems: list[str] = []
    datasets = {d.name: d for d in doc.datasets}

    # Keys and relationship columns name fields of their dataset, not columns of
    # its source (spec, "Name Resolution"); a field says which column it reads.
    for d in doc.datasets:
        problems += _extension(d)[1]
        for f in d.fields or []:
            problems += _dialect_check(f"field {d.name}.{f.name}", f.expression)
        for m in d.metrics or []:
            name = f"{d.name}.{m.name}"
            problems += _dialect_check(f"metric {name!r}", m.expression)
        keys = [
            ("primary_key", d.primary_key or []),
            *(("unique_keys", k) for k in d.unique_keys or []),
        ]
        for which, key in keys:
            problems += [f"dataset {d.name!r}: {which} {p}" for p in _unknown_fields(key, d)]
            # Spec, "Datasets": a key names each field once; the SDK compares as written.
            problems += [
                f"dataset {d.name!r}: {which} names field {n!r} more than once "
                "(names compare without case)"
                for n in _repeats(key)
            ]

    for m in doc.metrics or []:
        problems += _dialect_check(f"metric {m.name!r}", m.expression)
    problems += _repeated_in_a_dataset(doc)
    problems += question_name_problems(doc)

    for r in doc.relationships or []:
        if len(r.from_columns) != len(r.to_columns):
            problems.append(
                f"relationship {r.name!r}: from_columns and to_columns differ in length"
            )
        for side, ds_name, cols in (
            ("from", r.from_dataset, r.from_columns),
            ("to", r.to, r.to_columns),
        ):
            if ds_name not in datasets:
                problems.append(
                    f"relationship {r.name!r}: {side} dataset {ds_name!r} does not exist"
                )
                continue
            problems += [
                f"relationship {r.name!r}: {side}_columns {p}"
                for p in _unknown_fields(cols, datasets[ds_name])
            ]

    # Nothing reads an entry anywhere else; its author expects an effect that never comes.
    elsewhere = [
        *((f"field {d.name}.{f.name}", f) for d in doc.datasets for f in d.fields or []),
        *((f"metric {name!r}", m) for name, m, _ in all_metrics(doc)),
        *((f"relationship {r.name!r}", r) for r in doc.relationships or []),
    ]
    for what, node in elsewhere:
        if _entries(node):
            problems.append(
                f"{what}: a {VENDOR} entry in nonportable_extensions is read on the model and "
                "datasets only"
            )
    return problems


def _repeated_in_a_list(doc: OssieSemanticModel) -> list[str]:
    """Datasets, model metrics or relationships that repeat a name."""
    problems: list[str] = []
    for kind, attr in _NAMED:
        problems += _duplicates(kind, [o.name for o in getattr(doc, attr) or []])
    return problems


def _repeated_in_a_dataset(doc: OssieSemanticModel) -> list[str]:
    """Fields and the dataset's metrics share one namespace (spec, "Metric Scoping")."""
    problems: list[str] = []
    for d in doc.datasets:
        names = [f.name for f in d.fields or []] + [m.name for m in d.metrics or []]
        problems += _duplicates(f"field or metric in dataset {d.name!r}", names)
    return problems


def name_problems(doc: OssieSemanticModel) -> list[str]:
    """Names a question cannot tell apart: ``question_name_problems`` and the names that
    repeat within a list or a dataset, which ``check_model`` reports as it reads a file.
    The planner calls it: a model built in Python skips ``check_model``, and the later
    of two metrics, or a metric over a field, of one name would win."""
    return _repeated_in_a_list(doc) + _repeated_in_a_dataset(doc) + question_name_problems(doc)


def question_name_problems(doc: OssieSemanticModel) -> list[str]:
    """Metrics and fields a question cannot tell apart. A name has no quoting, so a dot
    in a dataset's or metric's name lets two metrics share one question name: dataset
    ``a``'s metric ``b.c`` and dataset ``a.b``'s metric ``c`` are both ``a.b.c``, as
    are the model's metric ``a.b`` and dataset ``a``'s metric ``b``. The model's metric
    ``a.b`` also shares its name with dataset ``a``'s field ``b``, which a filter or an
    ``order_by`` would read instead. Names resolve case-insensitively. Two metrics of
    one scope are ``_duplicates``' to report."""
    groups: dict[str, dict[str | None, str]] = {}
    spelled: dict[str, str] = {}  # the first spelling met of each name
    for name, m, d in all_metrics(doc):
        spelled.setdefault(name.upper(), name)
        scope = d.name.upper() if d else None
        who = f"dataset {d.name!r} metric {m.name!r}" if d else f"the model's metric {m.name!r}"
        groups.setdefault(name.upper(), {}).setdefault(scope, who)
    for d in doc.datasets:
        for f in d.fields or []:
            key = f"{d.name}.{f.name}".upper()
            # The model's metric only: a field against a metric of its own dataset is
            # checked with the dataset's names.
            if None in groups.get(key, {}):
                groups[key][f"field {key}"] = f"dataset {d.name!r} field {f.name!r}"
    problems = []
    for key, scopes in groups.items():
        if len(scopes) < 2:
            continue
        *rest, last = scopes.values()
        both = "both" if len(scopes) == 2 else "all"
        problems.append(
            f"{', '.join(rest)} and {last} are {both} asked for as {spelled[key]!r}; "
            "names compare without case, so rename one"
        )
    return problems


def all_metrics(doc: OssieSemanticModel) -> list[tuple[str, OssieMetric, OssieDataset | None]]:
    """Every metric with the name a question gives it and the dataset that declares
    it: a model's metric by its own name with None, a dataset's as ``dataset.metric``
    (spec, "Metric Scoping")."""
    return [
        *((m.name, m, None) for m in doc.metrics or []),
        *((f"{d.name}.{m.name}", m, d) for d in doc.datasets for m in d.metrics or []),
    ]


def overrides(ds: OssieDataset) -> dict:
    """The dataset's CLICKHOUSE entry, parsed; {} without one. Keys: dedup ("final" |
    "none"); without it, FINAL where the source keeps row versions. Raises ``ModelError``
    for an entry check_model() refuses: an ``OssieSemanticModel`` built in Python skips it."""
    data, problems = _extension(ds)
    if problems:
        raise ModelError(problems)
    return data


def time_zone(doc: OssieSemanticModel) -> str:
    """The zone of the model's dates and wall-clock times, from its CLICKHOUSE entry;
    UTC without one. CURRENT_DATE is the date there, and a timestamp literal without
    an offset is read there. Raises ``ModelError`` like overrides()."""
    data, problems = _extension(doc)
    if problems:
        raise ModelError(problems)
    return data.get("time_zone", DEFAULT_TIME_ZONE)


def reads_source(ds: OssieDataset) -> bool:
    """Whether ``source.column`` in a metric of ``ds`` names a column of its source:
    unless ``ds`` declares a field named ``source``, which the name then refers to
    (spec, "Metric Scoping")."""
    return all(f.name.upper() != SOURCE_QUALIFIER for f in ds.fields or [])


def declared_keys(ds: OssieDataset) -> list[list[str]]:
    """The primary key and unique keys of ``ds``, empty ones dropped."""
    return [k for k in [ds.primary_key, *(ds.unique_keys or [])] if k]


def covers_key(columns: list[str], ds: OssieDataset) -> bool:
    """Whether ``columns`` include a primary or unique key of ``ds``: then no two
    rows share their values (any superset of a unique key is unique too)."""
    cols = {c.upper() for c in columns}
    return any(cols >= {c.upper() for c in k} for k in declared_keys(ds))


@dataclass(frozen=True)
class Step:
    """A relationship crossed in one direction (spec, Layer 3 section 4): from ``from`` to
    ``to`` when its declared cardinality is ManyToOne (the default) or OneToOne, from
    ``to`` to ``from`` when it is OneToMany or OneToOne. The planner walks steps, never
    relationships: ``start`` and ``end`` are the datasets the step joins, and the
    columns are the relationship's, each on the side it belongs to, as the model writes
    them. ``problem`` is why it cannot be joined, None when it can."""

    relationship: OssieRelationship
    forward: bool  # from `from` to `to`
    problem: str | None = None

    @property
    def name(self) -> str:
        return self.relationship.name

    @property
    def cardinality(self) -> OssieCardinality:
        return declared_cardinality(self.relationship)

    @property
    def start(self) -> str:
        r = self.relationship
        return r.from_dataset if self.forward else r.to

    @property
    def end(self) -> str:
        r = self.relationship
        return r.to if self.forward else r.from_dataset

    @property
    def start_columns(self) -> list[str]:
        r = self.relationship
        return r.from_columns if self.forward else r.to_columns

    @property
    def end_columns(self) -> list[str]:
        r = self.relationship
        return r.to_columns if self.forward else r.from_columns


def declared_cardinality(r: OssieRelationship) -> OssieCardinality:
    return r.cardinality or OssieCardinality.MANY_TO_ONE


def relationship_steps(r: OssieRelationship, datasets: Mapping[str, OssieDataset]) -> list[Step]:
    """The steps ``r`` gives by its declared cardinality, forward first, each with its
    problem; ``datasets`` by upper-cased name, and both of ``r`` in it."""
    cardinality = declared_cardinality(r)
    found = []
    if cardinality != OssieCardinality.ONE_TO_MANY:
        found.append((True, r.to_columns, datasets[r.to.upper()]))
    if cardinality != OssieCardinality.MANY_TO_ONE:
        found.append((False, r.from_columns, datasets[r.from_dataset.upper()]))
    return [
        Step(r, forward, _step_problem(r, forward, columns, end)) for forward, columns, end in found
    ]


def _joinable(doc: OssieSemanticModel) -> tuple[dict[str, OssieDataset], list[OssieRelationship]]:
    """The datasets of ``doc`` by upper-cased name and the relationships a question can
    cross: both datasets are there, and it is no self-relationship (spec, Layer 3
    section 4: it takes no part in paths)."""
    datasets = {d.name.upper(): d for d in doc.datasets}
    return datasets, [
        r
        for r in doc.relationships or []
        if r.from_dataset.upper() in datasets
        and r.to.upper() in datasets
        and r.from_dataset.upper() != r.to.upper()
    ]


def split_steps(doc: OssieSemanticModel) -> tuple[list[Step], list[Step]]:
    """The steps a planner walks, in the model's order, and the ones it set aside. A
    self-relationship gives none. A OneToOne relationship whose one side has a
    problem gives only the other step: one side's missing key does not take away
    the other direction, and the step set aside is returned apart, with its problem,
    for the planner to name when a question needed it. A step that fails and has no
    such partner stays, and the planner refuses a question that crosses it with the
    problem."""
    datasets, relationships = _joinable(doc)
    kept, set_aside = [], []
    for r in relationships:
        found = relationship_steps(r, datasets)
        if len(found) == 2 and sum(s.problem is None for s in found) == 1:
            set_aside.extend(s for s in found if s.problem)
            found = [s for s in found if s.problem is None]
        kept.extend(found)
    return kept, set_aside


def steps(doc: OssieSemanticModel) -> list[Step]:
    """The steps a planner walks, in the model's order (split_steps)."""
    return split_steps(doc)[0]


def _step_problem(
    r: OssieRelationship, forward: bool, columns: list[str], end: OssieDataset
) -> str | None:
    """Why the step that ends at ``end``, joined on ``columns`` of it, cannot be
    joined, or None. Each row where the step starts must match at most one row where it
    ends, which is a key of ``end`` that ``columns`` cover: ClickHouse does not enforce
    one, so nothing else rules out that the join repeats a row
    (docs/decisions/many-to-one.md)."""
    cardinality = declared_cardinality(r)
    side = "to_columns" if forward else "from_columns"
    start = r.from_dataset if forward else r.to
    if cardinality == OssieCardinality.ONE_TO_ONE:
        # Both sides of a OneToOne are one side: each step needs the key of its own end.
        claim = f"can be joined from {start!r} to {end.name!r}"
        refusal = f"is not joined from {start!r} to {end.name!r}"
    elif forward:
        claim, refusal = "is many-to-one", "is not many-to-one"
    else:
        claim, refusal = "is one-to-many", "is not one-to-many"
    if not declared_keys(end):
        problem = (
            f"cannot prove relationship {r.name!r} {claim}: {end.name!r} declares "
            f"no primary_key or unique_keys; declare the key its {side} cover"
        )
    elif not covers_key(columns, end):
        problem = (
            f"relationship {r.name!r} {refusal}: {side} "
            f"{columns} do not cover a primary or unique key of {end.name!r}"
        )
        if cardinality == OssieCardinality.ONE_TO_ONE:
            # A dataset with a primary_key cannot declare another: what it adds is a
            # unique key.
            declare = "a unique_keys entry" if end.primary_key else "the primary_key or unique_keys"
            problem += (
                f"; the relationship declares cardinality {cardinality.value}, so a step "
                f"ends at a key of its end: declare {declare} of {end.name!r} that "
                f"{side} cover"
            )
    else:
        return None
    return problem


def join_problems(doc: OssieSemanticModel) -> list[str]:
    """The problem of every step of every relationship; the planner refuses a question
    that crosses one of these at query time. A self-relationship has none: it gives no
    step, so no question can cross it."""
    datasets, relationships = _joinable(doc)
    return [s.problem for r in relationships for s in relationship_steps(r, datasets) if s.problem]


def _unknown_fields(names: list[str], ds: OssieDataset) -> list[str]:
    declared = {f.name.upper() for f in ds.fields or []}
    return [
        f"{n!r} is not a field of {ds.name!r}{suggest(n, (f.name for f in ds.fields or []))}"
        for n in names
        if n.upper() not in declared
    ]


def suggest(name: str, options) -> str:
    """The nearest known names, for an error about ``name``; empty when none is close."""
    close = difflib.get_close_matches(name, list(options), n=3, cutoff=0.5)
    return f" (did you mean: {', '.join(close)}?)" if close else ""


def _repeats(names: list[str]) -> list[str]:
    """The names that repeat an earlier one, compared case-insensitively."""
    seen: set[str] = set()
    return [n for n in names if n.upper() in seen or seen.add(n.upper())]


def _duplicates(kind: str, names: list[str]) -> list[str]:
    """Names that repeat, compared case-insensitively: that is how they resolve."""
    return [f"duplicate {kind} name {n!r}" for n in _repeats(names)]


def _entries(node) -> list:
    return [e for e in node.nonportable_extensions or [] if e.vendor_name.upper() == VENDOR]


@cache
def _zones() -> frozenset[str]:
    return frozenset(zoneinfo.available_timezones())


def _one_of(*values: str):
    choices = " or ".join(json.dumps(v) for v in values)
    return lambda v: None if v in values else choices


def _zone(v) -> str | None:
    # Exact spelling: ClickHouse matches zone names case-sensitively.
    if isinstance(v, str) and v in _zones():
        return None
    return 'a time zone name such as "UTC" or "America/New_York"'


# Keys of the entry on a dataset and on the model; each check returns None for a
# good value, else what the value must be.
_DATASET_KEYS = {"dedup": _one_of("final", "none")}
_MODEL_KEYS = {"time_zone": _zone}


def _extension(node: OssieDataset | OssieSemanticModel) -> tuple[dict, list[str]]:
    """The CLICKHOUSE entry of a dataset or of the model parsed, and the problems with it."""
    if isinstance(node, OssieDataset):
        where, keys = f"dataset {node.name!r}: {VENDOR} entry", _DATASET_KEYS
    else:
        where, keys = f"model: {VENDOR} entry", _MODEL_KEYS
    entries = _entries(node)
    if not entries:
        return {}, []
    if len(entries) > 1:
        return {}, [f"{where} appears {len(entries)} times in nonportable_extensions; keep one"]
    # An object by the schema; the SDK's loaders refuse a repeated key in it.
    data = dict(entries[0].data)
    known = ", ".join(keys)
    problems = [f"{where}: unknown key {k!r}; known: {known}" for k in data if k not in keys]
    for key, check in keys.items():
        if key in data and (must := check(data[key])):
            problems.append(f"{where}: {key!r} must be {must}, got {_json(data[key])}")
    return ({}, problems) if problems else (data, [])


def _json(value) -> str:
    """``value`` as JSON, for a message; data the SDK freezes (apache/ossie#713) holds
    read-only mappings, which json.dumps does not take."""
    return json.dumps(value, default=lambda v: dict(v) if isinstance(v, Mapping) else str(v))


def expression_choice(expression: OssieExpression) -> tuple[str, str] | None:
    """The dialect and the text of ``expression`` this executor reads, or None if it
    has none; the dialect of the expression's own `sql` is "sql".

    The spec's portable `sql` is the only portable form ("Expression"). Without it, an
    entry in SUPPORTED_DIALECTS, in that order; any other dialect is opaque to Ossie and
    to this executor. An OSSIE_SQL_2026 entry is opaque too, but it was the first choice
    before apache/ossie#868, so an expression without `sql` that has one is not read from
    another entry in its place: the answer would differ from what its author wrote, without
    a word (OSSIE_SQL_2026 `COUNT(DISTINCT x)` beside CLICKHOUSE `uniq(x)`). It has no choice.
    """
    if expression.sql is not None:
        return "sql", expression.sql
    by_dialect = {d.dialect: d.expression for d in expression.nonportable_dialects or []}
    if OSSIE_SQL_DIALECT in by_dialect:
        return None
    return next(((d, by_dialect[d]) for d in SUPPORTED_DIALECTS if d in by_dialect), None)


def dialects_of(expression: OssieExpression) -> str:
    """The dialects of an expression's entries, for a message; an OSSIE_SQL_2026 entry
    comes with what to do about it (apache/ossie#868)."""
    found = sorted(d.dialect for d in expression.nonportable_dialects or [])
    text = ", ".join(found)
    if OSSIE_SQL_DIALECT in found:
        text += f"; the {OSSIE_SQL_DIALECT} entry is opaque, move its text to `sql`"
        if any(d in found for d in SUPPORTED_DIALECTS):
            text += ", the entries beside it are not read in its place"
    return text


def _dialect_check(what: str, expression: OssieExpression) -> list[str]:
    if expression_choice(expression) is not None:
        return []
    found = {d.dialect for d in expression.nonportable_dialects or []}
    if OSSIE_SQL_DIALECT in found and found & set(SUPPORTED_DIALECTS):
        return [f"{what}: no expression in a supported dialect (has {dialects_of(expression)})"]
    return [
        f"{what}: no expression in a supported dialect (has {dialects_of(expression)}; "
        "need sql, or a dialect ANSI_SQL or CLICKHOUSE)"
    ]


def _relevant(errors: list[dict]) -> list[dict]:
    """The errors of a document, without the one a union of the schema adds: a `source`
    that is an object is also checked as a string, and fails that check by being no string;
    one that is not an object is also checked as an object, and fails that too. A dataset
    whose source has a kind that is not 'table' keeps that error alone: the identifier it
    lacks and the keys it has beyond the table's (`sql` of a query source) follow from it."""
    other_kind = {
        err["loc"][:2]
        for err in errors
        if err["loc"][:1] == ("datasets",)
        and err["loc"][2:3] == ("source",)
        and err["loc"][-1:] == ("kind",)
        and err["type"] == "literal_error"
    }
    return [
        err
        for err in errors
        if not (err["loc"][-2:] == ("source", "constrained-str") and isinstance(err["input"], dict))
        and not (err["loc"][-2:] == ("source", "OssieTableSource") and err["type"] == "model_type")
        and not (
            err["loc"][:2] in other_kind
            and err["loc"][2:3] == ("source",)
            and not (err["loc"][-1:] == ("kind",) and err["type"] == "literal_error")
        )
    ]


def _data(text: str, is_json: bool):
    """A document that failed the schema as plain data, for what the messages say of it;
    None when it cannot be read."""
    try:
        # The SDK's loader strips a leading BOM from JSON, so a file that has one loads.
        return json.loads(text.removeprefix("\ufeff")) if is_json else yaml.safe_load(text)
    except (ValueError, yaml.YAMLError):
        return None


def _objects(data, key: str) -> list:
    """The list under ``key`` of a mapping; empty when ``data`` has no such list."""
    found = data.get(key) if isinstance(data, Mapping) else None
    return found if isinstance(found, list) else []


def _name(data) -> str | None:
    """The `name` of a mapping, None unless it is a string with a character in it."""
    name = data.get("name") if isinstance(data, Mapping) else None
    return name if isinstance(name, str) and name else None


def _dataset_names(data) -> list:
    """The `name` of each dataset of a document that failed the schema, to name it in a
    message instead of its index."""
    return [_name(d) for d in _objects(data, "datasets")]


def _namespaces(data) -> list[tuple[str, list]]:
    """The lists of ``data``, a document, whose objects share one namespace, each with what
    a message calls it: those of the model, and each dataset's fields with its metrics."""
    return [
        *((kind, _objects(data, attr)) for kind, attr in _NAMED),
        *(
            (
                f"field or metric in dataset {_name(d)!r}",
                _objects(d, "fields") + _objects(d, "metrics"),
            )
            for d in _objects(data, "datasets")
        ),
    ]


def _repeated_names(data) -> list[str]:
    """The names ``data`` repeats as written, in the words of _repeated_in_a_list and
    _repeated_in_a_dataset; empty when the SDK has no such reason to refuse it."""
    problems: list[str] = []
    for kind, objects in _namespaces(data):
        names = [n for o in objects if (n := _name(o)) is not None]
        if len(set(names)) < len(names):
            problems += _duplicates(kind, names)
    return problems


def _told_apart(data) -> str:
    """``data`` as JSON with each repeat of a name renamed. A value JSON has no form for,
    which the SDK allows in ai_context only, becomes text: nothing checks it there."""
    # A copy, as a YAML alias makes one object two items of a list.
    data = json.loads(json.dumps(data, default=str, skipkeys=True))
    for _, objects in _namespaces(data):
        taken = {_name(o) for o in objects}
        seen: set[str] = set()
        for o in objects:
            if (name := _name(o)) is None:
                continue
            repeat, count = name, 1
            while repeat in seen or (count > 1 and repeat in taken):
                count += 1
                repeat = f"{name} (repeat {count})"
            seen.add(repeat)
            o["name"] = repeat
    return json.dumps(data)


def _named_as_written(doc: OssieSemanticModel, data) -> OssieSemanticModel:
    """``doc``, read from _told_apart(data), with the names ``data`` has."""

    def renamed(objects: list, written: list) -> list:
        return [
            o.model_copy(update={"name": w["name"]}) for o, w in zip(objects, written, strict=True)
        ]

    update = {
        attr: renamed(objects, _objects(data, attr))
        for _, attr in _NAMED
        if (objects := getattr(doc, attr))
    }
    update["datasets"] = [
        d.model_copy(
            update={
                attr: renamed(objects, _objects(w, attr))
                for attr in ("fields", "metrics")
                if (objects := getattr(d, attr))
            }
        )
        for d, w in zip(update["datasets"], data["datasets"], strict=True)
    ]
    return doc.model_copy(update=update)


def _source_problem(err: dict, names: list) -> str | None:
    """A problem of a dataset's `source` as the dataset and what is wrong, or None for
    another error. The path pydantic gives holds the index of the dataset and the names
    of the classes of the SDK's union, which tell a model author nothing."""
    loc = err["loc"]
    if not (len(loc) >= 3 and loc[0] == "datasets" and loc[2] == "source"):
        return None
    index = loc[1]
    name = names[index] if isinstance(index, int) and index < len(names) else None
    who = f"dataset {name!r}" if isinstance(name, str) else f"datasets.{index}"
    rest = tuple(p for p in loc[3:] if p not in ("OssieTableSource", "constrained-str"))
    kind, bad = err["type"], err["input"]
    what = {
        ((), "missing"): "source is missing",
        ((), "string_too_short"): "source is empty",
        ((), "string_type"): "source must be a string, or an object with a kind and an identifier",
        ((), "model_type"): "source must be a string, or an object with a kind and an identifier",
        (("kind",), "literal_error"): f"source kind {bad!r} is not supported, only 'table'",
        (("kind",), "missing"): "source object needs a kind, 'table'",
        (("identifier",), "missing"): "source object needs an identifier, the list of its parts",
        (("identifier",), "too_short"): "source identifier needs at least one part",
        (("identifier",), "list_type"): f"source identifier must be a list of parts, not {bad!r}",
    }.get((rest, kind))
    if what is None and len(rest) == 2 and rest[0] == "identifier" and kind == "string_too_short":
        what = f"source identifier part {rest[1] + 1} is empty"
    if what is None:
        where = ".".join(str(p) for p in ("source", *rest))
        what = f"{where}: {err['msg']}"
    return f"{who}: {what}"


def _format(err: dict, names: list = ()) -> str:
    if err["loc"] == ("version",) and err["type"] == "literal_error":
        # pydantic says only what it expected; say what this build supports.
        return f"unsupported version {err['input']!r}; this build supports {SUPPORTED_VERSION!r}"
    if err["loc"] == () and err["type"] == "model_type":
        # An empty file or a list; pydantic's message names the SDK class.
        return "document: top level must be a mapping"
    if problem := _source_problem(err, list(names)):
        return problem
    loc = ".".join(str(p) for p in err["loc"]) or "document"
    if err["loc"][-1:] == ("custom_extensions",) and err["type"] == "extra_forbidden":
        # The name before apache/ossie#522; the version did not change with it.
        return f"{loc}: renamed nonportable_extensions, with data an object (apache/ossie#522)"
    if err["loc"][-2:] == ("expression", "dialects") and err["type"] == "extra_forbidden":
        # The name before apache/ossie#817; the version did not change with it.
        return f"{loc}: the key 'dialects' was renamed 'nonportable_dialects' (apache/ossie#817)"
    if err["loc"][-3::2] == ("nonportable_extensions", "data") and isinstance(err["input"], str):
        return f"{loc}: must be an object, not a string (apache/ossie#522)"
    return f"{loc}: {err['msg']}"
