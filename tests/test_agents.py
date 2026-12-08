"""Claude Code sessions a parked task waits on (agents.py, app_parked.py note_agent, FocusServer /agent)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from test_engine import engine, notes, start  # noqa: F401 - fixtures

from buzyist import agents as A
from buzyist import parked as P
from buzyist import paths
from buzyist.constants import AppError

CFG = {"work_minutes": 25, "rest_minutes": 5, "cycles": 3, "autostart": True}
CWD = r"C:\Users\me\code\busyist"
HOOKED = {"X-Buzyist": "1"}


def event(name: str, sid: str = "s1", **extra) -> dict:
    return {"session_id": sid, "hook_event_name": name, "cwd": CWD, "transcript_path": "x.jsonl", **extra}


def prompt(app, sid="s1", text="Refactor the parser"):
    app.note_agent(event("UserPromptSubmit", sid, prompt=text))


def only_entry(app):
    (entry,) = app.parked
    return entry


# ------------------------------------------------------------- the events ---


def test_events_map_to_what_the_session_is_doing():
    assert A.parse_event(event("UserPromptSubmit", prompt="  do   it ")) == (
        "s1",
        A.WORKING,
        {"cwd": CWD, "prompt": "do it"},
    )
    assert A.parse_event(event("Stop"))[1] == A.DONE
    assert A.parse_event(event("SessionEnd"))[1] == A.ENDED
    needs = event("Notification", message="Claude needs your permission to use Bash")
    assert A.parse_event(needs)[1] == A.NEEDS
    # waiting for the next prompt a while after its turn: just done
    assert A.parse_event(event("Notification", message="Claude is waiting for your input"))[1] == A.DONE
    assert A.parse_event(event("Notification", notification_type="idle_prompt"))[1] == A.DONE
    for bad in (
        None,
        [],
        {},
        event("PreToolUse"),
        {**event("Stop"), "session_id": ""},
        {**event("Stop"), "session_id": 3},
    ):
        assert A.parse_event(bad) is None


def test_a_long_prompt_is_cut():
    _, _, fields = A.parse_event(event("UserPromptSubmit", prompt="x" * 500))
    assert len(fields["prompt"]) == A.PROMPT_MAX and fields["prompt"].endswith("…")


@pytest.mark.parametrize(
    ("cwd", "name"),
    [
        (r"C:\Users\me\code\busyist", "busyist"),
        (r"C:\Users\me\code\busyist\.claude\worktrees\brave-fox", "busyist"),
        ("/home/me/proj/", "proj"),
        ("", ""),
    ],
)
def test_the_session_is_named_after_its_project(cwd, name):
    assert A.folder_name(cwd) == name


def test_agents_keep_the_latest_and_forget_old_ones():
    agents = A.Agents()
    s, changed = agents.note("s1", A.WORKING, {"cwd": CWD, "prompt": "go"}, 1000)
    assert changed and s["name"] == "busyist" and s["prompt"] == "go"
    _, changed = agents.note("s1", A.WORKING, {}, 2000)
    assert not changed and agents.get("s1")["prompt"] == "go"  # a prompt is kept until another
    agents.note("s2", A.DONE, {}, 3000)
    agents.note("s3", A.ENDED, {}, 3000)
    assert [s["id"] for s in agents.view(3000)] == ["s2", "s1"]  # latest change first, ended left out
    agents.forget_old(3000 + A.KEEP_MS + 1)
    assert agents.sessions == {}
    for i in range(A.MAX_AGENTS + 5):
        agents.note(f"x{i}", A.WORKING, {}, 10_000 + i)
    assert len(agents.sessions) == A.MAX_AGENTS and "x0" not in agents.sessions


def test_parked_copies_the_ready_states():
    assert P.READY_STATES == A.READY


# ------------------------------------------------------- parked and ready ---


def test_a_task_parked_on_a_session_is_reminded_when_it_is_done(engine, deferred_threads, notes):  # noqa: F811
    app = engine(CFG)
    start(app, deferred_threads, "t1", "Refactor the parser")
    app.step(minutes=10)
    prompt(app)
    assert app.state()["agents"][0]["name"] == "busyist"
    app.park("", 0, "s1")
    deferred_threads.run_pending()
    entry = only_entry(app)
    assert (entry["agent"], entry["agent_name"], entry["ready"]) == ("s1", "busyist: Refactor the parser", "")
    assert app.parked_view()[0]["agent_state"] == A.WORKING
    notes.clear()
    app.step(minutes=20)
    assert notes == []  # no time reminder: Claude says when
    app.note_agent(event("Stop"))
    deferred_threads.run_pending()
    assert only_entry(app)["ready"] == A.DONE and app.wake.is_set()
    app.step(seconds=1)
    assert notes == [("Claude is done", "“Refactor the parser” is ready to pick back up.")]
    view = app.parked_view()[0]
    assert view["due"] and view["agent_state"] == A.DONE
    assert P.READY_LABEL in app.todoist.labels["t1"] and P.PARKED_LABEL not in app.todoist.labels["t1"]
    app.step(minutes=5)
    assert len(notes) == 2  # again every 5 minutes, as any reminder
    app.note_agent(event("Stop"))  # the same again: nothing new
    app.step(seconds=1)
    assert len(notes) == 2


def test_needs_you_then_working_again(engine, deferred_threads, notes):  # noqa: F811
    app = engine(CFG)
    app.task_list(tasks=[app.todoist.add_task("t2", "Write the docs")])
    prompt(app)
    app.park_task("t2", "", 15, "s1")
    deferred_threads.run_pending()
    app.note_agent(event("Notification", message="Claude needs your permission to use Bash"))
    deferred_threads.run_pending()
    app.step(seconds=1)
    assert notes == [("Claude needs you", "Claude needs you on “Write the docs”.")]
    assert P.READY_LABEL in app.todoist.labels["t2"]
    prompt(app, text="yes, go on")  # answered in Claude Code
    deferred_threads.run_pending()
    entry = only_entry(app)
    assert (entry["ready"], entry["remind_ms"], entry["reminded"]) == ("", 0, False)
    assert app.todoist.labels["t2"] == [P.PARKED_LABEL]
    app.step(minutes=30)
    assert len(notes) == 1  # the 15-minute reminder made way for Claude's


def test_other_sessions_and_unlinked_tasks_are_left_alone(engine, deferred_threads, notes):  # noqa: F811
    app = engine(CFG)
    app.task_list(tasks=[app.todoist.add_task("t1", "One"), app.todoist.add_task("t2", "Two")])
    prompt(app, "s1")
    app.park_task("t1", "", 0, "s1")
    app.park_task("t2", "", 0)
    deferred_threads.run_pending()
    app.note_agent(event("Stop", "s2"))
    app.step(seconds=1)
    assert notes == [] and all(not e["ready"] for e in app.parked)
    app.note_agent(event("Stop", "s1"))
    app.step(seconds=1)
    assert len(notes) == 1 and [e["ready"] for e in app.parked] == ["", A.DONE]


def test_resuming_a_ready_task_takes_both_labels_off(engine, deferred_threads):  # noqa: F811
    app = engine(CFG)
    app.task_list(tasks=[app.todoist.add_task("t1", "One")])
    prompt(app)
    app.park_task("t1", "", 0, "s1")
    app.note_agent(event("Stop"))
    deferred_threads.run_pending()
    app.start_task(parked_id=only_entry(app)["id"])
    deferred_threads.run_pending()
    assert P.READY_LABEL not in app.todoist.labels["t1"] and P.PARKED_LABEL not in app.todoist.labels["t1"]


def test_a_session_not_heard_from_since_a_restart_is_unknown(engine, make_app, deferred_threads):  # noqa: F811
    app = engine(CFG)
    app.task_list(tasks=[app.todoist.add_task("t1", "One")])
    app.park_task("t1", "", 0, "s-from-before")
    entry = only_entry(app)
    assert entry["agent"] == "s-from-before" and entry["agent_name"] == ""
    assert app.parked_view()[0]["agent_state"] == "unknown"
    again = make_app(CFG)
    assert only_entry(again)["agent"] == "s-from-before"  # the link survives in parked.json


def test_clean_parked_keeps_the_link_and_drops_odd_states():
    base = {"id": "a", "task": {"content": "x"}, "work_ms": 60000, "rounds": 1, "parked_ms": 1}
    (old,) = P.clean_parked([base])
    assert (old["agent"], old["agent_name"], old["ready"]) == ("", "", "")
    (linked,) = P.clean_parked([{**base, "agent": "s1", "agent_name": "proj", "ready": "done"}])
    assert (linked["agent"], linked["ready"]) == ("s1", "done")
    (odd,) = P.clean_parked([{**base, "agent": "s1", "ready": "sleeping"}])
    assert odd["ready"] == ""


# ---------------------------------------------------------------- /agent ---


def test_the_hook_route_takes_trusted_events_and_answers_nothing(app, focus_server):
    r = focus_server.post("/agent", event("UserPromptSubmit", prompt="hi"), headers=HOOKED, origin=None)
    assert r.status == 204 and r.body == b""
    assert app.agents.get("s1")["state"] == A.WORKING


def test_the_hook_route_refuses_pages_and_untrusted_requests(app, focus_server):
    r = focus_server.post("/agent", event("Stop"), origin=None)  # no X-Buzyist: a page's <form> could
    assert r.status == 204 and app.agents.get("s1") is None
    r = focus_server.post("/agent", event("Stop"), headers=HOOKED, origin="https://evil.example")
    assert r.status == 403 and app.agents.get("s1") is None
    r = focus_server.post("/agent", event("Stop"), headers={**HOOKED, "Host": "evil.example:47616"}, origin=None)
    assert r.status == 403 and app.agents.get("s1") is None
    r = focus_server.post("/agent", b"not json", headers=HOOKED, origin=None)
    assert r.status == 204


# ------------------------------------------------------------- the hooks ---


def settings() -> dict:
    return json.loads(Path(paths.CLAUDE_SETTINGS).read_text(encoding="utf-8"))


def test_install_hooks_on_no_settings_at_all(app):
    assert not A.hooks_installed()
    A.install_hooks()
    hooks = settings()["hooks"]
    assert set(hooks) == set(A.EVENTS)
    for event_name in A.EVENTS:
        (group,) = hooks[event_name]
        (hook,) = group["hooks"]
        assert hook == {"type": "command", "command": A.hook_command(), "timeout": A.HOOK_TIMEOUT_S}
    assert hooks["Notification"][0]["matcher"] == ""
    assert A.hooks_installed() and not A.hooks_installed(port=1234)


def test_install_hooks_keeps_everything_else_and_replaces_its_own(app):
    path = Path(paths.CLAUDE_SETTINGS)
    path.parent.mkdir(parents=True)
    mine = {"hooks": [{"type": "command", "command": "echo stop"}]}
    original = {
        "model": "opus",
        "permissions": {"allow": ["Bash(git status)"]},
        "hooks": {"Stop": [mine], "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "x"}]}]},
    }
    path.write_text(json.dumps(original), encoding="utf-8")
    A.install_hooks(port=1234)
    A.install_hooks()  # again, on another port: ours replaced, not doubled
    data = settings()
    assert data["model"] == "opus" and data["permissions"] == original["permissions"]
    assert data["hooks"]["PreToolUse"] == original["hooks"]["PreToolUse"]
    assert data["hooks"]["Stop"][0] == mine and len(data["hooks"]["Stop"]) == 2
    assert json.loads(path.with_name("settings.json.buzyist-bak").read_text(encoding="utf-8"))["model"] == "opus"
    assert A.remove_hooks()
    data = settings()
    assert data["hooks"] == {"Stop": [mine], "PreToolUse": original["hooks"]["PreToolUse"]}
    assert not A.remove_hooks()


def test_settings_that_are_not_json_are_left_alone(app):
    path = Path(paths.CLAUDE_SETTINGS)
    path.parent.mkdir(parents=True)
    path.write_text("{ not json", encoding="utf-8")
    with pytest.raises(AppError, match="nothing was changed"):
        A.install_hooks()
    assert path.read_text(encoding="utf-8") == "{ not json"


def test_the_app_installs_with_the_port_it_listens_on(app, focus_server):
    assert app.agent_hooks() == {"installed": False}
    app.install_agent_hooks()
    assert app.agent_hooks() == {"installed": True}
    command = settings()["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert re.search(rf"127\.0\.0\.1:{focus_server.port}/agent$", command)


def test_the_hook_command_needs_no_shell():
    command = A.hook_command()
    assert command.startswith("curl.exe ") and '--data-binary "@-"' in command  # a bare @ splats in PowerShell
    assert "--connect-timeout 0.2" in command
    for syntax in ("|", "&&", "||", ";", "$", ">"):
        assert syntax not in command
