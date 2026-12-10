"""Analysing a recorded run: what changed against the baseline, section by section, and what happened when."""

import csv
import gzip
import json

import pytest

from nador.analysis import around, compare_windows, load_run, shifts, summarize, timeline

T0 = 1_700_000_000.0
FIELDS = ["query_name", "query", "timestamp", "value", "metric_json"]


def recorded(directory, sections, series, logs=(), ue_samples=()):
    """A run folder as ExperimentRun saves it: sections, samples, logs and UE context."""
    events = []
    for name, start, end in sections:
        events += [
            {"level": "section", "phase": "start", "name": name, "epoch": T0 + start},
            {"level": "section", "phase": "end", "name": name, "epoch": T0 + end, "status": "completed"},
        ]
    (directory / "timeline_events.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))
    with (directory / "prometheus_timeseries.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, FIELDS)
        writer.writeheader()
        for query_name, query, labels, values in series:
            for offset, value in values:
                writer.writerow(
                    {
                        "query_name": query_name,
                        "query": query,
                        "timestamp": T0 + offset,
                        "value": value,
                        "metric_json": json.dumps({**labels, "instance": "10.0.0.1:9100", "job": "x"}),
                    }
                )
    (directory / "logs").mkdir()
    (directory / "logs" / "loki.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "timestamp_ns": str(int((T0 + offset) * 1e9)),
                    "line": line,
                    "labels": {"namespace": "oai-ran", "pod": "gnb-0", "container": "gnb"},
                }
            )
            + "\n"
            for offset, line in logs
        )
    )
    (directory / "ue_context").mkdir()
    (directory / "ue_context" / "history.jsonl").write_text(
        "".join(
            json.dumps({"status": "ok", "request_started_at": T0 + offset, "ues": ues}) + "\n"
            for offset, ues in ue_samples
        )
    )
    return directory


def steady(start, end, value, noise=0.0):
    """One sample per second, alternating around ``value`` by ``noise``."""
    return [(t, value + (noise if t % 2 else -noise)) for t in range(start, end)]


SECTIONS = [("idle", 0, 10), ("iperf", 10, 30)]  # names mean nothing to the analysis
RTT = ("direct_mean_ms_5s", "rate(gtp_teid_latency_observed_ns_sum[5s]) / rate(gtp_teid_latency_observed_ns_count[5s])")


@pytest.fixture
def run(tmp_path):
    latency = steady(0, 15, 10.0, 0.5) + steady(15, 30, 40.0, 0.5)
    series = [
        (*RTT, {"imsi": "001010000000101", "probe_role": "upf"}, latency),
        (*RTT, {"imsi": "001010000000102", "probe_role": "upf"}, steady(0, 30, 12.0, 0.6)),  # noise only
        (
            "n3_throughput_bps",
            "8 * rate(gtp_throughput_bytes_total[5s])",
            {"imsi": "001010000000101"},
            steady(10, 30, 5e6),
        ),  # only while traffic runs
        (
            "container_cpu_cores_5s",
            "sum(rate(container_cpu_usage_seconds_total[5s]))",
            {"namespace": "monitoring", "pod": "loki-0", "container": "loki"},
            steady(0, 10, 0.01) + steady(10, 30, 0.5),
        ),
        (
            "pod_container_restarts_total",
            "kube_pod_container_status_restarts_total",
            {"namespace": "oai-ran", "pod": "gnb-0"},
            [(t, 0.0) for t in range(12)] + [(t, float(t - 11)) for t in range(12, 30)],
        ),
    ]
    logs = [
        (12.0, "UE 2eb2: dlsch_errors 0, CCE fail 0"),
        (13.0, "UE 2eb2: dlsch_errors 0, CCE fail 0"),
        (14.0, "UE 2eb2: dlsch_errors 0, CCE fail 0"),
        (15.0, "[MAC] error: no PUCCH resource"),
        (15.5, "[MAC] error: no PUCCH resource"),
        (16.0, "[MAC] error: no PUCCH resource"),
    ]
    ue = {
        "imsi": "001010000000101",
        "ue_ip": "11.1.1.2",
        "gnb_id": "gnb-a",
        "slice_id": "01:ffffff",
        "ul_teid": "1",
        "dl_teid": "2",
    }
    ue_samples = [(1.0, [ue]), (11.0, [ue | {"gnb_id": "gnb-b"}]), (25.0, [])]
    return recorded(tmp_path, SECTIONS, series, logs, ue_samples)


def test_a_level_shift_is_found_in_the_series_itself_with_no_reference_window(run):
    (shift,) = [s for s in shifts(run) if "001010000000101" in s.about.series and s.kind == "shift"]
    assert (shift.offset, shift.before, shift.after) == (15.0, 9.5, 40.5)  # medians of 15 alternating samples
    assert (shift.samples_before, shift.samples_after) == (15, 15)
    assert shift.about.unit == "ms"
    assert shift.about.better == "lower"  # the registry's, as information
    assert shift.about.query.startswith("rate(gtp_teid_latency_observed_ns_sum")


def test_noise_alone_is_not_a_shift(run):
    assert not [s for s in shifts(run) if "001010000000102" in s.about.series]


def test_a_series_that_begins_late_starts(run):
    (start,) = [s for s in shifts(run) if s.about.query_name == "n3_throughput_bps"]
    assert (start.kind, start.offset, start.after) == ("starts", 10.0, 5e6)


def test_a_running_total_is_analysed_by_its_increase_per_second(run):
    (shift,) = [s for s in shifts(run) if s.about.query_name == "pod_container_restarts_total"]
    assert shift.about.compared == "increase per second"
    assert (shift.offset, shift.before, shift.after) == (12.0, 0.0, 1.0)


def test_nador_own_pods_are_left_out_unless_asked(run):
    assert not [s for s in shifts(run) if s.about.query_name == "container_cpu_cores_5s"]
    assert [s for s in shifts(run, monitoring_namespace=None) if s.about.query_name == "container_cpu_cores_5s"]


def test_a_summary_over_any_window_gives_range_percentiles_trend_and_gaps(run):
    rtt = next(x for x in summarize(run, "5:25", contains="direct_mean") if "001010000000101" in x.about.series)
    assert (rtt.window, rtt.samples, rtt.minimum, rtt.maximum) == ("5:25", 20, 9.5, 40.5)
    assert rtt.slope > 0  # it rises over the window
    assert rtt.gaps == 0
    idle = next(x for x in summarize(run, "idle", contains="n3_throughput"))
    assert idle.samples == 0  # a window with no samples says so


def test_two_windows_are_compared_without_either_being_a_reference(run):
    differences = compare_windows(run, "0:15", "15:30", contains="direct_mean")
    first = differences[0]
    assert "001010000000101" in first.about.series
    assert (first.a.median, first.b.median, first.change) == (9.5, 40.5, 31.0)
    assert first.noise > 5


def test_a_series_in_one_window_only_ranks_by_its_level_there(run):
    first = compare_windows(run, "idle", "iperf")[0]
    assert first.about.query_name == "n3_throughput_bps"
    assert (first.a.samples, first.b.median, first.change, first.share) == (0, 5e6, None, 1.0)


def test_one_series_read_by_two_queries_of_its_metric_is_listed_once(tmp_path):
    labels = {"namespace": "oai-ran", "pod": "gnb-0", "container": "gnb"}
    values = steady(0, 10, 0.1) + steady(10, 30, 0.9)
    series = [
        (name, "sum(rate(container_cpu_usage_seconds_total[30s]))", labels, values)
        for name in ("container_cpu_cores", "container_cpu_cores_30s_any")
    ]
    differences = compare_windows(recorded(tmp_path, SECTIONS, series), "idle", "iperf")
    assert [d.about.query_name for d in differences] == ["container_cpu_cores"]


def test_an_unknown_window_says_what_windows_exist(run):
    with pytest.raises(ValueError, match=r"Unknown window 'busy'.*\['idle', 'iperf'\].*12:30"):
        summarize(run, "busy")


def test_the_timeline_orders_sections_ues_error_bursts_and_shifts(run):
    events = timeline(run)
    kinds = [(event.offset, event.kind, event.what) for event in events]
    assert (0.0, "section", "section idle started") in kinds
    assert (1.0, "ue", "UE 001010000000101 seen") in kinds
    assert (11.0, "ue", "UE 001010000000101 moved to gNB gnb-b") in kinds
    assert (25.0, "ue", "UE 001010000000101 no longer seen") in kinds
    bursts = [event for event in events if event.kind == "logs"]
    assert [b.what for b in bursts] == ["3 error lines from oai-ran/gnb-0/gnb in 1.0 s"]  # counts are not errors
    assert (15.0, "shift", "rises") in [(e.offset, e.kind, e.what.split()[-1]) for e in events]
    assert [event.time for event in events] == sorted(event.time for event in events)


def test_around_a_moment_gives_what_happened_near_it_nearest_first(run):
    near = around(run, 15.0, within=1.0)
    assert near[0].offset == 15.0
    assert {e.kind for e in near} == {"shift", "logs"}
    assert all(abs(e.offset - 15.0) <= 1.0 for e in near)


def test_a_query_matching_several_metrics_keeps_them_apart(tmp_path):
    labels = {"rnti": "4601", "pci": "1"}
    series = [
        ("ocudu", "{__name__=~'ue_.*'}", {"__name__": "ue_cqi", **labels}, steady(0, 30, 15.0)),
        (
            "ocudu",
            "{__name__=~'ue_.*'}",
            {"__name__": "ue_dl_nof_nok", **labels},
            steady(0, 10, 0.0) + steady(10, 30, 50.0),
        ),
    ]
    run = load_run(recorded(tmp_path, SECTIONS, series))
    assert sorted(series.name for series in run.series) == [
        'ue_cqi{pci="1",rnti="4601"}',
        'ue_dl_nof_nok{pci="1",rnti="4601"}',
    ]
    (shift,) = shifts(run)
    assert (shift.about.series, shift.about.better, shift.about.unit) == (
        'ue_dl_nof_nok{pci="1",rnti="4601"}',
        "lower",
        "transmissions",
    )


def test_a_histogram_recorded_by_its_sum_and_count_is_analysed_as_running_totals(tmp_path):
    query = '{__name__=~"gtp_teid_latency_observed_ns_sum|gtp_teid_latency_observed_ns_count"}'
    total = [(t, float(t * 100)) for t in range(15)] + [(t, 1400.0 + (t - 14) * 500) for t in range(15, 30)]
    series = [("registry_user_plane", query, {"__name__": "gtp_teid_latency_observed_ns_count"}, total)]
    run = load_run(recorded(tmp_path, SECTIONS, series))
    (shift,) = shifts(run)
    assert shift.about.compared == "increase per second"
    assert (shift.before, shift.after) == (100.0, 500.0)


def test_a_change_that_goes_back_is_found_where_it_starts_and_where_it_ends(tmp_path):
    # Up for 30 s in the middle of 110 s: over the whole series, the medians either side of its start are alike
    delayed = steady(0, 42, 10.0, 0.5) + steady(42, 72, 30.0, 0.5) + steady(72, 110, 10.0, 0.5)
    run = load_run(recorded(tmp_path, [("traffic", 0, 110)], [(*RTT, {"probe_role": "upf"}, delayed)]))
    assert sorted((s.offset, s.before, s.after) for s in shifts(run)) == [(42.0, 10.0, 30.0), (72.0, 30.0, 10.0)]


P95 = ("direct_p95_ms_5s", "histogram_quantile(0.95, sum by (le) (rate(gtp_teid_latency_observed_ns_bucket[5s])))")
CPU = ("container_cpu_cores", "sum(rate(container_cpu_usage_seconds_total[5s]))")
GOODPUT = ("oai_mac_dl_goodput_mbps", "oai_gnb_mac_dl_goodput_mbps")


def step(at, before, after, end=60, noise=0.5):
    return steady(0, at, before, noise) + steady(at, end, after, noise)


def ranked(tmp_path, series):
    return [(s.about.query_name, s.offset) for s in shifts(load_run(recorded(tmp_path, [("run", 0, 60)], series)))]


def test_a_change_in_a_steady_series_ranks_before_the_steps_of_one_that_moves_all_the_time(tmp_path):
    jumpy = [(t, 40.0 + 40 * ((t // 6) % 2)) for t in range(60)]  # 40 or 80 Mb/s, every 6 s
    order = ranked(tmp_path, [(*GOODPUT, {"rnti": "7375"}, jumpy), (*RTT, {"probe_role": "upf"}, step(30, 10, 16))])
    assert order[0] == ("direct_mean_ms_5s", 30.0)


def test_the_platform_s_metrics_come_after_the_5g_and_probe_ones(tmp_path):
    cpu = (*CPU, {"namespace": "oai-ran", "pod": "gnb-0", "container": "gnb"}, step(20, 0.5, 1.5, noise=0.01))
    order = ranked(tmp_path, [cpu, (*RTT, {"probe_role": "upf"}, step(40, 10, 16))])
    assert order == [("direct_mean_ms_5s", 40.0), ("container_cpu_cores", 20.0)]


def test_one_change_seen_in_several_series_of_a_metric_comes_once_before_the_next_change(tmp_path):
    order = ranked(
        tmp_path,
        [
            (*RTT, {"probe_role": "upf"}, step(30, 10, 30)),
            (*P95, {"probe_role": "upf"}, step(31, 20, 60)),  # the same RTT, its 95th percentile
            (*GOODPUT, {"rnti": "7375"}, step(45, 40, 30)),
        ],
    )
    assert [query for query, _ in order] == ["direct_p95_ms_5s", "oai_mac_dl_goodput_mbps", "direct_mean_ms_5s"]


def test_the_query_text_comes_from_the_export_summary(tmp_path):
    """The export writes each query's text once, in prometheus_export_summary.json: load_run reads it there."""
    run = recorded(tmp_path, [("run", 0, 60)], [("rtt", "rate(rtt[5s])", {"__name__": "rtt"}, [(10, 1.0)])])
    path = tmp_path / "prometheus_timeseries.csv"
    with path.open(newline="") as f:
        rows = list(csv.DictReader(f))
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, [name for name in FIELDS if name != "query"])
        writer.writeheader()
        writer.writerows({key: value for key, value in row.items() if key != "query"} for row in rows)
    (tmp_path / "prometheus_export_summary.json").write_text(
        json.dumps({"queries": [{"name": "rtt", "query": "rate(rtt[5s])", "rows": 1}]})
    )
    (series,) = load_run(run).series
    assert series.query == "rate(rtt[5s])"


def test_a_compressed_export_is_read(tmp_path):
    run = recorded(tmp_path, [("run", 0, 60)], [("rtt", "rate(rtt[5s])", {"__name__": "rtt"}, [(10, 1.0), (20, 2.0)])])
    plain = tmp_path / "prometheus_timeseries.csv"
    with gzip.open(tmp_path / "prometheus_timeseries.csv.gz", "wt", newline="") as f:
        f.write(plain.read_text())
    plain.unlink()
    (series,) = load_run(run).series
    assert [value for _, value in series.samples] == [1.0, 2.0]
