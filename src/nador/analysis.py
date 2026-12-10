"""Analysis of a recorded experiment run, with operations that hold whatever the experiment was.

Nothing here assumes what a run's sections mean (no section is taken as a baseline): each operation is plain
arithmetic on the run's series, and the agent or the person reading it decides what to compare. The metric registry
says what each series measures, its unit, and which way is better, as information.

- ``shifts``: where each series changes level, found in the series itself, ranked by size;
- ``summarize``: a series' statistics over any window: samples, range, percentiles, spread, trend, gaps;
- ``compare_windows``: two windows the caller chooses, side by side, ranked by how much they differ;
- ``timeline``: sections, UEs seen, lost or moved, bursts of error lines, and the largest shifts, in time order;
  ``around`` gives everything within a few seconds of a moment.

A window is a section's name, ``"start:end"`` in seconds from the run's first section (``"12:30"``, ``"-5:10"``), or
``None`` for the whole run. Each result carries its evidence: the query, the series, the values and the samples. For
example::

    from nador.analysis import around, shifts

    for shift in shifts("results/run1")[:10]:
        print(f"{shift.offset:6.1f} s  {shift.series}: {shift.before} -> {shift.after} {shift.unit}")
    for event in around("results/run1", 17.6):
        print(event.offset, event.kind, event.what)
"""

import csv
import gzip
import itertools
import json
import math
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Literal

from nador.metric_registry import SERIES_SUFFIX, Metric, MetricRegistry, load_registry

csv.field_size_limit(10_000_000)  # one metric_json cell can be long

# Labels that say where a series was scraped, not what it is: left out of a series' name.
SCRAPE_LABELS = frozenset(
    {
        "app", "instance", "job", "endpoint", "monitoring_blueprint_owner", "pod_template_hash",
        "app_kubernetes_io_instance", "app_kubernetes_io_managed_by", "app_kubernetes_io_part_of",
        "nador_probe_managed", "nador_probe_role", "nador_target_pod", "probe_pod", "probe_node", "probe_target",
    }
)  # fmt: skip
SHIFT = 5.0  # a level shift is at least this many times the series' sample-to-sample noise
MIN_RELATIVE = 0.10  # and this share of the series' value
MIN_SCALE = 0.02  # and this share of its query's scale (95th percentile of the query's values, every series)
MIN_SEGMENT = 3  # samples on each side of a shift
MAX_SHIFTS = 5  # shifts kept per series, the largest
GAP = 3.0  # an interval longer than this many times the series' usual interval is a gap
MIN_LEVEL = 0.02  # a shift's noise is never below this share of its level: a series exact to the unit has some
SAME_MOMENT = 3.0  # seconds within which shifts of the same metric are one change seen in several series
ERROR_LINE = re.compile(  # an error word, not a count of errors such as OAI's "dlsch_errors 0" or "CCE fail 0"
    r"\b(error|err|fail(ed|ure)?|fatal|critical|exception|panic|refused|timeout|timed out)\b(?!\s*[:=]?\s*\d)",
    re.IGNORECASE,
)
BURST_GAP = 2.0  # seconds without an error line that end a burst
MIN_BURST = 3  # error lines that make a burst


@dataclass(frozen=True)
class Window:
    """A time window of the run: [start, end) in Unix seconds, named after a section or its offsets."""

    name: str
    start: float
    end: float
    status: str | None = None


@dataclass
class Series:
    """The samples of one query for one label set, in time order."""

    query_name: str
    query: str
    labels: dict[str, str]
    samples: list[tuple[float, float]] = field(default_factory=list)

    @property
    def name(self) -> str:
        """The series as PromQL writes it: ``ue_cqi{pci="1",rnti="4601"}``, or only its labels for a named query."""
        labels = ",".join(f'{key}="{value}"' for key, value in sorted(self.labels.items()) if key != "__name__")
        return f"{self.labels.get('__name__', '')}{{{labels}}}"


@dataclass(frozen=True)
class About:
    """What a series is, from the run and the metric registry."""

    series: str
    query_name: str
    query: str
    unit: str | None
    meaning: str | None
    better: Literal["higher", "lower"] | None = field(metadata={"doc": "the registry's; information, not a verdict"})
    compared: Literal["values", "increase per second"] = field(metadata={"doc": "a running total: its increase"})


@dataclass(frozen=True)
class Summary:
    """A series' values in one window."""

    about: About
    window: str
    samples: int
    minimum: float | None = None
    maximum: float | None = None
    mean: float | None = None
    median: float | None = None
    p5: float | None = None
    p95: float | None = None
    stdev: float | None = None
    first: float | None = None
    last: float | None = None
    slope: float | None = field(default=None, metadata={"doc": "trend, per second (least squares)"})
    gaps: int = field(default=0, metadata={"doc": "intervals longer than GAP times the series' usual interval"})


@dataclass(frozen=True)
class Shift:
    """A series changing level, starting or stopping: the evidence of one finding."""

    about: About
    kind: Literal["shift", "starts", "stops"]
    time: float
    offset: float = field(metadata={"doc": "seconds from the run's first section"})
    before: float | None = field(metadata={"doc": "median of the samples before; None when it starts"})
    after: float | None = field(metadata={"doc": "median of the samples after; None when it stops"})
    samples_before: int
    samples_after: int
    noise: float | None = field(
        metadata={
            "doc": "the change in the series' noise (from sample to sample, or around its levels, the larger): how "
            "much it stands out of how the series moves anyway, which is how shifts rank"
        }
    )
    share: float = field(metadata={"doc": "the change as a share of the query's scale"})


@dataclass(frozen=True)
class Difference:
    """A series in two windows, and how much they differ."""

    about: About
    a: Summary
    b: Summary
    change: float | None = field(metadata={"doc": "median of b minus median of a; None if one has no samples"})
    noise: float | None = field(metadata={"doc": "the change in sample-to-sample noise of the series"})
    share: float = field(
        metadata={
            "doc": "the change as a share of the query's scale, or for a series in one window only its level there: "
            "how differences rank"
        }
    )


@dataclass(frozen=True)
class Event:
    """Something that happened during the run."""

    time: float
    offset: float = field(metadata={"doc": "seconds from the run's first section"})
    kind: Literal["section", "ue", "logs", "shift"]
    what: str
    evidence: str


@dataclass
class Run:
    """A recorded run: its sections and series."""

    directory: Path
    sections: list[Window]
    series: list[Series]

    @property
    def origin(self) -> float:
        """The time offsets count from: the first section's start, else the first sample."""
        if self.sections:
            return self.sections[0].start
        return min((series.samples[0][0] for series in self.series if series.samples), default=0.0)

    def window(self, spec: str | None) -> Window:
        """A section's name, ``"start:end"`` in seconds from the origin, or ``None`` for the whole run."""
        if spec is None:
            times = [time for series in self.series for time in (series.samples[0][0], series.samples[-1][0])]
            times += [t for section in self.sections for t in (section.start, section.end)]
            return Window("run", min(times, default=0.0), max(times, default=0.0) + 1e-9)
        for section in self.sections:
            if section.name == spec:
                return section
        if match := re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*:\s*(-?\d+(?:\.\d+)?)\s*", spec):
            start, end = float(match.group(1)), float(match.group(2))
            if end > start:
                return Window(spec, self.origin + start, self.origin + end)
        names = [section.name for section in self.sections]
        raise ValueError(f"Unknown window {spec!r}: a section ({names}), or start:end in seconds such as 12:30")


def load_run(directory: str | Path) -> Run:
    """Read a run's sections (timeline_events.jsonl) and series (prometheus_timeseries.csv.gz)."""
    directory = Path(directory)
    return Run(directory=directory, sections=_sections(directory), series=_series(directory))


def summarize(
    run: str | Path | Run,
    window: str | None = None,
    contains: str | None = None,
    registry: MetricRegistry | None = None,
) -> list[Summary]:
    """Each series' statistics in a window (default: the whole run); only series or queries containing ``contains``."""
    run = _run(run)
    registry = registry or load_registry()
    chosen = run.window(window)
    return [
        _summary(_about(series, registry), chosen, _values(series, registry)) for series in _matching(run, contains)
    ]


def shifts(
    run: str | Path | Run,
    contains: str | None = None,
    registry: MetricRegistry | None = None,
    monitoring_namespace: str | None = "monitoring",
) -> list[Shift]:
    """Where each series changes level, starts or stops, found in the series itself: no reference window is needed.

    A level shift splits a series in two parts whose medians differ by at least ``SHIFT`` times its sample-to-sample
    noise (robust: from the differences between consecutive samples), by ``MIN_RELATIVE`` of its value, and by
    ``MIN_SCALE`` of its query's scale, so a series near zero for the whole query does not count. Each part is split
    again, up to ``MAX_SHIFTS`` per series. A series starts or stops when its first or last sample is far from the
    run's start or end. Running totals are analysed by their increase per second. The CPU and memory of NADOR's own
    pods (``monitoring_namespace``) are left out; ``None`` keeps them.

    Ranked by how much each shift stands out (``noise``): of the series' noise from sample to sample, of its spread
    around its own levels (a series that moves all the time stands out less), never less than ``MIN_LEVEL`` of its
    level. The 5G and probe metrics the registry lists come before the platform's (nodes, containers, Kubernetes,
    Prometheus), and one change seen in several series of the same metric within ``SAME_MOMENT`` (its mean and its
    percentiles, one series per PRB) comes once, its other series after all the others.
    """
    run = _run(run)
    registry = registry or load_registry()
    scales = _scales(run, registry)
    whole = run.window(None)
    found: list[Shift] = []
    for series in _matching(run, contains):
        if _overhead(series, monitoring_namespace):
            continue
        about = _about(series, registry)
        timed = _values(series, registry)
        if len(timed) < 2 * MIN_SEGMENT:
            continue
        found += _series_shifts(run, about, timed, scales[_scale_key(series)], whole)
    return _ranked(found, registry)


def _ranked(found: list[Shift], registry: MetricRegistry) -> list[Shift]:
    """5G and probe metrics first, level shifts before starts and stops, the shift that stands out most first; the
    shifts of a metric already listed at about the same moment last.
    """  # noqa: D205
    order = sorted(
        found,
        key=lambda s: (_platform(s.about, registry), s.kind != "shift", -abs(s.noise or 0.0), -s.share),
    )
    first: list[Shift] = []
    repeated: list[Shift] = []
    listed: dict[tuple[str, ...], list[float]] = {}
    for shift in order:
        times = listed.setdefault(_metric_of(shift.about, registry), [])
        (repeated if any(abs(shift.offset - t) <= SAME_MOMENT for t in times) else first).append(shift)
        times.append(shift.offset)
    return first + repeated


def _platform(about: About, registry: MetricRegistry) -> bool:
    """Whether a series is the platform's (a family of the registry), not a 5G or probe metric; a query the registry
    does not know is the caller's own, and counts as 5G.
    """  # noqa: D205
    name = about.series.split("{", 1)[0]
    if name:
        return not isinstance(registry.describe(name), Metric)
    query = registry.queries.get(about.query_name)
    return query is not None and not any(isinstance(registry.describe(read), Metric) for read in query.reads)


def _metric_of(about: About, registry: MetricRegistry) -> tuple[str, ...]:
    """What a series measures: its metric, or the metrics its named query reads (histograms by their name)."""
    name = about.series.split("{", 1)[0]
    if name:
        return (SERIES_SUFFIX.sub("", name),)
    query = registry.queries.get(about.query_name)
    if query is None:
        return (about.query_name,)
    return tuple(sorted({SERIES_SUFFIX.sub("", read) for read in query.reads}))


def compare_windows(
    run: str | Path | Run,
    a: str | None,
    b: str | None,
    contains: str | None = None,
    registry: MetricRegistry | None = None,
) -> list[Difference]:
    """Each series in two windows the caller chooses, ranked by how much their medians differ.

    Neither window is a reference: the change is b minus a, also given in the series' noise and as a share of its
    query's scale. A series with samples in one window only (one that starts or stops between them, such as the
    throughput of a test) has no change, and ranks by its level in that window as a share of the scale. The same
    series read by two queries of one metric, with the same values, is listed once.
    """
    run = _run(run)
    registry = registry or load_registry()
    scales = _scales(run, registry)
    window_a, window_b = run.window(a), run.window(b)
    differences = []
    for series in _matching(run, contains):
        about = _about(series, registry)
        timed = _values(series, registry)
        summary_a, summary_b = _summary(about, window_a, timed), _summary(about, window_b, timed)
        change = noise = None
        level = 0.0  # what ranks it, as a share of the scale
        if summary_a.median is not None and summary_b.median is not None:
            change = summary_b.median - summary_a.median
            sigma = _noise([value for _, value in timed])
            noise = round(change / sigma, 1) if sigma else None
            level = change
        elif summary_a.median is not None or summary_b.median is not None:
            level = summary_a.median if summary_b.median is None else summary_b.median
        scale = scales[_scale_key(series)]
        share = round(abs(level) / scale, 3) if scale else 0.0
        differences.append(Difference(about, summary_a, summary_b, change, noise, share))
    return _once(sorted(differences, key=lambda d: -d.share), registry)


def _once(differences: list[Difference], registry: MetricRegistry) -> list[Difference]:
    """The differences without repeats: a series two queries of one metric read with the same values comes once."""
    seen: set[tuple[object, ...]] = set()
    kept = []
    for difference in differences:
        about, a, b = difference.about, difference.a, difference.b
        key = (about.series, _metric_of(about, registry), a.samples, a.median, b.samples, b.median)
        if key not in seen:
            seen.add(key)
            kept.append(difference)
    return kept


def timeline(
    run: str | Path | Run, found: list[Shift] | None = None, top: int | None = 30, window: str | None = None
) -> list[Event]:
    """Sections, UEs seen, lost or moved, bursts of error lines, and the ``top`` largest shifts, in time order."""
    run = _run(run)
    origin = run.origin
    events = [event for section in run.sections for event in _section_events(section)]
    events += _cached(_ue_events, run.directory / "ue_context" / "history.jsonl")
    events += _cached(_log_bursts, run.directory / "logs" / "loki.jsonl")
    found = shifts(run) if found is None else found
    events += [
        _shift_event(shift) for shift in (found if top is None else [s for s in found if s.kind == "shift"][:top])
    ]
    chosen = run.window(window)
    return [
        Event(time=time, offset=round(time - origin, 1), kind=kind, what=what, evidence=evidence)  # type: ignore[arg-type]
        for time, kind, what, evidence in sorted(events, key=lambda event: event[0])
        if chosen.start <= time < chosen.end or window is None
    ]


def around(run: str | Path | Run, offset: float, within: float = 5.0, found: list[Shift] | None = None) -> list[Event]:
    """Everything within ``within`` seconds of a moment (seconds from the run's first section): every shift, UE,
    error burst and section mark there, nearest first.
    """  # noqa: D205
    run = _run(run)
    events = timeline(run, found, top=None, window=f"{offset - within}:{offset + within}")
    return sorted(events, key=lambda event: abs(event.offset - offset))


# --- reading a run --------------------------------------------------------------------------------------------------


def _run(run: str | Path | Run) -> Run:
    return run if isinstance(run, Run) else load_run(run)


def _sections(directory: Path) -> list[Window]:
    path = directory / "timeline_events.jsonl"
    if not path.is_file():
        raise ValueError(f"{directory} has no timeline_events.jsonl: not an experiment run")
    starts: dict[str, float] = {}
    sections = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if event.get("level") != "section":
            continue
        if event.get("phase") == "start":
            starts[event["name"]] = float(event["epoch"])
        elif event.get("phase") == "end" and event["name"] in starts:
            sections.append(
                Window(event["name"], starts.pop(event["name"]), float(event["epoch"]), event.get("status"))
            )
    return sorted(sections, key=lambda section: section.start)


def _queries(directory: Path) -> dict[str, str]:
    """Each query's PromQL text by name, from prometheus_export_summary.json ({} if it is missing or unreadable)."""
    try:
        summary = json.loads((directory / "prometheus_export_summary.json").read_text(encoding="utf-8"))
        return {str(item["name"]): str(item.get("query", "")) for item in summary.get("queries", [])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _series(directory: Path) -> list[Series]:
    # the export is compressed; runs recorded before have an uncompressed CSV
    path = directory / "prometheus_timeseries.csv.gz"
    if not path.is_file():
        path = directory / "prometheus_timeseries.csv"
    if not path.is_file():
        return []
    queries = _queries(directory)
    found: dict[tuple[str, str], Series] = {}
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            value = _float(row.get("value"))
            time = _float(row.get("timestamp"))
            if value is None or time is None:
                continue
            labels = {
                key: str(val)
                for key, val in json.loads(row.get("metric_json") or "{}").items()
                if key not in SCRAPE_LABELS and val not in ("", None)
            }
            key = (row["query_name"], json.dumps(labels, sort_keys=True))
            if key not in found:
                # runs recorded before the text moved to the summary repeat it on every row
                query = row.get("query") or queries.get(row["query_name"], "")
                found[key] = Series(row["query_name"], query, labels)
            found[key].samples.append((time, value))
    for series in found.values():
        series.samples.sort()
    return list(found.values())


def _float(text: str | None) -> float | None:
    try:
        value = float(text) if text not in (None, "") else None
    except ValueError:
        return None
    return value if value is not None and math.isfinite(value) else None


def _matching(run: Run, contains: str | None) -> list[Series]:
    return [series for series in run.series if not contains or contains in series.name + series.query_name]


# --- what a series is -------------------------------------------------------------------------------------------


def _about(series: Series, registry: MetricRegistry) -> About:
    metric = _metric(registry, series)
    cumulative = _cumulative(series, metric)
    return About(
        series=series.name,
        query_name=series.query_name,
        query=series.query,
        unit=_unit(series, metric, cumulative),
        meaning=_meaning(registry, series, metric),
        better=metric.better if metric else None,
        compared="increase per second" if cumulative else "values",
    )


def _metric(registry: MetricRegistry, series: Series) -> Metric | None:
    """The registry's entry for the series' metric: its __name__, else the first metric its named query reads."""
    if "__name__" in series.labels:
        entry = registry.describe(series.labels["__name__"])
    else:
        query = registry.queries.get(series.query_name)
        entry = registry.describe(query.reads[0]) if query and query.reads else registry.describe(series.query_name)
    return entry if isinstance(entry, Metric) else None


def _cumulative(series: Series, metric: Metric | None) -> bool:
    """Whether the series is a running total read as it is (no rate or increase in its query)."""
    if re.search(r"\b(rate|irate|increase|delta|deriv)\s*\(", series.query):
        return False
    if metric is not None and metric.type in ("histogram", "summary"):
        return re.search(r"_(sum|count|bucket)$", series.labels.get("__name__", "")) is not None  # its raw totals
    if metric is not None:
        return metric.type == "counter" or "running total" in metric.meaning
    return bool(re.search(r"[a-z0-9]_total\b", series.labels.get("__name__") or series.query))


# Units a named query gives its result, from its name: the metric it reads may be in another (ns read as ms).
QUERY_UNITS = [
    (r"_ms(_|$)", "ms"),
    (r"_bps(_|$)", "bit/s"),
    (r"_mbps(_|$)", "Mbit/s"),
    (r"_hz(_|$)", "per second"),
    (r"_mib(_|$)", "MiB"),
    (r"_cores(_|$)", "CPU cores"),
    (r"bytes_per_second", "bytes/s"),
    (r"(drops|errors)_per_second", "per second"),
    (r"seconds_per_second|_fraction(_|$)", "ratio"),
    (r"_db(_|$)", "dB"),
    (r"_bytes$", "bytes"),
    (r"_seconds$", "seconds"),
]


def _unit(series: Series, metric: Metric | None, cumulative: bool) -> str | None:
    """The unit of a series' values as analysed: the query's, else its metric's (per second for a running total)."""
    if "__name__" not in series.labels:
        for pattern, unit in QUERY_UNITS:
            if re.search(pattern, series.query_name):
                return unit
    if metric is None or metric.unit is None:
        return None
    return f"{metric.unit}/s" if cumulative else metric.unit


def _meaning(registry: MetricRegistry, series: Series, metric: Metric | None) -> str | None:
    query = registry.queries.get(series.query_name) if "__name__" not in series.labels else None
    if query:
        return query.meaning
    return metric.meaning if metric else None


def _overhead(series: Series, namespace: str | None) -> bool:
    """Whether the series is the CPU or memory of one of NADOR's own pods."""
    return (
        bool(namespace)
        and series.query_name.startswith(("container_", "pod_"))
        and (series.labels.get("namespace") == namespace)
    )


# --- the computations -----------------------------------------------------------------------------------------------


def _values(series: Series, registry: MetricRegistry) -> list[tuple[float, float]]:
    """The series' (time, value) pairs; for a running total, its increase per second between samples."""
    if not _cumulative(series, _metric(registry, series)):
        return series.samples
    pairs = zip(series.samples, series.samples[1:], strict=False)
    return [(t1, max(v1 - v0, 0.0) / (t1 - t0)) for (t0, v0), (t1, v1) in pairs if t1 > t0]


def _noise(values: list[float]) -> float:
    """The series' sample-to-sample noise: a robust standard deviation from consecutive differences.

    Level shifts barely change it, since only the few differences across a shift are large.
    """
    differences = [abs(b - a) for a, b in zip(values, values[1:], strict=False)]
    return statistics.median(differences) * 1.4826 / math.sqrt(2) if differences else 0.0


def _scale_key(series: Series) -> tuple[str, str]:
    """What a scale is computed over: the query, and its metric for a query that matches several."""
    return series.query_name, series.labels.get("__name__", "")


def _scales(run: Run, registry: MetricRegistry) -> dict[tuple[str, str], float]:
    """Each query's scale (each metric's, for a query matching several): the 95th percentile of its absolute values,
    over every series.
    """  # noqa: D205
    values: dict[tuple[str, str], list[float]] = defaultdict(list)
    for series in run.series:
        values[_scale_key(series)] += [abs(value) for _, value in _values(series, registry)]
    return {key: _percentile(sorted(found), 0.95) for key, found in values.items()}


def _percentile(ordered: list[float], q: float) -> float:
    return ordered[int(q * (len(ordered) - 1))] if ordered else 0.0


def _summary(about: About, window: Window, timed: list[tuple[float, float]]) -> Summary:
    inside = [(time, value) for time, value in timed if window.start <= time < window.end]
    if not inside:
        return Summary(about, window.name, 0)
    values = [value for _, value in inside]
    ordered = sorted(values)
    intervals = [b - a for (a, _), (b, _) in zip(inside, inside[1:], strict=False)]
    usual = statistics.median(intervals) if intervals else 0.0
    return Summary(
        about=about,
        window=window.name,
        samples=len(values),
        minimum=ordered[0],
        maximum=ordered[-1],
        mean=statistics.fmean(values),
        median=statistics.median(values),
        p5=_percentile(ordered, 0.05),
        p95=_percentile(ordered, 0.95),
        stdev=statistics.stdev(values) if len(values) > 1 else 0.0,
        first=values[0],
        last=values[-1],
        slope=_slope(inside),
        gaps=sum(interval > GAP * usual for interval in intervals) if usual else 0,
    )


def _slope(timed: list[tuple[float, float]]) -> float | None:
    """The least-squares trend of the values, per second."""
    if len(timed) < 2:  # noqa: PLR2004 - a line needs two points
        return None
    t0 = timed[0][0]
    times = [time - t0 for time, _ in timed]
    values = [value for _, value in timed]
    mean_t, mean_v = statistics.fmean(times), statistics.fmean(values)
    spread = sum((t - mean_t) ** 2 for t in times)
    return sum((t - mean_t) * (v - mean_v) for t, v in zip(times, values, strict=True)) / spread if spread else 0.0


def _series_shifts(
    run: Run, about: About, timed: list[tuple[float, float]], scale: float, whole: Window
) -> list[Shift]:
    """A series' level shifts (binary segmentation), and whether it starts late or stops early in the run."""
    values = [value for _, value in timed]
    sigma = _noise(values)
    points = _split_points(values, sigma, scale)
    found = []
    bounds = [0, *points, len(values)]
    # the noise a shift is measured in: never below 1 % of the query's scale nor MIN_LEVEL of the shift's level
    moving = max(sigma, _spread(values, bounds), 0.01 * scale, 1e-12)
    for i, point in enumerate(points):
        before = statistics.median(values[bounds[i] : point])
        after = statistics.median(values[point : bounds[i + 2]])
        change = after - before
        floor = max(moving, MIN_LEVEL * max(abs(before), abs(after)))
        found.append(
            Shift(
                about=about, kind="shift", time=timed[point][0], offset=round(timed[point][0] - run.origin, 1),
                before=before, after=after, samples_before=point - bounds[i], samples_after=bounds[i + 2] - point,
                noise=round(change / floor, 1), share=round(abs(change) / scale, 3) if scale else 0.0,
            )
        )  # fmt: skip
    intervals = [b - a for (a, _), (b, _) in zip(timed, timed[1:], strict=False)]
    late = GAP * max(statistics.median(intervals), 1.0)
    if timed[0][0] - whole.start > late:
        first = statistics.median(values[: bounds[1] if points else len(values)])
        found.append(
            Shift(about, "starts", timed[0][0], round(timed[0][0] - run.origin, 1), None, first, 0, bounds[1], None,
                  round(abs(first) / scale, 3) if scale else 0.0)
        )  # fmt: skip
    if whole.end - timed[-1][0] > late:
        last = statistics.median(values[bounds[-2] if points else 0 :])
        found.append(
            Shift(about, "stops", timed[-1][0], round(timed[-1][0] - run.origin, 1), last, None,
                  len(values) - bounds[-2], 0, None, round(abs(last) / scale, 3) if scale else 0.0)
        )  # fmt: skip
    return found


def _spread(values: list[float], bounds: list[int]) -> float:
    """How much a series moves around its levels between its shifts, as a standard deviation would say for noise.

    The mean absolute deviation, not its median: a series that keeps moving between more levels than the shifts kept
    is spread around them for many of its samples, even when exact for most.
    """
    deviations = []
    for lo, hi in itertools.pairwise(bounds):
        level = statistics.median(values[lo:hi])
        deviations += [abs(value - level) for value in values[lo:hi]]
    return math.sqrt(math.pi / 2) * statistics.fmean(deviations) if deviations else 0.0


def _split_points(values: list[float], sigma: float, scale: float) -> list[int]:
    """Where a series changes level: binary segmentation, each split confirmed by the medians of its two sides.

    A split the medians do not confirm, though its means differ clearly, is still searched on both sides, then tried
    again between the shifts found around it: a change that goes back (up for a while, then down) has medians alike
    on either side of its start over the whole series, and is found only once its end splits it off.
    """
    points: list[int] = []
    doubtful: list[int] = []
    segments = [(0, len(values))]
    explore = SHIFT * max(sigma, MIN_SCALE * scale)  # a split this clear in its means is searched further
    while segments and len(points) < MAX_SHIFTS:
        lo, hi = segments.pop()
        found = _best_split(values, lo, hi)
        if found is None:
            continue
        split, score = found
        if _confirmed(values, (lo, split, hi), sigma, scale):
            points.append(split)
        elif score > explore:
            doubtful.append(split)
        else:
            continue
        segments += [(lo, split), (split, hi)]
    retried = True
    while retried and doubtful and len(points) < MAX_SHIFTS:
        retried = False
        for split in list(doubtful):
            lo = max((p for p in points if p < split), default=0)
            hi = min((p for p in points if p > split), default=len(values))
            if split in points or (
                split - lo >= MIN_SEGMENT and hi - split >= MIN_SEGMENT
                and _confirmed(values, (lo, split, hi), sigma, scale)
            ):  # fmt: skip
                doubtful.remove(split)
                if split not in points:
                    points.append(split)
                    retried = True
    return sorted(points)


def _confirmed(values: list[float], sides: tuple[int, int, int], sigma: float, scale: float) -> bool:
    """Whether the medians of values[lo:split] and values[split:hi] (``sides``) differ by a shift: in noise, in share
    of the value and in share of the scale.
    """  # noqa: D205
    lo, split, hi = sides
    left, right = statistics.median(values[lo:split]), statistics.median(values[split:hi])
    change = abs(right - left)
    return not (
        change < SHIFT * sigma or change < MIN_RELATIVE * max(abs(left), abs(right)) or change < MIN_SCALE * scale
    )


def _best_split(values: list[float], lo: int, hi: int) -> tuple[int, float] | None:
    """The split of values[lo:hi] that best separates two means (CUSUM statistic), each side ``MIN_SEGMENT`` long,
    with its score: the difference of the means, weighted by the sides' lengths.
    """  # noqa: D205
    if hi - lo < 2 * MIN_SEGMENT:
        return None
    total = sum(values[lo:hi])
    n = hi - lo
    best, best_score, running = None, 0.0, 0.0
    for k in range(lo, hi - 1):
        running += values[k]
        left = k - lo + 1
        if left < MIN_SEGMENT or n - left < MIN_SEGMENT:
            continue
        score = abs(running / left - (total - running) / (n - left)) * math.sqrt(left * (n - left) / n)
        if score > best_score:
            best, best_score = k + 1, score
    return None if best is None else (best, best_score)


def _number(value: float | None) -> str:
    return "none" if value is None else f"{value:.4g}"


# --- events -----------------------------------------------------------------------------------------------------


def _shift_event(shift: Shift) -> tuple[float, str, str, str]:
    metric = shift.about.series.split("{", 1)[0] or shift.about.query_name  # its metric, for a query matching several
    unit = f" {shift.about.unit}" if shift.about.unit else ""
    if shift.kind == "starts":
        return (shift.time, "shift", f"{metric} starts", f"{shift.about.series}: {_number(shift.after)}{unit}")
    if shift.kind == "stops":
        return (shift.time, "shift", f"{metric} stops", f"{shift.about.series}: last {_number(shift.before)}{unit}")
    direction = "rises" if (shift.after or 0) > (shift.before or 0) else "falls"
    evidence = f"{_number(shift.before)} -> {_number(shift.after)}{unit}, {shift.noise} times its noise"
    return (shift.time, "shift", f"{metric} {direction}", f"{shift.about.series}: {evidence}")


def _section_events(section: Window) -> list[tuple[float, str, str, str]]:
    end = f"section {section.name} ended" + (f" ({section.status})" if section.status else "")
    duration = f"{section.end - section.start:.1f} s"
    return [
        (section.start, "section", f"section {section.name} started", duration),
        (section.end, "section", end, duration),
    ]


def _cached(read: object, path: Path) -> list[tuple[float, str, str, str]]:
    """The events ``read`` finds in a file, read again only when the file changes."""
    if not path.is_file():
        return []
    return list(_events_of(read, str(path), path.stat().st_mtime))


@cache
def _events_of(read: object, path: str, mtime: float) -> tuple[tuple[float, str, str, str], ...]:  # noqa: ARG001
    return tuple(read(Path(path)))  # type: ignore[operator]


def _ue_events(path: Path) -> list[tuple[float, str, str, str]]:
    """UEs that appear in, disappear from or change gNB in the UE mapper's samples (ue_context/history.jsonl)."""
    events = []
    known: dict[str, dict[str, str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        sample = json.loads(line)
        if sample.get("status") != "ok":
            continue
        time = float(sample.get("request_started_at", 0))
        seen = {ue["imsi"]: ue for ue in sample.get("ues", []) if ue.get("imsi")}
        for imsi, ue in seen.items():
            where = f"ue_ip {ue.get('ue_ip')}, gNB {ue.get('gnb_id')}, slice {ue.get('slice_id')}"
            if imsi not in known:
                events.append((time, "ue", f"UE {imsi} seen", where))
            elif known[imsi].get("gnb_id") != ue.get("gnb_id"):
                events.append(
                    (time, "ue", f"UE {imsi} moved to gNB {ue.get('gnb_id')}", f"from gNB {known[imsi].get('gnb_id')}")
                )
            elif (known[imsi].get("ul_teid"), known[imsi].get("dl_teid")) != (ue.get("ul_teid"), ue.get("dl_teid")):
                events.append((time, "ue", f"UE {imsi} has new tunnels (session set up again)", where))
        events += [
            (time, "ue", f"UE {imsi} no longer seen", f"last ue_ip {known[imsi].get('ue_ip')}")
            for imsi in sorted(set(known) - set(seen))
        ]
        known = seen
    return events


def _log_bursts(path: Path) -> list[tuple[float, str, str, str]]:
    """Bursts of error lines per pod and container (logs/loki.jsonl): ``MIN_BURST`` lines or more, close together."""
    errors: dict[str, list[tuple[float, str]]] = defaultdict(list)
    with path.open(encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            row = json.loads(line)
            text = row.get("line", "")
            if ERROR_LINE.search(text):
                labels = row.get("labels", {})
                source = f"{labels.get('namespace', '?')}/{labels.get('pod', '?')}/{labels.get('container', '?')}"
                errors[source].append((int(row["timestamp_ns"]) / 1e9, text))
    events = []
    for source, lines in errors.items():
        lines.sort()
        burst = [lines[0]] if lines else []
        for line in [*lines[1:], (math.inf, "")]:
            if line[0] - burst[-1][0] <= BURST_GAP:
                burst.append(line)
                continue
            if len(burst) >= MIN_BURST:
                span = burst[-1][0] - burst[0][0]
                events.append(
                    (burst[0][0], "logs", f"{len(burst)} error lines from {source} in {span:.1f} s", burst[0][1][:200])
                )
            burst = [line]
    return events
