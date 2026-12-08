"""
App's parked tasks (parked.py): putting the running session (park) or a
task of the list (park_task) aside while it waits on something out of your
hands, the "check back" reminders (remind_parked, from the engine) and
dropping one. Picking one back up is start_task(parked_id=...). In Todoist
a parked task gets PARKED_LABEL and a comment with what it waits on, and
loses the label when it leaves the list (resumed, dropped); parked for a
day (DAY), it is also moved to tomorrow.

A parked task can wait on a Claude Code session (agents.py): note_agent
hears its hooks through FocusServer's /agent, and when that session is done
or needs you the reminder is due at once and the task's PARKED_LABEL becomes
READY_LABEL (back again when it works on). Nothing starts on its own.
"""

from __future__ import annotations

import logging
import threading

from busylib.features import timer_state

from buzyist import agents as A
from buzyist import parked as P
from buzyist import paths
from buzyist.bar import BarUnreachable
from buzyist.constants import APP, AppError, now_ms
from buzyist.i18n import app_error, english, t
from buzyist.integrations import COMMENTS, LABELS
from buzyist.storage import write_json

log = logging.getLogger(APP)
# What the reminder says once the Claude Code session a task waits on is done, or needs you.
READY_TEXTS = {
    A.DONE: ("notify.parked.done_title", "notify.parked.done_text"),
    A.NEEDS: ("notify.parked.needs_title", "notify.parked.needs_text"),
}


class ParkedMixin:
    def park(self, note: str = "", remind_minutes: int = 0, agent: str = "") -> dict:
        """
        Put the running session aside: its timer stops, it is logged as
        "parked" with the focus it had (finish, no summary) and goes on the
        parked list with the pomodoros it had left (parked.left_to_do).
        A call can't be parked.
        """
        with self.bar.lock:  # no reading of the bar between the stop and our bookkeeping
            with self.lock:
                session = self.session
                if not session:
                    raise app_error("errors.parked.nothing")
                if session.get("call"):
                    raise app_error("errors.parked.call")
            self._note_focus()  # the focus up to now, not to the last poll
            with self.lock:
                snap = self.snap
                fresh = snap is not None and snap.snapshot_timestamp_ms >= session["stamp"]
                rounds, first = P.left_to_do(session, timer_state(snap) if fresh else None)
                entry = P.park_entry(
                    session["task"],
                    session.get("activity"),
                    session["work_ms"],
                    rounds,
                    first,
                    note,
                    remind_minutes,
                    now_ms(),
                    *self._agent_link(agent),
                )
            try:
                self._on_bar(self.bar.stop)
            except BarUnreachable:
                log.warning("parked the session without the bar, which is out of reach")
            with self.lock:
                if self.session is session:
                    self.session = None
                    paths.SESSION_PATH.unlink(missing_ok=True)
                self.recovering = False
                self._save_parked(P.add(self.parked, entry))
        postpone = P.clean_remind(remind_minutes) == P.DAY
        threading.Thread(target=self._finish_parked, args=(session, entry, postpone), daemon=True).start()
        self.wake.set()
        try:
            snap = self.bar.snapshot()
            with self.lock:
                self.snap, self.bar_ok, self.bar_fails = snap, True, 0
        except AppError:
            pass
        self.notify_focus()
        return {"parked": dict(entry)}

    def park_task(self, task_id: str, note: str = "", remind_minutes: int = 0, agent: str = "") -> dict:
        """
        Put a task of the list on the parked list without running it (it is
        waiting already): the pomodoros a session on it would run. The task
        of the running session is parked with park.
        """
        with self.lock:
            session = self.session
            if session and not session.get("call") and session["task"]["id"] == task_id:
                running = True
            else:
                running, task = False, self.tasks.get(task_id)
        if running:
            return self.park(note, remind_minutes, agent)
        if task is None:
            raise app_error("errors.session.task_gone")
        _, work_min, cycles = self._plan(task)
        with self.lock:
            link = self._agent_link(agent)
        entry = P.park_entry(task, None, work_min * 60000, cycles, 0, note, remind_minutes, now_ms(), *link)
        with self.lock:
            self._save_parked(P.add(self.parked, entry))
        postpone = P.clean_remind(remind_minutes) == P.DAY
        threading.Thread(target=self._tell_todoist_parked, args=(entry, postpone), daemon=True).start()
        return {"parked": dict(entry)}

    def drop_parked(self, parked_id: str) -> dict:
        """Take one off the parked list, without starting it."""
        with self.lock:
            self._save_parked([e for e in self.parked if e["id"] != parked_id])
        return {}

    def remind_parked(self) -> None:
        """
        The engine's pass: say "check back" for each parked task whose reminder
        is due, then again every REMIND_AGAIN_MS until it's picked up or dropped.
        """
        with self.lock:
            now = now_ms()
            due = P.due(self.parked, now)
            if not due:
                return
            for e in due:
                e["reminded"] = True
                e["remind_ms"] = now + P.REMIND_AGAIN_MS
            self._save_parked(self.parked)
            due = [dict(e) for e in due]
        for e in due:
            content = e["task"]["content"]
            if e["ready"]:  # the Claude Code session it waits on: "done" or "needs"
                title, text = READY_TEXTS[e["ready"]]
                self.notify(t(title), t(text, task=content))
                continue
            if e["note"]:
                text = t("notify.parked.text_note", task=content, note=e["note"])
            else:
                text = t("notify.parked.text", task=content)
            self.notify(t("notify.parked.title"), text)

    def parked_view(self) -> list[dict]:
        """
        The parked list for the page (state()), newest first; `due` once its
        reminder's time has come, `agent_state` what the Claude Code session it
        waits on is doing (agents.STATES, "unknown" when not heard from since
        buZyist started, "" with none). Under App.lock.
        """
        now = now_ms()
        out = []
        for e in self.parked:
            heard = self.agents.get(e["agent"]) if e["agent"] else None
            agent_state = (heard["state"] if heard else "unknown") if e["agent"] else ""
            due = e["reminded"] or (bool(e["remind_ms"]) and now >= e["remind_ms"])
            out.append(dict(e, due=due, agent_state=agent_state))
        return out

    def agents_view(self) -> list[dict]:
        """The Claude Code sessions heard from lately, for the Park dialog (state()). Under App.lock."""
        return [{k: s[k] for k in ("id", "name", "prompt", "state", "changed_ms")} for s in self.agents.view(now_ms())]

    def note_agent(self, data) -> None:
        """
        A Claude Code hook's event (FocusServer /agent). When the session's
        state changes, the parked tasks waiting on it follow: done or needs
        you makes their reminder due now (remind_parked tells which) and labels
        them READY_LABEL; working again clears that, and the time reminder
        with it (the next "done" says when to look).
        """
        event = A.parse_event(data)
        if event is None:
            return
        sid, state, fields = event
        relabel = []
        with self.lock:
            now = now_ms()
            _, changed = self.agents.note(sid, state, fields, now)
            linked = [e for e in self.parked if e["agent"] == sid] if changed else []
            for e in linked:
                if state in A.READY:
                    if not e["ready"]:
                        relabel.append((e["task"].get("id"), True))
                    e["ready"], e["remind_ms"], e["reminded"] = state, now, False
                elif state == A.WORKING and e["ready"]:
                    relabel.append((e["task"].get("id"), False))
                    e["ready"], e["remind_ms"], e["reminded"] = "", 0, False
            if linked:
                self._save_parked(self.parked)
        relabel = [(task_id, ready) for task_id, ready in relabel if task_id]
        if relabel and self.can(LABELS):
            threading.Thread(target=self._label_ready, args=(relabel,), daemon=True).start()
        if linked and state in A.READY:
            self.wake.set()  # the engine's next pass says so

    def install_agent_hooks(self) -> dict:
        """Settings for Claude Code's hooks (agents.install_hooks), with the port this PC listens on."""
        port = self.site_server.port if self.site_server and self.site_server.port else A.FOCUS_PORT
        path = A.install_hooks(port)
        log.info("Claude Code hooks put in %s", path)
        return {"path": path}

    def agent_hooks(self) -> dict:
        port = self.site_server.port if self.site_server and self.site_server.port else A.FOCUS_PORT
        return {"installed": A.hooks_installed(port)}

    def _agent_link(self, agent: str) -> tuple[str, str]:
        """`(agent, agent_name)` for a parked entry: the session's id and how the Park dialog showed it. Under App.lock."""
        agent = str(agent or "")[:100]
        if not agent:
            return "", ""
        heard = self.agents.get(agent)
        if heard is None:
            return agent, ""
        name = heard["name"] or ""
        return agent, f"{name}: {heard['prompt']}" if name and heard["prompt"] else name or heard["prompt"]

    def _label_ready(self, changes: list[tuple[str, bool]]) -> None:
        """READY_LABEL instead of PARKED_LABEL (or back) on tasks whose Claude Code session moved. On a thread."""
        for task_id, ready in changes:
            try:
                self.todoist.set_label(task_id, P.READY_LABEL, ready)
                self.todoist.set_label(task_id, P.PARKED_LABEL, not ready)
            except AppError as err:
                log.warning("couldn't relabel a parked task its agent moved: %s", english(err))

    def _unpark(self, session: dict, unlabel: bool = True) -> None:
        """
        Take what's on the same task as `session` (or a {"task": {"id"}}) off the parked list.
        `unlabel` False leaves PARKED_LABEL on the task (completed: no need). Under App.lock.
        """
        kept = [e for e in self.parked if not P.same_task(e, session)]
        if len(kept) != len(self.parked):
            self._save_parked(kept, unlabel)

    def _save_parked(self, entries: list[dict], unlabel: bool = True) -> None:
        """Under App.lock. Tasks no longer on the list lose PARKED_LABEL in Todoist (on a thread)."""
        gone = P.task_ids(self.parked) - P.task_ids(entries)
        self.parked = entries
        write_json(paths.PARKED_PATH, entries)
        if gone and unlabel and self.can(LABELS):
            threading.Thread(target=self._unlabel_parked, args=(sorted(gone),), daemon=True).start()

    def _finish_parked(self, session: dict, entry: dict, postpone: bool = False) -> None:
        """The parked session's end (its pomodoros' comment, history), then the label and the reason in Todoist."""
        self.finish(session, "parked")
        self._tell_todoist_parked(entry, postpone)

    def _tell_todoist_parked(self, entry: dict, postpone: bool = False) -> None:
        """
        PARKED_LABEL on the task, a comment with what it waits on when there is
        one, and with `postpone` (parked for a day) its due date moved to
        tomorrow, after which the main window reloads its list. On a thread.
        """
        task = entry["task"]
        if not task.get("id"):
            return  # a free session
        problems = []
        if postpone and self.todoist_on:
            try:
                moved = self.todoist.postpone(task["id"])
            except AppError as err:
                log.warning("couldn't move the parked task to tomorrow: %s", english(err))
                problems.append(t("errors.parked.postpone_failed", error=err))
            else:
                if moved == "recurring":
                    problems.append(t("errors.parked.recurring"))
                elif moved == "moved" and self.main:
                    self._js(self.main, "window.loadTasks && loadTasks(true)")
        if self.can(LABELS):
            try:
                self.todoist.set_label(task["id"], P.PARKED_LABEL, True)
            except AppError as err:
                log.warning("couldn't label the parked task: %s", english(err))
                problems.append(t("notify.label_failed.text", label=P.PARKED_LABEL, error=err))
        if entry["note"] and self.can(COMMENTS):
            try:
                self.todoist.comment(task["id"], t("todoist.parked", note=entry["note"]))
            except AppError as err:
                log.warning("couldn't comment on the parked task: %s", english(err))
                problems.append(t("errors.parked.comment_failed", error=err))
        if problems:
            self.notify(task["content"], " ".join(problems))

    def _unlabel_parked(self, task_ids: list[str]) -> None:
        """Take PARKED_LABEL (and READY_LABEL) off tasks that left the parked list. On a thread."""
        for task_id in task_ids:
            try:
                self.todoist.set_label(task_id, P.PARKED_LABEL, False)
                self.todoist.set_label(task_id, P.READY_LABEL, False)
            except AppError as err:
                log.warning("couldn't take the label off a task no longer parked: %s", english(err))
