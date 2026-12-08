"""Boot crash-loop circuit breaker.

Problem this fixes: the gateway is supervised (s6 ``finish`` / systemd ``Restart=always``),
so a process that dies *during boot* is respawned every ~11 s forever. On 2026-11-24 a
patched boot path raised the identical exception 1,372 times in 17 h: the respawn-storm
breaker only backoff-sleeps (it never stops the loop), no ``boot_failure.json`` was ever
written, and no incident row reached the cron incident ledger -- so nothing downstream saw it.

The breaker is the missing "same exception N times -> stop" edge:

  1. Every boot exception is fingerprinted (exception type + the application frames in the
     traceback + the root-cause chain). Consecutive *identical* fingerprints are counted.
  2. A count of 1..N-1 respawns with a growing backoff (5 s -> 30 s -> 120 s cap) instead of
     the fixed ~11 s supervisor cadence.
  3. At N (default 5) the breaker TRIPS: it writes ``<HERMES_HOME>/boot_failure.json``
     (exception type, module:line, suspect patch task ids, pid, timestamp, count), files one
     deduped row in the cron incident ledger, and exits ``GATEWAY_BOOT_BREAKER_EXIT_CODE``
     (79) -- which the s6 finish script maps to 125 and systemd parks via
     ``RestartPreventExitStatus``, so the respawn stops.
  4. A supervisor that ignores the exit code still cannot flood: the gate parks with the
     120 s cap before re-exiting 79, and after ``cooldown_seconds`` (default 1 h) it lets
     exactly one probe boot through, so a fixed patch self-heals without human action.
  5. ``gateway-exit-diag.log`` is rotated and every record is folded into
     ``logs/exit-diag-daily.json`` (per-day, per-tag, per-exception tally), which is what the
     nightly retro reads instead of grepping 1,372 rows.

Everything here is best-effort: a breaker that cannot write its state must never itself
become the boot failure. Every public entry point swallows its own I/O errors.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("gateway.boot")

# --- tunables (config: gateway.boot_circuit_breaker; env: HERMES_GATEWAY_BOOT_BREAKER_N) ---
DEFAULT_MAX_IDENTICAL = 5
DEFAULT_BACKOFF_LADDER = (5.0, 30.0, 120.0)  # 5s -> 30s -> 120s cap
DEFAULT_COOLDOWN_S = 3600.0
DEFAULT_PARK_S = 120.0
MAX_HISTORY = 20
MAX_TALLY_DAYS = 14
EXIT_DIAG_ROTATE_LINES = 3000
EXIT_DIAG_KEEP_LINES = 1500

# Frames from the interpreter / third-party libs are noise: the same asyncio.run() frame
# appears in every boot crash, so it must not be part of the identity of the failure.
_NOISE_MARKERS = (
    "site-packages", "/lib/python", "asyncio/", "importlib", "encodings/",
    "concurrent/futures", "/usr/lib/python",
)
# Everything that changes between two respawns of the SAME crash: ISO timestamps, PIDs,
# object addresses, durations. Stripped so 1,372 log blocks fingerprint as one failure.
_TRACE_NOISE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ][\d:]{5,8}(?:\.\d+)?Z?"
    r"|\b(?:pid|proc|process)\s+\d+"
    r"|0x[0-9a-f]+"
    r"|\b\d+(?:\.\d+)?\s*(?:ms|s|secs?|seconds?|mins?|minutes?|hours?)\b"
)

MARKER = "boot-circuit-breaker"
WATERMARK_KEY = "_watermark"


def _home() -> Path:
    """Launch home for gateway identity files (never the per-session override)."""
    try:
        from hermes_constants import get_process_hermes_home

        return Path(get_process_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))


def state_path() -> Path:
    return _home() / "gateway" / "boot_breaker.json"


def artifact_path() -> Path:
    return _home() / "boot_failure.json"


def tally_path() -> Path:
    return _home() / "logs" / "exit-diag-daily.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _epoch_of(ts: Any) -> Optional[float]:
    """ISO string (or already-epoch number) -> epoch seconds, or None if unparseable."""
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except (ValueError, TypeError):
        return None


def _read_json(path: Path) -> Optional[dict]:
    try:
        raw = path.read_text(encoding="utf-8-sig")
        if not raw.strip():
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_json_atomic(path: Path, payload: dict) -> bool:
    """Write JSON atomically; return True on success. Never raises."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, default=str, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("boot breaker: could not write %s: %s", path, exc)
        return False


# ---------------------------------------------------------------- fingerprinting
def _app_frames(tb) -> List[str]:
    """Traceback frames that belong to Hermes code, outermost-last, as ``file:line in func``."""
    frames: List[str] = []
    node = tb
    while node is not None:
        filename = node.tb_frame.f_code.co_filename
        if not any(marker in filename for marker in _NOISE_MARKERS):
            frames.append(f"{filename}:{node.tb_lineno} in {node.tb_frame.f_code.co_name}")
        node = node.tb_next
    return frames


def _chain(exc: BaseException, depth: int = 0) -> List[Tuple[str, List[str]]]:
    """The exception and its __cause__/__context__ chain (bounded), each with its app frames."""
    if exc is None or depth > 6:
        return []
    entry = (type(exc).__name__, _app_frames(exc.__traceback__))
    children: List[Tuple[str, List[str]]] = []
    seen = {id(exc)}
    for link in (getattr(exc, "__cause__", None), getattr(exc, "__context__", None)):
        if link is not None and id(link) not in seen:
            seen.add(id(link))
            children.extend(_chain(link, depth + 1))
    return [entry] + children


def _line_free(frames: List[str]) -> List[str]:
    """Frames as ``file in func``, dropping line numbers.

    Line numbers move the moment a module is patched (the 17 h loop logged the same crash at
    ``run.py:4978`` and ``run.py:4979``, and at ``run_bootstrap.py:745`` and ``:772`). If the
    identity keyed on line numbers, one crash would look like several different crashes, the
    consecutive counter would reset, and the breaker would never trip — which is exactly how
    1,372 respawns went unrecorded.
    """
    return [re.sub(r":\d+ in", " in", f) for f in frames]


def boot_fingerprint(exc: BaseException) -> Dict[str, Any]:
    """Stable identity of a boot failure: type + app frames + root cause.

    The fingerprint deliberately ignores timestamps, PIDs and durations so 1,372 respawns of
    the same broken boot path collapse into ONE fingerprint (and one incident row). ``identity``
    additionally ignores source LINE numbers: the fleet patches boot modules while a loop is
    running, and a shifted line number must not look like a new, unrelated crash.
    """
    chain = _chain(exc)
    deepest = chain[0][1][-1] if chain and chain[0][1] else ""
    root_type, root_frames = (chain[-1] if chain else (type(exc).__name__, []))
    root_frame = root_frames[-1] if root_frames else ""
    message = re.sub(r"\b\d+(?:\.\d+)?\s*(?:ms|s|secs?|seconds?|mins?|minutes?|hours?)\b", "<n>",
                     str(exc or "").strip().lower())[:200]
    material = "|".join([type(exc).__name__, message, deepest, root_type, root_frame]
                        + [(f"{t}:{f[-1]}" if f else t) for t, f in chain[:4]])
    identity_material = "|".join(
        [type(exc).__name__, message, _line_free([deepest])[0], root_type,
         _line_free([root_frame])[0]]
        + [f"{t}|{'|'.join(_line_free(f[:6]))}" for t, f in chain[:4]]
    )
    return {
        "fingerprint": hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()[:16],
        "identity": hashlib.sha256(identity_material.encode("utf-8", "replace")).hexdigest()[:16],
        "exception_type": type(exc).__name__,
        "exception_message": str(exc or "")[:300],
        "module_line": deepest or root_frame,
        "root_cause": f"{root_type}: {root_frame}",
        "chain": [{"type": t, "frames": f[:6]} for t, f in chain],
    }


def fingerprint_from_traceback(text: str) -> str:
    """Normalised fingerprint of a traceback *text* (log lines), same spirit as boot_fingerprint.

    Lets the retro collapse 1,372 logged crash blocks into one identity without a live process.
    Interpreter/stdlib frames and numeric noise (durations, PIDs, timestamps) are stripped so only
    the application frames decide the identity — and the frame LINE numbers are dropped, because
    the fleet patches boot modules mid-loop (the 17 h loop logged the same RuntimeError at
    run.py:4978 and run.py:4979, which a line-keyed fingerprint would read as two different bugs).
    """
    frames = []
    for match in re.finditer(r'File "([^"]+)", line (\d+), in (\w+)', text or ""):
        filename, line, func = match.group(1), match.group(2), match.group(3)
        if not any(marker in filename for marker in _NOISE_MARKERS):
            frames.append(f"{filename} in {func}")
    exc_lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip() and not ln.strip().startswith(("File", "Traceback", "During handling"))]
    exc_type = exc_lines[-1].split(":")[0] if exc_lines else "unknown"
    # Timestamps, PIDs, object addresses and durations differ on every respawn of the SAME crash:
    # they must not change the fingerprint, or a 1,372-row loop reads as 1,372 distinct failures.
    scrubbed = _TRACE_NOISE.sub(" ", " ".join(exc_lines))
    message = re.sub(r"\s+", " ", re.sub(r"\d+", "n", scrubbed)).strip().lower()[:200]
    material = f"{exc_type}|{message}|" + "|".join(frames[-6:])
    return hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()[:16]


def _suspect_patch_tasks(frames: List[str]) -> List[str]:
    """Patch task ids whose canonical snapshot touches a module in the traceback."""
    suspects: List[str] = []
    basenames = {Path(f.split(":")[0]).name for f in frames if f}
    if not basenames:
        return suspects
    raw = os.environ.get("HERMES_PATCH_DIR")
    if not raw:
        return suspects
    patch_root = Path(raw)
    if not patch_root.is_dir():
        return suspects
    try:
        for task_dir in sorted(patch_root.iterdir()):
            patched = task_dir / "patched"
            if not patched.is_dir():
                continue
            for snap in patched.iterdir():
                if snap.name in basenames:
                    suspects.append(task_dir.name)
                    break
    except OSError:
        pass
    return sorted(set(suspects))[:10]


def _config() -> Dict[str, Any]:
    """Read gateway.boot_circuit_breaker from config, with env escape hatches."""
    cfg: Dict[str, Any] = {}
    try:
        from hermes_cli.config import load_config

        gw = load_config().get("gateway")
        if isinstance(gw, dict) and isinstance(gw.get("boot_circuit_breaker"), dict):
            cfg = gw["boot_circuit_breaker"]
    except Exception:
        pass
    try:
        n = int(os.environ.get("HERMES_GATEWAY_BOOT_BREAKER_N", ""))
        cfg["max_identical_failures"] = n
    except (ValueError, TypeError):
        pass
    return cfg


def breaker_settings() -> Dict[str, Any]:
    cfg = _config()
    ladder = cfg.get("backoff_seconds")
    if not isinstance(ladder, (list, tuple)) or not ladder:
        ladder = list(DEFAULT_BACKOFF_LADDER)
    return {
        "max_identical_failures": int(cfg.get("max_identical_failures", DEFAULT_MAX_IDENTICAL)),
        "backoff_seconds": [float(x) for x in ladder],
        "cooldown_seconds": float(cfg.get("cooldown_seconds", DEFAULT_COOLDOWN_S)),
        "park_seconds": float(cfg.get("park_seconds", DEFAULT_PARK_S)),
        "enabled": bool(cfg.get("enabled", True)),
    }


def backoff_seconds(consecutive: int, ladder: List[float]) -> float:
    """5 s on the first retry, 30 s on the second, 120 s cap after that."""
    if consecutive <= 0:
        return 0.0
    idx = min(consecutive - 1, len(ladder) - 1)
    return ladder[idx]


def _append_history(state: dict, entry: dict) -> None:
    history = state.get("history")
    if not isinstance(history, list):
        history = []
    history.append(entry)
    state["history"] = history[-MAX_HISTORY:]


# ---------------------------------------------------------------- the gate (before boot)
def gate(*, now: Optional[float] = None) -> Dict[str, Any]:
    """Decide what this boot should do BEFORE the gateway starts.

    Returns ``{"action": "run"|"backoff"|"halt", "delay_s": float, "consecutive": int,
    "reason": str}``. ``halt`` means the breaker is tripped and the supervisor must not boot
    again -- ``run_gateway`` sleeps ``delay_s`` (bounded) and exits with code 79.
    """
    settings = breaker_settings()
    # max_identical_failures <= 0 is the documented OFF switch (config_defaults
    # comment + HERMES_GATEWAY_BOOT_BREAKER_N escape hatch). Without this guard a
    # "disabled" breaker trips on the first boot failure and halts instead.
    if not settings["enabled"] or settings["max_identical_failures"] <= 0:
        return {"action": "run", "delay_s": 0.0, "consecutive": 0, "reason": "breaker disabled"}
    now = now if now is not None else time.time()
    state = _read_json(state_path()) or {}
    consecutive = int(state.get("consecutive", 0))
    if consecutive <= 0:
        return {"action": "run", "delay_s": 0.0, "consecutive": 0, "reason": "clean boot history"}

    delay = backoff_seconds(consecutive, settings["backoff_seconds"])
    if consecutive < settings["max_identical_failures"]:
        return {"action": "backoff", "delay_s": delay, "consecutive": consecutive,
                "reason": f"{consecutive} identical boot failure(s) so far"}

    last = _epoch_of(state.get("last_failure_ts"))
    cooldown = settings["cooldown_seconds"]
    if cooldown > 0 and last is not None and (now - last) >= cooldown:
        return {"action": "run", "delay_s": delay, "consecutive": consecutive,
                "reason": "breaker tripped but cooldown expired -- probe boot"}
    return {"action": "halt", "delay_s": min(delay, settings["park_seconds"]),
            "consecutive": consecutive,
            "reason": f"boot circuit breaker tripped ({consecutive} identical failures)"}


def record_boot_failure(exc: BaseException, *, source: str = "gateway.run") -> Dict[str, Any]:
    """Fingerprint + count a boot exception. Returns the verdict including ``tripped``."""
    settings = breaker_settings()
    info = boot_fingerprint(exc)
    state = _read_json(state_path()) or {}
    # Compare the LINE-INSENSITIVE identity, not the raw fingerprint: a patch landing mid-loop
    # shifts line numbers, and a counter that resets on every line shift never trips.
    if state.get("identity") == info["identity"]:
        consecutive = int(state.get("consecutive", 0)) + 1
        first_ts = state.get("first_failure_ts") or _now_iso()
    else:
        consecutive = 1
        first_ts = _now_iso()
        state["identity_changed_from"] = state.get("identity")
    frames = [f for link in info["chain"] for f in link["frames"]]
    state.update({
        "fingerprint": info["fingerprint"],
        "identity": info["identity"],
        "consecutive": consecutive,
        "first_failure_ts": first_ts,
        "last_failure_ts": _now_iso(),
        "last_exception_type": info["exception_type"],
        "last_module_line": info["module_line"],
        "pid": os.getpid(),
        "source": source,
    })
    _append_history(state, {
        "ts": _now_iso(), "pid": os.getpid(), "consecutive": consecutive,
        "type": info["exception_type"], "module_line": info["module_line"],
        "fingerprint": info["fingerprint"],
    })
    tripped = (settings["max_identical_failures"] > 0
               and consecutive >= settings["max_identical_failures"])
    state["tripped"] = tripped
    _write_json_atomic(state_path(), state)
    verdict = {**info, "consecutive": consecutive, "tripped": tripped,
               "max_identical_failures": settings["max_identical_failures"],
               "backoff_next_s": backoff_seconds(consecutive + 1, settings["backoff_seconds"])}
    if tripped:
        write_boot_failure_artifact(verdict, state)
        file_incident(verdict)
    return verdict


def write_boot_failure_artifact(verdict: Dict[str, Any], state: Optional[dict] = None) -> Optional[Path]:
    """The artifact the whole fleet looks for: exception, module:line, patch task id, pid, ts."""
    frames = [f for link in verdict.get("chain", []) for f in link["frames"]]
    payload = {
        "schema": "hermes.boot_failure/1",
        "written_by": MARKER,
        "timestamp": _now_iso(),
        "pid": os.getpid(),
        "consecutive_identical_failures": verdict.get("consecutive"),
        "exception_type": verdict.get("exception_type"),
        "exception_message": verdict.get("exception_message"),
        "module_line": verdict.get("module_line"),
        "root_cause": verdict.get("root_cause"),
        "fingerprint": verdict.get("fingerprint"),
        "identity": verdict.get("identity"),
        "suspect_patch_task_ids": _suspect_patch_tasks(frames),
        "traceback_frames": frames[:12],
        "first_failure_ts": (state or {}).get("first_failure_ts"),
        "gateway_home": str(_home()),
    }
    path = artifact_path()
    if _write_json_atomic(path, payload):
        logger.error("boot_failure.json written at %s (fingerprint %s, %d identical failures)",
                     path, payload["fingerprint"], payload["consecutive_identical_failures"])
        return path
    return None


def file_incident(verdict: Dict[str, Any]) -> Optional[str]:
    """File ONE deduped row in the cron incident ledger (signature = fingerprint).

    ``cron_incidents`` lives in ``cron/executions.db``; the same fingerprint refreshing its
    ``last_seen_at`` is exactly what keeps 1,372 respawns from becoming 1,372 incident rows.
    """
    error = (f"gateway boot crash loop: {verdict['consecutive']} consecutive identical boot "
             f"failures ({verdict['exception_type']}) at {verdict['module_line']} "
             f"[fingerprint {verdict['fingerprint']}]")
    try:
        from cron.incidents import upsert_incident

        incident_id, is_new = upsert_incident(
            job_id="gateway-boot-crash",
            error=error,
            job_name="gateway boot crash loop",
            failure_type="config",
            output_file=str(artifact_path()),
        )
        logger.error("boot breaker: incident %s %s in the cron ledger: %s",
                     incident_id, "opened" if is_new else "refreshed", error)
        return incident_id
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("boot breaker: could not file the incident row: %s", exc)
        return None


def clear_boot_breaker(reason: str = "operator restart") -> Dict[str, Any]:
    """Reset the chain: a fixed patch or an explicit operator restart clears the trip."""
    state = _read_json(state_path()) or {}
    state.update({
        "consecutive": 0,
        "fingerprint": None,
        "tripped": False,
        "cleared_at": _now_iso(),
        "cleared_reason": reason,
    })
    _write_json_atomic(state_path(), state)
    logger.info("boot circuit breaker cleared (%s)", reason)
    return state


# ---------------------------------------------------------------- exit-diag aggregation
def record_exit_diag(record: Dict[str, Any], *, diag_path: Optional[Path] = None) -> None:
    """Append one exit-diag record, fold it into the per-day tally, rotate if the log is big.

    Used by ``hermes_cli.gateway._make_exit_diag`` and ``gateway.lifecycle_ledger``. The tally
    is written on EVERY record, so rotation never loses the aggregate the retro reads.
    """
    path = diag_path or Path(os.environ.get(
        "HERMES_GATEWAY_EXIT_DIAG", str(_home() / "logs" / "gateway-exit-diag.log")))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
    except Exception:
        return
    update_daily_tally(record, tally_path())
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
        if len(lines) > EXIT_DIAG_ROTATE_LINES:
            tail = lines[-EXIT_DIAG_KEEP_LINES:]
            tmp = path.with_suffix(path.suffix + ".rotate.tmp")
            tmp.write_text("".join(tail), encoding="utf-8")
            os.replace(tmp, path)
            logger.info("exit-diag log rotated (%d -> %d lines; per-day tally in %s)",
                        len(lines), len(tail), tally_path())
    except Exception:
        pass


def update_daily_tally(record: Dict[str, Any], path: Optional[Path] = None) -> bool:
    """Fold one exit record into ``logs/exit-diag-daily.json`` (rolling MAX_TALLY_DAYS days).

    The tally carries a ``_watermark``: the newest timestamp ever folded. ``backfill_exit_diag_tally``
    uses it so re-reading a log whose rows were already folded live (or folded before the log was
    rotated) never double-counts a crash.
    """
    path = path or tally_path()
    day = str(record.get("ts", ""))[:10]
    if not day:
        return False
    tally = _read_json(path) or {}
    entry = tally.get(day) or {
        "date": day, "exits": 0, "tags": {}, "exceptions": {}, "boot_failures": 0,
        "first_ts": record.get("ts"), "last_ts": record.get("ts"),
    }
    entry["exits"] = int(entry.get("exits", 0)) + 1
    entry["tags"] = dict(entry.get("tags") or {})
    tag = str(record.get("tag", "unknown"))
    entry["tags"][tag] = entry["tags"].get(tag, 0) + 1
    exc_type = record.get("exc_type")
    if exc_type:
        entry["exceptions"] = dict(entry.get("exceptions") or {})
        entry["exceptions"][str(exc_type)] = entry["exceptions"].get(str(exc_type), 0) + 1
        entry["boot_failures"] = int(entry.get("boot_failures", 0)) + 1
    entry["last_ts"] = record.get("ts") or entry.get("last_ts")
    entry["first_ts"] = entry.get("first_ts") or record.get("ts")
    days = sorted({d for d in tally if d != WATERMARK_KEY} | {day})[-MAX_TALLY_DAYS:]
    new_tally = {d: tally[d] for d in days if d in tally}
    new_tally[day] = entry
    watermark = max(str(tally.get(WATERMARK_KEY) or ""), str(record.get("ts") or ""))
    if watermark:
        new_tally[WATERMARK_KEY] = watermark
    return _write_json_atomic(path, new_tally)


def read_daily_tally() -> Dict[str, Any]:
    """Machine-readable per-day crash tally for the nightly retro."""
    tally = _read_json(tally_path()) or {}
    days = sorted((d for k, d in tally.items() if k != WATERMARK_KEY),
                  key=lambda d: d.get("date", ""))
    return {"path": str(tally_path()), "days": days,
            "watermark": tally.get(WATERMARK_KEY),
            "total_exits": sum(int(d.get("exits", 0)) for d in days),
            "total_boot_failures": sum(int(d.get("boot_failures", 0)) for d in days)}


def _backfill_marker(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".backfill.json")


def backfill_exit_diag_tally(diag_path: Optional[Path] = None, *,
                             tally: Optional[Path] = None,
                             rotate: bool = True) -> Dict[str, Any]:
    """Fold a PRE-EXISTING exit-diag log into the per-day tally, then trim the raw log.

    The 2026-11-24 crash loop wrote 1,372 rows before the tally existed. The nightly retro must be
    able to read "one day, 1,372 exits, one failure fingerprint" without grepping the raw log.
    Idempotent: a watermark of the newest timestamp already folded means re-running never
    double-counts, while rows appended since the last backfill are still folded.
    """
    path = diag_path or Path(os.environ.get(
        "HERMES_GATEWAY_EXIT_DIAG", str(_home() / "logs" / "gateway-exit-diag.log")))
    tally_path_ = tally or tally_path()
    report: Dict[str, Any] = {"path": str(path), "tally": str(tally_path_),
                              "rows_read": 0, "rows_folded": 0, "malformed": 0,
                              "skipped_already_folded": 0, "rotated_out": 0}
    if not path.is_file():
        report["error"] = "exit-diag log not found"
        return report
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        report["error"] = str(exc)
        return report

    marker = _read_json(_backfill_marker(path)) or {}
    existing_tally = _read_json(tally_path_) or {}
    # Two independent watermarks: the per-log backfill marker, and the newest timestamp the tally
    # has ever folded (live exit-diag writes update it). Rows at or before either have already
    # been counted, which is what stops a re-read of a rotated log from double-counting a crash.
    watermark = max(str(marker.get("through_ts") or ""), str(existing_tally.get(WATERMARK_KEY) or ""))
    fingerprints: Dict[str, int] = {}
    newest = watermark
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except Exception:
            report["malformed"] += 1
            continue
        report["rows_read"] += 1
        ts = str(record.get("ts") or "")
        if watermark and ts and ts <= watermark:
            report["skipped_already_folded"] += 1
            continue
        report["rows_folded"] += 1
        update_daily_tally(record, tally_path_)
        tb = record.get("traceback") or record.get("traceback_text")
        if tb:
            fingerprints[fingerprint_from_traceback(tb)] = \
                fingerprints.get(fingerprint_from_traceback(tb), 0) + 1
        if ts > newest:
            newest = ts

    report["failure_fingerprints"] = dict(sorted(fingerprints.items(),
                                                 key=lambda kv: -kv[1])[:5])
    if newest:
        _write_json_atomic(_backfill_marker(path), {
            "through_ts": newest, "rows_read": report["rows_read"],
            "rows_folded": report["rows_folded"], "updated": _now_iso(),
        })
    if rotate and len(lines) > EXIT_DIAG_KEEP_LINES:
        try:
            tail = lines[-EXIT_DIAG_KEEP_LINES:]
            tmp = path.with_suffix(path.suffix + ".rotate.tmp")
            tmp.write_text("\n".join(tail) + "\n", encoding="utf-8")
            os.replace(tmp, path)
            report["rotated_out"] = len(lines) - len(tail)
            logger.info("exit-diag backfill: raw log trimmed %d -> %d lines (tally holds the rest)",
                        len(lines), len(tail))
        except OSError as exc:
            report["rotate_error"] = str(exc)
    return report


# ---------------------------------------------------------------- patch integrity
def this_process_start(pid: Optional[int] = None) -> Optional[float]:
    """Epoch start time of THIS process -- the boot whose patches are being audited.

    Dormancy is per-process: a patch whose source is on disk but which landed AFTER this
    interpreter started is not in its code objects. ``gateway_process_start`` does not exist
    in patch_activation_audit (it has ``process_start_time(pid)``), so the helper must pass
    a pid -- the boot being audited is this one.
    """
    try:
        from gateway.patch_activation_audit import process_start_time

        start = process_start_time(pid if pid is not None else os.getpid())
        if start:
            return start
    except Exception:
        pass
    try:
        stat = Path("/proc/self/stat").read_text().split()
        btime = float(Path("/proc/stat").read_text().split("btime ")[1].split()[0])
        return btime + int(stat[21]) / (os.sysconf("SC_CLK_TCK") or 100)
    except Exception:
        return None


def boot_patch_integrity_check(*, file_incident: bool = True,
                               patch_root: Optional[Path] = None,
                               root: Optional[Path] = None,
                               process_start: Optional[float] = None) -> Dict[str, Any]:
    """Boot-time check: does the code THIS process imports match the canonical patched snapshot?

    Two divergence classes, both reported (and both filed as one deduped incident row):
      MISMATCH  -- ``$HERMES_PATCH_DIR/<task>/patched/<file>`` != the installed module, so the
                  running code is the un-patched baseline (an upgrade re-baseline reverted it).
      DORMANT   -- snapshot == installed file but this process booted before the patch landed,
                  so the bytecode already imported in memory predates it (needs a drain restart).
    """
    try:
        from gateway.patch_activation_audit import audit_patch_activation, dormant_patch_tasks
    except Exception as exc:
        return {"error": f"audit unavailable: {exc}", "mismatch": [], "dormant": []}
    rows = audit_patch_activation(patch_root, root)
    if not rows:
        return {"rows": 0, "mismatch": [], "dormant": [], "detail": [], "imported_checked": 0}

    if process_start is None:
        process_start = this_process_start()
    dormant = dormant_patch_tasks(rows, process_start)
    mismatch = sorted({r["task"] for r in rows if r["status"] == "mismatch"})

    # "the module actually imported": prove which divergent files are live in THIS process's
    # import table, so the warning is about code we are running, not a stray file on disk.
    imported = []
    for row in rows:
        installed = row.get("installed")
        if not installed:
            continue
        name = Path(installed).stem
        module = (sys.modules.get(name) or sys.modules.get(f"gateway.{name}")
                  or sys.modules.get(f"hermes_cli.{name}"))
        module_file = getattr(module, "__file__", None)
        if module is not None and module_file and Path(module_file).resolve() == Path(installed).resolve():
            imported.append(row["task"])
    imported = sorted(set(imported))

    if mismatch:
        logger.warning("patch integrity: %d patch task(s) diverge from the canonical snapshot "
                       "the gateway is running: %s (imported in this process: %s)",
                       len(mismatch), ", ".join(mismatch), ", ".join(imported) or "none")
    if dormant:
        logger.warning("patch integrity: %d patch task(s) DORMANT -- installed source is patched "
                       "but this process booted before it landed: %s", len(dormant), ", ".join(dormant))
    if file_incident and (mismatch or dormant):
        try:
            from cron.incidents import upsert_incident

            upsert_incident(
                job_id="gateway-patch-integrity",
                error=("gateway running code diverges from canonical patched snapshots: "
                       f"mismatch={','.join(mismatch) or 'none'} "
                       f"dormant={','.join(dormant) or 'none'}"),
                job_name="gateway patch integrity",
                failure_type="config",
                output_file=str(patch_root) if patch_root else None,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("patch integrity: incident filing failed: %s", exc)
    # Per-file detail so a triage pass can tell "snapshot is stale/superseded" (0 missing
    # lines) from "the running code lost patch needles" (>0 missing lines) without diffing
    # 35 snapshots by hand.
    detail = [{"task": r["task"], "file": r["file"], "status": r["status"],
               "missing_lines": r.get("missing_lines")}
              for r in rows if r["status"] != "match"]
    return {"rows": len(rows), "mismatch": mismatch, "dormant": dormant,
           "detail": detail, "imported": imported, "imported_checked": len(imported),
           "process_start": process_start}


# ---------------------------------------------------------------- CLI
class _CannedBootError(RuntimeError):
    """Stand-in for a broken boot path used by --simulate and the regression suite."""


def _simulate_boot_exception() -> BaseException:
    """Raise-and-catch so the exception carries a real traceback (like a genuine boot crash)."""
    def _broken_boot_step():
        raise _CannedBootError("canned boot failure: authority has no db")

    try:
        _broken_boot_step()
    except BaseException as exc:
        return exc
    raise AssertionError("simulate helper did not raise")


def main(argv: List[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if not argv or argv[0] in ("status", "--status"):
        state = _read_json(state_path()) or {}
        settings = breaker_settings()
        print(f"state file   : {state_path()}")
        print(f"artifact     : {artifact_path()}")
        print(f"consecutive  : {state.get('consecutive', 0)} / max {settings['max_identical_failures']}")
        print(f"tripped      : {state.get('tripped', False)}")
        print(f"fingerprint  : {state.get('fingerprint')}")
        print(f"module:line  : {state.get('last_module_line')}")
        print(f"last failure : {state.get('last_failure_ts')}")
        verdict = gate()
        print(f"next boot    : {verdict['action']} "
              f"(delay {verdict['delay_s']:.0f}s, {verdict['reason']})")
        return 0
    if argv[0] in ("clear", "--clear"):
        clear_boot_breaker(reason="manual clear via boot_circuit_breaker CLI")
        return 0
    if argv[0] in ("tally", "--tally"):
        print(json.dumps(read_daily_tally(), indent=2))
        return 0
    if argv[0] in ("backfill", "--backfill"):
        diag = Path(argv[1]) if len(argv) > 1 else None
        print(json.dumps(backfill_exit_diag_tally(diag), indent=2))
        return 0
    if argv[0] in ("integrity", "--integrity"):
        print(json.dumps(boot_patch_integrity_check(file_incident=False), indent=2))
        return 0
    if argv[0] in ("simulate", "--simulate"):
        # Behavioural proof: drive the gate/record pair the way run_gateway does, with a canned
        # boot exception, and report when the loop stops. No live gateway involved.
        clear_boot_breaker("simulate reset")
        attempts = 0
        max_attempts = 200
        total_sleep = 0.0
        now = time.time()
        while attempts < max_attempts:
            attempts += 1
            verdict = gate(now=now)
            if verdict["action"] == "halt":
                print(f"HALT after {attempts} attempts (consecutive={verdict['consecutive']}, "
                      f"total backoff sleep {total_sleep:.0f}s, exit 79)")
                return 0
            now += verdict["delay_s"]
            total_sleep += verdict["delay_s"]
            record_boot_failure(_simulate_boot_exception(), source="simulate")
        print(f"RUNAWAY: breaker did not halt within {max_attempts} attempts")
        return 1
    print("usage: boot_circuit_breaker.py [status|clear|tally|integrity|simulate]")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
