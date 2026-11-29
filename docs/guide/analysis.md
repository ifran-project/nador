# Analysing a run

`nador.analysis` reads a recorded run's folder (see [Experiments](experiments.md)) and does plain arithmetic on its
series. It assumes nothing about what the run's sections mean: no section is taken as a baseline. You, or an agent,
decide what to compare. The [metric registry](metrics.md) says what each series measures, its unit, and which way is
better, as information.

```python
from nador.analysis import around, compare_windows, shifts, summarize, timeline

found = shifts("results/run1")                       # where each series changes level
for shift in found[:10]:
    print(f"{shift.offset:6.1f} s  {shift.about.series}: {shift.before} -> {shift.after} {shift.about.unit}")

for event in around("results/run1", 17.6, within=3):  # what happened near a moment
    print(event.offset, event.kind, event.what)

summarize("results/run1", "12:30", contains="ue_dl_brate")             # any window
compare_windows("results/run1", "downlink", "uplink", contains="rtt")  # two windows you choose
```

A **window** is a section's name, `"start:end"` in seconds from the run's first section (`"12:30"`, `"-5:10"`), or
`None` for the whole run.

## Where each series changes: `shifts`

Each series is looked at on its own:
- **A level shift** splits it in two parts whose medians differ enough: at least 5 times its sample-to-sample noise,
  10 % of its value, and 2 % of its query's scale (the 95th percentile of the query's values, per metric for a query
  matching several), so that a series near zero doesn't count.
- **Noise** is measured from the differences between consecutive samples, so the shift itself barely affects it.
- **Up to 5 shifts per series:** each part is split again (binary segmentation).
- **Starts and stops:** a series starts when its first sample comes well after the run's start, such as an RTT that
  only exists with traffic, and stops the other way round.

Running totals (counters, and OAI's HARQ rounds and errors) are analysed by their increase per second. The CPU and
memory of NADOR's own pods are left out unless `monitoring_namespace=None`.

**Which shifts come first:** the ones that stand out most from how their series moves anyway.
- **How much a shift stands out** (`noise`): its size in the series' noise, the larger of its sample-to-sample noise
  and its spread around its own levels, and never less than 2% of the level. A CPU that keeps moving by half a core
  stands out less than an RTT that sat still and then rose by 20 ms.
- **5G and probe metrics first:** the registry's metrics come before the platform's (nodes, containers, Kubernetes,
  Prometheus).
- **One change, once:** the same metric changing in several series at about the same moment (an RTT's mean and its
  percentiles, one series per PRB) comes once; its other series come after all the other shifts.

Each shift is the evidence of one finding:
- the series (`ue_dl_brate{pci="1",rnti="4601"}`), its query, unit and meaning;
- when it happened (`offset`);
- the medians before and after, with their sample counts;
- the size, in the series' noise (`noise`, how shifts rank) and as a share of the query's scale (`share`).

## Any window: `summarize`

For each series: samples, minimum, maximum, mean, median, 5th and 95th percentiles, standard deviation, first and last
value, trend (slope per second), and gaps (intervals more than 3 times the usual one).

## Two windows: `compare_windows`

The same series in windows a and b, and how much their medians differ, in noise and as a share of the scale. Neither
window is a reference. Series with samples in only one of them come last.

## What happened when: `timeline` and `around`

One list in time order, with each event's offset from the first section:
- sections starting and ending;
- UEs seen, no longer seen, moved to another gNB, or given new tunnels, from the UE context sampled during the run;
- bursts of error lines per pod and container in the run's logs (a count such as `dlsch_errors 0` is not an error);
- the largest shifts.

`around(run, offset, within)` gives every event within a few seconds of a moment, nearest first: what changed with it.

These are observations, not explanations. Things that happen together are worth a look. Whether one caused the other
is checked with another run.
