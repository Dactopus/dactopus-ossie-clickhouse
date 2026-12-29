# Upgrading

To move to a later version, go through the sections of every release in
between, oldest first. A step says what to change in a model, a command
or code that imports the package; an item that starts with "Expect"
names a question that returns another number, so a report built on it
moves. A release not listed here needs only the new version. What each
release changed:
[CHANGELOG.md](https://github.com/Dactopus/dactopus-ossie-clickhouse/blob/main/CHANGELOG.md).

`validate` with `--url` lists every field and metric of a model that the
new version hides, with the reason; run it on each model after an
upgrade.

## Unreleased

- Correct the expressions that Ossie SQL and a `CLICKHOUSE` text now refuse,
  in a field, a metric or a question. Each has a word, a comma or a
  parenthesis missing, which was filled in without a word, so a typo answered
  with what its author may not have meant: check the numbers of a metric that
  is now hidden.
  - `BETWEEN` without `AND`: write `x BETWEEN 1 AND 5`, not `x BETWEEN 1 5`.
  - `CASE` without `THEN`: write `CASE WHEN a THEN b END`, not
    `CASE WHEN a b END`.
  - `FILTER` without `WHERE`: write `SUM(x) FILTER (WHERE x > 0)`, not
    `SUM(x) FILTER (x > 0)`.
  - `PARTITION BY` without a key, `SUM(x) OVER (PARTITION BY)`, which was sent
    as `OVER ()`, one window over all rows: name the key, or write `OVER ()`.
    `OVER` with nothing after it was sent so too.
  - `CAST`, `TRY_CAST`, `EXTRACT`, `TRIM`, `SUBSTRING` or `POSITION` without
    its closing parenthesis: `CAST(x AS INT`.
  - Two values in one argument of a type: `DECIMAL(10 2, 1)`, sent as
    `Decimal(10, 1)`, and `DECIMAL(10 .2)`. Write `DECIMAL(10, 2)`.
  - Two strings side by side, sent as one: `x IN ('a' 'b')` looked for `'ab'`.
    Write `x IN ('a', 'b')`, or `'a' || 'b'` for one string.
  - Two numbers side by side, `x + 10 .5`, sent as `10.5`: write one number, or
    the operator or comma between them.
  - `x NOT NULL`: write `x IS NOT NULL`.
  - `FROM` or `FOR` of `SUBSTRING` with nothing after it,
    `SUBSTRING(s FROM FOR 2)`: write `SUBSTRING(s FROM 1 FOR 2)`.
  - `x IS NOT NOT NULL`: write `x IS NOT NULL`.
  - `a > > 1` and `a < < 1`, and `a >> 1` and `a << 1`, which ClickHouse
    answered with a syntax error: write one sign to compare, or
    `bitShiftRight(a, 1)` or `bitShiftLeft(a, 1)` to shift.
  - A type before a value, `text 'a%'` or `date 1`, sent as a cast: write
    `text = 'a%'`, or `CAST('5' AS INT)`. `DATE '2026-01-31'` and the other
    literals of a date or time stay.
  - `INTERVAL` with two numbers, twice, or with its unit first: write
    `INTERVAL '7' DAY`.
- Compare in each filter that names a number, a text or a date alone, in a
  question and in a metric's `FILTER (WHERE ...)`: write `orders.amount <> 0`,
  not `orders.amount`, which kept the rows with an amount other than 0. In a
  `FILTER`, ClickHouse refused a number of most types.
  Declare `datatype: Boolean` on a flag that a filter names alone; one declared
  `Integer` is refused there. A field without `datatype` is judged by its
  expression and its column in ClickHouse
  ([decision](https://github.com/Dactopus/dactopus-ossie-clickhouse/blob/main/docs/decisions/filter-is-a-condition.md)).
- Give each dataset, relationship, metric and field its own name in an
  `OssieSemanticModel` or `OssieDataset` built in Python: a name written twice
  in one list, or a dataset's metric named as its field, now raises pydantic's
  `ValidationError` as the object is built
  ([apache/ossie#1198](https://github.com/apache/ossie/pull/1198)); the planner
  used to refuse the model. A file is refused with the same messages as before.

## 0.21.0

- Rewrite what Ossie SQL now refuses, in a field, a metric or a question,
  and in an `ANSI_SQL` text, which this executor reads as Ossie SQL.
  Each was accepted before; a `CLICKHOUSE` text is now refused for the
  same forms but `NOT`:
  - A window frame's `EXCLUDE`, in any form (`EXCLUDE CURRENT ROW`,
    `EXCLUDE NO OTHERS`, `EXCLUDE TIES`, `EXCLUDE GROUP`). It used to be
    ignored, so `SUM(x) OVER (ORDER BY k ROWS 2 PRECEDING EXCLUDE CURRENT
    ROW)` summed the current row too and returned a wrong number: expect a
    metric or question that wrote it to be hidden or refused, and check
    the numbers it gave. Write the frame without `EXCLUDE` and, to leave the
    current row out of a `SUM`, subtract the row's own value:
    `SUM(x) OVER (ORDER BY k ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) -
    COALESCE(x, 0)`. A row with no other value in its frame gives 0 there,
    where `EXCLUDE CURRENT ROW` gives NULL.
  - A list with an element left out: `x IN (,1, 9)`, `COALESCE(x,,,9)`,
    `CAST(x AS DECIMAL(,2))`, `PARTITION BY ,y`, or with a comma and nothing
    after it: `COALESCE(x, )`, `x IN (1,)`, `PARTITION BY y, ORDER BY x`.
    It was sent without the comma and the element, so a metric answered
    with what its author did not write: check its numbers. Remove the extra
    comma. In a `CLICKHOUSE` text `(1,)` is a tuple of one element: write it
    `tuple(1)`, as `(1)` is the number.
  - A window frame with a bound missing: `ROWS`, `ROWS BETWEEN 1
    PRECEDING`, `ROWS 1 PRECEDING AND`. The last two were sent as frames
    that end at the current row; a bare `ROWS` was sent and the server
    refused it. Write both bounds,
    `ROWS BETWEEN 1 PRECEDING AND CURRENT ROW`, or the shorthand
    `ROWS 1 PRECEDING`.
  - A named window, `OVER w` or `OVER (w ORDER BY x)`: no question has a
    `WINDOW` clause to define it, and the server refused it. Write the
    window inside `OVER (...)`.
  - `NOT` as an operand, `x = NOT a`, `1 + NOT a`, `x IN (NOT a)`:
    parenthesize it, `x = (NOT a)`. `x = NOT a` was sent as `x = (NOT a)`,
    as meant. A `CLICKHOUSE` text keeps it, read as ClickHouse reads it.
  - The empty name `""`, which the server refused: write the name between
    the quotes.
- Rewrite a slice or two indexes in a `CLICKHOUSE` text, `tags[1:2]`,
  `[1:2]` or `tags[1,2]`, which ClickHouse has no syntax for: the text was
  accepted and the server refused every query that read it, and now the
  field or metric is hidden with the reason. Write `arraySlice(x, offset, length)`,
  whose offset counts from 1, for a slice, and `x[i][j]` for element `j` of
  element `i`.
- Expect the `CLICKHOUSE` text of a field or metric with an integer
  subscript, `tags[1]`, `tags[-1]`, `splitByChar(',', s)[1]`, `[1, 2][1]`,
  to be accepted and counted from 1 as written, as ClickHouse counts. It was
  refused. A subscript directly on `array(...)` is still refused: write
  `arrayElement(array(1, 2), 1)`. Ossie SQL still refuses `x[i]`, and the
  advice for an integer index is `arrayElement(x, i + 1)`, as in 0.20.0 (the
  index counted from 0 there).
- The lower bound of `sqlglot` is now 30.41. A tool that pins SQLGlot below
  30.41 needs an older release of this package.
- An answer with no rows now has its `columns` and `types`, those of the
  same question with rows: `Result.columns` and `Result.types` were empty.
  The executor asks the server for them (`DESCRIBE TABLE` of the query),
  so a caller that handled an empty list for them can drop that case.

## 0.20.0

- Expect a relationship that declares `cardinality: OneToMany` to be joined
  from `to` to `from`, as the spec's Layer 3 defines a step
  ([apache/ossie#794](https://github.com/apache/ossie/pull/794)). It was
  refused unless `to_columns` covered a key of `to`; such a relationship,
  really one to one, now joins only from `to` to `from`, so declare it
  `OneToOne` to keep the join from `from` to `to`. A question for the `to`
  dataset's metric by a field of
  `from` now answers with a `LEFT JOIN` from `to`.
  `from` never joins `to`: a metric of `from` by a field of `to` is
  answered as it is for a relationship declared from `to` as `ManyToOne`.
  The key is now asked on `from`: `from_columns` must cover its primary or
  unique key, and `validate` names `from_columns` and `from` when they do
  not. A key on `to` is no longer asked for.
- Expect a relationship that declares `cardinality: OneToOne` to be joined
  from `to` to `from` as well as from `from` to `to`. Each direction needs
  its end to have a key that its columns cover: `to_columns` for the step to
  `to`, `from_columns` for the step to `from`. `validate` reports a
  direction that has none, and only that direction is lost. A question
  starts from the dataset its aggregates take arguments from; a `FILTER` that
  reads the other dataset does not move it, except for `COUNT(*)`, which has
  no argument and counts the rows of the dataset its `FILTER` reads. Where no
  aggregate reads a dataset, the question starts from the dataset of its
  dimension: a metric that reads no column (`CURRENT_TIMESTAMP`) by
  `profiles.tier` with a filter on `customers` starts from `profiles`. One
  with dimensions of both datasets and no aggregate that reads a dataset is
  refused as ambiguous: add a metric of one of them. The step from `to` to `from` can give `from` a second path,
  and a question that could use either is now refused as ambiguous, even if
  one path is shorter (spec section 4). A model that relates `orders` to
  `customers` and also `orders` to `profiles`, with `profiles` one to one
  with `customers`, gives `orders` two paths to `customers`: `orders` by a
  field of `customers` is refused, and the message names the step that runs
  from `to` to `from`.
- Read `validate` messages for `OneToMany` and `OneToOne` relationships
  anew: they name the side where a step ends and the columns that must
  cover its key, and no longer say that the executor joins only from `from`
  to `to`. A relationship without `cardinality`, or with `ManyToOne`, is
  checked and reported as before. A relationship from a dataset to itself is
  no longer checked, since no question crosses it.
- Replace the Ossie SQL text of a field or metric that calls a server
  function named `metric` with a `CLICKHOUSE` one, or rename the
  function: the spec reserves the name `METRIC` in Ossie SQL, so such a
  field or metric is hidden, with every metric and question over it, and
  `validate` names it. A `CLICKHOUSE` text is read only when the
  expression has no `sql`, no `ANSI_SQL` text and no `OSSIE_SQL_2026` entry.
  A field, a metric or a column named `metric` is not affected.
- Name the metric in a question that calls a server function `metric(...)`
  in a filter or in a metric expression: it was sent to ClickHouse and
  answered, and is now refused. A question writes Ossie SQL only.
- Rename the `dialects` key of an expression to `nonportable_dialects` in
  a model, as Ossie 0.3.0 does
  ([apache/ossie#817](https://github.com/apache/ossie/pull/817)): a model
  with the old key does not load, and the message names the expression by
  its position, such as `datasets.0.fields.0.expression.dialects`, and the
  new key.
- Rewrite what Ossie SQL no longer reads, because the spec's grammar has
  none of it ([apache/ossie#841](https://github.com/apache/ossie/pull/841)),
  in a field, a metric or a question, and in an `ANSI_SQL` text, which this
  executor reads as Ossie SQL:
  - `x::type` as `CAST(x AS type)`.
  - `ARRAY[1, 2]` and `[1, 2]` as `array(1, 2)`, and `x IN [1, 2]` as
    `x IN (1, 2)`.
  - `{...}` as `map(key, value)`.
  - `x[i]` as `arrayElement(x, i)`, adding 1 to an index that is an
    integer constant: `x[i]` counted from 0 here and `arrayElement`
    counts from 1, so `tags[1]`, the second element, is
    `arrayElement(tags, 2)`, and no question returns another number. A
    column, an expression or a Map key stays as written: `tags[n]` as
    `arrayElement(tags, n)`, `m['color']` as `arrayElement(m, 'color')`.
  - `COUNT(DISTINCT *)` as `COUNT(DISTINCT a, b, ...)` with the columns it
    stands for, never `COUNT(*)`, which counts repeats; another `*`
    outside `COUNT(*)` (`COUNT(t.*)`, `myfn(*)`) as `COUNT(*)` or the
    columns by name.
  - `x LIKE ... ESCAPE ...` in a question as a test for the text as
    written, where a `%` or `_` stands for itself: `x = 'text'`,
    `CONTAINS(x, 'text')`, `STARTSWITH(x, 'text')` or
    `ENDSWITH(x, 'text')`.

  A field or metric can keep `x LIKE ... ESCAPE ...`, an array literal
  such as `[1, 2]` or `x IN [1, 2]`, `COUNT(DISTINCT *)`, and `x[i]` with
  a column, an expression or a Map key as the index, in a `CLICKHOUSE`
  text of the expression. `x[i]` with an integer constant index cannot:
  ClickHouse counts from 1, and this executor would send `x[i + 1]`.
  `{...}` cannot, because this executor would rewrite it. Remove the
  expression's `sql` when you add the `CLICKHOUSE` text: `sql` is read
  first, and the `CLICKHOUSE` text only without it. A field or metric that
  writes one of these is hidden, with every metric and question over it,
  and `validate` names it; a question that writes one is refused, and has
  no `CLICKHOUSE` text to move it to. A `CLICKHOUSE` text is not affected.
  `COUNT(*)`, with `FILTER` or `OVER`, stays.
- Build a model in Python with
  `dactopus_ossie_clickhouse._vendor.ossie.OssieSemanticModel`, as
  `load_model` does: `OssieDocument` is now a base class without `name`
  and `datasets`, so building it with either fails with "Extra inputs are
  not permitted".
- Pass a tool of the MCP server only the arguments it takes: a call with
  another key (`filter` for `filters`, `dimension`, `order`) was answered
  as if the key were absent, and is now refused with an error that names
  the key and lists the arguments the tool takes. A tool that takes none,
  `list_model`, ignores a key a client adds.
- Rename one of two metrics that a question names alike, or a model's
  metric named like a dataset's field: a dot in a dataset's or metric's
  name let dataset `a`'s metric `b.c` and dataset `a.b`'s metric `c` both
  be `a.b.c`, and the later one silently replaced the other; the model's
  metric `a.b` and dataset `a`'s field `b` are both `a.b`, and a filter or
  an `order_by` on `a.b` read the field. Such a model no longer loads, and
  the message names both; `Executor` and `Planner` refuse one built in
  Python with `model_validate` the same way, as they do two names that
  differ only in case.
- Fix a model that Ossie 0.3's stricter schema refuses, if it loaded
  before: a key that names a field twice (`primary_key: [id, id]`) and a
  `nonportable_extensions` `data` value that JSON cannot represent, such
  as a YAML date (`since: 2026-01-01`; quote it). The message says where
  the key or the value is. This executor also refuses `[id, ID]`: names
  compare without case, so it names one field twice, which the schema
  does not check.
- Expect `GREATEST` and `LEAST` to return NULL when any argument is NULL,
  as the spec defines them. ClickHouse's own `greatest` and `least` skip a
  NULL, so a field or metric over a column with NULLs returned the larger
  of the other arguments, and now returns NULL: a sum or an average over it
  counts fewer rows. To keep skipping a NULL, write the choice out, such as
  `GREATEST(COALESCE(a, b), COALESCE(b, a))`. A `CLICKHOUSE` text that
  calls `greatest` or `least` is refused, since it would return what the
  `sql` text does not, unless every argument is a literal that is not NULL
  (`greatest(1, 2)`).
- Drop the schema from a source of three parts: `tpcds.public.store_sales`
  becomes `tpcds.store_sales`. ClickHouse has a database and a table and no
  schema level, and the middle part was dropped silently, so a model
  written for another warehouse read a table it did not name. A dataset
  with such a source is now hidden, with every metric and question over it.
  `validate`, with or without `--url`, names each such dataset on a line of
  its own and says which table to write (`tpcds.store_sales`); a source with
  four parts is named the same way. Without `--url` it used to print `ok`
  for such a model. `--url` also names every dataset when none is readable,
  not the first. `validate` exits 1 without `--url` for the other sources
  no question can read as well: a string with `;`, `--` or `/*` outside
  quotes, or a backslash, which the planner reads as a query and refuses,
  and an object whose kind is not `table`, such as `kind: query`. It used
  to print `ok` for a string of the first kind.
- Move an expression written in an `OSSIE_SQL_2026` entry of
  `nonportable_dialects` to `sql`: the vendored Ossie schema no longer has
  that dialect, so the entry is opaque to this executor, as any dialect it
  does not read. An expression with no `sql` and such an entry is refused
  when the model loads, whatever else it has, and the message says to move
  the entry's text to `sql`. An `ANSI_SQL` or `CLICKHOUSE` text beside the
  entry is not read in its place: the entry was read first, so that text
  could answer differently (`COUNT(DISTINCT x)` beside `uniq(x)` was exact
  and would have become approximate). An entry beside an `sql` is ignored,
  as before. An expression with no `sql`, `ANSI_SQL` or `CLICKHOUSE` text
  is refused too, and the message lists the dialects it has.
- Write the part of `DATEDIFF` as one of `year`, `quarter`, `month`, `week`,
  `day`, `hour`, `minute` or `second`, without quotes, as the spec defines
  it. Any other part was sent to ClickHouse's `dateDiff` and answered when
  the server took it (`millisecond`, `'day'`, `d`, `yy`, `wk`); a field or
  metric that writes one is now hidden, with every metric and question over
  it, and `validate` names it. A question that writes one is refused. For
  elapsed time in a smaller unit, count `second` and divide. A `CLICKHOUSE`
  text keeps ClickHouse's `dateDiff`.
- Write the part of `DATEADD` and `DATE_TRUNC` as the spec does, one of the
  eight parts of `DATEDIFF`: `DATEADD` takes it without quotes
  (`DATEADD(day, 1, d)`) and `DATE_TRUNC` as a string
  (`DATE_TRUNC('day', d)`), in any case. A part outside the eight
  (`millisecond`, `dd`, `yy`), `DATEADD('day', 1, d)` and
  `DATE_TRUNC(day, d)` were answered, apart from `DATE_TRUNC('dd', d)`,
  which the server refused; a field or metric that writes one is now
  hidden, with every metric and question over it, and `validate` names it.
  A question that writes one is refused. A `CLICKHOUSE` text keeps
  ClickHouse's own `dateAdd` and `dateTrunc`.
- Parenthesize a comparison that is an operand of another, as the spec's
  grammar requires ([apache/ossie#1038](https://github.com/apache/ossie/pull/1038)):
  `(a = b) = c`, `x = (y IS NULL)`, `(x IS NOT NULL) = TRUE`. A chain such as
  `a = b = c`, `x NOT IN (1, 2) = TRUE` or `x IS NOT NULL = TRUE` was read
  from the left; a field or metric that writes one is now hidden, with
  every metric and question over it, and `validate` names it. A question
  that writes one is refused. A `CLICKHOUSE` text may chain, as ClickHouse
  reads it, except a chain that ends in `IS [NOT] NULL` (`x = y IS NULL`):
  ClickHouse reads it as `(x = y) IS NULL` and the executor would send
  `x = (y IS NULL)`, so it is refused, and the message says to parenthesize
  it as meant.
- Write a dataset's `source` as an object where the spec's structured form
  is wanted: `{kind: table, identifier: [analytics, orders]}`. Each part
  is one name, quoted as one identifier, so a dot inside it is part of the
  name, which the string form cannot write unquoted. A string source reads
  as before. A `kind` other than `table` is refused, naming it.
- Expect a `Decimal` in the rows of the MCP server's `query` tool and in
  the tab-separated output of `query` as ClickHouse's `toString` prints
  it: positional, without the trailing zeros of its scale. A
  `Decimal(38, 8)` total of `437953.64000000` now reads `437953.64`, and
  a zero reads `0` where it read `0E-8`. The values are the same; only
  text compared as text changes. `query --json` still writes a number.

## 0.19.0

- Write a field that aggregates outside a window as a metric: a field
  such as `total_amount: SUM(amount)` is hidden, with every metric and
  question over it, and `validate` names it. A filter on it was a
  condition on each group: on orders DE 10, DE 30 and FR 20, `revenue`
  by country with `orders.total_amount > 15` gave DE 40 and FR 20, the
  countries whose total is above 15, and is now refused.
- Write a percentile of a date with `PERCENTILE_DISC`: `APPROX_PERCENTILE`
  over a `Date`, `DateTime` or `String` now fails the query, as the
  other percentiles do; over a `Decimal` it answers, where it failed.

## 0.17.0

- Write `FALSE` for `x IN ()`, and give `SUM(DISTINCT ...)` its
  argument: a field or metric that writes either is hidden.
- Expect `ROUND` of a `Float64` to round a value exactly halfway away
  from zero: `ROUND(2.5)` is 3, was 2; `ROUND(0.125, 2)` is 0.13, was
  0.12. A `d` read from a column keeps ClickHouse's `round`, which rounds
  a `Float64` tie to even.
- Expect `MOD(a, b)` and `a % b` of a `Decimal` to align the scales:
  `MOD(125.50, 7)` on a `Decimal(18, 2)` is 6.5, was 0.06.

## 0.16.0

- Rename `custom_extensions` to `nonportable_extensions` in a model and
  its datasets, and write the entry's `data` as an object:
  `nonportable_extensions: [{vendor_name: CLICKHOUSE, data: {dedup: none}}]`.
  A model in the old form does not load, and the message says what to
  rename.

## 0.15.0

- Change a model's `version` line to `0.3.0.dev0`; a model that declares
  `0.2.0.dev0` is refused. Nothing else in a model changes.

## 0.14.0

- Ask a metric over several datasets, such as TPC-DS
  `customer_lifetime_value`, only by dimensions and filters every one of
  its datasets reaches. By a field of `store`, `date_dim` or `item`, ask
  a metric of `store_sales` instead, such as
  `COUNT(DISTINCT ss_customer_sk)`.
- Rewrite a model's metric refused as mixed: one with an aggregate over
  several datasets (or a `FILTER` on another) next to one over a dataset
  the first does not read, or a metric over several datasets with a
  window function or a column outside every aggregate. Declare the ratio
  on one dataset, or write two metrics. A `COUNT(*) FILTER (WHERE ...)`
  names no dataset and is refused next to an aggregate of another.
- Name a metric in a question's filter in place of a window metric or an
  aggregate written next to a metric over several datasets, and in place
  of a written filter that mixes aggregates of different datasets
  (`SUM(a.x) / COUNT(DISTINCT b.k) > 5`).
- Rename a function called `AGG` in any capitalization; a field, metric
  or column named `agg` is unaffected.
- Put every field of a model's metric inside an aggregate:
  `SUM(orders.amount) * customers.weight` is refused and hidden.
- Give a question with a window metric a dimension: one with nothing
  that groups rows is refused.
- Expect a model's metric whose aggregates read different datasets to
  compute each over its own dataset's rows: on TPC-DS,
  `customer_lifetime_value` divides by all 100,000 customers and is
  52,624.71, was 57,919.73. A filter comparing metrics of different
  datasets is answered over each one's own rows.
- Expect a window's `ORDER BY ... DESC` without `NULLS FIRST | LAST` to
  sort NULL first: `RANK() OVER (ORDER BY d_year DESC)` ranks the rows
  without a year 1, not last.
- Expect a key stored twice on the one side of a relationship to count
  the root's rows once: with customer C1 written twice,
  `orders.total_revenue` by region gives EAST 350, was 650. An
  expression where two copies of a key could give one result
  (`customers.weight > 0 OR orders.amount > 150`) is refused on any data.
  A large table on the one side costs more: 3.0 s against 0.85 s on 10
  million orders.

## 0.13.0

- Import types from `dactopus_ossie_clickhouse._vendor.ossie`, not
  `ossie`: `load_model` returns the package's own copy of apache-ossie,
  and `Executor` refuses a document built with an installed one.

## 0.11.0

- Remove repeated keys (two `name:` lines in one dataset) and empty
  `sql`, `expression`, `dialect` or `vendor_name` values from a model:
  it no longer loads. The last key used to win without a word.
- Expect `SPLIT_PART` of a NULL string, or with a NULL delimiter, to be
  NULL, as in DuckDB; it was `''`, so a count of the parts counted rows
  without one.

## 0.10.1

- Write `LN(x)` or `LOG(10, x)` for `LOG(x)`, which is refused:
  ClickHouse reads it as the natural logarithm, Postgres and DuckDB as
  base 10.
- Remove the arguments a catalog function used to drop without an error,
  or write the function so it keeps them: `REGEXP_LIKE(s, 'iphone', 'i')`
  ran case-sensitive, `MOD(x, y, z)` as `x % y`, and both are refused
  now. Longer forms that mean the same in ClickHouse (`FLOOR(x, 1)`,
  `LTRIM(s, 'ab')`) keep working.
- Expect `REGEXP_EXTRACT(s, 'a(b.)')` to return the whole match, `abc`;
  it returned the capture group, `bc`.
- Expect `LOG(-2, x)` and `LOG(-10, x)` to be NULL; they were `log2(x)`
  and `log10(x)`.

## 0.10.0

- Make `primary_key`, `unique_keys`, `from_columns` and `to_columns` name
  fields of their dataset, not columns of its source: declare a field
  for each. A model whose key or relationship names anything else no
  longer loads. A key or relationship is hidden from a user who cannot
  read one of its fields.
- Pass a `limit` of zero or more; a negative one is refused.

## 0.9.5

- Write `https://` for a server that takes TLS: the scheme decides on
  every port, and an `http://` URL on 443 or 8443 goes without TLS. A URL
  with another scheme, without one (such as `host:8123`) or without a
  host is refused.

## 0.9.4

- Parse a `String` column in the expression of a field declared
  `DateTime`: a string compared with such a field is a `TIMESTAMP`
  literal and fails against a `String`.
- Expect a string compared with a `DateTime` or `DateTimeTz` field to be
  read in the model's zone, not the column's: in a New York store, the
  orders before `'2026-09-01 00:00:00'` are 3, were 2.
- Expect ClickHouse's `today()`, `yesterday()`, `now()` and `now64()`
  without a zone to be read in the model's zone, on a server in another
  zone.

## 0.9.2

- Expect `CURRENT_DATE`, `CURRENT_TIMESTAMP`, `CURRENT_TIME`, timestamp
  literals and string casts to a timestamp without an offset, and
  `DATEDIFF`, to use the model's zone, UTC by default, on a server
  outside UTC. Set the zone in the model's `CLICKHOUSE` entry
  (`time_zone`) to keep the server's.

## 0.9.1

- Expect a NULL key to match nothing in `IN` when the user's profile
  sets `transform_null_in = 1`.

## 0.9.0

- Write ClickHouse's name or the spec's for a function outside the
  spec's catalog: it reaches ClickHouse as written, so `ARG_MAX`,
  `COUNT_IF` and `LEN` no longer become `argMax`, `countIf` and
  `CHAR_LENGTH`.

## 0.8.0

- Fix the `CLICKHOUSE` entry the loader reports: a typo in its key or
  value, text that is not a JSON object, a repeated key, a second entry
  on one dataset or an entry where nothing reads it stops the model. A
  typo used to change silently whether a dataset was read with `FINAL`.
- Rename one of two names that differ only in case (`Revenue` and
  `revenue`): the model does not load. One of the two was unreachable.

## 0.7.1

- Remove `primary_key: []` and `unique_keys: [[]]`: they no longer load.

## 0.7.0

- Fix what the loader reports: an unknown property (a typo such as
  `descriptionn`), a property set to null (omit it), a `version` missing
  or other than `0.2.0.dev0`, or a NaN or infinite number. These used to
  be dropped silently.

## 0.6.0

- Remove the direct relationship or the longer path to a dataset reached
  both ways: such a question is refused as ambiguous, where 0.5.0 joined
  along the direct one.
- Expect a division of a `Decimal` in `Float64`:
  `SUM(refunds.amount) / SUM(orders.amount)` gives 0.0286, was 0.02. A
  division by zero shows NULL instead of failing the query, but inside it
  is infinite, so a positive one passes a filter such as `ratio > 1`.

## 0.5.0

- Run `dactopus-ossie-clickhouse` in place of `ossie-clickhouse`, and
  point an MCP client's configuration at it: the old command is removed.
- Expect a `SUM`, `MIN`, `MAX` or `ANY_VALUE` whose filter matches
  nothing to be NULL; it gave 0. Counts stay 0.

## 0.4.0

The package was renamed from `ossie-clickhouse` to
`dactopus-ossie-clickhouse`.

- Uninstall `ossie-clickhouse` first, then install
  `dactopus-ossie-clickhouse`: both install an `ossie-clickhouse`
  command, and the other order breaks the new one.
- Import `dactopus_ossie_clickhouse`.
- Run `dactopus-ossie-clickhouse`; the old command works in 0.4.x.
- Rename the server in an MCP client's configuration and point it at the
  new command. `OSSIE_CLICKHOUSE_URL` keeps its name.

## 0.3.1

- Write `PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY ...)` for a median
  of a `Date`, `DateTime` or `String` column: `PERCENTILE_CONT` and
  `MEDIAN` refuse them.
- Expect `PERCENTILE_CONT` and `MEDIAN` to be exact and to return
  `Float64`: the median of 100,000 values is 49,999.5, was 49,505, and a
  `Decimal` column no longer gives a `Decimal`.

## 0.3.0

- Generate SQL with `dialect="clickhouse"`: `translate.CLICKHOUSE` is
  removed.

## 0.2.5

- Expect replicated and ClickHouse Cloud `ReplacingMergeTree` tables, and
  `Distributed` tables, materialized views and `Merge` tables over one,
  to be read with `FINAL`: metrics over them counted every stored
  version of a row.

## 0.2.4

- Quote the part of a dataset `source` that holds `--` or `/*` outside
  quotes, if the table is really named so: such a source is refused.

## 0.2.3

- Expect a compound expression under an operator to keep its precedence:
  a metric named in a filter, a computed field inside arithmetic and a
  percentile with an expression as its fraction were read with the
  operators regrouped.

## 0.2.0

- Give each relationship's target a key its `to_columns` cover:
  `validate` fails on a relationship that covers none or whose target
  declares no key.
- Remove `NULLS FIRST | LAST`, window frames the spec does not list, and
  `IGNORE NULLS` on `LAG`, `LEAD` and `NTH_VALUE`: they are rejected.
- Rewrite a metric that aggregates another dataset's rows over the
  root's, such as TPC-DS `store_productivity`, which summed each store's
  staff once per sale, and a bare `COUNT(*)` in a model of several
  datasets: both are refused and hidden.
- Expect NULLs to sort last in both directions: a running total over a
  key with NULLs changes, as ascending order put them first.
- Expect `LAG` and `LEAD` without a default, and `NTH_VALUE` past the
  frame, to return NULL, not 0, and `FIRST_VALUE` and `LAST_VALUE` to
  respect NULLs, on columns that are not Nullable.

## 0.1.1

- Write rewritten functions with the spec's signature, and `EXTRACT` and
  `DATE_PART` with the spec's date parts: longer forms from other
  engines lost arguments, returned other values, and are refused now.
- Key a relationship by `from`, never by the Python name `from_dataset`: the
  vendored Ossie schema refuses `from_dataset:` in a YAML or JSON model
  ("use 'from' instead of the Python field name 'from_dataset'"), and the
  earlier copy loaded it. The same schema refuses a YAML value that JSON
  cannot represent outside the free-form extras of `ai_context`: a
  `!!binary` value in a text field and a `!!set` where a list belongs, such
  as `primary_key: !!set {id}`, loaded before. Write a plain string or a list
  there. A YAML date in an `ai_context` extra still loads.
