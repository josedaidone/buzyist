"""
Parked tasks (parked.json): a task put aside while it waits on something
out of your hands (an LLM working, a review, a reply), so another can be
started meanwhile and this one picked back up later (App.park, park_task,
start_task(parked_id=...)).

An entry is `{id, task, activity, work_ms, rounds, first_ms, note,
parked_ms, remind_ms, reminded}`: `task` as a session holds it, `rounds`
the pomodoros left, `first_ms` the time left in the pomodoro that was
interrupted when there is enough of it to go on with (RESUME_MIN_MS), else
0 (a fresh one), `remind_ms` when to say "check back" next (0: never; after
the first reminder, `reminded`, every REMIND_AGAIN_MS until it's picked up
or dropped). In Todoist the task carries PARKED_LABEL while it's parked.

`agent` is the Claude Code session it waits on (agents.py; "" none) and
`agent_name` what it was called when parked; `ready` is "" while that
session works, else what it said (agents.READY: "done", "needs"), which
makes the reminder due at once and swaps PARKED_LABEL for READY_LABEL.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from busylib.features import TimerState

MAX_PARKED = 20  # the oldest go past this
NOTE_MAX = 200
# What's left of an interrupted pomodoro is carried over when it's at least
# this long (the bar refuses shorter phases on some firmware); else the
# resumed session starts on a fresh one.
RESUME_MIN_MS = 5 * 60000
DAY = 1440  # "Tomorrow": the task moved to tomorrow in Todoist, and no reminder here
REMIND_CHOICES = (0, 15, 30, 60, 120, DAY)  # minutes; mirrored in ui/main.js (a test checks)
REMIND_AGAIN_MS = 5 * 60000  # after the first reminder, again this often
PARKED_LABEL = "waiting"  # the Todoist label a parked task carries
READY_LABEL = "ready"  # instead, once the Claude Code session it waits on is done or needs you
AGENT_NAME_MAX = 200
READY_STATES = ("needs", "done")  # agents.READY (parked.py comes first, so a copy; a test checks)
TASK_KEYS = ("id", "content", "project", "color", "priority", "url", "parent_id", "parent")


def clean_note(note) -> str:
    return " ".join(str(note or "").split())[:NOTE_MAX]


def clean_remind(minutes) -> int:
    """The reminder's minutes, one of REMIND_CHOICES (anything else: none)."""
    try:
        value = int(minutes or 0)
    except (TypeError, ValueError):
        return 0
    return value if value in REMIND_CHOICES else 0


def left_to_do(session: dict, state: TimerState | None) -> tuple[int, int]:
    """
    `(rounds, first_ms)` a resumed session runs: the session's pomodoros not
    done yet, and the time left in the one running when that is worth going
    on with (0: start that one afresh). A break or a pause counts as the
    state shows; a session with no reading of the timer starts what's left.
    """
    total = int(session.get("rounds") or 0) or 1
    done = int(session.get("done") or 0)
    left = max(1, total - done)
    if state is None or state.mode != "interval" or state.is_finished or state.phase != "work":
        return left, 0
    time_left = int(state.time_left_ms or 0)
    if time_left >= RESUME_MIN_MS:
        return left, time_left
    return max(1, left - 1), 0  # the little that was left of it counted as focus already


def park_entry(
    task: dict,
    activity: dict | None,
    work_ms: int,
    rounds: int,
    first_ms: int,
    note: str,
    remind_minutes: int,
    now: int,
    agent: str = "",
    agent_name: str = "",
) -> dict:
    remind = clean_remind(remind_minutes)
    return {
        "id": uuid.uuid4().hex[:12],
        "task": {k: task[k] for k in TASK_KEYS if task.get(k) is not None},
        "activity": activity or None,
        "work_ms": int(work_ms),
        "rounds": max(1, int(rounds)),
        "first_ms": max(0, int(first_ms)),
        "note": clean_note(note),
        "parked_ms": now,
        "remind_ms": now + remind * 60000 if remind and remind != DAY else 0,
        "reminded": False,
        "agent": str(agent or "")[:100],
        "agent_name": clean_note(agent_name)[:AGENT_NAME_MAX] if agent else "",
        "ready": "",
    }


def same_task(a: dict, b: dict) -> bool:
    """Two entries (or an entry and a session) on the same task: its id, or for one with none its name and activity."""
    ta, tb = a.get("task") or {}, b.get("task") or {}
    if ta.get("id") or tb.get("id"):
        return ta.get("id") == tb.get("id")
    ida = (a.get("activity") or {}).get("id", "")
    idb = (b.get("activity") or {}).get("id", "")
    return ta.get("content") == tb.get("content") and ida == idb


def add(entries: list[dict], entry: dict) -> list[dict]:
    """The list with `entry` first, in place of one on the same task, at most MAX_PARKED."""
    return [entry, *(e for e in entries if not same_task(e, entry))][:MAX_PARKED]


def due(entries: list[dict], now: int) -> list[dict]:
    """The entries whose (next) reminder's time has come."""
    return [e for e in entries if e["remind_ms"] and now >= e["remind_ms"]]


def task_ids(entries: list[dict]) -> set[str]:
    """The Todoist tasks on the list (free sessions have none)."""
    return {e["task"]["id"] for e in entries if e["task"].get("id")}


def clean_parked(value) -> list[dict]:
    """parked.json as read from disk: the entries that make sense, the rest dropped."""
    out = []
    for e in value if isinstance(value, list) else []:
        try:
            task = e["task"]
            if not isinstance(task, dict) or not isinstance(task.get("content"), str):
                continue
            activity = e.get("activity")
            out.append(
                {
                    "id": str(e["id"]),
                    "task": {k: task[k] for k in TASK_KEYS if task.get(k) is not None},
                    "activity": activity if isinstance(activity, dict) and activity.get("id") else None,
                    "work_ms": max(60000, int(e["work_ms"])),
                    "rounds": max(1, int(e["rounds"])),
                    "first_ms": max(0, int(e.get("first_ms") or 0)),
                    "note": clean_note(e.get("note")),
                    "parked_ms": int(e["parked_ms"]),
                    "remind_ms": max(0, int(e.get("remind_ms") or 0)),
                    "reminded": bool(e.get("reminded")),
                    "agent": str(e.get("agent") or "")[:100],
                    "agent_name": clean_note(e.get("agent_name"))[:AGENT_NAME_MAX],
                    "ready": e.get("ready") if e.get("ready") in READY_STATES else "",
                }
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return out[:MAX_PARKED]
