# Many-to-one inferred from keys

Since apache/ossie#794 the spec has an optional relationship attribute
`cardinality` (`ManyToOne` by default, `OneToMany`, `OneToOne`), read from
`from` to `to`, and informational only. This executor does not read it yet.
A relationship is used only when its `to_columns` cover the primary key or a
unique key of the target, which is what makes a `LEFT JOIN` safe against
fan-out. A row filter on the many
side of a relationship is a semi-join
([Semi-joins for filters on the many side](semi-joins.md)), and metrics
of several facts are stitched
([Stitch metrics of several facts](stitching.md)). A metric of the one
side grouped by a dimension of the many side counts each of its rows
once per group, over a spine of distinct keys ([A metric of the one side by the many side](one-side-by-many-side.md)).
A refused relationship that declares `OneToMany` says so in the message, and
says that this executor joins a relationship only from `from` to `to` as
many-to-one. It is not told to declare a key on `to`, which by the declaration is
the many side. One that declares `OneToOne` is told to declare the key its
`to_columns` cover: `OneToOne` holds `ManyToOne` too (each `from` row matches at
most one `to` row, spec "Cardinality"), which is the join made.

The spec's change log (spec.md, line 1070 at the vendored commit) says that
consumers that assume `from` is the many side must read `cardinality`. This
executor assumes it and still complies: no relationship is joined unless its
`to_columns` cover a primary or unique key of the target, so each `from` row
matches at most one `to` row whatever `cardinality` declares, and no row
repeats. A `OneToMany` relationship that covers a key joins the same way, as its
keys prove it.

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

Two points are stricter than that validator. A relationship whose
`to_columns` cover no key is refused, where the validator only warns. A
target with no declared key is refused too, where the validator skips the
check: nothing then rules out fan-out. The model still loads; questions
that need such a join fail, and `validate` reports the relationship.
