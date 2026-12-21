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

import importlib.util
import os
import sys
import threading
import time
import types

HOOK = os.path.join(os.path.dirname(__file__), "..", "hook", "sitecustomize.py")


def load_hook(monkeypatch, path, enabled="0"):
    monkeypatch.setenv("RNG_RESEED_ON_RESTORE", enabled)
    monkeypatch.setenv("RNG_RESEED_CHECKPOINT_FILE", str(path))
    monkeypatch.setenv("RNG_RESEED_LOG", str(path) + ".log")
    spec = importlib.util.spec_from_file_location("rng_hook_under_test", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeCuda:
    def __init__(self, initialized):
        self._init = initialized
        self.seeds = []

    def is_initialized(self):
        return self._init

    def manual_seed_all(self, s):
        self.seeds.append(s)


def fake_modules(cuda_initialized=True):
    calls = {"random": [], "numpy": [], "torch": []}
    rnd = types.SimpleNamespace(seed=lambda s: calls["random"].append(s))
    np = types.SimpleNamespace(random=types.SimpleNamespace(seed=lambda s: calls["numpy"].append(s)))
    cuda = FakeCuda(cuda_initialized)
    torch = types.SimpleNamespace(manual_seed=lambda s: calls["torch"].append(s), cuda=cuda)
    return {"random": rnd, "numpy": np, "torch": torch}, calls, cuda


def test_reseed_draws_fresh_entropy_into_every_loaded_generator(tmp_path, monkeypatch):
    hook = load_hook(monkeypatch, tmp_path / "ckpt")
    mods, calls, cuda = fake_modules()
    s1 = hook.reseed(mods)
    s2 = hook.reseed(mods)
    assert s1 != s2
    assert calls["random"] == [s1, s2]
    assert calls["torch"] == [s1, s2]
    assert cuda.seeds == [s1, s2]
    # NumPy's legacy seed must fit in 32 bits.
    assert calls["numpy"] == [s1 % 2**32, s2 % 2**32]
    assert "reseeded random,numpy,torch,torch.cuda" in (tmp_path / "ckpt.log").read_text()


def test_targets_limit_which_generators_are_reseeded(tmp_path, monkeypatch):
    hook = load_hook(monkeypatch, tmp_path / "ckpt")
    monkeypatch.setattr(hook, "TARGETS", {"torch.cuda"})
    mods, calls, cuda = fake_modules()
    s = hook.reseed(mods)
    assert cuda.seeds == [s]
    assert calls == {"random": [], "numpy": [], "torch": []}
    assert "reseeded torch.cuda" in (tmp_path / "ckpt.log").read_text()


def test_restore_logs_cuda_generator_state_before_reseeding(tmp_path, monkeypatch):
    ckpt = tmp_path / "ckpt"
    hook = load_hook(monkeypatch, ckpt)
    monkeypatch.setattr(hook, "MODE", "watch")
    gen = types.SimpleNamespace(initial_seed=lambda: 0, get_offset=lambda: 4242)
    mods, _, cuda = fake_modules()
    cuda.default_generators = [gen]
    monkeypatch.setattr(hook, "sys", types.SimpleNamespace(modules=mods))
    ckpt.write_text("restore\n")
    hook.watch_once()
    assert "cuda0 initial_seed=0 offset=4242" in (tmp_path / "ckpt.log").read_text()


def test_state_summary_is_empty_without_cuda(tmp_path, monkeypatch):
    hook = load_hook(monkeypatch, tmp_path / "ckpt")
    mods, _, _ = fake_modules(cuda_initialized=False)
    assert hook.cuda_state(mods) == "cuda not initialized"
    del mods["torch"]
    assert hook.cuda_state(mods) == "torch not loaded"


def test_reseed_does_not_initialize_cuda_in_a_process_that_never_used_it(tmp_path, monkeypatch):
    hook = load_hook(monkeypatch, tmp_path / "ckpt")
    mods, calls, cuda = fake_modules(cuda_initialized=False)
    hook.reseed(mods)
    assert cuda.seeds == []
    assert len(calls["torch"]) == 1


def test_reseed_skips_modules_the_process_never_imported(tmp_path, monkeypatch):
    hook = load_hook(monkeypatch, tmp_path / "ckpt")
    mods, calls, _ = fake_modules()
    del mods["torch"], mods["numpy"]
    hook.reseed(mods)
    assert len(calls["random"]) == 1


def test_watcher_reseeds_only_when_the_checkpoint_file_reads_restore(tmp_path, monkeypatch):
    ckpt = tmp_path / "ckpt"
    hook = load_hook(monkeypatch, ckpt)
    monkeypatch.setattr(hook, "MODE", "1")
    seen = []
    monkeypatch.setattr(hook, "reseed", lambda mods=None: seen.append("reseeded") or 7)
    ckpt.write_text("checkpoint\n")
    hook.watch_once()
    assert seen == []
    ckpt.write_text("restore\n")
    hook.watch_once()
    assert seen == ["reseeded"]
    log = (tmp_path / "ckpt.log").read_text()
    assert "read: restore" in log and f"pid={os.getpid()}" in log


def test_watch_mode_logs_the_restore_without_reseeding(tmp_path, monkeypatch):
    ckpt = tmp_path / "ckpt"
    hook = load_hook(monkeypatch, ckpt)
    monkeypatch.setattr(hook, "MODE", "watch")
    seen = []
    monkeypatch.setattr(hook, "reseed", lambda mods=None: seen.append("reseeded") or 7)
    ckpt.write_text("restore\n")
    hook.watch_once()
    assert seen == []
    assert "read: restore" in (tmp_path / "ckpt.log").read_text()


def test_start_runs_the_watcher_on_a_daemon_thread(tmp_path, monkeypatch):
    ckpt = tmp_path / "ckpt"
    ckpt.write_text("restore\n")
    hook = load_hook(monkeypatch, ckpt, enabled="0")
    monkeypatch.setattr(hook, "MODE", "1")
    seen = threading.Event()
    monkeypatch.setattr(hook, "reseed", lambda mods=None: seen.set() or 1)
    t = hook.start()
    assert t.daemon
    assert seen.wait(5)


def test_disabled_hook_starts_nothing_and_registers_no_fork_handler(tmp_path, monkeypatch):
    registered = []
    monkeypatch.setattr(os, "register_at_fork", lambda **kw: registered.append(kw))
    before = threading.active_count()
    load_hook(monkeypatch, tmp_path / "ckpt", enabled="0")
    time.sleep(0.05)
    assert registered == []
    assert threading.active_count() == before


def test_watch_mode_also_rearms_in_forked_children(tmp_path, monkeypatch):
    registered = []
    monkeypatch.setattr(os, "register_at_fork", lambda **kw: registered.append(kw))
    load_hook(monkeypatch, tmp_path / "missing", enabled="watch")
    assert len(registered) == 1


def test_enabled_hook_rearms_in_every_forked_child(tmp_path, monkeypatch):
    registered = []
    monkeypatch.setattr(os, "register_at_fork", lambda **kw: registered.append(kw))
    # No checkpoint file: the import-time watcher thread exits at once.
    hook = load_hook(monkeypatch, tmp_path / "missing", enabled="1")
    assert len(registered) == 1
    assert registered[0]["after_in_child"] == hook.start


def test_real_reseed_changes_python_random_state(tmp_path, monkeypatch):
    hook = load_hook(monkeypatch, tmp_path / "ckpt")
    import random
    random.seed(0)
    a = random.random()
    random.seed(0)
    hook.reseed({"random": random})
    assert random.random() != a
    assert "random" in sys.modules
