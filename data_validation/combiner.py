# Copyright 2020 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Module to combine two validation result sets into a single validation run.

To avoid data precision loss, a BigQuery data type as closely matching the
original data type is used.
"""

import datetime
import decimal
import functools
import json
import logging
from typing import TYPE_CHECKING

import ibis
import ibis.expr.datatypes as dt
import pandas
import pyarrow

from data_validation import clients, consts, util

if TYPE_CHECKING:
    from pandas import DataFrame
    import ibis.expr.types.relations.table as IbisTable
    from data_validation.metadata import RunMetadata, ValidationMetadata


# At around 140 columns we hit RecursionError when unioning Ibis subqueries.
# This constant is a threshold at which we slice up the input Dataframes
# and stitch them back together again after Ibis processing.
COMBINER_COLUMN_SLICE_WIDTH = 120

COMBINER_GET_SUMMARY_EXC_TEXT = (
    "Error while generating summary report of row validation results"
)

_MAX_INT64 = 9223372036854775807
_MIN_INT64 = -9223372036854775808


def _convert_large_ints_to_decimals(df: "DataFrame") -> "DataFrame":
    """Casts out-of-bounds 64-bit python int values to decimal.Decimal objects.

    This prevents PyArrow from failing with `OverflowError: Python int too large to convert to C long`
    during table inference, by converting integers that exceed 64-bit limits (e.g., 20-digit or 38-digit
    integers returned by some database drivers) to decimals inside Pandas DataFrames prior to loading
    them into the in-memory pandas client.
    """
    df_copied = False
    for col in df.columns:
        if df[col].dtype == object:
            converted = False

            def convert_if_large(x):
                nonlocal converted
                if type(x) is int and (x > _MAX_INT64 or x < _MIN_INT64):
                    converted = True
                    return decimal.Decimal(str(x))
                return x

            new_col = df[col].apply(convert_if_large)

            if converted:
                if not df_copied:
                    df = df.copy()
                    df_copied = True
                df[col] = new_col
    return df


def generate_report(
    run_metadata: "RunMetadata",
    source_df: "DataFrame",
    target_df: "DataFrame",
    join_on_fields=(),
    is_value_comparison=False,
    verbose=False,
) -> "DataFrame":
    """Combine results into a report.

    This function is a wrapper around _generate_report_slice(). _generate_report_slice() does the main work, this
    wrapper simply manages the input columns and stitches the results back together.
    This is because validations of > 140(ish) columns trigger a RecursionError when unioning Ibis subqueries.
    In this method we pass in column slices of the incoming Dataframes and combine the results.

    It is a bit of a hack but I cannot find a way to optimize the Ibis processing. It appears to be
    inefficient in that we create a subquery for each validation (column) in _calculate_differences() and
    then union them all. We then do the same on the source/target table expressions to join it all back
    together again. I (nj1973) spent a singificant amount of time trying to understand/optimize the Ibis
    processing but fell back on this simpler (less risky) workaround.

    Returns:
        pandas.DataFrame:
            A pandas DataFrame with the results of the validation in the same
            schema as the report table.
    """
    source_df = _convert_large_ints_to_decimals(source_df)
    target_df = _convert_large_ints_to_decimals(target_df)

    _check_schema_names(source_df, target_df)

    join_on_fields = tuple(join_on_fields)

    validation_columns = run_metadata.validations.keys()
    # slice_thresholds is a list of points at which we should break up the Dataframe by column.
    # e.g. [10, 20, 30] would mean process columns 0-9, 10-19 and 20-the max column.
    # 1. len(...) / COMBINER_COLUMN_SLICE_WIDTH: Divides total columns by the slice width to get the number of slices.
    # 2. int(...) + 1: int()+1 is effectively ceil() which is what we want to get the actual whole number of slices
    # 3. _ * COMBINER_COLUMN_SLICE_WIDTH: Multiplies each number by the slice width to get actual column counts for each slice.
    slice_thresholds = [
        (_ * COMBINER_COLUMN_SLICE_WIDTH)
        for _ in range(int(len(validation_columns) / COMBINER_COLUMN_SLICE_WIDTH) + 1)
    ]

    result_df = None
    # Process the input Dataframes in slices of columns to avoid "RecursionError"s.
    for slice_start in slice_thresholds:
        columns_in_vertical_slice = list(validation_columns)[
            slice_start : slice_start + COMBINER_COLUMN_SLICE_WIDTH
        ]
        # Ensure any join columns are included in the column slice.
        columns_in_vertical_slice.extend(
            set(join_on_fields) - set(columns_in_vertical_slice)
        )
        interim_result_df = _generate_report_slice(
            run_metadata,
            source_df[columns_in_vertical_slice],
            target_df[columns_in_vertical_slice],
            join_on_fields=join_on_fields,
            is_value_comparison=is_value_comparison,
            verbose=verbose,
        )
        if result_df is None:
            result_df = interim_result_df
        else:
            result_df = pandas.concat([result_df, interim_result_df], ignore_index=True)

    # Get the first validation metadata object to fill source and/or target empty table names.
    first = run_metadata.validations[next(iter(run_metadata.validations))]
    if first.validation_type != consts.CUSTOM_QUERY:
        result_df["source_table_name"] = result_df["source_table_name"].fillna(
            first.get_table_name(consts.RESULT_TYPE_SOURCE)
        )
        result_df["target_table_name"] = result_df["target_table_name"].fillna(
            first.get_table_name(consts.RESULT_TYPE_TARGET)
        )

    _get_summary(run_metadata, result_df, source_df, target_df)

    return result_df


def _generate_report_slice(
    run_metadata: "RunMetadata",
    source_df: "DataFrame",
    target_df: "DataFrame",
    join_on_fields=(),
    is_value_comparison=False,
    verbose=False,
) -> "DataFrame":
    """Combine results into a report.

    Args:
        run_metadata: Metadata about the run and validations.
        source_df: Dataframe contains results of source query.
        target_df: Dataframe contains results of target query.
        join_on_fields (Sequence[str]):
            A collection of column names to use to join source and target.
            These are the columns that both the source and target queries
            are grouped by.
        is_value_comparison (boolean): Boolean representing if source and
            target agg values should be compared with 'equals to' rather than
            a 'difference' comparison.

    Returns:
        pandas.DataFrame:
            A pandas DataFrame with the results of the validation in the same
            schema as the report table.
    """
    # the two sides' results are compared in an in-memory DuckDB (ibis 10 removed its pandas
    # backend)
    client = clients.in_memory_duckdb()
    source, target = _keys_alike(
        _table(client, consts.RESULT_TYPE_SOURCE, _with_decimal_text(_narrowed(source_df, target_df))),
        _table(client, consts.RESULT_TYPE_TARGET, _with_decimal_text(_narrowed(target_df, source_df))),
        source_df,
        target_df,
        join_on_fields,
    )

    differences_pivot = _calculate_differences(
        source, target, join_on_fields, run_metadata.validations, is_value_comparison
    )
    differences_df = util.dates_as_dates(client.execute(differences_pivot), differences_pivot)

    source_pivot = _pivot_result(
        source, join_on_fields, run_metadata.validations, consts.RESULT_TYPE_SOURCE
    )
    source_pivot_df = util.dates_as_dates(client.execute(source_pivot), source_pivot)

    target_pivot = _pivot_result(
        target, join_on_fields, run_metadata.validations, consts.RESULT_TYPE_TARGET
    )
    target_pivot_df = util.dates_as_dates(client.execute(target_pivot), target_pivot)

    joined = _join_pivots(
        _as_typed(client, consts.RESULT_TYPE_SOURCE, source_pivot_df, source_pivot, join_on_fields),
        _as_typed(client, consts.RESULT_TYPE_TARGET, target_pivot_df, target_pivot, join_on_fields),
        _as_typed(
            client, consts.RESULT_TYPE_DIFFERENCES, differences_df, differences_pivot, join_on_fields
        ),
        join_on_fields,
    )

    documented, run_metadata = _add_metadata(joined, run_metadata)

    if verbose:
        logging.debug("-- ** Combiner Query ** --")
        logging.debug(documented.compile())

    result_df = util.dates_as_dates(client.execute(documented), documented)
    result_df["validation_status"] = result_df["validation_status"].fillna(
        consts.VALIDATION_STATUS_FAIL
    )
    # DuckDB returns microsecond timestamps; DVT's results have always been nanosecond ones
    for column in result_df.columns:
        if pandas.api.types.is_datetime64_any_dtype(result_df[column]):
            tz = getattr(result_df[column].dtype, "tz", None)
            result_df[column] = result_df[column].astype(
                f"datetime64[ns, {tz}]" if tz else "datetime64[ns]")
    return result_df


# the suffix of a column's text twin (`_with_decimal_text`)
_TEXT = "__dvt_text"


# DuckDB's widest DECIMAL (axis #1190)
_DUCKDB_DIGITS = 38


def _digits(value: decimal.Decimal) -> tuple[int, int]:
    """(whole digits, decimals) of `value` as it is written: 210.00 is (3, 2), 0.05 is (0, 2)."""
    _sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):  # NaN or an infinity
        return 0, 0
    return max(0, len(digits) + exponent), max(0, -exponent)


def _other_whole(other: pandas.DataFrame, column: str) -> int:
    """The most whole digits a value of `column` has on the other side (axis #1254). DuckDB casts
    an integer side to the decimal side's DECIMAL to subtract them, so the decimal side keeps room
    for its digits: 630 doesn't fit a DECIMAL(38, 38). 0 when the other side has no such column."""
    if column not in other.columns:
        return 0
    values = other[column]
    if values.dtype.kind in "iu":
        return max((len(str(abs(int(v)))) for v in values.dropna()), default=0)
    if values.dtype == object:
        decimals = [v for v in values if isinstance(v, decimal.Decimal)]
        return max((_digits(v)[0] for v in decimals), default=0)
    return 0


def _narrowed(df: pandas.DataFrame, other: pandas.DataFrame) -> pandas.DataFrame:
    """`df` with each column of Decimals DuckDB can't hold at their scale rescaled to the fewest
    decimals that keep every value exact, or as a float when even that needs more than 38 digits
    (axis #1190). BigQuery returns a BIGNUMERIC as Arrow's Decimal256 at scale 38, so a whole
    number 210 arrives as 210.000...0 (41 digits), past DuckDB's 38. The whole digits count the
    `other` side's values too, which DuckDB casts to this side's type (`_other_whole`). A column
    DuckDB holds as it is stays as it is."""
    changed = {}
    for c in df.columns:
        if df[c].dtype != object:
            continue
        values = [v for v in df[c] if isinstance(v, decimal.Decimal)]
        if not values:
            continue
        room = _other_whole(other, c)
        whole, scale = (max(n) for n in zip(*(_digits(v) for v in values)))
        if max(whole, room) + scale <= _DUCKDB_DIGITS:
            continue
        # normalize() rounds to its context's precision: 28 digits by default
        wide = decimal.Context(prec=2 * _DUCKDB_DIGITS + 4)
        whole, scale = (max(n) for n in zip(*(_digits(v.normalize(wide)) for v in values)))
        whole = max(whole, room)
        if whole + scale > _DUCKDB_DIGITS:
            # no DECIMAL of DuckDB holds it: a float, as the column check's difference reads
            # every decimal anyway (`_calculate_difference`)
            changed[c] = df[c].map(
                lambda v: float(v) if isinstance(v, decimal.Decimal) else v
            )
            continue
        step, exact = decimal.Decimal(1).scaleb(-scale), decimal.Context(prec=whole + scale)
        changed[c] = df[c].map(
            lambda v: v.quantize(step, context=exact) if isinstance(v, decimal.Decimal) else v
        )
    return df.assign(**changed) if changed else df


def _as_typed(client, name: str, df: pandas.DataFrame, expr: "IbisTable", keys: tuple):
    """`df`, the result of `expr`, as a table whose group columns, `keys`, keep `expr`'s types
    (axis #1283). `_typed` makes a column of only NULLs text, and a frame with no rows has only
    such columns: the differences of two sides that share no group. `_join_pivots` then joins
    that text key with the other side's DECIMAL one, which ibis can't compare."""
    table = _table(client, name, df, overwrite=True)
    types = expr.schema()
    casts = {k: table[k].cast(types[k]) for k in keys if table[k].type() != types[k]}
    return table.mutate(**casts) if casts else table


def _table(client, name: str, df: pandas.DataFrame, overwrite: bool = False):
    """`df` as a DuckDB table, through Arrow when a column of Decimals holds a NULL (axis #1289):
    ibis maps each value of such a column to a Decimal itself, and `Decimal(None)` raises."""
    df = _typed(df)
    if any(_decimal_with_null(df[c]) for c in df.columns):
        df = pyarrow.Table.from_pandas(df, preserve_index=False)
    return client.create_table(name, df, overwrite=overwrite)


def _decimal_with_null(values: pandas.Series) -> bool:
    return (
        values.dtype == object
        and bool(values.isna().any())
        and any(isinstance(v, decimal.Decimal) for v in values)
    )


def _keys_alike(source, target, source_df, target_df, keys: tuple):
    """`source` and `target` with a group column of only NULLs on one side (or of a side with no
    rows) typed as the other side's (axis #1289). `_typed` makes such a column text, and
    `_calculate_differences` joins it with the other side's, which ibis can't do for a DECIMAL.
    Its NULLs stay NULLs whatever their type."""

    def like(table, df, other):
        casts = {
            k: table[k].cast(other[k].type())
            for k in keys
            if df[k].isna().all() and table[k].type() != other[k].type()
        }
        return table.mutate(**casts) if casts else table

    return like(source, source_df, target), like(target, target_df, source)


def _with_decimal_text(df: pandas.DataFrame) -> pandas.DataFrame:
    """`df` with a text twin of each column holding Decimals: their text as DVT's pandas engine
    wrote it, each value's own (`str`), where DuckDB writes a column's at one scale ("0.5" in a
    DECIMAL(2,2) column is ".50")."""
    twins = {
        f"{c}{_TEXT}": df[c].map(str, na_action="ignore")
        for c in df.columns
        if df[c].dtype == object
        and df[c].map(lambda v: isinstance(v, decimal.Decimal)).any()
    }
    return df.assign(**{k: v.astype("string") for k, v in twins.items()}) if twins else df


def _text(table, field):
    """`field`'s text: its twin's when it has one, else DuckDB's."""
    twin = f"{field}{_TEXT}"
    return table[twin] if twin in table.columns else table[field].cast("string")


def _typed(df: pandas.DataFrame) -> pandas.DataFrame:
    """`df` with each column of only NULLs as text: DuckDB creates no column of NULL type, and
    such a column (an absent value on every row) compares as NULL whatever its type."""
    nulls = [c for c in df.columns if df[c].dtype == object and df[c].isna().all()]
    return df.astype({c: "string" for c in nulls}) if nulls else df


def _calculate_difference(
    field_differences: "IbisTable",
    datatype: dt.DataType,
    target_type: dt.DataType,
    validation: "ValidationMetadata",
    is_value_comparison: bool,
):
    pct_threshold = ibis.literal(validation.threshold)
    if datatype.is_timestamp() or datatype.is_date():
        source_value = (
            field_differences["differences_source_value"].epoch_seconds().cast("int64")
        )
        target_value = (
            field_differences["differences_target_value"].epoch_seconds().cast("int64")
        )
    elif datatype.is_boolean() or (target_type and target_type.is_boolean()):
        source_value = field_differences["differences_source_value"].cast("boolean")
        target_value = field_differences["differences_target_value"].cast("boolean")
    elif datatype.is_decimal() or datatype.is_float64():
        source_value = (
            field_differences["differences_source_value"]
            .cast("float32")
            .round(4)
        )
        target_value = (
            field_differences["differences_target_value"]
            .cast("float32")
            .round(4)
        )
    else:
        source_value = field_differences["differences_source_value"]
        target_value = field_differences["differences_target_value"]

    # Does not calculate difference between agg values for row hash due to int64 overflow
    if (
        is_value_comparison
        or datatype.is_string()
        or isinstance(target_value, ibis.expr.types.generic.NullColumn)
        or isinstance(source_value, ibis.expr.types.generic.NullColumn)
    ):
        # String data types i.e "None" can be returned for NULL timestamp/datetime aggs
        if is_value_comparison:
            difference = pct_difference = ibis.null()
        else:
            difference = pct_difference = ibis.null().cast("float64")
        validation_status = ibis.cases(
            (target_value.isnull() & source_value.isnull(), consts.VALIDATION_STATUS_SUCCESS),
            (target_value == source_value, consts.VALIDATION_STATUS_SUCCESS),
            else_=consts.VALIDATION_STATUS_FAIL,
        )
    else:
        difference = (target_value - source_value).cast("float64")

        pct_difference_nonzero = (
            ibis.literal(100.0)
            * difference.cast("float32")
            / source_value.cases(
                (ibis.literal(0), target_value), else_=source_value
            ).cast("float64")
        ).cast("float64")

        # Considers case that source and target agg values can both be 0
        pct_difference = ibis.cases(
            (difference == ibis.literal(0), ibis.literal(0).cast("float64")),
            else_=pct_difference_nonzero,
        )

        th_diff = (pct_difference.abs() - pct_threshold).cast("float64")
        validation_status = ibis.cases(
            (source_value.isnull() & target_value.isnull(), consts.VALIDATION_STATUS_SUCCESS),
            # one side NULL: the old pandas engine's NaN arithmetic gave NaN, a failure; SQL's
            # NULL arithmetic gives NULL, which must fail too
            (th_diff.isnull() | th_diff.isnan() | (th_diff > 0.0), consts.VALIDATION_STATUS_FAIL),
            else_=consts.VALIDATION_STATUS_SUCCESS,
        )
    return (
        difference.name(consts.VALIDATION_DIFFERENCE),
        pct_difference.name(consts.VALIDATION_PCT_DIFFERENCE),
        pct_threshold.name(consts.VALIDATION_PCT_THRESHOLD),
        validation_status.name(consts.VALIDATION_STATUS),
    )


def _calculate_differences(
    source: "IbisTable",
    target: "IbisTable",
    join_on_fields: tuple,
    validations: "dict[ValidationMetadata]",
    is_value_comparison: bool,
):
    """Calculate differences between source and target fields.

    This function is separate from the "pivot" logic because we want to
    calculate the differences with the original data type before casting to a
    floating point value. The pivot casts all values to string, so the
    difference calculation would fail if done after that step.
    """
    schema = source.schema()
    target_schema = target.schema()

    if join_on_fields:
        # Use an inner join because a row must be present in source and target
        # for the difference to be well defined.
        differences_joined = source.join(
            target, _same_keys(source, target, join_on_fields), how="inner"
        )
    else:
        # When no join_on_fields are present, we expect only one row per table.
        # This is validated in generate_report before this function is called.
        differences_joined = source.cross_join(target)
    differences_pivots = []
    for field, field_type in schema.items():
        if field not in validations:
            continue
        target_type = target_schema.get(field, None)
        validation = validations[field]
        field_differences = differences_joined.select(
            [
                source[field].name("differences_source_value"),
                target[field].name("differences_target_value"),
            ]
            + [source[join_field] for join_field in join_on_fields]
        )
        differences_pivots.append(
            field_differences[
                (ibis.literal(field).name(consts.VALIDATION_NAME),)
                + join_on_fields
                + _calculate_difference(
                    field_differences,
                    field_type,
                    target_type,
                    validation,
                    is_value_comparison,
                )
            ]
        )
    return _union_all(differences_pivots)


def _check_schema_names(source_df, target_df):
    """Check that the two input Dataframes have matching column names."""
    source_names = tuple(source_df.columns)
    target_names = tuple(target_df.columns)

    if source_names != target_names:
        raise ValueError(
            "Expected source and target to have same schema, got "
            f"{consts.RESULT_TYPE_SOURCE}: {source_names}; {consts.RESULT_TYPE_TARGET}: {target_names}"
        )


def _pivot_result(
    result: "IbisTable",
    join_on_fields: tuple,
    validations: "dict[ValidationMetadata]",
    result_type: str,
):
    all_fields = frozenset(result.schema().names)
    validation_fields = (
        all_fields - frozenset(join_on_fields)
        if "hash__all" not in join_on_fields
        else all_fields
    )
    pivots = []
    for field in validation_fields:
        if field not in validations:
            continue
        else:
            validation = validations[field]
            if validation.primary_keys:
                primary_keys = (
                    ibis.literal("{")
                    + ibis.literal(", ").join(validation.primary_keys)
                    + ibis.literal("}")
                ).name(consts.CONFIG_PRIMARY_KEYS)
            else:
                primary_keys = (
                    ibis.literal(None).cast("string").name(consts.CONFIG_PRIMARY_KEYS)
                )

            pivots.append(
                result.select(
                    (
                        ibis.literal(field).name(consts.VALIDATION_NAME),
                        ibis.literal(validation.validation_type).name(
                            consts.VALIDATION_TYPE
                        ),
                        ibis.literal(validation.aggregation_type).name(
                            consts.AGGREGATION_TYPE
                        ),
                        ibis.literal(validation.get_table_name(result_type)).name(
                            consts.COMBINER_TABLE_NAME
                        ),
                        # Cast to string to ensure types match, even when column
                        # name is NULL (such as for count aggregations).
                        ibis.literal(validation.get_column_name(result_type))
                        .cast("string")
                        .name(consts.COMBINER_COLUMN_NAME),
                        primary_keys,
                        ibis.literal(validation.num_random_rows).name(
                            consts.NUM_RANDOM_ROWS
                        ),
                        _agg_text(result, field).name(consts.COMBINER_AGG_VALUE),
                    )
                    + join_on_fields
                    + tuple(_twins(result, join_on_fields))
                )
            )
    return _union_all(pivots)


def _agg_text(table, field):
    """A result value as the text the report shows. A float NULL is "nan": the results came in as
    pandas frames, whose float columns hold a NULL as NaN, which DVT has always written "nan"."""
    text = _text(table, field)
    return text.fill_null("nan") if table[field].type().is_floating() else text


def _twins(table, fields) -> list:
    """The text twins of `fields` that `table` has."""
    return [f"{f}{_TEXT}" for f in fields if f"{f}{_TEXT}" in table.columns]


def _union_all(tables: list):
    """UNION ALL of `tables`, as a balanced tree: one validation per column, and a chain of
    hundreds of unions exceeds Python's recursion limit when ibis compiles it."""
    while len(tables) > 1:
        tables = [
            tables[i].union(tables[i + 1]) if i + 1 < len(tables) else tables[i]
            for i in range(0, len(tables), 2)
        ]
    return tables[0]


def _as_json(expr):
    """Make field value into valid string.

    https://stackoverflow.com/a/3020108/101923
    """
    return (
        expr.cast("string")
        .fillna("null")
        # literal replacements: a regex replacement's escapes differ between engines
        .replace("\\", "\\\\")
        .replace('"', '\\"')
    )


def _same_keys(left, right, keys) -> list:
    """Join predicates on `keys` that match NULL to NULL, as pandas merges (DVT's old engine):
    a group whose key is NULL on both sides is one group."""
    return [left[key].identical_to(right[key]) for key in keys]


def _join_pivots(
    source: "IbisTable",
    target: "IbisTable",
    differences: "IbisTable",
    join_on_fields: tuple,
):
    join_keys = (consts.VALIDATION_NAME,) + join_on_fields
    source_difference = source.join(
        differences, _same_keys(source, differences, join_keys), how="outer"
    ).select(
        [source[field] for field in join_keys]
        + [source[twin] for twin in _twins(source, join_on_fields)]
        + [
            source[consts.VALIDATION_TYPE],
            source[consts.AGGREGATION_TYPE],
            source[consts.COMBINER_TABLE_NAME],
            source[consts.COMBINER_COLUMN_NAME],
            source[consts.CONFIG_PRIMARY_KEYS],
            source[consts.NUM_RANDOM_ROWS],
            source[consts.COMBINER_AGG_VALUE],
            differences[consts.VALIDATION_DIFFERENCE],
            differences[consts.VALIDATION_PCT_DIFFERENCE],
            differences[consts.VALIDATION_PCT_THRESHOLD],
            differences[consts.VALIDATION_STATUS],
        ]
    )
    joined = source_difference.join(
        target, _same_keys(source_difference, target, join_keys), how="outer"
    )

    def key(field):
        # an outer join's key is the text of whichever side has the row, as pandas merges
        return _text(source_difference, field).coalesce(_text(target, field))

    if join_on_fields:
        join_values = []
        for field in join_on_fields:
            join_values.append(
                ibis.literal(json.dumps(field))
                + ibis.literal(': "')
                + _as_json(key(field))
                + ibis.literal('"')
            )

        group_by_columns = (
            ibis.literal("{") + ibis.literal(", ").join(join_values) + ibis.literal("}")
        ).name(consts.GROUP_BY_COLUMNS)
    else:
        group_by_columns = (
            ibis.literal(None).cast("string").name(consts.GROUP_BY_COLUMNS)
        )

    joined = joined.select(
        key(consts.VALIDATION_NAME).name(consts.VALIDATION_NAME),
        source_difference[consts.VALIDATION_TYPE]
        .fillna(target[consts.VALIDATION_TYPE])
        .name(consts.VALIDATION_TYPE),
        source_difference[consts.AGGREGATION_TYPE]
        .fillna(target[consts.AGGREGATION_TYPE])
        .name(consts.AGGREGATION_TYPE),
        source_difference[consts.COMBINER_TABLE_NAME].name(consts.SOURCE_TABLE_NAME),
        source_difference[consts.COMBINER_COLUMN_NAME].name(consts.SOURCE_COLUMN_NAME),
        source_difference[consts.COMBINER_AGG_VALUE].name(consts.SOURCE_AGG_VALUE),
        target[consts.COMBINER_TABLE_NAME].name(consts.TARGET_TABLE_NAME),
        target[consts.COMBINER_COLUMN_NAME].name(consts.TARGET_COLUMN_NAME),
        target[consts.COMBINER_AGG_VALUE].name(consts.TARGET_AGG_VALUE),
        group_by_columns,
        source_difference[consts.CONFIG_PRIMARY_KEYS],
        source_difference[consts.NUM_RANDOM_ROWS],
        source_difference[consts.VALIDATION_DIFFERENCE],
        source_difference[consts.VALIDATION_PCT_DIFFERENCE],
        source_difference[consts.VALIDATION_PCT_THRESHOLD],
        source_difference[consts.VALIDATION_STATUS],
    )
    return joined


def _add_metadata(joined: "IbisTable", run_metadata: "RunMetadata"):
    # TODO: Add source and target queries to metadata
    run_metadata.end_time = datetime.datetime.now(datetime.timezone.utc)

    joined = joined[
        joined,
        ibis.literal(run_metadata.run_id).name(consts.CONFIG_RUN_ID),
        ibis.literal(run_metadata.labels).name(consts.CONFIG_LABELS),
        ibis.literal(run_metadata.start_time).name(consts.CONFIG_START_TIME),
        ibis.literal(run_metadata.end_time).name(consts.CONFIG_END_TIME),
    ]

    return (joined, run_metadata)


def _log_row_validation_summary(
    run_metadata: "RunMetadata",
    result_df: "DataFrame",
    source_df: "DataFrame",
    target_df: "DataFrame",
):
    """Logs a summary report/stats of row validation results."""
    success_condition = (
        result_df[consts.VALIDATION_STATUS] == consts.VALIDATION_STATUS_SUCCESS
    )
    fail_condition = ~success_condition

    source_not_in_target = (
        result_df[consts.SOURCE_AGG_VALUE].notnull()
        & result_df[consts.TARGET_AGG_VALUE].isnull()
    )
    target_not_in_source = (
        result_df[consts.SOURCE_AGG_VALUE].isnull()
        & result_df[consts.TARGET_AGG_VALUE].notnull()
    )
    present_in_both_tables = (
        result_df[consts.SOURCE_AGG_VALUE].notnull()
        & result_df[consts.TARGET_AGG_VALUE].notnull()
    )

    logging.info(
        json.dumps(
            {
                consts.CONFIG_RUN_ID: run_metadata.run_id,
                consts.CONFIG_START_TIME: run_metadata.start_time.isoformat(),
                consts.CONFIG_END_TIME: run_metadata.end_time.isoformat(),
                consts.TOTAL_SOURCE_ROWS: int(source_df.shape[0]),
                consts.TOTAL_TARGET_ROWS: int(target_df.shape[0]),
                consts.TOTAL_ROWS_VALIDATED: int(result_df.shape[0]),
                consts.TOTAL_ROWS_SUCCESS: int(success_condition.sum()),
                consts.TOTAL_ROWS_FAIL: int(fail_condition.sum()),
                consts.FAILED_SOURCE_NOT_IN_TARGET: int(
                    (fail_condition & source_not_in_target).sum()
                ),
                consts.FAILED_TARGET_NOT_IN_SOURCE: int(
                    (fail_condition & target_not_in_source).sum()
                ),
                consts.FAILED_PRESENT_IN_BOTH_TABLES: int(
                    (fail_condition & present_in_both_tables).sum()
                ),
            }
        )
    )


def _log_validation_summary(
    run_metadata: "RunMetadata",
    result_df: "DataFrame",
):
    """Logs a summary report/stats of validation results."""
    success_condition = (
        result_df[consts.VALIDATION_STATUS] == consts.VALIDATION_STATUS_SUCCESS
    )
    fail_condition = ~success_condition

    logging.info(
        json.dumps(
            {
                consts.CONFIG_RUN_ID: run_metadata.run_id,
                consts.CONFIG_START_TIME: run_metadata.start_time.isoformat(),
                consts.CONFIG_END_TIME: run_metadata.end_time.isoformat(),
                consts.TOTAL_VALIDATIONS: int(result_df.shape[0]),
                consts.TOTAL_VALIDATIONS_SUCCESS: int(success_condition.sum()),
                consts.TOTAL_VALIDATIONS_FAIL: int(fail_condition.sum()),
            }
        )
    )


def _get_summary(
    run_metadata: "RunMetadata",
    result_df: "DataFrame",
    source_df: "DataFrame",
    target_df: "DataFrame",
):
    """Logs a summary report/stats of validation results."""
    try:
        if result_df.empty:
            return

        if (result_df.loc[0, consts.VALIDATION_TYPE] == consts.ROW_VALIDATION) or (
            # Check for custom-query row validation which always should have primary keys (not null)
            result_df.loc[0, consts.VALIDATION_TYPE] == consts.CUSTOM_QUERY
            and result_df.loc[0, consts.CONFIG_PRIMARY_KEYS]
        ):
            _log_row_validation_summary(run_metadata, result_df, source_df, target_df)
        else:
            # If we don't output the specific row validation INFO line, output a generic summary.
            _log_validation_summary(run_metadata, result_df)
    except Exception as e:
        logging.warning(
            f"{COMBINER_GET_SUMMARY_EXC_TEXT}: {e}",
            exc_info=True,
        )
