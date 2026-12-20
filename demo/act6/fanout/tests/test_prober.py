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

"""The prober runs detached in its Pod, so a dropped exec stream can't lose a run."""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import fanout  # noqa: E402


class FakePod:
    """Stands in for `kubectl exec prober -- sh -c <script>` against a file table."""

    def __init__(self):
        self.files = {}
        self.scripts = []
        self.fail_next = 0

    def __call__(self, *args, check=True, timeout=600, stdin=None):
        assert args[:4] == ("-n", fanout.NS, "exec", "prober")
        script = args[-1]
        self.scripts.append(script)
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("websocket: close 1006 (abnormal closure): unexpected EOF")
        if script.startswith("cat "):
            path = script.split()[1]
            if path in self.files:
                return self.files[path]
            if check:
                raise RuntimeError("no such file")
            return ""
        return ""


def test_start_launches_firstok_detached_and_returns_at_once():
    pod = FakePod()
    p = fanout.Prober("E4-r1", 1, exclude=["a", "b"], kubectl_fn=pod)
    p.start()
    script = pod.scripts[-1]
    assert "nohup" in script and script.rstrip().endswith("&")
    assert "/probe/firstok.py" in script and "--n 1" in script and "--run-id E4-r1" in script
    assert "--exclude a,b" in script
    assert f"> {p.base}.out" in script and f"> {p.base}.rc" in script
    assert pod.scripts[0].startswith(f"rm -f {p.base}.")


def test_poll_is_none_until_rc_file_exists():
    pod = FakePod()
    p = fanout.Prober("E1-n1-r1", 1, kubectl_fn=pod)
    p.start()
    assert p.poll() is None
    pod.files[f"{p.base}.rc"] = "0\n"
    assert p.poll() == 0


def test_poll_survives_a_dropped_exec_stream():
    pod = FakePod()
    p = fanout.Prober("E4-r2", 1, kubectl_fn=pod)
    p.start()
    pod.fail_next = 1
    assert p.poll() is None  # stream error means "unknown", not "finished"
    pod.files[f"{p.base}.rc"] = "1\n"
    assert p.poll() == 1


def test_collect_reads_the_probe_records_from_the_pod():
    pod = FakePod()
    p = fanout.Prober("E4-r3", 1, kubectl_fn=pod, interval=0)
    p.start()
    pod.files[f"{p.base}.rc"] = "0\n"
    pod.files[f"{p.base}.out"] = (
        '{"event": "prober_start", "at": "x", "n": 1}\n'
        '{"pod": "vllm-1", "ip": "10.0.0.1", "first_200": "2026-12-20T12:02:13.882Z"}\n'
        '{"event": "prober_done", "at": "y", "probed": 1}\n')
    pod.files[f"{p.base}.err"] = ""
    probes, log = fanout.prober_collect(p)
    assert list(probes) == ["vllm-1"]
    assert probes["vllm-1"]["first_200"] == "2026-12-20T12:02:13.882Z"
    assert "prober_done" in log


def test_collect_retries_a_dropped_read():
    pod = FakePod()
    p = fanout.Prober("E4-r3", 1, kubectl_fn=pod, interval=0)
    p.start()
    pod.files[f"{p.base}.rc"] = "0\n"
    pod.files[f"{p.base}.out"] = '{"pod": "vllm-1", "first_200": "t"}\n'
    pod.files[f"{p.base}.err"] = ""
    pod.fail_next = 2
    probes, _ = fanout.prober_collect(p)
    assert "vllm-1" in probes


def test_kill_signals_the_recorded_pid():
    pod = FakePod()
    p = fanout.Prober("E2-n4-r1", 4, kubectl_fn=pod)
    p.start()
    p.kill()
    assert f"kill $(cat {p.base}.pid)" in pod.scripts[-1]


def test_collect_times_out_if_the_prober_never_finishes():
    pod = FakePod()
    p = fanout.Prober("E1-n1-r3", 1, kubectl_fn=pod, interval=0)
    p.start()
    with pytest.raises(TimeoutError):
        fanout.prober_collect(p, timeout=0)
