#!/usr/bin/env python3
"""
Writes the Grafana dashboards (monitoring/grafana/dashboards/*.json).  Grafana provisions them
read-only, so change them here and rerun (Grafana picks the files up within 30 s):

    python3 monitoring/build_dashboards.py
"""
from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parent / "grafana" / "dashboards"
PROM = {"type": "prometheus", "uid": "prom"}
LOKI = {"type": "loki", "uid": "loki"}
RUN_SHORT = {"matcher": {"id": "byName", "options": "run"}}


class Board:
    def __init__(self, uid: str, title: str, refresh: str = "30s", time_from: str = "now-6h"):
        self.uid, self.title, self.refresh, self.time_from = uid, title, refresh, time_from
        self.panels: list[dict] = []
        self.vars: list[dict] = []
        self.x = self.y = self.row_h = 0

    def _place(self, w: int, h: int) -> dict:
        if self.x + w > 24:
            self.x, self.y = 0, self.y + self.row_h
            self.row_h = 0
        pos = {"x": self.x, "y": self.y, "w": w, "h": h}
        self.x += w
        self.row_h = max(self.row_h, h)
        return pos

    def row(self, title: str):
        if self.x:
            self.x, self.y = 0, self.y + self.row_h
        self.panels.append({"type": "row", "title": title, "collapsed": False, "panels": [],
                            "gridPos": {"x": 0, "y": self.y, "w": 24, "h": 1}, "id": len(self.panels) + 1})
        self.y += 1
        self.row_h = 0

    def panel(self, kind: str, title: str, targets: list[dict], w: int = 12, h: int = 8, unit: str | None = None,
              ds=PROM, options: dict | None = None, defaults: dict | None = None, overrides=None,
              transformations=None, description: str = ""):
        fd = {"unit": unit} if unit else {}
        fd.update(defaults or {})
        p = {"type": kind, "title": title, "datasource": ds, "gridPos": self._place(w, h),
             "id": len(self.panels) + 1, "targets": [{**t, "datasource": ds, "refId": chr(65 + i)}
                                                     for i, t in enumerate(targets)],
             "fieldConfig": {"defaults": fd, "overrides": overrides or []}, "options": options or {}}
        if transformations:
            p["transformations"] = transformations
        if description:
            p["description"] = description
        self.panels.append(p)
        return p

    def ts(self, title, *exprs, unit=None, w=12, h=8, stack=False, legend=None, **kw):
        tg = [{"expr": e, "legendFormat": lf} for e, lf in exprs]
        d = {"custom": {"lineWidth": 1, "fillOpacity": 25 if stack else 8, "showPoints": "never",
                        "stacking": {"mode": "normal" if stack else "none"}}}
        d.update(kw.pop("defaults", {}))
        opt = {"legend": {"displayMode": legend or "list", "placement": "bottom"},
               "tooltip": {"mode": "multi", "sort": "desc"}}
        return self.panel("timeseries", title, tg, w, h, unit, defaults=d, options=opt, **kw)

    def stat(self, title, expr, unit=None, w=4, h=4, legend="", color="blue", decimals=None, graph=True, **kw):
        d = {"color": {"mode": "fixed", "fixedColor": color}}
        if decimals is not None:
            d["decimals"] = decimals
        d.update(kw.pop("defaults", {}))
        opt = {"reduceOptions": {"calcs": ["lastNotNull"]}, "graphMode": "area" if graph else "none",
               "colorMode": "value", "textMode": "auto", "justifyMode": "center"}
        return self.panel("stat", title, [{"expr": expr, "legendFormat": legend, "instant": not graph}],
                          w, h, unit, defaults=d, options=opt, **kw)

    def logs(self, title, expr, w=24, h=14):
        return self.panel("logs", title, [{"expr": expr}], w, h, ds=LOKI,
                          options={"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending",
                                   "enableLogDetails": True, "dedupStrategy": "none"})

    def var(self, name, query, label=None, multi=True, ds=PROM, include_all=True, custom=False):
        v = {"name": name, "label": label or name, "multi": multi, "includeAll": include_all,
             "current": {"text": "All", "value": "$__all"} if include_all else {}, "refresh": 2, "sort": 1}
        if custom:
            v.update(type="custom", query=query)
        else:
            v.update(type="query", datasource=ds, query=query, definition=query if isinstance(query, str) else "")
        self.vars.append(v)

    def write(self, links: list[dict]):
        doc = {"uid": self.uid, "title": self.title, "tags": ["prism"], "timezone": "browser", "editable": False,
               "refresh": self.refresh, "time": {"from": self.time_from, "to": "now"}, "schemaVersion": 39,
               "templating": {"list": self.vars}, "panels": self.panels, "links": links,
               "graphTooltip": 1}
        (OUT / f"{self.uid}.json").write_text(json.dumps(doc, indent=1) + "\n")


PPS = 'sum(rate(prism_histories_total[5m]))'
SHORT_RUN = [{"id": "renameByRegex", "options": {"regex": r"prism_(.*)_k103_rods__.*", "renamePattern": "$1"}}]

SHORT_RATE = [{"id": "renameByRegex", "options": {"regex": r"(\S+) prism_(.*)_k103_rods__\S* (\w+)",
                                                  "renamePattern": "$1 $2 $3"}}]


def overview() -> Board:
    b = Board("prism-overview", "PRISM overview", refresh="10s")
    b.stat("Particles / second", PPS, unit="short", w=8, h=7, color="orange", decimals=2,
           description="Neutron histories finished per second, all hosts, GPU solves + CPU axial companions "
                       "(rate over 5 min of prism_histories_total; a batch of 250k-1.5M histories lands every 10-60 s, so shorter windows are lumpy).",
           defaults={"unit": "short"})
    b.stat("GPU particles / s", 'sum(rate(prism_histories_total{backend="gpu"}[5m]))', unit="short", w=4, h=7,
           color="purple", decimals=2)
    b.stat("CPU particles / s", 'sum(rate(prism_histories_total{backend="cpu"}[5m]))', unit="short", w=4, h=7,
           color="green", decimals=2)
    b.stat("Histories (lifetime)", "sum(prism_histories_total)", unit="short", w=4, h=7, color="yellow", decimals=3,
           description="Since the exporters were installed (2026-12-22).")
    b.stat("Transports (lifetime)", "sum(prism_transports_total)", w=4, h=7, color="text", decimals=0)
    b.ts("Particles per second", ('sum by (host, backend) (rate(prism_histories_total[5m]))', "{{host}} {{backend}}"),
         unit="short", w=16, h=9, stack=True)
    b.stat("Running jobs", 'prism_jobq_jobs{state="running"}', w=4, h=3, color="green", graph=False)
    b.stat("Queued", 'prism_jobq_jobs{state="queued"}', w=4, h=3, color="blue", graph=False)
    b.stat("GPU solves waiting", "prism_gpuq_pending", w=4, h=3, color="orange", graph=False)
    b.stat("GPU solves running", "prism_gpuq_running", w=4, h=3, color="purple", graph=False)
    b.stat("GPU power (W)", "sum(prism_gpu_power_watts)", unit="watt", w=4, h=3, color="red", graph=False)
    b.stat("GPU energy (range)", "sum(increase(prism_gpu_energy_joules_total[$__range])) / 3.6e6", unit="kwatth",
           w=4, h=3, color="red", graph=False, decimals=1)
    b.row("Inactive and active batches")
    for name, be, color in (("GPU", "gpu", "purple"), ("CPU", "cpu", "green")):
        for phase in ("inactive", "active"):
            b.stat(f"{name} {phase} / s",
                   f'sum(rate(prism_histories_phase_total{{backend="{be}",phase="{phase}"}}[5m]))',
                   unit="short", w=6, h=4, color=color if phase == "active" else "text", decimals=2,
                   description="Histories of this phase finished per second of wall time, all hosts, 5 min rate. Inactive "
                               "batches only converge the fission source; tallies use the active ones.")
    b.ts("Particles per second by phase",
         ('sum by (backend, phase) (rate(prism_histories_phase_total[5m]))', "{{backend}} {{phase}}"),
         unit="short", w=8, h=8, stack=True, description="Wall-clock throughput: how the work divides between phases.")
    b.ts("GPU speed in each phase (last solve)",
         ("prism_gpu_openmc_rate_particles_per_second", "{{host}} {{card}} {{phase}}"), unit="short", w=8, h=8,
         description="OpenMC's own calculation rate while in that phase, per card; excludes startup and data loading.")
    b.ts("CPU speed in each phase (last companion)",
         ("prism_cpu_openmc_rate_particles_per_second", "{{host}} {{run}} {{phase}}"), unit="short", w=8, h=8,
         transformations=SHORT_RATE,
         description="OpenMC's own calculation rate while in that phase, per run's CPU axial companion.")
    b.row("Hosts")
    b.ts("GPU busy", ("prism_gpu_busy_ratio", "{{host}} {{card}}"), unit="percentunit", w=8)
    b.ts("CPU busy", ('1 - avg by (host) (rate(node_cpu_seconds_total{mode="idle"}[1m]))', "{{host}}"),
         unit="percentunit", w=8, defaults={"max": 1, "min": 0})
    b.ts("Memory used", ("node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes", "{{host}}"),
         unit="bytes", w=8, description="RAM: compute2 125 GB, compute1 251 GB")
    b.row("Campaign")
    b.panel("table", "Runs", [
        {"expr": "prism_run_cycle", "format": "table", "instant": True},
        {"expr": "prism_run_cycle_transports", "format": "table", "instant": True},
        {"expr": "prism_run_cycle_transports_needed", "format": "table", "instant": True},
        {"expr": "prism_run_bank_insertion", "format": "table", "instant": True},
        {"expr": "prism_run_step_keff", "format": "table", "instant": True},
        {"expr": "prism_run_stuck_rod_margin_pcm", "format": "table", "instant": True},
        {"expr": "prism_run_stuck_rod_margin_eol_pcm", "format": "table", "instant": True},
    ], w=24, h=9, transformations=[
        {"id": "joinByField", "options": {"byField": "run", "mode": "outer"}},
        {"id": "organize", "options": {
            "excludeByName": {**{f"Time {i}": True for i in range(1, 8)}, "Time": True,
                              **{f"{k} {i}": True for i in range(1, 8) for k in
                                 ("__name__", "exporter_host", "instance", "job", "loadout")},
                              "__name__": True, "exporter_host": True, "instance": True, "job": True, "loadout": True},
            "renameByName": {"Value #A": "cycle", "Value #B": "transports", "Value #C": "of",
                             "Value #D": "bank insertion", "Value #E": "k (step)",
                             "Value #F": "stuck-rod margin pcm", "Value #G": "margin at EOL pcm"}}},
        {"id": "renameByRegex", "options": {"regex": r"prism_(.*)_k103_rods__.*", "renamePattern": "$1"}},
    ], options={"showHeader": True, "sortBy": [{"displayName": "run"}]})
    return b


def gpus() -> Board:
    b = Board("prism-gpus", "PRISM GPUs (Arc Pro B60)")
    b.var("card", 'label_values(prism_gpu_busy_ratio, card)')
    sel = '{card=~"$card"}'
    b.ts("Busy", (f"prism_gpu_busy_ratio{sel}", "{{host}} {{card}}"), unit="percentunit", w=12)
    b.ts("Particles / s per card (OpenMC, last solve)",
         (f'prism_gpu_openmc_rate_particles_per_second{{phase="active",card=~"$card"}}', "{{host}} {{card}}"),
         unit="short", w=12)
    b.ts("Power", (f"prism_gpu_power_watts{sel}", "{{host}} {{card}}"), unit="watt", w=12,
         description="Power limit: prism_gpu_power_cap_watts")
    b.ts("Temperature", (f"prism_gpu_temperature_celsius{sel}", "{{host}} {{card}} {{sensor}}"), unit="celsius", w=12)
    b.ts("GT clock", (f"prism_gpu_frequency_mhz{sel}", "{{host}} {{card}}"), unit="MHz", w=8)
    b.ts("Fan", (f"prism_gpu_fan_rpm{sel}", "{{host}} {{card}}"), unit="rotrpm", w=8)
    b.ts("Throttle reasons", (f"prism_gpu_throttle_reason{sel}", "{{host}} {{card}} {{reason}}"), w=8,
         defaults={"custom": {"drawStyle": "points", "pointSize": 4}})
    b.ts("VRAM used", (f"prism_gpu_vram_used_bytes{sel}", "{{host}} {{card}}"), unit="bytes", w=12,
         description="Each B60 has 24 GiB (prism_gpu_vram_total_bytes)")
    b.ts("VRAM per container", (f"prism_gpu_process_vram_bytes{sel}", "{{card}} {{container}}"), unit="bytes",
         w=12, stack=True)
    b.ts("Energy per hour", (f"increase(prism_gpu_energy_joules_total{sel}[1h]) / 3.6e6", "{{host}} {{card}}"),
         unit="kwatth", w=12)
    b.ts("Batches of running solves", ('prism_transport_batches{backend="gpu"}', "{{card}} {{run}}"), w=12,
         defaults={"custom": {"drawStyle": "line"}})
    return b


def hosts() -> Board:
    b = Board("prism-hosts", "PRISM hosts and NUMA")
    b.var("host", "label_values(node_uname_info, host)")
    h = 'host=~"$host"'
    b.ts("CPU busy by mode", (f'sum by (host, mode) (rate(node_cpu_seconds_total{{{h},mode!="idle"}}[1m])) / '
                              f'on (host) group_left count by (host) (node_cpu_seconds_total{{{h},mode="idle"}})',
                              "{{host}} {{mode}}"), unit="percentunit", w=12, stack=True)
    b.ts("Load (1 min)", (f"node_load1{{{h}}}", "{{host}}"), w=12)
    b.ts("NUMA node memory used", (f"node_memory_numa_MemUsed{{{h}}}", "{{host}} node {{node}}"),
         unit="bytes", w=12, legend="table",
         description="Per node: compute2 ~63 GB, compute1 ~126 GB (node_memory_numa_MemTotal)")
    b.ts("Memory", (f"node_memory_MemTotal_bytes{{{h}}} - node_memory_MemAvailable_bytes{{{h}}}", "{{host}} used"),
         (f"node_memory_Cached_bytes{{{h}}}", "{{host}} page cache"), unit="bytes", w=12)
    b.ts("CPU temperature", (f'max by (host, chip) (node_hwmon_temp_celsius{{{h}}})', "{{host}} {{chip}}"),
         unit="celsius", w=12)
    b.ts("Network", (f'rate(node_network_receive_bytes_total{{{h},device=~"enp.*"}}[1m])', "{{host}} {{device}} rx"),
         (f'-rate(node_network_transmit_bytes_total{{{h},device=~"enp.*"}}[1m])', "{{host}} {{device}} tx"),
         unit="Bps", w=12, description="enp215s0np0 = the 100G link between the hosts (NFS, MPI); tx is negative")
    b.ts("Disk I/O", (f'rate(node_disk_read_bytes_total{{{h}}}[1m])', "{{host}} {{device}} read"),
         (f'-rate(node_disk_written_bytes_total{{{h}}}[1m])', "{{host}} {{device}} write"), unit="Bps", w=12)
    b.ts("Filesystem used", (f'1 - node_filesystem_avail_bytes{{{h},fstype=~"xfs|ext4|nfs4"}} / '
                             f'node_filesystem_size_bytes{{{h},fstype=~"xfs|ext4|nfs4"}}', "{{host}} {{mountpoint}}"),
         unit="percentunit", w=12, defaults={"max": 1, "min": 0})
    b.ts("NFS client ops", (f'sum by (host, method) (rate(node_nfs_requests_total{{{h}}}[1m])) > 0',
                            "{{host}} {{method}}"), unit="ops", w=12)
    b.ts("Exporter collect time", ("prism_exporter_scrape_seconds", "{{host}}"), unit="s", w=12)
    return b


def containers() -> Board:
    b = Board("prism-containers", "PRISM containers")
    b.var("name", 'label_values(prism_container_memory_bytes, name)', label="container")
    n = 'name=~"$name"'
    b.ts("Memory (working set)", (f"prism_container_memory_bytes{{{n}}}", "{{host}} {{name}}"), unit="bytes",
         w=12, legend="table")
    b.ts("CPU (cores)", (f"rate(prism_container_cpu_seconds_total{{{n}}}[1m])", "{{host}} {{name}}"), w=12,
         legend="table")
    b.ts("Job memory by host", ('sum by (host) (prism_container_memory_bytes{name=~"jobq-.*|gpuq-.*"})',
                                "{{host}}"), unit="bytes", w=12)
    b.ts("Disk writes", (f"rate(prism_container_written_bytes_total{{{n}}}[1m])", "{{host}} {{name}}"), unit="Bps",
         w=12)
    b.panel("bargauge", "Peak memory per job (cgroup high-water mark)",
            [{"expr": 'max by (host, name) (prism_container_memory_peak_bytes{name=~"jobq-.*"})',
              "legendFormat": "{{host}} {{name}}", "instant": True}], w=24, h=8, unit="bytes",
            options={"orientation": "horizontal", "displayMode": "gradient", "showUnfilled": True,
                     "reduceOptions": {"calcs": ["lastNotNull"]}},
            defaults={"min": 0})
    return b


def campaign() -> Board:
    b = Board("prism-campaign", "PRISM campaign runs", time_from="now-2d")
    b.var("run", "label_values(prism_run_cycle, run)")
    r = '{run=~"$run"}'
    b.ts("Cycle progress", (f"prism_run_cycle{r} + prism_run_cycle_transports{r} / prism_run_cycle_transports_needed{r}",
                            "{{run}}"), w=12, transformations=SHORT_RUN, legend="table",
         description="cycle + fraction of this cycle's depletion transports written")
    b.ts("Control bank insertion", (f"prism_run_bank_insertion{r}", "{{run}}"), unit="percentunit", w=12,
         transformations=SHORT_RUN, defaults={"custom": {"drawStyle": "line", "lineInterpolation": "stepAfter"}})
    b.ts("k (latest depletion step, pin model)", (f"prism_run_step_keff{r}", "{{run}}"), w=12,
         transformations=SHORT_RUN, defaults={"decimals": 4})
    b.ts("Rod-search k", (f"prism_run_search_keff{r}", "{{run}}"), w=12, transformations=SHORT_RUN,
         defaults={"decimals": 4})
    b.ts("Stuck-rod margin (T3.6)", (f"prism_run_stuck_rod_margin_pcm{r}", "{{run}} fresh"),
         (f"prism_run_stuck_rod_margin_eol_pcm{r}", "{{run}} EOL"), unit="none", w=12, transformations=SHORT_RUN,
         defaults={"custom": {"thresholdsStyle": {"mode": "line"}},
                   "thresholds": {"mode": "absolute", "steps": [{"color": "red", "value": None},
                                                                 {"color": "green", "value": 1000}]}})
    b.ts("Last cycle: BOEC / EOEC k", (f"prism_run_last_boec_keff{r}", "{{run}} BOEC"),
         (f"prism_run_last_eoec_keff{r}", "{{run}} EOEC"), w=12, transformations=SHORT_RUN, defaults={"decimals": 4})
    b.ts("Last cycle: wall time per phase", (f"prism_run_last_cycle_phase_seconds{r}", "{{run}} {{phase}}"), unit="s",
         w=12, transformations=SHORT_RUN)
    b.ts("Queues", ("prism_gpuq_pending", "GPU solves waiting"), ("prism_gpuq_running", "GPU solves running"),
         ('prism_jobq_jobs{state=~"running|queued"}', "jobq {{state}}"), w=12)
    b.ts("Heartbeat age", ("prism_gpuq_heartbeat_age_seconds", "gpuq {{host}}"),
         ("prism_jobq_heartbeat_age_seconds", "jobq {{host}}"), unit="s", w=24, h=6)
    return b


def logs() -> Board:
    b = Board("prism-logs", "PRISM logs", time_from="now-3h")
    b.var("log", {"query": "label_values(log)", "type": 1, "label": "log", "refId": "A"}, ds=LOKI)
    b.var("search", "", label="contains", multi=False, include_all=False, custom=True)
    b.vars[-1].update(type="textbox", query="", current={"text": "", "value": ""})
    b.ts("Log lines per minute", ('sum by (log) (count_over_time({source="repo", log=~"$log"} [1m]))', "{{log}}"),
         w=24, h=6, ds=LOKI, stack=True)
    b.panels[-1]["targets"][0]["datasource"] = LOKI
    b.ts("Suppressed known-harmless warnings (per 5 min)",
         ('sum by (warning, nuclide) (increase(prism_log_suppressed_total{warning!="xs_reading"}[5m]))',
          "{{warning}} {{nuclide}}"), w=12, h=6, stack=True,
         description="Dropped before Loki by Alloy: CRAM negative densities (~1e-21 atom/b-cm), ENDF URR "
                     "probability-table warnings and UFloat std_dev==0 (placeholder k at the end of a rod "
                     "step). A jump in magnitude would show up as a rate change here.")
    b.ts("Suppressed cross-section reading lines (per 5 min)",
         ('sum by (log) (increase(prism_log_suppressed_total{warning="xs_reading"}[5m]))', "{{log}}"),
         w=12, h=6, stack=True,
         description="OpenMC's per-nuclide 'Reading X from X.h5' lines, dropped before Loki by Alloy. "
                     "Bursts mark operator starts.")
    b.logs("Run and service logs (logs/*.log)", '{source="repo", log=~"$log"} |= "$search"', h=16)
    b.logs("Errors, warnings and strict-GPU events",
           '{source=~"repo|home|journal"} |~ "(?i)(traceback|error|GPUStrictError|fallback|failed|WARNING)" '
           '!~ "IDWarning|is negative"', h=10)
    b.logs("compute1 service logs (gpuq, jobq)", '{host="compute1", source="home"} |= "$search"', w=12, h=12)
    b.logs("Journal (user units)", '{source="journal", user_unit=~".+"} |= "$search"', w=12, h=12)
    return b


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    boards = [overview(), gpus(), hosts(), containers(), campaign(), logs()]
    links = [{"title": "Dashboards", "type": "dashboards", "tags": ["prism"], "asDropdown": False,
              "includeVars": False, "keepTime": True},
             {"title": "Status dashboard", "type": "link", "url": "http://192.168.120.227:8050/",
              "targetBlank": True, "icon": "external link"}]
    for b in boards:
        b.write(links)
    print("wrote", ", ".join(f"{b.uid}.json" for b in boards))


if __name__ == "__main__":
    main()
