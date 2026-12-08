"""The pywebview bridge: what the pages call as window.pywebview.api.<name>()."""

from __future__ import annotations

import base64
import logging
import os
import threading
import webbrowser
from typing import TYPE_CHECKING

from buzyist import paths
from buzyist.bar import BarUnreachable
from buzyist.bar_display import png, render
from buzyist.bar_screens import fill_text
from buzyist.bar_sound import chime
from buzyist.blocker import running_apps
from buzyist.config import DEFAULTS
from buzyist.constants import APP, EXTENSION_ID, REPO_URL, SOLO_H, SOLO_W, AppError, app_version
from buzyist.extension import EXTENSION_VERSION, find_browser, open_browser_page, show_in_explorer, sync_extension
from buzyist.i18n import ENGLISH, app_error, english, language, languages, raw_catalog, t
from buzyist.integrations import integrations_view
from buzyist.secrets_dpapi import SECRET_KEYS
from buzyist.win32.clipboard import set_clipboard

if TYPE_CHECKING:
    from buzyist.app import App

log = logging.getLogger(APP)


class Api:
    """What the pages can call, as window.pywebview.api.<name>()."""

    def __init__(self, app: App):
        self._app = app

    def _do(self, fn, *args):
        try:
            return {"ok": True, **(fn(*args) or {})}
        except AppError as err:
            return {"ok": False, "error": str(err)}
        except Exception as err:
            log.exception("api call")
            return {"ok": False, "error": t("errors.unexpected", error=repr(err))}

    def get_state(self):
        return self._app.state()

    def i18n(self):
        """The app language and its catalog, with English's for what it lacks (ui/i18n.js)."""
        lang = language()
        return {"lang": lang, "catalog": raw_catalog(lang), "english": raw_catalog(ENGLISH)}

    def get_tasks(self, filter_name=None):
        return self._do(self._app.task_list, None if filter_name is None else str(filter_name))

    def save_filter(self, old_name, name, query):
        return self._do(self._app.save_filter, None if old_name is None else str(old_name), str(name), str(query))

    def delete_filter(self, name):
        return self._do(self._app.delete_filter, str(name))

    def move_filter(self, name, delta):
        return self._do(self._app.move_filter, str(name), int(delta))

    def preview_filter(self, query):
        return self._do(lambda: {"count": len(self._app.check_query(str(query)))})

    def start(self, task_id=None, name="", activity="", fixed=False):
        """`fixed`: the usual pomodoro settings even when the task has a duration."""
        return self._do(
            self._app.start_task,
            None if task_id is None else str(task_id),
            str(name or ""),
            str(activity or ""),
            bool(fixed),
        )

    def control(self, action):
        return self._do(self._app.control, str(action))

    def park(self, note="", remind_minutes=0, agent=""):
        """
        Put the running session aside (app_parked.py): `note` says what it waits on,
        a reminder after `remind_minutes`, `agent` the Claude Code session it waits on.
        """
        return self._do(self._app.park, str(note or ""), remind_minutes, str(agent or ""))

    def park_task(self, task_id, note="", remind_minutes=0, agent=""):
        """Put a task of the list aside without running it (the running one: as park)."""
        return self._do(self._app.park_task, str(task_id), str(note or ""), remind_minutes, str(agent or ""))

    def agent_hooks(self):
        """Whether Claude Code's settings have our hooks (agents.py), for the Park dialog."""
        return self._do(self._app.agent_hooks)

    def install_agent_hooks(self):
        """Put our hooks in Claude Code's settings, so its sessions say when they're done (agents.install_hooks)."""
        return self._do(self._app.install_agent_hooks)

    def resume_parked(self, parked_id):
        """Pick a parked task back up: a session with the pomodoros it had left."""
        return self._do(self._app.start_task, None, "", "", False, str(parked_id))

    def drop_parked(self, parked_id):
        return self._do(self._app.drop_parked, str(parked_id))

    def ask_park(self):
        """The mini timer's park button: the main window, asking what the session waits on (openPark in ui/main.js)."""
        self._app.show_main()
        if self._app.main:
            self._app._js(self._app.main, "window.openPark && openPark()")
        return {"ok": True}

    def complete(self, task_id, offer_parent=False, content="", followup=False, comment=""):
        """`offer_parent`: say when this was its parent's last open subtask.
        `followup`: create a copy due tomorrow before closing it.
        `comment`: an optional note added to the task (and so carried over) before a followup."""
        return self._do(
            self._app.complete_task,
            str(task_id),
            bool(offer_parent),
            str(content or ""),
            bool(followup),
            str(comment or ""),
        )

    def complete_running(self, followup=False):
        """The mini timer: mark the running session's task as done (`followup`: carried over) and end the session."""
        return self._do(self._app.complete_running, bool(followup))

    def dismiss_ended(self):
        with self._app.lock:
            self._app.ended = None
        self._app.bar_screens.poke()  # takes the done screen off the bar
        return {"ok": True}

    def set_pomodoro(self, work, rest, cycles, autostart):
        return self._do(
            self._app.save_settings,
            {
                "work_minutes": work,
                "rest_minutes": rest,
                "cycles": cycles,
                "autostart": autostart,
            },
        )

    def get_settings(self):
        cfg = self._app.cfg.view()
        # extension_connected: the Chrome extension called in the last ~2 min.
        connected = self._app.extension_connected()
        return dict(
            {k: cfg[k] for k in DEFAULTS},
            # The secrets stay in Python: the page only learns whether there are any.
            **{k: "" for k in SECRET_KEYS},
            **{f"has_{k}": bool(cfg.get(k)) for k in SECRET_KEYS},
            **{f"{k}_lost": k in self._app.secret_lost for k in SECRET_KEYS},
            version=app_version(),
            data_dir=str(paths.DATA_DIR),
            can_auto_update=self._app.can_auto_update,
            extension_id=EXTENSION_ID,
            extension_connected=connected,
            extension_outdated=self._app.extension_outdated(),
            extension_version=self._app.extension_version,
            extension_latest=EXTENSION_VERSION,
            extension_dir=str(paths.EXTENSION_DIR),
            extension_browser=(find_browser() or (None,))[0],
            sync_info=self._app.sync_info(),
            languages=[{"code": code, "name": name} for code, name in languages().items()],
            # The Settings' Integrations tab: one card per integration, in this order.
            integrations=integrations_view(),
        )

    def sync_info(self):
        return self._do(self._app.sync_info)

    def site_usage(self):
        """Every site-limit rule with its usage, for the Limits tab."""
        return self._do(
            lambda: {"on": bool(self._app.cfg.get("site_limits_on")), "rules": self._app.site_limits_status()}
        )

    def app_usage(self):
        """Every app-limit rule with its usage, for the Limits tab."""
        limiter = self._app.app_limiter
        return self._do(
            lambda: {
                "on": bool(self._app.cfg.get("app_limits_on")),
                "rules": limiter.status(),
                "muted_until": limiter.muted_until(),
            }
        )

    def hide_nudge(self):
        """The "beep" app limit's popup: closed, or gone after a while."""
        return self._do(self._app.hide_nudge)

    def mute_beeps(self, choice):
        """Mute the "beep" app limits for "15m", "1h" or until "tomorrow", or "off" to unmute."""
        return self._do(lambda: {"muted_until": self._app.app_limiter.mute(str(choice))})

    def recent_free(self):
        """The latest names of sessions with no task, for the "What are you working on?" list."""
        return self._do(lambda: {"recent": self._app.recent_free()})

    def stats(self, span=None, offset=0, only=None):
        """
        The Stats tab for `span` days, `offset` ranges back from today, its
        Focus section narrowed to `only` (App.stats; span None: the setting).
        """
        return self._do(self._app.stats, span, offset, only)

    def report_assets(self):
        """What Export report (ui/report.js) puts in its page besides the stats: the logo, inline, and the version."""

        def go():
            try:
                logo = (paths.UI / "img" / "logo.svg").read_text(encoding="utf-8")
            except OSError:
                logo = ""
            return {"logo": logo, "version": app_version()}

        return self._do(go)

    def save_report(self, html, filename):
        """Export report: save the page ui/report.js built where the user picks (App.save_report)."""
        return self._do(self._app.save_report, html, filename)

    def running_apps(self):
        """The programs running now, for the app names Settings suggests."""
        return self._do(lambda: {"apps": running_apps()})

    def check_update(self):
        return self._do(self._app.check_for_update)

    def install_update(self):
        return self._do(self._app.install_update)

    def open_data_folder(self):
        os.startfile(paths.DATA_DIR)

    def open_extension_folder(self):
        show_in_explorer(paths.EXTENSION_DIR if paths.EXTENSION_DIR.exists() else paths.RES_DIR)

    def copy_extension_path(self):
        return {"ok": set_clipboard(str(paths.EXTENSION_DIR))}

    def install_extension(self):
        """
        Do the parts of "Load unpacked" we can: put the folder path on the
        clipboard (to paste in Chrome's folder picker), select the folder in
        Explorer (to drag onto the page) and open the browser's extensions page.
        """

        def go():
            sync_extension()
            if not paths.EXTENSION_DIR.exists():
                raise app_error("errors.extension.missing")
            copied = set_clipboard(str(paths.EXTENSION_DIR))
            browser = find_browser()
            if browser:
                threading.Thread(target=open_browser_page, args=(browser[1], browser[2]), daemon=True).start()
            else:
                show_in_explorer(paths.EXTENSION_DIR)
            return {
                "browser": browser[0] if browser else None,
                "page": browser[2] if browser else "chrome://extensions",
                "copied": copied,
                "path": str(paths.EXTENSION_DIR),
            }

        return self._do(go)

    def open_repo(self):
        webbrowser.open(REPO_URL)

    def save_settings(self, changes):
        return self._do(self._app.save_settings, dict(changes))

    def test_bar(self):
        def go():
            if self._app.bar.is_local:
                raise app_error("errors.bar.off")
            self._app.bar.reset()
            version = self._app.bar.run(lambda bar: bar.version(), device=True)
            return {"via": self._app.bar.via, "version": getattr(version, "version", "")}

        return self._do(go)

    def test_home_assistant(self, url=""):
        """
        Settings' Send now: what buZyist is doing, to the webhook URL typed
        (empty: the saved one), at once. `{state, name}`: what was sent and
        the name of the Home Assistant entry that took it.
        """
        return self._do(
            lambda: self._app.home_assistant.test(str(url or "").strip() or self._app.cfg["ha_webhook_url"])
        )

    def bar_power(self):
        """The bar's battery level and whether it is charging, for the BUSY Bar tab."""
        return self._do(self._app.bar.power)

    def bar_themes(self):
        """The themes the bar has, for the screen pickers (the card's first)."""
        return self._do(lambda: {"themes": self._app.bar.themes()})

    def bar_apps(self):
        """The apps the bar can open after a session (VeryBUSY firmware), for its picker."""

        def go():
            if self._app.bar.is_local:
                raise app_error("errors.bar.off")
            try:
                return {"apps": self._app.bar.apps()}
            except BarUnreachable:
                raise
            except AppError as err:
                log.info("the bar lists no apps: %s", english(err))
                raise app_error("errors.bar_end_app_firmware") from err

        return self._do(go)

    def play_bar_sound(self):
        """The reminders' chime on the bar, for Settings' Play button (whatever bar_sound says)."""

        def go():
            if self._app.bar.is_local:
                raise app_error("errors.bar.off")
            self._app.bar.play_sound(chime())

        return self._do(go)

    def bar_preview(self, text, color, minutes=18):
        """A text screen as the bar would show it: a PNG data URL (bar_display.render)."""

        def go():
            # The editor's sample task and activity, in the app language.
            values = {"task": t("settings.bar.sample_task"), "activity": t("settings.bar.sample_activity")}
            values |= {"apps": "Teams", "pomodoro": 2}
            values |= {"pomodoros": 4, "minutes": 75, "round": 2, "rounds": 4, "tomatoes": 3}
            shown = fill_text(str(text or ""), values)
            picture = png(render(shown, str(color), None if minutes is None else int(minutes)))
            return {"url": "data:image/png;base64," + base64.b64encode(picture).decode()}

        return self._do(go)

    def open_url(self, url):
        if str(url).startswith("https://"):
            webbrowser.open(url)

    def show_main(self):
        self._app.show_main()

    def hide_main(self):
        self._app.hide_main()

    def set_solo(self, solo):
        """Narrow window without the task list (Todoist off), or the full one."""

        def run():
            main = self._app.main
            if main:
                main.resize(*((SOLO_W, SOLO_H) if solo else (1040, 720)))

        return self._do(run)

    def hide_mini(self):
        self._app.hide_mini()

    def mini_expand(self, expanded):
        """The mini timer expanded (its expand button) or back to the pill (its collapse button)."""
        return self._do(self._app.size_mini, bool(expanded))
