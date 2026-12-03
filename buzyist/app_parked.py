"""
App's parked tasks (parked.py): putting the running session (park) or a
task of the list (park_task) aside while it waits on something out of your
hands, the "check back" reminders (remind_parked, from the engine) and
dropping one. Picking one back up is start_task(parked_id=...).
"""

from __future__ import annotations

import logging
import threading

from busylib.features import timer_state

from buzyist import parked as P
from buzyist import paths
from buzyist.bar import BarUnreachable
from buzyist.constants import APP, AppError, now_ms
from buzyist.i18n import app_error, t
from buzyist.storage import write_json

log = logging.getLogger(APP)


class ParkedMixin:
    def park(self, note: str = "", remind_minutes: int = 0) -> dict:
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
        threading.Thread(target=self.finish, args=(session, "parked"), daemon=True).start()
        self.wake.set()
        try:
            snap = self.bar.snapshot()
            with self.lock:
                self.snap, self.bar_ok, self.bar_fails = snap, True, 0
        except AppError:
            pass
        self.notify_focus()
        return {"parked": dict(entry)}

    def park_task(self, task_id: str, note: str = "", remind_minutes: int = 0) -> dict:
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
            return self.park(note, remind_minutes)
        if task is None:
            raise app_error("errors.session.task_gone")
        _, work_min, cycles = self._plan(task)
        entry = P.park_entry(task, None, work_min * 60000, cycles, 0, note, remind_minutes, now_ms())
        with self.lock:
            self._save_parked(P.add(self.parked, entry))
        return {"parked": dict(entry)}

    def drop_parked(self, parked_id: str) -> dict:
        """Take one off the parked list, without starting it."""
        with self.lock:
            self._save_parked([e for e in self.parked if e["id"] != parked_id])
        return {}

    def remind_parked(self) -> None:
        """The engine's pass: say "check back" for each parked task whose reminder is due, once."""
        with self.lock:
            due = P.due(self.parked, now_ms())
            if not due:
                return
            for e in due:
                e["reminded"] = True
            self._save_parked(self.parked)
            due = [dict(e) for e in due]
        for e in due:
            content = e["task"]["content"]
            if e["note"]:
                text = t("notify.parked.text_note", task=content, note=e["note"])
            else:
                text = t("notify.parked.text", task=content)
            self.notify(t("notify.parked.title"), text)

    def parked_view(self) -> list[dict]:
        """The parked list for the page (state()), newest first; `due` once its reminder's time has come."""
        now = now_ms()
        return [dict(e, due=bool(e["remind_ms"]) and now >= e["remind_ms"]) for e in self.parked]

    def _unpark(self, session: dict) -> None:
        """Take what's on the same task as `session` (or a {"task": {"id"}}) off the parked list. Under App.lock."""
        kept = [e for e in self.parked if not P.same_task(e, session)]
        if len(kept) != len(self.parked):
            self._save_parked(kept)

    def _save_parked(self, entries: list[dict]) -> None:
        """Under App.lock."""
        self.parked = entries
        write_json(paths.PARKED_PATH, entries)
