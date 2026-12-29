# A filter is a condition

`-f "orders.amount"` was answered: ClickHouse takes a number for a
condition, non-zero for true, so the question counted the orders with an
amount. The spec's filter is a boolean expression
(`wide_table_semantics.md`, section 3.4, `E_INVALID_QUERY`; case e32 of
`compliance/wide_table`, `orders.amount` and `CASE WHEN orders.amount > 100
THEN 1 ELSE 0 END`), and `FILTER (WHERE ...)` takes a predicate
(`expression_language.md`). A name alone is more often a condition cut
short than a test for zero, so the filter is refused and the message says
what to write: `orders.amount <> 0`. In `FILTER (WHERE ...)` ClickHouse 26.9
refuses every type but `UInt8` itself, so there the refusal comes earlier and
names the fix.

The rule (`condition.py`) holds for a question's filter, over rows, metrics
and the names a question gives its expressions, for the condition on a part
of an expression, and for a `FILTER` in a model's or a dataset's metric,
which `validate` then reports. Each side of `AND` and `OR`, and what `NOT`
negates, is checked on its own.

Only what is known not to be boolean is refused. In order, the type is:

- the `datatype` a field or metric declares; `Boolean` passes, and
  `Opaque` says nothing;
- the expression of one that declares none: a literal, arithmetic, a cast,
  a function of the spec with one type of result;
- the server's type of the column, when the planner has a connection.

Accepted, because nothing says that they are not conditions:

- a field without `datatype` in a question planned without a server
  (`sql` without `--url`), or whose column is `UInt8` or `Int8`:
  ClickHouse's own comparisons return `UInt8`, and older tables keep flags
  in both;
- a function outside the spec, `toUInt8(orders.amount)`, since
  `system.functions` has no result type;
- `CASE`, `COALESCE` and the like with one branch that is or may be a
  condition: `COALESCE(orders.paid, 0)`.

Not covered: the condition of `CASE WHEN orders.amount THEN ...`, of `IF`,
and the argument of ClickHouse's `countIf` and `sumIf`. They are no filters,
and the server's answer or error stands.
