# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Pure functions behind the Act 6 fan-out measurement (stdlib only).

fanout.py collects raw Kubernetes objects, events, logs, prober output and
in-Pod probes; this module turns them into the per-Pod CSV row, the per-N
summary, the per-state-class collision table and the node-hour cost table.
Every time is seconds after t0, the moment the scale command was issued.
"""

import re
import statistics
from datetime import datetime, timezone

# Lines vLLM prints only on a cold start. A restored process resumes after all
# of them, so any hit in a restored Pod's log means it silently cold-started.
COLD_MARKERS = (
    "Initializing a V1 LLM engine",
    "Loading weights took",
    "Model loading took",
    "init engine",
    "Application startup complete",
)

RESTORE_OK = re.compile(r"restored the pod from PodSnapshot", re.I)
RESTORE_FAIL = re.compile(r"(restor\w*|snapshot).*(fail|error|mismatch)|(fail|error|mismatch).*(restor|snapshot)|cpuid|cpu feature",
                          re.I)


def parse_ts(value):
    if not value:
        return None
    v = value.strip().replace("Z", "+00:00")
    m = re.match(r"(.*T\d\d:\d\d:\d\d)(\.\d+)?(.*)$", v)
    if m and m.group(2):
        v = m.group(1) + m.group(2)[:7].ljust(7, "0") + m.group(3)
    return datetime.fromisoformat(v).timestamp()


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def event_time(ev):
    for key in ("eventTime", "lastTimestamp", "firstTimestamp"):
        t = parse_ts(ev.get(key))
        if t is not None:
            return t
    series = (ev.get("series") or {}).get("lastObservedTime")
    return parse_ts(series)


def _duration(text):
    total, found = 0.0, False
    for num, unit in re.findall(r"([\d.]+)(ms|h|m|s)", text):
        found = True
        total += float(num) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return round(total, 3) if found else None


def pull_seconds(message):
    m = re.search(r"Successfully pulled image \S+ in ([\dhms.]+)", message or "")
    return _duration(m.group(1)) if m else None


def cold_markers(log_text):
    return sum(1 for line in (log_text or "").splitlines() if any(k in line for k in COLD_MARKERS))


def parse_collector_spans(text):
    """Parse spans out of the OpenTelemetry Collector debug exporter (detailed)."""
    spans, cur = [], None
    for raw in (text or "").splitlines():
        line = raw.strip()
        if re.match(r"^Span #\d+", line):
            if cur:
                spans.append(cur)
            cur = {"trace_id": None, "span_id": None, "name": None, "request_id": None}
            continue
        if cur is None:
            continue
        m = re.match(r"^(Trace ID|ID|Name)\s*:\s*(\S*)", line)
        if m:
            key = {"Trace ID": "trace_id", "ID": "span_id", "Name": "name"}[m.group(1)]
            cur[key] = m.group(2) or None
            continue
        m = re.match(r"^-> gen_ai\.request\.id: Str\((.*)\)$", line)
        if m:
            cur["request_id"] = m.group(1)
    if cur:
        spans.append(cur)
    return spans


def trace_for(spans, request_id):
    """Trace ID of the llm_request span whose request ID carries request_id."""
    if not request_id:
        return None
    for s in spans:
        if s.get("name") == "llm_request" and s.get("request_id") and request_id in s["request_id"]:
            return s["trace_id"]
    return None


def _cond(obj, kind):
    for c in (obj or {}).get("status", {}).get("conditions", []) or []:
        if c.get("type") == kind and c.get("status") == "True":
            return parse_ts(c.get("lastTransitionTime"))
    return None


def _rel(t, t0):
    return None if t is None else round(t - t0, 3)


def parse_checkpoint_log(text):
    """Last line of /tmp/gvisor-checkpoint.log -> (epoch seconds, value)."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return None, None
    ts, _, val = lines[-1].strip().partition(" ")
    return float(ts), val


def _first(events, reason=None, pattern=None):
    hits = []
    for ev in events:
        if reason and ev.get("reason") != reason:
            continue
        if pattern and not pattern.search(ev.get("message", "")):
            continue
        hits.append(ev)
    hits.sort(key=lambda e: event_time(e) or 0)
    return hits[0] if hits else None


def pod_row(meta, pod, events, node, probe, execd, spans, logs):
    """One CSV row per Pod. meta: experiment, run_id, n, rep, t0 (ISO)."""
    t0 = parse_ts(meta["t0"])
    name = pod["metadata"]["name"]
    status = pod.get("status", {})
    started = None
    for cs in status.get("containerStatuses", []) or []:
        started = parse_ts((cs.get("state", {}).get("running") or {}).get("startedAt")) or started

    pulled = _first(events, reason="Pulled")
    restored_ev = _first(events, pattern=RESTORE_OK)
    failed_ev = _first([e for e in events if not RESTORE_OK.search(e.get("message", ""))], pattern=RESTORE_FAIL)

    node_ready = _cond(node, "Ready") if node else None
    node_created = parse_ts((node or {}).get("metadata", {}).get("creationTimestamp"))
    labels = (node or {}).get("metadata", {}).get("labels", {}) or {}

    execd = execd or {}
    etime, age = execd.get("etime_s"), execd.get("container_age_s")
    etime_gt_age = None if etime is None or age is None else etime > age + 5
    n_cold = cold_markers(logs)
    restore_event = restored_ev is not None
    first_200 = parse_ts((probe or {}).get("first_200"))

    row = dict(
        experiment=meta["experiment"], run_id=meta["run_id"], n=meta["n"], rep=meta.get("rep"),
        t0=meta["t0"], pod=name, node=pod.get("spec", {}).get("nodeName"),
        zone=labels.get("topology.kubernetes.io/zone"),
        cpu_platform=execd.get("cpu_platform"),
        fresh_node=None if node_created is None else node_created >= t0 - 1,
        node_created_s=_rel(node_created, t0),
        node_ready_s=_rel(node_ready, t0),
        pod_created_s=_rel(parse_ts(pod["metadata"].get("creationTimestamp")), t0),
        scheduled_s=_rel(_cond(pod, "PodScheduled"), t0),
        pull_s=pull_seconds(pulled.get("message")) if pulled else None,
        pulled_at_s=_rel(event_time(pulled), t0) if pulled else None,
        container_started_s=_rel(started, t0),
        # restored_s: when the sandbox resumed, from the in-Pod watcher that
        # was blocked on /proc/gvisor/checkpoint across the snapshot. GKE's
        # "Successfully restored" event is kept as restore_event_s, but on
        # GKE 1.37.3 it is emitted ~20 s after the Pod is already Ready.
        restored_s=_rel(execd.get("gvisor_wakeup"), t0),
        restore_event_s=_rel(event_time(restored_ev), t0) if restored_ev else None,
        ready_s=_rel(_cond(pod, "Ready"), t0),
        first_200_s=_rel(first_200, t0),
        restore_event=restore_event,
        cold_markers=n_cold,
        etime_s=etime, container_age_s=age, etime_gt_age=etime_gt_age,
        restored=bool(restore_event and n_cold == 0 and etime_gt_age),
        restore_failure=failed_ev.get("message") if failed_ev else None,
        gvisor_checkpoint=execd.get("gvisor_checkpoint"),
        hostname=execd.get("hostname"),
        pod_ip=status.get("podIP"),
        req1_id=(probe or {}).get("req1_id"),
        req2_id=(probe or {}).get("req2_id"),
        trace1_id=trace_for(spans, (probe or {}).get("req1_id")),
        trace2_id=trace_for(spans, (probe or {}).get("req2_id")),
    )
    return row


def _p50(values):
    vals = [v for v in values if v is not None]
    return round(statistics.median(vals), 3) if vals else None


def _max(values):
    vals = [v for v in values if v is not None]
    return max(vals) if vals else None


def summarize(rows):
    groups = {}
    for r in rows:
        groups.setdefault((r["experiment"], int(r["n"])), []).append(r)
    out = []
    for (exp, n), rs in sorted(groups.items()):
        out.append(dict(
            experiment=exp, n=n, runs=len({r["run_id"] for r in rs}), pods=len(rs),
            placed_pods=sum(1 for r in rs if r.get("node")),
            restored_pods=sum(1 for r in rs if r.get("restored") in (True, "True")),
            ready_p50_s=_p50(_num(r.get("ready_s")) for r in rs),
            ready_max_s=_max(_num(r.get("ready_s")) for r in rs),
            first_200_p50_s=_p50(_num(r.get("first_200_s")) for r in rs),
            first_200_max_s=_max(_num(r.get("first_200_s")) for r in rs),
        ))
    return out


def _num(v):
    if v in (None, ""):
        return None
    return float(v) if isinstance(v, str) else v


# State class -> (row field, how a collision is judged).
STATE_CLASSES = (
    ("hostname", "hostname"),
    ("pod_ip", "pod_ip"),
    ("request_id", "req1_id"),
    ("request_id_with_header", "req2_id"),
    ("otel_trace_id_first_request", "trace1_id"),
    ("otel_trace_id_second_request", "trace2_id"),
)


def collisions(rows):
    """Per run and state class: did two clones carry the same value?

    A run is one (run_id, t0) attempt: a run_id retried after a stockout is a
    separate rollout, so later attempts are reported as run_id@t0.
    """
    out = []
    runs, first_t0 = {}, {}
    for r in rows:
        t0 = r.get("t0") or ""
        first_t0.setdefault(r["run_id"], t0)
        key = r["run_id"] if t0 == first_t0[r["run_id"]] else f"{r['run_id']}@{t0}"
        runs.setdefault(key, []).append(r)
    for run_id, rs in sorted(runs.items()):
        for cls, field in STATE_CLASSES:
            vals = [r.get(field) for r in rs if r.get(field) not in (None, "")]
            if not vals:
                continue
            out.append(dict(run_id=run_id, experiment=rs[0]["experiment"], n=rs[0]["n"], state_class=cls,
                            total=len(vals), distinct=len(set(vals)), collided=len(set(vals)) < len(vals),
                            values=";".join(sorted(set(map(str, vals))))))
        # Process start time: every clone resumes the same process, so the
        # origin start (probe time - pid-1 etime) is shared. Probe time is
        # container start + container age, both relative to t0. Equal within
        # 10 s means one origin process.
        starts = [(_num(r.get("container_started_s")) + _num(r.get("container_age_s"))) - _num(r.get("etime_s"))
                  for r in rs
                  if all(r.get(k) not in (None, "") for k in ("etime_s", "container_age_s", "container_started_s"))]
        if starts:
            spread = max(starts) - min(starts)
            out.append(dict(run_id=run_id, experiment=rs[0]["experiment"], n=rs[0]["n"],
                            state_class="process_start_time", total=len(starts),
                            distinct=1 if spread <= 10 else len(starts),
                            collided=len(starts) > 1 and spread <= 10,
                            values=f"origin spread {float(spread):.1f} s"))
    return out


def snapshot_uri(bucket, snapshot):
    """GCS prefix holding one PodSnapshot's data; the bucket holds every snapshot taken."""
    return f"gs://{bucket}/{snapshot}"


def du_bytes(output):
    """Byte count from `gcloud storage du -s` output, else None."""
    parts = (output or "").split()
    return int(parts[0]) if parts and parts[0].isdigit() else None


def snapshot_ready_at(snapshot):
    """Time the PodSnapshot's Ready condition went True (AllSnapshotsAvailable), else None."""
    for c in (snapshot or {}).get("status", {}).get("conditions", []) or []:
        if c.get("type") == "Ready" and c.get("status") == "True":
            return parse_ts(c.get("lastTransitionTime"))
    return None


def parse_region_rates(spec):
    """'europe-west1=0.534376,us-east4=0.6' -> {region: USD/h}."""
    out = {}
    for part in (spec or "").split(","):
        if part.strip():
            region, rate = part.split("=", 1)
            out[region.strip()] = float(rate)
    return out


def node_cost(lifetimes, hourly_usd, by_region=None):
    """Each node's lifetime priced at its region's rate (by_region), else hourly_usd."""
    by_region = by_region or {}
    out = []
    for lt in lifetimes:
        start = lt.get("gce_created") or lt["created"]
        secs = round(parse_ts(lt["deleted"]) - parse_ts(start), 3)
        zone = lt.get("zone") or ""
        rate = by_region.get(zone.rsplit("-", 1)[0], hourly_usd) if zone else hourly_usd
        out.append(dict(node=lt["node"], run_id=lt.get("run_id"), zone=zone, created=start, deleted=lt["deleted"],
                        seconds=secs, usd_per_hour=rate, usd=round(secs / 3600 * rate, 6)))
    return out
