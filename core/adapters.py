"""Read-only CLI adapters and single-pass incremental JSONL reducers for Claude Code and Codex."""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .policy import READ_ONLY, ReadOnlyPolicy, assert_readonly_argv

CODEX_TOOL_ITEM_TYPES = {
    "command_execution",
    "mcp_tool_call",
    "file_change",
    "file_read",
    "web_search",
    "apply_patch",
}


@dataclass(frozen=True)
class ReadOnlyRequest:
    """Strictly read-only execution request (no mode/sandbox/tool override fields)."""

    seat: str  # "claude" | "gpt"
    round_tag: str
    prompt_text: str
    cwd: Path
    run_dir: Path
    model: str | None = None
    effort: str | None = None
    fallback: str | None = None
    profile: str | None = None
    resume_id: str | None = None
    fork: bool = False
    startup_warn_s: int = 30
    hard_timeout_s: int = 900
    max_tool_calls: int = 40
    allow_wrapup: bool = False


@dataclass
class ClaudeReducer:
    """Single-pass streaming event reducer for Claude Code stream-json (and legacy json)."""

    session_id: str = ""
    result_text: str = ""
    saw_terminal: bool = False
    is_error: bool = False
    terminal_subtype: str = ""
    model_used: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    tool_calls: int = 0
    seen_tool_ids: set[str] = field(default_factory=set)
    saw_turn_activity: bool = False
    last_event_type: str = ""
    last_progress_mono: float = field(default_factory=time.monotonic)
    last_progress_at: str = ""
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def feed(self, ev: dict[str, Any], now_mono: float, now_iso_str: str) -> None:
        ev_type = str(ev.get("type") or "")
        subtype = str(ev.get("subtype") or "")
        self.last_event_type = f"{ev_type}/{subtype}" if subtype else ev_type

        if ev.get("session_id") and not self.session_id:
            self.session_id = str(ev["session_id"])

        if ev_type == "assistant":
            self.saw_turn_activity = True
            self.last_progress_mono = now_mono
            self.last_progress_at = now_iso_str
            msg = ev.get("message") or {}
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                for block in msg["content"]:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        tool_id = block.get("id")
                        if isinstance(tool_id, str) and tool_id:
                            if tool_id in self.seen_tool_ids:
                                continue
                            self.seen_tool_ids.add(tool_id)
                        self.tool_calls += 1
        elif ev_type in ("user", "stream_event"):
            self.saw_turn_activity = True
            if ev_type == "user":
                self.last_progress_mono = now_mono
                self.last_progress_at = now_iso_str
        elif ev_type == "result" or ("result" in ev and "is_error" in ev):
            self.saw_terminal = True
            self.saw_turn_activity = True
            self.last_progress_mono = now_mono
            self.last_progress_at = now_iso_str
            if ev.get("session_id"):
                self.session_id = str(ev["session_id"])
            self.result_text = str(ev.get("result") or "")
            self.terminal_subtype = subtype
            self.is_error = bool(ev.get("is_error")) or (subtype not in ("", "success"))
            if self.is_error:
                self.errors.append(f"claude result error (subtype={subtype or 'unknown'})")
            model_usage = ev.get("modelUsage")
            if isinstance(model_usage, dict) and model_usage:
                self.model_used = ",".join(model_usage.keys())
            if "total_cost_usd" in ev:
                self.usage["total_cost_usd"] = ev["total_cost_usd"]
            if isinstance(ev.get("usage"), dict):
                self.usage["usage"] = ev["usage"]


@dataclass
class CodexReducer:
    """Single-pass streaming event reducer for Codex exec --json JSONL."""

    session_id: str = ""
    saw_turn_started: bool = False
    saw_turn_completed: bool = False
    turn_failed: bool = False
    last_agent_message: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    tool_calls: int = 0
    seen_tool_ids: set[str] = field(default_factory=set)
    saw_turn_activity: bool = False
    last_event_type: str = ""
    last_progress_mono: float = field(default_factory=time.monotonic)
    last_progress_at: str = ""
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def feed(self, ev: dict[str, Any], now_mono: float, now_iso_str: str) -> None:
        ev_type = str(ev.get("type") or "")
        self.last_event_type = ev_type

        if ev_type == "thread.started" and ev.get("thread_id") and not self.session_id:
            self.session_id = str(ev["thread_id"])
        elif ev_type == "turn.started":
            self.saw_turn_started = True
            self.saw_turn_activity = True
        elif ev_type == "item.started":
            self.saw_turn_activity = True
            item = ev.get("item") or {}
            if isinstance(item, dict) and item.get("type") in CODEX_TOOL_ITEM_TYPES:
                self.tool_calls += 1
        elif ev_type == "item.completed":
            self.saw_turn_activity = True
            self.last_progress_mono = now_mono
            self.last_progress_at = now_iso_str
            item = ev.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "agent_message":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    self.last_agent_message = txt.strip()
        elif ev_type == "turn.completed":
            self.saw_turn_completed = True
            self.saw_turn_activity = True
            self.last_progress_mono = now_mono
            self.last_progress_at = now_iso_str
            if isinstance(ev.get("usage"), dict):
                self.usage["usage"] = ev["usage"]
        elif ev_type == "turn.failed":
            self.turn_failed = True
            msg = (
                ev.get("message")
                or (ev.get("error") or {}).get("message")
                or "turn.failed"
            )
            self.errors.append(str(msg))
        elif ev_type == "error":
            # Transient reconnects (e.g. "Reconnecting... 1/5") emit type=="error" before turn.completed.
            # Record as warning; final verdict relies on saw_turn_completed and turn_failed.
            msg = (
                ev.get("message")
                or (ev.get("error") or {}).get("message")
                or "stream error"
            )
            self.warnings.append(str(msg))


def idle_thresholds_for(seat: str, effort: str | None) -> tuple[int, int]:
    """Return (quiet_warn_s, stall_warn_s) soft alert thresholds by seat and effort."""
    eff = (effort or "high").lower()
    if seat == "claude":
        return (90, 180) if eff in ("low", "medium", "high") else (150, 300)
    if eff in ("xhigh", "max"):
        return (420, 720)
    if eff == "high":
        return (240, 480)
    return (150, 300)


def build_claude_argv(req: ReadOnlyRequest, policy: ReadOnlyPolicy = READ_ONLY) -> list[str]:
    cmd = [
        "claude",
        "-p",
        "--tools",
        policy.claude_tools,
        "--strict-mcp-config",
        "--setting-sources",
        policy.claude_setting_sources,
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
    ]
    if req.resume_id:
        cmd.extend(["--resume", req.resume_id])
        if req.fork:
            cmd.append("--fork-session")
    if req.model:
        cmd.extend(["--model", req.model])
    if req.effort:
        cmd.extend(["--effort", req.effort])
    if req.fallback:
        filtered = [m.strip() for m in req.fallback.split(",") if m.strip() and m.strip() != (req.model or "").strip()]
        if filtered:
            cmd.extend(["--fallback-model", ",".join(filtered)])
    assert_readonly_argv("claude", cmd, policy)
    return cmd


def build_codex_argv(
    req: ReadOnlyRequest,
    partial_md: Path,
    policy: ReadOnlyPolicy = READ_ONLY,
) -> list[str]:
    cmd = [
        "codex",
        "exec",
        "--sandbox",
        policy.codex_sandbox,
        "--skip-git-repo-check",
        "-c",
        policy.codex_mcp_override,
        "-c",
        policy.codex_approval_override,
    ]
    if req.profile:
        cmd.extend(["--profile", req.profile])

    if req.resume_id:
        subcmd = "fork" if req.fork else "resume"
        cmd.extend([subcmd, "--json", "-o", str(partial_md)])
        if req.model:
            cmd.extend(["-m", req.model])
        if req.effort:
            cmd.extend(["-c", f'model_reasoning_effort="{req.effort}"'])
        cmd.extend([req.resume_id, "-"])
    else:
        if req.model:
            cmd.extend(["-m", req.model])
        if req.effort:
            cmd.extend(["-c", f'model_reasoning_effort="{req.effort}"'])
        cmd.extend(["--json", "-o", str(partial_md), "-"])

    assert_readonly_argv("gpt", cmd, policy)
    return cmd


def cli_binary_for(seat: str) -> str:
    return "claude" if seat == "claude" else "codex"


def is_cli_installed(seat: str) -> bool:
    return shutil.which(cli_binary_for(seat)) is not None
