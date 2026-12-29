import re

import pytest
import sqlglot
from clickhouse_connect.driver.exceptions import DatabaseError
from sqlglot import exp

from dactopus_ossie_clickhouse._vendor.ossie import OssieDialectExpression, OssieExpression
from dactopus_ossie_clickhouse.translate import (
    _CATALOG,
    _SIGNATURES,
    ClickHouseText,
    OssieSQL,
    _OssieParser,
    clickhouse_problem,
    convert_format,
    parse,
    passthrough_functions,
    pick_expression,
    rewrite_tree,
    to_clickhouse,
    translate,
)


def dialects(sql: str | None = None, **kw) -> OssieExpression:
    entries = [OssieDialectExpression(dialect=k, expression=v) for k, v in kw.items()]
    return OssieExpression(sql=sql, nonportable_dialects=entries or None)


def test_pick_reads_ansi_sql_and_no_other_dialect_but_clickhouse():
    assert pick_expression(dialects(DAX="x", ANSI_SQL="a")) == "a"
    with pytest.raises(ValueError, match="has DAX"):
        pick_expression(dialects(DAX="x"))


def test_pick_prefers_sql():
    # spec, "Expression": the top-level sql is the only portable form
    assert pick_expression(dialects("s")) == "s"
    assert pick_expression(dialects("s", DAX="x")) == "s"
    assert pick_expression(dialects("s", ANSI_SQL="a")) == "s"


def test_an_ossie_sql_entry_is_opaque():
    # apache/ossie#868: an OSSIE_SQL_2026 entry of nonportable_dialects is opaque like DAX
    assert pick_expression(dialects("s", OSSIE_SQL_2026="o")) == "s"
    # ... but it is not skipped for another entry: that would change the answer unannounced
    for other in ("ANSI_SQL", "CLICKHOUSE"):
        with pytest.raises(ValueError, match="the entries beside it are not read in its place"):
            pick_expression(dialects(OSSIE_SQL_2026="o", **{other: "a"}))
    with pytest.raises(ValueError, match="OSSIE_SQL_2026 entry is opaque, move its text to `sql`"):
        pick_expression(dialects(OSSIE_SQL_2026="o"))


def test_pick_reads_any_dialect_name():
    # a dialect is any string since apache/ossie#617; one we do not read is reported
    assert pick_expression(dialects(MY_ENGINE="x", ANSI_SQL="a")) == "a"
    with pytest.raises(ValueError, match="has MY_ENGINE"):
        pick_expression(dialects(MY_ENGINE="x"))


def test_translate_uses_picked_dialect():
    assert translate(dialects(ANSI_SQL="SUM(x)", DAX="SUM([x])")) == "SUM(x)"


@pytest.mark.parametrize(
    ("ossie", "expected"),
    [
        # parser: spec argument order
        ("DATEDIFF(day, d, d2)", "dateDiff('day', d, d2, 'UTC')"),
        ("DATEADD(month, -1, d)", "DATE_ADD(MONTH, -1, d)"),
        ("DATE_PART('year', d)", "EXTRACT(YEAR FROM d)"),
        # aggregates
        ("VAR_POP(x)", "varPop(x)"),
        (
            "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x)",
            "quantileExactInclusiveOrNull(0.5)(x * 1.0)",
        ),
        ("MEDIAN(x)", "quantileExactInclusiveOrNull(0.5)(x * 1.0)"),
        ("MEDIAN(x - y)", "quantileExactInclusiveOrNull(0.5)((x - y) * 1.0)"),
        (
            "PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY x DESC)",
            "quantileExactInclusiveOrNull(1 - 0.9)(x * 1.0)",
        ),
        (
            "PERCENTILE_DISC(0.9) WITHIN GROUP (ORDER BY x DESC)",
            "if(COUNT(x) = 0, NULL, arrayElement(arrayReverseSort(groupArray(x)), "
            "toUInt64(GREATEST(CEIL(0.9 * COUNT(x)), 1))))",
        ),
        (
            "PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY x) FILTER (WHERE x > 1)",
            "if(COUNT(x) FILTER(WHERE x > 1) = 0, NULL, arrayElement(arraySort(groupArray(x) "
            "FILTER(WHERE x > 1)), toUInt64(GREATEST(CEIL(0.5 * COUNT(x) FILTER(WHERE x > 1)), "
            "1))))",
        ),
        # An aggregate SQLGlot does not know keeps its FILTER.
        ("uniqExact(x) FILTER (WHERE x > 1)", "uniqExact(x) FILTER(WHERE x > 1)"),
        (
            "PERCENTILE_CONT(0.2 + 0.3) WITHIN GROUP (ORDER BY x DESC)",
            "quantileExactInclusiveOrNull(1 - (0.2 + 0.3))(x * 1.0)",
        ),
        (
            "PERCENTILE_CONT(0.5 - 0.2) WITHIN GROUP (ORDER BY x DESC)",
            "quantileExactInclusiveOrNull(1 - (0.5 - 0.2))(x * 1.0)",
        ),
        (
            "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x) OVER (PARTITION BY y)",
            "quantileExactInclusiveOrNull(0.5)(x * 1.0) OVER (PARTITION BY y)",
        ),
        ("APPROX_PERCENTILE(x, 0.5)", "quantileTDigest(0.5)(x * 1.0)"),
        ("APPROX_COUNT_DISTINCT(x)", "uniq(x)"),
        # windows: NULL for a missing row, NULLs respected (ANSI)
        ("LAG(v, 1) OVER (ORDER BY k)", "lag(toNullable(v), 1) OVER (ORDER BY k)"),
        ("LEAD(v, 1, 0) OVER (ORDER BY k)", "lead(toNullable(v), 1, 0) OVER (ORDER BY k)"),
        ("NTH_VALUE(v, 2) OVER (ORDER BY k)", "NTH_VALUE(toNullable(v), 2) OVER (ORDER BY k)"),
        ("FIRST_VALUE(v) OVER (ORDER BY k)", "FIRST_VALUE(v) RESPECT NULLS OVER (ORDER BY k)"),
        ("LAST_VALUE(v) IGNORE NULLS OVER ()", "LAST_VALUE(v) IGNORE NULLS OVER ()"),
        # Without a clause NULL is the largest value (spec, "Window ORDER BY NULL
        # Placement"): DESC says NULLS FIRST, ClickHouse's default already gives ASC.
        ("SUM(v) OVER (ORDER BY k)", "SUM(v) OVER (ORDER BY k)"),
        ("SUM(v) OVER (ORDER BY k ASC)", "SUM(v) OVER (ORDER BY k ASC)"),
        ("SUM(v) OVER (ORDER BY k DESC)", "SUM(v) OVER (ORDER BY k DESC NULLS FIRST)"),
        (
            "SUM(v) OVER (PARTITION BY p ORDER BY k DESC, j, m DESC)",
            "SUM(v) OVER (PARTITION BY p ORDER BY k DESC NULLS FIRST, j, m DESC NULLS FIRST)",
        ),
        (
            "RANK() OVER (ORDER BY SUM(v) DESC)",
            "RANK() OVER (ORDER BY SUM(v) DESC NULLS FIRST)",
        ),
        # A clause is kept as written: NULLS FIRST stays; NULLS LAST is ClickHouse's
        # default both ways and is dropped.
        ("SUM(v) OVER (ORDER BY k NULLS FIRST)", "SUM(v) OVER (ORDER BY k NULLS FIRST)"),
        ("SUM(v) OVER (ORDER BY k DESC NULLS FIRST)", "SUM(v) OVER (ORDER BY k DESC NULLS FIRST)"),
        ("SUM(v) OVER (ORDER BY k NULLS LAST)", "SUM(v) OVER (ORDER BY k)"),
        ("SUM(v) OVER (ORDER BY k DESC NULLS LAST)", "SUM(v) OVER (ORDER BY k DESC)"),
        ("SUM(v) OVER (ORDER BY k ASC NULLS LAST)", "SUM(v) OVER (ORDER BY k ASC)"),
        ("SUM(v) OVER (ORDER BY k ASC NULLS FIRST)", "SUM(v) OVER (ORDER BY k ASC NULLS FIRST)"),
        (
            "SUM(v) OVER (ORDER BY k DESC NULLS LAST, j DESC)",
            "SUM(v) OVER (ORDER BY k DESC, j DESC NULLS FIRST)",
        ),
        # ORDER BY inside WITHIN GROUP is not a window's: it keeps no NULLS clause
        # (the rewrite turns DESC into 1 - p), while the OVER next to it gets the default.
        (
            "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x DESC) OVER (ORDER BY k DESC)",
            "quantileExactInclusiveOrNull(1 - 0.5)(x * 1.0) OVER (ORDER BY k DESC NULLS FIRST)",
        ),
        (
            "LAG(v, 1) OVER (PARTITION BY p ORDER BY k ASC NULLS FIRST, j)",
            "lag(toNullable(v), 1) OVER (PARTITION BY p ORDER BY k ASC NULLS FIRST, j)",
        ),
        # nested rewrites survive a rewrite of the enclosing node
        (
            "FIRST_VALUE(ZEROIFNULL(v)) OVER (ORDER BY k)",
            "FIRST_VALUE(ifNull(v, 0)) RESPECT NULLS OVER (ORDER BY k)",
        ),
        ("DAYOFYEAR(TO_DATE(s))", "toDayOfYear(toDate(s))"),
        # date/time
        # the current date and wall-clock time of the model's zone, UTC by default
        ("CURRENT_TIME", "toTime(now('UTC'))"),
        ("CURRENT_TIMESTAMP", "now('UTC')"),
        ("CURRENT_DATE", "toDate(now('UTC'))"),
        # a timestamp literal is read in it too, not in the server's zone, with its fraction
        ("TIMESTAMP '2024-01-15 10:30:00'", "toDateTime('2024-01-15 10:30:00', 'UTC')"),
        ("TIMESTAMP_NTZ '2024-01-15'", "toDateTime('2024-01-15', 'UTC')"),
        (
            "CAST('2024-01-15 10:30:00.125' AS TIMESTAMP)",
            "toDateTime64('2024-01-15 10:30:00.125', 3, 'UTC')",
        ),
        (
            "TRY_CAST('2024-01-15 10:30:00' AS TIMESTAMP_NTZ)",
            "accurateCastOrNull('2024-01-15 10:30:00', 'DateTime(''UTC'')')",
        ),
        (
            "TRY_CAST('2024-01-15 10:30:00.5+05:30' AS TIMESTAMP)",
            "accurateCastOrNull('2024-01-15 10:30:00.5+05:30', 'DateTime64(1, ''UTC'')')",
        ),
        # a type with a zone reads a string without an offset in the model's zone too
        (
            "CAST('2024-01-15 10:30:00' AS TIMESTAMP WITH TIME ZONE)",
            "toDateTime('2024-01-15 10:30:00', 'UTC')",
        ),
        ("CAST(c AS TIMESTAMP)", "CAST(c AS Nullable(DateTime))"),
        ("DATE '2024-01-15'", "CAST('2024-01-15' AS Nullable(DATE))"),
        ("DAYOFYEAR(d)", "toDayOfYear(d)"),
        # outside the spec: as written, for ClickHouse to resolve
        # (docs/decisions/functions-pass-through.md)
        ("DAYOFMONTH(d)", "DAYOFMONTH(d)"),
        ("DayOfWeek(d)", "DayOfWeek(d)"),
        ("COUNT_IF(x > 1)", "COUNT_IF(x > 1)"),
        ("ARG_MAX(x, s)", "ARG_MAX(x, s)"),
        ("DECODE(x, 1, 'a')", "DECODE(x, 1, 'a')"),
        ("any(x)", "any(x)"),
        ("ANY(x) + 1", "ANY(x) + 1"),
        # the spec's aliases still translate
        ("NVL(x, 0)", "COALESCE(x, 0)"),
        ("CEILING(x)", "CEIL(x)"),
        ("EXTRACT(DAYOFWEEK FROM d)", "toDayOfWeek(d)"),
        ("EXTRACT(DAYOFYEAR FROM d)", "toDayOfYear(d)"),
        # ClickHouse reads it as toMillisecond(ts), the spec's component
        ("EXTRACT(MILLISECOND FROM ts)", "EXTRACT(MILLISECOND FROM ts)"),
        ("TO_DATE('2024-01-15')", "toDate('2024-01-15')"),
        ("TO_DATE('15/01/2024', 'DD/MM/YYYY')", "toDate(parseDateTime('15/01/2024', '%d/%m/%Y'))"),
        (
            "TO_TIMESTAMP('2024-01-15 10:30:00')",
            "parseDateTimeBestEffort('2024-01-15 10:30:00', 'UTC')",
        ),
        ("TO_TIMESTAMP(s, 'YYYY-MM-DD')", "parseDateTime(s, '%Y-%m-%d', 'UTC')"),
        ("TO_CHAR(d, 'YYYY-MM-DD HH24:MI:SS')", "formatDateTime(d, '%Y-%m-%d %H:%i:%S')"),
        # strings
        (
            "SPLIT_PART(s, '-', 2)",
            "if((s IS NULL) OR ('-' IS NULL), NULL, arrayElement(splitByString('-', s), 2))",
        ),
        ("CONTAINS(s, 'a')", "POSITION(s, 'a') > 0"),
        # CONTAINS prints as an operator and stays one operand
        ("CONTAINS(s, 'a') + 1", "(POSITION(s, 'a') > 0) + 1"),
        ("NOT CONTAINS(s, 'a')", "NOT POSITION(s, 'a') > 0"),
        ("-CONTAINS(s, 'a')", "-(POSITION(s, 'a') > 0)"),
        # every operator under another is one operand, except the left one of its kind
        ("a OR b AND c", "a OR (b AND c)"),
        ("a - b - c + d", "(a - b - c) + d"),
        # ESCAPE is ClickHouse's: Ossie SQL refuses it (test_ossie_sql_refuses_vendor_syntax)
        (ClickHouseText("x LIKE 'a!%' ESCAPE '!' AND y"), "(x LIKE 'a!%' ESCAPE '!') AND y"),
        ("REGEXP_COUNT(s, 'a')", "countMatches(s, 'a')"),
        # ClickHouse's log has no base: log2 and log10, else LN(x) / LN(base)
        ("LOG(2, x)", "LOG2(x)"),
        ("LOG(10, x)", "LOG10(x)"),
        ("LOG(3, x)", "(LN(x) * 1.0) / LN(3)"),
        ("LOG(2.0, x)", "LOG2(x)"),
        ("LOG(1e1, x)", "LOG10(x)"),
        ("LOG(-2, x)", "(LN(x) * 1.0) / LN(-2)"),
        # the whole first match, not ClickHouse's first capture group
        ("REGEXP_EXTRACT(s, 'a(b.)')", "regexpExtract(s, 'a(b.)', 0)"),
        ("REGEXP_EXTRACT(s, '(a)(b)', 2)", "regexpExtract(s, '(a)(b)', 2)"),
        # longer forms that reach ClickHouse whole keep working
        ("FLOOR(x, 1)", "FLOOR(x, 1)"),
        ("CEILING(x, 1)", "CEIL(x, 1)"),
        ("LTRIM(s, 'ab')", "TRIM(LEADING 'ab' FROM s)"),
        ("RTRIM(s, 'ab')", "TRIM(TRAILING 'ab' FROM s)"),
        ("CHARINDEX('c', s, 4)", "POSITION(s, 'c', 4)"),
        ("POSITION('c', s, 4)", "POSITION(s, 'c', 4)"),
        ("DATE_TRUNC('day', d, 'Asia/Tokyo')", "dateTrunc('DAY', d, 'Asia/Tokyo')"),
        # conditionals
        ("IFF(x > 1, 1, 0)", "if(x > 1, 1, 0)"),
        ("ZEROIFNULL(x)", "ifNull(x, 0)"),
        ("NULLIFZERO(x)", "nullIf(x, 0)"),
        # untouched: SQLGlot's ClickHouse dialect already handles these
        ("STDDEV(x)", "stddevSamp(x)"),
        ("LENGTH(s)", "CHAR_LENGTH(s)"),
        ("store_sales.ss_ext_sales_price", "store_sales.ss_ext_sales_price"),
        # ClickHouse reads `\` in a quoted name as an escape: doubled, or "a\x41" is aA
        ('"a\\x41"', '"a\\\\x41"'),
    ],
)
def test_to_clickhouse(ossie, expected):
    assert to_clickhouse(ossie) == expected


def test_to_clickhouse_in_the_model_zone():
    zone = "America/New_York"
    assert to_clickhouse("CURRENT_DATE", zone) == "toDate(now('America/New_York'))"
    assert to_clickhouse("TIMESTAMP '2024-01-15 10:30:00'", zone) == (
        "toDateTime('2024-01-15 10:30:00', 'America/New_York')"
    )
    # rewritten twice, as a metric inlined into a filter is: the same
    assert rewrite_tree(rewrite_tree(parse("CURRENT_DATE"), zone), zone).sql("clickhouse") == (
        "toDate(now('America/New_York'))"
    )


@pytest.mark.parametrize(
    ("clickhouse", "expected"),
    [
        ("today()", "toDate(now('America/New_York'))"),
        ("yesterday()", "subtractDays(toDate(now('America/New_York')), 1)"),
        ("now()", "now('America/New_York')"),
        ("now64()", "now64(3, 'America/New_York')"),
        ("now64(6)", "now64(6, 'America/New_York')"),
        # ClickHouse's aliases of today() and now()
        ("curdate()", "toDate(now('America/New_York'))"),
        ("localtimestamp()", "now('America/New_York')"),
        # A zone written is kept.
        ("now('UTC')", "now('UTC')"),
        ("now64(6, 'UTC')", "now64(6, 'UTC')"),
    ],
)
def test_clickhouse_clock_is_in_the_model_zone(clickhouse, expected):
    """today() and now() are the server's zone; answers are the model's (#56)."""
    zone = "America/New_York"
    assert to_clickhouse(clickhouse, zone) == expected
    # rewritten twice, as a metric inlined into a filter is: the same
    assert rewrite_tree(rewrite_tree(parse(clickhouse), zone), zone).sql("clickhouse") == expected


def test_passthrough_functions_are_the_names_outside_the_catalog():
    tree = parse("DAYOFWEEK(TO_DATE(s)) + sumIf(x, ZEROIFNULL(y) > 0) + NVL(x, 0)")
    assert passthrough_functions(tree) == {"DAYOFWEEK", "sumIf"}
    assert passthrough_functions(parse("any(x) + ANY(y)")) == {"any", "ANY"}
    assert set(_SIGNATURES) <= _CATALOG
    # a special syntax would skip the signature check
    assert not set(_SIGNATURES) & set(_OssieParser.FUNCTION_PARSERS)


@pytest.mark.parametrize("name", ["GREATEST", "LEAST"])
@pytest.mark.parametrize("count", [2, 3, 12])
def test_greatest_and_least_take_two_arguments_or_more(name, count):
    """The signature check keeps the typed node, so the NULL rewrite still applies."""
    args = ", ".join(f"c{i}" for i in range(count))
    tree = parse(f"{name}({args})")
    assert isinstance(tree, exp.Greatest if name == "GREATEST" else exp.Least)
    assert to_clickhouse(f"{name}({args})").startswith("CASE WHEN (c0 IS NULL) OR (c1 IS NULL)")


def test_convert_format_tokens():
    assert convert_format("DD MON YYYY, DAY HH12:MI PM 100%") == "%d %b %Y, %W %I:%i %p 100%%"
    assert convert_format("MONTH MM MI") == "%M %m %i"


def test_format_must_be_literal():
    with pytest.raises(ValueError, match="string literal"):
        to_clickhouse("TO_CHAR(d, fmt_col)")


@pytest.mark.parametrize(
    ("ossie", "message"),
    [
        # longer forms from other engines are not the spec's
        ("REGEXP_COUNT(s, 'a', 3, 'i')", r"expected REGEXP_COUNT\(str, pattern\), got 4"),
        ("CONTAINS(s, 'a', 'x')", r"expected CONTAINS\(str, substr\), got 3"),
        ("DAYOFYEAR(d, 1)", r"expected DAYOFYEAR\(date_expr\), got 2"),
        ("SPLIT_PART(s, ',', 1, 2)", r"expected SPLIT_PART\(str, delimiter, part\), got 4"),
        ("TO_CHAR(d, 'YYYY', 'x')", r"expected TO_CHAR\(date_expr, format\), got 3"),
        ("TO_DATE(s, 'YYYY', 'x')", r"expected TO_DATE\(string\[, format\]\), got 3"),
        ("TO_TIMESTAMP(s, 'YYYY', 'x')", r"expected TO_TIMESTAMP\(string\[, format\]\), got 3"),
        ("APPROX_PERCENTILE(x, 0.5, 100)", r"expected APPROX_PERCENTILE\(expr, p\), got 3"),
        ("ZEROIFNULL(x, 5)", r"expected ZEROIFNULL\(expr\), got 2"),
        ("NULLIFZERO(x, 5)", r"expected NULLIFZERO\(expr\), got 2"),
        ("IFF(a, 1, 2, 3)", r"expected IFF\(condition, true_result, false_result\), got 4"),
        ("CURRENT_TIME(3)", r"expected CURRENT_TIME\(\), got 1"),
        # SQLGlot's ClickHouse generator drops the extra arguments of these
        ("REGEXP_LIKE(s, 'a.b', 'i')", r"expected REGEXP_LIKE\(str, pattern\), got 3"),
        ("CURRENT_DATE(1)", r"expected CURRENT_DATE\(\), got 1"),
        ("CURRENT_TIMESTAMP(6)", r"expected CURRENT_TIMESTAMP\(\), got 1"),
        ("DATE_TRUNC('day', d, 'UTC', 1)", r"expected DATE_TRUNC\(part, date_expr\[, zone\]\)"),
        ("LENGTH(s, 'UTF8')", r"expected LENGTH\(str\), got 2"),
        ("LTRIM(s, 'a', 'b')", r"expected LTRIM\(str\[, characters\]\), got 3"),
        ("RTRIM(s, 'a', 'b')", r"expected RTRIM\(str\[, characters\]\), got 3"),
        ("CHARINDEX('a', s, 1, 2)", r"expected CHARINDEX\(substr, str\[, start\]\), got 4"),
        (
            "POSITION('a', s, 1, 2)",
            r"expected POSITION\(substr IN str\) or POSITION\(substr, .*got 4",
        ),
        ("ROUND(x, 1, 2)", r"expected ROUND\(x\[, d\]\), got 3"),
        ("FLOOR(x, 1, 2)", r"expected FLOOR\(x\[, d\]\), got 3"),
        ("CEIL(x, 1, 2)", r"expected CEIL\(x\[, d\]\), got 3"),
        ("CEILING(x, 1, 2)", r"expected CEILING\(x\[, d\]\), got 3"),
        # ClickHouse fails on it
        ("CEIL(x TO DAY)", r"cannot parse"),
        ("MOD(x, 2, 3)", r"expected MOD\(x, y\), got 3"),
        ("REGEXP_EXTRACT(s, 'a', 1, 'i')", r"expected REGEXP_EXTRACT\(str, pattern\[, group\]\)"),
        # LOG(x) is ln in ClickHouse, log10 in Postgres and DuckDB
        ("LOG(x)", r"expected LOG\(base, x\), got 1 .*; write LN\(x\) or LOG\(10, x\)"),
        ("LOG(a, b, c)", r"expected LOG\(base, x\), got 3 argument\(s\)$"),
        ("LOG10()", r"expected LOG10\(x\), got 0"),
        (
            "LAG(v, 1, 0, 2) OVER (ORDER BY k)",
            r"expected LAG\(expr\[, offset\[, default\]\]\), got 4",
        ),
        ("NTH_VALUE(v) OVER (ORDER BY k)", r"expected NTH_VALUE\(expr, n\), got 1"),
        # ClickHouse ignores IGNORE NULLS on these and answers as if respected
        ("LAG(v) IGNORE NULLS OVER (ORDER BY k)", r"IGNORE NULLS is not supported for LAG"),
        ("NTH_VALUE(v, 2 IGNORE NULLS) OVER ()", r"IGNORE NULLS is not supported for NTH_VALUE"),
        ("DATEDIFF(day, a, b, c)", r"expected DATEDIFF\(part, start_date, end_date\), got 4"),
        ("PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x, y)", r"got 2 ORDER BY keys"),
        ("PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY x, y)", r"got 2 ORDER BY keys"),
        ("PERCENTILE_CONT(0.5, 1) WITHIN GROUP (ORDER BY x)", r"got 2 argument"),
        ("MEDIAN(x, 1)", r"expected MEDIAN\(expr\), got 2 argument"),
        ("MEDIAN(DISTINCT x, y)", r"expected MEDIAN\(expr\), got 2 argument"),
        ("PERCENTILE_CONT(0.5)", r"expected PERCENTILE_CONT\(p\) WITHIN GROUP"),
        ("PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY x) OVER ()", r"cannot take OVER"),
        (
            "PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY x) FILTER (WHERE x > 1) "
            "OVER (PARTITION BY y)",
            r"PERCENTILE_DISC cannot take OVER",
        ),
        (
            "PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY x) IGNORE NULLS OVER ()",
            r"PERCENTILE_DISC cannot take OVER",
        ),
        ("COALESCE(SUM(x), 0) FILTER (WHERE x > 1)", r"FILTER applies to an aggregate"),
        # too few: a clear error, not an IndexError
        ("APPROX_PERCENTILE(x)", r"got 1"),
        ("TO_DATE()", r"got 0"),
        ("DATEADD(day, 7)", r"got 2"),
        ("DATE_PART()", r"expected DATE_PART\(part, date_expr\), got 0"),
        ("REGEXP_COUNT(s)", r"expected REGEXP_COUNT\(str, pattern\), got 1"),
        ("CONTAINS(s)", r"expected CONTAINS\(str, substr\), got 1"),
        # GREATEST(x, y, ...) and LEAST(x, y, ...) take at least two arguments
        ("GREATEST(x)", r"expected GREATEST\(x, y, \.\.\.\), got 1"),
        ("LEAST(x)", r"expected LEAST\(x, y, \.\.\.\), got 1"),
        ("GREATEST()", r"expected GREATEST\(x, y, \.\.\.\), got 0"),
        # a column where the spec wants a date part
        ("DATE_PART(p, d)", r"P is not a date part"),
        ("DATE_PART(t.year, d)", r"t.year is not a date part"),
        ("EXTRACT(EPOCH FROM d)", r"EPOCH is not a date part"),
        # window frames outside the spec: an empty frame or a RANGE offset goes wrong
        ("SUM(v) OVER (ORDER BY k ROWS BETWEEN 1 FOLLOWING AND 2 FOLLOWING)", r"window frame"),
        ("SUM(v) OVER (ORDER BY k ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)", r"frame"),
        ("SUM(v) OVER (ORDER BY k RANGE BETWEEN 1 PRECEDING AND CURRENT ROW)", r"frame"),
        ("SUM(v) OVER (ORDER BY k RANGE BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING)", r"frame"),
        ("SUM(v) OVER (ORDER BY k GROUPS BETWEEN 1 PRECEDING AND CURRENT ROW)", r"frame"),
        # EXCLUDE: SQLGlot reads it and writes the frame without it, a wrong number
        ("SUM(x) OVER (ORDER BY x ROWS 2 PRECEDING EXCLUDE CURRENT ROW)", r"EXCLUDE"),
        (
            "SUM(x) OVER (ORDER BY x ROWS BETWEEN 2 PRECEDING AND CURRENT ROW EXCLUDE NO OTHERS)",
            r"EXCLUDE",
        ),
        (
            "SUM(x) OVER (ORDER BY x ROWS BETWEEN 2 PRECEDING AND CURRENT ROW EXCLUDE TIES)",
            r"EXCLUDE",
        ),
        (
            "SUM(x) OVER (ORDER BY x ROWS BETWEEN 2 PRECEDING AND CURRENT ROW EXCLUDE GROUP)",
            r"EXCLUDE",
        ),
        # NULLS FIRST | LAST belongs to a window's ORDER BY and WITHIN GROUP only
        ("ARRAY_AGG(x ORDER BY y NULLS FIRST)", r"NULLS FIRST is allowed only in a window's"),
        # compliance/expressions/invalid.txt
        ("x IN ()", r"IN needs at least one value"),
        ("x NOT IN ()", r"IN needs at least one value"),
        ("SUM(DISTINCT)", r"DISTINCT needs an argument"),
        ("COUNT(DISTINCT)", r"DISTINCT needs an argument"),
        # SQLGlot reads a ClickHouse parametric call as an alias: SQL that fails
        ("quantile(0.9)(x)", r"parametric call name\(params\)\(args\) is not supported"),
        ("SUM(x) AS total", r"an alias \(AS\) is not allowed"),
        # does not tokenize
        ("'abc", r"cannot parse"),
    ],
)
def test_rejects_arguments_outside_spec_signature(ossie, message):
    with pytest.raises(ValueError, match=message):
        to_clickhouse(ossie)


CHAINS = [
    # compliance/expressions/invalid.txt (apache/ossie#1038)
    "a = b = c",
    "FALSE = NULL IS NULL",
    "FALSE = NULL IS NULL AND (NULL IS NULL)",
    "x NOT IN (1, 2) = TRUE",
    "x NOT BETWEEN 1 AND 2 = TRUE",
    "x IS NOT NULL = TRUE",
    "x = y NOT IN (1, 2)",
    # the same inside what holds an expression of its own
    "COALESCE(x > 0, a = b = c)",
    "CASE WHEN a = b = c THEN 1 END",
    "SUM(x) OVER (PARTITION BY a = b = c)",
    "x BETWEEN 1 AND 2 IS NULL",
    "a LIKE b = c",
    "a IS NULL IS NULL",
    "a < b < c",
    "(a = b) AND c = d = e",
    "a IS DISTINCT FROM b = c",
    "x IN (a = b, c)",
]

UNCHAINED = [
    # compliance/expressions/valid.txt (apache/ossie#1038)
    "(a = b) = c",
    "a = (b = c)",
    "FALSE = (NULL IS NULL)",
    "(FALSE = NULL) IS NULL",
    "(a != b) = TRUE",
    "FALSE = (NULL IS NULL) AND (NULL IS NULL)",
    "(x NOT IN (1, 2)) = TRUE",
    "(x IS NOT NULL) = TRUE",
    "(NOT a = b) = c",
    "COALESCE(x > 0, y > 0)",
    "IF(x IS NULL, y IS NULL, FALSE)",
    "SUM(x) OVER (PARTITION BY a > 0, b > 0)",
    # one predicate in each clause or argument
    "a = b AND c = d OR e IS NULL",
    "x BETWEEN 1 AND 2 AND y",
    "x NOT BETWEEN a + 1 AND b * 2",
    "NOT a = b",
    "NOT x IN (1, 2)",
    "a IS NOT DISTINCT FROM b",
    "CASE WHEN a = b THEN c IS NULL ELSE d > 1 END",
    "CASE a WHEN 1 THEN x IS NULL END = TRUE",
    "SUM(x) FILTER (WHERE a = b AND c IS NULL)",
    "SUM(x) OVER (PARTITION BY a > 0 ORDER BY b IS NULL ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)",
    "POSITION('a' IN s) = 1",
    "x IN (1, 2) AND y NOT IN (3)",
    "CAST(a = b AS INT) = 1",
    "f(a = b) = c",
    "a = -b",
    "a = b + 1",
]


@pytest.mark.parametrize("ossie", CHAINS)
def test_a_comparison_that_chains_is_refused(ossie):
    # The grammar's predicates take value expressions, so a predicate under another
    # needs parentheses (core-spec/grammar/README.md, apache/ossie#1038).
    with pytest.raises(ValueError, match="comparisons do not chain; parenthesize one, as in"):
        parse(ossie)
    with pytest.raises(ValueError, match="comparisons do not chain"):
        parse(ossie, question=True)


@pytest.mark.parametrize("ossie", UNCHAINED)
def test_comparisons_that_do_not_chain_are_accepted(ossie):
    to_clickhouse(ossie)


def test_a_clickhouse_text_that_chains_is_read_as_clickhouse_reads_it():
    # ClickHouse chains from the left, as SQLGlot does, and the SQL sent is parenthesized so.
    for text in ("a = b = c", "x NOT IN (1, 2) = TRUE", "x IS NOT NULL = TRUE"):
        assert clickhouse_problem(text) is None, text


@pytest.mark.parametrize(
    "text",
    [
        "x = y IS NULL",
        "FALSE = NULL IS NULL",
        "a = b IS NOT NULL",
        "dayofyear(c) = 1 = f IS NULL",  # the rewrite is there too, the chain is the problem
    ],
)
def test_a_clickhouse_chain_the_executor_would_group_otherwise_is_refused(text):
    # ClickHouse reads `x = y IS NULL` as `(x = y) IS NULL`; the SQL sent groups the IS
    # first, as the grammar does. Advising to write what is sent would change the meaning,
    # so the message says to parenthesize it as meant.
    problem = clickhouse_problem(text)
    assert problem is not None
    assert "a chain of comparisons" in problem and "write that" not in problem
    assert "parenthesize it as you mean it, e.g. `(x = y) IS NULL`" in problem
    assert clickhouse_problem("(x = y) IS NULL") is None
    assert clickhouse_problem("x = (y IS NULL)") is None


@pytest.mark.parametrize(
    "text, rewritten",
    [
        ("dayofyear(created_at) = 1 = flag", "toDayOfYear(created_at)"),
        ("a IS NULL = dayofyear(b)", "toDayOfYear(b)"),
        # the items of IN are in parentheses and a BETWEEN bound is read from the left in
        # both: an IS there is no regrouping
        ("dayofyear(c) IN (x IS NULL, 1)", "toDayOfYear(c)"),
        ("dayofyear(c) NOT IN (x IS NULL, 1)", "toDayOfYear(c)"),
        ("dayofyear(c) BETWEEN a AND b IS NULL", "toDayOfYear(c)"),
        ("dayofyear(c) BETWEEN (a) AND (b IS NULL)", "toDayOfYear(c)"),
        ("dayofyear(c) LIKE d IS NULL", "toDayOfYear(c)"),
    ],
)
def test_a_harmless_clickhouse_chain_with_another_rewrite_gets_the_ordinary_message(
    text, rewritten
):
    # The chain reads alike in ClickHouse and in the SQL sent (`a = b = c` alone is
    # accepted); the difference is the rewrite, so the advice to parenthesize does not fit.
    problem = clickhouse_problem(text)
    assert problem is not None
    assert "would send" in problem and rewritten in problem and "write that" in problem
    assert "chain of comparisons" not in problem


_DATE_PARTS = "year, quarter, month, week, day, hour, minute, second"


@pytest.mark.parametrize(
    "part",
    [
        "millisecond",  # ClickHouse answers it; the spec has no such part
        "microsecond",
        "d",
        "dd",
        "yy",
        "wk",
        "dow",
        "dayofyear",
        "fortnight",
        "decade",
        "t.day",
        "1",
        "day + 1",
    ],
)
def test_datediff_refuses_a_part_outside_the_spec(part):
    # Spec, expression_language.md "Date Difference": the part is one of year, quarter,
    # month, week, day, hour, minute or second, unquoted. dateDiff takes more (and
    # abbreviations), so what the spec lacks would be answered with a number.
    with pytest.raises(ValueError) as e:
        parse(f"DATEDIFF({part}, a, b)")
    assert f"DATEDIFF part {part} is not one of {_DATE_PARTS}, written without quotes" in str(
        e.value
    )
    with pytest.raises(ValueError, match="DATEDIFF part"):
        parse(f"x + DATEDIFF({part}, a, b)", question=True)


@pytest.mark.parametrize("part, fix", [("'day'", "day"), ('"day"', "day"), ("'MONTH'", "month")])
def test_datediff_names_the_form_of_a_part_of_the_spec_written_otherwise(part, fix):
    # Spec, "Date Difference": the part is unquoted. A part that is one of the eight in
    # another form is told the fix, not the list of parts.
    with pytest.raises(ValueError) as e:
        parse(f"DATEDIFF({part}, a, b)")
    assert f"DATEDIFF takes the part without quotes: write {fix}:" in str(e.value)
    assert "is not one of" not in str(e.value)
    with pytest.raises(ValueError, match="DATEDIFF takes the part without quotes"):
        parse(f"x + DATEDIFF({part}, a, b)", question=True)


@pytest.mark.parametrize(
    "part", ["year", "quarter", "month", "week", "day", "hour", "minute", "second", "DAY", "Month"]
)
def test_datediff_reads_the_spec_parts_in_any_case(part):
    assert f"'{part.lower()}'" in to_clickhouse(f"DATEDIFF({part}, a, b)")


@pytest.mark.parametrize(
    "part",
    [
        "millisecond",  # ClickHouse answers it; the spec has no such part
        "microsecond",
        "d",
        "dd",
        "yy",
        "wk",
        "dayofyear",
        "t.day",
        "1",
    ],
)
def test_dateadd_refuses_a_part_outside_the_spec(part):
    # Spec, expression_language.md "Date Arithmetic": DATEADD takes the part unquoted, as
    # DATEDIFF does, and the same eight. ClickHouse's date_add answers more of them.
    with pytest.raises(ValueError) as e:
        parse(f"DATEADD({part}, 1, a)")
    assert f"DATEADD part {part} is not one of {_DATE_PARTS}, written without quotes" in str(
        e.value
    )
    with pytest.raises(ValueError, match="DATEADD part"):
        parse(f"DATEADD({part}, 1, a) > b", question=True)


@pytest.mark.parametrize("part, fix", [("'day'", "day"), ('"day"', "day"), ("'DAY'", "day")])
def test_dateadd_names_the_form_of_a_part_of_the_spec_written_otherwise(part, fix):
    # Spec, "Date Arithmetic": DATEADD takes the part unquoted, as DATEDIFF does.
    with pytest.raises(ValueError) as e:
        parse(f"DATEADD({part}, 1, a)")
    assert f"DATEADD takes the part without quotes: write {fix}:" in str(e.value)
    assert "is not one of" not in str(e.value)
    with pytest.raises(ValueError, match="DATEADD takes the part without quotes"):
        parse(f"DATEADD({part}, 1, a) > b", question=True)


@pytest.mark.parametrize(
    "part", ["year", "quarter", "month", "week", "day", "hour", "minute", "second", "DAY", "Month"]
)
def test_dateadd_reads_the_spec_parts_in_any_case(part):
    assert f"DATE_ADD({part.upper()}, 1, a)" == to_clickhouse(f"DATEADD({part}, 1, a)")


@pytest.mark.parametrize(
    "part",
    [
        "'millisecond'",  # the spec has no such part
        "'dd'",  # nor ClickHouse's abbreviations
        "'yy'",
        "'wk'",
        "'dayofyear'",
        "''",
        "'day '",
        "part",
        "t.day",
        "1",
    ],
)
def test_date_trunc_refuses_a_part_outside_the_spec(part):
    # Spec, expression_language.md "Date Truncation": the supported parts are the eight
    # strings 'year' ... 'second'. dateTrunc answers more of them; the bare `day` it also
    # reads is refused as DATEDIFF refuses `'day'`: each function has the one form the spec
    # writes ("Date Difference" says so for the pair).
    with pytest.raises(ValueError) as e:
        parse(f"DATE_TRUNC({part}, a)")
    assert (
        f"DATE_TRUNC part {part} is not one of {_DATE_PARTS}, written as a string, such as 'month'"
        in str(e.value)
    )
    with pytest.raises(ValueError, match="DATE_TRUNC part"):
        parse(f"DATE_TRUNC({part}, a, 'UTC') > b", question=True)


@pytest.mark.parametrize("part, fix", [("day", "day"), ("DAY", "day"), ('"day"', "day")])
def test_date_trunc_names_the_form_of_a_part_of_the_spec_written_otherwise(part, fix):
    # The spec writes DATE_TRUNC's part as a string, unlike DATEDIFF's; the bare `day`
    # dateTrunc also reads is refused with the fix.
    with pytest.raises(ValueError) as e:
        parse(f"DATE_TRUNC({part}, a)")
    assert f"DATE_TRUNC takes the part as a string: write '{fix}':" in str(e.value)
    assert "is not one of" not in str(e.value)
    with pytest.raises(ValueError, match="DATE_TRUNC takes the part as a string"):
        parse(f"DATE_TRUNC({part}, a, 'UTC') > b", question=True)


@pytest.mark.parametrize(
    "part",
    ["year", "quarter", "month", "week", "day", "hour", "minute", "second", "DAY", "MONTH", "Week"],
)
def test_date_trunc_reads_the_spec_parts_in_any_case(part):
    assert to_clickhouse(f"DATE_TRUNC('{part}', a)") == f"dateTrunc('{part.upper()}', a)"
    assert to_clickhouse(f"DATE_TRUNC('{part}', a, 'Asia/Tokyo')").endswith(", a, 'Asia/Tokyo')")


@pytest.mark.parametrize(
    "text",
    [
        "dateDiff('millisecond', a, b)",
        "dateTrunc('dd', a)",
        "dateTrunc(day, a)",
        "date_add(millisecond, 1, a)",
        "dateAdd('day', 1, a)",
    ],
)
def test_a_clickhouse_text_keeps_the_date_functions_as_clickhouse_reads_them(text):
    parse(ClickHouseText(text))
    assert clickhouse_problem(text) is None, text


def test_a_clickhouse_text_keeps_dateDiff_as_clickhouse_reads_it():
    # A text of the CLICKHOUSE dialect is ClickHouse's: its dateDiff takes a quoted unit and
    # more units than the spec's, and is sent as written.
    parse(ClickHouseText("dateDiff('millisecond', a, b)"))
    assert clickhouse_problem("dateDiff('day', a, b)") is None


@pytest.mark.parametrize("d", ["d", "1 + 1", "2.0", "-x"])
def test_round_by_a_column_keeps_clickhouse_round(d):
    # The spec's tie rule is written with 10^d as an exact literal ("Numeric Semantics");
    # any other d reaches ClickHouse's round, right for integers and Decimal.
    assert to_clickhouse(f"ROUND(x, {d})") == f"ROUND(x, {to_clickhouse(d)})"


@pytest.mark.parametrize(
    "ossie", ["ROUND(SUM(x) / 3, 2)", "ROUND(x)", "ROUND(x, -2)", "MOD(SUM(x), 7)", "x % 7 / 2"]
)
def test_round_and_mod_rewrite_once(ossie):
    # rewritten twice, as a metric inlined into a filter is: the same SQL
    once = rewrite_tree(parse(ossie))
    assert rewrite_tree(once).sql("clickhouse") == once.sql("clickhouse")
    assert "ROUND" not in once.sql("clickhouse") and "%" not in once.sql("clickhouse")


@pytest.mark.parametrize(
    "ossie",
    [
        "PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY x DESC NULLS LAST)",
        "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x NULLS FIRST) OVER (ORDER BY k)",
    ],
)
def test_nulls_in_within_group_change_nothing(ossie):
    # The reference grammar and compliance/expressions/valid.txt accept the clause; a
    # percentile skips NULLs, so the SQL is that of the item without it.
    without = ossie.replace(" NULLS LAST", "").replace(" NULLS FIRST", "")
    assert to_clickhouse(ossie) == to_clickhouse(without)


def test_the_advice_for_exclude_is_ossie_sql_and_runs(clickhouse):
    with pytest.raises(ValueError, match="EXCLUDE") as e:
        to_clickhouse("SUM(x) OVER (ORDER BY k ROWS 2 PRECEDING EXCLUDE CURRENT ROW)")
    advised = "SUM(x) OVER (ORDER BY k ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) - COALESCE(x, 0)"
    assert advised in str(e.value)
    sql = to_clickhouse(advised)
    rows = clickhouse.query(
        "SELECT k, " + sql + " AS v FROM "
        "(SELECT * FROM VALUES('k Int32, x Nullable(Int32)', (1, 10), (2, NULL), (3, 5), "
        "(4, 1), (5, NULL)) ORDER BY k) ORDER BY k"
    ).result_rows
    # The sum of the two rows before each, as EXCLUDE CURRENT ROW gives it; a row whose
    # frame holds no other value is 0 here, where EXCLUDE CURRENT ROW gives NULL.
    assert rows == [(1, 0), (2, 10), (3, 10), (4, 5), (5, 6)]


# --- what the spec's grammar has no rule for and SQLGlot reads without a word -------
# compliance/expressions/invalid.txt

EMPTY_ELEMENT = [
    "x IN (,1, 9)",
    "x NOT IN (1,,9)",
    "SUM(,x)",
    "COUNT(DISTINCT ,x)",
    "COALESCE(x,,,9)",
    "SUM(x) OVER (PARTITION BY ,y)",
    "ROW_NUMBER() OVER (ORDER BY x,,y)",
    "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY ,x)",
    "CAST(x AS DECIMAL(,2))",
    # nothing after the comma
    "COALESCE(x, )",
    "x IN (1,)",
    "x IN (1, 9,)",
    "SUM(x) OVER (PARTITION BY y, ORDER BY x)",
    "CAST(x AS DECIMAL(10,))",
]
MISSING_BOUND = [
    "SUM(x) OVER (ORDER BY x ROWS)",
    "SUM(x) OVER (ROWS)",
    "SUM(x) OVER (ORDER BY x ROWS BETWEEN)",
    "SUM(x) OVER (ORDER BY x ROWS BETWEEN AND CURRENT ROW)",
    "SUM(x) OVER (ORDER BY x ROWS BETWEEN 1 PRECEDING)",
    "SUM(x) OVER (ORDER BY x RANGE BETWEEN UNBOUNDED PRECEDING AND)",
    "SUM(x) OVER (ORDER BY x ROWS 1 PRECEDING AND)",
    "SUM(x) OVER (ORDER BY x ROWS BETWEEN 1 PRECEDING AND 1)",
    "SUM(x) OVER (ORDER BY x ROWS UNBOUNDED)",
    # a later or a nested frame is checked as the first is
    "SUM(x) OVER (ORDER BY x ROWS 1 PRECEDING) + SUM(x) OVER (ORDER BY x ROWS BETWEEN 1 PRECEDING)",
    "SUM(x) OVER (ORDER BY SUM(y) OVER (ORDER BY z ROWS) ROWS 1 PRECEDING)",
    "SUM(x) OVER (ORDER BY SUM(y) OVER (ORDER BY z ROWS 1 PRECEDING) ROWS)",
    # a name SQLGlot tokenizes as a keyword, or a literal, before the keyword
    "SUM(x) OVER (PARTITION BY date ROWS)",
    "SUM(x) OVER (ORDER BY date ROWS)",
    "SUM(x) OVER (ORDER BY TRUE ROWS)",
    "SUM(x) OVER (ORDER BY 1 ROWS)",
    "SUM(x) OVER (ORDER BY 'a' RANGE BETWEEN UNBOUNDED PRECEDING AND)",
]
NAMED_WINDOW = [
    "COUNT(*) OVER w",
    "SUM(x) OVER W",
    "SUM(x) OVER (w)",
    "SUM(x) OVER (w ORDER BY x)",
    "SUM(x) over (W order by x rows between 1 preceding and current row)",
    "ROW_NUMBER() OVER w",
]
NOT_OPERAND = [
    "x = NOT a",
    "x IN (NOT a)",
    "x NOT IN (1, NOT a)",
    "x BETWEEN NOT a AND b",
    "x BETWEEN a AND NOT b",
    "x LIKE NOT a",
    "x IS DISTINCT FROM NOT a",
    "x IS NOT DISTINCT FROM NOT a",
    "1 + NOT a",
    "2 % NOT flag",
    "- NOT a",
    "+ NOT a",
    "x || NOT a",
]


NO_AND = [
    "x BETWEEN 1 5",
    "x NOT BETWEEN 1 5",
    "(x BETWEEN 1 5)",
    "x BETWEEN 1 AND 5 AND y BETWEEN 2 3",
    "x BETWEEN CASE WHEN a AND b THEN 1 END 5",  # an AND that is not its own
    "SUM(CASE WHEN x BETWEEN 1 5 THEN y END)",
]
NO_THEN = [
    "CASE WHEN a b END",
    "CASE x WHEN 1 2 END",
    "CASE WHEN a THEN b WHEN c d ELSE x END",
    "CASE WHEN a CASE WHEN b THEN c END END",
    "CASE WHEN t.then t.when END",
]
NO_WHERE = [
    "SUM(x) FILTER (x > 0)",
    "COUNT(*) FILTER (a)",
    'SUM(x) FILTER ("where" > 0)',
    "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x) FILTER (x > 0)",
]
NO_KEY = ["SUM(x) OVER (PARTITION BY)", "SUM(x) OVER (PARTITION BY ORDER BY x)"]
NOT_CLOSED = {
    "CAST(x AS INT": "CAST",
    "CAST(x AS DECIMAL(10, 2)": "CAST",
    "CAST(x AS INT + 1": "CAST",  # was the cast plus 1
    "1 + TRY_CAST(x AS INT": "TRY_CAST",
    "EXTRACT(YEAR FROM d": "EXTRACT",
    "TRIM(x": "TRIM",
    "SUBSTRING(x, 1, 2": "SUBSTRING",
    "POSITION(a IN b": "POSITION",
}
TYPE_ARGUMENT = [
    "CAST(x AS DECIMAL(10 2, 1))",
    "CAST(x AS DECIMAL(10 2))",
    "CAST(x AS DECIMAL(10 .2))",
    "CAST(x AS DECIMAL(1.2.3))",
    "CAST(x AS DECIMAL(.5.3))",
    "CAST(x AS DECIMAL(10, 2 1))",
    "TRY_CAST(x AS DECIMAL(a.b))",
]
TWO_STRINGS = ["x IN ('a' 'b')", "x = 'a' 'b'", "COALESCE(x, 'a' 'b')", "x IN ('c', 'a' 'b' 'd')"]
TWO_NUMBERS = ["x + 10 .5", "x IN (1 .5)", "1.2.3", ".5 .5", "1.5e-3 .5"]

SHIFT = ["a > > 1", "a >> 1", "a < < 1", "CASE WHEN a << 1 THEN 1 END"]
VALUE_AFTER_TYPE = [
    "str 'a%'",
    "text 'a' = y",
    "date 1",
    "x > int 5",
    "SUM(x) OVER (PARTITION BY a = range 1 AND 2)",
]
INTERVAL_VALUES = [
    "d + INTERVAL 7 7 DAY",
    "d + INTERVAL '7' 7 DAY",
    "d + INTERVAL INTERVAL 7 DAY",
    "d + INTERVAL DAY 7",
]


# text: what its refusal says, so that a form refused for another reason fails.
READ_WITHOUT_A_WORD = {
    **dict.fromkeys(NO_AND, "expected AND between the bounds of BETWEEN"),
    **dict.fromkeys(NO_THEN, "CASE needs THEN"),
    **dict.fromkeys(NO_WHERE, "expected WHERE in FILTER"),
    **dict.fromkeys(NO_KEY, "PARTITION BY needs a key"),
    **{text: rf"expected \) to close {name}\(" for text, name in NOT_CLOSED.items()},
    **dict.fromkeys(TYPE_ARGUMENT, "an argument of a type has two values"),
    **dict.fromkeys(TWO_STRINGS, "two strings side by side"),
    **dict.fromkeys(TWO_NUMBERS, "two numbers side by side"),
    "COUNT(*) OVER": "OVER needs a window in parentheses",
    "SUM(x) OVER": "OVER needs a window in parentheses",
    "ROW_NUMBER() OVER + 1": "OVER needs a window in parentheses",
    **dict.fromkeys(EMPTY_ELEMENT, "a list has an element missing"),
    **dict.fromkeys(MISSING_BOUND, "a window frame needs a bound at each end"),
    **dict.fromkeys(NAMED_WINDOW, "a named window is not supported"),
    '""': "an empty name",
    "x NOT NULL": "write x IS NOT NULL",
    "(x + 1) NOT NULL AND y": "write x IS NOT NULL",
    "SUBSTRING(s FROM FOR 2)": "FROM or FOR of SUBSTRING needs a number",
    "SUBSTRING(s FOR)": "FROM or FOR of SUBSTRING needs a number",
    "CAST(x AS Tuple(a Int32, b String))": "a type with named elements",
    **dict.fromkeys(SHIFT, "ClickHouse has no operator >> or <<"),
    **dict.fromkeys(VALUE_AFTER_TYPE, "has no operator in it"),
    **dict.fromkeys(INTERVAL_VALUES, "INTERVAL takes one number and then its unit"),
    "x IS NOT NOT NULL": "IS takes one NOT",
    "IF x IS NULL, 1, 2)": "cannot parse",
    "comment) + (1": "cannot parse",
}


@pytest.mark.parametrize("text", READ_WITHOUT_A_WORD)
def test_a_form_sqlglot_reads_without_a_word_is_refused_in_both_kinds_of_text(text):
    refusal = READ_WITHOUT_A_WORD[text]
    for kwargs in ({}, {"question": True}, {"field": True}):
        with pytest.raises(ValueError, match=refusal):
            parse(text, **kwargs)
    with pytest.raises(ValueError, match=refusal):
        parse(ClickHouseText(text))


@pytest.mark.parametrize("text", [t for t in READ_WITHOUT_A_WORD if t in {
    *NO_AND, *NO_THEN, *NO_WHERE, *NO_KEY, *NOT_CLOSED, *TWO_STRINGS, "COUNT(*) OVER",
    *SHIFT, *VALUE_AFTER_TYPE, *INTERVAL_VALUES, "x IS NOT NOT NULL",
}])  # fmt: skip
def test_clickhouse_refuses_the_form_too(clickhouse, text):
    # So a CLICKHOUSE text loses nothing by the refusal.
    with pytest.raises(Exception, match="SYNTAX_ERROR|Syntax error|BAD_ARGUMENTS"):
        clickhouse.query(f"SELECT {text}")


# In a CLICKHOUSE text (1,) is a tuple of one element, and (1) is the number, so the advice
# to remove the comma would change the value. text: the element it holds.
ONE_ELEMENT_TUPLE = {
    "(1,)": "UInt8",
    "((1,))": "UInt8",
    "if(1, (1,), (2,))": "UInt8",
    "array((1,))": "UInt8",
    "toTypeName((1,))": None,
    "((1, 2),)": "Tuple(UInt8, UInt8)",
    "x IN ((1,), (2,))": None,
    "x = 1 AND (1,) = (1,)": None,
}


@pytest.mark.parametrize("text", ONE_ELEMENT_TUPLE)
def test_a_tuple_of_one_element_in_a_clickhouse_text_is_advised_as_tuple(text):
    problem = clickhouse_problem(text)
    assert problem is not None and "write tuple(x), as in tuple(1)" in problem, problem
    assert "without the extra comma" not in problem


@pytest.mark.parametrize(
    "text",
    [
        "x IN (1,)",
        "x NOT IN (1,)",
        "x IN ((1, 2),)",
        "coalesce(x,)",
        "f(a, b,)",
        "if(x, 1, 2,)",
        "(1, 2,)",
        "CAST(x AS DECIMAL(10,))",
        "SUM(x) OVER (PARTITION BY y, ORDER BY x)",
        "coalesce(x,) = (1,)",
    ],
)
def test_another_comma_with_nothing_after_it_keeps_its_advice(text):
    problem = clickhouse_problem(text)
    assert problem is not None and "tuple(" not in problem, problem


def test_the_tuple_advised_is_the_one_clickhouse_reads(clickhouse):
    assert clickhouse_problem("tuple(1)") is None
    sql = to_clickhouse(parse(ClickHouseText("tuple(1)")))
    asked = f"SELECT toTypeName({sql}), toTypeName((1,))"
    assert clickhouse.query(asked).result_rows == [("Tuple(UInt8)", "Tuple(UInt8)")]


def test_ossie_sql_is_told_to_remove_the_comma_of_a_one_element_list():
    with pytest.raises(ValueError, match="without the extra comma"):
        parse("(1,)")


@pytest.mark.parametrize("text", NOT_OPERAND)
def test_not_as_an_operand_is_refused_in_ossie_sql_and_read_in_a_clickhouse_text(text):
    for kwargs in ({}, {"question": True}, {"field": True}):
        with pytest.raises(ValueError, match="parenthesize it"):
            parse(text, **kwargs)
    parse(ClickHouseText(text))


@pytest.mark.parametrize(
    "form", ["(x BETWEEN {} AND 5)", "CASE WHEN x BETWEEN {} AND 5 THEN 1 END", "POSITION({}, s)"]
)
def test_a_nested_low_bound_or_argument_is_parsed_once(form, monkeypatch):
    # Parsed twice at each level, 14 levels would read the innermost x 16384 times.
    reads = 0
    parse_bitwise = _OssieParser._parse_bitwise

    def counted(self):
        nonlocal reads
        reads += 1
        return parse_bitwise(self)

    monkeypatch.setattr(_OssieParser, "_parse_bitwise", counted)
    text = "x"
    for _ in range(14):
        text = form.format(text)
    sqlglot.parse_one(text, read=OssieSQL)
    assert reads < 1000


@pytest.mark.parametrize(
    "text",
    ["NOT NULL", "x AND NOT NULL", "CASE WHEN NOT NULL THEN 1 END", "COALESCE(x, NOT NULL)",
     "x IS NOT NULL", "SUBSTRING(s FROM 2 FOR 3)", "SUBSTRING(s FOR 3)", "NOT NOT x",
     "CAST(a AS ARRAY<ARRAY<INT>>)",
     "bitShiftRight(a, 1)", "a > 1 AND b < 2", "text = 'a'", "t.str = 'a'", "interval > 5",
     "t.interval > 5", "CASE text WHEN 'a' THEN 1 END", "TRIM(BOTH 'x' FROM s)",
     "DATE '2026-01-01'", "TIMESTAMP_NTZ '2026-01-01 00:00:00'", "d + INTERVAL '7 days'",
     "d + INTERVAL 7 DAY", "INTERVAL t.n DAY", "SUM(x) OVER (ORDER BY range ROWS 1 PRECEDING)",
     "SUBSTRING(t.from)"],
)  # fmt: skip
def test_the_words_of_the_forms_refused_are_read_where_they_belong(text):
    parse(text)


BETWEEN_FRAME = "ROWS BETWEEN 1 PRECEDING AND CURRENT ROW"


@pytest.mark.parametrize(
    ("refused", "example", "wrap"),
    [
        ("COALESCE(x,,,9)", "COALESCE(x, 9)", "{}"),
        ("COALESCE(x, )", "COALESCE(x, 9)", "{}"),
        ("SUM(x) OVER (ORDER BY x ROWS)", BETWEEN_FRAME, "SUM(x) OVER (ORDER BY x {})"),
        ("SUM(x) OVER (ORDER BY x ROWS)", "ROWS 1 PRECEDING", "SUM(x) OVER (ORDER BY x {})"),
        ("SUM(x) OVER w", "OVER (PARTITION BY y ORDER BY x)", "SUM(x) {}"),
        ("x = NOT a", "x = (NOT a)", "{}"),
        ('""', '"x y"', "{}"),
        ("x BETWEEN 1 5", "x BETWEEN 1 AND 5", "{}"),
        ("CASE WHEN a b END", "CASE WHEN a THEN b END", "{}"),
        ("CASE x WHEN 1 2 END", "CASE x WHEN 1 THEN 2 END", "{}"),
        ("SUM(x) FILTER (x > 0)", "SUM(x) FILTER (WHERE x > 0)", "{}"),
        ("CAST(x AS DECIMAL(10 2))", "CAST(x AS DECIMAL(10, 2))", "{}"),
        ("x IN ('a' 'b')", "x IN ('a', 'b')", "{}"),
        ("x IN ('a' 'b')", "'a' || 'b'", "{}"),
        ("x IN (10 .5)", "x IN (10, .5)", "{}"),
        ("SUM(x) OVER", "OVER ()", "SUM(x) {}"),
    ],
)  # fmt: skip
def test_the_example_in_each_of_those_refusals_is_accepted(refused, example, wrap):
    with pytest.raises(ValueError) as e:
        parse(refused)
    assert example in str(e.value)
    assert to_clickhouse(wrap.format(example))


@pytest.mark.parametrize(
    "text",
    [
        "SUM(x) OVER (ORDER BY rows BETWEEN 1 AND 2)",
        "SUM(x) OVER (ORDER BY rows BETWEEN 1 AND 2 ROWS UNBOUNDED PRECEDING)",
        "SUM(x) OVER (PARTITION BY range ORDER BY rows, groups)",
        "SUM(x) OVER (ORDER BY x ROWS 2 PRECEDING)",
        "SUM(x) OVER (ORDER BY x ROWS CURRENT ROW)",
        "SUM(x) OVER (ORDER BY x DESC NULLS LAST ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
        "SUM(x) OVER (ORDER BY x RANGE UNBOUNDED PRECEDING)",
        "SUM(x) OVER (PARTITION BY w ORDER BY w)",
        "SUM(x) OVER (ORDER BY range, rows)",
        "SUM(x) OVER (PARTITION BY range ORDER BY rows ROWS 1 PRECEDING)",
        "SUM(rows) OVER (ORDER BY t.rows)",
        "SUM(x) OVER (ORDER BY CASE WHEN a THEN 1 END ROWS 1 PRECEDING)",
        "SUM(x) OVER (ORDER BY date ROWS 1 PRECEDING) + "
        "SUM(x) OVER (ORDER BY TRUE ROWS CURRENT ROW)",
        "SUM(x) OVER (ORDER BY SUM(y) OVER (ORDER BY z ROWS 1 PRECEDING) ROWS 1 PRECEDING)",
        "COALESCE(x, ',,', 'a (,b')",
        'f("a,,b", x) IN (1, NOT a OR b)',
        "x IS NOT NULL AND NOT y IN (1)",
        "x BETWEEN 1 AND 2 AND NOT y",
        "x BETWEEN CASE WHEN a AND b THEN 1 END AND 5",
        "x BETWEEN (y BETWEEN 1 AND 2) AND TRUE",
        "CASE WHEN t.then THEN t.when ELSE 'when' END",
        "CASE WHEN CASE WHEN a THEN b END THEN c ELSE CASE x WHEN 1 THEN 2 END END",
        'SUM(x) FILTER (WHERE "where" > 0) OVER (PARTITION BY y)',
        "CAST(x AS DateTime64(3, 'UTC'))",
        "CAST(x AS VARCHAR(10))",
        "CAST(TRIM(CAST(x AS VARCHAR)) AS DECIMAL(10, 2))",
        "date(x + 1)",
        "x IN ('a''b', 'c')",
        "x IN (10, .5, 1.5e-3)",
        "SUM(t.over) OVER ()",
        "COALESCE(NOT a, FALSE)",
        "MOD(NOT flag, 2)",
        "(x IN (1, 2)) = (NOT a)",
    ],
)
def test_a_valid_form_is_not_taken_for_one_of_those(text):
    # A column named rows or range, a comma or a keyword in a string or a quoted name,
    # NOT where an operand is not required.
    parse(text)


# A subscript on an array in a CLICKHOUSE text counts from 1, as written, a literal or a
# cast included, where SQLGlot would add 1 to the index of an array it knows. It reads
# `array(1, 2)[1]` as the array literal `[1]` and drops the call, so that one is refused with
# arrayElement, which the server answers as the text says.
ARRAY_SUBSCRIPTS = {
    "[1, 2][1]": 1,
    "[1, 2][-1]": 2,
    "[1, 2, 3][1]": 1,
    "[1, 2, 3][1 + 1]": 2,
    "[[1, 2], [3, 4]][2][1]": 3,
    "CAST([5, 6] AS Array(Int32))[1]": 5,
    "CAST(['a', 'b'] AS Array(String))[1]": "a",
    # The type of a `::` cast is not a call of array.
    "[5, 6]::Array(Int32)[1]": 5,
    "[[1], [2]]::Array(Array(Int32))[2][1]": 2,
}


@pytest.mark.parametrize("text", ARRAY_SUBSCRIPTS)
def test_a_subscript_on_an_array_in_a_clickhouse_text_counts_from_1(clickhouse, text):
    assert clickhouse_problem(text) is None
    sql = to_clickhouse(parse(ClickHouseText(text)))
    assert clickhouse.query(f"SELECT {sql}").result_rows == [(ARRAY_SUBSCRIPTS[text],)], sql
    # What ClickHouse itself answers to the text as written.
    assert clickhouse.query(f"SELECT {text}").result_rows == [(ARRAY_SUBSCRIPTS[text],)]


ARRAY_CALL_IN_CLICKHOUSE_TEXT = {
    "array(1, 2)[1]": ("arrayElement(array(1, 2), 1)", 1),
    "array(1, 2)[2]": ("arrayElement(array(1, 2), 2)", 2),
    "array(1, 2)[1 + 1]": ("arrayElement(array(1, 2), 1 + 1)", 2),
}


@pytest.mark.parametrize("text", ARRAY_CALL_IN_CLICKHOUSE_TEXT)
def test_a_subscript_on_array_in_a_clickhouse_text_is_refused_with_arrayelement(clickhouse, text):
    advised, value = ARRAY_CALL_IN_CLICKHOUSE_TEXT[text]
    problem = clickhouse_problem(text)
    assert problem is not None and "arrayElement" in problem
    assert clickhouse_problem(advised) is None
    sql = to_clickhouse(parse(ClickHouseText(advised)))
    assert clickhouse.query(f"SELECT {sql}").result_rows == [(value,)]
    assert clickhouse.query(f"SELECT {text}").result_rows == [(value,)]


# --- syntax of a vendor, which Ossie SQL refuses (apache/ossie#841) ----------------

STAR = "'*' is allowed in Ossie SQL only as COUNT(*), the count of all rows"
LITERAL = "'[...]' array literals"
SUBSCRIPT = "'x[i]' subscripts"
VENDOR_SYNTAX = {
    "x::int": "'::' casts",
    "ARRAY[1, 2]": LITERAL,
    "[1, 2]": LITERAL,
    "x IN [1, 2]": LITERAL,
    "COALESCE(x, [1])": LITERAL,
    "x[1]": SUBSCRIPT,
    "a.b[i]": SUBSCRIPT,
    "f(x)[1]": SUBSCRIPT,
    '"x y"[1]': SUBSCRIPT,
    "x[1][2]": SUBSCRIPT,
    "{'a': 1}": "'{...}' literals",
    "x LIKE 'a!%' ESCAPE '!'": "LIKE ... ESCAPE",
    "*": STAR,
    "t.*": STAR,
    "COUNT(t.*)": STAR,
    "COUNT(source.*)": STAR,
    "COUNT(DISTINCT *)": STAR,
    "myfn(*)": STAR,
    "SUM(*)": STAR,
}
# What each refusal says to write instead: in Ossie SQL, and in a CLICKHOUSE text. A message
# offers a CLICKHOUSE text only where clickhouse_problem accepts the form, and not in a
# question, which has none.
WAY_OUT = {
    "x::int": ("CAST(x AS type)", None),
    "ARRAY[1, 2]": ("array(1, 2)", "[1, 2]"),
    "[1, 2]": ("array(1, 2)", "[1, 2]"),
    "x IN [1, 2]": ("x IN (1, 2)", "x IN [1, 2]"),
    "x[1]": ("arrayElement(x, 2)", None),
    "a.b[i]": ("arrayElement(a.b, i)", "a.b[i]"),
    "{'a': 1}": ("map(key, value)", None),
    "x LIKE 'a!%' ESCAPE '!'": (None, "x LIKE 'a!%' ESCAPE '!'"),
    "*": ("COUNT(*)", None),
    "COUNT(DISTINCT *)": ("COUNT(DISTINCT a, b, ...)", "COUNT(DISTINCT *)"),
}
CLICKHOUSE_TEXT = "CLICKHOUSE text"


@pytest.mark.parametrize("text", WAY_OUT)
def test_a_refusal_of_vendor_syntax_says_what_to_write_instead(text):
    instead, _ = WAY_OUT[text]
    for kwargs in ({}, {"field": True}, {"question": True}, {"named": True}):
        with pytest.raises(ValueError) as e:
            parse(text, **kwargs)
        assert instead is None or instead in str(e.value)


@pytest.mark.parametrize("text", WAY_OUT)
def test_a_refusal_offers_a_clickhouse_text_only_where_one_accepts_the_form(text):
    _, in_clickhouse_text = WAY_OUT[text]
    for kwargs in ({}, {"field": True}):
        with pytest.raises(ValueError) as e:
            parse(text, **kwargs)
        assert (CLICKHOUSE_TEXT in str(e.value)) == (in_clickhouse_text is not None)
    if in_clickhouse_text:
        assert clickhouse_problem(in_clickhouse_text) is None, in_clickhouse_text


@pytest.mark.parametrize("text", WAY_OUT)
def test_a_question_is_not_told_to_write_a_clickhouse_text(text):
    # A filter and a metric expression of a question have no CLICKHOUSE text.
    for kwargs in ({"question": True}, {"named": True}):
        with pytest.raises(ValueError) as e:
            parse(text, **kwargs)
        assert CLICKHOUSE_TEXT not in str(e.value) and "ClickHouse's own" not in str(e.value)


ADVISED = {
    # advice, parsed as Ossie SQL: what the server answers, where there is a table-free value
    "CAST('1' AS INT)": 1,
    "array(1, 2)": [1, 2],
    "map('a', 1)": {"a": 1},
    # x[i] with a number counted from 0 here: [10, 20, 30][0] was 10, and this is the same
    "arrayElement(array(10, 20, 30), 1)": 10,
    "arrayElement(array(10, 20, 30), 3)": 30,
    "arraySlice(array(10, 20, 30), 1, 2)": [10, 20],
    "COUNT(*)": 1,
}


@pytest.mark.parametrize("text", ADVISED)
def test_the_advised_text_is_ossie_sql_and_runs(clickhouse, text):
    sql = to_clickhouse(text)
    assert clickhouse.query(f"SELECT {sql} FROM (SELECT 1 AS x)").result_rows == [(ADVISED[text],)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [("[1, 2]", [1, 2]), ("'a%' LIKE 'a!%' ESCAPE '!'", 1), ("'ab' LIKE 'a!%' ESCAPE '!'", 0)],
)
def test_the_advised_clickhouse_text_runs_as_written(clickhouse, text, expected):
    sql = to_clickhouse(parse(ClickHouseText(text)))
    assert clickhouse.query(f"SELECT {sql}").result_rows == [(expected,)]


# Right of IN, the elements are the set: a list in parentheses is the Ossie SQL for it, and
# array(1, 2) there is refused ("IN needs at least one value"). Beside IN or in parentheses
# after it, a literal is a value, and array(1, 2) is right.
IN_LISTS = {
    "x IN [1, 2]": True,
    "x NOT IN [1, 2]": True,
    "x IN ARRAY[1, 2]": True,
    "x IN [1, 2] AND y > 1": True,
    "x IN ([1, 2])": False,
    "x = [1, 2]": False,
    "COALESCE(x, [1, 2]) IN (1)": False,
}


@pytest.mark.parametrize("text", IN_LISTS)
def test_an_array_literal_right_of_in_is_advised_as_a_list(text):
    for kwargs in ({}, {"question": True}):
        with pytest.raises(ValueError, match="array literals") as e:
            parse(text, **kwargs)
        assert ("x IN (1, 2)" in str(e.value)) == IN_LISTS[text]
        assert ("array(1, 2)" in str(e.value)) == (not IN_LISTS[text])


def test_array_in_is_refused_so_array_is_not_advised_right_of_in():
    with pytest.raises(ValueError, match="IN needs at least one value"):
        parse("x IN array(1, 2)")


@pytest.mark.parametrize("old", ["x IN [1, 2]", "x NOT IN [1, 2]"])
def test_the_advised_list_answers_as_the_array_literal_did(clickhouse, old):
    advised = old.replace("[1, 2]", "(1, 2)")
    before = sqlglot.transpile(old, write="clickhouse")[0]
    rows = "FROM (SELECT arrayJoin([0, 1, 2, 3]) AS x)"
    got = clickhouse.query(f"SELECT {to_clickhouse(advised)} {rows}").result_rows
    assert got == clickhouse.query(f"SELECT {before} {rows}").result_rows
    assert len(set(got)) == 2


def test_the_clickhouse_text_offered_for_an_in_list_runs_as_written(clickhouse):
    assert clickhouse_problem("x IN [1, 2]") is None
    sql = to_clickhouse(parse(ClickHouseText("x IN [1, 2]")))
    rows = "FROM (SELECT arrayJoin([0, 1, 2, 3]) AS x)"
    assert clickhouse.query(f"SELECT {sql} {rows}").result_rows == [(0,), (1,), (1,), (0,)]


# A question has no CLICKHOUSE text to put LIKE ... ESCAPE in. The spec's functions CONTAINS,
# STARTSWITH and ENDSWITH test for a text as written, a `%` or `_` in it included.
ESCAPED = "x LIKE '%100!%%' ESCAPE '!'"
ESCAPE_ROWS = "FROM (SELECT arrayJoin(['a100%b', 'a1000b', '100%', NULL]) AS x)"


@pytest.mark.parametrize("kwargs", [{"question": True}, {"named": True}])
def test_a_question_with_like_escape_is_told_to_test_for_the_text(kwargs):
    with pytest.raises(ValueError) as e:
        parse(ESCAPED, **kwargs)
    for function in ("CONTAINS(x, '100%')", "STARTSWITH(x, '100%')", "ENDSWITH(x, '100%')"):
        assert function in str(e.value)
        parse(function, **kwargs)
    assert CLICKHOUSE_TEXT not in str(e.value)


def test_contains_matches_the_escaped_character_as_like_escape_did(clickhouse):
    before = to_clickhouse(parse(ClickHouseText(ESCAPED)))
    for kwargs in ({"question": True}, {"named": True}):
        advised = to_clickhouse(parse("CONTAINS(x, '100%')", **kwargs))
        got = clickhouse.query(f"SELECT {advised} {ESCAPE_ROWS}").result_rows
        assert got == clickhouse.query(f"SELECT {before} {ESCAPE_ROWS}").result_rows
        assert [r[0] for r in got] == [1, 0, 1, None]


def test_a_model_expression_with_like_escape_is_still_told_the_clickhouse_text():
    with pytest.raises(ValueError, match=CLICKHOUSE_TEXT):
        parse(ESCAPED)


# A CLICKHOUSE text is offered only for the whole expression clickhouse_problem accepts:
# `length(s)` there is the byte count, which the Ossie SQL `length` is not.
OTHER_PART_REFUSED = ["length(s) > 0 AND {}", "{} AND length(s) > 0"]
TAILED = {
    "s LIKE 'a!%' ESCAPE '!'": "LIKE ... ESCAPE",
    "has([1, 2], x)": "array literals",
    "[1, 2]": "array literals",
}


@pytest.mark.parametrize("form", TAILED)
def test_a_clickhouse_text_is_offered_for_a_plain_form(form):
    assert clickhouse_problem(form) is None
    with pytest.raises(ValueError, match=CLICKHOUSE_TEXT) as e:
        parse(form)
    assert TAILED[form] in str(e.value)


@pytest.mark.parametrize("pattern", OTHER_PART_REFUSED)
@pytest.mark.parametrize("form", TAILED)
def test_a_clickhouse_text_is_not_offered_when_clickhouse_problem_refuses_the_expression(
    form, pattern
):
    text = pattern.format(form)
    assert clickhouse_problem(text) is not None
    with pytest.raises(ValueError) as e:
        parse(text)
    assert TAILED[form] in str(e.value)
    assert CLICKHOUSE_TEXT not in str(e.value)


def test_a_like_escape_that_is_offered_no_clickhouse_text_is_told_to_test_for_the_text():
    with pytest.raises(ValueError) as e:
        parse("length(s) > 0 AND s LIKE '%100!%%' ESCAPE '!'")
    assert "CONTAINS(x, '100%')" in str(e.value)


# COUNT(DISTINCT *) counts distinct rows, which COUNT(*) never does: it is told the columns,
# and its CLICKHOUSE text runs (the server reads DISTINCT * as every column). `SELECT * AS v`
# is a syntax error on the server, so no other star form is offered a CLICKHOUSE text.
STAR_WAYS = {
    "COUNT(DISTINCT *)": ("COUNT(DISTINCT a, b, ...)", True),
    "COUNT(DISTINCT t.*)": ("COUNT(DISTINCT a, b, ...)", False),
    "*": ("COUNT(*)", False),
    "t.*": ("COUNT(*)", False),
    "COUNT(t.*)": ("COUNT(*)", False),
    "COUNT(source.*)": ("COUNT(*)", False),
    "myfn(*)": ("COUNT(*)", False),
    "SUM(*)": ("COUNT(*)", False),
}


@pytest.mark.parametrize("text", STAR_WAYS)
def test_a_star_is_advised_by_the_form_it_is_in(text):
    advice, offers = STAR_WAYS[text]
    with pytest.raises(ValueError) as e:
        parse(text)
    assert advice in str(e.value)
    assert (CLICKHOUSE_TEXT in str(e.value)) == offers
    assert (clickhouse_problem(text) is None) or not offers
    if advice != "COUNT(*)":
        assert "write COUNT(*)" not in str(e.value)
    with pytest.raises(ValueError) as e:
        parse(text, question=True)
    assert advice in str(e.value) and CLICKHOUSE_TEXT not in str(e.value)


DISTINCT_ROWS = (
    "FROM (SELECT if(number % 5 = 0, NULL, number % 2) AS a, number % 3 AS b FROM numbers(30))"
)


def test_the_advised_distinct_columns_count_what_count_distinct_star_did(clickhouse):
    before = sqlglot.transpile("COUNT(DISTINCT *)", write="clickhouse")[0]
    expected = clickhouse.query(f"SELECT {before} {DISTINCT_ROWS}").result_rows
    got = clickhouse.query(f"SELECT {to_clickhouse('COUNT(DISTINCT a, b)')} {DISTINCT_ROWS}")
    assert got.result_rows == expected
    assert expected[0][0] > 1
    # COUNT(*) is the advice for no DISTINCT form: it counts repeats
    star = clickhouse.query(f"SELECT {to_clickhouse('COUNT(*)')} {DISTINCT_ROWS}").result_rows
    assert star != expected


def test_the_clickhouse_text_offered_for_count_distinct_star_runs_as_written(clickhouse):
    assert clickhouse_problem("COUNT(DISTINCT *)") is None
    sql = to_clickhouse(parse(ClickHouseText("COUNT(DISTINCT *)")))
    before = sqlglot.transpile("COUNT(DISTINCT *)", write="clickhouse")[0]
    assert clickhouse.query(f"SELECT {sql} {DISTINCT_ROWS}").result_rows == (
        clickhouse.query(f"SELECT {before} {DISTINCT_ROWS}").result_rows
    )


# A subscript is classified by its tree, not by the token before `[`: `date`, `values` and
# `CASE ... END` are keywords, and a subscript after them is still one. An integer index, a
# constant or not, counted from 0 in Ossie SQL (SQLGlot sent x[i + 1]); any other was sent as
# written, where arrayElement(x, i) reads it alike. text: (advice, offers a CLICKHOUSE text).
# A CLICKHOUSE text with an integer index is no advice: it counts from 1 as written, and is
# accepted (test_clickhouse_dialect.py), so the message does not offer it for the integer.
SUBSCRIPT_WAYS = {
    "tags[1]": ("arrayElement(tags, 2)", False),
    "tags[0]": ("arrayElement(tags, 1)", False),
    "date[1]": ("arrayElement(date, 2)", False),
    "values[1]": ("arrayElement(values, 2)", False),
    "CASE WHEN a THEN b END[1]": ("arrayElement(<the array>, 2)", False),
    "f(x)[1]": ("arrayElement(<the array>, 2)", False),
    "f(x)[n]": ("arrayElement(<the array>, n)", True),
    "[10, 20][1]": ("arrayElement(<the array>, 2)", False),
    "tags[n]": ("arrayElement(tags, n)", True),
    "m['color']": ("arrayElement(m, 'color')", True),
    "date[n]": ("arrayElement(date, n)", True),
    "tags[n + 1]": ("arrayElement(tags, n + 1)", True),
    # -1 counted from 0 as 1 did: the element before the first. arrayElement(x, 0) answers it
    # with the default on a constant array only; on a column the server refuses it (code 135,
    # "Array indices are 1-based").
    "tags[-1]": ("arrayElement(tags, 0)", False),
    "tags[1 + 1]": ("arrayElement(tags, 3)", False),
    "tags[CAST(1 AS INT)]": ("arrayElement(tags, 2)", False),
    # An integer by its type, though no constant: the index as written, plus 1.
    "tags[LENGTH(s)]": ("arrayElement(tags, LENGTH(s) + 1)", False),
    "tags[LENGTH(s) - 1]": ("arrayElement(tags, LENGTH(s) - 1 + 1)", False),
    "tags[CAST(n AS INT)]": ("arrayElement(tags, CAST(n AS INT) + 1)", False),
    "tags[YEAR(d)]": ("arrayElement(tags, YEAR(d) + 1)", False),
    "tags[7 % 2]": ("arrayElement(tags, 7 % 2 + 1)", False),
    "tags[CASE WHEN a THEN 1 ELSE 2 END]": (
        "arrayElement(tags, CASE WHEN a THEN 1 ELSE 2 END + 1)",
        False,
    ),
    "tags[POSITION('b' IN s)]": ("arrayElement(tags, POSITION('b' IN s) + 1)", False),
    "tags[DATEDIFF(day, d, d)]": ("arrayElement(tags, DATEDIFF(day, d, d) + 1)", False),
    "tags[n::INT]": ("arrayElement(tags, CAST(n AS INT) + 1)", False),
    # An operator that binds looser than + would take the 1 to its right operand.
    "tags[5 & 6]": ("arrayElement(tags, (5 & 6) + 1)", False),
    "tags[5 | 6]": ("arrayElement(tags, (5 | 6) + 1)", False),
    "tags[1 + 2 & 3]": ("arrayElement(tags, (1 + 2 & 3) + 1)", False),
}


@pytest.mark.parametrize("text", SUBSCRIPT_WAYS)
def test_a_subscript_is_advised_by_its_index(text):
    advice, offers = SUBSCRIPT_WAYS[text]
    with pytest.raises(ValueError) as e:
        parse(text)
    assert advice in str(e.value) and "array literal" not in str(e.value)
    assert (CLICKHOUSE_TEXT in str(e.value)) == offers
    if offers:
        assert clickhouse_problem(text) is None
    for kwargs in ({"question": True}, {"named": True}):
        with pytest.raises(ValueError) as e:
            parse(text, **kwargs)
        assert advice in str(e.value) and CLICKHOUSE_TEXT not in str(e.value)


# The advice names the subject only when it is a column. A placeholder such as `x` can be
# a column of the model (`f(x)[1]`), and would be read as one.
@pytest.mark.parametrize(
    "text", ["f(x)[1]", "f(x)[n]", "f(x)[0]", "(a + b)[n]", "CASE WHEN x THEN y END[1]"]
)
def test_a_subscript_of_a_subject_that_is_no_column_names_no_column(text):
    with pytest.raises(ValueError) as e:
        parse(text)
    message = str(e.value).removesuffix(f": {text!r}")
    assert "arrayElement(<the array>, " in message
    assert "arrayElement(x" not in message and "arrayElement(a" not in message


# SQLGlot reads `array(1, 2)[1]` as the array literal `[1]` and drops the call, so the tree
# has no subscript: the tokens say the `[` follows a call. A valid `array(...)` call beside
# a subscript is not a literal either.
ARRAY_CALL_SUBSCRIPTS = {
    "array(1, 2)[1] = 1": "arrayElement(<the array>, 2)",
    "ARRAY(1, 2)[1] = 1": "arrayElement(<the array>, 2)",
    "array(1, 2)[n] = 1": "arrayElement(<the array>, n)",
    "x = array(1, 2)[n + 1]": "arrayElement(<the array>, n + 1)",
    "array(1, 2)[1:2] IS NOT NULL": "arraySlice(x, offset, length)",
    "coalesce(array(1, 2), array(3))[1] = 1": "arrayElement(<the array>, 2)",
    "array(1, 2)[1] + tags[n]": "arrayElement(<the array>, 2)",
    "array(1, 2) = tags[n]": "arrayElement(tags, n)",
    "array(1, 2) = tags[1]": "arrayElement(tags, 2)",
    "has(array(1, 2), 1) AND tags[1] = 1": "arrayElement(tags, 2)",
}


@pytest.mark.parametrize("text", ARRAY_CALL_SUBSCRIPTS)
def test_a_subscript_of_an_array_call_is_not_told_it_is_an_array_literal(text):
    for kwargs in ({}, {"question": True}):
        with pytest.raises(ValueError) as e:
            parse(text, **kwargs)
        assert ARRAY_CALL_SUBSCRIPTS[text] in str(e.value)
        assert "array literal" not in str(e.value)


def test_an_array_literal_before_a_subscript_is_still_told_it_is_a_literal():
    with pytest.raises(ValueError, match="array literals"):
        parse("tags = [1, 2] AND array(1, 2)[1] = 1")


def test_an_array_call_is_not_refused():
    assert to_clickhouse(parse("has(array(1, 2), x)"))


def test_a_slice_is_advised_as_arraySlice():
    with pytest.raises(ValueError, match=r"arraySlice\(x, offset, length\)"):
        parse("tags[1:2]")


# ClickHouse has no `a:b` in an array literal either: the server answers it with a syntax
# error, so no CLICKHOUSE text is offered for one.
@pytest.mark.parametrize("text", ["[1:2]", "[n, 1:2]", "[[1:2]]", "has([1:2], 1)"])
def test_a_slice_in_an_array_literal_is_refused_in_both_kinds_of_text(clickhouse, text):
    problem = clickhouse_problem(text)
    assert problem is not None and "ClickHouse has no 'a:b' slice" in problem
    with pytest.raises(DatabaseError, match="SYNTAX_ERROR"):
        clickhouse.query(f"SELECT {text} FROM (SELECT 1 AS n)")
    with pytest.raises(ValueError) as e:
        parse(text)
    assert CLICKHOUSE_TEXT not in str(e.value)


# SQLGlot reads the colon of `a ? b : c` in brackets as a slice's. ClickHouse has the
# ternary, the executor does not read it: if() says the same and is read.
TERNARY_SUBSCRIPTS = ["tags[a ? 1 : 2]", "array(10, 20)[a ? 1 : 2]", "tags[n > 0 ? 2 : 1]"]


@pytest.mark.parametrize("text", [*TERNARY_SUBSCRIPTS, "[a ? 1 : 2]"])
def test_a_ternary_in_a_clickhouse_text_is_advised_as_if(text):
    problem = clickhouse_problem(text)
    assert problem is not None and "if(a, 1, 2)" in problem and "slice" not in problem, problem


@pytest.mark.parametrize("text", TERNARY_SUBSCRIPTS)
def test_a_ternary_subscript_in_ossie_sql_is_not_told_of_a_slice(text):
    with pytest.raises(ValueError) as e:
        parse(text)
    assert "if(a, 1, 2)" in str(e.value) and "slice" not in str(e.value)


def test_the_if_advised_for_a_ternary_subscript_returns_what_the_ternary_does(clickhouse):
    text = "tags[if(a, 1, 2)]"
    assert clickhouse_problem(text) is None
    row = "FROM (SELECT [10, 20] AS tags, false AS a)"
    written = clickhouse.query(f"SELECT tags[a ? 1 : 2] {row}").result_rows
    assert written == [(20,)]
    sql = to_clickhouse(parse(ClickHouseText(text)))
    assert clickhouse.query(f"SELECT {sql} {row}").result_rows == written


# A colon inside a map or an inner subscript makes no slice of the outer one.
@pytest.mark.parametrize(
    "text", ["array(1, 2)[{'a': 1}['a']]", "array(1, 2)[tags[1:2][1]]", "array(1, 2)[m['1:2']]"]
)
def test_a_colon_deeper_in_an_array_subscript_is_no_slice(text):
    problem = clickhouse_problem(text)
    assert problem is not None and "arrayElement(array(1, 2), 1)" in problem, problem
    with pytest.raises(ValueError) as e:
        parse(text)
    assert "'x[i]' subscripts" in str(e.value) and "slices are not" not in str(e.value)


# A second index is not one to drop: the advice keeps both, in a form both kinds of text
# accept.
ONE_INDEX = "a subscript takes one index; write arrayElement(arrayElement(x, i), j)"


@pytest.mark.parametrize(
    "text", ["tags[1,2]", "tags[n,m]", "array(3, 4)[1,2]", "f(x)[n,1]", "m['a','b']"]
)
def test_two_indexes_in_ossie_sql_are_told_a_subscript_takes_one(text):
    for kwargs in ({}, {"question": True}, {"field": True}):
        with pytest.raises(ValueError) as e:
            parse(text, **kwargs)
        assert ONE_INDEX in str(e.value) and CLICKHOUSE_TEXT not in str(e.value)


def test_two_indexes_after_array_in_a_clickhouse_text_are_told_a_subscript_takes_one():
    problem = clickhouse_problem("array(3, 4)[1,2]")
    assert problem is not None and ONE_INDEX in problem, problem


def test_the_form_advised_for_two_indexes_returns_the_inner_element(clickhouse):
    text = "arrayElement(arrayElement(tags, 2), 1)"
    assert clickhouse_problem(text) is None
    row = "FROM (SELECT [[10, 20], [30, 40]] AS tags)"
    for tree in (parse(text), parse(ClickHouseText(text))):
        assert clickhouse.query(f"SELECT {to_clickhouse(tree)} {row}").result_rows == [(30,)]


def test_a_number_index_says_it_counts_from_0_here():
    with pytest.raises(ValueError, match="counts? from 0") as e:
        parse("tags[1]")
    assert "arrayElement(tags, 2)" in str(e.value)


# What each form returned before 0.20.0 refused it, which counted an integer index from 0
# (SQLGlot 30.40 sent x[i + 1]), written out, and what the advice returns, on one row of
# tags = [10, 20, 30], n = 1, m = {'color': 'red'}, s = 'ab', a = true, d = 2026-01-01.
OLD_AND_ADVISED = [
    ("tags[1]", "arrayElement(tags, 2)", 20),
    ("tags[0]", "arrayElement(tags, 1)", 10),
    ("tags[1 + 1]", "arrayElement(tags, 3)", 30),
    ("tags[n]", "arrayElement(tags, n)", 10),
    ("tags[n + 1]", "arrayElement(tags, n + 1)", 20),
    ("m['color']", "arrayElement(m, 'color')", "red"),
    # The element before the first: the default, as ONE_ROW's array is a constant.
    ("tags[-1]", "arrayElement(tags, 0)", 0),
    ("tags[LENGTH(s)]", "arrayElement(tags, LENGTH(s) + 1)", 30),
    ("tags[LENGTH(s) - 1]", "arrayElement(tags, LENGTH(s) - 1 + 1)", 20),
    ("tags[CAST(n AS INT)]", "arrayElement(tags, CAST(n AS INT) + 1)", 20),
    ("tags[YEAR(d)]", "arrayElement(tags, YEAR(d) + 1)", 0),  # past the end: the default
    ("tags[7 % 2]", "arrayElement(tags, 7 % 2 + 1)", 20),
    (
        "tags[CASE WHEN a THEN 1 ELSE 2 END]",
        "arrayElement(tags, CASE WHEN a THEN 1 ELSE 2 END + 1)",
        20,
    ),
    ("tags[POSITION('b' IN s)]", "arrayElement(tags, POSITION('b' IN s) + 1)", 30),
    ("tags[DATEDIFF(day, d, d)]", "arrayElement(tags, DATEDIFF(day, d, d) + 1)", 10),
]
ONE_ROW = (
    "FROM (SELECT [10, 20, 30] AS tags, 1 AS n, map('color', 'red') AS m, 'ab' AS s, "
    "true AS a, toDate('2026-01-01') AS d)"
)


@pytest.mark.parametrize(("old", "advised", "element"), OLD_AND_ADVISED)
def test_the_advised_element_is_the_one_the_subscript_returned(clickhouse, old, advised, element):
    with pytest.raises(ValueError) as e:
        parse(old)
    assert advised in str(e.value)
    got = clickhouse.query(f"SELECT {to_clickhouse(advised)} {ONE_ROW}").result_rows
    assert got == [(element,)]


# A CLICKHOUSE text counts from 1, as written: ClickHouse's own reading of the subscript.
# parse() keeps SQLGlot from adding 1 to the index.
CLICKHOUSE_SUBSCRIPTS = {
    "tags[1]": 10,
    "tags[2]": 20,
    "tags[-1]": 30,
    "tags[-3]": 10,
    "tags[1 + 1]": 20,
    "tags[3 - 1]": 20,
    "tags[n]": 10,
    "tags[n + 1]": 20,
    "splitByChar(',', s)[1]": "a",
    "splitByChar(',', s)[2]": "b",
    "splitByChar(',', s)[-1]": "c",
    "splitByChar(',', s)[1 + 1]": "b",
    "arrayMap(x -> x * 2, tags)[1]": 20,
    "m['color']": "red",
}
ONE_ROW_S = "FROM (SELECT [10, 20, 30] AS tags, 1 AS n, map('color', 'red') AS m, 'a,b,c' AS s)"


@pytest.mark.parametrize("text", CLICKHOUSE_SUBSCRIPTS)
def test_a_subscript_in_a_clickhouse_text_counts_from_1_as_written(clickhouse, text):
    assert clickhouse_problem(text) is None
    sql = to_clickhouse(parse(ClickHouseText(text)))
    got = clickhouse.query(f"SELECT {sql} {ONE_ROW_S}").result_rows
    assert got == [(CLICKHOUSE_SUBSCRIPTS[text],)], sql


@pytest.mark.parametrize("text", ["tags[n]", "m['color']", "tags[n + 1]"])
def test_the_clickhouse_text_offered_for_a_subscript_runs_as_written(clickhouse, text):
    assert clickhouse_problem(text) is None
    sql = to_clickhouse(parse(ClickHouseText(text)))
    before = sqlglot.transpile(text, write="clickhouse")[0]
    assert clickhouse.query(f"SELECT {sql} {ONE_ROW}").result_rows == (
        clickhouse.query(f"SELECT {before} {ONE_ROW}").result_rows
    )


# An integer index counts from 0 here and from 1 in a CLICKHOUSE text, so a text with one
# would return another element there, whatever the construct the refusal is about.
@pytest.mark.parametrize(
    "text",
    [
        "m['color'] = tags[1]",
        "tags[n] + tags[1]",
        "x[1]['a']",
        "x[x[1]]",
        "[tags[1], 2]",
        "x IN [tags[1]]",
    ],
)
def test_no_clickhouse_text_is_offered_for_an_expression_with_an_integer_index(text):
    assert clickhouse_problem(text) is None  # it is accepted, and means something else
    for kwargs in ({}, {"field": True}):
        with pytest.raises(ValueError) as e:
            parse(text, **kwargs)
        assert CLICKHOUSE_TEXT not in str(e.value)


# parse() marks a CLICKHOUSE text's subscripts as counted from 1, and SQLGlot's default
# dialect, which messages are written in, would then print tags[1] as tags[0].
@pytest.mark.parametrize(
    "text",
    ["TO_CHAR(d, tags[1])", "AGG(t.m) FILTER (WHERE 1) OVER (PARTITION BY tags[1])"],
)
def test_a_message_shows_a_clickhouse_subscript_as_written(text):
    problem = clickhouse_problem(text)
    assert "tags[1]" in problem and "tags[0]" not in problem, problem


# A name after a dot is a name, also where the word is an operator's.
@pytest.mark.parametrize("text", ["t.like NOT IN (1)", "t.between NOT IN (1)"])
def test_a_column_named_as_an_operator_takes_not_in(text):
    for kwargs in ({}, {"question": True}, {"field": True}):
        assert isinstance(parse(text, **kwargs), exp.Not)


# A name after a dot is a name, also where the word is a keyword that a comma may not
# follow.
NAMED_AS_A_KEYWORD = [
    "COALESCE(t.distinct, 1)",
    "t.x IN (t.distinct, 1)",
    "COUNT(DISTINCT t.distinct, t.x)",
    "SUM(t.x) OVER (ORDER BY t.distinct, t.x)",
    "COALESCE(t.partitioned_by, 1)",
    "t.x IN (t.partitioned_by, 1)",
    "COUNT(DISTINCT t.partitioned_by, t.x)",
    "SUM(t.x) OVER (ORDER BY t.partitioned_by, t.x)",
]


@pytest.mark.parametrize("text", NAMED_AS_A_KEYWORD)
def test_a_column_named_as_a_keyword_can_come_before_a_comma(text):
    for kwargs in ({}, {"question": True}, {"field": True}):
        parse(text, **kwargs)
    assert clickhouse_problem(text) is None


@pytest.mark.parametrize("text", NAMED_AS_A_KEYWORD)
def test_a_column_named_as_a_keyword_runs_before_a_comma(clickhouse, text):
    row = "FROM (SELECT 5 AS `distinct`, 6 AS partitioned_by, 7 AS x) AS t"
    written = clickhouse.query(f"SELECT {text} {row}").result_rows
    assert clickhouse.query(f"SELECT {to_clickhouse(text)} {row}").result_rows == written


# SQLGlot writes `a IS NOT NULL` and `a NOT IN (1)` as a NOT around the predicate: the
# author wrote no NOT in the place of an operand, and is told of the chain.
@pytest.mark.parametrize(
    "text",
    [
        "x IN (a IS NOT NULL)",
        "x IN (a NOT IN (1), b)",
        "x IN (a NOT BETWEEN 1 AND 2)",
        "x NOT IN (a NOT LIKE 'b')",
    ],
)
def test_a_negated_predicate_as_an_operand_is_a_chain(text):
    with pytest.raises(ValueError, match="comparisons do not chain"):
        parse(text)


@pytest.mark.parametrize("bound", ["a IS NOT NULL", "a IS NULL", "a = 1", "a IN (1)"])
def test_a_comparison_as_a_bound_of_between_is_told_to_be_parenthesized(bound):
    # A bound ends where a comparison starts, so the AND is missing there.
    with pytest.raises(ValueError, match="parenthesize a bound that is a comparison"):
        parse(f"x BETWEEN {bound} AND b")
    parse(f"x BETWEEN ({bound}) AND b")


# A NOT the author wrote is told of the NOT, also around a predicate: the advice for a
# chain, (a = b) = c, would leave the NOT in its place and be refused again.
@pytest.mark.parametrize(
    "text",
    [
        "x IN (NOT a = b)",
        "x IN (NOT a IS NULL)",
        "x IN (NOT a LIKE 'b')",
        "x IN (b, NOT a IN (1))",
        "x NOT IN (NOT a BETWEEN 1 AND 2)",
        "x BETWEEN NOT a = 1 AND b",
        "x BETWEEN a AND NOT b = 1",
    ],
)
def test_a_written_not_around_a_predicate_is_told_of_the_not(text):
    for kwargs in ({}, {"question": True}, {"field": True}):
        with pytest.raises(ValueError, match="NOT is not an operand"):
            parse(text, **kwargs)
    assert clickhouse_problem(text) is None


# NOT RLIKE, NOT REGEXP and NOT SIMILAR TO are a NOT of SQLGlot's around the predicate, as
# NOT IN is: the author wrote no NOT in the place of an operand, and each is accepted as
# its positive form is.
@pytest.mark.parametrize(
    "text",
    [
        "x IN (a NOT RLIKE 'b')",
        "x IN (a NOT REGEXP 'b')",
        "x IN (a NOT SIMILAR TO 'b')",
        "x NOT IN (a NOT RLIKE 'b', c)",
        "x BETWEEN (a NOT RLIKE 'b') AND a NOT REGEXP 'c'",
    ],
)
def test_a_negated_match_as_an_operand_is_accepted(text):
    for kwargs in ({}, {"question": True}, {"field": True}):
        parse(text, **kwargs)
    assert clickhouse_problem(text) is None


@pytest.mark.parametrize("text", ["x IN (a NOT RLIKE 'b')", "x IN (a NOT REGEXP 'b')"])
def test_a_negated_match_in_a_list_is_false_where_the_text_matches(clickhouse, text):
    # 'abc' matches 'b', so the list holds false, which the 0 of x equals.
    rows = clickhouse.query(f"SELECT {to_clickhouse(text)} FROM (SELECT 0 AS x, 'abc' AS a)")
    assert rows.result_rows == [(1,)]


# SQLGlot raises an AttributeError of its own on `{:}` (a canary in test_canaries.py).
@pytest.mark.parametrize("text", ["{:}", "x[{:}]"])
def test_a_text_sqlglot_fails_on_is_one_that_cannot_be_parsed(text):
    for kwargs in ({}, {"question": True}, {"field": True}):
        with pytest.raises(ValueError, match="cannot parse"):
            parse(text, **kwargs)
    with pytest.raises(ValueError, match="cannot parse"):
        parse(ClickHouseText(text))
    assert "cannot parse" in clickhouse_problem(text)


@pytest.mark.parametrize("text", VENDOR_SYNTAX)
def test_ossie_sql_refuses_vendor_syntax(text):
    with pytest.raises(ValueError, match=re.escape(VENDOR_SYNTAX[text])):
        parse(text)
    with pytest.raises(ValueError, match=re.escape(VENDOR_SYNTAX[text])):
        parse(text, question=True)


@pytest.mark.parametrize(
    "text",
    [
        "orders.amount IN (SELECT * FROM x)",
        "EXISTS(SELECT *)",
        "(SELECT *) > 1",
        "x::int IN (SELECT 1)",
    ],
)
def test_a_subquery_is_refused_as_one_before_its_star_or_its_syntax(text):
    # Refused for what it is, not for the star in it or another vendor form.
    for kwargs in ({}, {"question": True}, {"named": True}):
        with pytest.raises(ValueError, match="is not allowed in an Ossie expression") as e:
            parse(text, **kwargs)
        assert "'*'" not in str(e.value) and "'::'" not in str(e.value)


def test_a_reserved_call_is_refused_for_the_call_not_for_its_star():
    with pytest.raises(ValueError, match="METRIC"):
        parse("METRIC(*)")
    with pytest.raises(ValueError, match="AGG"):
        parse("AGG(*)")


@pytest.mark.parametrize("text", VENDOR_SYNTAX)
def test_a_clickhouse_text_keeps_its_syntax(text):
    # Read as the text says, then judged by whether the SQL sent is that text
    # (clickhouse_problem); parse() does not refuse it for its form.
    parse(ClickHouseText(text))


@pytest.mark.parametrize(
    "text",
    [
        "COUNT(*)",
        "COUNT(*) FILTER (WHERE a > 1)",
        "COUNT(*) OVER (PARTITION BY a)",
        "COUNT(*) OVER ()",
        "a * b",
        "'a::b'",
        "'[a]'",
        '"a[b]"',
        "x -- a::b",
        "ARRAY_SIZE(ARRAY(1, 2))",
    ],
)
def test_ossie_sql_keeps_what_the_grammar_has(text):
    parse(text)


STATEMENT_WORDS = [
    "alter", "call", "comment", "create", "drop", "execute", "explain", "fetch", "if", "load",
    "optimize", "prepare", "release", "rename", "savepoint", "show", "vacuum",
]  # fmt: skip


@pytest.mark.parametrize("word", STATEMENT_WORDS)
@pytest.mark.parametrize("kind", [str, ClickHouseText])
def test_a_name_that_begins_a_statement_to_sqlglot_is_a_name(word, kind):
    assert parse(kind(word)) == exp.column(word)
    assert parse(kind(f"{word} -- a note")) == exp.column(word)
    for text in (f"{word} > 'a'", f"{word} * 100", f"{word} IS NULL"):
        assert parse(kind(text)).find(exp.Column).name == word
    for text in (word, f"{word}*100", f"{word} > 'a'"):
        assert clickhouse_problem(text) is None


@pytest.mark.parametrize("frame", ["RANGE 1 + 1 PRECEDING", "RANGE 0.5 + z PRECEDING"])
def test_a_frame_of_range_is_refused_as_a_frame(frame):
    with pytest.raises(ValueError, match="frame"):
        to_clickhouse(f"SUM(x) OVER (ORDER BY y {frame})")
