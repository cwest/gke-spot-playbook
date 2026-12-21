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

"""Reseed RNGs when a gVisor sandbox is restored from a snapshot.

Python imports `sitecustomize` at interpreter start, so putting this directory
on PYTHONPATH loads it into every Python process in the container: the vLLM
API server, the EngineCore process (which owns the GPU and samples tokens) and
anything else. Each process starts a daemon thread that opens
/proc/gvisor/checkpoint. That read blocks across a checkpoint and returns
"restore" in a restored sandbox, at which point the thread reseeds Python
`random`, NumPy, the torch CPU generator and, if this process has initialized
CUDA, every CUDA device's default generator, all from os.urandom.

The file must be opened *before* the snapshot to see the restore, so the hook
has to be in the snapshotted Pod. vLLM's engine process is a multiprocessing
child: with fork, the thread does not survive into the child, so the hook
re-arms itself there through os.register_at_fork; with spawn, the child is a
fresh interpreter and imports this file itself.

Off unless RNG_RESEED_ON_RESTORE is "1" (reseed) or "watch" (log only).
"""

import os
import sys
import threading
import time

_PATH = os.environ.get("RNG_RESEED_CHECKPOINT_FILE", "/proc/gvisor/checkpoint")
_LOG = os.environ.get("RNG_RESEED_LOG", "/tmp/rng-reseed.log")
# "1": reseed on restore. "watch": only log what the checkpoint file returns
# (the baseline arm of the measurement). Anything else: do nothing.
MODE = os.environ.get("RNG_RESEED_ON_RESTORE", "")
# Which generators to reseed (comma-separated); default all of them.
ALL_TARGETS = ("random", "numpy", "torch", "torch.cuda")
TARGETS = set(filter(None, os.environ.get("RNG_RESEED_TARGETS", ",".join(ALL_TARGETS)).split(",")))


def _log(msg):
    try:
        with open(_LOG, "a") as f:
            f.write("%.3f pid=%d %s\n" % (time.time(), os.getpid(), msg))
    except OSError:
        pass


def cuda_state(mods=None):
    """Seed and Philox offset of every CUDA default generator, without initializing CUDA."""
    mods = sys.modules if mods is None else mods
    if "torch" not in mods:
        return "torch not loaded"
    cuda = mods["torch"].cuda
    if not cuda.is_initialized():
        return "cuda not initialized"
    return " ".join("cuda%d initial_seed=%d offset=%d" % (i, g.initial_seed(), g.get_offset())
                    for i, g in enumerate(cuda.default_generators))


def reseed(mods=None):
    """Seed the targeted generators the process has loaded from fresh OS entropy; return the seed."""
    mods = sys.modules if mods is None else mods
    seed = int.from_bytes(os.urandom(8), "little") & (2**63 - 1)
    done = []
    if "random" in mods and "random" in TARGETS:
        mods["random"].seed(seed)
        done.append("random")
    if "numpy" in mods and "numpy" in TARGETS:
        mods["numpy"].random.seed(seed % 2**32)
        done.append("numpy")
    if "torch" in mods:
        torch = mods["torch"]
        if "torch" in TARGETS:
            torch.manual_seed(seed)  # CPU generator (also seeds CUDA if it is up)
            done.append("torch")
        if "torch.cuda" in TARGETS and torch.cuda.is_initialized():
            torch.cuda.manual_seed_all(seed)
            done.append("torch.cuda")
    _log("reseeded " + ",".join(done))
    return seed


def watch_once():
    try:
        with open(_PATH) as f:
            value = f.read().strip()
    except OSError as e:
        _log("checkpoint file unavailable: %s" % e)
        return False
    _log("checkpoint file read: %s" % value)
    if value == "restore":
        try:
            _log("state at restore: " + cuda_state())
        except Exception as e:  # noqa: BLE001 - diagnostics must never kill the watcher
            _log("state at restore: error %s" % e)
        if MODE == "1":
            reseed()
    return True


def _loop():
    while watch_once():
        time.sleep(0.5)


def start():
    t = threading.Thread(target=_loop, name="rng-reseed-on-restore", daemon=True)
    t.start()
    return t


if MODE in ("1", "watch"):
    start()
    os.register_at_fork(after_in_child=start)
