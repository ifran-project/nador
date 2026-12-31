# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Changes up to 1.0.0 are listed in the [GitHub releases](https://github.com/ifran-project/nador/releases).

## [Unreleased]

### Added
- `Iperf.run` and `Iperf.client` take more iperf3 client options, such as `"-P", "4"` for four streams or
  `"-u", "-b", "50M"` for UDP at a fixed rate. Without them, the test is one TCP stream as before.
- `ExperimentRun.add_section(name, start, end)` records a section timed elsewhere, such as an iperf3 test from its
  own report: without the seconds spent starting it and reading its report on the UE, which made a 20 s test's
  section last about 30 s.
- `rtt` has a `debug` option: `true` makes its probes export `gtp_teid_latency_debug_events_total` (each packet they
  store, each ACK they match or miss) and log the same events, to diagnose them. **Profiles that turn `rtt` on must
  list it** (`debug: false` keeps today's behaviour).
- `rtt` records loss recovery apart from the RTT, with the nador-images probes that export it: when a retransmission
  releases an ACK, the delay goes to `gtp_tcp_recovery_delay_seconds` and `gtp_tcp_recovery_held_total`, not to
  `gtp_teid_latency_*` (Karn's rule). Queries `tcp_recovery_delay_mean_ms_5s`, `tcp_recovery_hz_5s` and
  `tcp_recovery_held_hz_30s`.
- `csi` works on OAI gNBs and DUs with a Benetel RU (O-RAN 7.2): NADOR selects their CSI image, whose tag is fixed. The
  CSI guide says where each CSI image is set and when to update it.

### Changed
- Every metric of the registry has a `unit`. The 180 that had none (CQI, MCS, rank, counters, booleans...) now say
  what they count or that they are an `index`, an `identifier`, a `boolean`, an `info` series (always 1) or a `state`
  code, so that a missing unit is no longer mistaken for a unitless value. `fivegs_amffunction_rm_regtime` says
  `unknown`: Open5GS 2.8.0 declares it but never observes it.
- `ExperimentRun` writes its samples to `prometheus_timeseries.csv.gz`, a gzip-compressed CSV, instead of
  `prometheus_timeseries.csv`. Each row repeats its series' labels (`metric_json`), which compress about 100 times:
  a 4-minute run with `record_registry_metrics` wrote 2.4 GB before. The file is still a CSV: `zcat` and pandas
  `read_csv` read it as it is.
- Each query's PromQL text is written once, in `prometheus_export_summary.json`, instead of on every sample (the
  `query` column is gone, also from the CSVs under `by_window/`). With `record_registry_metrics` it was half of the
  CSV, since a registry query names every metric of its group.
- `load_run` and the split by window read both formats: runs recorded before keep working.
- `csi` on an OCUDU DU with a USRP is refused before deployment: its CSI image is not published.

### Fixed
- CSI guide: a time marker precedes the rows of its batch, and OAI keeps the phase slope of the timing offset.
- `CsiLiveView` shows the CSI visualizer v9.1: the delay spread, the coherence bandwidth and the views of files with
  several antennas were wrong in v9.0. Every figure is now explained.
- `compare_windows` ranks a series that has samples in one window only (one that starts or stops between them,
  such as the throughput of a traffic test) by its level there; it came last before, even when it was the largest
  difference. A series that two queries of one metric read with the same values (`container_cpu_cores` and
  `container_cpu_cores_30s_any`) is listed once.
- `monitoring.remove()` failed on Kubernetes 1.35 and later: the cleanup Job could not stop the NGAP and PFCP
  sniffers, since exec over a WebSocket now needs `create` on `pods/exec`, and the uninstall left the controller's
  probe pods behind (#78). The monitoring role grants it.
- The RTT probes no longer report the age of an old data packet as a round-trip time when an ACK is processed before
  the data it acknowledges (nador-images#20). Core-side means, where the round trip is under a millisecond, reached
  tens of milliseconds.
- After `monitoring.remove()`, the RNTI mapper, UE mapper and OAI KPI calculator pods kept running until Kubernetes
  killed them 30 s later: their process ignored SIGTERM (nador-images#21). A monitoring deployed again at once could
  run the old RNTI mapper next to the new one, with `ran_ue_info` twice.

## [1.2.0] - 2026-11-28

### Fixed
- `configure_ran_monitoring` with `ran_kpis` gives OAI gNBs, CUs and DUs NADOR's OAI charts, whose metrics-parser
  sidecar exports their KPIs, as it already did for `csi`. Before, only notebooks that set the charts by hand had OAI
  KPIs: a RAN deployed otherwise, such as by an agent through IFRAN's MCP server, had none. A chart of your own is
  kept, and an OAI RAN already deployed without NADOR's charts is refused, since it must be deployed again.
- The OAI metrics parser image reads OAI 2026.w42's stats files correctly (nador-images#15): the downlink and uplink
  CCE failures apart (`oai_gnb_mac_dl_cce_fail`, `oai_gnb_mac_ul_cce_fail`), each PRB's I0 at its own index,
  negative values (PRACH I0, ULSCH power, power headroom), any number of HARQ rounds (`oai_gnb_mac_dlsch_rounds` and
  `oai_gnb_mac_ulsch_rounds` with a `round` label), and the UE's average SINR (`oai_gnb_mac_avg_sinr_db`). The former
  `oai_gnb_mac_cce_fail` and `oai_gnb_mac_*sch_rounds_a` to `_d` are deprecated; the metric registry says so and
  describes the new metrics.
- The named queries `same_packet_upf_rtt_mean_ms`, `same_packet_gnb_rtt_mean_ms` and `same_packet_gap_mean_ms`
  returned nothing: they read the packet pairer's histograms (`*_observed_ns`) now, as their 5 s versions do, instead
  of its gauges.
- OCUDU Grafana dashboard with several DUs or gNBs: a `RAN component` selector filters the RAN panels, each curve is
  named after its component (`du01 · ue_rnti=...`), totals are given per component, and connected UEs are counted
  per cell, since two DUs can give a UE the same RNTI. The CPU and memory panels show the DU, CU, CU-CP and CU-UP
  pods as well as the gNB pod.
- OCUDU UEs are named in the dashboard panels per RNTI and in a UE identity table, as with OAI. The OCUDU collector
  writes the C-RNTI in hex (`rnti="4601"`), as OCUDU logs it and the RNTI mapper reports it, instead of in decimal
  (`17921`); this also changes the `rnti` label of the exported OCUDU KPIs. With an OCUDU CU-CP and several DUs, the
  RNTI mapper names the DU of each UE (needs the rnti-mapper image of nador-images with the DU table).
- OAI and OCUDU dashboards with several cells on one gNB or DU: a UE is named by its cell (`pci` of the RNTI mapper)
  when the mapper knows it, else by its RNTI only when no other UE of the component has that RNTI, and never with a
  guessed name. The OAI panels and the RRC ARFCN and SCS show the cell (`pci`) of each curve, and the UE identity table
  its PCI. The uplink PRB saturation of a UE uses the PRBs of its cell when the gNB lists its cells. Needs the
  nador-images oai-gnb-metrics-parser 2026.w46-1 and rnti-mapper images with the cell labels; with older images the
  panels show what they showed before. What is per pod and per cell, and the one unsupported case (the L1 metrics of
  an OAI pod with several cells), are in the profile guide.

### Added
- `ExperimentRun(..., record_registry_metrics=True)` also records every metric of the metric registry, one query per
  layer (a histogram by its `_sum` and `_count`), so a run's analysis sees every RAN, core and probe metric, not only
  the named queries.
- Analysis of a recorded run (`nador.analysis`), with operations that assume nothing about what its sections mean:
  `shifts` finds where each series changes level, starts or stops, from the series itself, and both ends
  of a change that goes back (a delay for a while), those that stand out most from how their series moves anyway
  first, the 5G and probe metrics before the platform's; `summarize` gives a
  series' statistics over any window (range, percentiles, spread, trend, gaps); `compare_windows` compares two
  windows the caller chooses; `timeline` and `around` put sections, UEs seen, lost or moved, bursts of error lines and
  shifts in time order. Each result carries its query, labels, values and samples, and the metric registry's meaning,
  unit and better direction.
- A metric registry (`assets/metric_registry.yaml`, read with `nador.metric_registry.load_registry()`): what each
  RAN, core and probe metric means, its unit, which way is good, the labels that identify a UE, how to aggregate it
  and which profile metric collects it; the platform's metrics by family; and NADOR's named queries with the metrics
  they read. Each metric was checked against the code that produces it (nador-images, OAI 2026.w42, OCUDU
  release_26_04, Open5GS 2.8.0), which its entry cites, and `caveats` say where a metric is wrong or empty: for
  example `mac_throughput` stays empty with OAI 2026.w42 to 2026.w47, which print no per-LCID byte counts. They also
  say when a metric is only exported after an event or with a setting, so its absence is not read as a fault: OAI's
  SINR, CQI, RI and PMI only with SINR or CSI reports from the UE, Open5GS's failure counters only after a first
  failure, its GTP-C peer counters only with a 4G core; and when it never is: Open5GS 2.8.0 compiles out its N3
  packet and per-QoS volume counters (`fivegs_ep_n3_gtp_*`, always 0 or absent; NADOR's `gtp_throughput_*` count N3
  traffic). `describe` also takes the `_created` series a Python exporter adds to a counter or histogram.
- Loki queries can read the newest lines first (`query_logs(direction="backward")`).
- A warning when an OAI gNB or DU pod serves several cells, whose L1 metrics are then not per cell: the OAI
  dashboard's "Cells per gNB/DU pod" panel turns red, and `ExperimentRun` raises a `RuntimeWarning` and records it
  under `warnings` in `experiment_metadata.json`.

### Changed
- **Breaking:** NADOR requires IFRAN 0.0.7.
- NADOR reaches a node the way IFRAN does: with the deployment SSH defaults (`params.ssh`) under the node's own
  `ssh_info`. This applies to its Ansible runs, its Prometheus and Loki tunnels, CSI collection and the CSI live view,
  and `Iperf`. The SSH connection timeout is the `timeout` of these settings (30 s by default) instead of a fixed 10 s.
- `Iperf` runs its server-side commands through IFRAN's `ProvisioningManagement`, like the rest of NADOR, and
  installs iperf3 on the server node only when it is missing.
- Examples: the Grafana tunnel cell builds its command with `nador.ssh`, and the R2Lab examples call
  `ue.configure()` before `ue.connect()`, which IFRAN 0.0.7 requires for COTS UEs.
- The changelog check skips the image update pull requests that nador-images opens.
- The OAI metrics parser of NADOR's OAI charts is pinned in `images.json` (`oai_gnb_metrics_parser`) and updated by
  the nador-images pull requests like the other images; a profile cannot override it (`images:`), as it is deployed
  with the RAN.

## [1.1.1] - 2026-11-25

### Fixed
- `HandoverWatch` with OCUDU: the report checks step 5, the random access response of the target DU (its RAR to
  the RA-RNTI of the dedicated preamble), and says when the target DU detected the preamble but sent no RAR.

## [1.1.0] - 2026-11-24

### Added
- CSI (channel state information) as a profile metric, `metrics.ran.csi`: OAI and OCUDU gNBs and DUs log it with
  their CSI logger image, and `ExperimentRun(collect_csi=True)` collects it cut by section.
- `configure_ran_monitoring(ran, config)`: one call, before `ran.deploy()`, for everything the profile needs from
  the RAN (OCUDU metrics, CSI logger).
- RNTI mapper: names the UE behind each RNTI in the dashboards (`ran_ue_info`), for OAI and OCUDU RANs with OAI,
  Open5GS or free5gc cores.
- `nador.handover.HandoverWatch`: checks an F1 handover step by step in the OAI or OCUDU logs.
- `iperf_summary`: the throughput of every iperf test of a run.
- Log export controls: `loki_drop` and `ran_log_filter` leave chosen gNB log lines out of a run's export,
  `loki_warn_lines` warns before a large export, and `logs/summary.json` records how long it took.
- Documentation site, with guides to the profile, probes, experiments, logs, CSI and handovers.

### Changed
- `configure_ran_kpis` is no longer exported by `nador`: call `configure_ran_monitoring`.
- A profile with `throughput` and no AMF, SMF and UPF targets is refused when it is read, as with `rtt`.
- The UPF panels of the dashboards show every UPF, of any core, and memory as used, not as a rate.
- `monitoring.output()` writes the profile without its default metrics.

### Fixed
- `deploy_probe` and `remove_probe` keep the deployment model truthful when an installation fails.
- An unpinned CSI logger is refused before deployment, instead of failing the experiment run.
- OCUDU log settings that hide what monitoring reads are refused before deployment.
- IMSIs read as octal numbers in the UE names of the RNTI mapper.

[Unreleased]: https://github.com/ifran-project/nador/compare/v1.2.0...develop
[1.2.0]: https://github.com/ifran-project/nador/compare/v1.1.1...v1.2.0
[1.1.1]: https://github.com/ifran-project/nador/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/ifran-project/nador/compare/v1.0.0...v1.1.0
