# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""Unit tests for ``aws cloudwatch inspect-alarm`` (core sweep logic)."""

from datetime import datetime, timezone

import pytest

from awscli.customizations.cloudwatch_inspect_alarm import (
    _anchor,
    _composite_children,
    _window,
    inspect_alarm,
)
from awscli.customizations.compositereadonly.helpers import (
    assert_read_only,
    err_result,
    ok_result,
)

UTC = timezone.utc


class ScriptedCW:
    """A scripted read-only call bridge: records calls, returns queued results.

    Mirrors the real :func:`call` bridge by refusing any mutating operation, so
    a test fails loudly if the sweep ever attempts a write.
    """

    def __init__(self):
        self.calls = []
        self._responses = {}

    def queue(self, operation, *results):
        self._responses.setdefault(operation, []).extend(results)
        return self

    def __call__(self, operation, params):
        assert_read_only(operation)  # read-only guarantee under test
        self.calls.append((operation, params))
        queued = self._responses.get(operation)
        if queued:
            return queued.pop(0)
        return ok_result({})

    def ops(self):
        return [op for op, _ in self.calls]


# ------------------------------------------------------------------- fixtures


def _metric_alarm(name="cpu-high", dims=None):
    dims = (
        dims if dims is not None else [{"Name": "InstanceId", "Value": "i-1"}]
    )
    return {
        "AlarmName": name,
        "AlarmArn": f"arn:aws:cloudwatch:us-east-1:1:alarm:{name}",
        "StateValue": "ALARM",
        "Namespace": "AWS/EC2",
        "MetricName": "CPUUtilization",
        "Dimensions": dims,
        "Statistic": "Average",
        "Period": 300,
        "Threshold": 80.0,
        "ComparisonOperator": "GreaterThanThreshold",
        "EvaluationPeriods": 1,
    }


def _describe(metric=None, composite=None, next_token=None):
    body = {
        "MetricAlarms": list(metric or []),
        "CompositeAlarms": list(composite or []),
    }
    if next_token:
        body["NextToken"] = next_token
    return ok_result(body)


def _history(items=None, next_token=None):
    body = {"AlarmHistoryItems": list(items or [])}
    if next_token:
        body["NextToken"] = next_token
    return ok_result(body)


def _list_metrics(metrics=None, next_token=None):
    body = {"Metrics": list(metrics or [])}
    if next_token:
        body["NextToken"] = next_token
    return ok_result(body)


def _series(id_, values, start=1_700_000_000, period=300, status="Complete"):
    # GetMetricData returns ISO-8601 / datetime timestamps (not raw epochs), so
    # the fixture mirrors that; _dt() only parses datetimes and ISO strings.
    ts = [
        datetime.fromtimestamp(start + i * period, UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        for i in range(len(values))
    ]
    return {
        "Id": id_,
        "Label": id_,
        "Timestamps": ts,
        "Values": list(values),
        "StatusCode": status,
    }


def _metric_data(results=None, next_token=None):
    body = {"MetricDataResults": list(results or [])}
    if next_token:
        body["NextToken"] = next_token
    return ok_result(body)


def _fixed_clock(t=1_700_030_000.0):
    return lambda: t


def _run(call, alarm_name="cpu-high", **kwargs):
    kwargs.setdefault("clock", _fixed_clock())
    # Deterministic window so period/time-window math is stable in assertions.
    kwargs.setdefault("start_time", "2023-11-14T18:00:00Z")
    kwargs.setdefault("end_time", "2023-11-14T21:00:00Z")
    # Related-metric enumeration is opt-in; most existing cases exercise it, so
    # default it on here. Default-behaviour tests call inspect_alarm directly
    # (or pass include_related_metrics=False) to assert the default.
    kwargs.setdefault("include_related_metrics", True)
    return inspect_alarm(call, alarm_name, **kwargs)


# ------------------------------------------------------- resolution: exact


def test_exact_match_resolves_and_issues_only_read_ops():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}],
                }
            ]
        ),
    )
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", [1.0])]))
    call.queue("GetMetricData", _metric_data([_series("zs0", [1.0])]))
    result = _run(call)
    assert result["ok"] is True
    assert result["value"]["target"]["match"] == "exact"
    # First resolution call is an exact DescribeAlarms by name (no prefix).
    first_op, first_params = call.calls[0]
    assert first_op == "DescribeAlarms"
    assert first_params["AlarmNames"] == ["cpu-high"]
    # Strictly read-only: no mutating verb ever reached the bridge.
    assert all(op.startswith(("Describe", "Get", "List")) for op in call.ops())


# ------------------------------------------------------- resolution: prefix


def test_unique_prefix_resolves_with_guidance():
    call = ScriptedCW()
    # Exact miss, then a single prefix candidate.
    call.queue("DescribeAlarms", _describe())
    call.queue(
        "DescribeAlarms", _describe(metric=[_metric_alarm("cpu-high-1")])
    )
    call.queue("DescribeAlarmHistory", _history())
    call.queue("ListMetrics", _list_metrics())
    result = _run(call, alarm_name="cpu-high", fuzzy=True)
    assert result["ok"] is True
    assert result["value"]["target"]["match"] == "prefix"
    assert any("prefix" in g for g in result["guidance"])


def test_ambiguous_prefix_returns_not_found_with_candidates():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe())  # exact miss
    call.queue(
        "DescribeAlarms",
        _describe(
            metric=[
                _metric_alarm("db-writer-latency"),
                _metric_alarm("db-reader-errors"),
            ]
        ),
    )
    result = _run(call, alarm_name="db", fuzzy=True)
    assert result["ok"] is False
    assert result["code"] == "NOT_FOUND"
    assert "ambiguous" in result["error"]
    # No data calls after an unresolved name.
    assert "GetMetricData" not in call.ops()


def test_missing_alarm_returns_not_found():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe())  # exact miss
    call.queue("DescribeAlarms", _describe())  # prefix miss
    result = _run(call, alarm_name="ghost")
    assert result["ok"] is False
    assert result["code"] == "NOT_FOUND"
    assert "GetMetricData" not in call.ops()


# ------------------------------------------------------- param validation


def test_malformed_pin_dimensions_rejected_before_dispatch():
    call = ScriptedCW()
    result = _run(call, pin_dimensions=[123])
    assert result["ok"] is False
    assert result["code"] == "INVALID_INPUT"
    assert result.get("param_error") is True
    assert call.calls == []  # nothing dispatched


def test_bad_period_rejected_before_dispatch():
    call = ScriptedCW()
    result = _run(call, period_s=0)
    assert result["ok"] is False
    assert result["code"] == "INVALID_INPUT"
    assert call.calls == []


def test_start_after_end_rejected():
    call = ScriptedCW()
    result = inspect_alarm(
        call,
        "cpu-high",
        start_time="2023-11-14T21:00:00Z",
        end_time="2023-11-14T18:00:00Z",
        clock=_fixed_clock(),
    )
    assert result["ok"] is False
    assert result["code"] == "INVALID_INPUT"
    assert call.calls == []


# ------------------------------------------------------- pagination / bounds


def test_history_pagination_follows_next_token():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    item = {
        "AlarmName": "cpu-high",
        "Timestamp": "2023-11-14T19:00:00Z",
        "HistoryItemType": "StateUpdate",
        "HistoryData": "{}",
    }
    call.queue("DescribeAlarmHistory", _history([item], next_token="h2"))
    call.queue("DescribeAlarmHistory", _history([item]))
    call.queue("ListMetrics", _list_metrics())
    result = _run(call)
    assert result["ok"] is True
    assert result["value"]["state_history"]["count"] == 2
    assert call.ops().count("DescribeAlarmHistory") == 2


def test_listmetrics_pagination_bounded_marks_partial():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    # ListMetrics never stops returning a token; the bounded loop must stop.
    for _ in range(10):
        call.queue(
            "ListMetrics",
            _list_metrics(
                [
                    {
                        "Namespace": "AWS/EC2",
                        "MetricName": "CPUUtilization",
                        "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}],
                    }
                ],
                next_token="more",
            ),
        )
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", [1.0])]))
    call.queue("GetMetricData", _metric_data([_series("zs0", [1.0])]))
    result = _run(call, max_pages=3)
    assert result["ok"] is True
    assert result["is_exhaustive"] is False
    assert call.ops().count("ListMetrics") == 3  # capped at max_pages


# ------------------------------------------------------- empty / composite


def test_composite_alarm_has_no_metrics_lists_children():
    call = ScriptedCW()
    composite = {
        "AlarmName": "parent",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:parent",
        "StateValue": "ALARM",
        "AlarmRule": 'ALARM("child-a") OR ALARM("child-b")',
    }
    call.queue("DescribeAlarms", _describe(composite=[composite]))
    # History is still fetched for the composite and its children.
    call.queue("DescribeAlarmHistory", _history())
    result = _run(call)
    assert result["ok"] is True
    assert result["value"]["target"]["kind"] == "composite_alarm"
    assert result["value"]["target"]["child_alarms"] == ["child-a", "child-b"]
    assert result["value"]["related_metrics"] == []
    assert "GetMetricData" not in call.ops()


def test_metric_alarm_with_no_datapoints_reports_series_without_data():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}],
                }
            ]
        ),
    )
    call.queue("GetMetricData", _metric_data([]))  # originals: no data
    call.queue("GetMetricData", _metric_data([]))  # series: no data
    result = _run(call)
    assert result["ok"] is True
    assert result["value"]["summary"]["series_with_data"] == 0
    assert result["value"]["summary"]["series_without_data"]


# ------------------------------------------------------- output capping


def test_per_series_datapoint_cap_truncates_and_reports():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-2"}],
                }
            ]
        ),
    )
    many = [float(i) for i in range(12)]
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", many)]))
    call.queue("GetMetricData", _metric_data([_series("zs0", many)]))
    result = _run(call, period_s=300, max_datapoints=5)
    series = result["value"]["related_metrics"][0]
    assert len(series["datapoints"]) == 5
    assert series["datapoints_truncated"] is True
    assert result["is_exhaustive"] is False
    assert any(
        "max-datapoints" in g or "max_datapoints" in g
        for g in result["guidance"]
    )


def test_total_output_cap_drops_later_datapoint_arrays():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    # Two sibling series under the same dimension-name set (the alarm's own
    # i-1 is in original_queries, not related_metrics).
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-2"}],
                },
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-3"}],
                },
            ]
        ),
    )
    vals = [1.0, 2.0, 3.0, 4.0]
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", vals)]))
    call.queue(
        "GetMetricData",
        _metric_data([_series("zs0", vals), _series("zs1", vals)]),
    )
    # Budget only allows the first series' datapoints in full; the next series
    # straddles the boundary and keeps only its most-recent point (tail).
    result = _run(call, max_total_datapoints=5)
    series = result["value"]["related_metrics"]
    assert "datapoints" in series[0]
    assert len(series[0]["datapoints"]) == 4
    assert series[-1]["datapoints_truncated"] is True
    assert len(series[-1]["datapoints"]) == 1
    assert series[-1]["datapoints"][0][1] == 4.0  # newest value kept
    assert result["value"]["summary"]["output_capped"] is True


def test_no_datapoints_flag_omits_arrays_but_keeps_summary():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-2"}],
                }
            ]
        ),
    )
    call.queue(
        "GetMetricData", _metric_data([_series("alarm_metric", [1.0, 2.0])])
    )
    call.queue("GetMetricData", _metric_data([_series("zs0", [1.0, 2.0])]))
    result = _run(call, include_datapoints=False)
    series = result["value"]["related_metrics"][0]
    assert "datapoints" not in series
    assert series["datapoint_count"] == 2  # summary stats preserved


# ------------------------------------------------------- partial failure


def test_history_failure_degrades_but_sweep_continues():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue(
        "DescribeAlarmHistory",
        err_result("PERMISSION_DENIED", "no cloudwatch:DescribeAlarmHistory"),
    )
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}],
                }
            ]
        ),
    )
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", [1.0])]))
    call.queue("GetMetricData", _metric_data([_series("zs0", [1.0])]))
    result = _run(call)
    assert result["ok"] is True  # sweep still returns a result
    assert result["is_exhaustive"] is False
    assert any(
        "DescribeAlarmHistory" in w for w in result["value"]["warnings"]
    )


def test_all_metric_data_batches_failing_is_operational_error():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}],
                }
            ]
        ),
    )
    call.queue(
        "GetMetricData",
        err_result("THROTTLED", "rate exceeded", retriable=True),
    )
    call.queue(
        "GetMetricData",
        err_result("THROTTLED", "rate exceeded", retriable=True),
    )
    result = _run(call)
    assert result["ok"] is False
    assert result["code"] == "THROTTLED"
    assert result["retriable"] is True
    # The partial value is still attached so an agent can inspect it.
    assert result["value"]["target"]["alarm_name"] == "cpu-high"


# ------------------------------------------------------- error-rate siblings


def _lm_entry(metric_name, dims):
    return {
        "Namespace": "AWS/ApplicationELB",
        "MetricName": metric_name,
        "Dimensions": dims,
    }


def test_error_rate_alarm_sweeps_sibling_metrics():
    call = ScriptedCW()
    dims = [{"Name": "LoadBalancer", "Value": "app/x"}]
    alarm = _metric_alarm("target-5xx-errors", dims=dims)
    alarm["Namespace"] = "AWS/ApplicationELB"
    alarm["MetricName"] = "HTTPCode_Target_5XX_Count"
    call.queue("DescribeAlarms", _describe(metric=[alarm]))
    call.queue("DescribeAlarmHistory", _history())
    # 1st ListMetrics: dimension enumeration for the target metric.
    call.queue(
        "ListMetrics",
        _list_metrics([_lm_entry("HTTPCode_Target_5XX_Count", dims)]),
    )
    # 2nd ListMetrics: namespace-wide sibling scan at the same dimensions.
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                _lm_entry("HTTPCode_Target_5XX_Count", dims),
                _lm_entry("RequestCount", dims),
            ]
        ),
    )
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", [1.0])]))
    call.queue(
        "GetMetricData",
        _metric_data([_series("zs0", [1.0]), _series("zs1", [2.0])]),
    )
    result = _run(call, alarm_name="target-5xx-errors")
    assert result["ok"] is True
    assert result["value"]["summary"]["error_rate_target"] is True
    assert result["value"]["enumeration"]["sibling_metric_names"] == [
        "RequestCount"
    ]
    roles = {s["role"] for s in result["value"]["related_metrics"]}
    # The alarm's own metric is in original_queries, never re-fetched.
    assert roles == {"metric_sibling"}
    assert call.ops().count("ListMetrics") == 2


def test_no_sibling_metrics_flag_skips_sibling_scan():
    call = ScriptedCW()
    dims = [{"Name": "LoadBalancer", "Value": "app/x"}]
    alarm = _metric_alarm("target-5xx-errors", dims=dims)
    alarm["Namespace"] = "AWS/ApplicationELB"
    alarm["MetricName"] = "HTTPCode_Target_5XX_Count"
    call.queue("DescribeAlarms", _describe(metric=[alarm]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics([_lm_entry("HTTPCode_Target_5XX_Count", dims)]),
    )
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", [1.0])]))
    call.queue("GetMetricData", _metric_data([_series("zs0", [1.0])]))
    result = _run(
        call, alarm_name="target-5xx-errors", include_sibling_metrics=False
    )
    assert result["ok"] is True
    # Only the dimension-enumeration ListMetrics ran; no sibling scan.
    assert call.ops().count("ListMetrics") == 1
    assert result["value"]["enumeration"]["sibling_metric_names"] == []


# --------------------------------------------------- metric-math alarm


def test_metric_math_alarm_replays_expression_and_inputs():
    call = ScriptedCW()
    math_alarm = {
        "AlarmName": "math-alarm",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:math-alarm",
        "StateValue": "OK",
        "Metrics": [
            {
                "Id": "m1",
                "MetricStat": {
                    "Metric": {
                        "Namespace": "AWS/EC2",
                        "MetricName": "CPUUtilization",
                        "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}],
                    },
                    "Period": 300,
                    "Stat": "Average",
                },
            },
            {"Id": "e1", "Expression": "m1/100", "Label": "ratio"},
        ],
    }
    call.queue("DescribeAlarms", _describe(metric=[math_alarm]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}],
                }
            ]
        ),
    )
    call.queue(
        "GetMetricData",
        _metric_data([_series("m1", [50.0]), _series("e1", [0.5])]),
    )
    call.queue("GetMetricData", _metric_data([_series("zs0", [50.0])]))
    result = _run(call, alarm_name="math-alarm")
    assert result["ok"] is True
    roles = {q["role"] for q in result["value"]["original_queries"]}
    assert roles == {"original_metric", "expression"}


# --------------------------------------------- period / window clamps


def test_old_window_raises_period_for_retention_and_point_budget():
    # ~40 days old: retention forces >=300s, and a 40d span forces a wider
    # period to stay within the 1,440-points-per-series budget.
    now = 1_700_030_000.0
    start = datetime.fromtimestamp(now - 40 * 86400, UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue("ListMetrics", _list_metrics())
    result = inspect_alarm(
        call,
        "cpu-high",
        start_time=start,
        end_time=None,
        period_s=60,
        clock=lambda: now,
    )
    assert result["ok"] is True
    assert result["value"]["window"]["period_s"] > 60
    joined = " ".join(result["guidance"])
    assert "retained at" in joined
    assert "points per series" in joined
    adjustments = result["value"]["window"]["period_adjustments"]
    assert "clamped" not in result["value"]["window"]
    assert [a["reason"] for a in adjustments] == ["retention", "point_limit"]
    assert adjustments[0] == {"from": 60, "to": 300, "reason": "retention"}
    assert adjustments[1]["from"] == 300
    assert adjustments[1]["to"] == result["value"]["window"]["period_s"]


def test_high_resolution_period_uses_sub_minute_ladder_steps():
    # A recent 2h window at 1s needs 7,200 points; the ladder's next step that
    # fits 1,440 points is 5s (previously it jumped straight to 60s).
    now = 1_700_030_000.0
    w = _window(
        "2023-11-15T04:33:20Z",  # now - 2h
        "2023-11-15T06:33:20Z",  # now
        1,
        now,
    )
    assert w["period_s"] == 5
    assert w["period_adjustments"] == [
        {"from": 1, "to": 5, "reason": "point_limit"}
    ]


# --------------------------------------------- timeline analytics


def _series_iso(id_, points, status="Complete"):
    return {
        "Id": id_,
        "Label": id_,
        "Timestamps": [p[0] for p in points],
        "Values": [p[1] for p in points],
        "StatusCode": status,
    }


def test_timeline_reports_gaps_zero_peak_and_trailing():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}],
                }
            ]
        ),
    )
    # Window 18:00..19:00 @300s = 13 grid points; data only at the first three,
    # one of which is a zero and one a peak, so the rest are trailing gaps.
    pts = [
        ("2023-11-14T18:00:00Z", 5.0),
        ("2023-11-14T18:05:00Z", 99.0),
        ("2023-11-14T18:10:00Z", 0.0),
    ]
    call.queue(
        "GetMetricData", _metric_data([_series_iso("alarm_metric", pts)])
    )
    result = inspect_alarm(
        call,
        "cpu-high",
        start_time="2023-11-14T18:00:00Z",
        end_time="2023-11-14T19:00:00Z",
        period_s=300,
        clock=lambda: 1_700_030_000.0,
    )
    # Without --include-related-metrics the alarm's data is only in
    # original_queries, and the summary still covers it.
    assert result["value"]["related_metrics"] == []
    series = result["value"]["original_queries"][0]
    assert series["datapoint_count"] == 3
    assert series["zero_count"] == 1
    assert series["max"] == 99.0
    assert series["peak_timestamp"] == "2023-11-14T18:05:00Z"
    assert series["missing_count"] > 0
    assert series["trailing_missing_count"] > 0
    assert series["longest_nonzero_run"] == 2
    summary = result["value"]["summary"]
    assert summary["series_with_gaps"] >= 1
    assert summary["series_stopped_reporting"]


# --------------------------------------------- enumeration edges


def test_other_dimension_sets_are_reported_not_swept():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}],
                },
                # Different dimension-name set: counted, not swept.
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [
                        {"Name": "AutoScalingGroupName", "Value": "g"}
                    ],
                },
            ]
        ),
    )
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", [1.0])]))
    call.queue("GetMetricData", _metric_data([_series("zs0", [1.0])]))
    result = _run(call)
    report = result["value"]["enumeration"]["metrics"][0]
    assert report["unswept_dimension_sets"]
    assert any("other dimension sets" in g for g in result["guidance"])


def test_max_series_cap_drops_and_marks_partial():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": f"i-{n}"}],
                }
                # i-1 is the alarm's own metric; i-0, i-2, i-3 are siblings.
                for n in range(4)
            ]
        ),
    )
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", [1.0])]))
    call.queue("GetMetricData", _metric_data([_series("zs0", [1.0])]))
    result = _run(call, max_series=1)
    assert len(result["value"]["related_metrics"]) == 1
    assert result["value"]["enumeration"]["series_dropped"] == 2
    assert result["is_exhaustive"] is False
    assert any("max-series" in g for g in result["guidance"])


# --------------------------------------------- internal error boundary


def test_internal_exception_is_returned_as_service_error():
    # Contract: inspect_alarm "never raises". If the injected call bridge
    # blows up with something that is NOT an errors-as-data result (an
    # unexpected botocore shape, a bug), the outer boundary must convert it into
    # a SERVICE_ERROR result -- mirroring the Athena/Logs/ECS siblings -- rather
    # than let the traceback escape to the caller.
    def exploding(operation, params):
        raise RuntimeError("kaboom")

    result = _run(exploding, alarm_name="cpu-high")
    assert result["ok"] is False
    assert result["code"] == "SERVICE_ERROR"
    assert "internal error" in result["error"]
    assert "kaboom" in result["error"]  # original cause preserved for triage


def test_normal_structured_errors_are_not_swallowed_by_the_boundary():
    # The never-raise boundary must NOT turn a legitimate structured error (an
    # errors-as-data result returned by the bridge) into a generic SERVICE_ERROR:
    # a NOT_FOUND from resolution must still surface verbatim.
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe())  # exact miss
    call.queue("DescribeAlarms", _describe())  # prefix miss
    result = _run(call, alarm_name="ghost")
    assert result["ok"] is False
    assert result["code"] == "NOT_FOUND"


# --------------------------------------------- ITEM 1: window anchoring


def _anchored_run(alarm, clock=1_700_030_000.0):
    """Run the sweep with no explicit start/end/period (all alarm-anchored)."""
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[alarm]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", [1.0])]))
    return inspect_alarm(call, alarm["AlarmName"], clock=_fixed_clock(clock))


def test_window_anchored_to_state_transitioned_timestamp():
    alarm = _metric_alarm()
    alarm["StateValue"] = "OK"
    alarm["StateTransitionedTimestamp"] = "2023-11-14T20:00:00Z"
    # StateUpdatedTimestamp moves on every evaluation; it must not win.
    alarm["StateUpdatedTimestamp"] = "2023-11-14T20:55:00Z"
    alarm["Period"] = 300
    alarm["EvaluationPeriods"] = 2
    result = _anchored_run(alarm)
    assert result["ok"] is True
    window = result["value"]["window"]
    # End = StateTransitionedTimestamp; look-back =
    # (2 + ceil(240 / 300) + 1) * 300 = 1200s.
    assert window["end"] == "2023-11-14T20:00:00Z"
    assert window["start"] == "2023-11-14T19:40:00Z"
    assert window["period_s"] == 300  # the alarm's own Period
    assert any("StateTransitionedTimestamp" in g for g in result["guidance"])
    assert any("ceil(240 / Period)" in g for g in result["guidance"])


def test_window_falls_back_to_state_updated_timestamp():
    alarm = _metric_alarm()
    alarm["StateValue"] = "OK"
    alarm["StateUpdatedTimestamp"] = "2023-11-14T20:00:00Z"  # no transition ts
    result = _anchored_run(alarm)
    assert result["ok"] is True
    assert result["value"]["window"]["end"] == "2023-11-14T20:00:00Z"
    assert any(
        "alarm's StateUpdatedTimestamp" in g for g in result["guidance"]
    )


def test_wider_lookback_for_one_minute_one_period_alarm():
    alarm = _metric_alarm()
    alarm["StateValue"] = "OK"
    alarm["StateTransitionedTimestamp"] = "2023-11-14T20:00:00Z"
    alarm["Period"] = 60
    alarm["EvaluationPeriods"] = 1
    result = _anchored_run(alarm)
    window = result["value"]["window"]
    # (1 + ceil(240 / 60) + 1) * 60 = 360s (the old 3x formula gave 180s).
    assert window["end"] == "2023-11-14T20:00:00Z"
    assert window["start"] == "2023-11-14T19:54:00Z"
    assert window["expected_points_per_series"] == 6


def test_still_in_alarm_extends_window_end_to_now():
    alarm = _metric_alarm()
    alarm["StateValue"] = "ALARM"
    alarm["StateTransitionedTimestamp"] = "2023-11-14T20:00:00Z"
    alarm["Period"] = 300
    alarm["EvaluationPeriods"] = 2
    now = 1_700_000_000.0  # 2023-11-14T22:13:20Z
    result = _anchored_run(alarm, clock=now)
    assert result["ok"] is True
    window = result["value"]["window"]
    # Start still measured back from the transition; end extended to now
    # (aligned down to the last complete 300s period, so the in-progress
    # 22:10-22:15 period is excluded).
    assert window["start"] == "2023-11-14T19:40:00Z"
    assert window["end"] == "2023-11-14T22:10:00Z"
    assert any("still in ALARM" in g for g in result["guidance"])


def test_insufficient_data_alarm_anchors_window_end_to_now():
    call = ScriptedCW()
    alarm = _metric_alarm()
    alarm["StateValue"] = "INSUFFICIENT_DATA"
    alarm["StateUpdatedTimestamp"] = "2020-01-01T00:00:00Z"  # must be ignored
    alarm["StateTransitionedTimestamp"] = "2020-01-01T00:00:00Z"
    call.queue("DescribeAlarms", _describe(metric=[alarm]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", [1.0])]))
    call.queue("GetMetricData", _metric_data([_series("zs0", [1.0])]))
    result = inspect_alarm(
        call, "cpu-high", clock=_fixed_clock(1_700_030_000.0)
    )
    assert result["ok"] is True
    # End defaults to "now", not the stale state timestamps.
    assert result["value"]["window"]["end"].startswith("2023-11-15")


def _ratio_math_alarm():
    """``e1 = 100 * m1 / m2`` at 60s, 3 evaluation periods, no top-level Period."""

    def mq(id_, name):
        return {
            "Id": id_,
            "MetricStat": {
                "Metric": {
                    "Namespace": "AWS/ApplicationELB",
                    "MetricName": name,
                    "Dimensions": [{"Name": "LoadBalancer", "Value": "app/x"}],
                },
                "Period": 60,
                "Stat": "Sum",
            },
            "ReturnData": False,
        }

    return {
        "AlarmName": "ratio-alarm",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:ratio-alarm",
        "StateValue": "OK",
        "StateTransitionedTimestamp": "2023-11-14T20:00:00Z",
        "EvaluationPeriods": 3,
        "Metrics": [
            mq("m1", "HTTPCode_Target_5XX_Count"),
            mq("m2", "RequestCount"),
            {
                "Id": "e1",
                "Expression": "100 * m1 / m2",
                "Label": "ratio",
                "ReturnData": True,
            },
        ],
    }


def test_anchor_reads_period_from_metrics_for_metric_math_alarm():
    anchor = _anchor(_ratio_math_alarm(), None)
    # (3 + ceil(240 / 60) + 1) * 60 = 480s, not the 300s fallback.
    assert anchor["period"] == 60
    assert anchor["lookback_s"] == 480


def test_anchor_reads_period_from_expression_entry():
    alarm = _ratio_math_alarm()
    # Only the expression carries a period: it is still used.
    for m in alarm["Metrics"]:
        m.pop("MetricStat", None)
    alarm["Metrics"][2]["Period"] = 120
    anchor = _anchor(alarm, None)
    assert anchor["period"] == 120
    assert anchor["lookback_s"] == (3 + 2 + 1) * 120


def test_anchor_falls_back_to_300_without_any_period():
    alarm = {"StateValue": "OK", "EvaluationPeriods": 3, "Metrics": [{}]}
    anchor = _anchor(alarm, None)
    assert anchor["period"] == 300
    assert anchor["lookback_s"] is None


def test_metric_math_alarm_window_and_series_use_metrics_period():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_ratio_math_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    sibling = _lm_entry(
        "HTTPCode_ELB_5XX_Count", [{"Name": "LoadBalancer", "Value": "app/x"}]
    )
    # Dimension enumeration for m1 and m2, then the error-rate sibling scan.
    call.queue("ListMetrics", _list_metrics([]))
    call.queue("ListMetrics", _list_metrics([]))
    call.queue("ListMetrics", _list_metrics([sibling]))
    call.queue(
        "GetMetricData",
        _metric_data(
            [
                _series("m1", [1.0], period=60),
                _series("m2", [100.0], period=60),
                _series("e1", [1.0], period=60),
            ]
        ),
    )
    call.queue(
        "GetMetricData", _metric_data([_series("zs0", [1.0], period=60)])
    )
    result = inspect_alarm(
        call,
        "ratio-alarm",
        clock=_fixed_clock(),
        include_related_metrics=True,
    )
    assert result["ok"] is True
    window = result["value"]["window"]
    # Look-back from the 20:00 transition = 480s at the Metrics[] period.
    assert window["period_s"] == 60
    assert window["end"] == "2023-11-14T20:00:00Z"
    assert window["start"] == "2023-11-14T19:52:00Z"
    # The related-metric query is issued at the same 60s period.
    gmd = [p for op, p in call.calls if op == "GetMetricData"]
    assert len(gmd) == 2
    assert {
        q["MetricStat"]["Period"] for q in gmd[1]["MetricDataQueries"]
    } == {60}
    (related,) = result["value"]["related_metrics"]
    assert related["metric_name"] == "HTTPCode_ELB_5XX_Count"
    assert related["role"] == "metric_sibling"


# ------------------------- ITEM 2: pin by default / --include-related-metrics


def test_pinned_dimensions_by_default_no_related_metrics():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", [1.0])]))
    # include_related_metrics omitted -> default (no enumeration).
    result = inspect_alarm(
        call,
        "cpu-high",
        start_time="2023-11-14T18:00:00Z",
        end_time="2023-11-14T21:00:00Z",
        clock=_fixed_clock(),
    )
    assert result["ok"] is True
    assert "ListMetrics" not in call.ops()  # no enumeration
    # The alarm's metric is fetched once (original_queries), not twice.
    assert call.ops().count("GetMetricData") == 1
    assert result["value"]["related_metrics"] == []
    (orig,) = result["value"]["original_queries"]
    assert orig["query"]["MetricStat"]["Metric"]["Dimensions"] == [
        {"Name": "InstanceId", "Value": "i-1"}
    ]
    assert result["value"]["summary"]["series_with_data"] == 1


def test_include_related_metrics_flag_fetches_only_siblings():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}],
                },
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-2"}],
                },
            ]
        ),
    )
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", [1.0])]))
    call.queue(
        "GetMetricData",
        _metric_data([_series("zs0", [1.0]), _series("zs1", [2.0])]),
    )
    result = inspect_alarm(
        call,
        "cpu-high",
        start_time="2023-11-14T18:00:00Z",
        end_time="2023-11-14T21:00:00Z",
        clock=_fixed_clock(),
        include_related_metrics=True,
    )
    assert result["ok"] is True
    assert "ListMetrics" in call.ops()
    related = result["value"]["related_metrics"]
    # Only the sibling i-2; the alarm's own i-1 stays in original_queries.
    assert len(related) == 1
    assert related[0]["role"] == "dimension_sibling"
    assert related[0]["dimensions"] == [{"Name": "InstanceId", "Value": "i-2"}]
    gmd = [p for op, p in call.calls if op == "GetMetricData"]
    assert len(gmd) == 2
    sibling_dims = [
        q["MetricStat"]["Metric"]["Dimensions"]
        for q in gmd[1]["MetricDataQueries"]
    ]
    assert sibling_dims == [[{"Name": "InstanceId", "Value": "i-2"}]]


# --------------------------------------------- ITEM 4: unsupported alarm types


def test_unsupported_promql_alarm_type_is_detected():
    call = ScriptedCW()
    promql = {
        "AlarmName": "promql-alarm",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:promql-alarm",
        "StateValue": "ALARM",
        # PromQL is detected by EvaluationCriteria.PromQLCriteria, not by the
        # shape of an Expression (an Expression-only alarm is metric-math or
        # Metrics Insights and is replayed).
        "EvaluationCriteria": {
            "PromQLCriteria": {"Query": "rate(http_requests_total[5m]) > 1"}
        },
        "Metrics": [
            {
                "Id": "q1",
                "Expression": "rate(http_requests_total[5m])",
                "Period": 60,
            }
        ],
    }
    call.queue("DescribeAlarms", _describe(metric=[promql]))
    result = _run(call, alarm_name="promql-alarm")
    assert result["ok"] is False
    assert result["code"] == "UNSUPPORTED_ALARM_TYPE"
    assert result["value"]["raw_metrics"]  # raw config attached for triage
    assert "GetMetricData" not in call.ops()  # bailed before any data call


def test_unsupported_log_alarm_type_is_detected():
    call = ScriptedCW()
    log_alarm = {
        "AlarmName": "log-alarm",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:log-alarm",
        "StateValue": "ALARM",
        "Metrics": [
            {"Id": "q1", "Period": 60}
        ],  # no MetricStat, no Expression
    }
    call.queue("DescribeAlarms", _describe(metric=[log_alarm]))
    result = _run(call, alarm_name="log-alarm")
    assert result["ok"] is False
    assert result["code"] == "UNSUPPORTED_ALARM_TYPE"
    assert "Log" in result["value"]["detected_type"]


def test_promql_alarm_with_evaluation_criteria_is_unsupported():
    call = ScriptedCW()
    promql = {
        "AlarmName": "promql-crit",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:promql-crit",
        "StateValue": "ALARM",
        # PromQL alarms carry no MetricName and no Metrics at all.
        "EvaluationCriteria": {
            "PromQLCriteria": {"Query": "rate(http_requests_total[5m]) > 1"}
        },
    }
    call.queue("DescribeAlarms", _describe(metric=[promql]))
    result = _run(call, alarm_name="promql-crit")
    assert result["ok"] is False
    assert result["code"] == "UNSUPPORTED_ALARM_TYPE"
    assert "PromQL alarms are not supported" in result["error"]
    assert "PromQL" in result["value"]["detected_type"]
    assert result["value"]["raw_evaluation_criteria"]["PromQLCriteria"]
    assert "GetMetricData" not in call.ops()
    assert "DescribeAlarmHistory" not in call.ops()


def test_alarm_with_no_metric_name_and_no_metrics_is_unsupported():
    call = ScriptedCW()
    bare = {
        "AlarmName": "bare",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:bare",
        "StateValue": "OK",
        "Period": 60,
        "EvaluationPeriods": 1,
    }
    call.queue("DescribeAlarms", _describe(metric=[bare]))
    result = _run(call, alarm_name="bare")
    assert result["ok"] is False
    assert result["code"] == "UNSUPPORTED_ALARM_TYPE"
    assert "no MetricName and no Metrics" in result["value"]["detected_type"]
    assert "GetMetricData" not in call.ops()


# --------------------------------------------- ITEM 5: exact match by default


def test_exact_match_required_by_default_lists_candidates():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe())  # exact miss
    call.queue(
        "DescribeAlarms",
        _describe(metric=[_metric_alarm("cpu-high-1")]),  # prefix candidate
    )
    result = inspect_alarm(
        call,
        "cpu-high",
        start_time="2023-11-14T18:00:00Z",
        end_time="2023-11-14T21:00:00Z",
        clock=_fixed_clock(),
    )
    assert result["ok"] is False
    assert result["code"] == "NOT_FOUND"
    assert any("cpu-high-1" in g for g in result["guidance"])
    assert any("--fuzzy" in g for g in result["guidance"])
    assert "GetMetricData" not in call.ops()


# --------------------------------------------- ITEM 6: AccountId preserved


def test_account_id_preserved_in_get_metric_data():
    call = ScriptedCW()
    math_alarm = {
        "AlarmName": "xacct",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:xacct",
        "StateValue": "ALARM",
        "Metrics": [
            {
                "Id": "m1",
                "AccountId": "222233334444",
                "MetricStat": {
                    "Metric": {
                        "Namespace": "AWS/EC2",
                        "MetricName": "CPUUtilization",
                        "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}],
                    },
                    "Period": 300,
                    "Stat": "Average",
                },
            }
        ],
    }
    call.queue("DescribeAlarms", _describe(metric=[math_alarm]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-2"}],
                }
            ]
        ),
    )
    call.queue("GetMetricData", _metric_data([_series("m1", [1.0])]))
    call.queue("GetMetricData", _metric_data([_series("zs0", [1.0])]))
    result = _run(call, alarm_name="xacct")
    assert result["ok"] is True
    gmd = [params for op, params in call.calls if op == "GetMetricData"]
    # Replay (original) query carries the alarm's AccountId...
    assert gmd[0]["MetricDataQueries"][0]["AccountId"] == "222233334444"
    # ...and so does the related-metric query.
    assert gmd[1]["MetricDataQueries"][0]["AccountId"] == "222233334444"


# --------------------------------------------- ITEM 7: tail truncation


def test_per_series_truncation_keeps_tail_newest():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "ListMetrics",
        _list_metrics(
            [
                {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-2"}],
                }
            ]
        ),
    )
    many = [float(i) for i in range(12)]
    call.queue("GetMetricData", _metric_data([_series("alarm_metric", many)]))
    call.queue("GetMetricData", _metric_data([_series("zs0", many)]))
    result = _run(call, period_s=300, max_datapoints=5)
    dps = result["value"]["related_metrics"][0]["datapoints"]
    assert len(dps) == 5
    # Tail (most recent) kept, not the head.
    assert [v for _, v in dps] == [7.0, 8.0, 9.0, 10.0, 11.0]


# --------------------------------------------- ITEM 3: composite child parsing


def test_composite_children_handle_parens_and_arns():
    call = ScriptedCW()
    rule = (
        'ALARM("weird-)-name") OR '
        'OK("arn:aws:cloudwatch:us-east-1:1:alarm:child-b") OR '
        "INSUFFICIENT_DATA(plain-child)"
    )
    composite = {
        "AlarmName": "parent",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:parent",
        "StateValue": "ALARM",
        "AlarmRule": rule,
    }
    call.queue("DescribeAlarms", _describe(composite=[composite]))
    call.queue("DescribeAlarmHistory", _history())
    result = _run(call, alarm_name="parent")
    assert result["ok"] is True
    assert result["value"]["target"]["child_alarms"] == [
        "weird-)-name",
        "arn:aws:cloudwatch:us-east-1:1:alarm:child-b",
        "plain-child",
    ]
    assert "GetMetricData" not in call.ops()


def _composite_run(rule):
    call = ScriptedCW()
    composite = {
        "AlarmName": "parent",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:parent",
        "StateValue": "ALARM",
        "AlarmRule": rule,
    }
    call.queue("DescribeAlarms", _describe(composite=[composite]))
    call.queue("DescribeAlarmHistory", _history())
    return _run(call, alarm_name="parent")


def test_composite_children_parse_at_least():
    rule = (
        'ALARM(a) AND AT_LEAST(2, ALARM, (d, "e", '
        '"arn:aws:cloudwatch:us-east-1:1:alarm:f")) OR '
        "AT_LEAST(50%, NOT_OK, (g ,h))"
    )
    result = _composite_run(rule)
    assert result["ok"] is True
    assert result["value"]["target"]["child_alarms"] == [
        "a",
        "d",
        "e",
        "arn:aws:cloudwatch:us-east-1:1:alarm:f",
        "g",
        "h",
    ]
    # An ARN child triggers the re-run hint.
    assert any("':alarm:'" in g for g in result["guidance"])


def test_composite_children_handle_escaped_quotes():
    rule = 'ALARM("say \\"hi\\" (x)") OR AT_LEAST(1, OK, ("q\\"uote", plain))'
    result = _composite_run(rule)
    assert result["value"]["target"]["child_alarms"] == [
        'say "hi" (x)',
        'q"uote',
        "plain",
    ]
    # No ARN children -> no ARN hint.
    assert not any("':alarm:'" in g for g in result["guidance"])


@pytest.mark.parametrize(
    "rule, expected",
    [
        ('ALARM ("a")', ["a"]),
        ('ALARM\n("a")', ["a"]),
        ('OK   (x) OR INSUFFICIENT_DATA ( "y" )', ["x", "y"]),
        ('AT_LEAST (2, ALARM, ("a", "b"))', ["a", "b"]),
    ],
)
def test_composite_children_allow_whitespace_before_paren(rule, expected):
    assert _composite_children(rule) == expected


def test_composite_children_keep_non_quote_backslashes_literal():
    # The rule syntax has one escape (\"); any other backslash is literal.
    assert _composite_children(r'ALARM("a\\b")') == [r"a\\b"]
    assert _composite_children(r'ALARM("a\b")') == [r"a\b"]
    assert _composite_children(r'ALARM("a\"b")') == ['a"b']


# --------------------------------------------- metric-math ReturnData


def _math_alarm(**extra):
    return {
        "AlarmName": "math-alarm",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:math-alarm",
        "StateValue": "OK",
        "Metrics": [
            {
                "Id": "m1",
                "MetricStat": {
                    "Metric": {
                        "Namespace": "AWS/EC2",
                        "MetricName": "CPUUtilization",
                        "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}],
                    },
                    "Period": 300,
                    "Stat": "Average",
                },
                "ReturnData": False,
            },
            {
                "Id": "e1",
                "Expression": "m1/100",
                "Label": "ratio",
                "ReturnData": True,
            },
        ],
        **extra,
    }


def _run_math(alarm):
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[alarm]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "GetMetricData",
        _metric_data([_series("m1", [50.0]), _series("e1", [0.5])]),
    )
    result = _run(call, alarm_name="math-alarm", include_related_metrics=False)
    assert result["ok"] is True
    return call, result


def test_metric_math_preserves_return_data_and_marks_evaluated():
    call, result = _run_math(_math_alarm())
    # GetMetricData is still asked to return every query.
    sent = next(p for op, p in call.calls if op == "GetMetricData")
    by_id = {q["Id"]: q for q in sent["MetricDataQueries"]}
    assert by_id["m1"]["ReturnData"] is True
    assert by_id["e1"]["ReturnData"] is True
    assert all("evaluated" not in q for q in sent["MetricDataQueries"])
    # The output keeps the alarm's own ReturnData and flags the evaluated one.
    out = {q["id"]: q for q in result["value"]["original_queries"]}
    assert out["m1"]["query"]["ReturnData"] is False
    assert out["e1"]["query"]["ReturnData"] is True
    assert out["e1"]["evaluated"] is True
    assert "evaluated" not in out["m1"]


def test_metric_math_threshold_metric_id_is_evaluated():
    alarm = _math_alarm(ThresholdMetricId="m1")
    _, result = _run_math(alarm)
    out = {q["id"]: q for q in result["value"]["original_queries"]}
    assert out["m1"]["evaluated"] is True
    assert "evaluated" not in out["e1"]


def test_single_metric_alarm_query_is_evaluated():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    result = _run(call, include_related_metrics=False)
    (orig,) = result["value"]["original_queries"]
    assert orig["evaluated"] is True


# --------------------------------------------- history call shaping


def test_composite_alarm_history_requests_composite_alarm_type():
    call = ScriptedCW()
    composite = {
        "AlarmName": "parent",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:parent",
        "StateValue": "ALARM",
        "AlarmRule": 'ALARM("a")',
    }
    call.queue("DescribeAlarms", _describe(composite=[composite]))
    call.queue("DescribeAlarmHistory", _history())
    _run(call, alarm_name="parent")
    params = next(p for op, p in call.calls if op == "DescribeAlarmHistory")
    assert params["AlarmTypes"] == ["CompositeAlarm"]


def test_metric_alarm_history_omits_alarm_types():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_metric_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    _run(call, include_related_metrics=False)
    params = next(p for op, p in call.calls if op == "DescribeAlarmHistory")
    assert "AlarmTypes" not in params


def test_history_skipped_when_last_transition_precedes_window():
    call = ScriptedCW()
    alarm = _metric_alarm()
    alarm["StateTransitionedTimestamp"] = "2023-11-01T00:00:00Z"
    call.queue("DescribeAlarms", _describe(metric=[alarm]))
    result = _run(call, include_related_metrics=False)
    assert result["ok"] is True
    assert "DescribeAlarmHistory" not in call.ops()
    history = result["value"]["state_history"]
    assert history["transitions"] == []
    assert history["count"] == 0
    assert history["is_exhaustive"] is True
    assert history["skipped"] is True
    assert "StateTransitionedTimestamp" in history["skipped_reason"]


def test_history_not_skipped_on_state_updated_timestamp_alone():
    # Only StateTransitionedTimestamp gates the skip; an old
    # StateUpdatedTimestamp must not suppress the history read.
    call = ScriptedCW()
    alarm = _metric_alarm()
    alarm["StateUpdatedTimestamp"] = "2023-11-01T00:00:00Z"
    call.queue("DescribeAlarms", _describe(metric=[alarm]))
    call.queue("DescribeAlarmHistory", _history())
    _run(call, include_related_metrics=False)
    assert "DescribeAlarmHistory" in call.ops()


# --------------------------------------------- Metrics Insights alarms

_MI_QUERY = 'SELECT MAX(CPUUtilization) FROM "AWS/EC2" GROUP BY InstanceId'


def _mi_alarm(**extra):
    return {
        "AlarmName": "mi-alarm",
        "AlarmArn": "arn:aws:cloudwatch:us-east-1:1:alarm:mi-alarm",
        "StateValue": "OK",
        "EvaluationPeriods": 1,
        # A Metrics Insights alarm: one Expression entry, no MetricStat.
        "Metrics": [
            {
                "Id": "q1",
                "Expression": _MI_QUERY,
                "Period": 300,
                "Label": "max-cpu",
                "ReturnData": True,
            }
        ],
        **extra,
    }


def test_metrics_insights_alarm_replays_expression():
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_mi_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue("GetMetricData", _metric_data([_series("q1", [42.0])]))
    result = _run(call, alarm_name="mi-alarm", include_related_metrics=False)
    assert result["ok"] is True
    # The SELECT query is replayed through GetMetricData as-is.
    (sent,) = [p for op, p in call.calls if op == "GetMetricData"]
    (q,) = sent["MetricDataQueries"]
    assert q["Id"] == "q1"
    assert q["Expression"] == _MI_QUERY
    assert q["Period"] == 300
    assert q["ReturnData"] is True
    assert "MetricStat" not in q
    (orig,) = result["value"]["original_queries"]
    assert orig["query"]["Expression"] == _MI_QUERY
    assert orig["role"] == "expression"
    assert orig["evaluated"] is True
    assert orig["datapoint_count"] == 1


def test_metrics_insights_alarm_related_metrics_is_empty():
    # No MetricStat means no dimensions to enumerate siblings from; the sweep
    # must not crash and returns no related metrics.
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[_mi_alarm()]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue("GetMetricData", _metric_data([_series("q1", [42.0])]))
    result = _run(call, alarm_name="mi-alarm", include_related_metrics=True)
    assert result["ok"] is True
    assert result["value"]["related_metrics"] == []
    assert "ListMetrics" not in call.ops()
    assert call.ops().count("GetMetricData") == 1


@pytest.mark.parametrize(
    "expression, label",
    [(_MI_QUERY, "Metrics Insights"), ("m1/100", "metric-math")],
)
def test_entry_without_metric_stat_or_expression_is_unsupported(
    expression, label
):
    alarm = _mi_alarm()
    alarm["Metrics"][0]["Expression"] = expression
    alarm["Metrics"].append({"Id": "x1", "Period": 300})  # neither
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[alarm]))
    result = _run(call, alarm_name="mi-alarm")
    assert result["ok"] is False
    assert result["code"] == "UNSUPPORTED_ALARM_TYPE"
    assert result["value"]["detected_type"].startswith(label)
    assert "GetMetricData" not in call.ops()


# --------------------------------------------- window ending at now


def test_window_ending_at_now_excludes_in_progress_period():
    # INSUFFICIENT_DATA -> the window ends at now (06:33:20Z). The in-progress
    # 06:30-06:35 period has no data yet; it must not count as a trailing gap.
    now = 1_700_030_000
    alarm = _metric_alarm()
    alarm["StateValue"] = "INSUFFICIENT_DATA"
    alarm["Period"] = 300
    alarm["EvaluationPeriods"] = 1
    last_complete = now - now % 300 - 300  # 06:25:00Z, one period ago
    call = ScriptedCW()
    call.queue("DescribeAlarms", _describe(metric=[alarm]))
    call.queue("DescribeAlarmHistory", _history())
    call.queue(
        "GetMetricData",
        _metric_data(
            [
                _series(
                    "alarm_metric", [1.0, 2.0, 3.0], start=last_complete - 600
                )
            ]
        ),
    )
    result = inspect_alarm(call, "cpu-high", clock=_fixed_clock(float(now)))
    assert result["ok"] is True
    assert result["value"]["window"]["end"] == "2023-11-15T06:30:00Z"
    (orig,) = result["value"]["original_queries"]
    assert orig["last_datapoint"] == "2023-11-15T06:25:00Z"
    assert orig["trailing_missing_count"] == 0
    assert result["value"]["summary"]["series_stopped_reporting"] == []
    assert any("In-progress period" in g for g in result["guidance"])


def test_explicit_end_time_still_rounds_up():
    # An explicit --end-time keeps the period containing it in the window.
    w = _window(None, "2023-11-14T20:02:00Z", 300, 1_700_030_000.0)
    assert w["end"] == "2023-11-14T20:05:00Z"
