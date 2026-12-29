"""Whether an expression that stands for a condition is one.

The spec's filter is a boolean expression (wide_table_semantics.md, section 3.4) and FILTER
(WHERE ...) takes a predicate (expression_language.md). ClickHouse takes a number in WHERE and
HAVING, non-zero for true, so `orders.amount` alone filtered the rows with an amount
(docs/decisions/filter-is-a-condition.md).
"""

from __future__ import annotations

import re
from collections.abc import Callable

from sqlglot import exp

from dactopus_ossie_clickhouse._vendor.ossie import OssieDataType

NUMBER, TEXT, TIME = "a number", "text", "a date or time"
CLOCK, SPAN = "a time of day", "an interval"

_DATATYPES = {
    OssieDataType.STRING: TEXT,
    OssieDataType.INTEGER: NUMBER,
    OssieDataType.DECIMAL: NUMBER,
    OssieDataType.FLOAT: NUMBER,
    OssieDataType.DATE: TIME,
    OssieDataType.TIME: CLOCK,
    OssieDataType.DATE_TIME: TIME,
    OssieDataType.DATE_TIME_TZ: TIME,
}
# Int8 and UInt8 are left out: ClickHouse's own comparisons are UInt8, and tables from before
# its Bool keep flags in either.
_COLUMN_TYPES = [
    (re.compile(r"U?Int(16|32|64|128|256)|Float(32|64)|BFloat16|Decimal(32|64|128|256)?"), NUMBER),
    (re.compile(r"String|FixedString"), TEXT),
    (re.compile(r"Date(32|Time|Time64)?"), TIME),
    (re.compile(r"Time(64)?"), CLOCK),
]
_CASTS = [
    (exp.DataType.TEXT_TYPES, TEXT),
    ({exp.DType.TIME, exp.DType.TIMETZ}, CLOCK),
    (exp.DataType.TEMPORAL_TYPES, TIME),
    (exp.DataType.NUMERIC_TYPES - {exp.DType.TINYINT, exp.DType.UTINYINT, exp.DType.BIT}, NUMBER),
]
# The functions of the spec with one type of result, whatever their arguments.
_RESULTS = {
    NUMBER: (
        exp.Sum, exp.Count, exp.Avg, exp.Stddev, exp.StddevPop, exp.StddevSamp, exp.Variance,
        exp.VariancePop, exp.Median, exp.PercentileCont, exp.ApproxDistinct, exp.Year,
        exp.Quarter, exp.Month, exp.Day, exp.DayOfYear, exp.Hour, exp.Minute, exp.Second,
        exp.Extract, exp.DateDiff, exp.Length, exp.StrPosition, exp.RegexpCount, exp.Abs,
        exp.Round, exp.Floor, exp.Ceil, exp.Trunc, exp.Mod, exp.Sign, exp.Pow, exp.Sqrt, exp.Exp,
        exp.Ln, exp.Log, exp.Sin, exp.Cos, exp.Tan, exp.Asin, exp.Acos, exp.Atan, exp.Atan2,
        exp.Radians, exp.Degrees, exp.Pi, exp.RowNumber, exp.Rank, exp.DenseRank, exp.Ntile,
        exp.PercentRank, exp.CumeDist, exp.Mul, exp.Div, exp.Neg,
    ),
    TEXT: (
        exp.Concat, exp.Lower, exp.Upper, exp.Trim, exp.Left, exp.Right, exp.Substring,
        exp.Replace, exp.SplitPart, exp.RegexpExtract, exp.RegexpReplace, exp.ToChar, exp.DPipe,
    ),
    TIME: (exp.CurrentDate, exp.CurrentTimestamp, exp.DateTrunc, exp.DateAdd),
    CLOCK: (exp.CurrentTime,),
    SPAN: (exp.Interval,),
}  # fmt: skip
# The same of those SQLGlot has no node for.
_NAMED_RESULTS = {
    "TO_DATE": TIME,
    "TO_TIMESTAMP": TIME,
    "APPROX_PERCENTILE": NUMBER,
    "ZEROIFNULL": NUMBER,
    "NULLIFZERO": NUMBER,
}
# These return their argument, or a value of its type.
_SAME = (
    exp.Paren, exp.Filter, exp.Window, exp.IgnoreNulls, exp.RespectNulls, exp.Max, exp.Min,
    exp.Nullif, exp.Lag, exp.Lead, exp.FirstValue, exp.LastValue, exp.NthValue,
    exp.PercentileDisc,
)  # fmt: skip


def datatype_kind(datatype: OssieDataType | None) -> str | None:
    """What a value of a declared type is, or None for a Boolean, Opaque or none declared."""
    return _DATATYPES.get(datatype) if datatype else None


def column_kind(clickhouse_type: str | None) -> str | None:
    """What a column of the server is, or None when it may hold a condition."""
    name = clickhouse_type or ""
    while wrapped := re.fullmatch(r"(?:Nullable|LowCardinality)\((.*)\)", name):
        name = wrapped[1]
    name = name.partition("(")[0]
    return next((kind for pattern, kind in _COLUMN_TYPES if pattern.fullmatch(name)), None)


def value_kind(node: exp.Expression, of_column: Callable[[exp.Column], str | None]) -> str | None:
    """What ``node`` is when its type is known and is not boolean, or None: a condition, or a
    value whose type nothing here says. ``of_column`` says it of a name."""
    if isinstance(node, exp.Column):
        return of_column(node)
    if isinstance(node, exp.Literal):
        return TEXT if node.is_string else NUMBER
    if isinstance(node, exp.WithinGroup):
        if isinstance(node.this, exp.PercentileDisc):  # a value of what it orders by
            return value_kind(node.expression.expressions[0].this, of_column)
        return value_kind(node.this, of_column)
    if isinstance(node, _SAME):
        return value_kind(node.this, of_column)
    if isinstance(node, exp.Cast):  # TRY_CAST too
        return next((kind for types, kind in _CASTS if node.to.this in types), None)
    if isinstance(node, exp.Add | exp.Sub):
        return _sum_kind(node, of_column)
    if (branches := _branches(node)) is not None:
        # One branch that is a condition, or may be, says what the author means.
        kinds = [value_kind(b, of_column) for b in branches if not isinstance(b, exp.Null)]
        return kinds[0] if kinds and all(kinds) else None
    if isinstance(node, exp.Anonymous):
        if node.name.upper() == "AGG":  # AGG(dataset.metric), a metric's name
            return of_column(node.expressions[0])
        return _NAMED_RESULTS.get(node.name.upper())
    return next((kind for kind, nodes in _RESULTS.items() if isinstance(node, nodes)), None)


def _sum_kind(node: exp.Add | exp.Sub, of_column: Callable[[exp.Column], str | None]) -> str | None:
    steps = []
    while isinstance(node, exp.Add | exp.Sub):  # a loop: a sum may have a thousand terms
        steps.append((isinstance(node, exp.Sub), node.expression))
        node = node.this
    kind = value_kind(node, of_column)
    for subtracted, term in reversed(steps):
        sides = {kind, value_kind(term, of_column)}
        if subtracted and sides <= {TIME, CLOCK}:
            kind = NUMBER  # the difference of two dates
        elif sides == {None, SPAN}:
            kind = TIME
        else:
            kind = next((k for k in (TIME, CLOCK, SPAN) if k in sides), NUMBER)
    return kind


def _branches(node: exp.Expression) -> list[exp.Expression] | None:
    """The values ``node`` returns one of, or None."""
    if isinstance(node, exp.Case):
        found = [branch.args["true"] for branch in node.args["ifs"]] + [node.args.get("default")]
    elif isinstance(node, exp.If):
        found = [node.args["true"], node.args.get("false")]
    elif isinstance(node, exp.Nvl2):
        found = [node.args["true"], node.args.get("false")]
    elif isinstance(node, exp.Coalesce | exp.Greatest | exp.Least):
        found = [node.this, *node.expressions]
    elif isinstance(node, exp.Anonymous) and node.name.upper() == "IFF":
        found = node.expressions[1:]
    else:
        return None
    return [b for b in found if b is not None]


def condition_problem(
    node: exp.Expression, expression: str, of_column: Callable[[exp.Column], str | None]
) -> str | None:
    """Why ``node``, a condition written in ``expression``, is none, with what to write, or
    None. Each side of AND and OR, and what NOT negates, is a condition of its own."""
    pending = [node]  # a stack: a filter may join a thousand terms
    while pending:
        inner = pending.pop().unnest()
        if isinstance(inner, exp.And | exp.Or):
            pending += [inner.expression, inner.this]
        elif isinstance(inner, exp.Not):
            pending.append(inner.this)
        elif kind := value_kind(inner, of_column):
            return _refusal(inner, kind, expression)
    return None


def _refusal(node: exp.Expression, kind: str, expression: str) -> str:
    # SQLGlot prints a function under its own name (POSITION as STR_POSITION), so its text is
    # shown only where the author wrote the same; a whole filter is shown as it is written.
    text = node.sql()
    if node.root().unnest() is node:
        text, subject = expression, repr(expression)
    elif _plain(text) in _plain(expression):
        subject = f"{text} in {expression!r}"
    else:
        return f"a condition in {expression!r} is {kind}; compare it with a value"
    shown = f"({text})" if isinstance(node, exp.Binary) else text
    write = {
        NUMBER: f", as in {shown} <> 0",
        TEXT: f", as in {shown} = 'value'",
        TIME: f", as in {shown} >= DATE '2026-01-31'",
    }.get(kind, " with a value")
    return f"{subject} is {kind}, not a condition; compare it{write}"


def _plain(text: str) -> str:
    return re.sub(r"\s", "", text).upper()
