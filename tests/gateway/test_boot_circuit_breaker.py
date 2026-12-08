"""Regression coverage for the gateway boot crash-loop circuit breaker.

A supervised gateway (s6 ``finish`` / systemd ``Restart=always``) that dies with the
SAME exception on every boot used to be respawned on the supervisor cadence forever:
one downstream fleet saw 1,372 identical boots in 17 h because the existing
respawn-storm breaker only backs off, never halts. The breaker supplies the missing
"same exception N times -> stop" edge: it fingerprints boot exceptions, counts
consecutive identical ones, backs off 5 s -> 30 s -> 120 s, and at N (default 5)
trips -- writing ``boot_failure.json``, filing one deduped incident and exiting 79
so the supervisor parks. After ``cooldown_seconds`` exactly one probe boot is
allowed through, so a fixed patch self-heals without human action.
"""

import json
import time
from datetime import datetime, timezone

import pytest

from gateway import boot_circuit_breaker as bcb
from gateway.restart import GATEWAY_BOOT_BREAKER_EXIT_CODE


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolate every breaker path under tmp_path; never touch real config or ledger."""

    class _Env:
        pass

    e = _Env()
    e.home = tmp_path
    e.filed = []
    monkeypatch.setattr(bcb, "_home", lambda: tmp_path)
    monkeypatch.setattr(bcb, "_config", lambda: {})
    monkeypatch.setattr(
        bcb, "file_incident",
        lambda verdict: e.filed.append(verdict["fingerprint"]) or "test-incident",
    )
    monkeypatch.delenv("HERMES_GATEWAY_BOOT_BREAKER_N", raising=False)
    monkeypatch.delenv("HERMES_PATCH_DIR", raising=False)
    return e


def _make_exc(msg="config load failed", exc_type=RuntimeError):
    """A real exception WITH a traceback, raised at a deterministic source line."""
    try:
        raise exc_type(msg)
    except exc_type as exc:
        return exc


def _write_state(home, **state):
    path = home / "gateway" / "boot_breaker.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")


def _read_state(home):
    return json.loads((home / "gateway" / "boot_breaker.json").read_text(encoding="utf-8"))


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


# ---------------------------------------------------------------- pure functions


def test_backoff_ladder_and_cap():
    ladder = [5.0, 30.0, 120.0]
    assert bcb.backoff_seconds(0, ladder) == 0.0
    assert bcb.backoff_seconds(-3, ladder) == 0.0
    assert bcb.backoff_seconds(1, ladder) == 5.0
    assert bcb.backoff_seconds(2, ladder) == 30.0
    assert bcb.backoff_seconds(3, ladder) == 120.0
    assert bcb.backoff_seconds(50, ladder) == 120.0  # capped, never grows past the ladder
    assert bcb.backoff_seconds(1, [2.0, 4.0]) == 2.0
    assert bcb.backoff_seconds(9, [2.0, 4.0]) == 4.0


def test_breaker_settings_defaults(env):
    s = bcb.breaker_settings()
    assert s["max_identical_failures"] == 5
    assert s["backoff_seconds"] == [5.0, 30.0, 120.0]
    assert s["cooldown_seconds"] == 3600.0
    assert s["park_seconds"] == 120.0
    assert s["enabled"] is True


def test_env_escape_hatch(monkeypatch):
    import hermes_cli.config as hc

    monkeypatch.setattr(hc, "load_config", lambda: {})
    monkeypatch.setenv("HERMES_GATEWAY_BOOT_BREAKER_N", "2")
    assert bcb._config()["max_identical_failures"] == 2
    # Garbage must not poison settings: the raw value is ignored, defaults stand.
    monkeypatch.setenv("HERMES_GATEWAY_BOOT_BREAKER_N", "garbage")
    assert bcb.breaker_settings()["max_identical_failures"] == 5


# ---------------------------------------------------------------- fingerprints


_TB_A = '''Traceback (most recent call last):
  File "/srv/app/gateway/run.py", line 4978, in run_gateway
    await _boot_path()
  File "/srv/app/gateway/run.py", line 5011, in _boot_path
    raise RuntimeError("boot exploded after 17 s (pid 4242)")
RuntimeError: boot exploded after 17 s (pid 4242)
'''


def test_fingerprint_from_traceback_ignores_lines_numbers_pids():
    tb_b = (
        _TB_A.replace("line 4978", "line 4979")
        .replace("line 5011", "line 5012")
        .replace("17 s", "18 s")
        .replace("pid 4242", "pid 4343")
    )
    # A patch landing mid-loop shifts line numbers; durations/PIDs differ per respawn.
    # None of it may read as a NEW failure -- that is what let 1,372 respawns look
    # like 1,372 distinct crashes.
    assert bcb.fingerprint_from_traceback(_TB_A) == bcb.fingerprint_from_traceback(tb_b)
    other_type = _TB_A.replace("RuntimeError", "ValueError")
    assert bcb.fingerprint_from_traceback(_TB_A) != bcb.fingerprint_from_traceback(other_type)
    # Degenerate input stays stable (never raises).
    assert bcb.fingerprint_from_traceback("") == bcb.fingerprint_from_traceback("")


def test_boot_fingerprint_structure_and_stability():
    fp = bcb.boot_fingerprint(_make_exc())
    assert fp["exception_type"] == "RuntimeError"
    assert fp["exception_message"].startswith("config load failed")
    assert fp["root_cause"].startswith("RuntimeError")
    assert fp["chain"] and all("type" in link and "frames" in link for link in fp["chain"])
    assert len(fp["fingerprint"]) == 16 and len(fp["identity"]) == 16
    # Same raise site -> stable fingerprint.
    assert bcb.boot_fingerprint(_make_exc())["fingerprint"] == fp["fingerprint"]
    # Different failure -> different identity (the chain must not collapse distinct bugs).
    assert bcb.boot_fingerprint(_make_exc(msg="different failure"))["identity"] != fp["identity"]


# ---------------------------------------------------------------- the gate


def test_gate_runs_on_clean_history(env):
    v = bcb.gate(now=time.time())
    assert v["action"] == "run" and v["consecutive"] == 0
    assert v["reason"] == "clean boot history"


def test_gate_backoff_then_halt(env, monkeypatch):
    monkeypatch.setattr(bcb, "_config", lambda: {"max_identical_failures": 3})
    now = time.time()
    _write_state(env.home, consecutive=1, last_failure_ts=_iso(now))
    v = bcb.gate(now=now)
    assert v["action"] == "backoff" and v["delay_s"] == 5.0 and v["consecutive"] == 1
    _write_state(env.home, consecutive=2, last_failure_ts=_iso(now))
    v = bcb.gate(now=now)
    assert v["action"] == "backoff" and v["delay_s"] == 30.0
    _write_state(env.home, consecutive=3, last_failure_ts=_iso(now))
    v = bcb.gate(now=now)
    assert v["action"] == "halt"
    assert v["delay_s"] == 120.0  # ladder cap, bounded by park_seconds
    assert "tripped" in v["reason"]


def test_gate_probe_after_cooldown(env, monkeypatch):
    monkeypatch.setattr(bcb, "_config",
                        lambda: {"max_identical_failures": 3, "cooldown_seconds": 60.0})
    now = time.time()
    _write_state(env.home, consecutive=3, last_failure_ts=_iso(now - 61))
    v = bcb.gate(now=now)
    assert v["action"] == "run" and "probe" in v["reason"]
    _write_state(env.home, consecutive=3, last_failure_ts=_iso(now - 30))
    assert bcb.gate(now=now)["action"] == "halt"


def test_gate_disabled_never_halts(env, monkeypatch):
    now = time.time()
    _write_state(env.home, consecutive=99, last_failure_ts=_iso(now))
    for cfg in ({"enabled": False}, {"max_identical_failures": 0}):
        monkeypatch.setattr(bcb, "_config", lambda c=cfg: dict(c))
        v = bcb.gate(now=now)
        assert v["action"] == "run" and v["reason"] == "breaker disabled"


# ---------------------------------------------------------------- record / trip / clear


def test_record_trips_at_n_writes_artifact_and_files_incident(env, monkeypatch):
    monkeypatch.setattr(bcb, "_config", lambda: {"max_identical_failures": 3})
    exc = _make_exc()
    v1 = bcb.record_boot_failure(exc, source="test")
    v2 = bcb.record_boot_failure(exc, source="test")
    v3 = bcb.record_boot_failure(exc, source="test")
    assert (v1["consecutive"], v2["consecutive"], v3["consecutive"]) == (1, 2, 3)
    assert not v1["tripped"] and not v2["tripped"] and v3["tripped"]
    # Exactly one artifact + one incident row on the trip (the dedupe that keeps
    # 1,372 respawns from becoming 1,372 incident rows).
    assert len(env.filed) == 1 and env.filed[0] == v3["fingerprint"]
    artifact = env.home / "boot_failure.json"
    assert artifact.exists()
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    assert payload["schema"] == "hermes.boot_failure/1"
    assert payload["written_by"] == bcb.MARKER == "boot-circuit-breaker"
    assert payload["consecutive_identical_failures"] == 3
    assert payload["exception_type"] == "RuntimeError"
    state = _read_state(env.home)
    assert state["consecutive"] == 3 and state["tripped"] is True
    assert len(state["history"]) == 3


def test_record_resets_chain_on_different_exception(env, monkeypatch):
    monkeypatch.setattr(bcb, "_config", lambda: {"max_identical_failures": 5})
    exc_a = _make_exc(msg="first failure")
    exc_b = _make_exc(msg="second failure")
    a = bcb.record_boot_failure(exc_a)
    bcb.record_boot_failure(exc_a)
    v = bcb.record_boot_failure(exc_b)
    assert v["consecutive"] == 1 and not v["tripped"]
    state = _read_state(env.home)
    assert state["identity_changed_from"] == a["identity"]
    assert state["identity"] == bcb.boot_fingerprint(exc_b)["identity"]


def test_clear_boot_breaker_resets_trip(env, monkeypatch):
    monkeypatch.setattr(bcb, "_config", lambda: {"max_identical_failures": 3})
    exc = _make_exc()
    for _ in range(3):
        bcb.record_boot_failure(exc)
    assert _read_state(env.home)["tripped"] is True
    bcb.clear_boot_breaker("operator restart")
    state = _read_state(env.home)
    assert state["consecutive"] == 0 and state["tripped"] is False
    assert state["cleared_reason"] == "operator restart"
    assert bcb.gate(now=time.time())["action"] == "run"


# ---------------------------------------------------------------- exit-diag tally


def test_exit_diag_folds_into_daily_tally(env):
    diag = env.home / "diag.log"
    ts = "2026-12-07T12:00:00+00:00"
    bcb.record_exit_diag({"ts": ts, "tag": "gateway.exit_nonzero", "exc_type": "RuntimeError"},
                         diag_path=diag)
    bcb.record_exit_diag({"ts": ts, "tag": "gateway.exit_nonzero", "exc_type": "RuntimeError"},
                         diag_path=diag)
    bcb.record_exit_diag({"ts": ts, "tag": "gateway.exit_clean"}, diag_path=diag)
    assert len(diag.read_text(encoding="utf-8").splitlines()) == 3
    tally = json.loads(
        (env.home / "logs" / "exit-diag-daily.json").read_text(encoding="utf-8"))
    day = tally["2026-12-07"]
    assert day["exits"] == 3
    assert day["tags"] == {"gateway.exit_nonzero": 2, "gateway.exit_clean": 1}
    assert day["exceptions"] == {"RuntimeError": 2}
    assert day["boot_failures"] == 2
    assert tally["_watermark"] == ts
    summary = bcb.read_daily_tally()
    assert summary["total_exits"] == 3 and summary["total_boot_failures"] == 2
    assert len(summary["days"]) == 1


# ---------------------------------------------------------------- patch-integrity gating


def test_suspect_patch_tasks_requires_env(env, monkeypatch):
    frames = ["/srv/app/gateway/run.py:4978 in run_gateway"]
    # Unset HERMES_PATCH_DIR -> no-op. There is no built-in fleet path default.
    assert bcb._suspect_patch_tasks(frames) == []
    assert bcb._suspect_patch_tasks([]) == []
    patch_root = env.home / "patches"
    (patch_root / "task_boot" / "patched").mkdir(parents=True)
    (patch_root / "task_boot" / "patched" / "run.py").write_text("# snapshot\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_PATCH_DIR", str(patch_root))
    assert bcb._suspect_patch_tasks(frames) == ["task_boot"]


# ---------------------------------------------------------------- supervisor contract


def test_boot_breaker_exit_code_and_s6_finish_mapping():
    assert GATEWAY_BOOT_BREAKER_EXIT_CODE == 79
    from hermes_cli.service_manager import S6ServiceManager

    script = S6ServiceManager._render_finish_script()
    # 78 (fatal config), 79 (breaker trip) and 0 (clean stop) all park s6 via 125.
    assert 'if [ "$1" = "78" ]; then' in script
    assert 'if [ "$1" = "79" ]; then' in script
    assert script.count("exit 125") == 3
    assert script.rstrip().endswith("exit 0")