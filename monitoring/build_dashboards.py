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


STATE_COLORS = {"running": "green", "queued": "blue", "waiting": "orange", "held": "yellow", "done": "text",
                "failed": "red", "cancelled": "semi-dark-orange"}


def _instant(expr: str) -> dict:
    return {"expr": expr, "format": "table", "instant": True}


def _col(name: str, width: int | None = None, **props) -> dict:
    """Column override; props use fieldConfig names with __ for dots (custom__cellOptions)."""
    pr = [{"id": k.replace("__", "."), "value": v} for k, v in props.items()]
    if width:
        pr.append({"id": "custom.width", "value": width})
    return {"matcher": {"id": "byName", "options": name}, "properties": pr}


def _state_col(width: int = 90) -> dict:
    return _col("state", width, custom__cellOptions={"type": "color-text"},
                mappings=[{"type": "value", "options": {k: {"color": c, "index": i, "text": k}
                                                         for i, (k, c) in enumerate(STATE_COLORS.items())}}])


def _progress_col(width: int = 170) -> dict:
    return _col("progress", width, unit="percentunit", min=0, max=1, decimals=0,
                custom__cellOptions={"type": "gauge", "mode": "basic", "valueDisplayMode": "text"},
                color={"mode": "fixed", "fixedColor": "green"})


TEST_COLUMNS = {"T1.1": "BOC k", "T1.2": "length", "T1.4": "CR", "T2.1": "burnup",
                "T2.2": "peak", "T3.6": "rod", "T5.1": "k σ", "T7.1": "equil.", "T7.4": "k max"}
TEST_NOTE = ("T1.1 BOEC k within ±200 pcm of its target · T1.2 every cycle reaches its length (k at each step ±200 pcm, "
             "bank-out EOC k ≥ 1.002 at 2σ) · T1.4 CR within ±5% of Triplett · T2.1 average discharge burnup "
             "±5 MWd/kg · T2.2 peak ≤ 1.05× Triplett · T3.6 stuck-rod shutdown margin ≥ 1000 pcm at 2σ, every cycle · "
             "T5.1 BOEC σ ≤ 15 pcm · T7.1 equilibrium over 3 cycles · T7.4 no BOEC k above k_max. n/a: no published "
             "target or no movable bank.")


def _verdict_col(name: str, width: int = 95, words=("fail", "pass", "pending", "n/a")) -> dict:
    colors = ("red", "green", "yellow", "text")
    return _col(name, width, custom__cellOptions={"type": "color-text"},
                mappings=[{"type": "value", "options": {str(i): {"text": w, "color": c, "index": i}
                                                         for i, (w, c) in enumerate(zip(words, colors))}}])


def _matrix(expr: str, row: str, col: str) -> tuple[list[dict], list[dict]]:
    """(target, transformations): a table with one numeric row per `row` label and a column per `col` label."""
    key = f"{row}\\{col}"             # the name groupingToMatrix gives its first column
    return [_instant(expr)], [
        {"id": "groupingToMatrix", "options": {"columnField": col, "rowField": row, "valueField": "Value"}},
        {"id": "convertFieldType", "options": {"conversions": [{"targetField": key, "destinationType": "number"}]}},
        {"id": "sortBy", "options": {"sort": [{"field": key, "desc": False}]}},
        {"id": "organize", "options": {"renameByName": {key: row}}}]


def trend(b: Board, title: str, expr: str, row: str, col: str, names: dict[str, str] | None = None, w: int = 12,
          h: int = 8, unit: str | None = None, decimals: int | None = None, description: str = "") -> None:
    """Line chart over a number (cycle, day) instead of time.  Fields ending in _target are dashed lines."""
    targets, tr = _matrix(expr, row, col)
    over = [_col(row, unit="none", decimals=0)]
    for f, label in (names or {}).items():
        pr = {"displayName": label}
        if f.endswith("target"):
            pr.update(custom__lineStyle={"fill": "dash", "dash": [8, 6]}, custom__showPoints="never",
                      color={"mode": "fixed", "fixedColor": "text"})
        over.append(_col(f, **pr))
    d = {"custom": {"lineWidth": 2, "showPoints": "always", "pointSize": 6, "spanNulls": True, "axisLabel": ""}}
    if decimals is not None:
        d["decimals"] = decimals
    b.panel("trend", title, targets, w, h, unit, defaults=d, overrides=over, transformations=tr, description=description,
            options={"xField": row, "legend": {"displayMode": "list", "placement": "bottom"},
                     "tooltip": {"mode": "multi", "sort": "none"}})


def runs() -> Board:
    b = Board("prism-runs", "PRISM runs and tests", refresh="1m")
    b.var("mission", "label_values(prism_run_info, mission)")
    newest = 'query_result(sort_desc({}))'.format
    b.var("run", newest("prism_run_last_write_timestamp_seconds"), multi=False, include_all=False)
    b.vars[-1].update(regex='/run="([^"]+)"/', sort=0)          # newest first, so it is the default
    b.var("check", newest("prism_check_last_write_timestamp_seconds * on (check) group_left () "
                          'prism_check_info{state="done"}'), label="loading checks", include_all=False)
    b.vars[-1].update(regex='/check="([^"]+)"/', sort=0)

    by_run = "max by (run) ({})".format
    letters = [chr(ord("B") + i) for i in range(len(TEST_COLUMNS))]
    heads = {f"Value #{x}": f"{t} {n}" for x, (t, n) in zip(letters, TEST_COLUMNS.items())}
    last = [chr(ord("B") + len(TEST_COLUMNS) + i) for i in range(3)]
    sel = "* on (run) group_left () max by (run) (prism_run_info{mission=~\"$mission\"})"
    _table(b, "Cycle runs", [
        'max by (run, mission, status, variant) (prism_run_info{mission=~"$mission"})',
        *[by_run(f'prism_run_test{{mission=~"$mission",test="{t}"}}') for t in TEST_COLUMNS],
        by_run(f"prism_run_cycles_done {sel}"), by_run(f"prism_run_cycles_target {sel}"),
        by_run(f"prism_run_last_write_timestamp_seconds {sel}") + " * 1000",
    ], {"run": "run", "mission": "mission", "status": "status", f"Value #{last[0]}": "cycles", f"Value #{last[1]}": "of",
        **heads, "variant": "variant", f"Value #{last[2]}": "last write"},
        sort=f"Value #{last[2]}", desc=True, h=12, description="Click a run to show it below. " + TEST_NOTE, overrides=[
            _col("run", 330, links=[{"title": "Show this run below", "url": "/d/prism-runs?var-run=${__value.raw:percentencode}"
                                     "&${mission:queryparam}&${check:queryparam}"}]),
            _col("mission", 105), _col("status", 95, custom__cellOptions={"type": "color-text"}, mappings=[
                {"type": "value", "options": {k: {"text": k, "color": c, "index": i} for i, (k, c) in enumerate(
                    (("running", "green"), ("equilibrium", "green"), ("complete", "text"), ("stopped", "orange")))}}]),
            _col("cycles", 60), _col("of", 45), *[_verdict_col(n, 100) for n in heads.values()],
            _col("variant", 200), _col("last write", 115, unit="dateTimeFromNow")])

    b.row("Selected run: $run")
    r = 'run="$run"'
    _table(b, "Tests", [f"max by (test, detail) (prism_run_test{{{r}}})"],
           {"test": "test", "Value": "result", "detail": "detail"}, sort="test", w=24, h=12, description=TEST_NOTE,
           overrides=[_col("test", 70), _verdict_col("result", 90), _col("detail", custom__cellOptions={
               "type": "auto", "wrapText": True})])

    def rec(fields: str) -> str:
        return f'max by (cycle, field) (prism_run_record{{{r},field=~"{fields}"}})'

    trend(b, "k by cycle", rec("boec_keff|eoec_keff|eoc_bank_out_k|k_target"), "cycle", "field", {
        "boec_keff": "BOEC", "eoec_keff": "EOEC", "eoc_bank_out_k": "EOC, bank out", "k_target": "target"}, decimals=4)
    trend(b, "Conversion ratio", rec("conversion_ratio|cr_target"), "cycle", "field", {
        "conversion_ratio": "CR", "cr_target": "Triplett"}, decimals=3)
    trend(b, "Control bank insertion (rod-programme runs)", rec("bank_insertion_.*"), "cycle", "field", {
        "bank_insertion_boc": "first step", "bank_insertion_eoc": "last step"}, unit="percentunit",
        description="Fraction of the active height. Empty for runs without the rod programme.")
    trend(b, "Discharge burnup (MWd/kg HM)", rec("burnup_.*"), "cycle", "field", {
        "burnup_avg": "average", "burnup_peak": "peak", "burnup_avg_target": "Triplett average"}, decimals=1,
        description="Needs the run's burnup table (written when a run ends and by the 06:00 post-processing).")
    trend(b, "Stuck-rod shutdown margin, pcm (rod-programme runs)", rec("stuck_rod_margin_.*"), "cycle", "field", {
        "stuck_rod_margin_pcm": "fresh absorber", "stuck_rod_margin_eol_pcm": "end of absorber life"}, decimals=0,
        description="T3.6 needs 1000 pcm. The end-of-life line is reported only.")
    trend(b, "Reload scale", rec("reload_scale"), "cycle", "field", {"reload_scale": "reload / startup fissile"}, decimals=3)
    targets, tr = _matrix(rec("boec_keff|boec_keff_unc|eoec_keff|conversion_ratio|tru_mass_kg|external_tru_kg|"
                              "enriched_u_kg|reload_scale|cycle_days"), "cycle", "field")
    b.panel("table", "Cycles", targets, w=24, h=9, transformations=tr, options={"showHeader": True, "cellHeight": "sm"},
            defaults={"noValue": "–"}, overrides=[
                _col("cycle", 70, decimals=0), _col("boec_keff", displayName="BOEC k", decimals=5),
                _col("boec_keff_unc", displayName="BOEC σ", decimals=5), _col("eoec_keff", displayName="EOEC k", decimals=5),
                _col("conversion_ratio", displayName="CR", decimals=3),
                _col("tru_mass_kg", displayName="in-core TRU (kg)", decimals=0),
                _col("external_tru_kg", displayName="external TRU (kg)", decimals=0),
                _col("enriched_u_kg", displayName="enriched U (kg)", decimals=0),
                _col("reload_scale", displayName="reload scale", decimals=4), _col("cycle_days", displayName="days", decimals=0)])

    b.row("Startup-core loading checks")

    def val(field: str) -> str:
        return f'max by (check) (prism_check_value{{field="{field}"}})'

    _table(b, "Loading checks", [
        "max by (check, state, fuel) (prism_check_info)", val("k_boc_out"), val("bank_worth_pcm"), val("max_days_at_limit"),
        val("stuck_rod_margin_pcm"), val("stuck_rod_margin_eol_pcm"),
        "max by (check) (prism_check_last_write_timestamp_seconds) * 1000",
    ], {"check": "check", "state": "state", "fuel": "fuel", "Value #B": "BOC k, bank out", "Value #C": "bank worth (pcm)",
        "Value #D": "longest cycle (d)", "Value #E": "stuck-rod margin (pcm)", "Value #F": "margin at EOL (pcm)",
        "Value #G": "last write"}, sort="Value #G", desc=True, h=10, overrides=[
            _col("check", 360), _state_col(), _col("BOC k, bank out", decimals=5), _col("bank worth (pcm)", decimals=0),
            _col("longest cycle (d)", decimals=0),
            *[_col(c, decimals=0, custom__cellOptions={"type": "color-text"}, color={"mode": "thresholds"},
                   thresholds={"mode": "absolute", "steps": [{"color": "red", "value": None},
                                                             {"color": "green", "value": 1000}]})
              for c in ("stuck-rod margin (pcm)", "margin at EOL (pcm)")],
            _col("last write", 130, unit="dateTimeFromNow")],
        description="Every startup core checked with fuel_cycle.loading_check. Longest cycle: the last day the bank-out "
                    "core still has k ≥ 1.002. Stuck-rod margins are colored against the 1000 pcm needed.")
    trend(b, "Bank-out k over the first cycle", 'max by (check, day) (prism_check_k{check=~"$check"})', "day", "check",
          w=10, h=10, decimals=4, description="The loading checks picked at the top. Appears when a check finishes.")

    def length(field: str) -> str:
        return f'max by (check, days) (prism_check_length{{check=~"$check",field="{field}"}})'

    yes = ("no", "yes")
    _table(b, "Selected checks by cycle length", [length(f) for f in (
        "k_eoc", "swing_pcm", "k_boc_needed", "eoc_ok", "bank_can_hold", "stuck_rod_ok", "within_k_max")],
        {"check": "check", "days": "days", "Value #A": "EOC k", "Value #B": "swing (pcm)", "Value #C": "BOC k needed",
         "Value #D": "EOC", "Value #E": "bank holds", "Value #F": "stuck rod", "Value #G": "under k max"},
        sort="check", w=14, h=10, overrides=[
            _col("days", 60), _col("EOC k", 75, decimals=4), _col("swing (pcm)", 105, decimals=0),
            _col("BOC k needed", 125, decimals=4), *[_verdict_col(c, 105, yes) for c in (
                "EOC", "bank holds", "stuck rod", "under k max")]],
        description="Whether the core reaches each cycle length, and whether the bank can hold the excess k it needs.")
    return b


def _table(b: Board, title: str, queries: list[str], columns: dict[str, str], sort: str, desc: bool = False,
           w: int = 24, h: int = 9, overrides=None, description: str = "") -> None:
    """Instant queries merged on their shared labels.  columns: field -> header, in display order."""
    b.panel("table", title, [_instant(q) for q in queries], w=w, h=h, description=description, overrides=overrides,
            transformations=[
                {"id": "merge", "options": {}},
                {"id": "sortBy", "options": {"sort": [{"field": sort, "desc": desc}]}},
                {"id": "filterFieldsByName", "options": {"include": {"names": list(columns)}}},
                {"id": "organize", "options": {"indexByName": {c: i for i, c in enumerate(columns)},
                                               "renameByName": {k: v for k, v in columns.items() if k != v}}}],
            options={"showHeader": True, "cellHeight": "sm"}, defaults={"noValue": "–"})


def job_table(b: Board, h: int = 9) -> None:
    by_id = "max by (id) ({})".format
    _table(b, "Job queue", [
        "max by (id, name, state, where, backend, status, basis) (prism_jobq_job_info)",
        by_id("prism_jobq_job_position"), by_id("prism_jobq_job_progress_ratio"), by_id("prism_jobq_job_work_done"),
        by_id("prism_jobq_job_work_total"), by_id("prism_jobq_job_elapsed_seconds"),
        by_id("prism_jobq_job_start_in_seconds"), by_id("prism_jobq_job_left_seconds"),
        by_id("prism_jobq_job_finish_timestamp_seconds") + " * 1000",
    ], {"id": "id", "name": "job", "state": "state", "status": "status", "where": "node", "backend": "on",
        "Value #C": "progress", "Value #D": "done", "Value #E": "of", "Value #F": "running for",
        "Value #G": "starts in", "Value #H": "time left", "Value #I": "finishes", "basis": "estimate from"},
        sort="Value #B", h=h, overrides=[
            _col("id", 55), _state_col(), _col("node", 110), _col("on", 55), _progress_col(),
            _col("done", 65, decimals=0), _col("of", 55, decimals=0),
            *[_col(c, 105, unit="dthms") for c in ("running for", "starts in", "time left")],
            _col("finishes", 190, unit="dateTimeAsLocal"), _col("estimate from", 150)],
        description="Running jobs, then queued ones in the order they should start. Time left counts from now to the "
                    "job's end, so for a queued job it includes the wait. Estimates scale the work left (GPU solves or "
                    "depletion steps) by this job's own recent pace, or by similar finished jobs until it has one; "
                    "a dash means there is nothing to base one on. The pace changes with how many jobs share the cards.")


def queue() -> Board:
    b = Board("prism-queue", "PRISM queue", refresh="10s", time_from="now-24h")
    b.stat("Running", 'prism_jobq_jobs{state="running"}', w=3, color="green", graph=False)
    b.stat("Queued", 'prism_jobq_jobs{state="queued"}', w=3, color="blue", graph=False)
    b.stat("Held", 'prism_jobq_jobs{state="held"}', w=3, color="yellow", graph=False)
    b.stat("Queue empty in", "prism_jobq_queue_left_seconds", unit="dtdurations", w=5, color="orange", decimals=0,
           graph=False, defaults={"noValue": "unknown"},
           description="Longest estimated time left of any running or queued job (held jobs left out). "
                       "Unknown while any of them has no estimate.")
    b.stat("Jobs without estimate", "prism_jobq_jobs_without_estimate", w=4, color="text", graph=False)
    b.stat("GPU solves running", "prism_gpuq_running", w=3, color="purple", graph=False)
    b.stat("GPU solves waiting", "prism_gpuq_pending", w=3, color="orange", graph=False)
    job_table(b, h=11)
    by_solve = "max by (solve) ({})".format
    _table(b, "GPU solves", [
        "max by (solve, run, state, where) (prism_gpuq_solve_info)", by_solve("prism_gpuq_solve_progress_ratio"),
        by_solve("prism_gpuq_solve_elapsed_seconds"), by_solve("prism_gpuq_solve_wait_seconds"),
    ], {"solve": "solve", "run": "run", "state": "state", "where": "card", "Value #B": "progress",
        "Value #C": "running for", "Value #D": "waited"}, sort="solve", h=8, overrides=[
            _col("solve", 210), _state_col(), _col("card", 190), _progress_col(),
            *[_col(c, 110, unit="dthms") for c in ("running for", "waited")]],
        description="Single transports in the gpuq spool, oldest first; each job above submits these one after another. "
                    "Progress is batches done.")
    _table(b, "Finished in the last 3 days", [
        "max by (id, name, state, where, exit_code) (prism_jobq_job_ended_timestamp_seconds) * 1000",
        "max by (id) (prism_jobq_job_duration_seconds)",
    ], {"id": "id", "name": "job", "state": "state", "where": "node", "exit_code": "exit code",
        "Value #A": "ended", "Value #B": "ran for"}, sort="Value #A", desc=True, w=12, h=11, overrides=[
            _col("id", 55), _state_col(), _col("node", 110), _col("exit code", 80),
            _col("ended", 190, unit="dateTimeAsLocal"), _col("ran for", 105, unit="dthms")])
    b.ts("Estimated time left", ("prism_jobq_job_left_seconds * on (id) group_left (name) "
                                 "max by (id, name) (prism_jobq_job_info)", "#{{id}} {{name}}"), unit="dtdurations",
         w=12, h=11, description="A good estimate falls one hour per hour. Flat or rising: the job is slower than expected.")
    b.ts("Jobs", ('prism_jobq_jobs{state=~"running|queued|held"}', "{{state}}"), w=12, h=6)
    b.ts("Scheduler and GPU worker heartbeat age", ("prism_jobq_heartbeat_age_seconds", "jobq {{host}}"),
         ("prism_gpuq_heartbeat_age_seconds", "gpuq {{host}}"), unit="s", w=12, h=6)
    return b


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
    b.row("Queue")
    job_table(b)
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
    b.stat("Last NAS backup", "prism_backup_timestamp_seconds * 1000", unit="dateTimeFromNow", w=6, h=8, graph=False,
           color="text", description="Nightly at 03:00 (prism-backup.timer)")
    b.stat("NAS backup result", "prism_backup_ok", w=6, h=8, graph=False, defaults={
        "color": {"mode": "thresholds"}, "thresholds": {"mode": "absolute", "steps": [
            {"color": "red", "value": None}, {"color": "green", "value": 1}]},
        "mappings": [{"type": "value", "options": {"0": {"text": "failed"}, "1": {"text": "ok"}}}]})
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
    boards = [overview(), queue(), runs(), gpus(), hosts(), containers(), campaign(), logs()]
    links = [{"title": "Dashboards", "type": "dashboards", "tags": ["prism"], "asDropdown": False,
              "includeVars": False, "keepTime": True},
             {"title": "Status dashboard", "type": "link", "url": "http://192.168.120.227:8050/",
              "targetBlank": True, "icon": "external link"}]
    for b in boards:
        b.write(links)
    print("wrote", ", ".join(f"{b.uid}.json" for b in boards))


if __name__ == "__main__":
    main()
