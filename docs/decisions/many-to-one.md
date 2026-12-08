# Steps from cardinality, joined on keys

The spec's Layer 3 (apache/ossie#794, section 4) joins along steps. A step
crosses a relationship from `from` to `to` when its declared `cardinality`
is `ManyToOne` (the default when none is declared) or `OneToOne`, and from
`to` to `from` when it is `OneToMany` or `OneToOne`. A path is a sequence of
steps, and a self-relationship gives no step. The planner builds the steps
once from the model (`model.steps`) and walks them: root choice, paths,
joins, semi-joins, stitching and the spine of
[A metric of the one side by the many side](one-side-by-many-side.md) all
read a step's start and end, never a relationship's own `from` and `to`.
The model is never rewritten, and the `ON` of a join uses the columns as the
model writes them, each on its own side.

A step is joined only when the columns on the side where it ends cover the
primary key or a unique key of that dataset. That is what makes a `LEFT
JOIN` safe against fan-out: each row where the step starts matches at most
one row where it ends. The spec asks for no key and takes the declaration
on trust; ClickHouse does not enforce keys, so this executor asks for the
proof.

| Declared | Steps | Key asked on |
| --- | --- | --- |
| absent, `ManyToOne` | `from` to `to` | `to`, covered by `to_columns` |
| `OneToMany` | `to` to `from` | `from`, covered by `from_columns` |
| `OneToOne` | both | each end, by the columns on its side |

A relationship that fails the check is reported by `validate`, and a
question that crosses it is refused with the same message. A `OneToOne`
whose one side fails loses only that step: the other direction stays, so
a missing key on one dataset does not take away the question the other
one answers. When both sides fail, both steps stay and a question that needs
either is refused. `OneToMany` makes `to` the many side, so it is not asked
for a key.

A metric of the dataset a `OneToMany` relationship starts at, by a field
of the dataset it points to, is not a step: `customers` does not join
`visits`. It is answered over a spine by
[the bridge](one-side-by-many-side.md), as the same question is for a
relationship declared from `visits` as `ManyToOne`. The spec's compliance
case `e26_no_step_from_one_side` raises `E_NO_PATH` for it; the answers
beyond Layer 3 ([Answers beyond Layer 3](beyond-layer-3.md)) stay, and
`tests/test_cardinality.py` pins both the absence of the step and the
answer.

Two datasets joined by `OneToOne` each reach the other. The root of a
question is the home of its aggregates (section 5.4), and an aggregate's
home is the dataset it takes arguments from: a `FILTER` that reads the
other dataset does not count (section 5.2). An aggregate whose arguments
read no dataset, `COUNT(*)`, takes the datasets of its `FILTER`, which
names the rows it counts ([Evaluate each aggregate over its own dataset](components.md)). Where no
aggregate reads a dataset, a metric with no column such as
`CURRENT_TIMESTAMP` included, the root is the dataset of the question's
dimension (section 5.6: a filter does not affect the anchor), and one with
dimensions of both has two anchors, which section 5.6 refuses as ambiguous,
and the planner refuses it. With metrics of both, each is answered from its
own dataset and the rows are merged
([Stitch metrics of several facts](stitching.md)). The home or the anchor
is chosen over the other only between datasets joined by `OneToOne` alone:
two relationships of `ManyToOne` between the same pair, or a cycle, stay
ambiguous as they were before `cardinality` was read.

Where the metrics of a question have one home and a `HAVING` aggregates the
other dataset's rows, the metrics decide the root, and the `HAVING` is
refused as it is over a `ManyToOne` relationship: the message names the
filter and the root. A single aggregate that reads both datasets has no home,
and the refusal says so.

The messages for a refused step name the side where it ends: `to_columns`
and `to` for a step from `from`, `from_columns` and `from` for one from
`to`. The wording for a step of `ManyToOne` has not changed, and some of
the planner's refusals still say "many-to-one relationships" for steps:
each step is many-to-one from where it starts.

The spec's change log (spec.md, line 1070 at the vendored commit) says that
consumers that assume `from` is the many side must read `cardinality`. This
executor reads it. Until then it complied by joining a relationship only
when its `to_columns` cover a key of `to`, which kept each `from` row to at
most one `to` row whatever `cardinality` declared.

The spec at the vendored commit describes `to_columns` as an array of field
names in the `to` dataset and asks for no key. Covering, a superset of a key,
is how the reference validator reads a key
(apache/ossie#330), and a superset of a unique key is unique too. It
matters for multi-tenant schemas joined on `(tenant_id, customer_id)`
with the key declared as `customer_id`. Such a join to a single-key
dictionary stays a `LEFT JOIN`: `dictGetOrNull` by the key alone would
ignore the extra columns. The cost is memory: ClickHouse (checked on
26.9) runs a join on more than the dictionary key as a hash join that
loads the whole dictionary, not as a direct key lookup.

Two points are stricter than that validator. A relationship whose columns
on the side where a step ends cover no key is refused, where the validator
only warns. A dataset at the end of a step with no declared key is refused
too, where the validator skips the check: nothing then rules out fan-out.
The model still loads; questions that need such a join fail, and `validate`
reports the relationship.

A row filter on the many side of a step is a semi-join
([Semi-joins for filters on the many side](semi-joins.md)), and metrics of
several facts are stitched ([Stitch metrics of several facts](stitching.md)).
