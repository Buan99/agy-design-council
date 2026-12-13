"""Immutable read-only execution policy and mandatory argv exit assertion.

Phase 1-3 strictly expose READ_ONLY only; no mode switch or writable escape hatch exists here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class ReadOnlyPolicy:
    name: str = "read-only"
    claude_tools: str = "Read,Glob,Grep"
    claude_setting_sources: str = "user"
    codex_sandbox: str = "read-only"
    codex_mcp_override: str = "mcp_servers={}"
    codex_approval_override: str = 'approval_policy="never"'


READ_ONLY = ReadOnlyPolicy()

_FORBIDDEN_ANY = {
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox",
    "workspace-write",
    "danger-full-access",
}

_FORBIDDEN_PREFIXES = (
    "--dangerously-",
    "--allow-dangerously-",
    "--permission-mode=",
    "--sandbox=",
)


def assert_readonly_argv(seat: str, argv: Sequence[str], policy: ReadOnlyPolicy = READ_ONLY) -> None:
    """Single mandatory exit gate verifying CLI argv complies with READ_ONLY policy."""
    if not isinstance(policy, ReadOnlyPolicy) or policy.name != "read-only":
        raise ValueError(f"Unsupported policy: {policy!r}")

    argv_list = list(argv)
    for tok in argv_list:
        if tok in _FORBIDDEN_ANY or tok.startswith(_FORBIDDEN_PREFIXES):
            raise ValueError(f"Policy violation ({seat}): forbidden flag/value {tok!r} in argv")
        if "workspace-write" in tok or "danger-full-access" in tok:
            raise ValueError(f"Policy violation ({seat}): forbidden sandbox mode in {tok!r}")

    if seat == "claude":
        if "--permission-mode" in argv_list:
            raise ValueError("Policy violation (claude): --permission-mode is forbidden in headless read-only mode")
        if "--strict-mcp-config" not in argv_list:
            raise ValueError("Policy violation (claude): missing --strict-mcp-config")
        if "--tools" not in argv_list:
            raise ValueError("Policy violation (claude): missing explicit --tools whitelist")
        tools_idx = argv_list.index("--tools")
        if tools_idx + 1 >= len(argv_list):
            raise ValueError("Policy violation (claude): --tools missing value")
        allowed = {t.strip() for t in policy.claude_tools.split(",") if t.strip()}
        declared = {t.strip() for t in argv_list[tools_idx + 1].split(",") if t.strip()}
        disallowed = declared - allowed
        if disallowed:
            raise ValueError(
                f"Policy violation (claude): tools outside read-only whitelist {sorted(allowed)}: {sorted(disallowed)}"
            )
        if "--setting-sources" not in argv_list:
            raise ValueError("Policy violation (claude): missing --setting-sources user")
        ss_idx = argv_list.index("--setting-sources")
        if ss_idx + 1 >= len(argv_list) or argv_list[ss_idx + 1] != policy.claude_setting_sources:
            raise ValueError("Policy violation (claude): --setting-sources must be 'user'")

    elif seat == "gpt":
        if "--sandbox" not in argv_list:
            raise ValueError("Policy violation (gpt): missing --sandbox read-only")
        sb_idx = argv_list.index("--sandbox")
        if sb_idx + 1 >= len(argv_list) or argv_list[sb_idx + 1] != policy.codex_sandbox:
            raise ValueError("Policy violation (gpt): --sandbox must be 'read-only'")
        if policy.codex_mcp_override not in argv_list:
            raise ValueError("Policy violation (gpt): missing mcp_servers={} isolation")
        if policy.codex_approval_override not in argv_list:
            raise ValueError("Policy violation (gpt): missing approval_policy=\"never\"")
    else:
        raise ValueError(f"Unknown seat: {seat!r}")
