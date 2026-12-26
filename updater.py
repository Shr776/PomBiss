# -*- coding: utf-8 -*-
"""
PomBiss Updater Module v10.0
- Non-blocking background version check (Zero UI freeze)
- Full Python 2.7 & Python 3.x compatibility
- Safe single-execution Console callback + clean TryQuitMainloop restart
"""
from __future__ import print_function
import os
import ssl
import threading

try:
    from urllib.request import Request, urlopen
except ImportError:
    from urllib2 import Request, urlopen

from Screens.MessageBox import MessageBox
from Screens.Console import Console
from Screens.Standby import TryQuitMainloop
from enigma import eTimer

PLUGIN_VERSION = "10.0"
VERSION_URL = "https://raw.githubusercontent.com/Shr776/PomBiss/main/version.txt"
INSTALLER_URL = "https://raw.githubusercontent.com/Shr776/PomBiss/main/installer.sh"
PLUGIN_PATH = "/usr/lib/enigma2/python/Plugins/Extensions/PomBiss"
RESTART_FLAG = "/tmp/pombiss_need_restart"
FROM_PLUGIN_FLAG = "/tmp/pombiss_from_plugin"

_active_timers = []


def _start_timer(timer, ms, single_shot, callback):
    try:
        timer.timeout.connect(callback)
    except AttributeError:
        timer.callback.append(callback)
    _active_timers.append(timer)
    timer.start(ms, single_shot)


def log_debug(msg):
    try:
        with open("/tmp/PomBiss_Update.log", "a") as f:
            f.write("[Updater] %s\n" % msg)
    except Exception:
        pass


def _fetch_url(url, timeout=8):
    try:
        req = Request(url, headers={"User-Agent": "PomBiss-Updater/%s" % PLUGIN_VERSION})
        ctx = None
        if hasattr(ssl, "create_default_context"):
            try:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            except Exception:
                ctx = None
        if ctx is not None:
            try:
                response = urlopen(req, timeout=timeout, context=ctx)
            except TypeError:
                response = urlopen(req, timeout=timeout)
        else:
            response = urlopen(req, timeout=timeout)
        raw = response.read()
        if isinstance(raw, bytes):
            return raw.decode("utf-8", "ignore").strip()
        return str(raw).strip()
    except Exception as e:
        log_debug("fetch error [%s]: %s" % (url, str(e)))
        return None


def _is_newer(latest, current):
    try:
        l_parts = [int(x) for x in str(latest).strip().lstrip("vV").split(".")]
        c_parts = [int(x) for x in str(current).strip().lstrip("vV").split(".")]
        while len(l_parts) < len(c_parts):
            l_parts.append(0)
        while len(c_parts) < len(l_parts):
            c_parts.append(0)
        return l_parts > c_parts
    except Exception:
        return False


def get_version():
    return PLUGIN_VERSION


def check_for_update(session, silent_if_no_update=True, on_no_update=None):
    """Non-blocking update check; runs network request on worker thread."""
    log_debug("=== checking for update (current=%s) ===" % PLUGIN_VERSION)
    state = {"done": False, "latest": None}

    def worker():
        state["latest"] = _fetch_url(VERSION_URL, timeout=7)
        state["done"] = True

    t_thread = threading.Thread(target=worker)
    t_thread.daemon = True
    t_thread.start()

    poll_timer = eTimer()

    def poll():
        if not state["done"]:
            return
        try:
            poll_timer.stop()
        except Exception:
            pass
        if poll_timer in _active_timers:
            _active_timers.remove(poll_timer)
        _handle_version_result(session, state["latest"], silent_if_no_update, on_no_update)

    _start_timer(poll_timer, 150, False, poll)


def _handle_version_result(session, latest, silent_if_no_update, on_no_update):
    if not latest:
        log_debug("cannot fetch version.txt")
        if not silent_if_no_update:
            session.open(
                MessageBox,
                "Cannot check for updates.\n\nPlease check your internet connection.",
                MessageBox.TYPE_ERROR,
                timeout=6
            )
        elif on_no_update:
            on_no_update()
        return

    latest = latest.strip().splitlines()[0].strip()
    log_debug("latest version: %s" % latest)

    if _is_newer(latest, PLUGIN_VERSION):
        log_debug("NEW VERSION: %s -> %s" % (PLUGIN_VERSION, latest))
        msg = (
            "New PomBiss version available!\n\n"
            "Current version:  %s\n"
            "Latest version:   %s\n\n"
            "Do you want to update now?\n\n"
            "Note: Enigma2 will restart after installation."
        ) % (PLUGIN_VERSION, latest)

        def cb(answer):
            if answer:
                _do_update(session)
            else:
                log_debug("User skipped update")
                if on_no_update:
                    on_no_update()

        session.openWithCallback(cb, MessageBox, msg, MessageBox.TYPE_YESNO)
    else:
        log_debug("already up to date")
        if not silent_if_no_update:
            session.open(
                MessageBox,
                "You are using the latest version.\n\nPomBiss v%s" % PLUGIN_VERSION,
                MessageBox.TYPE_INFO,
                timeout=5
            )
        elif on_no_update:
            on_no_update()


def _do_update(session):
    log_debug("=== UPDATE STARTED ===")
    try:
        if os.path.exists(RESTART_FLAG):
            os.remove(RESTART_FLAG)
    except Exception:
        pass
    try:
        open(FROM_PLUGIN_FLAG, "w").close()
        log_debug("Marker created: %s" % FROM_PLUGIN_FLAG)
    except Exception:
        pass

    cmd = "wget -q --no-check-certificate %s -O - | /bin/sh" % INSTALLER_URL
    log_debug("Executing: %s" % cmd)
    guard = {"ran": False}

    def console_finished(*args):
        if guard["ran"]:
            return
        guard["ran"] = True
        log_debug("=== Console finished ===")
        _check_restart_flag(session)

    try:
        session.openWithCallback(
            console_finished,
            Console,
            title="PomBiss Live Update",
            cmdlist=[cmd],
            closeOnSuccess=True
        )
    except Exception as e:
        log_debug("Console open error: %s" % str(e))
        session.open(
            MessageBox,
            "Update Console error:\n%s" % str(e),
            MessageBox.TYPE_ERROR,
            timeout=8
        )


def _check_restart_flag(session):
    log_debug("=== checking restart flag ===")
    if os.path.exists(RESTART_FLAG):
        log_debug("RESTART FLAG FOUND -> TryQuitMainloop(3)")
        try:
            os.remove(RESTART_FLAG)
        except Exception:
            pass
        session.open(
            MessageBox,
            "Update installed successfully!\n\nEnigma2 will restart in 3 seconds...",
            MessageBox.TYPE_INFO,
            timeout=3
        )

        def do_restart():
            try:
                session.open(TryQuitMainloop, 3)
            except Exception as e:
                log_debug("TryQuitMainloop error: %s" % str(e))

        t = eTimer()
        _start_timer(t, 3200, True, do_restart)
    else:
        log_debug("no restart flag -> showing warning")
        session.open(
            MessageBox,
            "Update finished, please restart Enigma2 GUI manually if needed.\n\n"
            "Check /tmp/pombiss_install.log for details.",
            MessageBox.TYPE_WARNING,
            timeout=8
        )