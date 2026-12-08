"""Parked tasks (parked.py, app_parked.py): put a task aside while it waits on something, start another, pick it back up."""

from __future__ import annotations

import re
from datetime import UTC

import pytest
from busylib import types
from test_engine import BAR_CONFIG, device, engine, notes, start  # noqa: F401 - fixtures

from buzyist import parked as P
from buzyist import paths
from buzyist.constants import AppError
from buzyist.storage import read_json

MIN = 60000
CFG = {"work_minutes": 25, "rest_minutes": 5, "cycles": 3, "autostart": True}


def only_entry(app):
    (entry,) = app.parked
    return entry


def test_parking_stops_the_session_logs_its_focus_and_keeps_what_is_left(engine, deferred_threads, notes):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1", "Refactor the parser")
    app.step(minutes=10)
    result = app.park("Claude rewriting the lexer", 0)
    deferred_threads.run_pending()
    assert app.session is None and not paths.SESSION_PATH.exists()
    assert isinstance(app.bar.local.busy_snapshot().snapshot, types.BusySnapshotNotStarted)
    assert app.ended is None  # no summary: you're on to something else
    (logged,) = app.history
    assert (logged["reason"], logged["minutes"], logged["pomodoros"]) == ("parked", 10, 0)
    entry = only_entry(app)
    assert entry["id"] == result["parked"]["id"]
    assert entry["task"]["id"] == "t1" and entry["task"]["content"] == "Refactor the parser"
    assert (entry["rounds"], entry["first_ms"], entry["work_ms"]) == (3, 15 * MIN, 25 * MIN)
    assert entry["note"] == "Claude rewriting the lexer"
    assert read_json(paths.PARKED_PATH, None) == app.parked
    assert app.focus_stats()["totals"]["range"]["minutes"] == 10  # parked time counts as focus
    assert notes == []


def test_picking_it_back_up_goes_on_with_the_pomodoro_it_left(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1")
    app.step(minutes=10)
    app.park()
    deferred_threads.run_pending()
    result = app.start_task(parked_id=only_entry(app)["id"])
    deferred_threads.run_pending()
    assert result["resumed"] and result["first_minutes"] == 15 and result["rounds"] == 3
    assert app.parked == [] and read_json(paths.PARKED_PATH, None) == []
    view = app.timer_view()
    assert (view["phase"], view["left_ms"], view["total_ms"], view["rounds"]) == ("work", 15 * MIN, 15 * MIN, 3)
    app.step(minutes=15, seconds=1)
    view = app.timer_view()
    assert (view["phase"], view["total_ms"]) == ("rest", 5 * MIN)
    assert app.session["focus_ms"] == 15 * MIN
    app.step(minutes=5)
    assert app.timer_view()["total_ms"] == 25 * MIN  # the next ones are full length
    app.step(minutes=25 + 5 + 25)
    resumed = app.history[-1]
    assert (resumed["reason"], resumed["pomodoros"], resumed["minutes"]) == ("finished", 3, 65)


def test_a_pomodoro_nearly_over_counts_and_the_resume_starts_a_fresh_one(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1")
    app.step(minutes=22)
    app.park()
    assert (only_entry(app)["rounds"], only_entry(app)["first_ms"]) == (2, 0)
    app.start_task(parked_id=only_entry(app)["id"])
    view = app.timer_view()
    assert (view["left_ms"], view["rounds"]) == (25 * MIN, 2)
    assert "extra" not in app.session


def test_parking_on_a_break_keeps_the_pomodoros_not_done(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1")
    app.step(minutes=27)  # the first break
    app.park()
    deferred_threads.run_pending()
    assert (only_entry(app)["rounds"], only_entry(app)["first_ms"]) == (2, 0)
    assert app.history[-1]["pomodoros"] == 1


def test_parking_while_paused_keeps_the_time_left(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1")
    app.step(minutes=5)
    app.control("pause")
    app.step(minutes=30)
    app.park()
    assert only_entry(app)["first_ms"] == 20 * MIN


def test_the_last_pomodoro_nearly_over_still_leaves_one(engine, deferred_threads):  # noqa: F811
    app = engine({**CFG, "cycles": 1})
    start(app, deferred_threads, "t1")
    app.step(minutes=24)
    app.park()
    assert (only_entry(app)["rounds"], only_entry(app)["first_ms"]) == (1, 0)


def test_a_free_session_can_be_parked_and_resumed_on_its_activity(engine, deferred_threads):  # noqa: F811
    app = engine({**CFG, "use_todoist": False})
    activity = app.cfg["activities"][0]
    app.start_task(None, "Q4 budget", activity["id"])
    deferred_threads.run_pending()
    app.step(minutes=8)
    app.park()
    deferred_threads.run_pending()
    entry = only_entry(app)
    assert entry["task"]["id"] == "" and entry["activity"]["id"] == activity["id"]
    app.start_task(parked_id=entry["id"])
    assert app.session["activity"]["id"] == activity["id"]
    assert app.session["task"]["content"] == entry["task"]["content"]


def test_nothing_to_park_and_calls_cant_be(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    with pytest.raises(AppError):
        app.park()
    app.notify = lambda *args, **kwargs: None  # start_call's toast is quiet=True
    assert app.start_call([{"name": "Zoom", "key": "zoom.exe"}], 0)
    with pytest.raises(AppError):
        app.park()
    assert app.session and app.session.get("call") and app.parked == []


def test_a_parked_task_that_is_gone_cant_be_resumed(engine):  # noqa: F811
    app = engine(CFG)
    with pytest.raises(AppError):
        app.start_task(parked_id="nope")


def test_check_back_reminds_when_its_time_comes_then_every_5_minutes(engine, deferred_threads, notes):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1", "Refactor the parser")
    app.step(minutes=10)
    app.park("the review", 15)
    deferred_threads.run_pending()
    notes.clear()  # the comment's problems, if any, aren't the point here
    app.step(minutes=14)
    assert notes == [] and not app.parked_view()[0]["due"]
    app.step(minutes=1, seconds=1)
    reminder = ("Time to check back", "“Refactor the parser” may be ready to pick back up. Waiting on: the review")
    assert notes == [reminder]
    assert app.parked_view()[0]["due"] and only_entry(app)["reminded"]
    app.step(minutes=4)
    assert len(notes) == 1 and app.parked_view()[0]["due"]  # still due between two reminders
    app.step(minutes=1)
    assert notes == [reminder, reminder]
    app.step(minutes=5)
    assert len(notes) == 3
    app.start_task(parked_id=only_entry(app)["id"])
    deferred_threads.run_pending()
    app.step(minutes=10)
    assert len(notes) == 3  # picked up: no more


def test_a_reminder_choice_not_offered_means_none(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1")
    app.park("", 17)
    assert only_entry(app)["remind_ms"] == 0


def test_park_a_task_of_the_list_without_running_it(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    app.task_list(tasks=[app.todoist.add_task("t2", "Waiting on Ana", duration={"amount": 50, "unit": "minute"})])
    app.park_task("t2", "her review", 30)
    entry = only_entry(app)
    assert entry["task"]["content"] == "Waiting on Ana" and entry["first_ms"] == 0
    assert entry["note"] == "her review" and entry["remind_ms"] > 0
    assert app.session is None and app.history == []
    with pytest.raises(AppError):
        app.park_task("not-in-the-list")


def test_park_task_on_the_running_one_parks_the_session(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1")
    app.step(minutes=10)
    app.park_task("t1")
    deferred_threads.run_pending()
    assert app.session is None and only_entry(app)["first_ms"] == 15 * MIN


def test_starting_or_completing_a_parked_task_takes_it_off_the_list(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1")
    app.park()
    deferred_threads.run_pending()
    start(app, deferred_threads, "t1")  # started again from the list, not from Waiting on
    assert app.parked == []
    app.park()
    deferred_threads.run_pending()
    app.task_list(tasks=[app.todoist.add_task("t2", "Other")])
    app.park_task("t2")
    assert len(app.parked) == 2
    app.complete_task("t2")
    assert [e["task"]["id"] for e in app.parked] == ["t1"]


def test_parking_the_same_task_again_replaces_its_entry(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1")
    app.park("first")
    deferred_threads.run_pending()
    app.task_list(tasks=[app.todoist.add_task("t2", "Other")])
    app.park_task("t2")
    app.park_task("t1", "second")
    assert [(e["task"]["id"], e["note"]) for e in app.parked] == [("t1", "second"), ("t2", "")]


def test_the_list_survives_a_restart(engine, make_app, deferred_threads):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1")
    app.step(minutes=10)
    app.park("x", 60)
    deferred_threads.run_pending()
    again = make_app(CFG)
    assert again.parked == app.parked


def test_parking_on_the_bar_stops_it_and_the_resume_writes_the_shorter_phase(engine, deferred_threads, device):  # noqa: F811
    app = engine({**BAR_CONFIG, **CFG})
    start(app, deferred_threads, "t1")
    app.step(minutes=10)
    app.park()
    deferred_threads.run_pending()
    assert isinstance(device.snap.snapshot, types.BusySnapshotNotStarted)
    app.start_task(parked_id=only_entry(app)["id"])
    inner = device.snap.snapshot
    assert (inner.current_interval_time_total_ms, inner.current_interval_time_left_ms) == (15 * MIN, 15 * MIN)
    assert inner.interval_settings.interval_work_ms == 25 * MIN
    app.step()
    assert app.timer_view()["left_ms"] == 15 * MIN


def test_clean_parked_keeps_what_makes_sense():
    good = P.park_entry({"id": "t1", "content": "A", "extra": "x"}, None, 25 * MIN, 2, 0, "  a  note ", 15, 1000)
    assert good["task"] == {"id": "t1", "content": "A"} and good["note"] == "a note"
    assert good["remind_ms"] == 1000 + 15 * MIN
    junk = [None, {}, {"id": "x", "task": "nope"}, {**good, "rounds": "many"}, {**good, "task": {"content": 3}}]
    assert P.clean_parked([good, *junk]) == [good]
    assert P.clean_parked({"not": "a list"}) == []
    many = [dict(good, id=str(n)) for n in range(P.MAX_PARKED + 5)]
    assert len(P.clean_parked(many)) == P.MAX_PARKED


def test_the_page_offers_the_same_reminders():
    source = (paths.UI / "main.js").read_text(encoding="utf-8")
    found = re.search(r"const PARK_REMIND = \[([\d, ]+)\];", source).group(1)
    assert tuple(int(n) for n in found.split(",")) == P.REMIND_CHOICES


def test_the_reason_templates_have_texts_in_every_catalog():
    source = (paths.UI / "main.js").read_text(encoding="utf-8")
    keys = re.findall(r'"(\w+)"', re.search(r"const PARK_TEMPLATES = \[([^\]]*)\];", source).group(1))
    assert keys
    for catalog in paths.I18N_DIR.glob("*.json"):
        texts = read_json(catalog, {})["main"]["park"]["template"]
        assert sorted(texts) == sorted(keys), catalog.name


def test_the_dialog_opens_on_a_reminder_it_offers():
    source = (paths.UI / "main.js").read_text(encoding="utf-8")
    default = int(re.search(r"const PARK_REMIND_DEFAULT = (\d+);", source).group(1))
    assert default == 15 and default in P.REMIND_CHOICES


# ---------------------------------------------------------------- Todoist ---


def test_parking_labels_the_task_waiting_and_comments_the_reason(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1")
    app.step(minutes=10)
    app.park("LLM response", 15)
    deferred_threads.run_pending()
    assert P.PARKED_LABEL in app.todoist.labels["t1"]
    assert app.todoist.comments[-1] == ("t1", "⏳ Parked, waiting on: LLM response")
    # after the session's own comment (its focus), so the reason reads last
    assert app.todoist.comments[0][1].startswith("🍅")


def test_no_reason_no_comment_but_still_the_label(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    app.task_list(tasks=[app.todoist.add_task("t2", "Waiting on Ana")])
    app.park_task("t2", "", 0)
    deferred_threads.run_pending()
    assert app.todoist.labels["t2"] == [P.PARKED_LABEL]
    assert app.todoist.comments == []


def test_picking_it_up_or_dropping_it_takes_the_label_off(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    app.task_list(tasks=[app.todoist.add_task("t1", "One"), app.todoist.add_task("t2", "Two")])
    app.park_task("t1", "a reply")
    app.park_task("t2", "a build")
    deferred_threads.run_pending()
    app.start_task(parked_id=next(e["id"] for e in app.parked if e["task"]["id"] == "t1"))
    deferred_threads.run_pending()
    assert P.PARKED_LABEL not in app.todoist.labels["t1"]
    assert P.PARKED_LABEL in app.todoist.labels["t2"]
    app.drop_parked(only_entry(app)["id"])
    deferred_threads.run_pending()
    assert P.PARKED_LABEL not in app.todoist.labels["t2"]


def test_parking_again_keeps_the_label_and_completing_leaves_it(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    app.task_list(tasks=[app.todoist.add_task("t1", "One")])
    app.park_task("t1", "first")
    app.park_task("t1", "second")  # replaces the entry: the task stays parked
    deferred_threads.run_pending()
    assert ("set_label", ("t1", P.PARKED_LABEL, False)) not in app.todoist.calls
    app.complete_task("t1")
    deferred_threads.run_pending()
    assert app.parked == [] and ("set_label", ("t1", P.PARKED_LABEL, False)) not in app.todoist.calls


def test_nothing_goes_to_todoist_for_a_free_session_or_with_todoist_off(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, None, "Thinking")
    app.park("LLM response")
    deferred_threads.run_pending()
    assert "comment" not in app.todoist.names() and "set_label" not in app.todoist.names()
    app = engine({**CFG, "use_todoist": False})
    start(app, deferred_threads, None, "Thinking")
    app.park("LLM response")
    deferred_threads.run_pending()
    assert app.todoist.calls == []


def test_a_label_todoist_refuses_is_said_and_the_task_still_parked(engine, deferred_threads, notes):  # noqa: F811
    app = engine(CFG)
    app.task_list(tasks=[app.todoist.add_task("t2", "Waiting on Ana")])
    app.todoist.errors["set_label"] = AppError("offline")
    app.park_task("t2", "her review")
    deferred_threads.run_pending()
    assert only_entry(app)["task"]["id"] == "t2"
    assert app.todoist.comments == [("t2", "⏳ Parked, waiting on: her review")]
    assert notes == [("Waiting on Ana", "Couldn't add @waiting: offline")]


# ------------------------------------------------------------- for a day ---


def test_parking_for_tomorrow_moves_the_task_and_reminds_nothing(engine, deferred_threads, notes):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1")
    app.step(minutes=10)
    app.park("Ana's review", P.DAY)
    deferred_threads.run_pending()
    assert app.todoist.postponed == ["t1"]
    assert only_entry(app)["remind_ms"] == 0  # Todoist brings it back tomorrow
    assert P.PARKED_LABEL in app.todoist.labels["t1"]
    app.step(minutes=25 * 60)
    assert notes == [] and not app.parked_view()[0]["due"]
    app.task_list(tasks=[app.todoist.add_task("t2", "Other")])
    app.park_task("t2", "", P.DAY)
    deferred_threads.run_pending()
    assert app.todoist.postponed == ["t1", "t2"]


def test_only_a_day_moves_the_task(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    app.task_list(tasks=[app.todoist.add_task("t2", "Other")])
    for minutes in P.REMIND_CHOICES[:-1]:
        app.park_task("t2", "", minutes)
    deferred_threads.run_pending()
    assert app.todoist.postponed == []
    start(app, deferred_threads, None, "Thinking")  # a free session: nothing to move
    app.park("", P.DAY)
    deferred_threads.run_pending()
    assert app.todoist.postponed == []


def test_a_recurring_task_keeps_its_date_and_says_so(engine, deferred_threads, notes):  # noqa: F811
    app = engine(CFG)
    app.task_list(tasks=[app.todoist.add_task("t2", "Standup notes")])
    app.todoist.postpone_result = "recurring"
    app.park_task("t2", "", P.DAY)
    deferred_threads.run_pending()
    assert notes == [("Standup notes", "It repeats, so its date in Todoist stays as it is.")]
    assert only_entry(app)["task"]["id"] == "t2"


class Recorder:
    """Todoist.call stand-in: answers GET /tasks/<id> with `task`, records the rest."""

    def __init__(self, task):
        self.task, self.posts = task, []

    def __call__(self, method, path, params=None, body=None):
        if method == "GET":
            return self.task
        self.posts.append((path, body))
        return {}


def postpone_with(due):
    from buzyist.todoist import Todoist  # noqa: PLC0415 - make_app swaps it for FakeTodoist elsewhere

    client = Todoist({"todoist_token": "x"})
    client.call = Recorder({"id": "t1", "due": due})
    return client.postpone("t1"), client.call.posts


def test_postpone_sets_tomorrow_keeping_the_time_of_day():
    from datetime import date, datetime, timedelta  # noqa: PLC0415

    today = date.today()
    tomorrow = today + timedelta(days=1)
    assert postpone_with(None) == ("moved", [("/tasks/t1", {"due_date": tomorrow.isoformat()})])
    assert postpone_with({"date": today.isoformat()}) == ("moved", [("/tasks/t1", {"due_date": tomorrow.isoformat()})])
    moment = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 14, 30).astimezone().astimezone(UTC)
    result = postpone_with({"date": today.isoformat(), "datetime": f"{today.isoformat()}T14:30:00"})
    assert result == ("moved", [("/tasks/t1", {"due_datetime": moment.strftime("%Y-%m-%dT%H:%M:%SZ")})])
    assert postpone_with({"date": today.isoformat(), "is_recurring": True}) == ("recurring", [])
    later = (today + timedelta(days=5)).isoformat()
    assert postpone_with({"date": later}) == ("later", [])
