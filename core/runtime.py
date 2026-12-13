"""Zero-PIPE monitored subprocess runner, signal/shutdown management, and single-pass execution."""

from __future__ import annotations

import concurrent.futures
import json
import os
import secrets
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .adapters import (
    ClaudeReducer,
    CodexReducer,
    ReadOnlyRequest,
    build_claude_argv,
    build_codex_argv,
    idle_thresholds_for,
    is_cli_installed,
)
from .policy import READ_ONLY, assert_readonly_argv

POLL_INTERVAL_S = float(os.environ.get("DESIGN_COUNCIL_POLL_S", "2.0"))
WRAPUP_TIMEOUT_S = 120
WRAPUP_MAX_TOOL_CALLS = 2

BUDGET_PRESETS: dict[str, dict[str, int]] = {
    "quick": {"startup_warn": 30, "hard_timeout": 300},
    "standard": {"startup_warn": 30, "hard_timeout": 900},
    "deep": {"startup_warn": 45, "hard_timeout": 1800},
}

WRAPUP_PROMPT = (
    "[预算上限收敛指令] 上一轮探索已达到时间或工具调用上限并被终止。"
    "请立即停止一切文件读取与命令执行，直接基于你已掌握的上下文，简洁、完整地按原定格式输出你的最终结论。"
)

_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: set[subprocess.Popen[bytes]] = set()
SHUTDOWN_EVENT = threading.Event()
_SHUTDOWN_SIGNAL: int = 0


def get_shutdown_signal() -> int:
    return _SHUTDOWN_SIGNAL


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def atomic_write_json(path: Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp_path, mode)
    except OSError:
        pass
    tmp_path.replace(path)


def read_tail_error(err_path: Path, max_chars: int = 400) -> str:
    if not err_path.exists():
        return ""
    text = err_path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return ""
    return ("..." + text[-max_chars:]) if len(text) > max_chars else text


def resolve_budget(budget_name: str, hard_timeout_override: int | None) -> tuple[int, int]:
    preset = BUDGET_PRESETS.get(budget_name, BUDGET_PRESETS["standard"])
    startup_warn = preset["startup_warn"]
    hard_timeout = hard_timeout_override if hard_timeout_override is not None else preset["hard_timeout"]
    return startup_warn, hard_timeout


def terminate_proc_group(proc: subprocess.Popen[bytes]) -> bool:
    """Terminate entire process group (SIGTERM -> wait -> SIGKILL). Return True if exited."""
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return True
    except OSError:
        pgid = proc.pid

    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass

    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass

    # Always follow up with SIGKILL on the process group so non-leader children cannot linger
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass

    if proc.poll() is None:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    return proc.poll() is not None


def install_signal_handlers() -> None:
    """Signal-safe handler: never acquire locks or block in proc.wait() inside signal context.

    First SIGTERM/SIGINT sets SHUTDOWN_EVENT so monitoring loops wake immediately and clean up
    child process groups in normal thread context. A second signal forces immediate SystemExit.
    """

    def _handle(signum: int, _frame: Any) -> None:
        global _SHUTDOWN_SIGNAL
        already_stopping = SHUTDOWN_EVENT.is_set()
        _SHUTDOWN_SIGNAL = signum
        SHUTDOWN_EVENT.set()
        if already_stopping:
            raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)


def _feed_json_line(line: str, reducer: ClaudeReducer | CodexReducer, now_m: float, now_t: str) -> None:
    stripped = line.strip()
    if not stripped:
        return
    if stripped.startswith("[") and isinstance(reducer, ClaudeReducer):
        try:
            arr = json.loads(stripped)
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, dict):
                        reducer.feed(item, now_m, now_t)
        except json.JSONDecodeError:
            pass
        return
    if not stripped.startswith("{"):
        return
    try:
        ev = json.loads(stripped)
    except json.JSONDecodeError:
        return
    if isinstance(ev, dict):
        reducer.feed(ev, now_m, now_t)


def run_monitored_cli(
    *,
    seat: str,
    round_tag: str,
    cmd: list[str],
    prompt_text: str,
    cwd: Path,
    run_dir: Path,
    stdout_path: Path,
    stderr_path: Path,
    progress_path: Path,
    startup_warn_s: int,
    quiet_warn_s: int,
    stall_warn_s: int,
    hard_timeout_s: int,
    max_tool_calls: int,
    reducer: ClaudeReducer | CodexReducer,
) -> dict[str, Any]:
    """Run CLI with full file redirection (zero PIPE) and single-pass file-tailing reducer."""
    assert_readonly_argv(seat, cmd, READ_ONLY)

    if SHUTDOWN_EVENT.is_set():
        return {
            "exit_code": None,
            "stop_reason": "shutdown",
            "duration_s": 0.0,
            "proc_exited": True,
        }

    stdin_path = run_dir / f".{seat}_{round_tag}.{os.getpid()}.{secrets.token_hex(3)}.stdin.txt"
    stdin_path.write_text(prompt_text, encoding="utf-8")

    start_mono = time.monotonic()
    started_at = now_iso()
    reducer.last_progress_mono = start_mono
    reducer.last_progress_at = started_at

    tracker: dict[str, Any] = {
        "seat": seat,
        "round": round_tag,
        "pid": None,
        "phase": "starting",
        "started_at": started_at,
        "last_activity_mono": start_mono,
        "last_activity_at": started_at,
        "seen_any_output": False,
        "stop_reason": "",
    }

    stdout_offset = 0
    last_err_size = 0
    last_progress_write = 0.0
    stop_reason = ""
    returncode: int | None = None
    proc_exited = True

    def flush_progress(force: bool = False) -> None:
        nonlocal last_progress_write
        now_m = time.monotonic()
        if not force and (now_m - last_progress_write) < 3.0:
            return
        last_progress_write = now_m
        snapshot = {
            "seat": tracker["seat"],
            "round": tracker["round"],
            "pid": tracker["pid"],
            "phase": tracker["phase"],
            "started_at": tracker["started_at"],
            "updated_at": now_iso(),
            "elapsed_s": round(now_m - start_mono, 1),
            "idle_s": round(now_m - tracker["last_activity_mono"], 1),
            "progress_idle_s": round(now_m - reducer.last_progress_mono, 1),
            "last_activity_at": tracker["last_activity_at"],
            "last_progress_at": reducer.last_progress_at,
            "last_event_type": reducer.last_event_type,
            "tool_calls": reducer.tool_calls,
            "session_id": reducer.session_id,
            "stop_reason": tracker["stop_reason"],
            "hard_timeout_s": hard_timeout_s,
            "max_tool_calls": max_tool_calls,
        }
        try:
            atomic_write_json(progress_path, snapshot)
        except OSError:
            pass

    def consume_new_lines(final_drain: bool = False) -> None:
        nonlocal stdout_offset, last_err_size
        now_m = time.monotonic()
        now_t = now_iso()

        if stdout_path.exists():
            size = stdout_path.stat().st_size
            if size > stdout_offset:
                with stdout_path.open("rb") as f:
                    f.seek(stdout_offset)
                    chunk = f.read(size - stdout_offset)
                if final_drain:
                    complete_bytes = chunk
                    stdout_offset += len(complete_bytes)
                else:
                    nl_idx = chunk.rfind(b"\n")
                    if nl_idx != -1:
                        complete_bytes = chunk[: nl_idx + 1]
                        stdout_offset += len(complete_bytes)
                    else:
                        complete_bytes = b""
                        if not tracker["seen_any_output"] and size > 0:
                            tracker["seen_any_output"] = True
                            tracker["last_activity_mono"] = now_m
                            tracker["last_activity_at"] = now_t
                if complete_bytes:
                    tracker["seen_any_output"] = True
                    tracker["last_activity_mono"] = now_m
                    tracker["last_activity_at"] = now_t
                    for raw_line in complete_bytes.decode("utf-8", errors="replace").splitlines():
                        prev_sid = reducer.session_id
                        _feed_json_line(raw_line, reducer, now_m, now_t)
                        if reducer.session_id and reducer.session_id != prev_sid:
                            flush_progress(force=True)

        if stderr_path.exists():
            err_size = stderr_path.stat().st_size
            if err_size > last_err_size:
                last_err_size = err_size
                tracker["seen_any_output"] = True
                tracker["last_activity_mono"] = now_m
                tracker["last_activity_at"] = now_t

    proc: subprocess.Popen[bytes] | None = None
    try:
        with stdin_path.open("rb") as in_f, stdout_path.open("wb") as out_f, stderr_path.open("wb") as err_f:
            if SHUTDOWN_EVENT.is_set():
                return {"exit_code": None, "stop_reason": "shutdown", "duration_s": 0.0, "proc_exited": True}

            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                stdin=in_f,
                stdout=out_f,
                stderr=err_f,
                start_new_session=True,
            )
            # Register IMMEDIATELY before any other I/O so signals/exceptions always clean up proc
            with _ACTIVE_PROCS_LOCK:
                _ACTIVE_PROCS.add(proc)
            tracker["pid"] = proc.pid
            flush_progress(force=True)

            try:
                while True:
                    rc = proc.poll()
                    consume_new_lines(final_drain=False)
                    now_m = time.monotonic()
                    elapsed = now_m - start_mono
                    idle_s = now_m - tracker["last_activity_mono"]
                    prog_idle_s = now_m - reducer.last_progress_mono

                    if rc is not None:
                        returncode = rc
                        proc_exited = True
                        break

                    if SHUTDOWN_EVENT.is_set():
                        stop_reason = "shutdown"
                        tracker["stop_reason"] = stop_reason
                        tracker["phase"] = "interrupted"
                        flush_progress(force=True)
                        proc_exited = terminate_proc_group(proc)
                        returncode = proc.returncode
                        break

                    if hard_timeout_s > 0 and elapsed >= hard_timeout_s:
                        # Re-check poll right before terminating to avoid racing normal exit
                        rc_check = proc.poll()
                        if rc_check is not None:
                            returncode = rc_check
                            proc_exited = True
                            break
                        stop_reason = "hard_timeout"
                        tracker["stop_reason"] = stop_reason
                        tracker["phase"] = "timeout"
                        flush_progress(force=True)
                        proc_exited = terminate_proc_group(proc)
                        returncode = proc.returncode
                        break

                    if max_tool_calls > 0 and reducer.tool_calls >= max_tool_calls:
                        rc_check = proc.poll()
                        if rc_check is not None:
                            returncode = rc_check
                            proc_exited = True
                            break
                        stop_reason = "tool_loop_cap"
                        tracker["stop_reason"] = stop_reason
                        tracker["phase"] = "tool_loop_cap"
                        flush_progress(force=True)
                        proc_exited = terminate_proc_group(proc)
                        returncode = proc.returncode
                        break

                    # Soft alert phases (never auto-kill)
                    prev_phase = tracker["phase"]
                    if not tracker["seen_any_output"]:
                        tracker["phase"] = "startup_suspect" if elapsed >= startup_warn_s else "starting"
                    elif prog_idle_s >= stall_warn_s and idle_s >= quiet_warn_s:
                        tracker["phase"] = "stall_suspect"
                    elif idle_s >= quiet_warn_s:
                        tracker["phase"] = "quiet"
                    else:
                        tracker["phase"] = "running"

                    flush_progress(force=(tracker["phase"] != prev_phase))
                    SHUTDOWN_EVENT.wait(timeout=POLL_INTERVAL_S)
            except BaseException:
                if proc.poll() is None:
                    terminate_proc_group(proc)
                raise
            finally:
                with _ACTIVE_PROCS_LOCK:
                    _ACTIVE_PROCS.discard(proc)
    finally:
        stdin_path.unlink(missing_ok=True)

    # Final drain including any non-newline-terminated last line
    consume_new_lines(final_drain=True)
    duration = round(time.monotonic() - start_mono, 2)
    if not stop_reason:
        tracker["phase"] = "exited"
    flush_progress(force=True)

    return {
        "exit_code": returncode,
        "stop_reason": stop_reason,
        "duration_s": duration,
        "proc_exited": proc_exited,
    }


def _merge_usage(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "total_cost_usd" in a or "total_cost_usd" in b:
        out["total_cost_usd"] = round(float(a.get("total_cost_usd") or 0.0) + float(b.get("total_cost_usd") or 0.0), 6)
    if b.get("usage"):
        out["usage"] = b["usage"]
    elif a.get("usage"):
        out["usage"] = a["usage"]
    return out


def run_readonly(req: ReadOnlyRequest) -> dict[str, Any]:
    """Unified read-only execution entrypoint for both Claude and Codex."""
    prefix = "claude" if req.seat == "claude" else "gpt"
    raw_jsonl = req.run_dir / f"{prefix}_{req.round_tag}.jsonl"
    out_md = req.run_dir / f"{prefix}_{req.round_tag}.md"
    partial_md = req.run_dir / f"{prefix}_{req.round_tag}.partial.md"
    err_log = req.run_dir / f"{prefix}_{req.round_tag}.err"
    progress_path = req.run_dir / f"{prefix}_{req.round_tag}.progress.json"

    for stale in (out_md, partial_md):
        if stale.exists():
            stale.unlink()

    if not is_cli_installed(req.seat):
        bin_name = "claude" if req.seat == "claude" else "codex"
        err_log.write_text(f"{bin_name} CLI 未安装或不在 PATH 中\n", encoding="utf-8")
        return {
            "seat": req.seat,
            "status": "missing_cli",
            "terminal_verified": False,
            "exit_code": None,
            "duration_s": 0.0,
            "model": req.model or "",
            "session_id": "",
            "tool_calls": 0,
            "wrapped_up": False,
            "output_file": "",
            "raw_file": str(raw_jsonl),
            "error_file": str(err_log),
            "progress_file": str(progress_path),
            "warnings": [],
            "error_summary": f"{bin_name} CLI 未安装或不在 PATH 中",
            "usage": {},
            "attempts": [],
        }

    reducer: ClaudeReducer | CodexReducer
    if req.seat == "claude":
        cmd = build_claude_argv(req, READ_ONLY)
        reducer = ClaudeReducer()
    else:
        cmd = build_codex_argv(req, partial_md, READ_ONLY)
        reducer = CodexReducer()

    quiet_warn_s, stall_warn_s = idle_thresholds_for(req.seat, req.effort)
    mon = run_monitored_cli(
        seat=req.seat,
        round_tag=req.round_tag,
        cmd=cmd,
        prompt_text=req.prompt_text,
        cwd=req.cwd,
        run_dir=req.run_dir,
        stdout_path=raw_jsonl,
        stderr_path=err_log,
        progress_path=progress_path,
        startup_warn_s=req.startup_warn_s,
        quiet_warn_s=quiet_warn_s,
        stall_warn_s=stall_warn_s,
        hard_timeout_s=req.hard_timeout_s,
        max_tool_calls=req.max_tool_calls,
        reducer=reducer,
    )

    rc = mon["exit_code"]
    stop_reason = mon["stop_reason"]
    duration = mon["duration_s"]
    proc_exited = bool(mon["proc_exited"])

    # Determine captured session ID (for fork, must observe a newly emitted session ID)
    observed_sid = reducer.session_id
    captured_sid = observed_sid or (req.resume_id if (req.resume_id and not req.fork) else "")

    primary_attempt = {
        "kind": "primary",
        "exit_code": rc,
        "stop_reason": stop_reason,
        "duration_s": duration,
        "tool_calls": reducer.tool_calls,
        "raw_file": str(raw_jsonl),
        "error_file": str(err_log),
        "usage": reducer.usage,
    }
    attempts = [primary_attempt]

    # Opt-in graceful wrap-up: ONLY if explicitly enabled, not shutting down,
    # old process confirmed exited, AND this turn demonstrably started real activity.
    can_wrapup = (
        req.allow_wrapup
        and stop_reason in ("hard_timeout", "tool_loop_cap")
        and (not SHUTDOWN_EVENT.is_set())
        and proc_exited
        and bool(captured_sid)
        and reducer.saw_turn_activity
    )
    if can_wrapup:
        wrap_req = ReadOnlyRequest(
            seat=req.seat,
            round_tag=f"{req.round_tag}_wrapup",
            prompt_text=WRAPUP_PROMPT,
            cwd=req.cwd,
            run_dir=req.run_dir,
            model=req.model,
            effort=req.effort,
            fallback=req.fallback,
            profile=req.profile,
            resume_id=captured_sid,
            fork=False,
            startup_warn_s=30,
            hard_timeout_s=WRAPUP_TIMEOUT_S,
            max_tool_calls=WRAPUP_MAX_TOOL_CALLS,
            allow_wrapup=False,
        )
        wrap_res = run_readonly(wrap_req)
        attempts.append(
            {
                "kind": "wrapup",
                "status": wrap_res.get("status"),
                "exit_code": wrap_res.get("exit_code"),
                "duration_s": wrap_res.get("duration_s"),
                "tool_calls": wrap_res.get("tool_calls"),
                "raw_file": wrap_res.get("raw_file"),
                "error_file": wrap_res.get("error_file"),
                "error_summary": wrap_res.get("error_summary"),
                "usage": wrap_res.get("usage") or {},
            }
        )
        if wrap_res.get("status") == "ok" and wrap_res.get("output_file"):
            wrap_text = Path(wrap_res["output_file"]).read_text(encoding="utf-8")
            partial_md.write_text(wrap_text, encoding="utf-8")
            partial_md.replace(out_md)
            return {
                "seat": req.seat,
                "status": "ok",
                "terminal_verified": True,
                "exit_code": wrap_res.get("exit_code"),
                "duration_s": round(duration + float(wrap_res.get("duration_s") or 0.0), 2),
                "model": wrap_res.get("model") or req.model or "",
                "session_id": wrap_res.get("session_id") or captured_sid,
                "tool_calls": reducer.tool_calls + int(wrap_res.get("tool_calls") or 0),
                "wrapped_up": True,
                "original_stop_reason": stop_reason,
                "output_file": str(out_md),
                "raw_file": str(raw_jsonl),
                "error_file": str(err_log),
                "progress_file": str(progress_path),
                "warnings": list(reducer.warnings) + list(wrap_res.get("warnings") or []),
                "error_summary": "",
                "usage": _merge_usage(reducer.usage, wrap_res.get("usage") or {}),
                "attempts": attempts,
            }

    # Final strict terminal verification per seat
    out_text = ""
    terminal_verified = False
    model_used = req.model or ""
    err_parts: list[str] = []

    if isinstance(reducer, ClaudeReducer):
        out_text = reducer.result_text.strip()
        if reducer.model_used:
            model_used = reducer.model_used
        terminal_verified = reducer.saw_terminal and (not reducer.is_error)
        if not reducer.saw_terminal and not stop_reason:
            err_parts.append("No terminal result event in Claude stream")
        err_parts.extend(reducer.errors)
    else:
        if partial_md.exists():
            out_text = partial_md.read_text(encoding="utf-8", errors="replace").strip()
        if not out_text and reducer.last_agent_message and reducer.saw_turn_completed:
            out_text = reducer.last_agent_message
        if not model_used:
            model_used = f"profile:{req.profile}" if req.profile else "default"
        terminal_verified = reducer.saw_turn_completed and (not reducer.turn_failed)
        if not reducer.saw_turn_completed and not stop_reason:
            err_parts.append("Missing turn.completed terminal event in Codex JSONL")
        err_parts.extend(reducer.errors)

    verified_ok = (not stop_reason) and (rc == 0) and terminal_verified and bool(out_text)

    published_file = ""
    if verified_ok:
        partial_md.write_text(out_text + "\n", encoding="utf-8")
        partial_md.replace(out_md)
        published_file = str(out_md)
    elif out_text:
        partial_md.write_text(out_text + "\n", encoding="utf-8")

    if verified_ok:
        status = "ok"
    elif stop_reason == "shutdown":
        status = "interrupted"
    elif stop_reason in ("hard_timeout", "tool_loop_cap"):
        status = "timeout"
    else:
        status = "failed"

    err_summary = ""
    if status != "ok":
        tail = read_tail_error(err_log)
        parts: list[str] = []
        if stop_reason:
            parts.append(f"Stopped by {stop_reason} after {duration}s (tool_calls={reducer.tool_calls})")
        else:
            parts.append(f"exit={rc}")
        parts.extend(err_parts)
        if tail:
            parts.append(tail)
        if len(attempts) > 1 and attempts[-1].get("error_summary"):
            parts.append(f"wrapup: {attempts[-1]['error_summary']}")
        err_summary = " | ".join(p for p in parts if p) or f"Failed {req.seat} execution"

    return {
        "seat": req.seat,
        "status": status,
        "terminal_verified": terminal_verified,
        "exit_code": rc,
        "duration_s": duration,
        "model": model_used,
        "session_id": captured_sid,
        "tool_calls": reducer.tool_calls,
        "wrapped_up": False,
        "output_file": published_file,
        "raw_file": str(raw_jsonl),
        "error_file": str(err_log),
        "progress_file": str(progress_path),
        "warnings": list(reducer.warnings),
        "error_summary": err_summary,
        "usage": reducer.usage,
        "attempts": attempts,
    }


def execute_seats_as_completed(
    tasks: dict[str, Callable[[], dict[str, Any]]],
    on_seat_done: Callable[[str, dict[str, Any]], None],
) -> dict[str, dict[str, Any]]:
    """Run seat callables concurrently; isolate both task and commit exceptions per seat."""
    results: dict[str, dict[str, Any]] = {}
    if not tasks:
        return results
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(tasks))) as pool:
        future_to_seat = {pool.submit(fn): seat for seat, fn in tasks.items()}
        for fut in concurrent.futures.as_completed(future_to_seat):
            seat = future_to_seat[fut]
            try:
                res = fut.result()
            except Exception as exc:  # noqa: BLE001
                res = {
                    "seat": seat,
                    "status": "crashed",
                    "terminal_verified": False,
                    "exit_code": None,
                    "duration_s": 0.0,
                    "session_id": "",
                    "output_file": "",
                    "error_summary": f"Unhandled runner exception: {type(exc).__name__}: {exc}",
                }
            results[seat] = res
            try:
                on_seat_done(seat, res)
            except Exception as commit_exc:  # noqa: BLE001
                res["commit_error"] = f"{type(commit_exc).__name__}: {commit_exc}"
    return results
