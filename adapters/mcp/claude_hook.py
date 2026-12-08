#!/usr/bin/env python3
"""Claude Code hook shim for rlm-agent.

Hooks run in their own process, so they cannot talk to the MCP server's kernel.
The MCP server therefore writes a state summary (~/.rlm/state/<project>/summary.json)
after every cell; this shim reads it and:

  SessionStart → adds the kernel variable list as context (additionalContext)
  PreCompact   → prints instructions for the compaction summary (stdout is used verbatim)
  PostToolUse  → the watch guard: an oversized tool output goes to the context
                 lake and comes back to the model as a short digest carrying the
                 key (updatedToolOutput replaces the output before the model sees it)
  SessionEnd   → nothing

Wire it in ~/.claude/settings.json:

  {
    "hooks": {
      "SessionStart": [{"hooks": [{"type": "command",
        "command": "python3 ~/.claude/rlm/claude_hook.py"}]}],
      "PreCompact":    [{"hooks": [{"type": "command",
        "command": "python3 ~/.claude/rlm/claude_hook.py"}]}],
      "PostToolUse":   [{"hooks": [{"type": "command",
        "command": "python3 ~/.claude/rlm/claude_hook.py"}]}]
    }
  }
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from rlm_client import ContextLake  # installed layout: rlm_client.py next to this file
except ImportError:  # repo layout: adapters/mcp/claude_hook.py + kernel/rlm_client.py
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "kernel"))
    from rlm_client import ContextLake  # type: ignore[no-redef]

MAX_CONTEXT = 9_000  # Claude Code caps hook context at 10,000 characters

# ─── Watch guard (auto context folding) ──────────────────────────────────────
# Same contract as the Hermes and PI guards: above the threshold the whole
# output is stored in the lake and the model receives a digest with its key.
# Folding goes by CHARACTERS, never by lines — minified JSON and API responses
# are one line, and a line-based clip is a silent no-op there.
GUARD_THRESHOLD_CHARS = int(os.environ.get("RLM_GUARD_THRESHOLD_CHARS", "200000"))
GUARD_HEAD_CHARS = int(os.environ.get("RLM_GUARD_HEAD_CHARS", "2800"))
GUARD_TAIL_CHARS = int(os.environ.get("RLM_TAIL_CHARS", "600"))
GUARD_MAX_CHARS = 3_900  # the digest must stay under 4.000 characters (CA-11)
GUARD_MARKER = "[WATCH GUARD]"


def _clip_head(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    newline = cut.rfind("\n")
    if newline > limit * 0.1:
        return cut[:newline] + "\n..."
    return cut


def _clip_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[-limit:]
    newline = cut.find("\n")
    if newline > limit * 0.1:
        return "...\n" + cut[newline + 1:]
    return cut


def guard_digest(key: str, content: str) -> str:
    """Head + tail + the lake key, clamped so the result is always under GUARD_MAX_CHARS."""
    marker = (
        f"\n\n{GUARD_MARKER} Full output ({len(content):,} chars) saved to the context lake. "
        f"Retrieve it with rlm_get('{key}') or search it with rlm_search/rlm_find."
    )
    # 11 = the "\n\n...\n\n" separator (7) plus the "\n..." a clipped head adds (4),
    # so the digest is under GUARD_MAX_CHARS whatever the content looks like.
    room = max(0, GUARD_MAX_CHARS - len(marker) - 11)
    head_limit = max(0, room - GUARD_TAIL_CHARS)
    body = _clip_head(content, head_limit)
    if len(content) > room:
        body += "\n\n...\n\n" + _clip_tail(content, GUARD_TAIL_CHARS)
    return body + marker


def response_text(response) -> str:
    """The text of a tool response, whatever shape Claude Code handed the hook."""
    if isinstance(response, str):
        return response
    if isinstance(response, list):
        return "\n".join(
            part.get("text", "") for part in response
            if isinstance(part, dict) and part.get("type") == "text"
        )
    if isinstance(response, dict):
        # Empty fields (a Bash `stderr`) are skipped: joining them would add a
        # separator the output never had, and the lake would store a character
        # more than the tool produced.
        return "\n".join(value for value in response.values() if isinstance(value, str) and value)
    return "" if response is None else str(response)


def fold_response(response, digest: str):
    """Put `digest` where the output was, keeping the shape Claude Code validates.

    A rejected rewrite is dropped and the original output goes on unchanged, so
    the digest travels in the same shape the tool used: a string stays a string,
    content blocks stay blocks, and an object keeps its keys with the oversized
    text field replaced.
    """
    if isinstance(response, str):
        return digest
    if isinstance(response, list):
        out: list = []
        inserted = False
        for part in response:
            if isinstance(part, dict) and part.get("type") == "text":
                if not inserted:
                    out.append({"type": "text", "text": digest})
                    inserted = True
                continue  # the rest is inside the digest
            out.append(part)  # images and other blocks are not folded
        if not inserted:
            out.append({"type": "text", "text": digest})
        return out
    if isinstance(response, dict):
        big = [k for k, v in response.items()
               if isinstance(v, str) and len(v) >= GUARD_THRESHOLD_CHARS]
        if not big:  # nothing oversized on its own, but the response as a whole is
            strings = [(len(v), k) for k, v in response.items() if isinstance(v, str)]
            if strings:
                big = [max(strings)[1]]
        folded = dict(response)
        for i, key in enumerate(big):
            folded[key] = digest if i == 0 else ""  # the others are inside the digest
        return folded
    return digest


def guard(payload: dict) -> int:
    """Fold one oversized PostToolUse output. Returns 0 and stays silent when there is nothing to fold."""
    if os.environ.get("RLM_GUARD") == "0":
        return 0
    project = payload.get("cwd") or os.getcwd()
    response = payload.get("tool_response")
    text = response_text(response)
    if len(text) <= GUARD_THRESHOLD_CHARS:
        return 0
    tool = payload.get("tool_name") or "tool"
    key = f"auto/{int(time.time())}/{tool}"
    try:
        entry = ContextLake(project).store(
            key, text, ["auto", "watch-guard", tool], "watch_guard")
    except Exception as exc:  # a guard that cannot store must not block the tool
        sys.stderr.write(f"rlm watch guard: cannot store {key}: {exc}\n")
        return 0
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "updatedToolOutput": fold_response(response, guard_digest(key, entry.get("content", text))),
        }
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


def _state_dir(project: str) -> Path:
    home = os.environ.get("RLM_HOME")
    root = Path(home).expanduser() if home else Path.home() / ".rlm"
    import hashlib
    key = hashlib.sha256(str(Path(project).expanduser().resolve()).rstrip("/").encode()).hexdigest()[:16]
    return root / "state" / key


def _summary(project: str) -> dict:
    try:
        return json.loads((_state_dir(project) / "summary.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def _kernel_lines(summary: dict, limit: int = 25) -> list:
    names = summary.get("names") or []
    return [
        f"- {n.get('name')} ({n.get('type') or '?'}): {(n.get('repr') or '')[:120]}"
        for n in names[:limit]
    ]


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0

    event = payload.get("hook_event_name") or ""
    project = payload.get("cwd") or os.getcwd()
    if event == "PostToolUse":
        return guard(payload)
    summary = _summary(project)
    lines = _kernel_lines(summary)

    if event == "SessionStart":
        if not summary.get("names"):
            return 0
        body = (
            "RLM kernel state for this project (persistent Python kernel reachable through the "
            "`rlm` MCP server, tool `ipython`).\n"
            + "\n".join(lines)
            + f"\n{len(summary.get('names') or [])} variables, {summary.get('cells', 0)} cells so far. "
            f"If the kernel was restarted, call `rlm_restore`. Inspect with `rlm_inspect`."
        )
        out = {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": body[:MAX_CONTEXT],
            }
        }
        sys.stdout.write(json.dumps(out) + "\n")
        return 0

    if event == "PreCompact":
        if not summary.get("names"):
            return 0
        text = [
            "Preserve this RLM kernel state in the summary. The kernel is a persistent Python "
            "namespace behind the `rlm` MCP server; its variables are NOT part of this conversation "
            "but they still exist on disk.",
            *lines,
            f"Snapshot: {summary.get('snapshot')}",
            "After compaction, continue by calling `rlm_inspect` (and `rlm_restore` if the kernel was "
            "restarted) instead of re-reading files.",
        ]
        sys.stdout.write("\n".join(text)[:MAX_CONTEXT] + "\n")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
