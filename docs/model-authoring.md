# Model authoring for ClickHouse

A model for dactopus-ossie-clickhouse is an ordinary Ossie model: the standard's
[specification](https://github.com/apache/ossie) says what goes in it, and
nothing ClickHouse-specific is required. This page lists what the executor
works out on its own, and the few things worth knowing when the target is
[ClickHouse](https://clickhouse.com/docs). The TPC-DS reference model in
[tests/fixtures/tpcds.yaml](../tests/fixtures/tpcds.yaml) is a complete
example once `public.` is dropped from its sources ([Sources](#sources)). What a question across several datasets answers, and what it
refuses, is in [Questions across datasets](questions-across-datasets.md).

- [Sources](#sources)
- [Keys decide which joins are allowed](#keys-decide-which-joins-are-allowed)
- [Metrics on a dataset](#metrics-on-a-dataset)
- [Expressions](#expressions)
- [Time and derived dimensions](#time-and-derived-dimensions)
- [Time zone](#time-zone)
- [Deduplication](#deduplication)
- [Dictionaries](#dictionaries)
- [Names](#names)
- [Several files](#several-files)
- [Descriptions and AI hints](#descriptions-and-ai-hints)
- [Validation](#validation)

## Sources

`source` is `table` or `database.table`. A bare `table` is read in the
connection's database: the one in the URL path
(`http://user:password@host:8123/analytics`), else the ClickHouse user's
default database. Leave the database out when the deployment chooses it,
so one model serves a database per customer, or dev and prod side by side.
`validate --url` and `serve` print the database they read.

A name with a dot, a space or another special character is quoted with
backticks or double quotes, as in SQL: `` `my.db`.`orders` `` or
`"Sales DB".orders`. dbt-clickhouse writes every source quoted, and that
works as is. Unquoted text between dots is taken as the name it spells,
so a table replicated from Postgres as `orders$v2` needs no quotes. A
backslash is not accepted in a source, quoted or not, nor `--`, `/*` or
`;` outside quotes; `validate`, with or without `--url`, names such a source.

`source` is a string, as above, or an object (the spec's structured source):

```yaml
source:
  kind: table
  identifier: [analytics, orders]
```

`identifier` lists the parts, a table or a database and a table, and each
part is one name as stored: a dot, a space or a quote inside it is part of
the name, with no quoting to write. Only `kind: table` is read; another
kind is refused, naming it. A query as a source is not supported.

ClickHouse has a database and a table and no schema level between them, so
a source of three parts, `database.schema.table` or an `identifier` of
three, is refused in both forms, and the error says which table to write
(`tpcds.store_sales` for `tpcds.public.store_sales`): `validate`, with or
without `--url`, reports each such dataset on a line of its own, and a
question that reads it is refused.
Earlier versions dropped the middle part silently, which read a table the
model did not name. Write `database.table`, or the table alone to read the
connection's database.

## Keys decide which joins are allowed

`primary_key`, `unique_keys`, `from_columns` and `to_columns` name fields
of their dataset, not columns of its source (spec, "Name Resolution"); a
name that is not a field is refused when the model loads. A join reads the
columns the fields read: with a field `order_id` whose expression is
`o_orderkey`, `to_columns: [order_id]` joins on `o_orderkey`.

Keys are not decoration: a relationship is joined only when the columns
on the side where the join ends cover (include all fields of) the primary
key or a unique key of that dataset. For a relationship declared from the
fact to the dimension, that is `to_columns` and the dimension. That is
how the planner knows the join is many-to-one and cannot multiply fact
rows; extra fields, such as a `tenant_id` next to the key, only narrow
the match. A dimension dataset without a declared key is unreachable. A
relationship is hidden from a user who cannot read one of its fields,
like a metric that reads one.

A relationship may also be declared from the one side. Its optional
`cardinality` says which side has the key:

- absent or `ManyToOne`: each `from` row matches at most one `to` row. The
  planner joins from `from` to `to`, and `to_columns` must cover a key of
  `to`.
- `OneToMany`: each `to` row matches at most one `from` row. The planner
  joins from `to` to `from`, never the other way, and `from_columns` must
  cover a key of `from`. `to` is the many side and needs no key.
- `OneToOne`: both. The planner joins each way, and each side's columns
  must cover a key of its dataset. A side that does not is reported by
  `validate`, and only that direction is lost.

A relationship `customers` to `visits` on `customer_id`, declared
`OneToMany`, joins like one from `visits` to `customers`: a question for
visits by customer region reads `visits` as the root with a `LEFT JOIN` to
`customers`. `customers` never joins `visits` as a step. A metric of
`customers` by a field of `visits` is answered as before, over a spine
([A metric of the one side by the many side](decisions/one-side-by-many-side.md)).
Of two datasets joined by `OneToOne`, a question starts from the dataset its
aggregates take arguments from. A `FILTER` that reads the other one does not
count, except for `COUNT(*)`, which has no argument and counts the rows of
the dataset its `FILTER` reads. Where no aggregate reads a dataset (a
question with no metric, or a metric with no column), it starts from the
dataset of its dimension, and one with dimensions of both is refused as
ambiguous.

The planner trusts the declared key; ClickHouse does not enforce
uniqueness. In a multi-tenant schema an id is often unique only within a
tenant, and then the key is `[tenant_id, customer_id]`, not
`[customer_id]`. Declared too narrow, it lets a relationship on
`customer_id` alone through, and a root row then matches every customer
with that id. A key declared right but stored twice, such as one customer
written two times, does not multiply the root's rows. What a question
across datasets answers and what it refuses is in
[Questions across datasets](questions-across-datasets.md).

```yaml
datasets:
  - name: item
    source: tpcds.item
    primary_key: [i_item_sk]
relationships:
  - name: store_sales_to_item
    from: store_sales
    to: item
    from_columns: [ss_item_sk]
    to_columns: [i_item_sk]
```

## Metrics on a dataset

A metric that aggregates one dataset may be declared on it, in the
dataset's `metrics` (spec, "Metric Scoping"). Its expression names the
dataset's fields without the dataset, and a question asks for it as
`dataset.metric`:

```yaml
datasets:
  - name: orders
    source: shop.orders
    primary_key: [order_id]
    fields:
      - name: order_id
        expression: {sql: order_id}
      - name: amount
        expression: {sql: amount}
    metrics:
      - name: revenue
        expression: {sql: SUM(amount)}
      - name: order_count
        expression: {sql: COUNT(*)}
```

```bash
dactopus-ossie-clickhouse query model.yaml -m orders.revenue -m orders.order_count \
  -d customers.region -f "orders.order_count > 10" -o "orders.revenue desc"
```

It aggregates the rows of its dataset, `COUNT(*)` included, and the
rules of [Questions across datasets](questions-across-datasets.md) apply
as to any metric of that dataset:
`orders.order_count` by a field of customers counts orders, and
`customers.customer_count` by a field of orders is refused. Filters,
`order_by` and the result's columns name it `orders.order_count` too.

A dataset's fields and metrics share one set of names, so a metric named
like a field of its dataset fails to load. A metric that names a field
of another dataset, its own field as `orders.amount`, a column of its
source without `source.`, or another metric is refused in every question
and reported by `validate`, as apache/ossie's validator refuses it. A
metric over fields of several datasets goes in the model's `metrics`,
which cannot name a dataset's metric either.

A dataset's metric may also read a column of its dataset's `source`,
written `source.column` (spec, "Metric Scoping"), so a column that no
field exposes can still be aggregated:

```yaml
    metrics:
      - name: units
        expression: {sql: SUM(source.quantity)}
```

The query reads the column as it is, under the dataset: `SUM(orders.quantity)`.
The qualifier is case insensitive (`SOURCE.quantity` is the same column),
the column keeps the spelling the expression gives it, and the column wins
over a field of the same name: `source.amount` reads the column `amount`
even when the dataset declares a field `amount` with another expression.
`validate --url` checks the column exists, and a metric over a column the
connected ClickHouse user cannot read is hidden from that user, like a
metric over a field they cannot read. A source column has no `datatype`,
so a plain string compared with one is read in the column's zone, as with
a field without `datatype` ([Time zone](#time-zone)): write
`TIMESTAMP '2026-10-01 00:00:00'` for the model's zone, as in
`COUNT(*) FILTER (WHERE source.created_at >= TIMESTAMP '2026-10-01 00:00:00')`.

`source` is not reserved. A dataset that declares a field named `source`
reads that name as the field, so none of its metrics can read a source
column and `source.column` is refused there. A model's metric, a key and a
relationship never reach source columns: `source.column` in one is refused.

## Expressions

Each field and metric carries its expression in `sql`, the spec's
only portable form, written in OSSIE_SQL_2026, or in `nonportable_dialects`, or both.
`sql` is read first; without it, `ANSI_SQL`, which the spec leaves
opaque and this executor reads as OSSIE_SQL_2026, then `CLICKHOUSE`.
Other dialects are carried and ignored. An `OSSIE_SQL_2026` entry is
opaque like any other
([apache/ossie#868](https://github.com/apache/ossie/pull/868)), but it
used to be read first, so an expression with no `sql` and such an entry is
refused whatever else it has, with an `ANSI_SQL` or `CLICKHOUSE` text
beside it too: the other text could answer differently from the one its
author wrote. `validate` reports it and says to move the text to `sql`;
beside an `sql`, the entry is ignored. Within a field, bare column names are the dataset's own
columns; a field may not reach into another dataset. A model's metrics
reference fields as `dataset.field`.

A `CLICKHOUSE` text is ClickHouse SQL, as a converter writes it with
`--sql-dialect CLICKHOUSE`. It is read where the SQL sent to ClickHouse
is the text as written; `countIf(status = 'paid')`, `uniqExact(user_id)`
and `toStartOfMonth(created_at)` are. Three differences are allowed: the
model's time zone for `now()`, `today()`, `yesterday()`, `CURRENT_DATE`,
`CURRENT_TIMESTAMP` and `dateDiff`; spellings that mean the same, such
as `if()` sent as `CASE`; and a division in `Float64`, which gives a
`Decimal` quotient all its digits where ClickHouse alone would keep the
dividend's scale. A subscript counts from 1 as written: `tags[1]` is the
first element. ClickHouse has no slice (`tags[1:2]`, `[1:2]`) and no two
indexes (`tags[1,2]`), so both are refused: write
`arraySlice(x, offset, length)` and `x[i][j]`. A subscript directly on
`array(...)` is refused too: write `arrayElement(array(1, 2), 1)`. Every
query also makes an aggregate over no rows NULL, as the spec's `SUM` is, so
`sumIf` with no matching row is NULL where ClickHouse alone gives 0;
`countIf` stays 0. A text ClickHouse reads otherwise is refused, and
`validate` names the construct and what to write instead:

| Written for ClickHouse | Write instead |
|---|---|
| `length(s)`, bytes | `OCTET_LENGTH(s)`; `lengthUTF8(s)` for characters |
| `position(s, 'x')` | `position('x' IN s)` |
| `round(x, 2)` | `roundBankers(x, 2)` for a `Float64`; `ROUND` in `sql` for a `Decimal` |
| `a % b` | `modulo(a, b)`, or `MOD` in `sql` |
| `median(x)` | `MEDIAN(x)` in `sql`, exact |
| `greatest(a, b)`, `least(a, b)`, which skip a NULL | `GREATEST` or `LEAST` in `sql`, which return NULL if any argument is NULL |
| `... OVER (ORDER BY d DESC)` | `DESC NULLS LAST` or `DESC NULLS FIRST` |
| a backslash in a string | the expression in `sql`, each backslash once |
| `CAST('...' AS DateTime)` | `toDateTime('...', 'zone')` |
| `CAST(s AS LowCardinality(String))` | `toLowCardinality(s)` |
| `dayofyear(d)`, renamed when sent | `toDayOfYear(d)` |
| `` `order id` `` | `"order id"` |

Ossie SQL reads the spec's grammar and refuses what other dialects add to
it ([apache/ossie#841](https://github.com/apache/ossie/pull/841)). The
refusal says what to write instead:

| Refused in Ossie SQL | Write instead |
|---|---|
| `x::int` | `CAST(x AS INT)` |
| `ARRAY[1, 2]`, `[1, 2]` | `array(1, 2)`, or the expression as a `CLICKHOUSE` text |
| `x IN [1, 2]` | `x IN (1, 2)`, or the expression as a `CLICKHOUSE` text |
| `x[1]`, `x[LENGTH(s)]`, an integer index | `arrayElement(x, 2)`, `arrayElement(x, LENGTH(s) + 1)`: `x[i]` counted from 0 here, `arrayElement` counts from 1, so add 1 to the index; as a `CLICKHOUSE` text, `x[1]` counts from 1, as ClickHouse does |
| `x[n]`, `m['color']`, a column, a Map key or an expression of no integer type as the index | `arrayElement(x, n)`, `arrayElement(m, 'color')` as written, or the expression as a `CLICKHOUSE` text |
| `{'a': 1}` | `map('a', 1)` |
| `x LIKE 'a!%' ESCAPE '!'` | in a field or metric, the expression as a `CLICKHOUSE` text; in a question, a test for the text as written, where a `%` or `_` stands for itself: `x = 'a%'`, `CONTAINS(x, 'a%')`, `STARTSWITH(x, 'a%')` or `ENDSWITH(x, 'a%')` |
| `COUNT(DISTINCT *)` | `COUNT(DISTINCT a, b, ...)` with the columns it stands for, never `COUNT(*)`, or the expression as a `CLICKHOUSE` text |
| `COUNT(t.*)`, `myfn(*)` | `COUNT(*)`, or the columns by name |

A question has no `CLICKHOUSE` text, so its refusal does not offer one. Nor
does the refusal of an expression that a `CLICKHOUSE` text would not
carry: it is offered only where the whole expression is accepted as
written. It is not offered either when the expression has an integer
subscript, which would mean another element there. `x LIKE ... ESCAPE ...`
is then told the test for the text, as in a question.

A field in one dialect may be read by a metric in another: each text
keeps its own reading. `toDateTime('...')` and `date_diff` reach
ClickHouse as written, in the server's zone, as they do from `sql`.
Why: [decisions/clickhouse-dialect.md](decisions/clickhouse-dialect.md).

A model's metric may evaluate a metric of a dataset as
`AGG(dataset.metric)`, so a formula is written once:
`AGG(orders.revenue) / COUNT(DISTINCT customers.id)`. The call gives the
number the dataset's metric gives when a question names it, over that
dataset's rows. It takes one metric of a dataset, written with the
dataset's name, and no `FILTER`, `OVER`, `IGNORE NULLS`, `RESPECT NULLS`
or `WITHIN GROUP`; `SUM(AGG(orders.revenue))
OVER ()` puts a window over it. A model's metric that calls `AGG` on a
field, on another metric of the model or on an expression is reported by
`validate` and hidden, and so is one whose dataset's metric is hidden from
the user. `AGG` in a field or in a dataset's metric is refused the same
way, in every capitalization; a question's filter names the dataset's
metric itself (`orders.revenue > 100`). A field, a metric or a column may
be named `agg`.

The spec reserves the function name `METRIC` as well, in every
capitalization: no expression calls it, and a dataset's metric is the
operand of `METRIC` already (`SUM(amount)`, not `METRIC(SUM(amount))`). A
field or a metric that calls it is reported by `validate` and hidden, and
a question's expression or filter that calls it is refused. The spec
reserves the name in Ossie SQL only: a `CLICKHOUSE` text may call a server
function named `metric`, as it may call any function outside the spec, and
it is hidden if the server lacks it. A field, a metric or a column may be
named `metric`.

The spec's function catalog is translated to ClickHouse. Functions
ClickHouse lacks (`DATEADD`, `DATEDIFF`, `DATE_PART`, `SPLIT_PART`,
`CONTAINS`, `IFF`, `ZEROIFNULL` and others) are rewritten on the syntax
tree; `EXTRACT(DAYOFWEEK ...)` and `DAYOFYEAR` become `toDayOfWeek` and
`toDayOfYear`. Where ClickHouse disagrees with the spec, the spec wins:
`REGEXP_REPLACE` replaces every match, `DAYOFWEEK` is ISO (Monday is 1),
float division by zero and a one-row `STDDEV` come back as NULL, not
`inf` or `nan`.
`DATEDIFF` takes the spec's parts only: `year`, `quarter`, `month`, `week`,
`day`, `hour`, `minute` or `second`, unquoted. `millisecond`, `'day'` and
ClickHouse's abbreviations (`dd`, `yy`) are refused, where `dateDiff` would
answer them; a `CLICKHOUSE` text keeps ClickHouse's own `dateDiff`.
`DATEADD` takes the same eight parts unquoted, and `DATE_TRUNC` takes them as
a string, `DATE_TRUNC('month', d)` in any case (`'MONTH'` too). A part
outside the eight, or written in the other form (`DATEADD('day', 1, d)`,
`DATE_TRUNC(day, d)`), is refused, where ClickHouse would answer
`millisecond`, `dd` or `yy`, or fail on `DATE_TRUNC('dd', d)` only on the
server; a `CLICKHOUSE` text keeps `dateAdd` and `dateTrunc` as ClickHouse
reads them.
Comparisons do not chain ([apache/ossie#1038](https://github.com/apache/ossie/pull/1038)):
`a = b = c`, `x IS NOT NULL = TRUE` and `x NOT IN (1, 2) = TRUE` are refused,
and `(a = b) = c` is written with parentheses. A `CLICKHOUSE` text may chain,
as ClickHouse reads it, except a chain that ends in `IS [NOT] NULL`
(`x = y IS NULL`): ClickHouse reads it as `(x = y) IS NULL`, the executor
sends `x = (y IS NULL)`, and the text is refused with the advice to
parenthesize it as meant.
Subqueries and statements inside an expression are rejected.

A function outside the catalog is sent to ClickHouse as written, with
ClickHouse's own meaning: `toString(x)`, `DAYOFWEEK(d)`, an aggregate
with combinators such as `sumIf(x, c)`, a user-defined function. Only a
connection to the server checks such a call: `query`, `serve` and
`validate --url` hide a field or metric calling a function the server
does not have, matched as ClickHouse matches it (`sumIf`, not `SUMIF`),
and `validate --url` reports it.
The planner treats a call the server lists as an aggregate (`countIf`,
`uniqExact`, `sumIfOrNull`) as one: a filter on it goes to `HAVING`, and
over a joined dataset alone it is refused unless repeats cannot change
it ([Rows that would count twice](questions-across-datasets.md#rows-that-would-count-twice)). Stitched with metrics of other datasets, its value over no
rows is what ClickHouse computes: 0 for `countIf` and `uniq`, NULL for
`sumIf`. Without a server (the `sql` command without `--url`) SQLGlot's
list of ClickHouse aggregates decides instead. That list lacks about
half of ClickHouse's aggregates (`medianExact`, `group_concat`,
`regr_count`, any user-defined one); the `sql` command plans those as
plain functions and does not refuse them over a joined dataset. ClickHouse's parametric form `quantile(0.9)(x)` is not
supported: the expression is reported as one that does not translate.

`PERCENTILE_CONT` and `MEDIAN` are exact, as the spec requires, and hold
every value of the group in memory; `APPROX_PERCENTILE` is the fast
approximate choice for large groups. Like the spec, they accept numbers
only: over a `Date`, `DateTime` or `String` column ClickHouse refuses the
query, and `validate` does not catch it. For a median date, write
`PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY ...)`, which returns one of
the values. `PERCENTILE_DISC` cannot take `OVER`.

Window functions over aggregates (`RANK() OVER (...)`, `LAG(SUM(x))`)
pass through in the same `SELECT`; their `PARTITION BY` and `ORDER BY`
columns are grouping keys and may come from any joined dataset. The spec cannot say which grain a
window metric needs, so the question has to supply the right dimensions.
A question with a window metric needs something to group the rows: a
dimension, or an aggregate outside a window. Without either,
`SUM(x) OVER (ORDER BY k)` would return a row for each row of the data, so
the question is refused. A model's metric cannot read a field outside every
aggregate (`SUM(x) * customer.rate`), even when the question groups by that
field; `validate` reports it.
A window metric cannot be used in a filter (ClickHouse does not allow a
window function in `HAVING`); the planner rejects it with a message.
A filter, and the condition of `FILTER (WHERE ...)`, is a condition: a
number, a text or a date alone (`SUM(amount) FILTER (WHERE amount)`) is
refused, and `validate` reports the metric. Declare `datatype: Boolean` on a
flag a filter may name alone; one declared `Integer` is compared,
`is_paid <> 0`
([decision](decisions/filter-is-a-condition.md)).
An aggregate over aggregates is a window or nothing: `SUM(SUM(x)) OVER ()`
passes, while `AVG(COUNT(x))`, `AVG(SUM(x) OVER ())` and an aggregate in
another's `FILTER (WHERE ...)` are refused in every question and reported
by `validate` (ClickHouse refuses them; foundational semantics,
the merged specification does not define them).
Frames are the spec's: `ROWS` frames that hold the current row and
`RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW`. The `n` of `n
PRECEDING` is a number: ClickHouse takes no column there. Others are
rejected, `EXCLUDE` included (ClickHouse has none), and so is a named window
(`OVER w`). A window's `ORDER BY` takes `NULLS FIRST` or `NULLS LAST`;
without it, NULL is the largest value: last for `ASC`, first for `DESC`
(the spec's rule, "Window ORDER BY NULL Placement").

## Time and derived dimensions

The spec has no time grain and no derived-dimension syntax yet, so declare
what you need as fields:

```yaml
- name: sale_month
  expression: {sql: "DATE_TRUNC('month', ss_sold_date)"}
  dimension: {is_time: true}
- name: price_band
  expression:
    sql: CASE WHEN ss_sales_price < 10 THEN 'low' WHEN ss_sales_price < 100 THEN 'mid' ELSE 'high' END
```

A calendar table with year, month and day columns, as in TPC-DS, works
just as well.

## Time zone

A model whose dates are a store's days names the store's zone, so that
`CURRENT_DATE` is the store's today and `orders.order_date = CURRENT_DATE`
counts today's orders at any hour:

```yaml
version: "0.3.0.dev0"
name: shop
nonportable_extensions:
  - vendor_name: CLICKHOUSE
    data:
      time_zone: America/New_York
datasets: ...
```

Without it the zone is UTC, whatever the server's. In that zone:

- `CURRENT_DATE` is the date, and `CURRENT_TIMESTAMP` and `CURRENT_TIME`
  show its wall clock. `CURRENT_TIMESTAMP` is the same instant in any
  zone, so comparisons and differences with it do not change.
- A timestamp literal without an offset (`TIMESTAMP '2026-10-21 16:00:00'`,
  `CAST('...' AS TIMESTAMP)`) and a string `TO_TIMESTAMP` parses are read
  there. One with an offset (`'2026-10-21 20:00:00+00:00'`) names its
  instant in any zone.
- A plain string compared directly with a field or metric whose
  `datatype` is `DateTime` or `DateTimeTz` (`placed_at < '2026-09-01'`,
  `BETWEEN`, `IN`) is read as such a literal. Without `datatype`, or
  compared with an expression of the field (`toDate(placed_at)`), it is
  read in the column's zone, as ClickHouse reads it: declare `datatype`
  on time fields. Such a field must hold a time: over a `String` column,
  parse it in the field's expression
  (`parseDateTimeBestEffort(created_at)`), or ClickHouse refuses the
  comparison.
- `DATEDIFF` counts day, hour and longer boundaries there, so
  `DATEDIFF(day, MAX(placed_at), CURRENT_TIMESTAMP)` counts the store's
  midnights. ClickHouse miscounts hours and longer between two values in
  different zones unless it is given one.

Otherwise a column keeps its own zone: `CAST(placed_at AS DATE)`,
`DATE_TRUNC` and `HOUR` of a `DateTime('UTC')` column are UTC dates and hours whatever the
model's zone, so store days computed at load time (as dactopus-data-models
builds `order_date`) are the ones that match `CURRENT_DATE`. A string
compared with a field without `datatype` (`placed_at > '2026-10-21 16:00:00'`)
is read by ClickHouse in the column's zone; write `TIMESTAMP '...'` for the
model's. Ossie has no time zone of its own yet.

A model shared by deployments whose data is built in different zones
(dactopus-data-models has one `commerce` model for every store) names
none, or a default, and each deployment gives its own: `--time-zone` on
`validate`, `sql`, `query` and `serve`, else `OSSIE_CLICKHOUSE_TIME_ZONE`,
else the model's entry, else UTC. From Python it is
`load_model(..., time_zone="America/New_York")`.

```bash
dactopus-ossie-clickhouse query commerce.yaml -m orders -f "orders.order_date = CURRENT_DATE" \
  --time-zone America/New_York
```

The zone is an IANA name spelled exactly (`UTC`, `Europe/Berlin`;
not `utc` or `+03:00`), in one file of a model that spans several.
A wrong one is refused before anything runs, and `validate --url` checks
that the server knows the zone in effect.

## Deduplication

Tables with an engine in the
[`ReplacingMergeTree`](https://clickhouse.com/docs/engines/table-engines/mergetree-family/replacingmergetree)
family (`ReplicatedReplacingMergeTree` on a cluster,
`SharedReplacingMergeTree` on ClickHouse Cloud) keep change history and are read with
[`FINAL`](https://clickhouse.com/docs/sql-reference/statements/select/from#final-modifier), so a
metric sees each row once. This is learned from
[`system.tables`](https://clickhouse.com/docs/operations/system-tables/tables), and it looks
through tables that hold no rows of their own:

- a [`Distributed`](https://clickhouse.com/docs/engines/table-engines/special/distributed)
  table, the usual source on a cluster, is read with `FINAL` when its
  table on each shard is such a table;
- a [materialized view](https://clickhouse.com/docs/sql-reference/statements/create/view#materialized-view),
  when the table it writes to is;
- a [`Merge`](https://clickhouse.com/docs/engines/table-engines/special/merge) table,
  when any table it reads is. ClickHouse applies `FINAL` to those and
  reads the rest as they are.

`FINAL` on a `Distributed` table merges versions within each shard, not
across shards: every version of a row must land on the same shard, so
shard by the table's key (for example `Distributed(cluster, shop,
orders_local, cityHash64(order_id))`), not by `rand()`.

The table on each shard must exist on the server the URL points to, and
the connected user must see it, as must the table a materialized view
writes to (reading the view needs no grant on that table). When it is
hidden, or the server is older than ClickHouse 26.6, which does not name
the table a view writes to, this project cannot tell whether the stored
rows keep versions:
the dataset is read without `FINAL`, and `validate --url` names it, but
only when run with the URL of the user who cannot see it, as the MCP
server or analysts connect. When their rights are narrower than yours,
run it with their URL, or say so in the model:

```yaml
- name: orders
  source: shop.orders
  nonportable_extensions:
    - vendor_name: CLICKHOUSE
      data:
        dedup: final
```

`final` adds `FINAL` whatever the engine, an error if the stored rows
are in a plain `MergeTree`. To read a table raw (for example, to count
versions), turn it off per dataset:

```yaml
- name: orders_raw
  source: shop.orders
  nonportable_extensions:
    - vendor_name: CLICKHOUSE
      data:
        dedup: none
```

`nonportable_extensions`, the spec's escape hatch for vendor settings,
with `vendor_name: CLICKHOUSE` (in any case) is the namespace this
project owns. The entry is read on a dataset and on the model, once on
each, and its `data` is an object. A dataset's only key is `dedup`
(`final` or `none`); the model's is `time_zone` ([Time zone](#time-zone)).
Loading the model refuses anything else: an unknown key, another value
(`None`, `null`), a key written twice, a second entry on the dataset or
the model, an entry on a field, a metric or a relationship. A typo would
otherwise change how the dataset is read without an error.

Before apache/ossie#522 the property was `custom_extensions` and `data` a
string holding JSON (`data: '{"dedup": "none"}'`), under the same schema
version. A model in that form is refused with a message that names the
change: rename the property and write `data` as an object.

`FINAL` drops deleted rows only when the engine declares its delete
column, as in `ReplacingMergeTree(version, is_deleted)`. CDC tools that
write the flag as a plain column leave deleted rows in place:
[ClickPipes and PeerDB](https://clickhouse.com/docs/integrations/clickpipes/postgres/deduplication)
create `ReplacingMergeTree(_peerdb_version)` and mark deletes in
`_peerdb_is_deleted`, so a metric over such a table counts deleted rows.
Point the dataset at a view that filters them out:

```sql
CREATE VIEW shop.orders_current AS
SELECT * FROM shop.orders FINAL WHERE _peerdb_is_deleted = 0
```

A view (not a materialized one) holds no versions of its own, so it is read as is.

## Dictionaries

A dataset whose source is a ClickHouse [dictionary](https://clickhouse.com/docs/sql-reference/dictionaries)
with a single key, joined on a field that reads that key, is read with
[`dictGetOrNull`](https://clickhouse.com/docs/sql-reference/functions/ext-dict-functions) and the
join disappears. The key column itself is not a dictionary attribute, so
a field over it is read as the joining column, NULL when the dictionary
has no such key, exactly as the join would answer. This is learned from
[`system.dictionaries`](https://clickhouse.com/docs/operations/system-tables/dictionaries), which the connected user needs a grant
to read; without it the dictionary is joined like a table, which is still
correct, only slower. The same happens when the dictionary's or its
database's name has a dot: `dictGetOrNull` cannot address it.

## Names

Questions resolve names case-insensitively, as the spec requires. The SQL
uses names exactly as the model writes them, because ClickHouse is
case-sensitive: write `source`, keys and columns the way the database
spells them.

## Several files

A model may span several files, such as one per subject area: every
command takes one or more.

```bash
dactopus-ossie-clickhouse serve web_analytics.yaml commerce.yaml
```

Ossie has no way to split a model, so each file is a complete document
(its own `version`, `name` and at least one dataset), and the files are
read as their union. Each is checked on its own for the schema, its
version and repeated names, and a problem there names the file;
references are checked on the whole, so a relationship between two areas
goes in either file. A dataset, metric or relationship name
defined in two files is an error naming both (`Revenue` and `revenue`
are one name, as everywhere in Ossie): two metrics called `revenue` that
compute different things must be renamed, not merged. The model's `name`
and `description` come from the first file; every file's root `ai_context`
reaches agents: instructions joined in file order, synonyms and examples
united. A file given twice is read once.

## Descriptions and AI hints

`description`, `ai_context.synonyms` and `ai_context.instructions` are
what agents see through `list_model`, `search_model` and
`describe_object`. The model's own `ai_context.instructions` also go into
the MCP server's instructions, which agents get before any tool call.
Write there what is true of this model's data; rules for any model, such
as not stating numbers no query returned, are the server's already. An
agent that reads "gross sales" finds `total_sales` only if the synonym is
there. Write them for the reader who does not know the schema.

## Validation

```bash
dactopus-ossie-clickhouse validate model.yaml
dactopus-ossie-clickhouse validate model.yaml --url http://user:password@host:8123
```

Without `--url`: schema, the pinned version (`0.3.0.dev0`), unique names,
relationships that resolve, expressions in a translatable dialect,
joins the planner accepts, and metrics no question can answer (such as
one naming an unknown field, a model's metric with a bare `COUNT(*)`, or
an aggregate over aggregates outside a window). With
`--url`: every source exists, every column a field, key or relationship
uses exists, and the server knows the model's time zone. Run it as a user who can read everything the model names;
run as a restricted user it reports that user's view, not the model's
correctness.
