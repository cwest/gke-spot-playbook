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

import csv
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import fanout  # noqa: E402
import fanout_lib as fl  # noqa: E402
import queries  # noqa: E402

POD_FIELDS = ["experiment", "run_id", "n", "rep", "t0", "pod", "node", "zone", "cpu_platform", "node_ready_s",
              "pull_s", "container_started_s", "restored_s", "ready_s", "first_200_s", "restore_event",
              "cold_markers", "etime_s", "container_age_s", "gvisor_checkpoint", "restored", "restore_failure",
              "trace1_id", "trace2_id"]


def write(path, rows, fields=None):
    fields = fields or list(rows[0])
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})


def pod(run, name, node="n1", cpu="Intel Cascade Lake", ready=100.0, restored="True", **kw):
    r = dict(experiment="E2", run_id=run, n=3, rep=1, t0="2026-12-20T06:00:00.000Z", pod=name, node=node, zone="z",
             cpu_platform=cpu, ready_s=ready, first_200_s=ready + 10 if ready else "", restored=restored,
             container_started_s=80, container_age_s=20, etime_s=1000)
    r.update(kw)
    return r


# Finding 1: report must not zero node_cost.csv when no rate is given.

def test_report_without_rate_keeps_existing_node_cost(tmp_path, capsys):
    write(tmp_path / "pods.csv", [pod("r1", "a")], POD_FIELDS)
    write(tmp_path / "nodes.csv", [{"node": "n1", "run_id": "r1", "created": "2026-12-20T06:00:00.000Z",
                                    "deleted": "2026-12-20T07:00:00.000Z"}])
    write(tmp_path / "node_cost.csv", [{"node": "n1", "run_id": "r1", "created": "2026-12-20T06:00:00.000Z",
                                        "deleted": "2026-12-20T07:00:00.000Z", "seconds": 3600, "usd": 0.51}])
    before = (tmp_path / "node_cost.csv").read_text()
    fanout.main(["--out-dir", str(tmp_path), "report"])
    assert (tmp_path / "node_cost.csv").read_text() == before
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out == {"gpu_node_hours": 1.0, "gpu_node_usd": 0.51}


def test_report_with_rate_rewrites_node_cost(tmp_path, capsys):
    write(tmp_path / "pods.csv", [pod("r1", "a")], POD_FIELDS)
    write(tmp_path / "nodes.csv", [{"node": "n1", "run_id": "r1", "created": "2026-12-20T06:00:00.000Z",
                                    "deleted": "2026-12-20T07:00:00.000Z"}])
    fanout.main(["--out-dir", str(tmp_path), "--node-hourly", "0.5", "report"])
    with open(tmp_path / "node_cost.csv") as f:
        assert [r["usd"] for r in csv.DictReader(f)] == ["0.5"]
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["gpu_node_usd"] == 0.5


# Finding 2: snapshot size is this snapshot's prefix, not the bucket.

def test_snapshot_uri_scopes_to_the_snapshot_prefix():
    assert fl.snapshot_uri("b", "1466520d") == "gs://b/1466520d"


def test_du_bytes_parses_gcloud_storage_du_summary():
    assert fl.du_bytes("16201564124  gs://b/1466520d\n") == 16201564124
    assert fl.du_bytes("") is None
    assert fl.du_bytes("ERROR: nope") is None


# Finding 4: placed Pods, not Pods that never got a node.

def test_summarize_counts_placed_pods_separately():
    rows = [pod("r1", "a"), pod("r1", "b"), pod("r1", "c", node="", cpu="", ready="", restored="False")]
    s = fl.summarize(rows)[0]
    assert s["pods"] == 3 and s["placed_pods"] == 2 and s["restored_pods"] == 2


def test_q_ready_prints_placed_pod_count(tmp_path, monkeypatch, capsys):
    write(tmp_path / "pods.csv", [pod("r1", "a"), pod("r1", "b"), pod("r2", "c"), pod("r2", "d"), pod("r2", "e"),
                                  pod("r1", "x", node="", cpu="", ready="", restored="False")], POD_FIELDS)
    monkeypatch.setattr(queries, "DATA", str(tmp_path))
    queries.q_ready()
    line = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("| all | E2 | 3 |"))
    cells = [c.strip() for c in line.strip("|").split("|")]
    assert cells[3] == "2" and cells[4] == "5"  # runs, pods placed


# Finding 5: an unplaced Pod contributes no CPU platform and no restore denominator.

def test_q_proofs_ignores_unplaced_pods(tmp_path, monkeypatch, capsys):
    write(tmp_path / "pods.csv", [pod("r1", "a"), pod("r1", "x", node="", cpu="", ready="", restored="False")],
          POD_FIELDS)
    monkeypatch.setattr(queries, "DATA", str(tmp_path))
    queries.q_proofs()
    out = capsys.readouterr().out
    assert "Fan-out Pods restored: 1/1 placed" in out
    assert "CPU platforms seen: ['Intel Cascade Lake']" in out


# Finding 3: distinct values are cross-run unique values, not a sum of per-run counts.

def test_collision_summary_counts_cross_run_unique_values():
    cs = [
        {"run_id": "r1", "n": "2", "state_class": "otel_trace_id_first_request", "total": "2", "distinct": "1",
         "collided": "True", "values": "T1"},
        {"run_id": "r2", "n": "2", "state_class": "otel_trace_id_first_request", "total": "2", "distinct": "1",
         "collided": "True", "values": "T1"},
        {"run_id": "r3", "n": "4", "state_class": "otel_trace_id_first_request", "total": "4", "distinct": "2",
         "collided": "True", "values": "T1;T2"},
        {"run_id": "r1", "n": "2", "state_class": "hostname", "total": "2", "distinct": "2", "collided": "False",
         "values": "a;b"},
        {"run_id": "r2", "n": "2", "state_class": "hostname", "total": "2", "distinct": "2", "collided": "False",
         "values": "c;d"},
        {"run_id": "r1", "n": "1", "state_class": "hostname", "total": "1", "distinct": "1", "collided": "False",
         "values": "z"},
    ]
    pods = [pod("r1", "a", n=2), pod("r1", "b", n=2), pod("r2", "c", n=2, t0="2026-12-20T07:00:00.000Z",
                                                          container_started_s=90, container_age_s=15, etime_s=4605)]
    body = {r[0]: r for r in queries.collision_summary(cs, pods)}
    assert body["otel_trace_id_first_request"][1:] == [3, 3, 8, 2]
    assert body["hostname"][1:] == [2, 0, 4, 4]


def test_collision_summary_process_start_is_one_origin_across_runs():
    # r1 origin: 06:00 + 80 + 20 - 1000 ; r2 origin: 07:00 + 90 + 15 - 4605 -> same instant.
    cs = [{"run_id": r, "n": "2", "state_class": "process_start_time", "total": "2", "distinct": "1",
           "collided": "True", "values": "origin spread 0.0 s"} for r in ("r1", "r2")]
    pods = [pod("r1", "a", n=2), pod("r1", "b", n=2),
            pod("r2", "c", n=2, t0="2026-12-20T07:00:00.000Z", container_started_s=90, container_age_s=15,
                etime_s=4605),
            pod("r2", "d", n=2, t0="2026-12-20T07:00:00.000Z", container_started_s=90, container_age_s=15,
                etime_s=4606)]
    body = {r[0]: r for r in queries.collision_summary(cs, pods)}
    assert body["process_start_time"][1:] == [2, 2, 4, 1]


def test_report_reprices_per_region(tmp_path, capsys):
    write(tmp_path / "pods.csv", [pod("r1", "a")], POD_FIELDS)
    write(tmp_path / "nodes.csv", [
        {"node": "n1", "run_id": "r1", "zone": "us-central1-a", "created": "2026-12-20T06:00:00.000Z",
         "deleted": "2026-12-20T07:00:00.000Z"},
        {"node": "n2", "run_id": "r2", "zone": "europe-west1-b", "created": "2026-12-20T06:00:00.000Z",
         "deleted": "2026-12-20T07:00:00.000Z"}])
    fanout.main(["--out-dir", str(tmp_path), "--node-hourly", "0.5", "--node-hourly-region", "europe-west1=0.75",
                 "report"])
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["gpu_node_usd"] == 1.25


def test_run_ids_carry_the_tag():
    class A:
        experiment, n, rep, tag = "E2", 4, 2, "-euw1"
    assert fanout.run_id_for(A) == "E2-n4-r2-euw1"
    assert fanout.reclaim_run_id(A) == "E4-r2-euw1"
    A.tag = ""
    assert fanout.run_id_for(A) == "E2-n4-r2"
    assert fanout.snapshot_run_id(A) == "E0-snapshot"
    A.tag = "-euw1"
    assert fanout.snapshot_run_id(A) == "E0-snapshot-euw1"


def test_q_ready_splits_rows_by_region(tmp_path, monkeypatch, capsys):
    write(tmp_path / "pods.csv", [pod("r1", "a", zone="us-central1-a"), pod("r2-euw1", "b", zone="europe-west1-b")],
          POD_FIELDS)
    monkeypatch.setattr(queries, "DATA", str(tmp_path))
    queries.q_ready()
    out = capsys.readouterr().out
    assert "| all | E2 | 3 | 2 | 2 |" in out
    assert "| us-central1 | E2 | 3 | 1 | 1 |" in out
    assert "| europe-west1 | E2 | 3 | 1 | 1 |" in out


def test_q_reclaim_reports_per_region_and_overall(tmp_path, monkeypatch, capsys):
    fields = ["run_id", "victim_zone", "zone", "fresh_node", "node_ready_s", "pull_s", "restored_s", "ready_s",
              "first_200_s", "restored"]
    write(tmp_path / "reclaim.csv", [
        dict(run_id="E4-r3", victim_zone="us-central1-c", zone="us-central1-c", first_200_s=250, restored="True"),
        dict(run_id="E4-r1-euw1", victim_zone="europe-west1-b", zone="europe-west1-b", first_200_s=300,
             restored="True"),
        dict(run_id="E4-r2-euw1", victim_zone="europe-west1-b", zone="europe-west1-b", first_200_s=260,
             restored="True")], fields)
    monkeypatch.setattr(queries, "DATA", str(tmp_path))
    queries.q_reclaim()
    out = capsys.readouterr().out
    assert "| all | 3 | 260.0 | 300.0 | 36% |" in out
    assert "| europe-west1 | 2 | 280.0 | 300.0 | 31% |" in out
    assert "| us-central1 | 1 | 250.0 | 250.0 | 39% |" in out
