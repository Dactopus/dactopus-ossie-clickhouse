"""Translate Ossie expressions to ClickHouse SQL.

Parsing uses SQLGlot's default (ANSI-like) dialect plus the few spec shapes
it gets wrong, typing only the spec's function catalog; any other function
reaches ClickHouse as written. Generation uses SQLGlot's ClickHouse dialect
after rewriting the spec functions ClickHouse lacks. Every rewrite works on
the AST, never on SQL text.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Sequence
from decimal import Decimal
from functools import cache

import sqlglot
import sqlglot.errors
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.helper import seq_get
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.parser import Parser
from sqlglot.tokens import Token, TokenType

from dactopus_ossie_clickhouse._vendor.ossie import (
    OssieDataset,
    OssieExpression,
    OssieSemanticModel,
)
from dactopus_ossie_clickhouse.model import (
    CLICKHOUSE_DIALECT,
    DEFAULT_TIME_ZONE,
    SOURCE_QUALIFIER,
    all_metrics,
    dialects_of,
    expression_choice,
    reads_source,
)


class ClickHouseText(str):
    """An expression text in the CLICKHOUSE dialect. pick_expression is the one place
    that knows which text was picked, and it hands the dialect on in the type: parse()
    reads only the text of this type as one a vendor wrote, where the spec's reserved
    METRIC is a function of the server like any other (see METRIC_RULE)."""


def pick_expression(expression: OssieExpression) -> str:
    """The expression text we translate (model.expression_choice). A text in the
    CLICKHOUSE dialect is a ClickHouseText, and is refused unless it reaches ClickHouse
    as written (clickhouse_problem), so every layer that reads an expression reads it
    here."""
    choice = expression_choice(expression)
    if choice is None:
        raise ValueError(f"no expression in a supported dialect (has {dialects_of(expression)})")
    dialect, text = choice
    if dialect == CLICKHOUSE_DIALECT and (problem := clickhouse_problem(text)):
        raise ValueError(f"{problem}: {text!r}")
    return ClickHouseText(text) if dialect == CLICKHOUSE_DIALECT else text


# --- parsing ----------------------------------------------------------------


# Spec signatures of the functions rewritten below or by SQLGlot's ClickHouse
# generator, checked on the arguments as written. The default dialect also
# parses other engines' longer forms, such as Snowflake's REGEXP_COUNT(str,
# pattern, position, flags). They are not the spec's, and a rewrite may drop
# the extra arguments and return a different value, so parse() rejects them:
# SQLGlot prints REGEXP_LIKE(s, p, 'i') as match(s, p), MOD(a, b, c) as a % b,
# LOG10() as LOG(10). A longer form in brackets is not the spec's either, but
# reaches ClickHouse whole and means there what it means in DuckDB, Snowflake or
# Postgres, so it stays, as a function outside the catalog would ("Dialect
# Extensions").
_SIGNATURES = {
    "APPROX_PERCENTILE": ("APPROX_PERCENTILE(expr, p)", 2, 2),
    "TO_DATE": ("TO_DATE(string[, format])", 1, 2),
    "TO_TIMESTAMP": ("TO_TIMESTAMP(string[, format])", 1, 2),
    "IFF": ("IFF(condition, true_result, false_result)", 3, 3),
    "ZEROIFNULL": ("ZEROIFNULL(expr)", 1, 1),
    "NULLIFZERO": ("NULLIFZERO(expr)", 1, 1),
    "MEDIAN": ("MEDIAN(expr)", 1, 1),
    "PERCENTILE_CONT": ("PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY expr)", 1, 1),
    "PERCENTILE_DISC": ("PERCENTILE_DISC(p) WITHIN GROUP (ORDER BY expr)", 1, 1),
    "CURRENT_DATE": ("CURRENT_DATE()", 0, 0),
    "CURRENT_TIME": ("CURRENT_TIME()", 0, 0),
    "CURRENT_TIMESTAMP": ("CURRENT_TIMESTAMP()", 0, 0),
    "DATE_TRUNC": ("DATE_TRUNC(part, date_expr[, zone])", 2, 3),
    "LENGTH": ("LENGTH(str)", 1, 1),
    "LTRIM": ("LTRIM(str[, characters])", 1, 2),
    "RTRIM": ("RTRIM(str[, characters])", 1, 2),
    "CHARINDEX": ("CHARINDEX(substr, str[, start])", 2, 3),
    "REGEXP_LIKE": ("REGEXP_LIKE(str, pattern)", 2, 2),
    "REGEXP_EXTRACT": ("REGEXP_EXTRACT(str, pattern[, group])", 2, 3),
    "ROUND": ("ROUND(x[, d])", 1, 2),
    "FLOOR": ("FLOOR(x[, d])", 1, 2),
    "CEIL": ("CEIL(x[, d])", 1, 2),
    "CEILING": ("CEILING(x[, d])", 1, 2),
    "MOD": ("MOD(x, y)", 2, 2),
    "LOG": ("LOG(base, x)", 2, 2),
    "LOG10": ("LOG10(x)", 1, 1),
    "TO_CHAR": ("TO_CHAR(date_expr, format)", 2, 2),
    "SPLIT_PART": ("SPLIT_PART(str, delimiter, part)", 3, 3),
    "REGEXP_COUNT": ("REGEXP_COUNT(str, pattern)", 2, 2),
    "CONTAINS": ("CONTAINS(str, substr)", 2, 2),
    "DAYOFYEAR": ("DAYOFYEAR(date_expr)", 1, 1),
    "DATEADD": ("DATEADD(part, amount, date_expr)", 3, 3),
    "DATEDIFF": ("DATEDIFF(part, start_date, end_date)", 3, 3),
    "DATE_PART": ("DATE_PART(part, date_expr)", 2, 2),
    "LAG": ("LAG(expr[, offset[, default]])", 1, 3),
    "LEAD": ("LEAD(expr[, offset[, default]])", 1, 3),
    "NTH_VALUE": ("NTH_VALUE(expr, n)", 2, 2),
    "FIRST_VALUE": ("FIRST_VALUE(expr)", 1, 1),
    "LAST_VALUE": ("LAST_VALUE(expr)", 1, 1),
    "GREATEST": ("GREATEST(x, y, ...)", 2, sys.maxsize),
    "LEAST": ("LEAST(x, y, ...)", 2, sys.maxsize),
}
# Added to the refusal of a call, by name and argument count, that engines read
# differently.
_HINTS = {
    ("LOG", 1): "LOG(x) is the natural logarithm in ClickHouse and base 10 in Postgres and "
    "DuckDB; write LN(x) or LOG(10, x)",
}

# Spec: supported date parts for EXTRACT and DATE_PART.
_DATE_PARTS = {
    "YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "DAYOFWEEK", "DAYOFYEAR",
    "HOUR", "MINUTE", "SECOND", "MILLISECOND",
}  # fmt: skip

# The spec's function catalog (core-spec/expression_language.md, "Aggregation
# Functions" through "Type Conversion Functions"): the names parse() gives
# SQLGlot's typed nodes, which a rewrite here or SQLGlot's ClickHouse generator
# translates. Any other function reaches ClickHouse as written, the spec's
# default for what it does not define ("Dialect Extensions"): SQLGlot knows
# many functions of other engines and would rename them, DAYOFWEEK(d) to
# DAY_OF_WEEK(d), which ClickHouse lacks, though it has DAYOFWEEK itself
# (docs/decisions/functions-pass-through.md).
_CATALOG = frozenset({
    # aggregates
    "SUM", "COUNT", "AVG", "MIN", "MAX", "STDDEV", "STDDEV_POP", "STDDEV_SAMP",
    "VARIANCE", "VAR_POP", "VAR_SAMP", "MEDIAN", "PERCENTILE_CONT", "PERCENTILE_DISC",
    "APPROX_COUNT_DISTINCT", "APPROX_PERCENTILE",
    # date and time
    "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP", "YEAR", "QUARTER", "MONTH",
    "DAY", "DAYOFYEAR", "HOUR", "MINUTE", "SECOND", "EXTRACT", "DATE_PART", "DATE_TRUNC",
    "DATEADD", "DATEDIFF", "TO_DATE", "TO_TIMESTAMP", "TO_CHAR",
    # strings
    "CONCAT", "LENGTH", "LOWER", "UPPER", "TRIM", "LTRIM", "RTRIM", "LEFT", "RIGHT",
    "SUBSTRING", "REPLACE", "SPLIT_PART", "POSITION", "CHARINDEX", "CONTAINS",
    "STARTSWITH", "ENDSWITH", "REGEXP_LIKE", "REGEXP_EXTRACT", "REGEXP_REPLACE",
    "REGEXP_COUNT",
    # math
    "ABS", "ROUND", "FLOOR", "CEIL", "CEILING", "TRUNC", "TRUNCATE", "MOD", "SIGN",
    "POWER", "SQRT", "EXP", "LN", "LOG", "LOG10", "SIN", "COS", "TAN", "ASIN", "ACOS",
    "ATAN", "ATAN2", "RADIANS", "DEGREES", "PI", "GREATEST", "LEAST",
    # conditionals
    "IF", "IFF", "NULLIF", "COALESCE", "IFNULL", "NVL", "NVL2", "ZEROIFNULL", "NULLIFZERO",
    # windows
    "ROW_NUMBER", "RANK", "DENSE_RANK", "NTILE", "PERCENT_RANK", "CUME_DIST", "LAG",
    "LEAD", "FIRST_VALUE", "LAST_VALUE", "NTH_VALUE",
    # type conversion
    "CAST", "TRY_CAST",
})  # fmt: skip


# Spec, "Date Truncation" and "Date Arithmetic": the part of DATE_TRUNC, DATEADD and
# DATEDIFF is one of these. DATE_TRUNC takes it as a string literal, the other two unquoted.
_SPEC_DATE_PARTS = ("year", "quarter", "month", "week", "day", "hour", "minute", "second")


def _written_part(part: exp.Expression, quoted: bool) -> tuple[str, bool, str | None]:
    """What was written as the part of a date function, whether it is one of the spec's
    eight in the spec's form, a string literal (``quoted``) or a bare word, and, when it
    names one of the eight in another form, that name in lower case. The node keeps
    the part as a Var or a string whatever was written: `day`, 'day' and "day" are alike
    there, so this is kept for parse() to check."""
    name = part.name.lower()
    is_string = isinstance(part, exp.Literal) and part.is_string
    is_word = isinstance(part, exp.Column) and not part.table
    if quoted:
        in_spec = is_string
    else:
        in_spec = is_word and not part.this.args.get("quoted")
    named = name in _SPEC_DATE_PARTS and (is_string or is_word)
    return part.sql(), in_spec and name in _SPEC_DATE_PARTS, None if in_spec or not named else name


# The nodes of the functions whose part parse() checks, with their names and the form the
# spec writes the part in: a string literal or a bare word.
_DATE_CALLS = {
    exp.DateDiff: ("DATEDIFF", False),
    exp.DateAdd: ("DATEADD", False),
    exp.DateTrunc: ("DATE_TRUNC", True),
}


def _part_problem(call: str, quoted: bool, written: str, fix: str | None) -> str:
    """Why the part of a date function is refused: the form, when the part is one of the
    eight written in the other, else the parts."""
    if fix:
        return (
            f"{call} takes the part as a string: write '{fix}'"
            if quoted
            else f"{call} takes the part without quotes: write {fix}"
        )
    form = "as a string, such as 'month'" if quoted else "without quotes"
    return f"{call} part {written} is not one of {', '.join(_SPEC_DATE_PARTS)}, written {form}"


def _date_delta(cls):
    """Spec puts the date part first: DATEADD(day, 7, d), DATEDIFF(day, d1, d2)."""

    def build(args: Sequence[exp.Expression]) -> exp.Expression:
        node = cls(this=args[2], expression=args[1], unit=args[0])
        node.meta["part"] = _written_part(args[0], quoted=False)
        return node

    return build


def _date_trunc(args: Sequence[exp.Expression]) -> exp.Expression:
    """DATE_TRUNC('month', d[, zone]); SQLGlot reads the bare word `month` as the string."""
    written = _written_part(args[0], quoted=True)
    node = exp.DateTrunc.from_arg_list(args)
    node.meta["part"] = written
    return node


def _date_part(args: Sequence[exp.Expression]) -> exp.Expression:
    """DATE_PART('year', d) is EXTRACT(YEAR FROM d); parse() checks the part."""
    part = args[0]
    if not (part.is_string or isinstance(part, exp.Column) and not part.table):
        raise sqlglot.errors.ParseError(f"DATE_PART: {part.sql()} is not a date part")
    return exp.Extract(this=exp.var(part.name.upper()), expression=args[1])


def _checked(name: str, build=None):
    """The builder for ``name``, rejecting argument counts outside its spec signature."""
    signature, low, high = _SIGNATURES[name]
    build = (
        build
        or Parser.FUNCTIONS.get(name)
        or (lambda args: exp.Anonymous(this=name, expressions=args))
    )

    def checked(args: Sequence[exp.Expression], **kwargs) -> exp.Expression:
        if not low <= len(args) <= high:
            hint = f"; {_HINTS[name, len(args)]}" if (name, len(args)) in _HINTS else ""
            raise sqlglot.errors.ParseError(
                f"expected {signature}, got {len(args)} argument(s){hint}"
            )
        return build(args, **kwargs)  # SQLGlot retries with dialect= on TypeError

    return checked


_BUILDERS = {
    "DATE_TRUNC": _date_trunc,
    "DATEADD": _date_delta(exp.DateAdd),
    "DATEDIFF": _date_delta(exp.DateDiff),
    "DATE_PART": _date_part,
}


def _closed(name: str, parser: Callable) -> Callable:
    """The parser of a special syntax, refusing a call without its closing parenthesis:
    SQLGlot reads `CAST(x AS INT` as if it were there, and `CAST(x AS INT + 1` as the
    cast plus 1."""

    def closed(self) -> exp.Expression | None:
        node = parser(self)
        if self._curr is None or self._curr.token_type != TokenType.R_PAREN:
            self.raise_error(f"expected ) to close {name}(")
        return node

    return closed


class _OssieParser(Parser):
    # Only the catalog's functions get SQLGlot's typed nodes; any other name
    # parses as exp.Anonymous and prints as written. FUNCTION_PARSERS holds the
    # special syntaxes (CAST, EXTRACT, TRIM, SUBSTRING ... FROM, POSITION ... IN).
    # One of a name with a signature would skip its check: CEIL(x TO DAY) and
    # FLOOR(x TO DAY) are not the spec's, so those two parse as plain calls.
    FUNCTIONS = {
        **{name: Parser.FUNCTIONS[name] for name in _CATALOG if name in Parser.FUNCTIONS},
        **{name: _checked(name, _BUILDERS.get(name)) for name in _SIGNATURES},
    }
    FUNCTION_PARSERS = {
        name: _closed(name, parser)
        for name, parser in Parser.FUNCTION_PARSERS.items()
        if name in _CATALOG and name not in _SIGNATURES
    }
    # ANY is x = ANY (subquery), which the spec has no use for; without this,
    # ClickHouse's any(x) printed as ANY(x), and ANY(x) + 1 parsed as ANY((x) + 1).
    NO_PAREN_FUNCTION_PARSERS = {
        name: parser for name, parser in Parser.NO_PAREN_FUNCTION_PARSERS.items() if name != "ANY"
    }
    UNARY_PARSERS = {
        **Parser.UNARY_PARSERS,
        TokenType.NOT: lambda self: self._parse_written_not(),
    }

    def _parse_written_not(self):
        # SQLGlot writes NOT IN, IS NOT NULL and NOT RLIKE as a NOT of its own around the
        # predicate. parse() refuses the author's NOT in the place of an operand, so mark it.
        node = Parser.UNARY_PARSERS[TokenType.NOT](self)
        node.meta["written"] = True
        return node

    # SQLGlot takes a missing word or key as written in the next three, and the SQL sent has
    # it: `x BETWEEN 1 5` as BETWEEN 1 AND 5 (compliance/expressions/invalid.txt). ClickHouse
    # answers a missing word or key with a syntax error, so a CLICKHOUSE text is refused too.

    def _parse_between(self, this):
        # SQLGlot's own, but for the AND it only looks for. Its bounds are operands, so a
        # comparison as the low bound, which ClickHouse takes, stops before its operator.
        if isinstance(this, (exp.Is, exp.NullSafeEQ, exp.NullSafeNEQ)):
            this = exp.Paren(this=this)
        symmetric = None
        if self._match_text_seq("SYMMETRIC"):
            symmetric = True
        elif self._match_text_seq("ASYMMETRIC"):
            symmetric = False
        low = self._parse_range_rhs()
        if not self._match(TokenType.AND) and low and self._curr:
            self.raise_error(
                "expected AND between the bounds of BETWEEN, as in x BETWEEN 1 AND 5; "
                "parenthesize a bound that is a comparison"
            )
        high = self._parse_range_rhs()
        return self.expression(exp.Between(this=this, low=low, high=high, symmetric=symmetric))

    def _parse_where(self, skip_where_token: bool = False):
        # The caller has read the WHERE of FILTER (WHERE ...), if there was one.
        if skip_where_token and self._prev.token_type != TokenType.WHERE:
            self.raise_error("expected WHERE in FILTER, as in SUM(x) FILTER (WHERE x > 0)")
        return super()._parse_where(skip_where_token)

    def _parse_partition_by(self):
        index = self._index
        keys = super()._parse_partition_by()
        if self._index > index and not keys:
            self.raise_error(
                "PARTITION BY needs a key; name one, or leave PARTITION BY out for one "
                "window over all rows"
            )
        return keys

    def _parse_position(self, haystack_first: bool = False) -> exp.StrPosition:
        # POSITION(substr IN str) keeps its special syntax, which the signature check
        # skips; SQLGlot keeps three arguments of POSITION(a, b, c, d) and drops the rest.
        args = self._parse_csv(self._parse_bitwise)
        if len(args) > 3:
            self.raise_error(
                "expected POSITION(substr IN str) or POSITION(substr, str[, start]), "
                f"got {len(args)} argument(s)"
            )
        if self._match(TokenType.IN):
            substr, string, start = seq_get(args, 0), self._parse_bitwise(), None
        else:
            first, second, start = (seq_get(args, i) for i in range(3))
            substr, string = (second, first) if haystack_first else (first, second)
        return self.expression(exp.StrPosition(this=string, substr=substr, position=start))

    def _parse_paren(self):
        # SQLGlot also puts a Paren of its own around an operand it reorders, as in
        # `FALSE = NULL IS NULL` and `x IS NOT NULL = TRUE`. parse() refuses a comparison
        # under another unless the author wrote parentheses, so mark the author's.
        node = super()._parse_paren()
        if isinstance(node, exp.Paren):
            node.meta["written"] = True
        return node

    def _parse_ordered(self, parse_method=None):
        ordered = super()._parse_ordered(parse_method)
        # The spec allows NULLS FIRST | LAST in a window's ORDER BY only; parse() checks
        # where it stands. The AST cannot tell an explicit NULLS LAST from the default,
        # so look at the tokens just read.
        last = [t.text.upper() for t in self._tokens[max(self._index - 2, 0) : self._index]]
        if ordered and last in (["NULLS", "FIRST"], ["NULLS", "LAST"]):
            ordered.meta["nulls"] = last[1]
        return ordered


class OssieSQL(Dialect):
    """SQLGlot's default dialect plus the spec shapes it parses differently.

    Until an upstream parser is on PyPI (#4); tests/test_expression_fixtures.py
    checks parse() against the spec's fixtures."""

    Parser = _OssieParser
    # NULLs sort last both ways where the spec says nothing, as in ClickHouse: a query's
    # ORDER BY, which the planner builds, and WITHIN GROUP. A window's ORDER BY has the
    # spec's default, NULL as the largest value, set in parse()
    # (docs/decisions/null-placement.md); this setting does not give it, as it would
    # flip every DESC the parser reads.
    NULL_ORDERING = "nulls_are_last"


class _QuestionParser(_OssieParser):
    """OssieSQL plus ``metric FILTER (WHERE condition)``: a condition on a metric name
    in an expression over metrics (docs/decisions/expressions-over-metrics.md). SQLGlot
    takes FILTER only after a function; here it also follows a column, and only a
    column: ``(m) FILTER (...)`` and ``1 FILTER (...)`` stay errors."""

    def _parse_column(self):
        column = super()._parse_column()
        if isinstance(column, exp.Column) and self._match_pair(TokenType.FILTER, TokenType.L_PAREN):
            self._match(TokenType.WHERE)
            where = self._parse_where(skip_where_token=True)
            self._match_r_paren()
            return self.expression(exp.Filter(this=column, expression=where))
        return column


class QuestionSQL(OssieSQL):
    Parser = _QuestionParser


_DISALLOWED = (
    exp.Select, exp.Subquery, exp.With, exp.Union, exp.Intersect, exp.Except, exp.Join,
    exp.Create, exp.Drop, exp.Alter, exp.Insert, exp.Update, exp.Delete,
    exp.Placeholder, exp.Parameter,
)  # fmt: skip


def _bound(value: str | exp.Expression | None, side: str | None) -> str:
    """A frame bound in upper case, a number as N: UNBOUNDED PRECEDING, N PRECEDING..."""
    if isinstance(value, exp.Literal) and value.is_number:
        value = "N"
    return f"{value or 'CURRENT ROW'} {side or ''}".strip().upper()


# Spec frames: ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW, ROWS BETWEEN n PRECEDING
# AND n FOLLOWING, RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW; its examples also
# use n PRECEDING AND CURRENT ROW. ROWS frames that hold the current row are accepted.
# Others go wrong in ClickHouse: an empty frame sums to 0, not NULL, and RANGE offsets
# put NULL keys within any offset.
_ROWS_STARTS = {"UNBOUNDED PRECEDING", "N PRECEDING", "CURRENT ROW"}
_ROWS_ENDS = {"CURRENT ROW", "N FOLLOWING", "UNBOUNDED FOLLOWING"}


def _frame_problem(spec: exp.WindowSpec) -> str | None:
    # SQLGlot reads EXCLUDE and drops it from the SQL it writes, so the frame would run
    # whole: ROWS 2 PRECEDING EXCLUDE CURRENT ROW would still sum the current row.
    # ClickHouse has no EXCLUDE (apache/ossie compliance/expressions).
    if spec.args.get("exclude"):
        return (
            "window frame EXCLUDE is not supported, as ClickHouse has none; write the "
            "frame without it and, to leave the current row out of a SUM, subtract the "
            "row's own value: SUM(x) OVER (ORDER BY k ROWS BETWEEN 2 PRECEDING AND "
            "CURRENT ROW) - COALESCE(x, 0)"
        )
    kind = (spec.args.get("kind") or "").upper()
    start = _bound(spec.args.get("start"), spec.args.get("start_side"))
    end = _bound(spec.args.get("end"), spec.args.get("end_side"))
    if kind == "ROWS" and start in _ROWS_STARTS and end in _ROWS_ENDS:
        return None
    if (kind, start, end) == ("RANGE", "UNBOUNDED PRECEDING", "CURRENT ROW"):
        return None
    return (
        f"window frame {spec.sql()} is not supported; use ROWS BETWEEN UNBOUNDED or "
        "n PRECEDING (or CURRENT ROW) AND CURRENT ROW (or n FOLLOWING), or "
        "RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW, with n a number, not a column"
    )


def _in_window_order(node: exp.Ordered) -> bool:
    return isinstance(node.parent, exp.Order) and isinstance(node.parent.parent, exp.Window)


def _in_within_group(node: exp.Ordered) -> bool:
    return isinstance(node.parent, exp.Order) and isinstance(node.parent.parent, exp.WithinGroup)


def _round_digits(node: exp.Round) -> int | None:
    """The d of ROUND(x, d), 0 without one; None unless a whole number literal."""
    d = node.args.get("decimals")
    if d is None:
        return 0
    sign = 1
    if isinstance(d, exp.Neg):
        d, sign = d.this, -1
    if isinstance(d, exp.Literal) and d.is_int:
        return sign * int(d.this)
    return None


# Spec, expression_language.md "Measure Evaluation: AGG" and spec.md "Metric Scoping"
# rule 6 (apache/ossie#703): the name is reserved in every capitalization, and only a
# model's metric may call it, as AGG(dataset.metric), without FILTER. SQLGlot parses
# it as an anonymous function, which would reach ClickHouse: parse() checks the shape,
# the planner expands the call into the dataset's metric and refuses it anywhere else,
# and untranslatable() refuses it in a field or a dataset's metric
# (docs/decisions/agg-dataset-metric.md). AGG(source.x) in a dataset's metric, which the
# spec allows over a measure relation (apache/ossie#726), has a reason of its own,
# AGG_SOURCE_RULE.
AGG_RULE = (
    "this executor allows AGG only in a model's metric, as AGG(dataset.metric): a single "
    "reference to a metric of a dataset, without FILTER, OVER or another modifier"
)


def message_sql(node: exp.Expression) -> str:
    """``node`` of a model's expression for a message, in the default dialect, with each
    subscript's index as written: parse() sets offset=1 on a CLICKHOUSE text's subscripts,
    by which that dialect, which counts from 0, would print tags[1] as tags[0]."""
    if node.find(exp.Bracket):
        node = node.copy()
        for bracket in node.find_all(exp.Bracket):
            bracket.set("offset", None)
    return node.sql()


def agg_call(node: exp.Expression) -> bool:
    """A call of AGG, in any capitalization, in a tree from parse()."""
    return isinstance(node, exp.Anonymous) and node.name.upper() == "AGG"


def agg_calls(tree: exp.Expression) -> list[exp.Anonymous]:
    return [node for node in tree.find_all(exp.Anonymous) if agg_call(node)]


# Spec, expression_language.md "Metric Definition: METRIC (RESERVED)" (apache/ossie#774):
# the name is reserved in every capitalization, an expression MUST NOT call it, and an
# implementation MUST NOT give it another meaning. A field, a metric or a column named
# metric stays allowed: only a call is reserved, and only in OSSIE_SQL_2026: the spec
# "does not reserve METRIC in vendor dialects or in SQL engines". SQLGlot parses the call
# as an anonymous function, which would reach ClickHouse or be checked against
# system.functions, so parse() refuses it in every OSSIE_SQL_2026 expression the executor
# reads: a field, a metric of a dataset or of the model, a filter, an expression of a
# question. A CLICKHOUSE text (ClickHouseText) may call a server function of that name:
# it is a function outside the spec, passed through and checked against system.functions.
METRIC_RESERVED = (
    "METRIC is a function name that the spec reserves in Ossie SQL (expression_language.md, "
    '"Metric Definition: METRIC (RESERVED)"); no Ossie SQL expression may call it, and this '
    "executor gives it no meaning"
)
# expression_choice reads an expression's `sql`, then its `nonportable_dialects` in the order of
# SUPPORTED_DIALECTS (ANSI_SQL, CLICKHOUSE): a CLICKHOUSE text is read only when the
# expression has no `sql`, no ANSI_SQL text and no OSSIE_SQL_2026 entry, which has no
# choice and is not read in its place.
METRIC_WAY_OUT = (
    "if the name is a server function's, rename the server function, or write the "
    "expression in the CLICKHOUSE dialect only, with no `sql`, no ANSI_SQL text and no "
    "OSSIE_SQL_2026 entry"
)
# In a metric, of a dataset or of the model: its expression is METRIC's operand. A field
# gets METRIC_FIELD_RULE: a field is scalar, so that advice would be refused again.
METRIC_RULE = (
    f"{METRIC_RESERVED}. A metric's expression is the operand of METRIC already: write "
    f"SUM(amount), not METRIC(SUM(amount)); {METRIC_WAY_OUT}"
)
METRIC_FIELD_RULE = f"{METRIC_RESERVED}; {METRIC_WAY_OUT}"


def metric_call(node: exp.Expression) -> bool:
    """A call of METRIC, in any capitalization, in a tree from SQLGlot."""
    return isinstance(node, exp.Anonymous) and node.name.upper() == "METRIC"


def metric_refusal(node: exp.Anonymous, where: str = "metric") -> str:
    """Why a call of METRIC is refused, by where it stands: "metric" (a metric of a
    dataset or of the model: the expression is the operand), "field" (the reservation
    alone) or "question" (an expression or filter of a question, which names a model's
    metrics and fields and defines none: the advice is to name it, by the call's own
    argument when that is a single column)."""
    call = node.sql()
    if where == "field":
        return f"{call} is not allowed; {METRIC_FIELD_RULE}"
    if where == "metric":
        return f"{call} is not allowed; {METRIC_RULE}"
    arg = node.expressions[0] if len(node.expressions) == 1 else None
    metric = arg.sql() if isinstance(arg, exp.Column) else "the metric's name"
    return (
        f"{call} is not allowed; {METRIC_RESERVED}. A question names a metric or a "
        f"field itself: write {metric}, not {call}"
    )


def _agg_shape_problem(node: exp.Anonymous) -> str | None:
    """Why a call of AGG is not AGG(dataset.metric) without a modifier, or None."""
    args = node.expressions
    arg = args[0] if len(args) == 1 else None
    if (
        not isinstance(arg, exp.Column)
        or isinstance(arg.this, exp.Star)
        or arg.args.get("db")
        or not arg.table
    ):
        return f"{node.sql()} is not allowed; {AGG_RULE}"
    # The spec forbids FILTER. OVER would put the window over the dataset metric's
    # input rows, not over its values; SUM(AGG(d.m)) OVER () is a window over them.
    # IGNORE NULLS, RESPECT NULLS and WITHIN GROUP would land on the dataset metric's
    # whole expression. The outermost modifier names the call in the message.
    modifiers = exp.Filter | exp.Window | exp.RespectNulls | exp.IgnoreNulls | exp.WithinGroup
    inner, outer = node, None
    while isinstance(inner.parent, modifiers) and inner.arg_key == "this":
        inner = outer = inner.parent
    if outer is not None:
        return f"{message_sql(outer)} is not allowed; {AGG_RULE}"
    return None


# Spec, spec.md "Metric Scoping" rules 7 and 9 (apache/ossie#726): a dataset's metric
# may call AGG(source.measure) when its source is a measure relation; a consumer must
# refuse AGG of a column that is no measure of the source, "including when the source
# has no measures", and must not run it as a plain aggregate. A ClickHouse table
# declares no measures (docs/decisions/agg-dataset-metric.md).
AGG_SOURCE_RULE = (
    'AGG(source.measure) needs a source that is a measure relation (spec, "Metric '
    'Scoping" rules 7 and 9), and a ClickHouse table has no measure columns; aggregate '
    "the column itself, as SUM(source.column), if that is what it holds"
)


def agg_refusal(tree: exp.Expression, where: str) -> str | None:
    """Why ``tree``, an expression in ``where``, cannot call AGG; None without a call."""
    calls = agg_calls(tree)
    if not calls:
        return None
    call, arg = calls[0], calls[0].expressions[0] if calls[0].expressions else None
    if (
        where == "a metric of a dataset"
        and isinstance(arg, exp.Column)
        and arg.table.upper() == SOURCE_QUALIFIER
    ):
        return f"{call.sql()} in {where} is not allowed; {AGG_SOURCE_RULE}"
    return f"{call.sql()} in {where} is not allowed; {AGG_RULE}"


# Spec, spec.md "Fields" and "Expression Object": a field's expression is scalar, with
# no aggregation; a window function gives one value for each row and is allowed
# (apache/ossie#792, validate_field_aggregates). Sent as written, an aggregate in a
# field lands in GROUP BY, which ClickHouse refuses, or in a filter, which the planner
# reads as a condition on groups (HAVING) and answers with another number
# (docs/decisions/field-aggregates.md).
FIELD_AGGREGATE_RULE = (
    "a field's expression is scalar, without an aggregate outside a window (spec, "
    '"Fields"); add OVER to make the aggregate a window function, or write it as a metric'
)

_WINDOWED_CALL = exp.Filter | exp.WithinGroup | exp.IgnoreNulls | exp.RespectNulls


def unwindowed_aggregate(
    tree: exp.Expression, aggregate: Callable[[str], bool] | None = None
) -> exp.Expression | None:
    """The first aggregate in ``tree`` that is not the function of a window, or None.

    An aggregate in a window's PARTITION BY or ORDER BY, or in the argument of the
    windowed call (SUM(SUM(x)) OVER ()), is one. APPROX_PERCENTILE is a plain call to
    SQLGlot and counts by name; a function outside the spec counts when ``aggregate``
    says its name is one (the planner types those as aggregates itself). AGG is
    agg_refusal's."""
    for node in tree.find_all(exp.AggFunc, exp.Anonymous, bfs=False):
        if isinstance(node, exp.Anonymous) and not (
            node.name.upper() == "APPROX_PERCENTILE"
            or (aggregate is not None and outside_spec(node) and aggregate(node.name))
        ):
            continue
        inner = node
        while isinstance(inner.parent, _WINDOWED_CALL) and inner.arg_key == "this":
            inner = inner.parent
        if not (isinstance(inner.parent, exp.Window) and inner.arg_key == "this"):
            return node
    return None


# The grammar's predicates (core-spec/grammar/OssieExpression.g4), whose operands are value
# expressions: a predicate under another needs parentheses (apache/ossie#1038).
_PREDICATES = (
    exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.NullSafeEQ, exp.NullSafeNEQ,
    exp.Between, exp.In, exp.Like, exp.ILike, exp.Is,
)  # fmt: skip


def _chain_problem(node: exp.Expression) -> str | None:
    """A comparison, IS, IN, BETWEEN or LIKE with another one for an operand that the
    author did not parenthesize, as `a = b = c`, or None.

    SQLGlot reads them from the left. It wraps `NOT` around `x NOT IN (...)` and a Paren of
    its own around `NULL IS NULL` in `FALSE = NULL IS NULL`; both are looked through, the
    parentheses the author wrote (`meta["written"]`) are not."""
    if not isinstance(node, _PREDICATES):
        return None
    if isinstance(node, exp.Between):
        operands = [node.this, node.args.get("low"), node.args.get("high")]
    else:
        operands = [node.this, node.args.get("expression"), *node.args.get("expressions", [])]
    for operand in operands:
        while isinstance(operand, exp.Not) or (
            isinstance(operand, exp.Paren) and "written" not in operand.meta
        ):
            operand = operand.this
        if isinstance(operand, _PREDICATES):
            return "comparisons do not chain; parenthesize one, as in (a = b) = c"
    return None


# The comparisons whose right operand SQLGlot reads as an IS: `x = y IS NULL` is
# EQ(x, Is(y)), the spec's grouping, where ClickHouse reads (x = y) IS NULL. Not the others:
# an IS after LIKE, ILIKE, IN or BETWEEN wraps the whole predicate in both readings (SQLGlot
# parses them as ranges, as it does IS), and the items of IN are in parentheses.
_BINARY_COMPARISONS = (
    exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.NullSafeEQ, exp.NullSafeNEQ,
)  # fmt: skip


def _regrouped_is(node: exp.Expression) -> bool:
    """A comparison with an IS [NOT] NULL for its right operand, unparenthesized by the
    author, as `x = y IS NULL`.

    ClickHouse reads it from the left, `(x = y) IS NULL`; the spec's grammar groups the IS
    first, `x = (y IS NULL)`, and so does the SQL sent. An IS in the first operand reads
    alike in both (`a IS NULL = b`), as does one after LIKE, IN or BETWEEN, and one inside
    the parentheses of an IN list."""
    if not isinstance(node, _BINARY_COMPARISONS):
        return False
    operand = node.args.get("expression")
    while isinstance(operand, exp.Not) or (
        isinstance(operand, exp.Paren) and "written" not in operand.meta
    ):
        operand = operand.this
    return isinstance(operand, exp.Is)


def _shape_problem(node: exp.Expression) -> str | None:
    """Spec shapes an argument count cannot express."""
    # SQLGlot reads ClickHouse's quantile(0.5)(x) as quantile(0.5) AS (x): SQL that
    # fails, with x an alias the grant checks never see as a column.
    if isinstance(node, exp.Aliases):
        return "ClickHouse's parametric call name(params)(args) is not supported"
    if isinstance(node, exp.Alias):
        return "an alias (AS) is not allowed in an expression"
    if agg_call(node):
        return _agg_shape_problem(node)
    if isinstance(node, exp.PercentileCont | exp.PercentileDisc):
        signature = _SIGNATURES[node.sql_name()][0]
        if not isinstance(node.parent, exp.WithinGroup):
            return f"expected {signature}"
        keys = len(node.parent.expression.expressions)
        if keys != 1:
            return f"expected {signature}, got {keys} ORDER BY keys"
        # The PERCENTILE_DISC rewrite is several aggregates, which one OVER cannot
        # cover: refuse it here rather than send SQL ClickHouse rejects.
        outer = node.parent.parent
        while isinstance(outer, exp.Filter | exp.RespectNulls | exp.IgnoreNulls):
            outer = outer.parent
        if isinstance(node, exp.PercentileDisc) and isinstance(outer, exp.Window):
            return "PERCENTILE_DISC cannot take OVER"
    # FILTER belongs to an aggregate; the rewrite would push it into any inside.
    if isinstance(node, exp.Filter) and not isinstance(
        node.this, exp.AggFunc | exp.WithinGroup | exp.Anonymous
    ):
        return f"FILTER applies to an aggregate, not to {node.this.sql()}"
    # The signature check counts DISTINCT x, y as one argument.
    if isinstance(node, exp.Median) and isinstance(node.this, exp.Distinct):
        if (n := len(node.this.expressions)) != 1:
            return f"expected MEDIAN(expr), got {n} argument(s)"
    if isinstance(node, exp.Extract) and node.name.upper() not in _DATE_PARTS:
        return f"{node.name} is not a date part; expected one of " + ", ".join(sorted(_DATE_PARTS))
    if isinstance(node, exp.WindowSpec):
        return _frame_problem(node)
    # NULLS FIRST | LAST is the spec's in a window's ORDER BY. The reference grammar
    # (core-spec/grammar, apache/ossie#657) and compliance/expressions/valid.txt also
    # accept it in WITHIN GROUP, where it changes nothing: a percentile skips NULLs.
    if (
        isinstance(node, exp.Ordered)
        and "nulls" in node.meta
        and not _in_window_order(node)
        and not _in_within_group(node)
    ):
        return f"NULLS {node.meta['nulls']} is allowed only in a window's ORDER BY or WITHIN GROUP"
    # Rejected by compliance/expressions/invalid.txt; SQLGlot reads both.
    if isinstance(node, exp.In) and not node.expressions and not node.args.get("query"):
        return "IN needs at least one value"
    if isinstance(node, exp.Distinct) and not node.expressions and not node.args.get("on"):
        return "DISTINCT needs an argument"
    # ClickHouse accepts IGNORE NULLS here and silently ignores it.
    if isinstance(node, exp.IgnoreNulls) and isinstance(
        node.this, exp.Lag | exp.Lead | exp.NthValue
    ):
        return f"IGNORE NULLS is not supported for {node.this.sql_name()}"
    return None


# What SQLGlot's default dialect reads and the spec's grammar has no token or rule for
# (compliance/expressions/invalid.txt, apache/ossie#841). SQLGlot reads `x::int` as the
# Cast of CAST(x AS INT), which is valid, so `::`, and with it `[` and `{`, are found in
# the tokens, where a string, a quoted name or a comment holding one is not.
_CLICKHOUSE_TEXT = "put the expression in a CLICKHOUSE text, which is ClickHouse's own"
# LIKE ... ESCAPE has a CLICKHOUSE text in a model when clickhouse_problem accepts the
# expression; otherwise, and in a question, which has none, it tests for the text as
# written with the spec's CONTAINS, STARTSWITH and ENDSWITH, where a `%` or `_` in the text
# stands for itself.
_ESCAPE_TEST_FOR_TEXT = (
    "; to match a '%' or '_' as itself, test for the text: CONTAINS(x, '100%'), "
    "STARTSWITH(x, '100%') or ENDSWITH(x, '100%')"
)
# Each message names a form that is accepted where it says to put it (test_translate.py
# runs them): a CLICKHOUSE text is offered only for a form clickhouse_problem accepts.
# `{...}` is not one (the server refuses `{'a': 1}` too), and `x[i]` with an integer index
# is not: a CLICKHOUSE text counts from 1, and Ossie SQL did from 0.
_CAST = "'::' casts are not part of Ossie SQL; write CAST(x AS type)"
_BRACE = "'{...}' literals are not part of Ossie SQL; write map(key, value) for a map"
_LITERAL = "'[...]' array literals are not part of Ossie SQL; write array(1, 2)"
# Right of IN the elements are the set, and `x IN array(1, 2)` is refused (IN needs at
# least one value): the list in parentheses is the form, and reads the elements alike.
_IN_LITERAL = (
    "'[...]' array literals are not part of Ossie SQL; right of IN write the values "
    "in parentheses: x IN (1, 2)"
)
# `x[i]` with an integer index was read from 0 in Ossie SQL and sent as x[i + 1] before
# 0.20.0 refused it (docs/decisions/clickhouse-dialect.md), so arrayElement(x, i), which
# counts from 1, would return the element before the one x[i] did: the advice adds 1, and
# does so here, whatever SQLGlot sends (30.41 no longer offsets an index whose container
# has no known type). An index of any other type was sent as written, where
# arrayElement(x, i) reads it alike, for an Array and for a Map.
_SUBSCRIPT = "'x[i]' subscripts are not part of Ossie SQL; write "
_SLICE = (
    "'x[a:b]' slices are not part of Ossie SQL; write arraySlice(x, offset, length), "
    "whose offset counts from 1"
)
# What SQLGlot reads in a CLICKHOUSE text and ClickHouse has no syntax for, which the server
# answers with a syntax error.
_CLICKHOUSE_SLICE = (
    "ClickHouse has no 'a:b' slice; write arraySlice(x, offset, length), whose offset counts from 1"
)
_CLICKHOUSE_INDEXES = (
    "a ClickHouse subscript takes one index; write x[i][j] for element j of element i"
)
# For Ossie SQL, and for a subscript after array(...), where x[i][j] is refused.
_INDEXES = (
    "a subscript takes one index; write arrayElement(arrayElement(x, i), j) for element j of "
    "element i, with i and j counted from 1"
)
_TERNARY = "'a ? b : c' is not read; write if(cond, then, else), as in if(a, 1, 2)"
# The spec's expression language has `*` only in COUNT(*) (core-spec/expression_language.md,
# "Aggregation Functions"): not DISTINCT *, t.*, or the argument of another function.
# COUNT(DISTINCT *) counts distinct rows, which COUNT(*) never does, so it is told the
# columns, and its CLICKHOUSE text runs as written. The server refuses every other star
# as an expression (`SELECT * AS v`, COUNT(t.*)), so none is offered one.
_STAR = (
    "'*' is allowed in Ossie SQL only as COUNT(*), the count of all rows; "
    "write COUNT(*), or name the columns"
)
_STAR_DISTINCT = (
    "'*' is allowed in Ossie SQL only as COUNT(*), the count of all rows, repeats included; "
    "COUNT(DISTINCT *) counts distinct rows: write COUNT(DISTINCT a, b, ...) with the "
    "columns it stands for"
)


def _array_call_subscript(expression: str, tokens: list[Token], i: int) -> exp.Bracket | None:
    """The subscript that the ``[`` at ``tokens[i]`` opens after a call of ``array``, or
    None. SQLGlot reads ``array(1, 2)[1]`` as the array literal ``[1]``, as it reads
    ``ARRAY[1]``, and drops the call, so the tree holds no subscript. The subject is a
    call, not a column: the Bracket stands for it with a call of ``array``."""
    if i == 0 or tokens[i - 1].token_type != TokenType.R_PAREN:
        return None
    depth = 0
    for k in range(i - 1, -1, -1):
        depth += (tokens[k].token_type == TokenType.R_PAREN) - (
            tokens[k].token_type == TokenType.L_PAREN
        )
        if depth == 0:
            break
    if k == 0 or tokens[k - 1].text.upper() != "ARRAY":
        return None
    # The type of a cast is not a call: x::Array(String)[1] subscripts the cast.
    if k > 1 and tokens[k - 2].token_type == TokenType.DCOLON:
        return None
    depth = 0
    for j in range(i, len(tokens)):
        depth += (tokens[j].token_type == TokenType.L_BRACKET) - (
            tokens[j].token_type == TokenType.R_BRACKET
        )
        if depth == 0:
            break
    # SQLGlot's own reading of the brackets after a column, x: a slice or an index, as for
    # any subscript.
    try:
        subscript = sqlglot.parse_one(
            "x" + expression[tokens[i].start : tokens[j].end + 1], read=OssieSQL
        )
    except sqlglot.errors.SqlglotError:
        return None
    if not isinstance(subscript, exp.Bracket) or not subscript.expressions:
        return None
    subscript.set("this", exp.Anonymous(this="array"))
    return subscript


def _integer_constant(node: exp.Expression) -> int | None:
    """The value of ``node`` when it is an integer constant: a whole number, a sign, the
    arithmetic of such numbers and a cast of one to an integer type; else None."""
    if isinstance(node, exp.Literal):
        return int(node.this) if node.is_int else None
    if isinstance(node, exp.Paren):
        return _integer_constant(node.this)
    if isinstance(node, exp.Neg):
        inner = _integer_constant(node.this)
        return None if inner is None else -inner
    if isinstance(node, exp.Cast):
        return _integer_constant(node.this) if node.to.this in exp.DataType.INTEGER_TYPES else None
    if isinstance(node, exp.Add | exp.Sub | exp.Mul):
        left, right = _integer_constant(node.this), _integer_constant(node.expression)
        if left is None or right is None:
            return None
        return {exp.Add: left + right, exp.Sub: left - right, exp.Mul: left * right}[type(node)]
    return None


def _integer_index(index: exp.Expression) -> bool:
    """Whether the index of a subscript is an integer, which counted from 0 in Ossie SQL
    and counts from 1 in ClickHouse: by the type SQLGlot gives it, as SQLGlot 30.40 decided
    what to shift, or a constant that adds up to one."""
    if _integer_constant(index) is not None:
        return True
    return annotate_types(index.copy()).type.this in exp.DataType.INTEGER_TYPES


def _index_as_written(index: exp.Expression, expression: str) -> str:
    """``index`` as the author wrote it between its brackets, for the advice: SQLGlot's text
    of it may rename a call (POSITION as STR_POSITION, which the server does not know).
    SQLGlot's text where what was written is itself refused (`n::int`)."""
    tokens = OssieSQL().tokenize(expression)
    for i, token in enumerate(tokens):
        if token.token_type != TokenType.L_BRACKET:
            continue
        depth = 0
        for j in range(i, len(tokens)):
            depth += (tokens[j].token_type == TokenType.L_BRACKET) - (
                tokens[j].token_type == TokenType.R_BRACKET
            )
            if depth == 0:
                break
        if j <= i + 1:
            continue
        written = expression[tokens[i + 1].start : tokens[j - 1].end + 1]
        try:
            if sqlglot.parse_one(written, read=OssieSQL) == index:
                parse(written)
                return written
        except (ValueError, sqlglot.errors.SqlglotError):
            continue
    return index.sql(dialect=OssieSQL)


def _plus_one(written: str) -> str:
    """``written`` plus 1, for the advice: in parentheses where an operator of it binds
    looser than +, as & does, and the 1 would go to that operator's right operand."""
    if isinstance(sqlglot.parse_one(f"{written} + 1", read=OssieSQL), exp.Add):
        return f"{written} + 1"
    return f"({written}) + 1"


def _slice_problem(node: exp.Slice, slice_message: str) -> str:
    """``slice_message``, or the refusal of a ternary: SQLGlot reads the colon of
    `a ? b : c` as a slice's (a canary in tests/test_canaries.py)."""
    return _TERNARY if node.find(exp.JSONBContainsTopKey) else slice_message


def _subscript_problem(bracket: exp.Bracket, expression: str, clickhouse_text: bool) -> str:
    """The refusal of ``bracket``, a subscript, with the form to write instead."""
    if isinstance(bracket.expressions[0], exp.Slice):
        return _slice_problem(bracket.expressions[0], _SLICE)
    if len(bracket.expressions) > 1:
        return _INDEXES
    # Only a column is named: SQLGlot's text of another subject (F(x) for f(x)) is not the
    # one written, and a literal in it would be refused again. A placeholder such as `x`
    # would be read as a column, which the expression may have.
    subject = bracket.this.sql() if isinstance(bracket.this, exp.Column) else "<the array>"
    index = bracket.expressions[0]
    # An integer index shifted; any other (a column, a string, an expression whose type is
    # not an integer's) did not.
    if _integer_index(index):
        if (constant := _integer_constant(index)) is not None:
            advised = str(constant + 1)
        else:
            advised = _plus_one(_index_as_written(index, expression))
        return (
            f"{_SUBSCRIPT}arrayElement({subject}, {advised}): an integer index counts "
            "from 0 in a subscript here, and arrayElement counts from 1, so add 1 to it"
        )
    return (
        f"{_SUBSCRIPT}arrayElement({subject}, {_index_as_written(index, expression)}) for an "
        f"Array or a Map{_clickhouse_tail(expression, clickhouse_text)}"
    )


def _star_problem(star: exp.Star, expression: str, clickhouse_text: bool) -> str:
    """The refusal of ``star``, a `*` that is not the argument of COUNT."""
    column = star.parent if isinstance(star.parent, exp.Column) else star
    distinct = column.parent
    if isinstance(distinct, exp.Distinct) and isinstance(distinct.parent, exp.Count):
        # Only the bare DISTINCT * is ClickHouse's own: t.* is not.
        qualified = column is not star
        tail = "" if qualified else _clickhouse_tail(expression, clickhouse_text)
        return f"{_STAR_DISTINCT}{tail}"
    return _STAR


def _clickhouse_tail(expression: str, clickhouse_text: bool, joiner: str = ", or") -> str:
    """What to add to a refusal when the whole ``expression``, put in a CLICKHOUSE text,
    is accepted as written (clickhouse_problem) and means there what it meant here: not
    with an integer index, which counts from 1 there."""
    if not clickhouse_text or clickhouse_problem(expression) is not None:
        return ""
    brackets = _parse_expression(expression, OssieSQL).find_all(exp.Bracket)
    if any(_integer_index(bracket.expressions[0]) for bracket in brackets):
        return ""
    return f"{joiner} {_CLICKHOUSE_TEXT}"


# What the spec's grammar has no rule for and SQLGlot reads without a word
# (compliance/expressions/invalid.txt): it drops an omitted list element, and a frame
# with a bound missing reads as one that ends at the current row. Found in the tokens,
# where a string, a quoted name or a comment holding a comma or a keyword is not one.
_EMPTY_ELEMENT = (
    "a list has an element missing (a comma that follows an opening parenthesis, "
    "another comma, BY or DISTINCT, or has nothing after it); write the list without "
    "the extra comma, as in COALESCE(x, 9)"
)
# In a CLICKHOUSE text the comma of (1,) is no mistake: it makes a tuple of one element.
_ONE_TUPLE = (
    "a tuple of one element written (x,) is not read; write tuple(x), as in tuple(1): "
    "without the comma the parentheses hold the element alone"
)
_ARRAY_CALL_SUBSCRIPT = (
    "SQLGlot reads a subscript after array(...) as an array literal and drops the call; "
    "call arrayElement(array(1, 2), 1)"
)
_FRAME_BOUND = (
    "a window frame needs a bound at each end; write ROWS BETWEEN 1 PRECEDING AND "
    "CURRENT ROW, or ROWS 1 PRECEDING for a frame that ends at the current row"
)
_NO_THEN = (
    "CASE needs THEN between a condition and its result; write CASE WHEN a THEN b END, or "
    "CASE x WHEN 1 THEN 2 END"
)
_TYPE_ARGUMENT = (
    "an argument of a type has two values, or two numbers in one; put a comma between them, as "
    "in CAST(x AS DECIMAL(10, 2))"
)
_NAMED_ELEMENT = (
    "a type with named elements, such as Tuple(a Int32), is not read; leave the names out, or "
    "make the value a column of the table or view"
)
_SHIFT = (
    "ClickHouse has no operator >> or <<; write one > or < to compare, or bitShiftRight(a, 1) "
    "or bitShiftLeft(a, 1) to shift"
)
_TWO_NOTS = "IS takes one NOT; write x IS NOT NULL"
_INTERVAL = "INTERVAL takes one number and then its unit; write INTERVAL '7' DAY"
_NO_IS = "NULL after NOT needs IS; write x IS NOT NULL"
_NO_BOUND = (
    "FROM or FOR of SUBSTRING needs a number after it; write SUBSTRING(s FROM 2 FOR 3), or "
    "SUBSTRING(s, 2, 3)"
)
_TWO_STRINGS = (
    "two strings side by side need a comma or an operator between them; write "
    "x IN ('a', 'b') for two values, or 'a' || 'b' for one"
)
_TWO_NUMBERS = (
    "two numbers side by side, or one with two decimal points, are not a number; write one "
    "number, as in 10.5, or put a comma or an operator between them, as in x IN (10, .5)"
)
_NO_WINDOW = "OVER needs a window in parentheses; write OVER () for one window over all rows"
_NOT_OPERAND = "NOT is not an operand in Ossie SQL; parenthesize it, as in x = (NOT a)"
_NAMED_WINDOW = (
    "a named window is not supported, as no question has a WINDOW clause to define it; "
    "write the window inside OVER, as in OVER (PARTITION BY y ORDER BY x)"
)
_EMPTY_NAME = 'an empty name ("") is not a name; write the name between the quotes, as in "x y"'
# An operator whose operand NOT cannot be. IS is not one (`x IS NOT NULL`); FROM is, only
# in IS DISTINCT FROM.
_OPERATORS = {
    TokenType.EQ, TokenType.NEQ, TokenType.LT, TokenType.LTE, TokenType.GT, TokenType.GTE,
    TokenType.LT_EQ_GT, TokenType.PLUS, TokenType.DASH, TokenType.STAR, TokenType.SLASH,
    TokenType.MOD, TokenType.DPIPE, TokenType.LIKE, TokenType.ILIKE, TokenType.BETWEEN,
}  # fmt: skip


# What the `(` of a tuple follows, where the `(` of a call follows its name and that of a
# list follows IN.
_BEFORE_TUPLE = _OPERATORS | {
    TokenType.L_PAREN, TokenType.L_BRACKET, TokenType.COMMA, TokenType.AND, TokenType.OR,
    TokenType.NOT, TokenType.CASE, TokenType.WHEN, TokenType.THEN, TokenType.ELSE,
    TokenType.ARROW,
}  # fmt: skip


def _one_element_tuple(tokens: list[Token], close: int) -> bool:
    """Whether the `)` at ``tokens[close]``, which follows a comma, ends a tuple of one
    element, `(x,)`."""
    depth, commas = 0, 0
    for i in range(close, -1, -1):
        kind = tokens[i].token_type
        depth += (kind in (TokenType.R_PAREN, TokenType.R_BRACKET)) - (
            kind in (TokenType.L_PAREN, TokenType.L_BRACKET)
        )
        commas += depth == 1 and kind == TokenType.COMMA
        if depth == 0:
            opens = i == 0 or tokens[i - 1].token_type in _BEFORE_TUPLE
            return kind == TokenType.L_PAREN and commas == 1 and opens
    return False


def _bound_missing(tokens: list[Token]) -> bool:
    """Whether the tokens of a frame's bound, `n PRECEDING`, `UNBOUNDED FOLLOWING` or
    `CURRENT ROW`, leave it unfinished."""
    words = [t.text.upper() for t in tokens]
    if words[-2:] == ["CURRENT", "ROW"]:
        return False
    return len(words) < 2 or words[-1] not in ("PRECEDING", "FOLLOWING")


def _frame_incomplete(frame: list[Token]) -> bool:
    """Whether the tokens after ROWS, RANGE or GROUPS lack a bound: `ROWS`, `ROWS BETWEEN
    1 PRECEDING`, `ROWS 1 PRECEDING AND`. SQLGlot reads each as a frame with a start only."""
    for i, token in enumerate(frame):
        if token.text.upper() == "EXCLUDE":
            frame = frame[:i]
            break
    if not frame:
        return True
    if frame[0].token_type != TokenType.BETWEEN:
        return any(t.token_type == TokenType.AND for t in frame) or _bound_missing(frame)
    depth = 0
    for i, token in enumerate(frame):
        depth += (token.token_type == TokenType.L_PAREN) - (token.token_type == TokenType.R_PAREN)
        if depth == 0 and token.token_type == TokenType.AND:
            return _bound_missing(frame[1:i]) or _bound_missing(frame[i + 1 :])
    return True


def _frame_token_problem(expression: str, tokens: list[Token]) -> str | None:
    """The first window of ``expression`` whose frame lacks a bound, or None. Each OVER ( ... )
    is read apart, the nested ones too. SQLGlot says whether the window has a frame and of
    which kind (a column named rows or a keyword before the frame's own are no frame); the
    tokens after the last such keyword of the window say whether both bounds are there."""
    for i, token in enumerate(tokens[:-1]):
        if token.text.upper() != "OVER" or tokens[i + 1].token_type != TokenType.L_PAREN:
            continue
        depth, close = 0, None
        for j in range(i + 1, len(tokens)):
            depth += (tokens[j].token_type == TokenType.L_PAREN) - (
                tokens[j].token_type == TokenType.R_PAREN
            )
            if depth == 0:
                close = j
                break
        if close is None or close == i + 2:
            continue
        content = expression[tokens[i + 2].start : tokens[close - 1].end + 1]
        try:
            window = sqlglot.parse_one(f"SUM(1) OVER ({content})", read=OssieSQL)
        except sqlglot.errors.SqlglotError:
            continue
        spec = window.args.get("spec") if isinstance(window, exp.Window) else None
        if spec is None:
            continue
        kind = (spec.args.get("kind") or "").upper()
        inner, last = 0, None
        for k in range(i + 2, close):
            inner += (tokens[k].token_type == TokenType.L_PAREN) - (
                tokens[k].token_type == TokenType.R_PAREN
            )
            if inner == 0 and tokens[k].text.upper() == kind:
                last = k
        if last is not None and _frame_incomplete(tokens[last + 1 : close]):
            return _FRAME_BOUND
    return None


# What an operand can end with; a keyword that is also a name is left out.
_OPERAND_ENDS = {
    TokenType.VAR, TokenType.IDENTIFIER, TokenType.NUMBER, TokenType.STRING,
    TokenType.R_PAREN, TokenType.R_BRACKET, TokenType.END,
}  # fmt: skip


# What `type 'text'` is read for: the spec's DATE, TIME, TIMESTAMP and TIMESTAMP_NTZ, and the
# other types of a date or time.
_LITERAL_TYPES = exp.DataType.TEMPORAL_TYPES | {exp.DType.TIME, exp.DType.TIMETZ}
_DATE_TOKENS = {
    token for token in Parser.TYPE_TOKENS if token.name in {t.name for t in _LITERAL_TYPES}
}
_TYPE_TOKENS = {
    token
    for token in Parser.TYPE_TOKENS
    if token not in _DATE_TOKENS and token not in (TokenType.INTERVAL, TokenType.NULL)
}


_BEFORE_FRAME = {"ASC", "DESC", "FIRST", "LAST", "BY"}


def _pair_problem(tokens: list[Token], i: int) -> str | None:
    """What the token ``i`` makes with those before it that SQLGlot reads as something its
    author did not write, or None."""
    before, token = tokens[i - 1], tokens[i]
    first = tokens[i - 2] if i > 1 else None
    if first is not None and first.token_type == TokenType.DOT:
        return None  # t.interval is a column
    if (
        before.token_type == token.token_type
        and token.token_type in (TokenType.GT, TokenType.LT)
        and not _in_type_brackets(tokens, i)
    ):
        return _SHIFT
    if (
        first is not None
        and first.token_type == TokenType.IS
        and before.token_type == token.token_type == TokenType.NOT
    ):
        return _TWO_NOTS
    if before.token_type == token.token_type == TokenType.INTERVAL:
        return _INTERVAL
    if token.token_type not in (TokenType.STRING, TokenType.NUMBER):
        return None
    # INTERVAL 7 7 DAY is read as a sum, and INTERVAL DAY 7 as a cast of 7.
    if (
        first is not None
        and first.token_type == TokenType.INTERVAL
        and before.token_type in (TokenType.STRING, TokenType.NUMBER, TokenType.VAR)
        and before.text.upper() != "GROUPS"  # a frame, ORDER BY interval GROUPS 7 PRECEDING
        and (i < 3 or tokens[i - 3].token_type != TokenType.DOT)
    ):
        return _INTERVAL
    # RANGE is a type to SQLGlot, and begins a frame after an operand or its order.
    if (
        before.token_type == TokenType.RANGE
        and first is not None
        and (first.token_type in _OPERAND_ENDS or first.text.upper() in _BEFORE_FRAME)
    ):
        return None
    # `str 'a%'` is read as a cast of 'a%' to a string.
    if before.token_type in _TYPE_TOKENS or (
        token.token_type == TokenType.NUMBER and before.token_type in _DATE_TOKENS
    ):
        return _type_before_value(before.text, token)
    return None


def _in_type_brackets(tokens: list[Token], i: int) -> bool:
    """Whether an angle bracket of a type, as in ARRAY<ARRAY<INT>>, is open before token i."""
    return any(
        token.token_type == TokenType.LT and before.token_type in Parser.NESTED_TYPE_TOKENS
        for before, token in zip(tokens[:i], tokens[1:i], strict=False)
    )


def _type_before_value(word: str, token: Token) -> str:
    shown = f"'{token.text}'" if token.token_type == TokenType.STRING else token.text
    return (
        f"{word} {shown} has no operator in it; write one, as in {word} = {shown}. A value of a "
        "type is written CAST('5' AS INT)"
    )


def _token_problem(expression: str, clickhouse_text: bool) -> str | None:
    """What ``expression`` has in its tokens that the spec's grammar has no rule for and
    SQLGlot reads anyway, or None. A CLICKHOUSE text keeps NOT for an operand, as ClickHouse
    reads it."""
    try:
        tokens = OssieSQL().tokenize(expression)
    except sqlglot.errors.SqlglotError:
        return None
    for i, (before, token) in enumerate(zip(tokens, tokens[1:], strict=False), 1):
        if problem := _pair_problem(tokens, i):
            return problem
        # t.distinct is a column: a name after a dot is not a keyword.
        name = i > 1 and tokens[i - 2].token_type == TokenType.DOT
        if token.token_type == TokenType.COMMA and not name and (
            before.token_type
            in (
                TokenType.L_PAREN, TokenType.L_BRACKET, TokenType.L_BRACE, TokenType.COMMA,
                TokenType.PARTITION_BY, TokenType.ORDER_BY, TokenType.DISTINCT,
            )
        ):  # fmt: skip
            return _EMPTY_ELEMENT
        # Nothing after the comma: a closing bracket, or the next clause of a window.
        if before.token_type == TokenType.COMMA and token.token_type in (
            TokenType.R_PAREN, TokenType.R_BRACKET, TokenType.R_BRACE,
            TokenType.PARTITION_BY, TokenType.ORDER_BY,
        ):  # fmt: skip
            if clickhouse_text and token.token_type == TokenType.R_PAREN:
                if _one_element_tuple(tokens, i):
                    return _ONE_TUPLE
            return _EMPTY_ELEMENT
        # SQLGlot reads the two as CONCAT('a', 'b'), so x IN ('a' 'b') would look for 'ab'.
        if before.token_type == token.token_type == TokenType.STRING:
            return _TWO_STRINGS
        # SQLGlot reads `x NOT NULL` as x IS NOT NULL. NOT NULL after no operand is a NOT.
        if (
            i > 1
            and before.token_type == TokenType.NOT
            and token.token_type == TokenType.NULL
            and tokens[i - 2].token_type in _OPERAND_ENDS
        ):
            return _NO_IS
        # And `SUBSTRING(s FROM FOR 2)` as SUBSTRING(s, 1, 2), dropping what has no number.
        if (
            not name
            and before.token_type in (TokenType.FROM, TokenType.FOR)
            and token.token_type
            in (
                TokenType.FOR,
                TokenType.R_PAREN,
            )
        ):
            return _NO_BOUND
    # Neither word is a name or a function to SQLGlot, except after a dot (t.then), so each
    # WHEN has its THEN when there are as many of both.
    words = [
        token.token_type
        for before, token in zip([None, *tokens], tokens, strict=False)
        if before is None or before.token_type != TokenType.DOT
    ]
    if words.count(TokenType.WHEN) != words.count(TokenType.THEN):
        return _NO_THEN
    if (problem := _frame_token_problem(expression, tokens)) or clickhouse_text:
        if not problem:
            # SQLGlot reads `array(1, 2)[1]` as the literal `[1]` and drops the call; Ossie
            # SQL is refused for the subscript before it gets here.
            for i, token in enumerate(tokens):
                if token.token_type == TokenType.L_BRACKET and (
                    bracket := _array_call_subscript(expression, tokens, i)
                ):
                    # A slice is refused from the tree, which holds it.
                    if not isinstance(bracket.expressions[0], exp.Slice):
                        return _INDEXES if len(bracket.expressions) > 1 else _ARRAY_CALL_SUBSCRIPT
        return problem
    for i, token in enumerate(tokens[1:], 1):
        before = tokens[i - 1]
        # t.like is a column: a name after a dot is not an operator.
        if i > 1 and tokens[i - 2].token_type == TokenType.DOT:
            continue
        if token.token_type == TokenType.NOT and (
            before.token_type in _OPERATORS
            or (
                before.token_type == TokenType.FROM
                and tokens[max(i - 2, 0)].text.upper() == "DISTINCT"
            )
        ):
            return _NOT_OPERAND
    return None


def _two_numbers(node: exp.Expression) -> bool:
    """Two numbers that SQLGlot reads as one: `10 .5` and `1.2.3` as a number with a member,
    which prints as 10.5, and `.5.3` as the number 0.5.3."""
    if isinstance(node, exp.Dot):
        return isinstance(node.this, exp.Literal) and node.this.is_number
    return isinstance(node, exp.Literal) and node.is_number and node.this.count(".") > 1


def _type_argument_problem(param: exp.DataTypeParam) -> str | None:
    """What is wrong with an argument of a type that is more than one number, string or word:
    SQLGlot also reads `DECIMAL(10 2, 1)`, with 2 as a unit of 10, which it drops."""
    value = param.this
    if param.args.get("expression") and isinstance(value, exp.Var):
        return _NAMED_ELEMENT
    if param.args.get("expression") or isinstance(value, exp.Column) or _two_numbers(value):
        return _TYPE_ARGUMENT
    return None


def _tree_problem(node: exp.Expression, clickhouse_text: bool) -> str | None:
    """What ``node`` is that the spec's grammar has no rule for and SQLGlot reads anyway."""
    if isinstance(node, exp.Window) and node.args.get("alias"):
        return _NAMED_WINDOW
    # `OVER` with nothing after it: SQLGlot's node has the keys of a window only when it read
    # parentheses, and prints OVER () either way.
    if isinstance(node, exp.Window) and "partition_by" not in node.args:
        return _NO_WINDOW
    if isinstance(node, exp.Identifier) and node.this == "":
        return _EMPTY_NAME
    if isinstance(node, exp.DataTypeParam) and (problem := _type_argument_problem(node)):
        return problem
    if _two_numbers(node):
        return _TWO_NUMBERS
    if clickhouse_text:
        if isinstance(node, exp.Slice):
            return _slice_problem(node, _CLICKHOUSE_SLICE)
        if isinstance(node, exp.Bracket) and len(node.expressions) > 1:
            return _CLICKHOUSE_INDEXES
        return None
    # The author's NOT in a list of IN, or at either end of BETWEEN, unparenthesized; the
    # author's parentheses are a Paren, SQLGlot's are looked through. SQLGlot's own NOT, around
    # a predicate, is left to _chain_problem.
    operands = []
    if isinstance(node, exp.In):
        operands = node.expressions
    elif isinstance(node, exp.Between):
        operands = [node.args.get("low"), node.args.get("high")]
    for operand in operands:
        while isinstance(operand, exp.Paren) and "written" not in operand.meta:
            operand = operand.this
        if isinstance(operand, exp.Not) and "written" in operand.meta:
            return _NOT_OPERAND
    return None


def _vendor_syntax(
    expression: str, tree: exp.Expression, clickhouse_text: bool = True
) -> str | None:
    """What ``expression``, read as Ossie SQL, uses that the spec's grammar lacks, or None.
    A text in the CLICKHOUSE dialect is not asked: it is ClickHouse's, and is read as
    written where the SQL sent says the same (clickhouse_problem). With ``clickhouse_text``
    False, the expression is a question's, which has no such text to be put in."""
    try:
        tokens = OssieSQL().tokenize(expression)
    except sqlglot.errors.SqlglotError:
        tokens = []
    for i, token in enumerate(tokens):
        if token.token_type == TokenType.DCOLON:
            return _CAST
        if token.token_type == TokenType.L_BRACE:
            return _BRACE
        if token.token_type == TokenType.L_BRACKET:
            before = [t.token_type for t in tokens[max(i - 2, 0) : i]]
            if before[-1:] == [TokenType.IN] or before == [TokenType.IN, TokenType.ARRAY]:
                return f"{_IN_LITERAL}{_clickhouse_tail(expression, clickhouse_text)}"
            # The tree says what `[` is, not the token before it (`date[1]` is a subscript).
            node = _array_call_subscript(expression, tokens, i) or tree.find(
                exp.Bracket, exp.Array, bfs=False
            )
            if isinstance(node, exp.Bracket) and node.expressions:
                return _subscript_problem(node, expression, clickhouse_text)
            return f"{_LITERAL}{_clickhouse_tail(expression, clickhouse_text)}"
    if tree.find(exp.Escape):
        way_out = _clickhouse_tail(expression, clickhouse_text, ";") or _ESCAPE_TEST_FOR_TEXT
        return f"LIKE ... ESCAPE is not part of Ossie SQL{way_out}"
    for star in tree.find_all(exp.Star):
        # COUNT(*) is the Count whose argument is the Star itself. AGG(*) and METRIC(*)
        # are refused for the call, not for the star.
        counts = isinstance(star.parent, exp.Count) and star.arg_key == "this"
        if not counts and not (agg_call(star.parent) or metric_call(star.parent)):
            return _star_problem(star, expression, clickhouse_text)
    return None


def _parse_expression(expression: str, dialect: type[OssieSQL] | str) -> exp.Expression:
    """The tree of ``expression``. SQLGlot reads a text that starts with a word such as
    comment, load, drop or if as a statement, which it keeps as text. The word is a name in
    the spec's grammar, so the text is read again with the word quoted, or, where it calls a
    function, in parentheses."""
    tree = sqlglot.parse_one(expression, read=dialect)
    if not isinstance(tree, exp.Command):
        return tree
    word, *rest = OssieSQL().tokenize(expression)
    if rest and rest[0].token_type == TokenType.L_PAREN:
        wrapped = sqlglot.parse_one(f"({expression}\n)", read=dialect)
        if not isinstance(wrapped, exp.Paren):  # `call(x)) + (1`
            raise sqlglot.errors.ParseError("Invalid expression / Unexpected token")
        return wrapped.this.pop()
    head, tail = expression[: word.start], expression[word.end + 1 :]
    tree = sqlglot.parse_one(f'{head}"{word.text}"{tail}', read=dialect)
    for name in tree.find_all(exp.Identifier):
        if name.this == word.text:
            name.set("quoted", False)  # as written
            break
    return tree


def parse(
    expression: str, question: bool = False, named: bool = False, field: bool = False
) -> exp.Expression:
    """Parse an Ossie expression, rejecting constructs the spec disallows. With
    ``question``, a metric name may take a FILTER (QuestionSQL): only an expression over
    metrics in a question does. ``question`` and ``named`` (a question's filter) say that
    the text names the model's metrics, and ``field`` that it is a field's: they change
    the advice a call of METRIC gets."""
    try:
        tree = _parse_expression(expression, QuestionSQL if question else OssieSQL)
    except sqlglot.errors.SqlglotError as e:
        raise ValueError(f"cannot parse {expression!r}: {str(e).splitlines()[0]}") from e
    except AttributeError as e:  # SQLGlot's own, on `{:}` (a canary in tests/test_canaries.py)
        raise ValueError(f"cannot parse {expression!r}: invalid expression") from e
    in_question = question or named
    # A subquery is refused as one, before the vendor syntax it may hold (`SELECT *`).
    for node in tree.walk():
        if isinstance(node, _DISALLOWED):
            raise ValueError(
                f"{type(node).__name__} is not allowed in an Ossie expression: {expression!r}"
            )
    if not isinstance(expression, ClickHouseText) and (
        problem := _vendor_syntax(expression, tree, not in_question)
    ):
        raise ValueError(f"{problem}: {expression!r}")
    if problem := _token_problem(expression, isinstance(expression, ClickHouseText)):
        raise ValueError(f"{problem}: {expression!r}")
    for node in tree.walk():
        if problem := _tree_problem(node, isinstance(expression, ClickHouseText)):
            raise ValueError(f"{problem}: {expression!r}")
        # A CLICKHOUSE text counts from 1, as SQLGlot's ClickHouse generator does. offset=1
        # says so: the generator then adds nothing to the index, whatever the container is,
        # also one that is typed only after the planner puts a field in the place of its
        # name (a canary in tests/test_canaries.py).
        if isinstance(node, exp.Bracket) and isinstance(expression, ClickHouseText):
            node.set("offset", 1)
        if metric_call(node):
            if not isinstance(expression, ClickHouseText):
                where = "question" if in_question else "field" if field else "metric"
                raise ValueError(f"{metric_refusal(node, where)}: {expression!r}")
            node.meta["vendor_call"] = True
        # ClickHouse chains from the left as SQLGlot does, so a CLICKHOUSE text that chains
        # is sent as it reads there (clickhouse_problem compares the two).
        if not isinstance(expression, ClickHouseText) and (problem := _chain_problem(node)):
            raise ValueError(f"{problem}: {expression!r}")
        # A CLICKHOUSE text is ClickHouse's own call (dateDiff, dateTrunc, date_add), which
        # takes a quoted or a bare unit and more units than the spec's, and is sent as
        # written (clickhouse_problem).
        if type(node) in _DATE_CALLS and not isinstance(expression, ClickHouseText):
            written, in_spec, fix = node.meta.get("part", ("", True, None))
            if not in_spec:
                name, quoted = _DATE_CALLS[type(node)]
                raise ValueError(f"{_part_problem(name, quoted, written, fix)}: {expression!r}")
        filtered_metric = (
            question and isinstance(node, exp.Filter) and isinstance(node.this, exp.Column)
        )
        if not filtered_metric and (problem := _shape_problem(node)):
            raise ValueError(f"{problem}: {expression!r}")
        # Spec, "Window ORDER BY NULL Placement": without NULLS FIRST | LAST, NULL is the
        # largest value, so DESC puts it first. ClickHouse's default is last both ways,
        # which already is the spec's for ASC. Set here, not in a rewrite, which reads
        # meta["nulls"] after a copy.
        if (
            isinstance(node, exp.Ordered)
            and node.args.get("desc")
            and "nulls" not in node.meta
            and _in_window_order(node)
        ):
            node.set("nulls_first", True)
    return tree


def source_columns(tree: exp.Expression, ds: OssieDataset) -> list[str]:
    """The source columns a parsed metric of ``ds`` reads as ``source.column``, in order
    of appearance. Empty when ``ds`` declares a field named ``source``: the qualifier is
    then that field, and the planner refuses the metric (spec, "Metric Scoping")."""
    if not reads_source(ds):
        return []
    return [
        c.name for c in tree.find_all(exp.Column) if c.table and c.table.upper() == SOURCE_QUALIFIER
    ]


def outside_spec(node: exp.Expression) -> bool:
    """A call, in a tree from parse(), of a function that is not the spec's. AGG is
    the spec's, and the planner expands it before any SQL is built. METRIC is reserved
    and parse() refuses it, unless the text is a vendor's (CLICKHOUSE), where a call is
    one of the server's functions."""
    return isinstance(node, exp.Anonymous) and (
        node.name.upper() not in _CATALOG | {"AGG", "METRIC"} or bool(node.meta.get("vendor_call"))
    )


def passthrough_functions(tree: exp.Expression) -> set[str]:
    """Function names in a tree from parse() that are not the spec's.

    They reach ClickHouse as written, so only the server can say whether they
    exist (Executor checks them against system.functions)."""
    return {f.name for f in tree.find_all(exp.Anonymous) if outside_spec(f)}


# --- ClickHouse rewrites ----------------------------------------------------


def _f(name: str, *args: exp.Expression | None) -> exp.Anonymous:
    return exp.Anonymous(this=name, expressions=[a for a in args if a is not None])


def _param_agg(name: str, param: exp.Expression, arg: exp.Expression) -> exp.Expression:
    """ClickHouse parametric aggregate: name(param)(arg)."""
    return exp.ParameterizedAgg(this=exp.to_identifier(name), expressions=[param], params=[arg])


# Spec TO_CHAR / TO_DATE format tokens -> ClickHouse formatDateTime / parseDateTime.
_FORMAT_TOKENS = {
    "YYYY": "%Y", "YY": "%y", "MONTH": "%M", "MON": "%b", "MM": "%m", "MI": "%i",
    "DD": "%d", "DAY": "%W", "DY": "%a", "HH24": "%H", "HH12": "%I", "HH": "%I",
    "SS": "%S", "AM": "%p", "PM": "%p",
}  # fmt: skip
_FORMAT_RE = re.compile("|".join(sorted(_FORMAT_TOKENS, key=len, reverse=True)) + "|%")


def convert_format(fmt: str) -> str:
    return _FORMAT_RE.sub(lambda m: "%%" if m[0] == "%" else _FORMAT_TOKENS[m[0]], fmt)


def _fmt_literal(node: exp.Expression | None) -> exp.Literal:
    if not isinstance(node, exp.Literal) or not node.is_string:
        raise ValueError(
            f"date format must be a string literal, got {message_sql(node) if node else None}"
        )
    return exp.Literal.string(convert_format(node.this))


# ClickHouse's EXTRACT does not accept these parts.
_EXTRACT_PARTS = {
    "DAYOFWEEK": "toDayOfWeek",
    "DAYOFYEAR": "toDayOfYear",
}

# Functions SQLGlot keeps as exp.Anonymous (no dedicated node): name -> rewrite(args).
_ANONYMOUS = {
    # quantileTDigest refuses Decimal, as quantileExactInclusive does (_percentile_cont).
    "APPROX_PERCENTILE": lambda a: _param_agg("quantileTDigest", a[1], _to_float(a[0])),
    "TO_DATE": lambda a: (
        _f("toDate", a[0])
        if len(a) == 1
        else _f("toDate", _f("parseDateTime", a[0], _fmt_literal(a[1])))
    ),
    "IFF": lambda a: _f("if", *a),
    "ZEROIFNULL": lambda a: _f("ifNull", a[0], exp.Literal.number(0)),
    "NULLIFZERO": lambda a: _f("nullIf", a[0], exp.Literal.number(0)),
}


# The same, for those that read a date or time in the model's time zone: (args, zone).
_ZONED = {
    "TO_TIMESTAMP": lambda a, z: (
        _f("parseDateTimeBestEffort", a[0], z)
        if len(a) == 1
        else _f("parseDateTime", a[0], _fmt_literal(a[1]), z)
    ),
}

# ClickHouse's own clock, written in a filter or a model, is the server's zone without
# a zone argument; the answer must not be, as with CURRENT_DATE. Agents write today()
# for today (#56). None keeps the call as written: a zone is already there.
_CLOCKS = {
    "NOW": lambda a, z: None if a else _f("now", z),
    "NOW64": lambda a, z: None if len(a) > 1 else _f("now64", *a or [exp.Literal.number(3)], z),
    "TODAY": lambda a, z: None if a else _f("toDate", _f("now", z)),
    "YESTERDAY": lambda a, z: (
        None if a else _f("subtractDays", _f("toDate", _f("now", z)), exp.Literal.number(1))
    ),
}
# ClickHouse's aliases of the same functions (system.functions alias_to).
_CLOCKS |= {"CURDATE": _CLOCKS["TODAY"], "LOCALTIMESTAMP": _CLOCKS["NOW"]}

# With a zone too: a string without an offset is read in the model's, not the server's.
_TIMESTAMPS = (
    exp.DType.TIMESTAMP,
    exp.DType.TIMESTAMPNTZ,
    exp.DType.TIMESTAMPTZ,
    exp.DType.TIMESTAMPLTZ,
    exp.DType.DATETIME,
)
_FRACTION = re.compile(r":\d\d\.(\d{1,9})")

_ONE = exp.Literal.number("1.0")


def _to_float(x: exp.Expression) -> exp.Expression:
    """``x * 1.0``: Float64. Unlike toFloat64, ClickHouse refuses it for a Date,
    DateTime or String, as Postgres does, where toFloat64 would take a date's day
    count or parse the string."""
    return exp.Mul(this=x, expression=_ONE.copy())


def _percentile_cont(p: exp.Expression, arg: exp.Expression) -> exp.Expression:
    """Spec PERCENTILE_CONT (Postgres semantics): exact, interpolated between the two
    nearest values, NULL for an empty set.

    ClickHouse's quantile and median keep a sample of 8192 values, so they are exact
    only below that. quantileExactInclusive interpolates as the spec does but rejects
    Decimal (Postgres computes in double precision too) and answers an empty set with
    nan, which COALESCE and comparisons take for a value. OrNull makes that NULL and,
    unlike if(COUNT(x) = 0, ...), keeps a single aggregate that FILTER can apply to.

    The argument is made Float64 with _to_float; quantileExactInclusive alone would
    answer a date with its day count.
    """
    if isinstance(arg, exp.Distinct):
        arg = exp.Distinct(expressions=[_to_float(arg.expressions[0])])
    else:
        arg = _to_float(arg)
    return _param_agg("quantileExactInclusiveOrNull", p, arg)


def _round(node: exp.Round) -> exp.Expression:
    """Spec ROUND (expression_language.md, "Numeric Semantics"): a value exactly halfway
    rounds away from zero, ROUND(2.5, 0) = 3 and ROUND(0.125, 2) = 0.13.

    ClickHouse's round does that for integers and Decimal but rounds a Float tie to
    even (round(2.5) = 2, round(0.125, 2) = 0.12), and the translator does not know an
    argument's type. So every ROUND is the spec's equivalent expression: with
    y = abs(x) * 10^d, sign(x) * (floor(y) + if(2 * (y - floor(y)) >= 1, 1, 0)) / 10^d.
    Integer factors and literals keep Decimal arithmetic in Decimal, exact and at x's
    scale; a Float tie is best effort, as the spec says (2.675 is 2.68: 2.675 * 100 is
    267.5 in Float64). Integers come back as Int64 for d = 0 and as Float64 otherwise,
    exact below 2^53.

    A negative d rounds to a multiple of g = 10^-d through the rest r of abs(x) after
    the multiples of g, so no factor is a fraction: sign(x) * (q + if(2 * r >= g, 1,
    0)) * g with q = floor(abs(x) / g). Decimal division keeps x's scale and drops
    digits, which floor drops anyway; r is not x % g, which is wrong for a Decimal
    (the MOD rule below).

    The quotient is divide(), not exp.Div, which the rewrite would make Float64 when it
    runs again over an inlined metric.

    A d that is not a whole number literal, a column say, keeps ClickHouse's round:
    the spec writes 10^d as an exact literal, and round is right there for integers
    and Decimal; a Float tie rounds to even, as it did."""
    x, digits = node.this, _round_digits(node)
    if digits is None:
        return node
    one, two = exp.Literal.number(1), exp.Literal.number(2)
    zero = exp.Literal.number(0)
    size = _f("abs", x.copy())
    if digits >= 0:
        factor = exp.Literal.number(10**digits)
        y = exp.Mul(this=size, expression=factor.copy()) if digits else size
        whole = _f("floor", y.copy())
        half = exp.Mul(this=two, expression=exp.Sub(this=y, expression=whole.copy()))
        up = _f("if", exp.GTE(this=half, expression=one), one.copy(), zero)
        rounded = exp.Mul(this=_f("sign", x.copy()), expression=exp.Add(this=whole, expression=up))
        return _f("divide", rounded, factor) if digits else rounded
    step = exp.Literal.number(10**-digits)
    whole = _f("floor", _f("divide", size, step.copy()))
    rest = exp.Sub(this=size.copy(), expression=exp.Mul(this=whole.copy(), expression=step.copy()))
    half = exp.Mul(this=two, expression=rest)
    up = _f("if", exp.GTE(this=half, expression=step.copy()), one, zero)
    count = exp.Add(this=whole, expression=up)
    return exp.Mul(this=_f("sign", x.copy()), expression=exp.Mul(this=count, expression=step))


def _never_null(node: exp.Expression) -> bool:
    """A literal, a minus sign before one, or either in parentheses."""
    node = node.unnest()
    if isinstance(node, exp.Neg):
        node = node.this.unnest()
    return isinstance(node, exp.Literal | exp.Boolean)


def _null_if_any_null(node: exp.Greatest | exp.Least) -> exp.Expression:
    """Spec GREATEST and LEAST (expression_language.md, "Comparison Functions"): the
    functions of SQL:2023 optional feature T054, NULL if any argument is NULL.

    ClickHouse's greatest and least skip a NULL, and greatest(1, NULL) is 1. So the call
    is guarded: CASE WHEN a IS NULL OR b IS NULL THEN NULL ELSE greatest(a, b) END, one
    test per argument, any arity. An argument that is a non-NULL literal is never NULL
    and has no test; a call of such arguments alone is left as it is. The call inside is
    an anonymous function, not exp.Greatest, so a second rewrite (an inlined metric) does
    not guard it again; it prints in ClickHouse's own lower case."""
    args = [node.this, *node.expressions]
    unknown = [a for a in args if not _never_null(a)]
    if not unknown:
        return node
    name = "greatest" if isinstance(node, exp.Greatest) else "least"
    nulls = [exp.Is(this=a.copy(), expression=exp.Null()) for a in unknown]
    return exp.Case(
        ifs=[exp.If(this=exp.or_(*nulls, copy=False), true=exp.Null())],
        default=_f(name, *(a.copy() for a in args)),
    )


def _timestamp_literal(node: exp.Cast, zone: exp.Literal) -> exp.Expression:
    """A wall-clock timestamp written as a string, read in the model's zone.

    ClickHouse reads CAST(s AS DateTime) in the server's zone, which a model's
    answers must not depend on, and drops a fraction. An offset in the string
    (``+00:00``, as values are shown) still names the instant. TRY_CAST is
    accurateCastOrNull to the zoned type: toDateTimeOrNull returns NULL for a
    string with an offset."""
    text = node.this.this
    fraction = _FRACTION.search(text)
    digits = exp.Literal.number(len(fraction[1])) if fraction else None
    if isinstance(node, exp.TryCast):
        args = ", ".join(a.sql("clickhouse") for a in (digits, zone) if a is not None)
        to = exp.Literal.string(f"{'DateTime64' if fraction else 'DateTime'}({args})")
        return _f("accurateCastOrNull", node.this, to)
    return _f("toDateTime64" if fraction else "toDateTime", node.this, digits, zone)


def rewrite(node: exp.Expression, zone: str = DEFAULT_TIME_ZONE) -> exp.Expression:
    """``node`` for ClickHouse. ``zone`` is the model's time zone (model.time_zone())."""
    if isinstance(node, exp.Anonymous):
        name = node.name.upper()
        if name in _ZONED:
            return _ZONED[name](node.expressions, exp.Literal.string(zone))
        if name in _CLOCKS:
            return _CLOCKS[name](node.expressions, exp.Literal.string(zone)) or node
        fn = _ANONYMOUS.get(name)
        return fn(node.expressions) if fn else node
    # The current date and a wall-clock time are those of the model's zone; now(zone)
    # is the same instant as now(), so comparisons and differences do not change.
    if isinstance(node, exp.CurrentTimestamp):
        return _f("now", exp.Literal.string(zone))
    if isinstance(node, exp.CurrentDate):
        return _f("toDate", _f("now", exp.Literal.string(zone)))
    if isinstance(node, exp.CurrentTime):
        return _f("toTime", _f("now", exp.Literal.string(zone)))
    # dateDiff counts boundaries in its arguments' zone, and when they have two it
    # miscounts hours and longer: a DateTime('UTC') column 2 hours before now('America/
    # New_York') is 7 hours apart. Counted in the model's zone, as CURRENT_DATE is.
    if isinstance(node, exp.DateDiff):
        unit = exp.Literal.string(node.unit.name.lower())
        return _f("dateDiff", unit, node.expression, node.this, exp.Literal.string(zone))
    if (
        isinstance(node, exp.Cast)  # TryCast too
        and node.this.is_string
        and node.to.this in _TIMESTAMPS
    ):
        return _timestamp_literal(node, exp.Literal.string(zone))
    if isinstance(node, exp.Round):
        return _round(node)
    if isinstance(node, exp.Greatest | exp.Least):
        return _null_if_any_null(node)
    # ClickHouse's modulo does not align Decimal scales: toDecimal64(125.50, 2) % 7 is
    # 0.06, the rest of 12550 % 7, and % toDecimal64(7, 0) is too; the spec's MOD is
    # 6.5. intDiv aligns them and truncates toward zero, so a - b * intDiv(a, b) keeps
    # the dividend's sign, as % does; integers stay integers and Decimal stays Decimal,
    # exact. Rewritten twice (an inlined metric), the minus and intDiv stay.
    if isinstance(node, exp.Mod):
        a, b = node.this, node.expression
        quotient = _f("intDiv", a.copy(), b.copy())
        return exp.Sub(this=a, expression=exp.Mul(this=b, expression=quotient))
    if isinstance(node, exp.Median):
        return _percentile_cont(exp.Literal.number(0.5), node.this)
    if isinstance(node, exp.WithinGroup) and isinstance(
        node.this, exp.PercentileCont | exp.PercentileDisc
    ):
        order = node.expression.expressions[0]
        p, arg, desc = node.this.this, order.this, bool(order.args.get("desc"))
        if isinstance(node.this, exp.PercentileCont):
            if desc:
                p = exp.Sub(this=exp.Literal.number(1), expression=p)
            return _percentile_cont(p, arg)
        # Spec (Postgres semantics): the first value whose cumulative share reaches p,
        # so element ceil(p * n) of the sorted values (1-based, at least 1), NULL for
        # an empty set. quantileExact takes element floor(p * n) + 1: one too high
        # whenever p * n is whole.
        n = exp.Count(this=arg)
        # Anonymous, not exp.Greatest: the argument is never NULL, so the guard of
        # _null_if_any_null is not wanted, and a second rewrite must not add it.
        index = _f(
            "toUInt64",
            _f(
                "GREATEST",
                exp.Ceil(this=exp.Mul(this=p, expression=n)),
                exp.Literal.number(1),
            ),
        )
        values = _f(
            "arrayReverseSort" if desc else "arraySort",
            exp.AnonymousAggFunc(this="groupArray", expressions=[arg]),
        )
        return _f(
            "if",
            exp.EQ(this=n.copy(), expression=exp.Literal.number(0)),
            exp.Null(),
            _f("arrayElement", values, index),
        )
    # FILTER applies to one aggregate, and ClickHouse reads it as the -If combinator.
    # A rewrite above turned the aggregate under it into an expression of several
    # (PERCENTILE_DISC), so each of them takes the condition. An aggregate SQLGlot does
    # not know (Anonymous) holds none and keeps its FILTER.
    if isinstance(node, exp.Filter) and not isinstance(node.this, exp.AggFunc):
        aggs = list(node.this.find_all(exp.AggFunc))
        if not aggs:
            return node
        for agg in aggs:
            agg.replace(exp.Filter(this=agg.copy(), expression=node.expression.copy()))
        return node.this
    # ClickHouse keeps the dividend's scale when it divides a Decimal: 10.00 / 350.00 is
    # 0.02, and SUM(price) / 3 drops digits the same way. Postgres (numeric) and DuckDB
    # (double) give 0.0285714..., so the dividend becomes Float64, as DuckDB divides;
    # integers already divide to Float64 in ClickHouse.
    if isinstance(node, exp.Div):
        # Idempotent: a metric inlined into a filter is rewritten again with it. The
        # quotient of a division is Float64 already (a / b / c).
        this = node.this.unnest()
        floated = isinstance(this, exp.Mul) and this.expression == _ONE
        if not floated and not isinstance(this, exp.Div):
            node.set("this", _to_float(node.this))
        return node
    # ClickHouse's log takes one argument, the natural logarithm. SQLGlot prints LOG(2, x)
    # and LOG(10, x) as log2 and log10, and any other base as written, which fails.
    if isinstance(node, exp.Log) and node.expression:
        base = node.this
        # SQLGlot's generator tells 2 and 10 by the text, past a minus sign: LOG(-2, x)
        # printed as log2(x). By value here, so 2.0 and 1e1 stay exact; LN(x) / LN(10.0)
        # is 2.9999999999999996 for x = 1000.
        if isinstance(base, exp.Literal) and not base.is_string:
            value = Decimal(base.this)
            if value in (2, 10):
                node.set("this", exp.Literal.number(int(value)))
                return node
        # Floated as the Div rule floats it: rewritten twice, the same.
        return exp.Div(this=_to_float(exp.Ln(this=node.expression)), expression=exp.Ln(this=base))
    if isinstance(node, exp.Extract) and node.name.upper() in _EXTRACT_PARTS:
        return _f(_EXTRACT_PARTS[node.name.upper()], node.expression)
    if isinstance(node, exp.ToChar):
        return _f("formatDateTime", node.this, _fmt_literal(node.args.get("format")))
    # Spec: the first match. ClickHouse's regexpExtract returns the first capture
    # group when the pattern has one; group 0 is the whole match, as in DuckDB. A
    # third argument is the group in both, though SQLGlot reads it as a position.
    if isinstance(node, exp.RegexpExtract):
        group = node.args.get("position") or exp.Literal.number(0)
        return _f("regexpExtract", node.this, node.expression, group)
    # SPLIT_PART is NULL when an argument is. splitByString returns an Array, which
    # ClickHouse never makes Nullable: a NULL string gives an empty one and the part
    # '', and a NULL delimiter splits into characters. A NULL part is NULL already.
    if isinstance(node, exp.SplitPart):
        text, delimiter = node.this, node.args["delimiter"]
        parts = _f("splitByString", delimiter, text)
        return _f(
            "if",
            exp.or_(
                exp.Is(this=text.copy(), expression=exp.Null()),
                exp.Is(this=delimiter.copy(), expression=exp.Null()),
            ),
            exp.Null(),
            _f("arrayElement", parts, node.args["part_index"]),
        )
    # Spec windows follow ANSI SQL: NULL when the row does not exist, and NULLs are
    # respected. ClickHouse returns the type's default (0) for a non-Nullable argument
    # and skips NULLs in first_value / last_value. A Nullable argument also lets a
    # NULL or Nullable default through (ClickHouse wants the argument's type).
    if isinstance(node, exp.Lag | exp.Lead | exp.NthValue):
        # Idempotent: a metric inlined into a filter is rewritten again with it.
        if not (isinstance(node.this, exp.Anonymous) and node.this.name == "toNullable"):
            node.set("this", _f("toNullable", node.this))
        return node
    if isinstance(node, exp.FirstValue | exp.LastValue) and not isinstance(
        node.parent, exp.RespectNulls | exp.IgnoreNulls
    ):
        return exp.RespectNulls(this=node)
    return node


# Nodes SQLGlot prints between or before their operands. AND, OR and COLLATE are also
# functions to SQLGlot; other functions print as calls.
_OPERATOR = exp.Binary | exp.Unary | exp.Predicate


def _operator(node: exp.Expression | None) -> bool:
    if isinstance(node, exp.Connector | exp.Collate):
        return True
    return isinstance(node, _OPERATOR) and not isinstance(node, exp.Func | exp.Paren)


def rewrite_tree(
    tree: exp.Expression,
    zone: str = DEFAULT_TIME_ZONE,
    keep: Callable[[exp.Expression], bool] | None = None,
) -> exp.Expression:
    """A copy of ``tree`` with every node rewritten for ClickHouse, except those
    ``keep`` says to leave as they are (clickhouse_problem).

    SQLGlot prints a tree as it stands, without parentheses for precedence, so an
    operator a rewrite builds or an inlined field or metric brings under another
    operator would be regrouped: ``net * 2``, ``net`` being ``amount - 5``, must not
    print as ``amount - 5 * 2``. Every operator under another operator, or under a
    subscript, ends up in parentheses, except the left operand of the same operator
    (``a - b - c``), which reads the same without them."""
    tree = tree.copy()
    # Bottom-up, so a rewrite that replaces a node still sees its arguments rewritten;
    # Expression.transform does not descend into a replaced node.
    for node in reversed(list(tree.dfs())):
        parent, arg_key, index = node.parent, node.arg_key, node.index
        new = node if keep and keep(node) else rewrite(node, zone)
        if new is node:
            continue
        if parent is None:
            tree = new
        else:
            parent.set(arg_key, new, index)
    for node in list(tree.walk()):
        parent, arg_key, index = node.parent, node.arg_key, node.index
        # A list element (IN (a + 1, 2)) is set off by commas already. ESCAPE and the
        # dot bind tighter than any operator: `(x LIKE 'a!%') ESCAPE '!'` does not parse.
        if index is not None or isinstance(parent, exp.Escape | exp.Dot):
            continue
        # A subscript binds tighter than any operator too: a field `a || b` under `f[1]`
        # must not print as a || b[1].
        subscripted = isinstance(parent, exp.Bracket) and arg_key == "this"
        if not (_operator(node) and (subscripted or _operator(parent))):
            continue
        if arg_key == "this" and type(node) is type(parent) and isinstance(node, exp.Binary):
            continue
        parent.set(arg_key, exp.paren(node, copy=False), index)
    return tree


def to_clickhouse(expression: str | exp.Expression, zone: str = DEFAULT_TIME_ZONE) -> str:
    """ClickHouse SQL for an Ossie expression."""
    tree = parse(expression) if isinstance(expression, str) else expression
    return rewrite_tree(tree, zone).sql(dialect="clickhouse")


def translate(expression: OssieExpression) -> str:
    """ClickHouse SQL for a model field or metric expression."""
    return to_clickhouse(pick_expression(expression))


# --- ClickHouse's own SQL --------------------------------------------------
#
# A text in the CLICKHOUSE dialect is ClickHouse SQL. It is read as any other text
# (parse, rewrite_tree) where the SQL that reaches ClickHouse is what its author wrote,
# give or take the differences below; elsewhere it is refused with what to write
# instead. Accepting what is sent as written, rather than refusing a list of known
# differences, keeps a difference no list names from changing an answer
# (docs/decisions/clickhouse-dialect.md).

# Why a construct ClickHouse reads differently is refused, and what to write instead.
# Each test takes a node of the text read as Ossie SQL and the text as ClickHouse reads
# it (_canonical), and holds only where that node is read otherwise: a text refused for
# another reason is not refused in the name of a construct it writes alike.
_CLICKHOUSE_READINGS: tuple[tuple[Callable[[exp.Expression, exp.Expression], bool], str], ...] = (
    (
        lambda n, _: isinstance(n, exp.Length),
        "`length` counts characters in Ossie SQL and bytes in ClickHouse; call "
        "`lengthUTF8` for characters, or `OCTET_LENGTH` for bytes or an array's elements",
    ),
    (
        # position(needle IN haystack) is read alike, position(a, b) is not.
        lambda n, written: (
            isinstance(n, exp.StrPosition)
            and n.sql(dialect="clickhouse")
            not in {p.sql(dialect="clickhouse") for p in written.find_all(exp.StrPosition)}
        ),
        "`position(haystack, needle)` takes the string first in ClickHouse and the "
        "substring first in Ossie SQL; write `position(needle IN haystack)`, which "
        "both read alike",
    ),
    (
        # round(x, d) with a d that is not a whole number literal is sent as written.
        lambda n, _: isinstance(n, exp.Round) and _round_digits(n) is not None,
        "`round` takes a Float tie to the even neighbour in ClickHouse and away from "
        "zero in Ossie SQL; call `roundBankers` for the even neighbour of a Float, or "
        "write the expression as `sql`, whose ROUND takes every tie away from zero, as "
        "ClickHouse's `round` does for a Decimal",
    ),
    (
        lambda n, _: isinstance(n, exp.Mod),
        "`%` keeps Decimal scales apart in ClickHouse and aligns them in Ossie SQL; call "
        "`modulo(a, b)` for ClickHouse's, or write the expression as `sql` for the "
        "spec's MOD",
    ),
    (
        lambda n, _: isinstance(n, exp.Greatest | exp.Least),
        "`greatest` and `least` skip a NULL argument in ClickHouse and return NULL in "
        "Ossie SQL; write the expression as `sql`, whose GREATEST and LEAST return NULL "
        "if any argument is NULL",
    ),
    (
        lambda n, _: isinstance(n, exp.Median),
        "`median` is approximate in ClickHouse and exact in Ossie SQL; write the "
        "expression as `sql`, where MEDIAN is exact",
    ),
    (
        lambda n, _: (
            isinstance(n, exp.Ordered)
            and bool(n.args.get("desc"))
            and _in_window_order(n)
            and "nulls" not in n.meta
        ),
        "a window's `ORDER BY ... DESC` puts NULL last in ClickHouse and first in Ossie "
        "SQL; write `NULLS LAST` or `NULLS FIRST`",
    ),
    (
        # '\d' is read alike: ClickHouse keeps a backslash it does not know as an escape.
        lambda n, _: (
            isinstance(n, exp.Literal)
            and n.is_string
            and "\\" in n.this
            and _clickhouse_string(n.this) != n.this
        ),
        "a backslash in a string escapes the next character in ClickHouse and is a "
        "character of its own in Ossie SQL; write the expression as `sql` with each "
        "backslash once ('\\\\d' as '\\d')",
    ),
    (
        # SQLGlot's default dialect does not know these types and prints their names in
        # upper case inside Nullable: LowCardinality(String) as
        # Nullable(LowCardinality(STRING)), which ClickHouse refuses.
        lambda n, _: isinstance(n, exp.Cast) and n.to.this == exp.DType.USERDEFINED,
        "a cast to a type of ClickHouse's own, such as LowCardinality or Tuple, does "
        "not reach ClickHouse as written; call a conversion function, such as "
        "`toLowCardinality(x)`",
    ),
    (
        lambda n, _: isinstance(n, exp.Cast) and n.this.is_string and n.to.this in _TIMESTAMPS,
        "a string cast to a time is read in the model's time zone in Ossie SQL and in "
        "the server's in ClickHouse; call `toDateTime(string, zone)`, or write the "
        "expression as `sql`",
    ),
)


# A string literal as ClickHouse writes one, with '' or a backslash escaping a quote.
_STRING = re.compile(r"'(?:[^'\\]|\\.|'')*'")


def _clickhouse_string(text: str) -> str:
    """The string ClickHouse reads from ``text`` written between single quotes."""
    quoted = "'" + text.replace("'", "''") + "'"
    return sqlglot.parse_one(quoted, read="clickhouse").this


def _same_as_written(node: exp.Expression) -> bool:
    """A node whose rewrite is a difference a text in CLICKHOUSE accepts: the model's
    time zone for ClickHouse's clocks and dateDiff, as in `sql`
    (docs/decisions/time-zone.md), and a division made Float64
    (docs/decisions/division-to-float64.md), which changes only a Decimal quotient."""
    if isinstance(node, exp.Anonymous):
        return node.name.upper() in _CLOCKS
    return isinstance(node, exp.CurrentDate | exp.CurrentTimestamp | exp.DateDiff | exp.Div)


def _canonical(tree: exp.Expression) -> exp.Expression:
    """``tree``, read in ClickHouse's dialect, without what changes no meaning there:
    parentheses (the tree holds the grouping), if() for CASE and Nullable around a
    type that holds no other type.
    SQLGlot reads CURRENT_TIMESTAMP without parentheses as a column, ClickHouse as its
    clock (a canary in tests/test_canaries.py)."""
    tree = tree.copy()
    for node in reversed(list(tree.dfs())):
        new = node
        if isinstance(node, exp.Paren):
            new = node.this
        elif isinstance(node, exp.If) and not isinstance(node.parent, exp.Case):
            new = exp.Case(
                ifs=[exp.If(this=node.this, true=node.args["true"])],
                default=node.args.get("false"),
            )
        elif isinstance(node, exp.DataType) and not any(
            isinstance(e, exp.DataType) for e in node.expressions
        ):
            node.set("nullable", None)
        elif (
            isinstance(node, exp.Column)
            and not node.table
            and not node.this.quoted
            and node.name.upper() == "CURRENT_TIMESTAMP"
        ):
            new = exp.CurrentTimestamp()
        if new is node:
            continue
        if node.parent is None:
            tree = new
        else:
            node.replace(new)
    return tree


@cache
def clickhouse_problem(text: str) -> str | None:
    """Why ``text``, an expression in the CLICKHOUSE dialect, is refused, or None.

    Accepted when the SQL sent to ClickHouse reads, in ClickHouse's dialect, as the
    text does, but for _same_as_written's rewrites and _canonical's spellings.
    A text parse() refuses is refused with parse()'s reason."""
    try:
        tree = parse(ClickHouseText(text))
        sent = rewrite_tree(tree, keep=_same_as_written).sql(dialect="clickhouse")
    except ValueError as e:
        if "`" in _STRING.sub("", text):
            return (
                "written for ClickHouse: a name in backticks is not read; quote it in "
                'double quotes ("order id"), which ClickHouse reads alike'
            )
        # parse() reads every text as Ossie SQL and names what it refuses.
        return f"written for ClickHouse, read as Ossie SQL: {str(e).removesuffix(f': {text!r}')}"
    try:
        written = _parse_expression(text, "clickhouse")
        ours = _parse_expression(sent, "clickhouse")
    except sqlglot.errors.SqlglotError as e:
        return f"written for ClickHouse, but not ClickHouse SQL: {str(e).splitlines()[0]}"
    written = _canonical(written)
    if written == _canonical(ours):
        return None
    for node in tree.walk():
        for differs, why in _CLICKHOUSE_READINGS:
            if differs(node, written):
                return f"written for ClickHouse: {why}"
    if any(_regrouped_is(node) for node in tree.walk()):
        # A chain with an IS [NOT] NULL on the right: ClickHouse reads `x = y IS NULL` as
        # `(x = y) IS NULL`, and the SQL sent groups the IS first, as the spec's grammar does.
        # Writing what is sent would change what the text says to ClickHouse. Any other
        # chain reads alike in both, so the difference is the rewrite and the next message.
        return (
            f"written for ClickHouse: a chain of comparisons that this executor would send as "
            f"{sent}, where ClickHouse reads it from the left; parenthesize it as you mean it, "
            "e.g. `(x = y) IS NULL`"
        )
    return (
        f"written for ClickHouse: this executor would send {sent} instead; write that, "
        "or the expression as `sql`"
    )


def untranslatable(model: OssieSemanticModel) -> tuple[dict[str, str], dict[str, str]]:
    """Fields ("dataset.field") and metrics (a dataset's as "dataset.metric") whose
    expression does not translate, with why.

    The executor hides them: an expression that does not parse cannot be shown
    to read only columns the user may see. A call of AGG is refused outside a model's
    metric; the planner checks what one names. A call of METRIC is refused in Ossie SQL,
    by parse(), before any server check; a CLICKHOUSE text may call a server function of
    that name. A field that aggregates outside a window
    is refused too; the executor adds those whose aggregate only the server knows."""

    def problem(expression: OssieExpression, where: str | None) -> str | None:
        try:
            text = pick_expression(expression)
            tree = parse(text, field=where == "a field")
            if where and (refusal := agg_refusal(tree, where)):
                return f"{refusal}: {text!r}"
            if where == "a field" and unwindowed_aggregate(tree):
                return f"{FIELD_AGGREGATE_RULE}: {text!r}"
            to_clickhouse(tree)
        except ValueError as e:
            return str(e)
        return None

    fields = {
        f"{d.name}.{f.name}": p
        for d in model.datasets
        for f in d.fields or []
        if (p := problem(f.expression, "a field"))
    }
    metrics = {
        n: p
        for n, m, ds in all_metrics(model)
        if (p := problem(m.expression, "a metric of a dataset" if ds else None))
    }
    return fields, metrics
