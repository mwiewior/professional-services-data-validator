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
import datetime
import decimal
import json
import logging

import numpy
import pandas
import pandas.testing
import pyarrow
import pytest

from freezegun import freeze_time
from data_validation import metadata, consts

# Ensure Pandas is patched as it would be in a true DVT execution.
import third_party.ibis.ibis_addon.operations  # noqa: F401

_NAN = float("nan")


def _assert_frame_equal(report, expected):
    with pandas.option_context("future.no_silent_downcasting", True):
        report_filled = report.fillna(value=_NAN)
        expected_filled = expected.fillna(value=_NAN)
    pandas.testing.assert_frame_equal(report_filled, expected_filled)


EXAMPLE_RUN_METADATA = metadata.RunMetadata(
    validations={
        "count": metadata.ValidationMetadata(
            source_table_name="test_source",
            source_table_schema="bq-public.source_dataset",
            source_column_name="timecol",
            target_table_name="test_target",
            target_table_schema="bq-public.target_dataset",
            target_column_name="timecol",
            validation_type="Column",
            aggregation_type="count",
            primary_keys=[],
            num_random_rows=None,
            threshold=0.0,
        ),
    },
    start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
    end_time=datetime.datetime(1998, 9, 4, 7, 31, 42),
    labels=[],
    run_id="test-run",
)


@pytest.fixture
def module_under_test():
    from data_validation import combiner

    return combiner


def pandas_df(cols: int, rows: int):
    data = {"count": [1]}
    for i in range(cols):
        col_name = f"count__col{i + 1}"
        data[col_name] = range(rows)
    return pandas.DataFrame(data)


def test_generate_report_with_different_columns(module_under_test):
    source = pandas.DataFrame({"count": [1], "sum": [3]})
    target = pandas.DataFrame({"count": [2]})
    with pytest.raises(
        ValueError, match="Expected source and target to have same schema"
    ):
        module_under_test.generate_report(
            # Schema validation occurs before run_metadata is needed.
            None,
            source,
            target,
        )


def test_generate_report_with_too_many_rows(module_under_test):
    source = pandas.DataFrame({"count": [1, 1]})
    target = pandas.DataFrame({"count": [2, 2]})
    report = module_under_test.generate_report(
        # Validation occurs before run_metadata is needed.
        EXAMPLE_RUN_METADATA,
        source,
        target,
    )

    # TODO: how do we want to handle this going forward?
    assert len(report) == 16


@freeze_time("1998-09-04 07:31:42")
@pytest.mark.parametrize(
    ("input_df"),
    [
        pandas_df(100, 1),
        pandas_df(250, 1),
        pandas_df(500, 1),
    ],
)
def test_generate_report_with_many_columns(module_under_test, input_df):
    """Test that combiner works for tables with many validations (no RecursionError)."""
    validations = {
        _: metadata.ValidationMetadata(
            source_table_name="test_source",
            source_table_schema="source_dataset",
            source_column_name=None if _ == "count" else _,
            target_table_name="test_target",
            target_table_schema="target_dataset",
            target_column_name=None if _ == "count" else _,
            validation_type="Column",
            aggregation_type="count",
            primary_keys=[],
            num_random_rows=None,
            threshold=0.0,
        )
        for _ in input_df.columns
    }
    run_metadata = metadata.RunMetadata(
        validations=validations,
        start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
        end_time=None,
        labels=[],
        run_id="test-run",
    )

    report = module_under_test.generate_report(
        run_metadata,
        input_df,  # mock for source_df
        input_df,  # mock for target_df
    )
    # There are no filters so the resulting Dataframe should have one row per validation.
    assert len(report) == len(validations)


@freeze_time("1998-09-04 07:31:42")
@pytest.mark.parametrize(
    ("source_df", "target_df", "run_metadata", "expected"),
    (
        (
            pandas.DataFrame({"count": [1]}),
            pandas.DataFrame({"count": [2]}),
            metadata.RunMetadata(
                validations={
                    "count": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name=None,
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name=None,
                        validation_type="Column",
                        aggregation_type="count",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=0.0,
                    ),
                },
                start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
                end_time=None,
                labels=[],
                run_id="test-run",
            ),
            pandas.DataFrame(
                {
                    consts.CONFIG_RUN_ID: ["test-run"],
                    consts.CONFIG_START_TIME: [datetime.datetime(1998, 9, 4, 7, 30, 1)],
                    consts.CONFIG_END_TIME: [
                        datetime.datetime(
                            1998, 9, 4, 7, 31, 42, tzinfo=datetime.timezone.utc
                        )
                    ],
                    consts.SOURCE_TABLE_NAME: ["bq-public.source_dataset.test_source"],
                    consts.SOURCE_COLUMN_NAME: [None],
                    consts.TARGET_TABLE_NAME: ["bq-public.target_dataset.test_target"],
                    consts.TARGET_COLUMN_NAME: [None],
                    consts.VALIDATION_TYPE: ["Column"],
                    consts.AGGREGATION_TYPE: ["count"],
                    consts.VALIDATION_NAME: ["count"],
                    consts.SOURCE_AGG_VALUE: ["1"],
                    consts.TARGET_AGG_VALUE: ["2"],
                    consts.GROUP_BY_COLUMNS: [None],
                    consts.CONFIG_PRIMARY_KEYS: [None],
                    consts.NUM_RANDOM_ROWS: [None],
                    consts.VALIDATION_DIFFERENCE: [1.0],
                    consts.VALIDATION_PCT_DIFFERENCE: [100.0],
                    consts.VALIDATION_PCT_THRESHOLD: [0.0],
                    consts.VALIDATION_STATUS: [consts.VALIDATION_STATUS_FAIL],
                    consts.CONFIG_LABELS: [[]],
                }
            ),
        ),
        (
            pandas.DataFrame(
                {"timecol__max": [pandas.Timestamp("2020-07-01T16:00:00Z")]}
            ),
            pandas.DataFrame(
                {"timecol__max": [pandas.Timestamp("2020-07-01T16:00:00Z")]}
            ),
            metadata.RunMetadata(
                validations={
                    "timecol__max": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name="timecol",
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name="timecol",
                        validation_type="Column",
                        aggregation_type="max",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=0.0,
                    ),
                },
                start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
                end_time=None,
                labels=[],
                run_id="test-run",
            ),
            pandas.DataFrame(
                {
                    consts.CONFIG_RUN_ID: ["test-run"],
                    consts.CONFIG_START_TIME: [datetime.datetime(1998, 9, 4, 7, 30, 1)],
                    consts.CONFIG_END_TIME: [
                        datetime.datetime(
                            1998, 9, 4, 7, 31, 42, tzinfo=datetime.timezone.utc
                        )
                    ],
                    consts.SOURCE_TABLE_NAME: ["bq-public.source_dataset.test_source"],
                    consts.SOURCE_COLUMN_NAME: ["timecol"],
                    consts.TARGET_TABLE_NAME: ["bq-public.target_dataset.test_target"],
                    consts.TARGET_COLUMN_NAME: ["timecol"],
                    consts.VALIDATION_TYPE: ["Column"],
                    consts.AGGREGATION_TYPE: ["max"],
                    consts.VALIDATION_NAME: ["timecol__max"],
                    consts.SOURCE_AGG_VALUE: ["2020-07-01 16:00:00+00:00"],
                    consts.TARGET_AGG_VALUE: ["2020-07-01 16:00:00+00:00"],
                    consts.GROUP_BY_COLUMNS: [None],
                    consts.CONFIG_PRIMARY_KEYS: [None],
                    consts.NUM_RANDOM_ROWS: [None],
                    consts.VALIDATION_DIFFERENCE: [0.0],
                    consts.VALIDATION_PCT_DIFFERENCE: [0.0],
                    consts.VALIDATION_PCT_THRESHOLD: [0.0],
                    consts.VALIDATION_STATUS: [consts.VALIDATION_STATUS_SUCCESS],
                    consts.CONFIG_LABELS: [[]],
                }
            ),
        ),
        (
            pandas.DataFrame(
                {
                    "timecol__max": [
                        pandas.Timestamp(1600000000, unit="s", tz=datetime.timezone.utc)
                    ]
                }
            ),
            pandas.DataFrame(
                {
                    "timecol__max": [
                        pandas.Timestamp(2000000000, unit="s", tz=datetime.timezone.utc)
                    ]
                }
            ),
            metadata.RunMetadata(
                validations={
                    "timecol__max": metadata.ValidationMetadata(
                        source_column_name="timecol",
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        target_column_name="timecol",
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        validation_type="Column",
                        aggregation_type="max",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=0.0,
                    ),
                },
                start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
                end_time=None,
                labels=[],
                run_id="test-run",
            ),
            pandas.DataFrame(
                {
                    consts.CONFIG_RUN_ID: ["test-run"],
                    consts.CONFIG_START_TIME: [datetime.datetime(1998, 9, 4, 7, 30, 1)],
                    consts.CONFIG_END_TIME: [
                        datetime.datetime(
                            1998, 9, 4, 7, 31, 42, tzinfo=datetime.timezone.utc
                        )
                    ],
                    consts.SOURCE_TABLE_NAME: ["bq-public.source_dataset.test_source"],
                    consts.SOURCE_COLUMN_NAME: ["timecol"],
                    consts.TARGET_TABLE_NAME: ["bq-public.target_dataset.test_target"],
                    consts.TARGET_COLUMN_NAME: ["timecol"],
                    consts.VALIDATION_TYPE: ["Column"],
                    consts.AGGREGATION_TYPE: ["max"],
                    consts.VALIDATION_NAME: ["timecol__max"],
                    consts.SOURCE_AGG_VALUE: ["2020-09-13 12:26:40+00:00"],
                    consts.TARGET_AGG_VALUE: ["2033-05-18 03:33:20+00:00"],
                    consts.GROUP_BY_COLUMNS: [None],
                    consts.CONFIG_PRIMARY_KEYS: [None],
                    consts.NUM_RANDOM_ROWS: [None],
                    consts.VALIDATION_DIFFERENCE: [400000000.0],
                    consts.VALIDATION_PCT_DIFFERENCE: [25.0],
                    consts.VALIDATION_PCT_THRESHOLD: [0.0],
                    consts.VALIDATION_STATUS: [consts.VALIDATION_STATUS_FAIL],
                    consts.CONFIG_LABELS: [[]],
                }
            ),
        ),
        (
            pandas.DataFrame({"count": [8], "sum__ttteeesssttt": [-1]}),
            pandas.DataFrame({"count": [9], "sum__ttteeesssttt": [1]}),
            metadata.RunMetadata(
                validations={
                    "count": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name=None,
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name=None,
                        validation_type="Column",
                        aggregation_type="count",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=30.0,
                    ),
                    "sum__ttteeesssttt": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name="test_col",
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name="ttteeesssttt_col",
                        validation_type="Column",
                        aggregation_type="sum",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=0.0,
                    ),
                },
                start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
                end_time=None,
                labels=[],
                run_id="test-run",
            ),
            pandas.DataFrame(
                {
                    consts.CONFIG_RUN_ID: ["test-run"] * 2,
                    consts.CONFIG_START_TIME: [datetime.datetime(1998, 9, 4, 7, 30, 1)]
                    * 2,
                    consts.CONFIG_END_TIME: [
                        datetime.datetime(
                            1998, 9, 4, 7, 31, 42, tzinfo=datetime.timezone.utc
                        )
                    ]
                    * 2,
                    consts.SOURCE_TABLE_NAME: [
                        "bq-public.source_dataset.test_source",
                        "bq-public.source_dataset.test_source",
                    ],
                    consts.SOURCE_COLUMN_NAME: [None, "test_col"],
                    consts.TARGET_TABLE_NAME: [
                        "bq-public.target_dataset.test_target",
                        "bq-public.target_dataset.test_target",
                    ],
                    consts.TARGET_COLUMN_NAME: [None, "ttteeesssttt_col"],
                    consts.VALIDATION_TYPE: ["Column", "Column"],
                    consts.AGGREGATION_TYPE: ["count", "sum"],
                    consts.VALIDATION_NAME: ["count", "sum__ttteeesssttt"],
                    consts.SOURCE_AGG_VALUE: ["8", "-1"],
                    consts.TARGET_AGG_VALUE: ["9", "1"],
                    consts.GROUP_BY_COLUMNS: [None, None],
                    consts.CONFIG_PRIMARY_KEYS: [None, None],
                    consts.NUM_RANDOM_ROWS: [None, None],
                    consts.VALIDATION_DIFFERENCE: [1.0, 2.0],
                    consts.VALIDATION_PCT_DIFFERENCE: [12.5, -200.0],
                    consts.VALIDATION_PCT_THRESHOLD: [30.0, 0.0],
                    consts.VALIDATION_STATUS: [
                        consts.VALIDATION_STATUS_SUCCESS,
                        consts.VALIDATION_STATUS_FAIL,
                    ],
                    consts.CONFIG_LABELS: [[]] * 2,
                }
            ),
        ),
    ),
)
def test_generate_report_without_group_by(
    module_under_test, source_df, target_df, run_metadata, expected
):
    report = module_under_test.generate_report(
        run_metadata,
        source_df,
        target_df,
    )
    # Sort columns by name to order in the comparison.
    # https://stackoverflow.com/a/11067072/101923
    # Sort rows by name to order in the comparison.
    report = (
        report.sort_values(consts.VALIDATION_NAME)
        .reset_index(drop=True)
        .reindex(sorted(report.columns), axis=1)
    )
    expected = (
        expected.sort_values(consts.VALIDATION_NAME)
        .reset_index(drop=True)
        .reindex(sorted(expected.columns), axis=1)
    )
    _assert_frame_equal(report, expected)


@freeze_time("1998-09-04 07:31:42")
@pytest.mark.parametrize(
    ("source_df", "target_df", "join_on_fields", "run_metadata", "expected"),
    (
        (
            pandas.DataFrame(
                {
                    "count": [2, 4, 8, 16],
                    "grp_a": ["a", "a", "b", "b"],
                    "grp_i": [0, 1, 0, 1],
                }
            ),
            pandas.DataFrame(
                {
                    "count": [1, 3, 7, 17],
                    "grp_a": ["a", "a", "b", "b"],
                    "grp_i": [0, 1, 0, 1],
                }
            ),
            ("grp_a", "grp_i"),
            metadata.RunMetadata(
                validations={
                    "count": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name=None,
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name=None,
                        validation_type="Column",
                        aggregation_type="count",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=7.0,
                    ),
                },
                start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
                end_time=None,
                labels=[],
                run_id="grouped-test",
            ),
            pandas.DataFrame(
                {
                    consts.CONFIG_RUN_ID: ["grouped-test"] * 4,
                    consts.CONFIG_START_TIME: [datetime.datetime(1998, 9, 4, 7, 30, 1)]
                    * 4,
                    consts.CONFIG_END_TIME: [
                        datetime.datetime(
                            1998, 9, 4, 7, 31, 42, tzinfo=datetime.timezone.utc
                        )
                    ]
                    * 4,
                    consts.SOURCE_TABLE_NAME: ["bq-public.source_dataset.test_source"]
                    * 4,
                    consts.SOURCE_COLUMN_NAME: [None] * 4,
                    consts.TARGET_TABLE_NAME: ["bq-public.target_dataset.test_target"]
                    * 4,
                    consts.TARGET_COLUMN_NAME: [None] * 4,
                    consts.VALIDATION_TYPE: ["Column"] * 4,
                    consts.AGGREGATION_TYPE: ["count"] * 4,
                    consts.VALIDATION_NAME: ["count"] * 4,
                    consts.SOURCE_AGG_VALUE: ["2", "4", "8", "16"],
                    consts.TARGET_AGG_VALUE: ["1", "3", "7", "17"],
                    consts.GROUP_BY_COLUMNS: [
                        '{"grp_a": "a", "grp_i": "0"}',
                        '{"grp_a": "a", "grp_i": "1"}',
                        '{"grp_a": "b", "grp_i": "0"}',
                        '{"grp_a": "b", "grp_i": "1"}',
                    ],
                    consts.CONFIG_PRIMARY_KEYS: [None] * 4,
                    consts.NUM_RANDOM_ROWS: [None] * 4,
                    consts.VALIDATION_DIFFERENCE: [-1.0, -1.0, -1.0, 1.0],
                    consts.VALIDATION_PCT_DIFFERENCE: [-50.0, -25.0, -12.5, 6.25],
                    consts.VALIDATION_PCT_THRESHOLD: [7.0, 7.0, 7.0, 7.0],
                    consts.VALIDATION_STATUS: [
                        consts.VALIDATION_STATUS_FAIL,
                        consts.VALIDATION_STATUS_FAIL,
                        consts.VALIDATION_STATUS_FAIL,
                        consts.VALIDATION_STATUS_SUCCESS,
                    ],
                    consts.CONFIG_LABELS: [[]] * 4,
                }
            ),
        ),
        (
            pandas.DataFrame({"count": [1, 2], "grp": ['"', "\\"]}),
            pandas.DataFrame({"count": [3, 4], "grp": ['"', "\\"]}),
            ("grp",),
            metadata.RunMetadata(
                validations={
                    "count": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name=None,
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name=None,
                        validation_type="Column",
                        aggregation_type="count",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=100.0,
                    ),
                },
                start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
                end_time=None,
                labels=[],
                run_id="grouped-test",
            ),
            pandas.DataFrame(
                {
                    consts.CONFIG_RUN_ID: ["grouped-test"] * 2,
                    consts.CONFIG_START_TIME: [datetime.datetime(1998, 9, 4, 7, 30, 1)]
                    * 2,
                    consts.CONFIG_END_TIME: [
                        datetime.datetime(
                            1998, 9, 4, 7, 31, 42, tzinfo=datetime.timezone.utc
                        )
                    ]
                    * 2,
                    consts.SOURCE_TABLE_NAME: ["bq-public.source_dataset.test_source"]
                    * 2,
                    consts.SOURCE_COLUMN_NAME: [None] * 2,
                    consts.TARGET_TABLE_NAME: ["bq-public.target_dataset.test_target"]
                    * 2,
                    consts.TARGET_COLUMN_NAME: [None] * 2,
                    consts.VALIDATION_TYPE: ["Column"] * 2,
                    consts.AGGREGATION_TYPE: ["count"] * 2,
                    consts.VALIDATION_NAME: ["count"] * 2,
                    consts.SOURCE_AGG_VALUE: ["1", "2"],
                    consts.TARGET_AGG_VALUE: ["3", "4"],
                    consts.GROUP_BY_COLUMNS: ['{"grp": "\\""}', '{"grp": "\\\\"}'],
                    consts.CONFIG_PRIMARY_KEYS: [None] * 2,
                    consts.NUM_RANDOM_ROWS: [None] * 2,
                    consts.VALIDATION_DIFFERENCE: [2.0, 2.0],
                    consts.VALIDATION_PCT_DIFFERENCE: [200.0, 100.0],
                    consts.VALIDATION_PCT_THRESHOLD: [100.0, 100.0],
                    consts.VALIDATION_STATUS: [
                        consts.VALIDATION_STATUS_FAIL,
                        consts.VALIDATION_STATUS_SUCCESS,
                    ],
                    consts.CONFIG_LABELS: [[]] * 2,
                }
            ),
        ),
        (
            pandas.DataFrame(
                {
                    "count": [2, 4, 6, 8],
                    "grp_a": ["a", "a", "c", "c"],
                    "grp_i": [0, 1, 0, 1],
                }
            ),
            pandas.DataFrame(
                {
                    "count": [1, 3, 5, 7],
                    "grp_a": ["a", "a", "b", "b"],
                    "grp_i": [0, 1, 0, 1],
                }
            ),
            ("grp_a", "grp_i"),
            metadata.RunMetadata(
                validations={
                    "count": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name=None,
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name=None,
                        validation_type="Column",
                        aggregation_type="count",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=25.0,
                    ),
                },
                start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
                end_time=None,
                labels=[],
                run_id="grouped-test",
            ),
            pandas.DataFrame(
                {
                    consts.CONFIG_RUN_ID: ["grouped-test"] * 6,
                    consts.CONFIG_START_TIME: [datetime.datetime(1998, 9, 4, 7, 30, 1)]
                    * 6,
                    consts.CONFIG_END_TIME: [
                        datetime.datetime(
                            1998, 9, 4, 7, 31, 42, tzinfo=datetime.timezone.utc
                        )
                    ]
                    * 6,
                    consts.SOURCE_TABLE_NAME: ["bq-public.source_dataset.test_source"]
                    * 6,
                    consts.SOURCE_COLUMN_NAME: [None] * 6,
                    consts.TARGET_TABLE_NAME: ["bq-public.target_dataset.test_target"]
                    * 6,
                    consts.TARGET_COLUMN_NAME: [None] * 6,
                    consts.VALIDATION_TYPE: ["Column"] * 6,
                    consts.AGGREGATION_TYPE: ["count"] * 6,
                    consts.VALIDATION_NAME: ["count"] * 6,
                    consts.SOURCE_AGG_VALUE: ["2", "4", _NAN, _NAN, "6", "8"],
                    consts.TARGET_AGG_VALUE: ["1", "3", "5", "7", _NAN, _NAN],
                    consts.GROUP_BY_COLUMNS: [
                        '{"grp_a": "a", "grp_i": "0"}',
                        '{"grp_a": "a", "grp_i": "1"}',
                        '{"grp_a": "b", "grp_i": "0"}',
                        '{"grp_a": "b", "grp_i": "1"}',
                        '{"grp_a": "c", "grp_i": "0"}',
                        '{"grp_a": "c", "grp_i": "1"}',
                    ],
                    consts.CONFIG_PRIMARY_KEYS: [None] * 6,
                    consts.NUM_RANDOM_ROWS: [None] * 6,
                    consts.VALIDATION_DIFFERENCE: [-1.0, -1.0, _NAN, _NAN, _NAN, _NAN],
                    consts.VALIDATION_PCT_DIFFERENCE: [
                        -50.0,
                        -25.0,
                        _NAN,
                        _NAN,
                        _NAN,
                        _NAN,
                    ],
                    consts.VALIDATION_PCT_THRESHOLD: [
                        25.0,
                        25.0,
                        _NAN,
                        _NAN,
                        _NAN,
                        _NAN,
                    ],
                    consts.VALIDATION_STATUS: [
                        consts.VALIDATION_STATUS_FAIL,
                        consts.VALIDATION_STATUS_SUCCESS,
                        consts.VALIDATION_STATUS_FAIL,
                        consts.VALIDATION_STATUS_FAIL,
                        consts.VALIDATION_STATUS_FAIL,
                        consts.VALIDATION_STATUS_FAIL,
                    ],
                    consts.CONFIG_LABELS: [[]] * 6,
                }
            ),
        ),
    ),
)
def test_generate_report_with_group_by(
    module_under_test,
    source_df,
    target_df,
    join_on_fields,
    run_metadata,
    expected,
):
    report = module_under_test.generate_report(
        run_metadata,
        source_df,
        target_df,
        join_on_fields=join_on_fields,
    )
    # Sort columns by name to order in the comparison.
    # https://stackoverflow.com/a/11067072/101923
    # Sort rows by name to order in the comparison.
    report = (
        report.sort_values(consts.VALIDATION_NAME)
        .sort_values(consts.GROUP_BY_COLUMNS)
        .reset_index(drop=True)
        .reindex(sorted(report.columns), axis=1)
    )
    expected = (
        expected.sort_values(consts.VALIDATION_NAME)
        .sort_values(consts.GROUP_BY_COLUMNS)
        .reset_index(drop=True)
        .reindex(sorted(expected.columns), axis=1)
    )
    _assert_frame_equal(report, expected)


@freeze_time("1998-09-04 07:31:42")
@pytest.mark.parametrize(
    ("source_df", "target_df", "run_metadata", "expected"),
    (
        (
            pandas.DataFrame({"sum": [8093]}),
            pandas.DataFrame({"sum": [_NAN]}),
            metadata.RunMetadata(
                validations={
                    "sum": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name="test_col",
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name="test_col",
                        validation_type="Column",
                        aggregation_type="sum",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=0.0,
                    ),
                },
                start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
                end_time=None,
                labels=[],
                run_id="test-run",
            ),
            pandas.DataFrame(
                {
                    consts.CONFIG_RUN_ID: ["test-run"],
                    consts.CONFIG_START_TIME: [datetime.datetime(1998, 9, 4, 7, 30, 1)],
                    consts.CONFIG_END_TIME: [
                        datetime.datetime(
                            1998, 9, 4, 7, 31, 42, tzinfo=datetime.timezone.utc
                        )
                    ],
                    consts.SOURCE_TABLE_NAME: ["bq-public.source_dataset.test_source"],
                    consts.SOURCE_COLUMN_NAME: ["test_col"],
                    consts.TARGET_TABLE_NAME: ["bq-public.target_dataset.test_target"],
                    consts.TARGET_COLUMN_NAME: ["test_col"],
                    consts.VALIDATION_TYPE: ["Column"],
                    consts.AGGREGATION_TYPE: ["sum"],
                    consts.VALIDATION_NAME: ["sum"],
                    consts.SOURCE_AGG_VALUE: ["8093"],
                    consts.TARGET_AGG_VALUE: ["nan"],
                    consts.GROUP_BY_COLUMNS: [None],
                    consts.CONFIG_PRIMARY_KEYS: [None],
                    consts.NUM_RANDOM_ROWS: [None],
                    consts.VALIDATION_DIFFERENCE: [_NAN],
                    consts.VALIDATION_PCT_DIFFERENCE: [_NAN],
                    consts.VALIDATION_PCT_THRESHOLD: [0.0],
                    consts.VALIDATION_STATUS: [consts.VALIDATION_STATUS_FAIL],
                    consts.CONFIG_LABELS: [[]],
                }
            ),
        ),
        (
            pandas.DataFrame({"sum": [_NAN]}),
            pandas.DataFrame({"sum": [8093]}),
            metadata.RunMetadata(
                validations={
                    "sum": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name="test_col",
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name="test_col",
                        validation_type="Column",
                        aggregation_type="sum",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=0.0,
                    ),
                },
                start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
                end_time=None,
                labels=[],
                run_id="test-run",
            ),
            pandas.DataFrame(
                {
                    consts.CONFIG_RUN_ID: ["test-run"],
                    consts.CONFIG_START_TIME: [datetime.datetime(1998, 9, 4, 7, 30, 1)],
                    consts.CONFIG_END_TIME: [
                        datetime.datetime(
                            1998, 9, 4, 7, 31, 42, tzinfo=datetime.timezone.utc
                        )
                    ],
                    consts.SOURCE_TABLE_NAME: ["bq-public.source_dataset.test_source"],
                    consts.SOURCE_COLUMN_NAME: ["test_col"],
                    consts.TARGET_TABLE_NAME: ["bq-public.target_dataset.test_target"],
                    consts.TARGET_COLUMN_NAME: ["test_col"],
                    consts.VALIDATION_TYPE: ["Column"],
                    consts.AGGREGATION_TYPE: ["sum"],
                    consts.VALIDATION_NAME: ["sum"],
                    consts.SOURCE_AGG_VALUE: ["nan"],
                    consts.TARGET_AGG_VALUE: ["8093"],
                    consts.GROUP_BY_COLUMNS: [None],
                    consts.CONFIG_PRIMARY_KEYS: [None],
                    consts.NUM_RANDOM_ROWS: [None],
                    consts.VALIDATION_DIFFERENCE: [_NAN],
                    consts.VALIDATION_PCT_DIFFERENCE: [_NAN],
                    consts.VALIDATION_PCT_THRESHOLD: [0.0],
                    consts.VALIDATION_STATUS: [consts.VALIDATION_STATUS_FAIL],
                    consts.CONFIG_LABELS: [[]],
                }
            ),
        ),
        (
            pandas.DataFrame({"sum": [_NAN]}),
            pandas.DataFrame({"sum": [_NAN]}),
            metadata.RunMetadata(
                validations={
                    "sum": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name="test_col",
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name="test_col",
                        validation_type="Column",
                        aggregation_type="sum",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=0.0,
                    ),
                },
                start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
                end_time=None,
                labels=[],
                run_id="test-run",
            ),
            pandas.DataFrame(
                {
                    consts.CONFIG_RUN_ID: ["test-run"],
                    consts.CONFIG_START_TIME: [datetime.datetime(1998, 9, 4, 7, 30, 1)],
                    consts.CONFIG_END_TIME: [
                        datetime.datetime(
                            1998, 9, 4, 7, 31, 42, tzinfo=datetime.timezone.utc
                        )
                    ],
                    consts.SOURCE_TABLE_NAME: ["bq-public.source_dataset.test_source"],
                    consts.SOURCE_COLUMN_NAME: ["test_col"],
                    consts.TARGET_TABLE_NAME: ["bq-public.target_dataset.test_target"],
                    consts.TARGET_COLUMN_NAME: ["test_col"],
                    consts.VALIDATION_TYPE: ["Column"],
                    consts.AGGREGATION_TYPE: ["sum"],
                    consts.VALIDATION_NAME: ["sum"],
                    consts.SOURCE_AGG_VALUE: ["nan"],
                    consts.TARGET_AGG_VALUE: ["nan"],
                    consts.GROUP_BY_COLUMNS: [None],
                    consts.CONFIG_PRIMARY_KEYS: [None],
                    consts.NUM_RANDOM_ROWS: [None],
                    consts.VALIDATION_DIFFERENCE: [_NAN],
                    consts.VALIDATION_PCT_DIFFERENCE: [_NAN],
                    consts.VALIDATION_PCT_THRESHOLD: [0.0],
                    consts.VALIDATION_STATUS: [consts.VALIDATION_STATUS_SUCCESS],
                    consts.CONFIG_LABELS: [[]],
                }
            ),
        ),
        (
            pandas.DataFrame({"count": [1]}),
            pandas.DataFrame({"count": [_NAN]}),
            metadata.RunMetadata(
                validations={
                    "count": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name=None,
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name=None,
                        validation_type="Column",
                        aggregation_type="count",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=0.0,
                    ),
                },
                start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
                end_time=None,
                labels=[],
                run_id="test-run",
            ),
            pandas.DataFrame(
                {
                    consts.CONFIG_RUN_ID: ["test-run"],
                    consts.CONFIG_START_TIME: [datetime.datetime(1998, 9, 4, 7, 30, 1)],
                    consts.CONFIG_END_TIME: [
                        datetime.datetime(
                            1998, 9, 4, 7, 31, 42, tzinfo=datetime.timezone.utc
                        )
                    ],
                    consts.SOURCE_TABLE_NAME: ["bq-public.source_dataset.test_source"],
                    consts.SOURCE_COLUMN_NAME: [None],
                    consts.TARGET_TABLE_NAME: ["bq-public.target_dataset.test_target"],
                    consts.TARGET_COLUMN_NAME: [None],
                    consts.VALIDATION_TYPE: ["Column"],
                    consts.AGGREGATION_TYPE: ["count"],
                    consts.VALIDATION_NAME: ["count"],
                    consts.SOURCE_AGG_VALUE: ["1"],
                    consts.TARGET_AGG_VALUE: ["nan"],
                    consts.GROUP_BY_COLUMNS: [None],
                    consts.CONFIG_PRIMARY_KEYS: [None],
                    consts.NUM_RANDOM_ROWS: [None],
                    consts.VALIDATION_DIFFERENCE: [_NAN],
                    consts.VALIDATION_PCT_DIFFERENCE: [_NAN],
                    consts.VALIDATION_PCT_THRESHOLD: [0.0],
                    consts.VALIDATION_STATUS: [consts.VALIDATION_STATUS_FAIL],
                    consts.CONFIG_LABELS: [[]],
                }
            ),
        ),
        (
            pandas.DataFrame({"count": [8], "sum__ttteeesssttt": [-1]}),
            pandas.DataFrame({"count": [9], "sum__ttteeesssttt": [_NAN]}),
            metadata.RunMetadata(
                validations={
                    "count": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name=None,
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name=None,
                        validation_type="Column",
                        aggregation_type="count",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=30.0,
                    ),
                    "sum__ttteeesssttt": metadata.ValidationMetadata(
                        source_table_name="test_source",
                        source_table_schema="bq-public.source_dataset",
                        source_column_name="test_col",
                        target_table_name="test_target",
                        target_table_schema="bq-public.target_dataset",
                        target_column_name="ttteeesssttt_col",
                        validation_type="Column",
                        aggregation_type="sum",
                        primary_keys=[],
                        num_random_rows=None,
                        threshold=0.0,
                    ),
                },
                start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
                end_time=None,
                labels=[],
                run_id="test-run",
            ),
            pandas.DataFrame(
                {
                    consts.CONFIG_RUN_ID: ["test-run"] * 2,
                    consts.CONFIG_START_TIME: [datetime.datetime(1998, 9, 4, 7, 30, 1)]
                    * 2,
                    consts.CONFIG_END_TIME: [
                        datetime.datetime(
                            1998, 9, 4, 7, 31, 42, tzinfo=datetime.timezone.utc
                        )
                    ]
                    * 2,
                    consts.SOURCE_TABLE_NAME: [
                        "bq-public.source_dataset.test_source",
                        "bq-public.source_dataset.test_source",
                    ],
                    consts.SOURCE_COLUMN_NAME: [None, "test_col"],
                    consts.TARGET_TABLE_NAME: [
                        "bq-public.target_dataset.test_target",
                        "bq-public.target_dataset.test_target",
                    ],
                    consts.TARGET_COLUMN_NAME: [None, "ttteeesssttt_col"],
                    consts.VALIDATION_TYPE: ["Column", "Column"],
                    consts.AGGREGATION_TYPE: ["count", "sum"],
                    consts.VALIDATION_NAME: ["count", "sum__ttteeesssttt"],
                    consts.SOURCE_AGG_VALUE: ["8", "-1"],
                    consts.TARGET_AGG_VALUE: ["9", "nan"],
                    consts.GROUP_BY_COLUMNS: [None, None],
                    consts.CONFIG_PRIMARY_KEYS: [None, None],
                    consts.NUM_RANDOM_ROWS: [None, None],
                    consts.VALIDATION_DIFFERENCE: [1.0, _NAN],
                    consts.VALIDATION_PCT_DIFFERENCE: [12.5, _NAN],
                    consts.VALIDATION_PCT_THRESHOLD: [30.0, 0.0],
                    consts.VALIDATION_STATUS: [
                        consts.VALIDATION_STATUS_SUCCESS,
                        consts.VALIDATION_STATUS_FAIL,
                    ],
                    consts.CONFIG_LABELS: [[]] * 2,
                }
            ),
        ),
    ),
)
def test_generate_report_with_nan_agg_value(
    module_under_test, source_df, target_df, run_metadata, expected
):
    report = module_under_test.generate_report(
        run_metadata,
        source_df,
        target_df,
    )
    # Sort columns by name to order in the comparison.
    # https://stackoverflow.com/a/11067072/101923
    # Sort rows by name to order in the comparison.
    report = (
        report.sort_values(consts.VALIDATION_NAME)
        .reset_index(drop=True)
        .reindex(sorted(report.columns), axis=1)
    )
    expected = (
        expected.sort_values(consts.VALIDATION_NAME)
        .reset_index(drop=True)
        .reindex(sorted(expected.columns), axis=1)
    )
    _assert_frame_equal(report, expected)


@pytest.mark.parametrize(
    ("run_metadata", "result_df", "source_df", "target_df", "expected"),
    (
        (
            metadata.RunMetadata(
                run_id="test1-run",
                start_time=datetime.datetime(
                    2025, 2, 12, 7, 30, 10, tzinfo=datetime.timezone.utc
                ),
                end_time=datetime.datetime(
                    2025, 2, 12, 7, 32, 15, tzinfo=datetime.timezone.utc
                ),
            ),
            pandas.DataFrame(
                {
                    consts.VALIDATION_TYPE: [consts.ROW_VALIDATION] * 5,
                    consts.VALIDATION_STATUS: [consts.VALIDATION_STATUS_SUCCESS] * 2
                    + [consts.VALIDATION_STATUS_FAIL] * 3,
                    consts.GROUP_BY_COLUMNS: [
                        {"id": "1"},
                        {"id": "2"},
                        {"id": "3"},
                        {"id": "4"},
                        {"id": "8"},
                    ],
                    consts.SOURCE_AGG_VALUE: [10, 20, 30, 40, None],
                    consts.TARGET_AGG_VALUE: [10, 20, 60, None, 80],
                }
            ),
            pandas.DataFrame({"id": [1, 2, 3, 4], "value": [10, 20, 30, 40]}),
            pandas.DataFrame({"id": [1, 2, 3, 8], "value": [10, 20, 60, 80]}),
            {
                consts.CONFIG_RUN_ID: "test1-run",
                consts.CONFIG_START_TIME: "2025-02-12T07:30:10+00:00",
                consts.CONFIG_END_TIME: "2025-02-12T07:32:15+00:00",
                consts.TOTAL_SOURCE_ROWS: 4,
                consts.TOTAL_TARGET_ROWS: 4,
                consts.TOTAL_ROWS_VALIDATED: 5,
                consts.TOTAL_ROWS_SUCCESS: 2,
                # ids 3, 4, 8 got failed validation status
                consts.TOTAL_ROWS_FAIL: 3,
                # id 4 present only in source
                consts.FAILED_SOURCE_NOT_IN_TARGET: 1,
                # id 8 present only in target
                consts.FAILED_TARGET_NOT_IN_SOURCE: 1,
                # id 3 present in both source and target but value is different
                consts.FAILED_PRESENT_IN_BOTH_TABLES: 1,
            },
        ),
        (
            metadata.RunMetadata(
                run_id="test2-run",
                start_time=datetime.datetime(
                    2025, 3, 6, 5, 30, 10, tzinfo=datetime.timezone.utc
                ),
                end_time=datetime.datetime(
                    2025, 3, 6, 5, 32, 15, tzinfo=datetime.timezone.utc
                ),
            ),
            pandas.DataFrame(
                {
                    consts.VALIDATION_TYPE: [consts.CUSTOM_QUERY] * 2,
                    consts.CONFIG_PRIMARY_KEYS: ["{id}"] * 2,
                    consts.VALIDATION_STATUS: [consts.VALIDATION_STATUS_SUCCESS] * 2,
                    consts.GROUP_BY_COLUMNS: [
                        {"id": "5"},
                        {"id": "6"},
                    ],
                    consts.SOURCE_AGG_VALUE: [50, 60],
                    consts.TARGET_AGG_VALUE: [50, 60],
                }
            ),
            pandas.DataFrame({"id": [5, 6], "value": [50, 60]}),
            pandas.DataFrame({"id": [5, 6], "value": [50, 60]}),
            {
                consts.CONFIG_RUN_ID: "test2-run",
                consts.CONFIG_START_TIME: "2025-03-06T05:30:10+00:00",
                consts.CONFIG_END_TIME: "2025-03-06T05:32:15+00:00",
                consts.TOTAL_SOURCE_ROWS: 2,
                consts.TOTAL_TARGET_ROWS: 2,
                consts.TOTAL_ROWS_VALIDATED: 2,
                consts.TOTAL_ROWS_SUCCESS: 2,
                consts.TOTAL_ROWS_FAIL: 0,
                consts.FAILED_SOURCE_NOT_IN_TARGET: 0,
                consts.FAILED_TARGET_NOT_IN_SOURCE: 0,
                consts.FAILED_PRESENT_IN_BOTH_TABLES: 0,
            },
        ),
        # Test Case 3: Column Validation Summary
        # Verifies that a standard column validation correctly logs
        # total, success, and fail validation counts.
        (
            metadata.RunMetadata(
                run_id="col-test-run",
                start_time=datetime.datetime(
                    2025, 2, 12, 7, 30, 10, tzinfo=datetime.timezone.utc
                ),
                end_time=datetime.datetime(
                    2025, 2, 12, 7, 32, 15, tzinfo=datetime.timezone.utc
                ),
            ),
            pandas.DataFrame(
                {
                    consts.VALIDATION_TYPE: [consts.COLUMN_VALIDATION] * 5,
                    consts.VALIDATION_STATUS: [consts.VALIDATION_STATUS_SUCCESS] * 2
                    + [consts.VALIDATION_STATUS_FAIL] * 3,
                    consts.SOURCE_COLUMN_NAME: ["col1", "col2", "col3", "col4", "col5"],
                    consts.TARGET_COLUMN_NAME: ["col1", "col2", "col3", "col4", "col5"],
                    consts.SOURCE_AGG_VALUE: [10, 20, 30, 40, None],
                    consts.TARGET_AGG_VALUE: [10, 20, 60, None, 80],
                }
            ),
            pandas.DataFrame(),
            pandas.DataFrame(),
            {
                consts.CONFIG_RUN_ID: "col-test-run",
                consts.CONFIG_START_TIME: "2025-02-12T07:30:10+00:00",
                consts.CONFIG_END_TIME: "2025-02-12T07:32:15+00:00",
                consts.TOTAL_VALIDATIONS: 5,
                consts.TOTAL_VALIDATIONS_SUCCESS: 2,
                consts.TOTAL_VALIDATIONS_FAIL: 3,
            },
        ),
        # Test Case 4: Custom Query (Column-like) Validation Summary
        # Verifies that a custom query validation without primary keys
        # (which behaves like a column validation) correctly logs
        # total, success, and fail validation counts.
        (
            metadata.RunMetadata(
                run_id="custom-col-test-run",
                start_time=datetime.datetime(
                    2025, 2, 12, 7, 30, 10, tzinfo=datetime.timezone.utc
                ),
                end_time=datetime.datetime(
                    2025, 2, 12, 7, 32, 15, tzinfo=datetime.timezone.utc
                ),
            ),
            pandas.DataFrame(
                {
                    consts.VALIDATION_TYPE: [consts.CUSTOM_QUERY] * 5,
                    consts.CONFIG_PRIMARY_KEYS: [None] * 5,
                    consts.VALIDATION_STATUS: [consts.VALIDATION_STATUS_SUCCESS] * 2
                    + [consts.VALIDATION_STATUS_FAIL] * 3,
                    consts.SOURCE_COLUMN_NAME: [None] * 5,
                    consts.TARGET_COLUMN_NAME: [None] * 5,
                    consts.SOURCE_AGG_VALUE: [10, 20, 30, 40, None],
                    consts.TARGET_AGG_VALUE: [10, 20, 60, None, 80],
                }
            ),
            pandas.DataFrame(),
            pandas.DataFrame(),
            {
                consts.CONFIG_RUN_ID: "custom-col-test-run",
                consts.CONFIG_START_TIME: "2025-02-12T07:30:10+00:00",
                consts.CONFIG_END_TIME: "2025-02-12T07:32:15+00:00",
                consts.TOTAL_VALIDATIONS: 5,
                consts.TOTAL_VALIDATIONS_SUCCESS: 2,
                consts.TOTAL_VALIDATIONS_FAIL: 3,
            },
        ),
    ),
)
def test_get_summary_with_values_for_all_stats(
    module_under_test, caplog, run_metadata, result_df, source_df, target_df, expected
):
    caplog.set_level(logging.INFO)
    module_under_test._get_summary(run_metadata, result_df, source_df, target_df)

    logged = caplog.records[0]  # assuming only one log message
    assert logged.levelname == "INFO"
    assert logged.message == json.dumps(expected)
    assert all(
        module_under_test.COMBINER_GET_SUMMARY_EXC_TEXT not in _.message
        for _ in caplog.records
    )


@pytest.mark.parametrize(
    ("run_metadata", "result_df", "source_df", "target_df"),
    (
        (
            metadata.RunMetadata(
                run_id="test-run",
                start_time=datetime.datetime(
                    2025, 2, 12, 7, 30, 10, tzinfo=datetime.timezone.utc
                ),
                end_time=datetime.datetime(
                    2025, 2, 12, 7, 32, 15, tzinfo=datetime.timezone.utc
                ),
            ),
            pandas.DataFrame(
                {
                    consts.VALIDATION_TYPE: [],
                    consts.VALIDATION_STATUS: [],
                    consts.GROUP_BY_COLUMNS: [],
                    consts.SOURCE_AGG_VALUE: [],
                    consts.TARGET_AGG_VALUE: [],
                }
            ),
            pandas.DataFrame({"id": [], "value": []}),
            pandas.DataFrame({"id": [], "value": []}),
        ),
    ),
)
def test_get_summary_with_empty_inputs(
    module_under_test, caplog, run_metadata, result_df, source_df, target_df
):
    caplog.set_level(logging.INFO)
    module_under_test._get_summary(run_metadata, result_df, source_df, target_df)
    assert all(
        module_under_test.COMBINER_GET_SUMMARY_EXC_TEXT not in _.message
        for _ in caplog.records
    )


def test_convert_large_ints_to_decimals(module_under_test):
    df = pandas.DataFrame(
        {
            "normal_int": [1, 2],
            "large_pos": [module_under_test._MAX_INT64 * 10, 1],
            "large_neg": [module_under_test._MIN_INT64 * 10, 1],
            "string_col": ["a", "b"],
            "bool_col": [True, False],
            "float_col": [1.1, 2.2],
        }
    )

    res = module_under_test._convert_large_ints_to_decimals(df)

    assert isinstance(res["large_pos"][0], decimal.Decimal)
    assert str(res["large_pos"][0]) == str(module_under_test._MAX_INT64 * 10)
    assert isinstance(res["large_pos"][1], int)

    assert isinstance(res["large_neg"][0], decimal.Decimal)
    assert str(res["large_neg"][0]) == str(module_under_test._MIN_INT64 * 10)
    assert isinstance(res["large_neg"][1], int)

    assert isinstance(res["normal_int"][0], (int, numpy.integer))
    assert isinstance(res["string_col"][0], str)


def test_generate_report_with_binary_data(module_under_test):
    """Test report generation with binary data containing non-UTF-8 characters.

    This ensures that DVT does not crash with a UnicodeDecodeError when
    casting binary columns to string in the Pandas combiner phase. Instead,
    the binary data should be formatted as a hex string in the report.
    """
    # Binary data with non-UTF-8 bytes (e.g. 0xac)
    binary_data = b"\xac\xed\x00\x05"
    source_df = pandas.DataFrame({"id": [1], "bin_col": [binary_data]})
    target_df = pandas.DataFrame({"id": [1], "bin_col": [binary_data]})

    run_metadata = metadata.RunMetadata(
        validations={
            "bin_col": metadata.ValidationMetadata(
                source_table_name="test_source",
                source_table_schema="bq-public.source_dataset",
                source_column_name="bin_col",
                target_table_name="test_target",
                target_table_schema="bq-public.target_dataset",
                target_column_name="bin_col",
                validation_type="Row",
                aggregation_type="hash",
                primary_keys=["id"],
                num_random_rows=None,
                threshold=0.0,
            ),
        },
        start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
        end_time=datetime.datetime(1998, 9, 4, 7, 31, 42),
        labels=[],
        run_id="test-run",
    )

    report = module_under_test.generate_report(
        run_metadata,
        source_df,
        target_df,
        join_on_fields=("id",),
        is_value_comparison=True,
    )

    assert consts.SOURCE_AGG_VALUE in report.columns
    assert consts.TARGET_AGG_VALUE in report.columns
    assert report[consts.SOURCE_AGG_VALUE].iloc[0] == "aced0005"
    assert report[consts.TARGET_AGG_VALUE].iloc[0] == "aced0005"


def _row_metadata(column):
    return metadata.RunMetadata(
        validations={
            column: metadata.ValidationMetadata(
                source_table_name="t",
                source_table_schema="s",
                source_column_name=column,
                target_table_name="t",
                target_table_schema="s",
                target_column_name=column,
                validation_type="Row",
                aggregation_type="hash",
                primary_keys=["id"],
                num_random_rows=None,
                threshold=0.0,
            ),
        },
        start_time=datetime.datetime(1998, 9, 4, 7, 30, 1),
        end_time=datetime.datetime(1998, 9, 4, 7, 31, 42),
        labels=[],
        run_id="test-run",
    )


def test_a_key_reads_as_the_side_with_the_row_wrote_it(module_under_test):
    """Oracle's key 2 and BigQuery's NUMERIC 2.000000000 are one key, written as the side that
    has the row writes it (pandas' merge kept the left value): "2", never "2.000000000"."""
    source_df = pandas.DataFrame({"id": [2, 3], "val": ["a", "b"]})
    target_df = pandas.DataFrame(
        {"id": [decimal.Decimal("2.000000000"), decimal.Decimal("4.000000000")],
         "val": ["CHANGED", "c"]}
    )

    report = module_under_test.generate_report(
        _row_metadata("val"), source_df, target_df, join_on_fields=("id",),
        is_value_comparison=True,
    )

    assert sorted(report[consts.GROUP_BY_COLUMNS]) == [
        '{"id": "2"}', '{"id": "3"}', '{"id": "4.000000000"}'
    ]


def test_a_decimal_below_one_keeps_its_leading_zero(module_under_test):
    """DuckDB writes a DECIMAL(2,2) -0.01 as "-.01"; DVT's report writes "-0.01"."""
    source_df = pandas.DataFrame({"id": [1, 2], "val": [decimal.Decimal("-0.01"), decimal.Decimal("0.5")]})
    target_df = pandas.DataFrame({"id": [1, 2], "val": [decimal.Decimal("-0.01"), decimal.Decimal("0.5")]})

    report = module_under_test.generate_report(
        _row_metadata("val"), source_df, target_df, join_on_fields=("id",),
        is_value_comparison=True,
    )

    assert sorted(report[consts.SOURCE_AGG_VALUE]) == ["-0.01", "0.5"]
    assert sorted(report[consts.TARGET_AGG_VALUE]) == ["-0.01", "0.5"]


def test_the_comparison_engine_writes_floats_and_decimals_as_ibis_7_did(module_under_test):
    """DuckDB as a source or target trims a number's text as Oracle writes it; DuckDB as DVT's
    comparison engine keeps the report text DVT has always written (10.0, a float's own)."""
    source_df = pandas.DataFrame({"id": [1, 2], "val": [10.0, 2.5]})
    target_df = pandas.DataFrame({"id": [1, 2], "val": [10.0, 2.5]})

    report = module_under_test.generate_report(
        _row_metadata("val"), source_df, target_df, join_on_fields=("id",),
        is_value_comparison=True,
    )

    assert sorted(report[consts.SOURCE_AGG_VALUE]) == ["10.0", "2.5"]


# --- the comparison engine's DECIMAL limits: DuckDB holds at most 38 digits -------------------


def _column_metadata(names, column="id", keys=()):
    return metadata.RunMetadata(
        validations={
            n: metadata.ValidationMetadata(
                validation_type="Column",
                aggregation_type=n.split("__")[0],
                source_table_schema="S",
                source_table_name="T",
                target_table_schema="s",
                target_table_name="t",
                source_column_name=None if n == "count" else column,
                target_column_name=None if n == "count" else column,
                primary_keys=list(keys),
                num_random_rows=None,
                threshold=0.0,
            )
            for n in names
        }
    )


def _arrow_side(columns: dict) -> pandas.DataFrame:
    """A side's results as a client returns them through Arrow (BigQuery's Storage Read API)."""
    return pyarrow.table(columns).to_pandas()


def _wide(values):
    """BigQuery's BIGNUMERIC as its Storage Read API returns it: Decimal256 at scale 38."""
    return pyarrow.array(
        [None if v is None else decimal.Decimal(v) for v in values],
        pyarrow.decimal256(76, 38),
    )


def _statuses(report) -> dict:
    return dict(zip(report[consts.VALIDATION_NAME], report[consts.VALIDATION_STATUS]))


_AGGS = ["sum__id", "min__id", "max__id"]


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (["630", "10", "410"], dict.fromkeys(_AGGS, consts.VALIDATION_STATUS_SUCCESS)),
        (
            ["631", "10", "410"],
            dict.fromkeys(_AGGS, consts.VALIDATION_STATUS_SUCCESS)
            | {"sum__id": consts.VALIDATION_STATUS_FAIL},
        ),
    ],
)
def test_a_bignumeric_at_scale_38_compares(module_under_test, target, expected):
    """BigQuery returns a BIGNUMERIC's whole number 630 as 630 with 38 zero decimals, 41 digits,
    which DuckDB refused ("Unsupported Internal Arrow Type for Decimal"): the combiner rescales
    it, and keeps room for the integer side's whole digits."""
    source = pandas.DataFrame({"sum__id": [630], "min__id": [10], "max__id": [410]})
    target_df = _arrow_side(
        {n: _wide([v]) for n, v in zip(_AGGS, target)}
        | {"count__id": pyarrow.array([3], pyarrow.int64())}
    ).drop(columns="count__id")

    report = module_under_test.generate_report(
        _column_metadata(_AGGS), source, target_df
    )

    assert _statuses(report) == expected


def test_narrowed_rescales_to_the_fewest_decimals_that_keep_every_value(
    module_under_test,
):
    df = _arrow_side({"c": _wide(["210", "7.5", None])})

    out = module_under_test._narrowed(df, df.iloc[0:0, 0:0])

    assert [str(v) for v in out["c"].dropna()] == ["210.0", "7.5"]


def test_narrowed_keeps_room_for_the_other_sides_whole_digits(module_under_test):
    """DuckDB casts an integer side to the decimal side's DECIMAL to subtract them: 630 fits no
    DECIMAL(38, 38), so a value below 1 with 38 decimals becomes a float beside it."""
    below_1 = "0." + "1" * 38
    df = _arrow_side({"c": _wide([below_1])})

    alone = module_under_test._narrowed(df, df.iloc[0:0, 0:0])
    beside = module_under_test._narrowed(df, pandas.DataFrame({"c": [630]}))

    assert alone is df
    assert isinstance(beside["c"][0], float)


def test_narrowed_keeps_a_column_duckdb_holds(module_under_test):
    df = pandas.DataFrame({"c": [decimal.Decimal("1.50"), decimal.Decimal("2")]})

    assert module_under_test._narrowed(df, df) is df


def _grouped(module_under_test, source, target):
    report = module_under_test.generate_report(
        _column_metadata(["count"]), source, target, join_on_fields=("g",)
    )
    cells = report[
        [consts.VALIDATION_STATUS, consts.SOURCE_AGG_VALUE, consts.TARGET_AGG_VALUE]
    ].astype(str)
    return sorted(cells.values.tolist())


@pytest.mark.parametrize(
    "target",
    [
        pandas.DataFrame({"g": [631], "count": [3]}),
        pandas.DataFrame({"g": [631.0], "count": [3]}),
        pandas.DataFrame({"g": pandas.Series([None], dtype=object), "count": [3]}),
        pandas.DataFrame(
            {
                "g": pandas.Series([], dtype=object),
                "count": pandas.Series([], dtype="int64"),
            }
        ),
    ],
)
def test_a_decimal_group_meeting_no_shared_group_fails_rather_than_errors(
    module_under_test, target
):
    """With no group on both sides the differences table has no rows, and a side with no rows or
    only NULL groups has a column of only NULLs: such a column was text, and ibis can't join a
    DECIMAL group column with a text one."""
    source = pandas.DataFrame({"g": [decimal.Decimal("630")], "count": [3]})

    out = _grouped(module_under_test, source, target)

    assert [row[0] for row in out] == [consts.VALIDATION_STATUS_FAIL] * len(out)
    assert ["fail", "3", "None"] in out


def test_a_decimal_group_with_a_null_compares(module_under_test):
    """ibis maps each value of a column of Decimals to a Decimal itself, and Decimal(None)
    raised: such a column goes to DuckDB through Arrow."""
    groups = [decimal.Decimal("630"), None]
    source = pandas.DataFrame(
        {"g": pandas.Series(groups, dtype=object), "count": [3, 1]}
    )
    target = pandas.DataFrame(
        {"g": pandas.Series(groups, dtype=object), "count": [3, 1]}
    )

    out = _grouped(module_under_test, source, target)

    assert out == [["success", "1", "1"], ["success", "3", "3"]]
