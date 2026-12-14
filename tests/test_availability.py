"""Monthly availability extract (backlog item 5).

Exercises the inline Lambda in OutputModule/S3ExtractModule.yaml
(AvailabilityFunction) with boto3 mocked, plus parity checks against the issue/
service extract so both outputs keep using the same services_in_use.csv rules.
Times are UTC, naive datetimes, matching the Lambda.
"""
import csv
import io
import pathlib
from datetime import datetime
from unittest import mock

import pytest

from conftest import load_inline_lambda, load_template

TEMPLATE = "OutputModule/S3ExtractModule.yaml"
SRC_DIR = pathlib.Path(__file__).resolve().parents[1] / "src"
REF_KEY = "DataCollection-metadata/ReferenceOds/ServicesInUse/services_in_use.csv"


@pytest.fixture(scope="module")
def av():
    module, _ = load_inline_lambda(TEMPLATE, "AvailabilityFunction")
    return module


@pytest.fixture(scope="module")
def extract():
    module, _ = load_inline_lambda(TEMPLATE, "S3ExtractFunction")
    return module


def dt(y, mo, d, h=0, mi=0, s=0):
    return datetime(y, mo, d, h, mi, s)


NOW = dt(2026, 11, 24, 18, 0)  # after October 2026, inside November
SQS = {"key": "SQS", "name": "Simple Queue Service"}
DS = {"key": "DIRECTORYSERVICE", "name": "Directory Service"}


def ev(av, key, region, start, end, arn="arn:1"):
    return {"key": key, "region": region, "start": start, "end": end, "arn": arn}


def one(rows, key, region):
    got = [r for r in rows if r["service_key"] == key and r["region"] == region]
    assert len(got) == 1, got
    return got[0]


# --- the worked examples from the backlog item -----------------------------

def test_no_events_is_full_october_2026(av):
    rows = av.build_rows("2026-10", [SQS], ["ap-southeast-2"], [], NOW)
    r = rows[0]
    assert r["period_minutes"] == 31 * 24 * 60 == 44640
    assert r["minutes_impacted"] == 0
    assert r["minutes_available"] == 44640
    assert r["availability_pct"] == "100.0000"
    assert r["month_complete"] == "Y"
    assert r["basis"] == "health_event_window"


def test_34_minute_event_in_sydney_gives_44606(av):
    events = [ev(av, "DIRECTORYSERVICE", "ap-southeast-2", dt(2026, 10, 7, 3, 0), dt(2026, 10, 7, 3, 34))]
    rows = av.build_rows("2026-10", [SQS, DS], ["ap-southeast-2"], events, NOW)
    assert one(rows, "DIRECTORYSERVICE", "ap-southeast-2")["minutes_available"] == 44606
    assert one(rows, "SQS", "ap-southeast-2")["minutes_available"] == 44640
    assert one(rows, "DIRECTORYSERVICE", "ap-southeast-2")["event_count"] == 1


# --- window clipping --------------------------------------------------------

def test_event_spanning_month_boundary_counts_only_in_month_part(av):
    events = [ev(av, "SQS", "ap-southeast-2", dt(2026, 9, 30, 23, 50), dt(2026, 10, 1, 0, 10))]
    sep = av.build_rows("2026-09", [SQS], ["ap-southeast-2"], events, NOW)[0]
    octo = av.build_rows("2026-10", [SQS], ["ap-southeast-2"], events, NOW)[0]
    assert sep["minutes_impacted"] == 10 and sep["period_minutes"] == 30 * 1440
    assert octo["minutes_impacted"] == 10 and octo["period_minutes"] == 44640


def test_event_outside_month_is_ignored(av):
    events = [ev(av, "SQS", "ap-southeast-2", dt(2026, 9, 1), dt(2026, 9, 2))]
    r = av.build_rows("2026-10", [SQS], ["ap-southeast-2"], events, NOW)[0]
    assert r["minutes_available"] == 44640 and r["event_count"] == 0


@pytest.mark.parametrize("month,minutes", [
    ("2024-02", 29 * 1440), ("2025-02", 28 * 1440), ("2026-12", 31 * 1440), ("2026-04", 30 * 1440)])
def test_period_minutes_follow_calendar(av, month, minutes):
    r = av.build_rows(month, [SQS], ["ap-southeast-2"], [], dt(2027, 1, 5))[0]
    assert r["period_minutes"] == minutes == r["minutes_available"]


# --- overlap and de-duplication ---------------------------------------------

def test_overlapping_events_are_merged_not_summed(av):
    events = [
        ev(av, "SQS", "ap-southeast-2", dt(2026, 10, 5, 10, 0), dt(2026, 10, 5, 10, 20), "a"),
        ev(av, "SQS", "ap-southeast-2", dt(2026, 10, 5, 10, 10), dt(2026, 10, 5, 10, 40), "b"),
    ]
    r = av.build_rows("2026-10", [SQS], ["ap-southeast-2"], events, NOW)[0]
    assert r["minutes_impacted"] == 40 and r["event_count"] == 2


def test_adjacent_events_add_up(av):
    events = [
        ev(av, "SQS", "ap-southeast-2", dt(2026, 10, 5, 10, 0), dt(2026, 10, 5, 10, 20), "a"),
        ev(av, "SQS", "ap-southeast-2", dt(2026, 10, 5, 10, 20), dt(2026, 10, 5, 10, 50), "b"),
    ]
    assert av.build_rows("2026-10", [SQS], ["ap-southeast-2"], events, NOW)[0]["minutes_impacted"] == 50


def test_same_event_reported_for_many_accounts_counts_once(av):
    e = ev(av, "SQS", "ap-southeast-2", dt(2026, 10, 5, 10, 0), dt(2026, 10, 5, 10, 30), "arn:same")
    r = av.build_rows("2026-10", [SQS], ["ap-southeast-2"], [dict(e), dict(e), dict(e)], NOW)[0]
    assert r["minutes_impacted"] == 30 and r["event_count"] == 1


def test_rounding_happens_once_on_the_merged_total(av):
    # two 40-second events: per-event rounding would give 2 minutes, merged 80s gives 1
    events = [
        ev(av, "SQS", "ap-southeast-2", dt(2026, 10, 5, 10, 0, 0), dt(2026, 10, 5, 10, 0, 40), "a"),
        ev(av, "SQS", "ap-southeast-2", dt(2026, 10, 6, 10, 0, 0), dt(2026, 10, 6, 10, 0, 40), "b"),
    ]
    assert av.build_rows("2026-10", [SQS], ["ap-southeast-2"], events, NOW)[0]["minutes_impacted"] == 1
    # a single 40s event rounds up on its own (40s -> 1 minute)
    assert av.build_rows("2026-10", [SQS], ["ap-southeast-2"], events[:1], NOW)[0]["minutes_impacted"] == 1
    # three of them total 120s -> 2 minutes, where per-event rounding would give 3
    three = events + [ev(av, "SQS", "ap-southeast-2", dt(2026, 10, 7, 10, 0, 0), dt(2026, 10, 7, 10, 0, 40), "c")]
    assert av.build_rows("2026-10", [SQS], ["ap-southeast-2"], three, NOW)[0]["minutes_impacted"] == 2


# --- regions -----------------------------------------------------------------

def test_regional_event_only_hits_its_region(av):
    events = [ev(av, "SQS", "us-east-1", dt(2026, 10, 5), dt(2026, 10, 5, 1))]
    rows = av.build_rows("2026-10", [SQS], ["ap-southeast-2", "us-east-1"], events, NOW)
    assert one(rows, "SQS", "ap-southeast-2")["minutes_impacted"] == 0
    assert one(rows, "SQS", "us-east-1")["minutes_impacted"] == 60


def test_global_region_event_on_a_regional_service_reduces_every_region_row(av):
    events = [ev(av, "SQS", "global", dt(2026, 10, 5), dt(2026, 10, 5, 0, 15))]
    rows = av.build_rows("2026-10", [SQS], ["ap-southeast-2", "us-east-1"], events, NOW)
    assert [r["minutes_impacted"] for r in rows] == [15, 15]


ROUTE53 = {"key": "ROUTE53", "name": "Route 53"}
CLOUDFRONT = {"key": "CLOUDFRONT", "name": "CloudFront"}


def test_regional_service_never_gets_a_global_row(av):
    rows = av.build_rows("2026-10", [SQS], ["ap-southeast-2", "global"], [], NOW)
    assert [r["region"] for r in rows] == ["ap-southeast-2"]


def test_global_service_gets_one_global_row_and_no_regional_rows(av):
    rows = av.build_rows("2026-10", [ROUTE53, SQS], ["ap-southeast-2", "global"], [], NOW)
    assert [(r["service_key"], r["region"]) for r in rows] == [("ROUTE53", "global"), ("SQS", "ap-southeast-2")]
    assert rows[0]["minutes_available"] == 44640


def test_global_service_row_counts_only_events_health_reports_as_global(av):
    events = [
        ev(av, "ROUTE53", "global", dt(2026, 10, 5, 0, 0), dt(2026, 10, 5, 0, 10), "a"),
        # a regional event that merely lists the service (open since March, like the real data)
        ev(av, "ROUTE53", "me-central-1", dt(2026, 3, 1), None, "b"),
        ev(av, "ROUTE53", "us-east-1", dt(2026, 10, 6, 0, 0), dt(2026, 10, 6, 0, 5), "c"),
    ]
    rows = av.build_rows("2026-10", [ROUTE53, CLOUDFRONT], ["ap-southeast-2", "global"], events, NOW)
    r53 = one(rows, "ROUTE53", "global")
    assert (r53["minutes_impacted"], r53["event_count"], r53["open_event_count"]) == (10, 1, 0)
    assert one(rows, "CLOUDFRONT", "global")["minutes_impacted"] == 0


ME_EVENTS = [
    {"service": "Route 53", "service_status": "affected", "region": "me-central-1", "event_arn": "x",
     "start_time": "2026-03-01 23:51:25.000", "end_time": ""},
    {"service": "Route 53", "service_status": "affected", "region": "me-south-1", "event_arn": "y",
     "start_time": "2026-03-02 16:56:27.000", "end_time": ""},
    {"service": "SQS", "service_status": "single", "region": "me-south-1", "event_arn": "z",
     "start_time": "2026-03-02 16:56:27.000", "end_time": ""}]
ROUTE53_SQS_REF = [{"service_key": "ROUTE53", "service_name": "Route 53", "in_use": "Y"},
                   {"service_key": "SQS", "service_name": "SQS", "in_use": "Y"}]


def test_events_from_regions_outside_region_scope_are_dropped(av):
    out, s3 = _run_handler(av, ROUTE53_SQS_REF, ME_EVENTS, [])
    assert out["events_dropped_by_region_scope"] == {"me-central-1": 1, "me-south-1": 2}
    assert out["global_service_events_in_other_regions_not_counted"] == []
    rows = {r["service_key"]: r for r in _latest(s3)}
    assert rows["ROUTE53"]["minutes_available"] == "44640" and rows["ROUTE53"]["open_event_count"] == "0"
    assert rows["SQS"]["minutes_available"] == "44640" and rows["SQS"]["event_count"] == "0"


def test_with_empty_region_scope_nothing_is_dropped_and_excluded_global_events_are_listed(av):
    out, s3 = _run_handler(av, ROUTE53_SQS_REF, ME_EVENTS, [], region_scope=())
    assert out["events_dropped_by_region_scope"] == {}
    assert out["global_service_events_in_other_regions_not_counted"] == ["ROUTE53:me-central-1", "ROUTE53:me-south-1"]
    rows = {r["service_key"]: r for r in _latest(s3)}
    assert rows["ROUTE53"]["region"] == "global" and rows["ROUTE53"]["minutes_impacted"] == "0"
    assert rows["SQS"]["region"] == "all" and rows["SQS"]["open_event_count"] == "1"


def test_global_region_events_are_dropped_too_when_global_is_not_in_scope(av):
    comp = [{"service": "SQS", "service_status": "single", "region": "global", "event_arn": "g",
             "start_time": "2026-10-07 03:00:00.000", "end_time": "2026-10-07 03:10:00.000"}]
    out, s3 = _run_handler(av, ROUTE53_SQS_REF, comp, [], region_scope=("ap-southeast-2",))
    assert out["events_dropped_by_region_scope"] == {"global": 1}
    rows = {r["service_key"]: r for r in _latest(s3)}
    assert "ROUTE53" not in rows and out["services_without_rows"] == ["ROUTE53"]
    assert rows["SQS"]["minutes_impacted"] == "0"


def test_apply_region_scope_keeps_in_scope_regions_only(av):
    evs = [ev(av, "SQS", r, dt(2026, 10, 1), dt(2026, 10, 2), "a" + r) for r in ("ap-southeast-2", "global", "us-east-1")]
    kept, dropped = av.apply_region_scope(evs, ["ap-southeast-2", "global"])
    assert [e["region"] for e in kept] == ["ap-southeast-2", "global"] and dropped == {"us-east-1": 1}
    assert av.apply_region_scope(evs, []) == (evs, {})


def test_global_service_has_a_row_only_when_global_is_in_region_scope(av):
    assert [r["region"] for r in av.build_rows("2026-10", [ROUTE53], [], [], NOW)] == ["global"]
    assert [r["region"] for r in av.build_rows("2026-10", [ROUTE53], ["ap-southeast-2", "global"], [], NOW)] == ["global"]
    # global is not an in-scope region, so a global service is out of scope: no row
    assert av.build_rows("2026-10", [ROUTE53], ["ap-southeast-2"], [], NOW) == []


def test_global_services_are_keyed_the_way_canon_keys_them(av):
    assert av.GLOBAL_SERVICES == {"ROUTE53", "CLOUDFRONT", "IAM", "BILLING"}
    for name in ("Route 53", "Amazon Route 53", "CloudFront", "AWS IAM", "IAM", "Billing"):
        assert av.canon(name) in av.GLOBAL_SERVICES, name
    assert av.canon("Simple Queue Service") not in av.GLOBAL_SERVICES


def test_empty_region_scope_falls_back_to_one_all_row(av):
    events = [
        ev(av, "SQS", "ap-southeast-2", dt(2026, 10, 5, 0, 0), dt(2026, 10, 5, 0, 10), "a"),
        ev(av, "SQS", "us-east-1", dt(2026, 10, 6, 0, 0), dt(2026, 10, 6, 0, 5), "b"),
    ]
    rows = av.build_rows("2026-10", [SQS], [], events, NOW)
    assert len(rows) == 1 and rows[0]["region"] == "all" and rows[0]["minutes_impacted"] == 15
    both = av.build_rows("2026-10", [ROUTE53, SQS], [], events, NOW)
    assert [(r["service_key"], r["region"]) for r in both] == [("ROUTE53", "global"), ("SQS", "all")]


# --- open events and the current month ---------------------------------------

def test_open_event_in_closed_month_runs_to_month_end_and_is_flagged(av):
    events = [ev(av, "SQS", "ap-southeast-2", dt(2026, 10, 31, 12, 0), None)]
    r = av.build_rows("2026-10", [SQS], ["ap-southeast-2"], events, NOW)[0]
    assert r["minutes_impacted"] == 12 * 60
    assert r["open_event_count"] == 1 and r["month_complete"] == "Y"


def test_current_month_is_month_to_date(av):
    now = dt(2026, 11, 10, 6, 30)
    events = [ev(av, "SQS", "ap-southeast-2", dt(2026, 11, 10, 6, 0), None)]
    r = av.build_rows("2026-11", [SQS], ["ap-southeast-2"], events, now)[0]
    assert r["month_complete"] == "N"
    assert r["period_minutes"] == 9 * 1440 + 6 * 60 + 30
    assert r["minutes_impacted"] == 30 and r["open_event_count"] == 1
    assert r["minutes_available"] == r["period_minutes"] - 30


def test_closed_event_ending_after_now_is_capped_at_now(av):
    now = dt(2026, 11, 10, 6, 30)
    events = [ev(av, "SQS", "ap-southeast-2", dt(2026, 11, 10, 6, 0), dt(2026, 11, 10, 9, 0))]
    assert av.build_rows("2026-11", [SQS], ["ap-southeast-2"], events, now)[0]["minutes_impacted"] == 30


def test_future_month_is_rejected(av):
    with pytest.raises(ValueError):
        av.build_rows("2027-01", [SQS], ["ap-southeast-2"], [], NOW)


# --- event rows -> events (service naming shared with the extract) ------------

def test_long_names_from_multiple_services_events_map_to_same_key(av):
    rows = [
        {"service": "Simple Queue Service", "region": "AP-SOUTHEAST-2", "event_arn": "m1",
         "start_time": "2026-10-05 10:00:00.000", "end_time": "2026-10-05 10:30:00.000"},
        {"service": "SQS", "region": "ap-southeast-2", "event_arn": "m2",
         "start_time": "2026-10-20 10:00:00.000", "end_time": ""},
    ]
    events, bad = av.prepare_events(rows)
    assert bad == 0 and {e["key"] for e in events} == {"SQS"}
    assert events[0]["region"] == "ap-southeast-2" and events[1]["end"] is None


def test_multiple_services_event_hits_each_component(av):
    rows = [{"service": s, "region": "ap-southeast-2", "event_arn": "m1",
             "start_time": "2026-10-05 10:00:00", "end_time": "2026-10-05 10:10:00"}
            for s in ("Simple Queue Service", "Directory Service")]
    events, _ = av.prepare_events(rows)
    out = av.build_rows("2026-10", [SQS, DS], ["ap-southeast-2"], events, NOW)
    assert [r["minutes_impacted"] for r in out] == [10, 10]


def test_unparseable_rows_are_skipped_and_counted(av):
    rows = [{"service": "SQS", "region": "x", "event_arn": "1", "start_time": "garbage", "end_time": ""},
            {"service": "SQS", "region": "x", "event_arn": "2", "start_time": "", "end_time": ""},
            {"service": "", "region": "x", "event_arn": "3", "start_time": "2026-10-01 00:00:00", "end_time": ""}]
    events, bad = av.prepare_events(rows)
    assert events == [] and bad == 3


# --- month input validation ---------------------------------------------------

@pytest.mark.parametrize("bad", [
    "2026-13", "2026-00", "26-10", "2026-1", "2026/10", "2026-10'; DROP TABLE x", "", None, 202610,
    "0000-01"])
def test_invalid_month_strings_are_rejected(av, bad):
    with pytest.raises(ValueError):
        av.resolve_months({"months": [bad]}, NOW)


def test_months_must_be_a_list(av):
    with pytest.raises(ValueError):
        av.resolve_months({"months": "2026-10"}, NOW)
    with pytest.raises(ValueError):
        av.resolve_months({"months": []}, NOW)


def test_default_months_are_previous_and_current(av):
    assert av.resolve_months({}, NOW) == ["2026-10", "2026-11"]
    assert av.resolve_months(None, dt(2026, 1, 3)) == ["2025-12", "2026-01"]


def test_explicit_months_and_ranges(av):
    assert av.resolve_months({"months": ["2026-10", "2026-09", "2026-10"]}, NOW) == ["2026-09", "2026-10"]
    assert av.resolve_months({"from": "2025-11", "to": "2026-02"}, NOW) == \
        ["2025-11", "2025-12", "2026-01", "2026-02"]


def test_range_errors(av):
    with pytest.raises(ValueError):
        av.resolve_months({"from": "2026-10"}, NOW)
    with pytest.raises(ValueError):
        av.resolve_months({"from": "2026-10", "to": "2026-09"}, NOW)
    with pytest.raises(ValueError):
        av.resolve_months({"from": "2020-01", "to": "2026-10"}, NOW)  # > 36 months
    with pytest.raises(ValueError):
        av.resolve_months({"months": ["2026-12"]}, NOW)  # future


def test_sql_contains_only_generated_timestamps(av):
    sql = av.events_sql(dt(2026, 10, 1), dt(2026, 11, 1))
    assert "TIMESTAMP '2026-10-01 00:00:00'" in sql and "TIMESTAMP '2026-11-01 00:00:00'" in sql
    assert "service_status" in sql and "FROM comp WHERE start_time <" in sql
    m = av.multi_sql(dt(2026, 10, 1), dt(2026, 11, 1))
    assert "service_raw = 'MULTIPLE_SERVICES' AND start_time <" in m


# --- handler end to end (I/O mocked) -------------------------------------------

def _csv(rows):
    return rows


NAMES_KEY = "DataCollection-metadata/ReferenceOds/ServiceNames/service_names.csv"


def _no_such_key():
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject")


def _names_csv(pairs):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["service_key", "official_name", "source_code"])
    for k, n in pairs:
        w.writerow([k, n, k.lower()])
    return buf.getvalue()


def _run_handler(av, ref_rows, comp_rows, multi_rows, event=None, region_scope=("ap-southeast-2", "global"),
                 names=None, names_error=None):
    """names: list of (service_key, official_name) or None for 'file does not exist'."""
    ref_buf = io.StringIO()
    w = csv.DictWriter(ref_buf, fieldnames=["service_key", "service_name", "in_use", "event_count", "first_seen", "last_seen"])
    w.writeheader()
    for r in ref_rows:
        w.writerow(r)
    s3 = mock.MagicMock()

    def fake_get(Bucket, Key):
        if Key == REF_KEY:
            return {"Body": io.BytesIO(ref_buf.getvalue().encode())}
        if Key == NAMES_KEY:
            if names_error is not None:
                raise names_error
            if names is None:
                raise _no_such_key()
            return {"Body": io.BytesIO(_names_csv(names).encode())}
        raise AssertionError("unexpected S3 read: " + Key)

    s3.get_object.side_effect = fake_get

    def fake_fetch(sql):
        return multi_rows if "DISTINCT" in sql else comp_rows

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 24, 18, 0, 0, tzinfo=tz)

    with mock.patch.object(av, "s3", s3), mock.patch.object(av, "fetch", side_effect=fake_fetch), \
            mock.patch.object(av, "datetime", FakeDT), mock.patch.object(av, "REGION_SCOPE", list(region_scope)):
        out = av.handler(event if event is not None else {"months": ["2026-10"]}, None)
    return out, s3


def _written(s3):
    files = {}
    for call in s3.put_object.call_args_list:
        files[call.kwargs["Key"]] = list(csv.DictReader(io.StringIO(call.kwargs["Body"].decode())))
    return files


def test_handler_writes_scoped_rows_for_in_use_services_only(av):
    ref = [
        {"service_key": "SQS", "service_name": "Simple Queue Service", "in_use": "Y"},
        {"service_key": "DIRECTORYSERVICE", "service_name": "Directory Service", "in_use": " y "},
        {"service_key": "EC2", "service_name": "EC2", "in_use": "N"},
        {"service_key": "S3", "service_name": "S3", "in_use": ""},
        {"service_key": "ROUTE53", "service_name": "Route 53", "in_use": "Y"},
    ]
    comp = [{"service": "Directory Service", "service_status": "affected", "region": "ap-southeast-2",
             "event_arn": "m1", "start_time": "2026-10-07 03:00:00.000", "end_time": "2026-10-07 03:34:00.000"},
            {"service": "EC2", "service_status": "single", "region": "ap-southeast-2",
             "event_arn": "e1", "start_time": "2026-10-07 03:00:00.000", "end_time": "2026-10-07 04:00:00.000"}]
    out, s3 = _run_handler(av, ref, comp, [{"event_arn": "m1"}, {"event_arn": "lost"}])
    files = _written(s3)
    latest = files["heidi-extracts/availability/month=2026-10/latest/availability.csv"]
    assert any(k.startswith("heidi-extracts/availability/month=2026-10/run=") for k in files)
    assert {r["service_key"] for r in latest} == {"SQS", "DIRECTORYSERVICE", "ROUTE53"}
    ds = [r for r in latest if r["service_key"] == "DIRECTORYSERVICE" and r["region"] == "ap-southeast-2"][0]
    assert ds["minutes_available"] == "44606" and ds["service"] == "Directory Service"
    assert not [r for r in latest if r["service_key"] == "SQS" and r["region"] == "global"]
    r53 = [r for r in latest if r["service_key"] == "ROUTE53"]
    assert [(r["region"], r["minutes_available"]) for r in r53] == [("global", "44640")]
    sqs = [r for r in latest if r["service_key"] == "SQS"]
    assert [(r["region"], r["minutes_available"]) for r in sqs] == [("ap-southeast-2", "44640")]
    assert out["rows"] == 3 and out["unparsed_multi_service_events"] == ["lost"]
    assert out["services_without_rows"] == []
    # the shared scope file is only ever read
    assert all(c.kwargs["Key"].startswith("heidi-extracts/availability/") for c in s3.put_object.call_args_list)
    assert {c.kwargs["Key"] for c in s3.get_object.call_args_list} == {REF_KEY, NAMES_KEY}


def test_handler_default_run_writes_previous_and_current_month(av):
    ref = [{"service_key": "SQS", "service_name": "SQS", "in_use": "Y"}]
    out, s3 = _run_handler(av, ref, [], [], event={})
    assert out["months"] == ["2026-10", "2026-11"]
    nov = _written(s3)["heidi-extracts/availability/month=2026-11/latest/availability.csv"]
    assert nov[0]["month_complete"] == "N"


def test_handler_fails_clearly_without_in_scope_services(av):
    ref = [{"service_key": "SQS", "service_name": "SQS", "in_use": "N"},
           {"service_key": "S3", "service_name": "S3", "in_use": ""}]
    with pytest.raises(Exception, match="in_use=Y"):
        _run_handler(av, ref, [], [])


def test_handler_fails_when_reference_file_missing(av):
    from botocore.exceptions import ClientError
    missing = ClientError({"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject")
    s3 = mock.MagicMock()
    s3.get_object.side_effect = lambda Bucket, Key: (_ for _ in ()).throw(missing)
    with mock.patch.object(av, "s3", s3):
        with pytest.raises(ClientError) as exc:
            av.handler({"months": ["2026-10"]}, None)
    # names file is optional, so the failure that stops the run is the scope file
    assert s3.get_object.call_args_list[-1].kwargs["Key"] == REF_KEY
    assert exc.value.response["Error"]["Code"] == "NoSuchKey"


def test_handler_reports_in_scope_services_that_get_no_rows(av):
    # RegionScope "global" only: a regional service has no applicable region
    ref = [{"service_key": "SQS", "service_name": "SQS", "in_use": "Y"},
           {"service_key": "ROUTE53", "service_name": "Route 53", "in_use": "Y"}]
    out, s3 = _run_handler(av, ref, [], [], region_scope=("global",))
    assert out["services_without_rows"] == ["SQS"]
    assert [r["service_key"] for r in _written(s3)["heidi-extracts/availability/month=2026-10/latest/availability.csv"]] == ["ROUTE53"]


def test_handler_lists_global_events_on_services_not_treated_as_global(av):
    ref = [{"service_key": "SQS", "service_name": "SQS", "in_use": "Y"}]
    comp = [{"service": "SQS", "service_status": "single", "region": "global", "event_arn": "g1",
             "start_time": "2026-10-07 03:00:00.000", "end_time": "2026-10-07 03:10:00.000"},
            {"service": "Route 53", "service_status": "single", "region": "global", "event_arn": "g2",
             "start_time": "2026-10-07 03:00:00.000", "end_time": "2026-10-07 03:10:00.000"}]
    out, s3 = _run_handler(av, ref, comp, [])
    assert out["global_events_for_non_global_services"] == ["SQS"]
    row = _written(s3)["heidi-extracts/availability/month=2026-10/latest/availability.csv"][0]
    assert row["minutes_impacted"] == "10"  # still reduces the regional row


# --- official display names: exact match only, visible provenance ---------------

def _latest(s3):
    return _written(s3)["heidi-extracts/availability/month=2026-10/latest/availability.csv"]


def test_official_name_replaces_the_code_and_the_key_is_unchanged(av):
    ref = [{"service_key": "SQS", "service_name": "SQS", "in_use": "Y"}]
    out, s3 = _run_handler(av, ref, [], [], names=[("SQS", "Amazon Simple Queue Service")])
    row = _latest(s3)[0]
    assert (row["service"], row["service_key"], row["name_source"]) == ("Amazon Simple Queue Service", "SQS", "curated")
    assert out["official_names_file_found"] is True and out["services_without_official_name"] == []


def test_service_without_an_approved_name_keeps_the_reference_value_and_says_so(av):
    ref = [{"service_key": "SQS", "service_name": "SQS", "in_use": "Y"},
           {"service_key": "STS", "service_name": "STS", "in_use": "Y"}]
    out, s3 = _run_handler(av, ref, [], [], names=[("SQS", "Amazon Simple Queue Service")])
    rows = {r["service_key"]: r for r in _latest(s3)}
    assert (rows["STS"]["service"], rows["STS"]["name_source"]) == ("STS", "reference")
    assert rows["SQS"]["name_source"] == "curated"
    assert out["services_without_official_name"] == ["STS"]


def test_names_are_matched_exactly_never_by_case_alias_or_prefix(av):
    ref = [{"service_key": "WAF", "service_name": "WAF", "in_use": "Y"},
           {"service_key": "SQS", "service_name": "SQS", "in_use": "Y"},
           {"service_key": "EFS", "service_name": "ELASTICFILESYSTEM", "in_use": "Y"}]
    # near misses: AWSWAF (prefix), sqs (case), ELASTICFILESYSTEM (alias of EFS), " SQS" is trimmed only
    names = [("AWSWAF", "AWS WAF"), ("sqs", "lower case"), ("ELASTICFILESYSTEM", "Amazon Elastic File System")]
    out, s3 = _run_handler(av, ref, [], [], names=names)
    assert all(r["name_source"] == "reference" for r in _latest(s3))
    assert out["services_without_official_name"] == ["EFS", "SQS", "WAF"]


def test_missing_names_file_does_not_stop_the_run_and_is_reported(av):
    ref = [{"service_key": "SQS", "service_name": "SQS", "in_use": "Y"}]
    out, s3 = _run_handler(av, ref, [], [], names=None)
    assert out["ok"] is True and out["official_names_file_found"] is False
    assert _latest(s3)[0]["name_source"] == "reference"


def test_duplicate_key_in_names_file_fails_the_run(av):
    ref = [{"service_key": "SQS", "service_name": "SQS", "in_use": "Y"}]
    with pytest.raises(ValueError, match="duplicate service_key"):
        _run_handler(av, ref, [], [], names=[("SQS", "Amazon Simple Queue Service"), ("SQS", "Something Else")])


def test_other_s3_errors_reading_names_are_not_swallowed(av):
    from botocore.exceptions import ClientError
    ref = [{"service_key": "SQS", "service_name": "SQS", "in_use": "Y"}]
    err = ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetObject")
    with pytest.raises(ClientError):
        _run_handler(av, ref, [], [], names_error=err)


def test_blank_approved_names_are_ignored(av):
    ref = [{"service_key": "SQS", "service_name": "SQS", "in_use": "Y"}]
    out, s3 = _run_handler(av, ref, [], [], names=[("SQS", "   ")])
    assert _latest(s3)[0]["name_source"] == "reference"


# --- the committed names file ---------------------------------------------------

NAMES_FILE = SRC_DIR / "ReferenceOds" / "ServiceNames" / "service_names.csv"


def _names_rows():
    with open(NAMES_FILE, newline="") as f:
        return list(csv.DictReader(f))


def test_names_file_columns_and_unique_keys():
    rows = _names_rows()
    assert rows and list(rows[0].keys()) == ["service_key", "official_name", "source_code", "sla_url", "sla_status"]
    keys = [r["service_key"] for r in rows]
    assert len(keys) == len(set(keys))


def test_names_file_keys_are_in_the_shared_normalised_form(av):
    for r in _names_rows():
        k = r["service_key"]
        assert k == k.strip() and k == av.canon(k), k  # same form as services_in_use.csv keys


def test_names_file_values_are_clean_and_human_readable():
    for r in _names_rows():
        n = r["official_name"]
        assert n and n == n.strip() and "  " not in n and "\t" not in n, r
        assert n.upper() != r["service_key"], r  # a name that is just the code is not an approved name


def test_names_file_source_code_traces_back_to_the_key():
    # (source_code, service_key) pairs that are allowed to differ from "code upper-cased"
    explicit = {
        ("elasticfilesystem", "EFS"), ("awswaf", "WAF"),  # keys the shared file uses
        # hand-edited rows whose source_code is the SLA identifier, not the Health code
        ("bedrock-agentcore", "BEDROCKAGENTCORE"), ("cloud-wan", "CLOUDWAN"), ("ecs", "FARGATE"),
    }
    for r in _names_rows():
        if r["source_code"] == "user-approved":  # added by hand, not from services-match.txt
            continue
        code = r["source_code"].split(":")[0]
        assert code.upper() == r["service_key"] or (code, r["service_key"]) in explicit, r


def test_names_file_sla_urls_are_aws_https_links_when_present():
    for r in _names_rows():
        u = r["sla_url"]
        assert u == "" or (u.startswith("https://aws.amazon.com/") and u == u.strip() and " " not in u), r
    assert sum(1 for r in _names_rows() if r["sla_url"]) >= 70  # retained from services-match.txt


def test_names_file_sla_status_is_explicit_and_agrees_with_the_url():
    # A blank URL is never ambiguous: status "none" records "no SLA exists" (a decision);
    # status "sla" requires a URL. Anything else, or a mismatch, is a data error.
    for r in _names_rows():
        assert r["sla_status"] in ("sla", "none"), r
        assert (r["sla_status"] == "sla") == bool(r["sla_url"]), r


def test_names_file_services_confirmed_to_have_no_sla():
    status = {r["service_key"]: r["sla_status"] for r in _names_rows()}
    assert status["CERTIFICATEMANAGER"] == "none" and status["IAMIDENTITYCENTER"] == "none"
    assert status["SQS"] == "sla"


def test_names_file_leaves_out_unconfirmed_matches():
    keys = {r["service_key"] for r in _names_rows()}
    assert "AWSWAF" not in keys and "DEVOPS-AGENT" not in keys and "DEVOPSAGENT" not in keys


def test_names_key_in_template_matches_the_synced_path():
    t = load_template(TEMPLATE)["Resources"]
    key = _env(t["AvailabilityFunction"])["SERVICE_NAMES_KEY"]
    assert key == "DataCollection-metadata/" + NAMES_FILE.relative_to(SRC_DIR).as_posix()


# --- detail output: which events make up each figure ----------------------------

def test_detail_is_off_by_default_and_lists_counted_events_when_asked(av):
    ref = [{"service_key": "ROUTE53", "service_name": "Route 53", "in_use": "Y"},
           {"service_key": "SQS", "service_name": "SQS", "in_use": "Y"}]
    comp = [{"service": "Route 53", "service_status": "single", "region": "global", "event_arn": "arn:open",
             "start_time": "2026-10-01 00:00:00.000", "end_time": ""},
            {"service": "SQS", "service_status": "single", "region": "ap-southeast-2", "event_arn": "arn:closed",
             "start_time": "2026-10-07 03:00:00.000", "end_time": "2026-10-07 03:34:00.000"}]
    plain, _ = _run_handler(av, ref, comp, [])
    assert "detail_events" not in plain
    out, s3 = _run_handler(av, ref, comp, [], event={"months": ["2026-10"], "detail": True})
    assert out["detail_events_truncated"] is False
    by = {(d["service_key"], d["event_arn"]): d for d in out["detail_events"]}
    assert by[("ROUTE53", "arn:open")] == {
        "month": "2026-10", "service_key": "ROUTE53", "region": "global", "event_arn": "arn:open",
        "event_region": "global", "start_utc": "2026-10-01 00:00:00", "end_utc": "open"}
    assert by[("SQS", "arn:closed")]["end_utc"] == "2026-10-07 03:34:00"
    # diagnostics never leak into the CSV
    assert "_events" not in _latest(s3)[0]


def test_detail_must_be_a_boolean(av):
    ref = [{"service_key": "SQS", "service_name": "SQS", "in_use": "Y"}]
    with pytest.raises(ValueError):
        _run_handler(av, ref, [], [], event={"months": ["2026-10"], "detail": "yes"})


# --- new services arrive as in_use=N (issue/service extract) --------------------

REF_FIELDS = ["service_key", "service_name", "in_use", "event_count", "first_seen", "last_seen"]


def _run_extract(mode, ref_rows, issue_rows, service_rows):
    module, _ = load_inline_lambda(TEMPLATE, "S3ExtractFunction", env={"SERVICE_USAGE_MODE": mode, "FORMAT": "CSV"})
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=REF_FIELDS)
    w.writeheader()
    for r in ref_rows:
        w.writerow(r)
    s3 = mock.MagicMock()
    s3.get_object.return_value = {"Body": io.BytesIO(buf.getvalue().encode())}
    fetch = mock.MagicMock(side_effect=lambda sql: service_rows if "affected_blob" in sql else issue_rows)
    with mock.patch.object(module, "s3", s3), mock.patch.object(module, "fetch", fetch):
        out = module.handler({}, None)
    files = {c.kwargs["Key"]: list(csv.DictReader(io.StringIO(c.kwargs["Body"].decode())))
             for c in s3.put_object.call_args_list}
    return out, files


def _svc_row(service, arn="a1"):
    return {"service": service, "service_status": "single", "region": "ap-southeast-2", "scope": "PUBLIC",
            "start_time": "2026-10-01 00:00:00.000", "end_time": "2026-10-01 01:00:00.000", "service_raw": service,
            "event_type_code": "X", "event_arn": arn, "affected_account": "111111111111"}


def _issue_row(service, arn="a1"):
    return {"service": service, "region": "ap-southeast-2", "scope": "PUBLIC", "event_arn": arn,
            "start_time": "2026-10-01 00:00:00.000", "end_time": "2026-10-01 01:00:00.000"}


EXISTING = [
    {"service_key": "SQS", "service_name": "SQS", "in_use": "Y", "event_count": "0", "first_seen": "1", "last_seen": "1"},
    {"service_key": "S3", "service_name": "S3", "in_use": "", "event_count": "0", "first_seen": "1", "last_seen": "1"}]


def _first(files, prefix):
    return files[[k for k in files if k.startswith(prefix)][0]]


def test_a_new_service_is_added_to_the_scope_file_as_n_and_reported():
    out, files = _run_extract("flag", EXISTING, [_issue_row("NEWSVC")], [_svc_row("NEWSVC")])
    ref = {r["service_key"]: r for r in files[REF_KEY]}
    assert ref["NEWSVC"]["in_use"] == "N"
    assert ref["SQS"]["in_use"] == "Y" and ref["S3"]["in_use"] == ""  # operator decisions untouched
    assert out["new_services"] == ["NEWSVC"]
    review = files["heidi-extracts/service-review/latest/new_services.csv"]
    assert [r["service_key"] for r in review] == ["NEWSVC"] and review[0]["in_use"] == "N"
    assert _first(files, "heidi-extracts/issue/latest")[0]["service_in_use"] == "N"


def test_a_service_already_in_the_file_is_not_changed_or_reported_as_new():
    existing = EXISTING + [{"service_key": "NEWSVC", "service_name": "NEWSVC", "in_use": "N",
                            "event_count": "1", "first_seen": "5", "last_seen": "5"}]
    out, files = _run_extract("flag", existing, [_issue_row("SQS")],
                              [_svc_row("SQS"), _svc_row("NEWSVC", "a2"), _svc_row("S3", "a3")])
    ref = {r["service_key"]: r for r in files[REF_KEY]}
    assert out["new_services"] == []
    assert ref["NEWSVC"]["in_use"] == "N" and ref["S3"]["in_use"] == "" and ref["SQS"]["in_use"] == "Y"


def test_filter_mode_drops_a_brand_new_service_because_it_starts_as_n():
    out, files = _run_extract("filter", EXISTING, [_issue_row("NEWSVC"), _issue_row("SQS", "a2")],
                              [_svc_row("NEWSVC"), _svc_row("SQS", "a2")])
    assert [r["service"] for r in _first(files, "heidi-extracts/service/latest")] == ["SQS"]
    assert {r["service_key"]: r for r in files[REF_KEY]}["NEWSVC"]["in_use"] == "N"


# --- parity with the issue/service extract: one scope file, one set of rules ---

def test_alias_map_matches_extract(av, extract):
    assert av.ALIAS == extract.ALIAS


def test_canon_matches_extract(av, extract):
    samples = ["Simple Queue Service", "AWS Directory Service", "Amazon EC2", "EC2", "ec2", " s3 ",
               "Relational Database Service", "Route 53", "MULTIPLE_SERVICES", "", None, "AWS", "AmazonAmazonS3"]
    for s in samples:
        assert av.canon(s) == extract.canon(s), s


def test_flag_for_matches_extract(av, extract):
    curated = {"A": {"in_use": "Y"}, "B": {"in_use": " y "}, "C": {"in_use": "n"}, "D": {"in_use": ""}, "E": {}}
    for k in ["A", "B", "C", "D", "E", "MISSING"]:
        assert av.flag_for(curated, k) == extract.flag_for(curated, k)


def _env(resource):
    return resource["Properties"]["Environment"]["Variables"]


def test_both_functions_use_the_same_reference_key_and_region_scope():
    t = load_template(TEMPLATE)["Resources"]
    assert _env(t["AvailabilityFunction"])["SERVICES_IN_USE_KEY"] == _env(t["S3ExtractFunction"])["SERVICES_IN_USE_KEY"] == REF_KEY
    assert _env(t["AvailabilityFunction"])["REGION_SCOPE"] == _env(t["S3ExtractFunction"])["REGION_SCOPE"]


def test_availability_role_cannot_write_the_reference_file():
    t = load_template(TEMPLATE)["Resources"]
    stmts = t["AvailabilityRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    writers = [s for s in stmts if "s3:PutObject" in (s["Action"] if isinstance(s["Action"], list) else [s["Action"]])]
    assert writers, "role needs PutObject for its own output"
    for s in writers:
        res = s["Resource"] if isinstance(s["Resource"], list) else [s["Resource"]]
        for r in res:
            assert r.endswith("/heidi-extract-tmp/*") or r.endswith("/heidi-extracts/availability/*"), r
    for s in stmts:
        actions = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        assert not any(a in ("s3:*", "s3:PutObject*", "s3:DeleteObject") for a in actions)


def test_availability_resources_are_opt_in():
    t = load_template(TEMPLATE)
    assert t["Parameters"]["EnableAvailabilityExtract"]["Default"] == "no"
    for name in ("AvailabilityRole", "AvailabilityFunction", "AvailabilityScheduleRule", "AvailabilityInvokePermission"):
        assert t["Resources"][name]["Condition"] == "DeployAvailability"
    assert t["Resources"]["AvailabilityFunction"]["Properties"]["Runtime"] == \
        t["Resources"]["S3ExtractFunction"]["Properties"]["Runtime"]


def test_root_template_passes_the_parameter_through():
    root = load_template("DataCollectionModule/HeidiRoot.yaml")
    assert root["Parameters"]["EnableAvailabilityExtract"]["Default"] == "no"
    params = root["Resources"]["OutputS3ExtractSetup"]["Properties"]["Parameters"]
    assert params["EnableAvailabilityExtract"] == "EnableAvailabilityExtract"


# --- setup script pass-through --------------------------------------------------

def test_setup_reads_enable_availability_extract_only_when_present(tmp_path):
    from conftest import load_script
    module, _ = load_script("DataCollectionSetup.py")
    f = tmp_path / "params.txt"
    f.write_text("EnableHealthModule: yes\nOutputMode: s3\n")
    assert module.read_parameters(str(f))["EnableAvailabilityExtract"] == ""
    f.write_text("EnableHealthModule: yes\nEnableAvailabilityExtract: yes\n")
    assert module.read_parameters(str(f))["EnableAvailabilityExtract"] == "yes"


def test_setup_only_overrides_the_parameter_when_set():
    from conftest import read_source
    src = read_source("DataCollectionSetup.py")
    assert "if parameters_dict['EnableAvailabilityExtract'] in ('yes', 'no'):" in src
    assert "EnableAvailabilityExtract={parameters_dict['EnableAvailabilityExtract']}" in src
