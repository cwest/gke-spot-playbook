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

"""In-cluster first-200 prober for the Act 6 fan-out beat (stdlib only).

Runs inside the prober Pod. Watches the namespace's vLLM Pods through the
Kubernetes API (the Pod's ServiceAccount may list Pods), and as soon as a new
Pod has an IP, polls POST /v1/completions on it until the first 200. For each
Pod it prints one JSON line with the first-200 wall time and two response IDs:

  req1  no X-Request-Id header, so vLLM mints the request ID itself
  req2  X-Request-Id: <run>-<pod>-2, so its trace can be found by name

Pods named in --exclude (already serving before t0) are ignored, which is how
the reclaim experiment waits for the replacement Pod only.
"""

import argparse
import json
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

SA = "/var/run/secrets/kubernetes.io/serviceaccount"
API = "https://kubernetes.default.svc"
PROMPT = {"prompt": "The capital of France is", "max_tokens": 8, "temperature": 0}


def utc(ts=None):
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def list_pods(namespace, selector):
    with open(f"{SA}/token") as f:
        token = f.read().strip()
    ctx = ssl.create_default_context(cafile=f"{SA}/ca.crt")
    url = f"{API}/api/v1/namespaces/{namespace}/pods?labelSelector={selector}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, context=ctx, timeout=10) as r:
        return json.load(r)["items"]


def complete(ip, request_id=None, timeout=10):
    headers = {"Content-Type": "application/json"}
    if request_id:
        headers["X-Request-Id"] = request_id
    req = urllib.request.Request(f"http://{ip}:8000/v1/completions",
                                 data=json.dumps(PROMPT).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.load(r)


def probe(pod, ip, run_id, deadline, out, lock):
    attempts = 0
    while time.time() < deadline:
        attempts += 1
        try:
            status, body = complete(ip)
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(0.5)
            continue
        if status == 200:
            t200 = time.time()
            req2 = None
            try:
                _, body2 = complete(ip, request_id=f"{run_id}-{pod}-2")
                req2 = body2.get("id")
            except (urllib.error.URLError, OSError, ValueError) as e:
                req2 = f"error:{e}"
            rec = {"pod": pod, "ip": ip, "first_200": utc(t200), "attempts": attempts,
                   "req1_id": body.get("id"), "req2_id": req2,
                   "text": body["choices"][0]["text"] if body.get("choices") else None}
            with lock:
                out.append(rec)
                print(json.dumps(rec), flush=True)
            return
        time.sleep(0.5)
    with lock:
        rec = {"pod": pod, "ip": ip, "first_200": None, "attempts": attempts, "error": "timeout"}
        out.append(rec)
        print(json.dumps(rec), flush=True)


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--namespace", default="act6-fanout")
    p.add_argument("--selector", default="app=vllm-fanout")
    p.add_argument("--n", type=int, required=True, help="Pods to wait for")
    p.add_argument("--run-id", required=True)
    p.add_argument("--exclude", default="", help="comma-separated Pod names to ignore")
    p.add_argument("--timeout", type=int, default=1200)
    a = p.parse_args(argv)

    excluded = {x for x in a.exclude.split(",") if x}
    deadline = time.time() + a.timeout
    started, threads, out, lock = set(), [], [], threading.Lock()
    print(json.dumps({"event": "prober_start", "at": utc(), "n": a.n}), flush=True)
    while time.time() < deadline and len(started) < a.n:
        try:
            pods = list_pods(a.namespace, a.selector)
        except (urllib.error.URLError, OSError) as e:
            print(json.dumps({"event": "list_error", "error": str(e)}), file=sys.stderr, flush=True)
            time.sleep(1)
            continue
        for pod in pods:
            name = pod["metadata"]["name"]
            ip = pod.get("status", {}).get("podIP")
            if name in excluded or name in started or not ip or pod["metadata"].get("deletionTimestamp"):
                continue
            started.add(name)
            t = threading.Thread(target=probe, args=(name, ip, a.run_id, deadline, out, lock), daemon=True)
            t.start()
            threads.append(t)
        time.sleep(0.5)
    for t in threads:
        t.join(max(0, deadline - time.time()))
    print(json.dumps({"event": "prober_done", "at": utc(), "probed": len(out)}), flush=True)
    return 0 if len(out) == a.n and all(r.get("first_200") for r in out) else 1


if __name__ == "__main__":
    sys.exit(main())
