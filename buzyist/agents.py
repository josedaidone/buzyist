"""
Claude Code sessions a parked task can wait on (app_parked.py).

Claude Code's hooks (in ~/.claude/settings.json, put there by
install_hooks) POST each event's JSON to FocusServer's /agent:
UserPromptSubmit (it starts working), Notification (it needs you: a
permission, or it's waiting for an answer), Stop (its turn is over) and
SessionEnd. `Agents` keeps what it heard, in memory only: one entry per
`session_id`, `{id, name, cwd, prompt, state, seen_ms, changed_ms}`,
`name` the folder it runs in, `prompt` the last thing asked of it,
`state` one of STATES. A parked entry linked to a session (its `agent`)
is reminded when that session stops working (App.note_agent).

The hook is curl.exe (in Windows since 10 1803), which reads the event on
stdin and needs no shell syntax, so it runs the same under Git Bash, cmd
or PowerShell (`"@-"` is quoted because a bare @ splats in PowerShell).
Windows retries a refused loopback connection for 2 s, so it gives up
connecting after 0.2 s: a closed buZyist delays a prompt by less than half
a second. The route answers 204 with no body, because what a
UserPromptSubmit hook prints is added to the prompt.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import PurePath, PureWindowsPath

from buzyist import paths
from buzyist.constants import FOCUS_PORT
from buzyist.i18n import app_error
from buzyist.storage import read_json, write_json

WORKING, NEEDS, DONE, ENDED = "working", "needs", "done", "ended"
STATES = (WORKING, NEEDS, DONE, ENDED)
READY = (NEEDS, DONE)  # what a parked task waiting on it is reminded of
EVENTS = {
    "UserPromptSubmit": WORKING,
    "Notification": NEEDS,
    "Stop": DONE,
    "SessionEnd": ENDED,
}
KEEP_MS = 12 * 3600 * 1000  # a session not heard from for this long is forgotten
MAX_AGENTS = 20
PROMPT_MAX = 120
NAME_MAX = 60
HOOK_TIMEOUT_S = 5  # Claude Code's limit on our hook; curl gives up after 2 s itself, 0.2 s when buZyist is closed
HOOK_MARK = "/agent"  # how our hooks are told apart from the user's own (with the port, in hook_url)


def hook_url(port: int = FOCUS_PORT) -> str:
    return f"http://127.0.0.1:{port}{HOOK_MARK}"


def hook_command(port: int = FOCUS_PORT) -> str:
    return (
        'curl.exe -s --connect-timeout 0.2 -m 2 -X POST -H "X-Buzyist: 1" -H "Content-Type: application/json" '
        f'--data-binary "@-" {hook_url(port)}'
    )


def _clip(text, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def folder_name(cwd: str) -> str:
    """The folder a session runs in, as people know it (a worktree's: the project it belongs to)."""
    if not cwd:
        return ""
    parts = PureWindowsPath(cwd).parts if "\\" in cwd else PurePath(cwd).parts
    parts = [p for p in parts if p not in ("/", "\\")]
    for marker in (".claude", ".worktrees"):  # <project>\.claude\worktrees\<name>
        if marker in parts:
            i = parts.index(marker)
            if i > 0:
                return _clip(parts[i - 1], NAME_MAX)
    return _clip(parts[-1] if parts else cwd, NAME_MAX)


def _idle(data: dict) -> bool:
    """A Notification that only says Claude Code waits for the next prompt (not a permission or a question)."""
    if data.get("notification_type") == "idle_prompt":
        return True
    return "waiting for your input" in str(data.get("message") or "").lower()


def parse_event(data) -> tuple[str, str, dict] | None:
    """
    `(session_id, state, fields)` from a hook's JSON, or None when it isn't one
    we follow. `fields` holds what the event tells about the session (`cwd`,
    `prompt`).
    """
    if not isinstance(data, dict):
        return None
    sid = data.get("session_id")
    state = EVENTS.get(data.get("hook_event_name"))
    if not isinstance(sid, str) or not sid or len(sid) > 100 or state is None:
        return None
    if state == NEEDS and _idle(data):
        state = DONE  # "waiting for your input" a while after its turn ended: still just done

    fields = {}
    if isinstance(data.get("cwd"), str):
        fields["cwd"] = data["cwd"][:500]
    if state == WORKING and isinstance(data.get("prompt"), str) and data["prompt"].strip():
        fields["prompt"] = _clip(data["prompt"], PROMPT_MAX)
    return sid, state, fields


class Agents:
    """The sessions heard from lately. Not thread-safe: App holds App.lock around it."""

    def __init__(self):
        self.sessions: dict[str, dict] = {}

    def note(self, sid: str, state: str, fields: dict, now: int) -> tuple[dict, bool]:
        """Record an event; `(session, changed)`, `changed` when its state is new."""
        self.forget_old(now)
        s = self.sessions.get(sid)
        if s is None:
            s = self.sessions[sid] = {
                "id": sid,
                "name": "",
                "cwd": "",
                "prompt": "",
                "state": "",
                "seen_ms": now,
                "changed_ms": now,
            }
        if fields.get("cwd"):
            s["cwd"] = fields["cwd"]
            s["name"] = folder_name(fields["cwd"])
        if fields.get("prompt"):
            s["prompt"] = fields["prompt"]
        changed = s["state"] != state
        s["state"], s["seen_ms"] = state, now
        if changed:
            s["changed_ms"] = now
        if len(self.sessions) > MAX_AGENTS:
            oldest = sorted(self.sessions.values(), key=lambda x: x["seen_ms"])
            for gone in oldest[: len(self.sessions) - MAX_AGENTS]:
                self.sessions.pop(gone["id"], None)
        return s, changed

    def forget_old(self, now: int) -> None:
        for sid in [k for k, s in self.sessions.items() if now - s["seen_ms"] > KEEP_MS]:
            del self.sessions[sid]

    def get(self, sid: str) -> dict | None:
        return self.sessions.get(sid)

    def view(self, now: int) -> list[dict]:
        """The sessions for the page, latest change first (ended ones left out)."""
        self.forget_old(now)
        live = [dict(s) for s in self.sessions.values() if s["state"] != ENDED]
        return sorted(live, key=lambda s: s["changed_ms"], reverse=True)


# ------------------------------------------------------------- the hooks ---


def _ours(group) -> bool:
    """A hooks group of settings.json made by install_hooks (any port)."""
    hooks = group.get("hooks") if isinstance(group, dict) else None
    return isinstance(hooks, list) and any(
        isinstance(h, dict)
        and "127.0.0.1:" in str(h.get("command", ""))
        and HOOK_MARK in str(h.get("command", ""))
        and "X-Buzyist" in str(h.get("command", ""))
        for h in hooks
    )


def _read_settings() -> dict:
    path = paths.CLAUDE_SETTINGS
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError) as err:
        raise app_error("errors.agents.settings_unreadable", path=str(path), error=str(err)) from err
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise app_error("errors.agents.settings_unreadable", path=str(path), error="not an object")
    return data


def hooks_installed(port: int = FOCUS_PORT) -> bool:
    """Every event we follow has our hook, with this port."""
    try:
        hooks = read_json(paths.CLAUDE_SETTINGS, {}).get("hooks") or {}
    except AttributeError:
        return False
    if not isinstance(hooks, dict):
        return False
    command = hook_command(port)
    return all(
        any(
            isinstance(g, dict)
            and any(isinstance(h, dict) and h.get("command") == command for h in g.get("hooks") or [])
            for g in hooks.get(event) or []
        )
        for event in EVENTS
    )


def install_hooks(port: int = FOCUS_PORT) -> str:
    """
    Put our hooks in ~/.claude/settings.json, keeping everything else in it
    (an older copy of ours is replaced). The file as it was is kept next to
    it as settings.json.buzyist-bak. Returns the file's path. A file that
    isn't JSON is left alone (AppError).
    """
    path = paths.CLAUDE_SETTINGS
    data = _read_settings()
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".buzyist-bak"))
    hooks = data.setdefault("hooks", {})
    for event in EVENTS:
        groups = [g for g in hooks.get(event) or [] if not _ours(g)]
        group = {"hooks": [{"type": "command", "command": hook_command(port), "timeout": HOOK_TIMEOUT_S}]}
        if event == "Notification":
            group = {"matcher": "", **group}
        hooks[event] = [*groups, group]
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, data)
    return os.fspath(path)


def remove_hooks() -> bool:
    """Take our hooks out of ~/.claude/settings.json; True when there were any."""
    path = paths.CLAUDE_SETTINGS
    data = _read_settings()
    hooks = data.get("hooks") or {}
    found = False
    for event in list(hooks):
        groups = hooks[event] if isinstance(hooks[event], list) else []
        kept = [g for g in groups if not _ours(g)]
        if len(kept) != len(groups):
            found = True
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
    if found:
        if not hooks:
            data.pop("hooks", None)
        write_json(path, data)
    return found
