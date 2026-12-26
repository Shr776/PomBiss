#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
PomBiss Plugin for Enigma2 v10.0
Sports Feed Viewer - Next-Gen Non-Blocking Edition
"""
from __future__ import print_function

try:
    from . import _
except Exception:
    def _(txt):
        return txt

from Plugins.Plugin import PluginDescriptor
from Screens.Screen import Screen
from Screens.MessageBox import MessageBox
from Screens.Standby import TryQuitMainloop
from Screens.ChoiceBox import ChoiceBox
from Components.Label import Label
from Components.Pixmap import Pixmap
from Components.ActionMap import ActionMap
from Components.config import config, ConfigSubsection, ConfigInteger, ConfigSelection
from Components.NimManager import nimmanager
from enigma import getDesktop, eTimer, ePoint, gRGB
from Tools.Directories import resolveFilename, SCOPE_PLUGINS
from Tools.LoadPixmap import LoadPixmap

import os
import re
import ssl
import glob
import json
import time
import socket
import calendar
import threading
from datetime import datetime

try:
    from urllib import quote
except ImportError:
    from urllib.parse import quote

try:
    from urllib.request import Request, urlopen
except ImportError:
    from urllib2 import Request, urlopen

from . import signalfinder
from . import registration
from . import updater
from . import webserver

plugin_dir = resolveFilename(SCOPE_PLUGINS, "Extensions/PomBiss")
FEEDS_URL = "https://raw.githubusercontent.com/Shr776/PomBissFeeds/main/feeds.txt"
FEEDS_COMMITS_URL = "https://api.github.com/repos/Shr776/PomBissFeeds/commits?path=feeds.txt&per_page=1"
FEEDS_CACHE_FILE = "/tmp/pombiss_feeds_cache.txt"
QR_IMAGE_FILE = "/tmp/pombiss_qr.png"

FEED_UPDATE_INTERVAL = 3600
FEED_STATUS_REFRESH_MS = 60000
FEED_COMMIT_POLL_MS = 300000
PANEL_PORT = 8776
AUTO_CLEAN_HOURS = 24
RESTART_FLAG = "/tmp/pombiss_need_restart"
LAST_M3U_FILE = "/tmp/.pombiss_last_m3u"
M3U_PREFIX = "PomBiss_M3U"

POM_CLOCK_FONT = "Regular"
try:
    from enigma import addFont
    _pom_font_file = os.path.join(plugin_dir, "fonts", "ChakraPetch-Bold.ttf")
    if os.path.exists(_pom_font_file):
        try:
            addFont(_pom_font_file, "PomHead", 100, False)
        except TypeError:
            addFont(_pom_font_file, "PomHead", 100, False, 0)
        POM_CLOCK_FONT = "PomHead"
except Exception:
    POM_CLOCK_FONT = "Regular"

config.plugins.PomBiss = ConfigSubsection()
config.plugins.PomBiss.feedfreq = ConfigInteger(default=11020, limits=(0, 13000))
config.plugins.PomBiss.feedsr = ConfigInteger(default=7200, limits=(0, 100000))
config.plugins.PomBiss.feedpol = ConfigInteger(default=0, limits=(0, 1))
config.plugins.PomBiss.feedpos = ConfigInteger(default=130, limits=(0, 3600))

_nimchoices = []
for slot in nimmanager.nim_slots:
    try:
        if slot.isCompatible("DVB-S"):
            _nimchoices.append((str(slot.slot), "Tuner %d" % slot.slot))
    except Exception:
        pass
if not _nimchoices:
    _nimchoices = [("0", "Tuner 0")]

config.plugins.PomBiss.nimnum = ConfigSelection(
    default=_nimchoices[0][0],
    choices=_nimchoices
)

FULLHD = getDesktop(0).size().width() > 1800
_pombiss_list_instance = None
_restart_timer = None
_reopen_timer = None


def log_debug(msg):
    try:
        with open("/tmp/PomBissSatfinder.log", "a") as f:
            f.write("[PomBiss] %s\n" % msg)
    except Exception:
        pass


def _scale_skin(skin_xml):
    """Automatically adapt 1920x1080 skins down to 1280x720 on HD Enigma2 skins."""
    if FULLHD:
        return skin_xml
    f = 0.667

    def scale_pair(m):
        attr = m.group(1)
        x = m.group(2).strip()
        y = m.group(3).strip()
        nx = x if not x.lstrip("-").isdigit() else str(int(round(int(x) * f)))
        ny = y if not y.lstrip("-").isdigit() else str(int(round(int(y) * f)))
        return '%s="%s,%s"' % (attr, nx, ny)

    def scale_font(m):
        fname = m.group(1)
        fsize = int(m.group(2))
        nsize = 1 if fsize <= 1 else max(11, int(round(fsize * f)))
        return 'font="%s;%d"' % (fname, nsize)

    out = re.sub(r'(position|size)="([^,"]+),([^"]+)"', scale_pair, skin_xml)
    out = re.sub(r'font="([^;"]+);(\d+)"', scale_font, out)
    return out


# ============================================================
# Non-Blocking HTTP Helper (Py2/Py3, Zero Requests Dependency)
# ============================================================
def _http_get(url, headers=None, timeout=10, binary=False):
    try:
        hdrs = {"User-Agent": "PomBiss/10.0"}
        if headers:
            hdrs.update(headers)
        req = Request(url, headers=hdrs)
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
                resp = urlopen(req, timeout=timeout, context=ctx)
            except TypeError:
                resp = urlopen(req, timeout=timeout)
        else:
            resp = urlopen(req, timeout=timeout)
        raw = resp.read()
        code = getattr(resp, "code", 200)
        resp_headers = resp.info() if hasattr(resp, "info") else {}
        if binary:
            return code, raw, resp_headers
        text = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
        return code, text, resp_headers
    except Exception as e:
        log_debug("HTTP GET error [%s]: %s" % (url, str(e)))
        return 0, None, {}


def _get_receiver_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            with open("/etc/enigma2/settings", "r") as f:
                for line in f:
                    if line.startswith("config.network.ip"):
                        return line.split("=")[1].strip()
        except Exception:
            pass
        return "127.0.0.1"


# ============================================================
# Storage, Auto-Cleanup & M3U Helpers
# ============================================================
def _m3u_dir():
    return signalfinder.get_storage_dir()


def _services_path():
    return signalfinder.get_services_path()


def get_all_m3u_files():
    try:
        pattern = os.path.join(_m3u_dir(), "%s*.m3u" % M3U_PREFIX)
        files = glob.glob(pattern)
        files.sort(key=lambda x: os.path.getmtime(x), reverse=True)
        return files
    except Exception:
        return []


def get_timestamped_m3u_path():
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    return os.path.join(_m3u_dir(), "%s_%s.m3u" % (M3U_PREFIX, timestamp))


def cleanup_old_m3u_files(keep=3):
    try:
        files = get_all_m3u_files()
        for f in files[keep:]:
            try:
                os.remove(f)
            except Exception:
                pass
        return len(files)
    except Exception:
        return 0


def get_last_m3u_path():
    try:
        if os.path.exists(LAST_M3U_FILE):
            with open(LAST_M3U_FILE, "r") as f:
                path = f.read().strip()
            if os.path.exists(path):
                return path
    except Exception:
        pass
    files = get_all_m3u_files()
    return files[0] if files else None


def count_services():
    spath = _services_path()
    try:
        if os.path.exists(spath):
            with open(spath, "r") as f:
                return len(json.load(f))
    except Exception:
        pass
    return 0


def get_json_age_hours():
    spath = _services_path()
    try:
        if os.path.exists(spath):
            return (time.time() - os.path.getmtime(spath)) / 3600.0
    except Exception:
        pass
    return 0.0


def check_and_auto_cleanup():
    try:
        spath = _services_path()
        if not os.path.exists(spath):
            return False
        elapsed_hours = (time.time() - os.path.getmtime(spath)) / 3600.0
        if elapsed_hours < AUTO_CLEAN_HOURS:
            return False

        log_debug("JSON age %.1fh >= %dh -> running auto-cleanup" % (elapsed_hours, AUTO_CLEAN_HOURS))
        try:
            os.remove(spath)
        except Exception:
            pass
        for f in get_all_m3u_files():
            try:
                os.remove(f)
            except Exception:
                pass
        if os.path.exists(LAST_M3U_FILE):
            try:
                os.remove(LAST_M3U_FILE)
            except Exception:
                pass
        return True
    except Exception as e:
        log_debug("check_and_auto_cleanup error: %s" % str(e))
        return False


# ============================================================
# Feed Text Parsing Helpers
# ============================================================
POSITION_FIX = {
    "31": "Eutelsat 3B (3.1E)",
    "216": "Eutelsat 21B (21.6E)",
}

_PURE_RES_RE = re.compile(
    r"^(?:4:2:[02]|1920x1080|1280x720|1080[ip]|720p|2160p|hd|fhd|uhd|sd|mpeg-?[24]|h\.?26[45]|hevc|\s)+$",
    re.IGNORECASE,
)


def _clean_feed_id(raw_id):
    val = str(raw_id or "").strip()
    if not val:
        return ""
    if _PURE_RES_RE.match(val):
        return ""
    return val


def get_short_sat_name(sat_str, pos_str):
    if not sat_str or sat_str == "0":
        if pos_str:
            try:
                tenths = signalfinder.position_to_int(pos_str)
                if tenths > 1800:
                    return "%.1fW" % ((3600 - tenths) / 10.0)
                if tenths > 0:
                    return "%.1fE" % (tenths / 10.0)
            except Exception:
                return str(pos_str)
        return "-"

    match = re.search(r"([\d\.]+)\s*([EW])", sat_str, re.IGNORECASE)
    if match:
        try:
            val = float(match.group(1))
            hemi = match.group(2).upper()
            if val <= 180:
                return "%.1f%s" % (val, hemi)
        except Exception:
            pass
    return sat_str


def _stream_url_for_service_ref(ip, service_ref):
    """ساخت URL استریم با : بدون encode (سازگار با VLC موبایل/کامپیوتر)"""
    parts = str(service_ref or "").strip().split(":")
    if len(parts) < 10:
        return ""
    clean = ":".join(parts[:10]) + ":"
    return "http://%s:8001/%s" % (ip, clean)


# ============================================================
# QR Code & Mobile Stream Screen
# ============================================================
class PomBissQRScreen(Screen):
    RAW_SKIN = '''
<screen name="PomBissQRScreen" position="center,center" size="920,660"
        title="PomBiss Mobile Stream &amp; QR" flags="wfNoBorder" backgroundColor="#0a0a1a">
    <widget name="line_top" position="40,18" size="840,3"
            font="Regular;1" transparent="0" backgroundColor="#00aaff" />
    <widget name="title" position="0,30" size="920,48"
            font="Regular;32" transparent="1" foregroundColor="#00ff88"
            halign="center" valign="center" />
    <widget name="subtitle" position="40,82" size="840,32"
            font="Regular;20" transparent="1" foregroundColor="#cbd5e1"
            halign="center" valign="center" />
    <widget name="qr_bg" position="310,130" size="300,300"
            font="Regular;1" transparent="0" backgroundColor="#ffffff" zPosition="1" />
    <widget name="qr_pic" position="320,140" size="280,280"
            alphatest="on" zPosition="3" />
    <widget name="qr_status" position="310,130" size="300,300"
            font="Regular;20" transparent="1" foregroundColor="#0f172a"
            halign="center" valign="center" zPosition="2" />
    <widget name="url_label" position="40,450" size="840,38"
            font="Regular;24" transparent="1" foregroundColor="#fbbf24"
            halign="center" valign="center" />
    <widget name="hint_label" position="40,495" size="840,65"
            font="Regular;19" transparent="1" foregroundColor="#38bdf8"
            halign="center" valign="center" />
    <widget name="line_bot" position="40,575" size="840,3"
            font="Regular;1" transparent="0" backgroundColor="#00aaff" />
    <widget name="help" position="0,592" size="920,40"
            font="Regular;20" transparent="1" foregroundColor="#e2e8f0"
            halign="center" valign="center" />
</screen>'''

    def __init__(self, session, stream_url=None, stream_title=None):
        self.skin = _scale_skin(self.RAW_SKIN)
        Screen.__init__(self, session)
        ip = _get_receiver_ip()
        self.panel_url = "http://%s:%d" % (ip, PANEL_PORT)
        self.stream_url = stream_url
        self.stream_title = stream_title or "Last Scanned Feed"
        self.mode = "stream" if self.stream_url else "panel"
        self._closed = False
        self._poll_timer = eTimer()

        self["line_top"] = Label("")
        self["title"] = Label("PomBiss Mobile & 4:2:2 Stream QR")
        self["subtitle"] = Label("")
        self["qr_bg"] = Label("")
        self["qr_pic"] = Pixmap()
        self["qr_status"] = Label("Generating QR...")
        self["url_label"] = Label("")
        self["hint_label"] = Label("")
        self["line_bot"] = Label("")
        self["help"] = Label("GREEN: Switch Web Panel / Direct Stream QR  |  EXIT: Close")

        self["actions"] = ActionMap(
            ["OkCancelActions", "ColorActions"],
            {
                "ok": self.toggle_mode,
                "green": self.toggle_mode,
                "red": self.close_clean,
                "cancel": self.close_clean,
            },
            -1
        )
        self.onClose.append(self._on_close)
        self.onLayoutFinish.append(self._render_mode)

    def _on_close(self):
        self._closed = True
        signalfinder.stop_timer(self._poll_timer)

    def close_clean(self):
        self._on_close()
        self.close()

    def toggle_mode(self):
        if not self.stream_url:
            return
        self.mode = "panel" if self.mode == "stream" else "stream"
        self._render_mode()

    def _render_mode(self):
        if self.mode == "stream" and self.stream_url:
            target_url = self.stream_url
            self["subtitle"].setText("Direct Stream: %s" % self.stream_title)
            self["url_label"].setText(target_url if len(target_url) < 62 else target_url[:59] + "...")
            self["hint_label"].setText(
                "Scan with phone camera or VLC Mobile to watch 4:2:2 / HD live!\n"
                "Or open Web Panel: %s" % self.panel_url
            )
        else:
            target_url = self.panel_url
            self["subtitle"].setText("PomBiss Mobile Web Panel (All Scanned Feeds + VLC + HLS)")
            self["url_label"].setText(target_url)
            self["hint_label"].setText(
                "Scan QR with your phone (connected to same Wi-Fi)\n"
                "to play any feed in VLC Android / iOS / Apple TV!"
            )

        self["qr_status"].setText("Loading QR...")
        try:
            self["qr_pic"].hide()
        except Exception:
            pass

        state = {"done": False, "ok": False}
        qr_api = "https://api.qrserver.com/v1/create-qr-code/?size=280x280&margin=6&data=%s" % quote(target_url, safe="")

        def worker():
            code, raw, _ = _http_get(qr_api, timeout=6, binary=True)
            if code == 200 and raw and len(raw) > 100:
                try:
                    with open(QR_IMAGE_FILE, "wb") as f:
                        f.write(raw)
                    state["ok"] = True
                except Exception:
                    pass
            state["done"] = True

        th = threading.Thread(target=worker)
        th.daemon = True
        th.start()

        def check_qr():
            if not state["done"] or self._closed:
                return
            signalfinder.stop_timer(self._poll_timer)
            if state["ok"] and os.path.exists(QR_IMAGE_FILE):
                try:
                    ptr = LoadPixmap(QR_IMAGE_FILE)
                    if ptr and self["qr_pic"].instance:
                        self["qr_pic"].instance.setPixmap(ptr)
                        self["qr_pic"].show()
                        self["qr_status"].setText("")
                        return
                except Exception as e:
                    log_debug("QR pixmap load error: %s" % str(e))
            self["qr_status"].setText("Open in Browser:\n\n%s" % self.panel_url)

        signalfinder.start_timer(self._poll_timer, 150, False, check_qr)


# ============================================================
# CONTACT US SCREEN
# ============================================================
class PomBissContactScreen(Screen):
    RAW_SKIN = '''
<screen name="PomBissContact" position="center,center" size="1400,1000"
        title="PomBiss Contact" flags="wfNoBorder" backgroundColor="#0a0a1a">
    <widget name="line_top" position="50,15" size="1300,4"
            font="Regular;1" transparent="0" backgroundColor="#00aaff" />
    <widget name="title" position="0,25" size="1400,55"
            font="Regular;36" transparent="1" foregroundColor="#00ff88"
            halign="center" valign="center" />
    <widget name="line_title" position="50,88" size="1300,4"
            font="Regular;1" transparent="0" backgroundColor="#00aaff" />
    <widget name="dev_label" position="0,102" size="1400,36"
            font="Regular;24" transparent="1" foregroundColor="#ffff00"
            halign="center" valign="center" />
    <widget name="dev_id" position="0,142" size="1400,32"
            font="Regular;26" transparent="1" foregroundColor="#00ffff"
            halign="center" valign="center" />
    <widget name="dev_url" position="0,178" size="1400,28"
            font="Regular;20" transparent="1" foregroundColor="#00aaff"
            halign="center" valign="center" />
    <widget name="line1" position="250,214" size="900,3"
            font="Regular;1" transparent="0" backgroundColor="#ff0000" />
    <widget name="main_label" position="0,224" size="1400,36"
            font="Regular;24" transparent="1" foregroundColor="#ffff00"
            halign="center" valign="center" />
    <widget name="main_id" position="0,264" size="1400,32"
            font="Regular;26" transparent="1" foregroundColor="#00ffff"
            halign="center" valign="center" />
    <widget name="main_url" position="0,300" size="1400,28"
            font="Regular;20" transparent="1" foregroundColor="#00aaff"
            halign="center" valign="center" />
    <widget name="line2" position="250,336" size="900,3"
            font="Regular;1" transparent="0" backgroundColor="#ff0000" />
    <widget name="sup_label" position="0,346" size="1400,36"
            font="Regular;24" transparent="1" foregroundColor="#ffff00"
            halign="center" valign="center" />
    <widget name="sup_id" position="0,386" size="1400,32"
            font="Regular;26" transparent="1" foregroundColor="#00ffff"
            halign="center" valign="center" />
    <widget name="sup_url" position="0,422" size="1400,28"
            font="Regular;20" transparent="1" foregroundColor="#00aaff"
            halign="center" valign="center" />
    <widget name="line3" position="250,458" size="900,3"
            font="Regular;1" transparent="0" backgroundColor="#ff0000" />
    <widget name="feed_label" position="0,468" size="1400,36"
            font="Regular;24" transparent="1" foregroundColor="#ffff00"
            halign="center" valign="center" />
    <widget name="feed1_id" position="0,508" size="1400,32"
            font="Regular;26" transparent="1" foregroundColor="#00ffff"
            halign="center" valign="center" />
    <widget name="feed1_url" position="0,544" size="1400,28"
            font="Regular;20" transparent="1" foregroundColor="#00aaff"
            halign="center" valign="center" />
    <widget name="feed2_id" position="0,576" size="1400,32"
            font="Regular;26" transparent="1" foregroundColor="#00ffff"
            halign="center" valign="center" />
    <widget name="feed2_url" position="0,612" size="1400,28"
            font="Regular;20" transparent="1" foregroundColor="#00aaff"
            halign="center" valign="center" />
    <widget name="line4" position="250,648" size="900,3"
            font="Regular;1" transparent="0" backgroundColor="#ff0000" />
    <widget name="yt_label" position="0,658" size="1400,36"
            font="Regular;24" transparent="1" foregroundColor="#ffff00"
            halign="center" valign="center" />
    <widget name="yt_id" position="0,698" size="1400,32"
            font="Regular;26" transparent="1" foregroundColor="#00ffff"
            halign="center" valign="center" />
    <widget name="yt_url" position="0,734" size="1400,28"
            font="Regular;20" transparent="1" foregroundColor="#00aaff"
            halign="center" valign="center" />
    <widget name="line5" position="250,770" size="900,3"
            font="Regular;1" transparent="0" backgroundColor="#ff0000" />
    <widget name="gh_label" position="0,780" size="1400,36"
            font="Regular;24" transparent="1" foregroundColor="#ffff00"
            halign="center" valign="center" />
    <widget name="gh_id" position="0,820" size="1400,32"
            font="Regular;26" transparent="1" foregroundColor="#00ffff"
            halign="center" valign="center" />
    <widget name="gh_url" position="0,856" size="1400,28"
            font="Regular;20" transparent="1" foregroundColor="#00aaff"
            halign="center" valign="center" />
    <widget name="line_bot" position="50,900" size="1300,4"
            font="Regular;1" transparent="0" backgroundColor="#00aaff" />
    <widget name="help" position="0,918" size="1400,35"
            font="Regular;20" transparent="1" foregroundColor="#dddddd"
            halign="center" valign="center" />
</screen>'''

    def __init__(self, session):
        self.skin = _scale_skin(self.RAW_SKIN)
        Screen.__init__(self, session)
        self.session = session
        self.links = [
            "https://t.me/Shr776",
            "https://t.me/VuSolo",
            "https://t.me/PomSat",
            "https://t.me/PomFeed",
            "https://t.me/FeedHunter",
            "https://www.youtube.com/@VUSOLO",
            "https://github.com/Shr776/PomBiss",
        ]
        self.current_index = 0

        self["line_top"] = Label("")
        self["title"] = Label("PomBiss Contact Us")
        self["line_title"] = Label("")
        self["dev_label"] = Label("DEVELOPER")
        self["dev_id"] = Label("@Shr776")
        self["dev_url"] = Label("https://t.me/Shr776")
        self["line1"] = Label("")
        self["main_label"] = Label("MAIN CHANNEL")
        self["main_id"] = Label("@VuSolo")
        self["main_url"] = Label("https://t.me/VuSolo")
        self["line2"] = Label("")
        self["sup_label"] = Label("SUPPORT GROUP")
        self["sup_id"] = Label("@PomSat")
        self["sup_url"] = Label("https://t.me/PomSat")
        self["line3"] = Label("")
        self["feed_label"] = Label("FEEDS CHANNELS")
        self["feed1_id"] = Label("@PomFeed")
        self["feed1_url"] = Label("https://t.me/PomFeed")
        self["feed2_id"] = Label("@FeedHunter")
        self["feed2_url"] = Label("https://t.me/FeedHunter")
        self["line4"] = Label("")
        self["yt_label"] = Label("YOUTUBE")
        self["yt_id"] = Label("@VUSOLO")
        self["yt_url"] = Label("https://www.youtube.com/@VUSOLO")
        self["line5"] = Label("")
        self["gh_label"] = Label("GITHUB")
        self["gh_id"] = Label("@Shr776")
        self["gh_url"] = Label("https://github.com/Shr776/PomBiss")
        self["line_bot"] = Label("")
        self["help"] = Label("Link 1/7  |  GREEN: Copy  |  RED: Close")

        self["actions"] = ActionMap(
            ["OkCancelActions", "ColorActions", "DirectionActions", "MenuActions"],
            {
                "ok": self.copy_current,
                "green": self.copy_current,
                "cancel": self.close,
                "red": self.close,
                "menu": self.close,
                "up": self.prev_link,
                "down": self.next_link,
            },
            -1
        )
        self._highlight_current()

    def _highlight_current(self):
        reset_titles = [
            ("dev_label", "DEVELOPER"),
            ("main_label", "MAIN CHANNEL"),
            ("sup_label", "SUPPORT GROUP"),
            ("feed_label", "FEEDS CHANNELS"),
            ("yt_label", "YOUTUBE"),
            ("gh_label", "GITHUB"),
        ]
        for key, text in reset_titles:
            self[key].setText(text)
        current_title_map = {
            0: ("dev_label", "DEVELOPER"),
            1: ("main_label", "MAIN CHANNEL"),
            2: ("sup_label", "SUPPORT GROUP"),
            3: ("feed_label", "FEEDS CHANNELS"),
            4: ("feed_label", "FEEDS CHANNELS"),
            5: ("yt_label", "YOUTUBE"),
            6: ("gh_label", "GITHUB"),
        }
        key, text = current_title_map[self.current_index]
        self[key].setText("> " + text + " <")
        self["help"].setText("Link %d/7  |  GREEN: Copy  |  RED: Close" % (self.current_index + 1))

    def prev_link(self):
        self.current_index = (self.current_index - 1) % len(self.links)
        self._highlight_current()

    def next_link(self):
        self.current_index = (self.current_index + 1) % len(self.links)
        self._highlight_current()

    def copy_current(self):
        try:
            link = self.links[self.current_index]
            with open("/tmp/.pombiss_clipboard", "w") as f:
                f.write(link)
            self.session.open(
                MessageBox,
                "Link saved to /tmp/.pombiss_clipboard\n\n%s" % link,
                MessageBox.TYPE_INFO,
                timeout=3
            )
        except Exception as e:
            self.session.open(MessageBox, "Copy error:\n%s" % str(e), MessageBox.TYPE_ERROR, timeout=4)


# ============================================================
# M3U & BOUQUET MANAGER SCREEN
# ============================================================
class PomBissM3UManager(Screen):
    RAW_SKIN = '''
<screen name="PomBissM3UManager" position="center,center" size="1020,790"
        title="PomBiss M3U &amp; Bouquet Manager" flags="wfNoBorder" backgroundColor="#0a0a1a">
    <widget name="line_top" position="50,20" size="920,3"
            font="Regular;1" transparent="0" backgroundColor="#00aaff" />
    <widget name="title" position="0,32" size="1020,55"
            font="Regular;34" transparent="1" foregroundColor="#00ff88"
            halign="center" valign="center" />
    <widget name="line_title" position="50,98" size="920,3"
            font="Regular;1" transparent="0" backgroundColor="#00aaff" />

    <widget name="status_label" position="90,118" size="280,38"
            font="Regular;22" transparent="1" foregroundColor="#8888aa"
            halign="left" valign="center" />
    <widget name="status_value" position="390,118" size="580,38"
            font="Regular;22" transparent="1" foregroundColor="#00ff88"
            halign="left" valign="center" />

    <widget name="feeds_label" position="90,162" size="280,38"
            font="Regular;22" transparent="1" foregroundColor="#8888aa"
            halign="left" valign="center" />
    <widget name="feeds_value" position="390,162" size="580,38"
            font="Regular;22" transparent="1" foregroundColor="#ffff00"
            halign="left" valign="center" />

    <widget name="files_label" position="90,206" size="280,38"
            font="Regular;22" transparent="1" foregroundColor="#8888aa"
            halign="left" valign="center" />
    <widget name="files_value" position="390,206" size="580,38"
            font="Regular;22" transparent="1" foregroundColor="#00ccff"
            halign="left" valign="center" />

    <widget name="lastfile_label" position="90,250" size="280,38"
            font="Regular;22" transparent="1" foregroundColor="#8888aa"
            halign="left" valign="center" />
    <widget name="lastfile_value" position="390,250" size="580,38"
            font="Regular;20" transparent="1" foregroundColor="#ffaa00"
            halign="left" valign="center" />

    <widget name="age_label" position="90,294" size="280,38"
            font="Regular;22" transparent="1" foregroundColor="#8888aa"
            halign="left" valign="center" />
    <widget name="age_value" position="390,294" size="580,38"
            font="Regular;20" transparent="1" foregroundColor="#ff8800"
            halign="left" valign="center" />

    <widget name="line_info_bot" position="50,344" size="920,3"
            font="Regular;1" transparent="0" backgroundColor="#00aaff" />

    <widget name="desc_title" position="0,358" size="1020,36"
            font="Regular;24" transparent="1" foregroundColor="#ffffff"
            halign="center" valign="center" />

    <widget name="desc_green" position="90,404" size="840,36"
            font="Regular;21" transparent="1" foregroundColor="#00ff88"
            halign="left" valign="center" />
    <widget name="desc_yellow" position="90,446" size="840,36"
            font="Regular;21" transparent="1" foregroundColor="#ffff00"
            halign="left" valign="center" />
    <widget name="desc_blue" position="90,488" size="840,36"
            font="Regular;21" transparent="1" foregroundColor="#00ccff"
            halign="left" valign="center" />
    <widget name="desc_ok" position="90,530" size="840,36"
            font="Regular;21" transparent="1" foregroundColor="#d8b4fe"
            halign="left" valign="center" />
    <widget name="desc_red" position="90,572" size="840,36"
            font="Regular;21" transparent="1" foregroundColor="#ff4444"
            halign="left" valign="center" />

    <widget name="line_bot" position="50,618" size="920,3"
            font="Regular;1" transparent="0" backgroundColor="#00aaff" />

    <widget name="btn_green_bg" position="130,636" size="170,54"
            font="Regular;1" transparent="0" backgroundColor="#00ff00" />
    <widget name="btn_green" position="130,636" size="170,54"
            font="Regular;22" transparent="1" foregroundColor="#000000"
            halign="center" valign="center" />

    <widget name="btn_yellow_bg" position="325,636" size="170,54"
            font="Regular;1" transparent="0" backgroundColor="#ffff00" />
    <widget name="btn_yellow" position="325,636" size="170,54"
            font="Regular;22" transparent="1" foregroundColor="#000000"
            halign="center" valign="center" />

    <widget name="btn_blue_bg" position="520,636" size="170,54"
            font="Regular;1" transparent="0" backgroundColor="#00ccff" />
    <widget name="btn_blue" position="520,636" size="170,54"
            font="Regular;22" transparent="1" foregroundColor="#000000"
            halign="center" valign="center" />

    <widget name="btn_red_bg" position="715,636" size="170,54"
            font="Regular;1" transparent="0" backgroundColor="#ff0000" />
    <widget name="btn_red" position="715,636" size="170,54"
            font="Regular;22" transparent="1" foregroundColor="#000000"
            halign="center" valign="center" />

    <widget name="files_list" position="60,705" size="900,65"
            font="Regular;18" transparent="1" foregroundColor="#cccccc"
            halign="center" valign="center" />
</screen>'''

    def __init__(self, session, parent=None):
        self.skin = _scale_skin(self.RAW_SKIN)
        Screen.__init__(self, session)
        self.session = session
        self.parent = parent

        check_and_auto_cleanup()

        for w in (
            "line_top", "line_title", "line_info_bot", "line_bot",
            "btn_green_bg", "btn_yellow_bg", "btn_blue_bg", "btn_red_bg"
        ):
            self[w] = Label("")

        self["title"] = Label("PomBiss M3U & TV Bouquet Manager")
        self["status_label"] = Label("Storage Status:")
        self["status_value"] = Label("")
        self["feeds_label"] = Label("Scanned Feeds:")
        self["feeds_value"] = Label("")
        self["files_label"] = Label("M3U Files:")
        self["files_value"] = Label("")
        self["lastfile_label"] = Label("Latest M3U:")
        self["lastfile_value"] = Label("")
        self["age_label"] = Label("Cache Age:")
        self["age_value"] = Label("")

        self["desc_title"] = Label("Available Actions:")
        self["desc_green"] = Label("GREEN:  Build M3U File + Update Enigma2 TV Bouquet")
        self["desc_yellow"] = Label("YELLOW: View Latest M3U Content")
        self["desc_blue"] = Label("BLUE:   Delete ALL M3U Files & Reset Scanned Feeds")
        self["desc_ok"] = Label("OK / 0: Show Mobile Web & QR Code Screen")
        self["desc_red"] = Label("RED:    Close")

        self["btn_green"] = Label("BUILD M3U")
        self["btn_yellow"] = Label("VIEW M3U")
        self["btn_blue"] = Label("DELETE ALL")
        self["btn_red"] = Label("CLOSE")
        self["files_list"] = Label("")

        self["actions"] = ActionMap(
            ["OkCancelActions", "ColorActions", "NumberActions"],
            {
                "green": self._rebuild_m3u,
                "yellow": self._view_m3u,
                "blue": self._delete_m3u,
                "ok": self._open_qr,
                "0": self._open_qr,
                "red": self.close,
                "cancel": self.close,
            },
            -1
        )
        self.onLayoutFinish.append(self._refresh_status)

    def _open_qr(self):
        self.session.open(PomBissQRScreen)

    def _refresh_status(self):
        spath = _services_path()
        self.has_services = os.path.exists(spath)
        self.feeds_count = count_services()
        all_files = get_all_m3u_files()
        self.files_count = len(all_files)
        self.has_m3u = self.files_count > 0

        last_filename = os.path.basename(all_files[0]) if self.has_m3u else "-"
        if self.has_m3u:
            self["status_value"].setText("Ready (%s)" % _m3u_dir())
            try:
                self["status_value"].instance.setForegroundColor(gRGB(0x00ff88))
            except Exception:
                pass
        else:
            self["status_value"].setText("No M3U files yet (%s)" % _m3u_dir())
            try:
                self["status_value"].instance.setForegroundColor(gRGB(0xff4444))
            except Exception:
                pass

        self["feeds_value"].setText("%d (Grouped by Satellite in Bouquet)" % self.feeds_count)
        self["files_value"].setText(str(self.files_count))
        self["lastfile_value"].setText(last_filename)

        if self.has_services:
            age_hours = get_json_age_hours()
            age_str = ("%.0f min" % (age_hours * 60)) if age_hours < 1 else ("%.1f hours" % age_hours)
            self["age_value"].setText("%s (auto-clean at %dh)" % (age_str, AUTO_CLEAN_HOURS))
        else:
            self["age_value"].setText("-")

        if all_files:
            names = [os.path.basename(f) for f in all_files[:3]]
            extra = (" ... (+%d)" % (len(all_files) - 3)) if len(all_files) > 3 else ""
            self["files_list"].setText("Files: " + " | ".join(names) + extra)
        else:
            self["files_list"].setText("Web Panel: http://%s:%d" % (_get_receiver_ip(), PANEL_PORT))

    def _rebuild_m3u(self):
        spath = _services_path()
        if not os.path.exists(spath):
            self.session.open(
                MessageBox,
                "No scanned feeds yet!\n\nFirst scan a feed using OK / GREEN in the main list.",
                MessageBox.TYPE_ERROR,
                timeout=5
            )
            return

        try:
            with open(spath, "r") as f:
                services = json.load(f)
            if not services:
                self.session.open(MessageBox, "No services found.", MessageBox.TYPE_ERROR, timeout=4)
                return

            mdir = _m3u_dir()
            if not os.path.exists(mdir):
                os.makedirs(mdir)

            receiver_ip = _get_receiver_ip()
            new_path = get_timestamped_m3u_path()
            lines = [
                "#EXTM3U",
                "# PomBiss Plugin v10.0",
                "# Date: %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "# Telegram: https://t.me/VuSolo",
                "",
            ]
            count = 0
            for key, data in services.items():
                service_ref = str(data.get("service_ref", "")).strip()
                if not service_ref:
                    continue
                stream_url = _stream_url_for_service_ref(receiver_ip, service_ref)
                if not stream_url:
                    continue
                feed_name = (
                    data.get("display_name", "").strip()
                    or data.get("feed_id", "").strip()
                    or data.get("name", key)
                )
                safe_name = feed_name.replace(",", " ").replace("\n", " ").replace("\r", " ")
                lines.append('#EXTINF:-1 group-title="PomBiss",%s' % safe_name)
                lines.append("#EXTVLCOPT:http-reconnect=true")
                lines.append("#EXTVLCOPT:network-caching=1000")
                lines.append(stream_url)
                lines.append("")
                count += 1

            payload = "\n".join(lines)
            with open(new_path, "wb") as wf:
                wf.write(payload.encode("utf-8"))

            try:
                with open(LAST_M3U_FILE, "w") as lf:
                    lf.write(new_path)
            except Exception:
                pass

            cleanup_old_m3u_files(keep=3)
            signalfinder.build_enigma2_bouquet(services)
            self._refresh_status()
            if self.parent:
                self.parent.refresh_scanned_cache()

            self.session.open(
                MessageBox,
                "M3U & TV Bouquet Updated!\n\n"
                "File: %s\n"
                "Folder: %s\n"
                "Feeds exported: %d\n\n"
                "- TV Bouquet 'PomBiss' grouped by satellite!\n"
                "- Stream links ready for VLC (mobile/PC)." % (
                    os.path.basename(new_path), mdir, count
                ),
                MessageBox.TYPE_INFO,
                timeout=10
            )
        except Exception as e:
            log_debug("_rebuild_m3u error: %s" % str(e))
            self.session.open(MessageBox, "Error:\n%s" % str(e), MessageBox.TYPE_ERROR, timeout=6)

    def _view_m3u(self):
        last_path = get_last_m3u_path()
        if not last_path or not os.path.exists(last_path):
            self.session.open(
                MessageBox,
                "No M3U file found!\nPress GREEN to build one first.",
                MessageBox.TYPE_ERROR,
                timeout=4
            )
            return
        try:
            with open(last_path, "rb") as f:
                content = f.read().decode("utf-8", "ignore")
            if len(content) > 1500:
                content = content[:1500] + "\n\n... (truncated)"
            self.session.open(
                MessageBox,
                "File: %s\n\n%s" % (os.path.basename(last_path), content),
                MessageBox.TYPE_INFO,
                timeout=20
            )
        except Exception as e:
            log_debug("_view_m3u error: %s" % str(e))

    def _delete_m3u(self):
        all_files = get_all_m3u_files()
        spath = _services_path()
        has_srv = os.path.exists(spath)
        if not all_files and not has_srv:
            self.session.open(MessageBox, "Nothing to delete!", MessageBox.TYPE_INFO, timeout=4)
            return

        self.session.openWithCallback(
            self._delete_m3u_confirm,
            MessageBox,
            "Delete ALL M3U files + Scanned Feeds cache?\n\n"
            "M3U files: %d\n"
            "Scanned feeds: %d\n\n"
            "Are you sure?" % (len(all_files), count_services()),
            MessageBox.TYPE_YESNO
        )

    def _delete_m3u_confirm(self, answer):
        if not answer:
            return
        deleted_m3u = 0
        for f in get_all_m3u_files():
            try:
                os.remove(f)
                deleted_m3u += 1
            except Exception:
                pass
        for extra in (LAST_M3U_FILE, _services_path(), os.path.join(_m3u_dir(), "PomBiss_M3U.m3u")):
            try:
                if os.path.exists(extra):
                    os.remove(extra)
            except Exception:
                pass
        self._refresh_status()
        if self.parent:
            self.parent.refresh_scanned_cache()
        self.session.open(
            MessageBox,
            "Cleanup complete!\nDeleted %d M3U files and reset scanned feeds list." % deleted_m3u,
            MessageBox.TYPE_INFO,
            timeout=5
        )


# ============================================================
# Options Menu Box (Scaled HD/FHD, Live IP Display, 6 Actions)
# ============================================================
class PomBissOptionsBox(Screen):
    def __init__(self, session, title="PomBiss Options", list=None, **kwargs):
        f = 1.0 if FULLHD else 0.667

        def sc(n):
            return max(1, int(round(n * f)))

        def lab(name, x, y, w, h, font, color="#ffffff", halign="left", bg=None):
            trans = ('0" backgroundColor="%s' % bg) if bg else "1"
            return (
                '<widget name="%s" position="%d,%d" size="%d,%d" '
                'font="Regular;%d" transparent="%s" foregroundColor="%s" '
                'halign="%s" valign="center" />'
            ) % (name, sc(x), sc(y), sc(w), sc(h), sc(font), trans, color, halign)

        parts = [
            '<screen name="PomBissOptionsBox" position="center,center" '
            'size="%d,%d" title="PomBiss Options" flags="wfNoBorder" '
            'backgroundColor="#2b323a">' % (sc(945), sc(850)),
            '<widget name="pb_bg" position="%d,%d" size="%d,%d" '
            'font="Regular;1" transparent="0" backgroundColor="#0b0d10" />'
            % (sc(6), sc(6), sc(933), sc(838)),
            '<widget name="pb_listbg" position="%d,%d" size="%d,%d" '
            'font="Regular;1" transparent="0" backgroundColor="#12161a" />'
            % (sc(23), sc(75), sc(899), sc(755)),
            lab("pb_head", 28, 16, 860, 52, 36),
            '<widget name="list" position="%d,%d" size="%d,%d" '
            'itemHeight="%d" font="Regular;%d" scrollbarMode="showNever" '
            'transparent="1" foregroundColor="#ffffff" '
            'backgroundColorSelected="#0b5ea8" '
            'foregroundColorSelected="#ffffff" />'
            % (sc(43), sc(84), sc(860), sc(420), sc(52), sc(30)),
            '<widget name="pb_line" position="%d,%d" size="%d,%d" '
            'font="Regular;1" transparent="0" backgroundColor="#00aaff" />'
            % (sc(43), sc(530), sc(860), max(2, sc(3))),
            lab("pb_title", 23, 542, 899, 44, 32, "#1e90d6", "center"),
            lab("pb_dev", 23, 588, 899, 30, 22, "#8b5cf6", "center"),
            lab("pb_join", 23, 622, 440, 30, 22, "#b0b8c8", "right"),
            lab("pb_link", 473, 622, 440, 30, 22, "#3b82f6", "left"),
            '<widget name="pb_web_border" position="%d,%d" size="%d,%d" '
            'font="Regular;1" transparent="0" backgroundColor="#f5a623" />'
            % (sc(170), sc(668), sc(606), sc(48)),
            lab("pb_web", 172, 670, 602, 44, 24, "#f5a623", "center", bg="#000000"),
            lab("pb_keys", 23, 785, 899, 36, 20, "#8a929c", "right"),
            "</screen>",
        ]
        self.skin = "".join(parts)
        Screen.__init__(self, session)

        live_ip = _get_receiver_ip()
        self["pb_bg"] = Label("")
        self["pb_listbg"] = Label("")
        self["pb_head"] = Label(title)
        self["pb_line"] = Label("")
        self["pb_title"] = Label("PomBiss Panel v%s" % updater.get_version())
        self["pb_dev"] = Label("Developed by @Shr776")
        self["pb_join"] = Label("Join our Telegram Channel:")
        self["pb_link"] = Label("https://t.me/VuSolo")
        self["pb_web_border"] = Label("")
        self["pb_web"] = Label("Web Access: http://%s:%d" % (live_ip, PANEL_PORT))
        self["pb_keys"] = Label("1-6 / OK: Select    EXIT: Close")

        self.pb_items = list or []
        from Components.MenuList import MenuList
        from Components.MultiContent import MultiContentEntryText
        from enigma import (
            eListboxPythonMultiContent, gFont,
            RT_HALIGN_LEFT, RT_HALIGN_CENTER, RT_VALIGN_CENTER
        )

        ih = sc(52)
        entries = []
        for i, it in enumerate(self.pb_items):
            entries.append([
                it,
                MultiContentEntryText(
                    pos=(sc(14), 0), size=(sc(50), ih), font=0,
                    flags=RT_HALIGN_CENTER | RT_VALIGN_CENTER,
                    text=str(i + 1), color=0xf5a623),
                MultiContentEntryText(
                    pos=(sc(80), 0), size=(sc(760), ih), font=0,
                    flags=RT_HALIGN_LEFT | RT_VALIGN_CENTER,
                    text=it[0]),
            ])
        menulist = MenuList(entries, content=eListboxPythonMultiContent)
        menulist.l.setFont(0, gFont("Regular", sc(28)))
        menulist.l.setItemHeight(ih)
        self["list"] = menulist

        self["actions"] = ActionMap(
            ["OkCancelActions", "DirectionActions", "NumberActions"],
            {
                "ok": self.okPressed,
                "cancel": self.cancelPressed,
                "up": self["list"].up,
                "down": self["list"].down,
                "1": lambda: self.numberPressed(0),
                "2": lambda: self.numberPressed(1),
                "3": lambda: self.numberPressed(2),
                "4": lambda: self.numberPressed(3),
                "5": lambda: self.numberPressed(4),
                "6": lambda: self.numberPressed(5),
            },
            -1
        )

    def okPressed(self):
        idx = self["list"].getSelectionIndex()
        if 0 <= idx < len(self.pb_items):
            self.close(self.pb_items[idx])
        else:
            self.close(None)

    def numberPressed(self, idx):
        if 0 <= idx < len(self.pb_items):
            self.close(self.pb_items[idx])

    def cancelPressed(self):
        self.close(None)


# ============================================================
# Color Themes
# ============================================================
THEME_FILE = "/etc/enigma2/pombiss_theme"
THEMES = [
    ("blue",      "Ocean Blue",    "bg_panel.png",           0x00d8ff, 0x0f3f9c, 0x00ff88, 0x00ffff, (0x4da3ff, 0xff3b4e, 0x00f07f)),
    ("crimson",   "Crimson",       "bg_panel_crimson.png",   0xff5c8a, 0x6b1236, 0xffb0c8, 0xff6f9c, (0x6db6ff, 0xff8494, 0x00f07f)),
    ("turquoise", "Turquoise",     "bg_panel_turquoise.png", 0x33f0d8, 0x0b5560, 0x7ff5e0, 0x33f0d8, (0x7cc4ff, 0xff4d5e, 0x00f07f)),
    ("jade",      "Jade Green",    "bg_panel_jade.png",      0x3ff0a0, 0x0c5a42, 0xa6ffd0, 0x3ff0a0, (0x4da3ff, 0xff4d5e, 0x9dffc8)),
    ("violet",    "Violet",        "bg_panel_violet.png",    0xb97bff, 0x43287f, 0xd8b4ff, 0xb97bff, (0x8ec5ff, 0xff5a6a, 0x00f07f)),
    ("gold",      "Amber Gold",    "bg_panel_gold.png",      0xffc83d, 0x6b4a0a, 0xffe08a, 0xffc83d, (0x7cc4ff, 0xff8a80, 0x00f07f)),
    ("sunset",    "Sunset Orange", "bg_panel_sunset.png",    0xff8a3d, 0x7a2a0c, 0xffb98a, 0xff8a3d, (0x7cc4ff, 0xffa0a8, 0x00f07f)),
    ("rose",      "Rose Pink",     "bg_panel_rose.png",      0xff6fc8, 0x6b1250, 0xffb3e6, 0xff6fc8, (0x7cc4ff, 0xffa3a8, 0x00f07f)),
    ("graphite",  "Graphite",      "bg_panel_graphite.png",  0xdfe7f2, 0x3b4352, 0xcfd8e6, 0xe6edf7, (0x7cc4ff, 0xff5a6a, 0x00f07f)),
    ("lime",      "Lime Neon",     "bg_panel_lime.png",      0xb6f23d, 0x44610f, 0xdcff8a, 0xb6f23d, (0x4da3ff, 0xff4d5e, 0xe4ff7a)),
]


def _theme_by_key(key):
    for t in THEMES:
        if t[0] == key:
            return t
    return THEMES[0]


def _theme_bg_path(theme):
    return os.path.join(plugin_dir, "picon", theme[2])


def available_themes():
    return [t for t in THEMES if os.path.exists(_theme_bg_path(t))]


def load_saved_theme():
    try:
        with open(THEME_FILE, "r") as f:
            key = f.read().strip()
        t = _theme_by_key(key)
        if os.path.exists(_theme_bg_path(t)):
            return t
    except Exception:
        pass
    return THEMES[0]


def save_theme(key):
    try:
        with open(THEME_FILE, "w") as f:
            f.write(key)
    except Exception as e:
        log_debug("theme save error: %s" % str(e))


# ============================================================
# MAIN SCREEN - POMBISS LIST v10.0
# ============================================================
class PomBissList(Screen):
    PLUGIN_VERSION = updater.get_version()

    skinL = '''
<screen name="PomBissList" position="center,center" size="1920,1080" title="PomBiss" flags="wfNoBorder" backgroundColor="#0a0a1a">
    <widget name="bg_main" position="0,0" size="1920,1080" pixmap="''' + plugin_dir + '''/picon/bg_panel.png" alphatest="off" zPosition="-10" />
    <widget source="global.CurrentTime" render="Label" position="1197,20" size="207,76" font="''' + POM_CLOCK_FONT + ''';72" transparent="1" foregroundColor="#e8f1f8" halign="right" valign="center" zPosition="3" noWrap="1">
        <convert type="ClockToText">Format:%H:</convert>
    </widget>
    <widget source="global.CurrentTime" render="Label" position="1404,20" size="150,76" font="''' + POM_CLOCK_FONT + ''';72" transparent="1" foregroundColor="#ff5f1f" halign="left" valign="center" zPosition="3" noWrap="1">
        <convert type="ClockToText">Format:%M</convert>
    </widget>
    <widget source="global.CurrentTime" render="Label" position="1195,88" size="400,40" font="''' + POM_CLOCK_FONT + ''';22" transparent="1" foregroundColor="#00ffff" halign="center" valign="center">
        <convert type="ClockToText">Format:%A, %d %B %Y</convert>
    </widget>

    <ePixmap name="title_logo" position="340,16" size="200,80" pixmap="''' + plugin_dir + '''/picon/PomBiss_logo.png" alphatest="on" zPosition="1" />
    <widget name="version_label" position="50,100" size="780,40" font="''' + POM_CLOCK_FONT + ''';28" transparent="1" foregroundColor="#00ffff" halign="center" valign="center" />

    <widget name="list_header" position="60,145" size="200,40" font="''' + POM_CLOCK_FONT + ''';22" transparent="1" foregroundColor="#00ff88" halign="left" valign="center" />
    <widget name="feed_count" position="265,145" size="240,40" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffaa00" halign="center" valign="center" />
    <widget name="header_text" position="510,145" size="310,40" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#00ffff" halign="right" valign="center" />

    <widget name="sel_frame" position="53,193" size="774,59" font="Regular;1" transparent="0" backgroundColor="#00d8ff" zPosition="-3" />
    <widget name="sel_fill" position="56,196" size="768,53" font="Regular;1" transparent="0" backgroundColor="#0f3f9c" zPosition="-2" />

    <widget name="feed_num_1" position="65,195" size="70,55" font="''' + POM_CLOCK_FONT + ''';27" transparent="1" foregroundColor="#ffff00" halign="left" valign="center" zPosition="1" />
    <widget name="feed_sat_1" position="138,195" size="140,55" font="''' + POM_CLOCK_FONT + ''';30" transparent="1" foregroundColor="#00ff00" halign="center" valign="center" zPosition="1" />
    <widget name="feed_type_1" position="283,195" size="64,55" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffffff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_freq_1" position="348,195" size="170,55" font="''' + POM_CLOCK_FONT + ''';19" transparent="1" foregroundColor="#00bfff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_id_1" position="520,195" size="300,55" font="''' + POM_CLOCK_FONT + ''';18" transparent="1" foregroundColor="#ffff00" halign="center" valign="center" zPosition="1" />

    <widget name="feed_num_2" position="65,255" size="70,55" font="''' + POM_CLOCK_FONT + ''';27" transparent="1" foregroundColor="#ffff00" halign="left" valign="center" zPosition="1" />
    <widget name="feed_sat_2" position="138,255" size="140,55" font="''' + POM_CLOCK_FONT + ''';30" transparent="1" foregroundColor="#00ff00" halign="center" valign="center" zPosition="1" />
    <widget name="feed_type_2" position="283,255" size="64,55" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffffff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_freq_2" position="348,255" size="170,55" font="''' + POM_CLOCK_FONT + ''';19" transparent="1" foregroundColor="#00bfff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_id_2" position="520,255" size="300,55" font="''' + POM_CLOCK_FONT + ''';18" transparent="1" foregroundColor="#ffff00" halign="center" valign="center" zPosition="1" />

    <widget name="feed_num_3" position="65,315" size="70,55" font="''' + POM_CLOCK_FONT + ''';27" transparent="1" foregroundColor="#ffff00" halign="left" valign="center" zPosition="1" />
    <widget name="feed_sat_3" position="138,315" size="140,55" font="''' + POM_CLOCK_FONT + ''';30" transparent="1" foregroundColor="#00ff00" halign="center" valign="center" zPosition="1" />
    <widget name="feed_type_3" position="283,315" size="64,55" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffffff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_freq_3" position="348,315" size="170,55" font="''' + POM_CLOCK_FONT + ''';19" transparent="1" foregroundColor="#00bfff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_id_3" position="520,315" size="300,55" font="''' + POM_CLOCK_FONT + ''';18" transparent="1" foregroundColor="#ffff00" halign="center" valign="center" zPosition="1" />

    <widget name="feed_num_4" position="65,375" size="70,55" font="''' + POM_CLOCK_FONT + ''';27" transparent="1" foregroundColor="#ffff00" halign="left" valign="center" zPosition="1" />
    <widget name="feed_sat_4" position="138,375" size="140,55" font="''' + POM_CLOCK_FONT + ''';30" transparent="1" foregroundColor="#00ff00" halign="center" valign="center" zPosition="1" />
    <widget name="feed_type_4" position="283,375" size="64,55" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffffff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_freq_4" position="348,375" size="170,55" font="''' + POM_CLOCK_FONT + ''';19" transparent="1" foregroundColor="#00bfff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_id_4" position="520,375" size="300,55" font="''' + POM_CLOCK_FONT + ''';18" transparent="1" foregroundColor="#ffff00" halign="center" valign="center" zPosition="1" />

    <widget name="feed_num_5" position="65,435" size="70,55" font="''' + POM_CLOCK_FONT + ''';27" transparent="1" foregroundColor="#ffff00" halign="left" valign="center" zPosition="1" />
    <widget name="feed_sat_5" position="138,435" size="140,55" font="''' + POM_CLOCK_FONT + ''';30" transparent="1" foregroundColor="#00ff00" halign="center" valign="center" zPosition="1" />
    <widget name="feed_type_5" position="283,435" size="64,55" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffffff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_freq_5" position="348,435" size="170,55" font="''' + POM_CLOCK_FONT + ''';19" transparent="1" foregroundColor="#00bfff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_id_5" position="520,435" size="300,55" font="''' + POM_CLOCK_FONT + ''';18" transparent="1" foregroundColor="#ffff00" halign="center" valign="center" zPosition="1" />

    <widget name="feed_num_6" position="65,495" size="70,55" font="''' + POM_CLOCK_FONT + ''';27" transparent="1" foregroundColor="#ffff00" halign="left" valign="center" zPosition="1" />
    <widget name="feed_sat_6" position="138,495" size="140,55" font="''' + POM_CLOCK_FONT + ''';30" transparent="1" foregroundColor="#00ff00" halign="center" valign="center" zPosition="1" />
    <widget name="feed_type_6" position="283,495" size="64,55" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffffff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_freq_6" position="348,495" size="170,55" font="''' + POM_CLOCK_FONT + ''';19" transparent="1" foregroundColor="#00bfff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_id_6" position="520,495" size="300,55" font="''' + POM_CLOCK_FONT + ''';18" transparent="1" foregroundColor="#ffff00" halign="center" valign="center" zPosition="1" />

    <widget name="feed_num_7" position="65,555" size="70,55" font="''' + POM_CLOCK_FONT + ''';27" transparent="1" foregroundColor="#ffff00" halign="left" valign="center" zPosition="1" />
    <widget name="feed_sat_7" position="138,555" size="140,55" font="''' + POM_CLOCK_FONT + ''';30" transparent="1" foregroundColor="#00ff00" halign="center" valign="center" zPosition="1" />
    <widget name="feed_type_7" position="283,555" size="64,55" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffffff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_freq_7" position="348,555" size="170,55" font="''' + POM_CLOCK_FONT + ''';19" transparent="1" foregroundColor="#00bfff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_id_7" position="520,555" size="300,55" font="''' + POM_CLOCK_FONT + ''';18" transparent="1" foregroundColor="#ffff00" halign="center" valign="center" zPosition="1" />

    <widget name="feed_num_8" position="65,615" size="70,55" font="''' + POM_CLOCK_FONT + ''';27" transparent="1" foregroundColor="#ffff00" halign="left" valign="center" zPosition="1" />
    <widget name="feed_sat_8" position="138,615" size="140,55" font="''' + POM_CLOCK_FONT + ''';30" transparent="1" foregroundColor="#00ff00" halign="center" valign="center" zPosition="1" />
    <widget name="feed_type_8" position="283,615" size="64,55" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffffff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_freq_8" position="348,615" size="170,55" font="''' + POM_CLOCK_FONT + ''';19" transparent="1" foregroundColor="#00bfff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_id_8" position="520,615" size="300,55" font="''' + POM_CLOCK_FONT + ''';18" transparent="1" foregroundColor="#ffff00" halign="center" valign="center" zPosition="1" />

    <widget name="feed_num_9" position="65,675" size="70,55" font="''' + POM_CLOCK_FONT + ''';27" transparent="1" foregroundColor="#ffff00" halign="left" valign="center" zPosition="1" />
    <widget name="feed_sat_9" position="138,675" size="140,55" font="''' + POM_CLOCK_FONT + ''';30" transparent="1" foregroundColor="#00ff00" halign="center" valign="center" zPosition="1" />
    <widget name="feed_type_9" position="283,675" size="64,55" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffffff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_freq_9" position="348,675" size="170,55" font="''' + POM_CLOCK_FONT + ''';19" transparent="1" foregroundColor="#00bfff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_id_9" position="520,675" size="300,55" font="''' + POM_CLOCK_FONT + ''';18" transparent="1" foregroundColor="#ffff00" halign="center" valign="center" zPosition="1" />

    <widget name="feed_num_10" position="65,735" size="70,55" font="''' + POM_CLOCK_FONT + ''';27" transparent="1" foregroundColor="#ffff00" halign="left" valign="center" zPosition="1" />
    <widget name="feed_sat_10" position="138,735" size="140,55" font="''' + POM_CLOCK_FONT + ''';30" transparent="1" foregroundColor="#00ff00" halign="center" valign="center" zPosition="1" />
    <widget name="feed_type_10" position="283,735" size="64,55" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffffff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_freq_10" position="348,735" size="170,55" font="''' + POM_CLOCK_FONT + ''';19" transparent="1" foregroundColor="#00bfff" halign="left" valign="center" zPosition="1" />
    <widget name="feed_id_10" position="520,735" size="300,55" font="''' + POM_CLOCK_FONT + ''';18" transparent="1" foregroundColor="#ffff00" halign="center" valign="center" zPosition="1" />

    <widget name="page_counter" position="50,798" size="780,50" font="''' + POM_CLOCK_FONT + ''';30" transparent="1" foregroundColor="#ffff00" halign="center" valign="center" />

    <widget name="btn_red_bg" position="50,895" size="140,60" font="Regular;1" transparent="0" backgroundColor="#ff0000" />
    <widget name="key_red" position="50,895" size="140,60" font="Regular;22" transparent="1" foregroundColor="#000000" halign="center" valign="center" />
    <widget name="btn_green_bg" position="200,895" size="140,60" font="Regular;1" transparent="0" backgroundColor="#00ff00" />
    <widget name="key_green" position="200,895" size="140,60" font="Regular;22" transparent="1" foregroundColor="#000000" halign="center" valign="center" />
    <widget name="btn_yellow_bg" position="350,895" size="140,60" font="Regular;1" transparent="0" backgroundColor="#ffff00" />
    <widget name="key_yellow" position="350,895" size="140,60" font="Regular;22" transparent="1" foregroundColor="#000000" halign="center" valign="center" />
    <widget name="btn_blue_bg" position="500,895" size="140,60" font="Regular;1" transparent="0" backgroundColor="#00ccff" />
    <widget name="key_blue" position="500,895" size="140,60" font="Regular;22" transparent="1" foregroundColor="#000000" halign="center" valign="center" />
    <widget name="btn_m3u_bg" position="650,895" size="140,60" font="Regular;1" transparent="0" backgroundColor="#9933ff" />
    <widget name="key_m3u" position="650,895" size="140,60" font="Regular;20" transparent="1" foregroundColor="#ffffff" halign="center" valign="center" />

    <widget name="feed_update_status" position="55,978" size="770,28" font="''' + POM_CLOCK_FONT + ''';22" transparent="1" foregroundColor="#e8f1f8" halign="center" valign="center" zPosition="2" noWrap="1" />

    <widget source="session.VideoPicture" render="Pig" position="970,140" size="800,450" zPosition="30" backgroundColor="transparent" />
    <widget name="preview_border_top" position="970,138" size="800,3" font="Regular;1" transparent="0" backgroundColor="#00aaff" zPosition="31" />
    <widget name="preview_border_bot" position="970,590" size="800,3" font="Regular;1" transparent="0" backgroundColor="#00aaff" zPosition="31" />
    <widget name="preview_border_left" position="967,138" size="3,456" font="Regular;1" transparent="0" backgroundColor="#00aaff" zPosition="31" />
    <widget name="preview_border_right" position="1767,138" size="3,456" font="Regular;1" transparent="0" backgroundColor="#00aaff" zPosition="31" />

    <widget name="label_category" position="997,633" size="750,35" font="''' + POM_CLOCK_FONT + ''';17" transparent="1" foregroundColor="#ffffff" halign="center" valign="center" zPosition="1" />
    <widget name="label_satellite" position="860,699" size="1010,35" font="''' + POM_CLOCK_FONT + ''';28" transparent="1" foregroundColor="#ffffff" halign="center" valign="center" zPosition="1" />
    <widget name="label_frequency" position="860,750" size="1010,35" font="''' + POM_CLOCK_FONT + ''';28" transparent="1" foregroundColor="#ffffff" halign="center" valign="center" zPosition="1" />
    <widget name="label_id" position="860,801" size="1010,35" font="''' + POM_CLOCK_FONT + ''';28" transparent="1" foregroundColor="#ffffff" halign="center" valign="center" zPosition="1" />
    <widget name="label_cw" position="860,851" size="1010,35" font="''' + POM_CLOCK_FONT + ''';28" transparent="1" foregroundColor="#ffffff" halign="center" valign="center" zPosition="1" />
    <widget name="label_datetime" position="860,927" size="1010,25" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#94a3b8" halign="center" valign="center" zPosition="1" />

    <widget name="cb_l1a" position="988,970" size="372,26" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#00e5ff" halign="left" valign="center" zPosition="1" />
    <widget name="cb_l1b" position="1388,970" size="372,26" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#00e5ff" halign="left" valign="center" zPosition="1" />
    <widget name="cb_l2a" position="988,997" size="372,26" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffaa00" halign="left" valign="center" zPosition="1" />
    <widget name="cb_l2b" position="1388,997" size="372,26" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ffaa00" halign="left" valign="center" zPosition="1" />
    <widget name="cb_l3a" position="988,1024" size="372,26" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#ff4d5e" halign="left" valign="center" zPosition="1" />
    <widget name="cb_l3b" position="1388,1024" size="372,26" font="''' + POM_CLOCK_FONT + ''';20" transparent="1" foregroundColor="#e8f1f8" halign="left" valign="center" zPosition="1" />

    <widget name="nav_help" position="40,1025" size="800,40" font="Regular;18" transparent="1" foregroundColor="#dddddd" halign="center" valign="center" zPosition="1" />
</screen>'''

    def __init__(self, session):
        _t = load_saved_theme()
        raw_themed_skin = self.skinL.replace("/picon/bg_panel.png", "/picon/" + _t[2])
        self.skin = _scale_skin(raw_themed_skin)
        Screen.__init__(self, session)
        self.session = session

        global _pombiss_list_instance
        _pombiss_list_instance = self

        self._closed = False
        self._downloading = False
        self.allfeeds = []
        self.master_feeds = []
        self.filter_spec = None
        self.my_sat_positions = signalfinder.get_configured_sat_positions()
        self.scanned_freqs = set()
        self.refresh_scanned_cache()

        self.theme = _t
        self.row_colors = self.theme[7]
        self.current_index = 0
        self.page_start = 0
        self.feeds_per_page = 10

        self["myActionsMap"] = ActionMap(
            [
                "DirectionActions", "ColorActions", "OkCancelActions",
                "MenuActions", "HelpActions", "NumberActions",
                "InfobarEPGActions", "ChannelSelectBaseActions"
            ],
            {
                "up": self.keyUp,
                "down": self.keyDown,
                "left": self.keyLeft,
                "right": self.keyRight,
                "nextBouquet": self.keyRight,
                "prevBouquet": self.keyLeft,
                "ok": self.feedscanall,
                "green": self.feedscanall,
                "blue": self.clear_keys,
                "yellow": self.update_plugin,
                "0": self.m3u_manager,
                "showEventInfo": self.open_qr_for_current,
                "displayHelp": self.open_qr_for_current,
                "5": self.download_feeds,
                "1": self.quick_filter_my_sats,
                "red": self.cancel,
                "cancel": self.cancel,
                "menu": self.open_menu,
            },
            -1
        )

        self["list_header"] = Label("FEED LIST")
        self["feed_count"] = Label("")
        self["header_text"] = Label("PomBiss Feed Viewer")
        self["page_counter"] = Label("[1/1]")
        self["cb_l1a"] = Label("Developer: @Shr776")
        self["cb_l1b"] = Label("Main Channel: @VuSolo")
        self["cb_l2a"] = Label("Support: @PomSat")
        self["cb_l2b"] = Label("Feed: @PomFeed / @FeedHunter")
        self["cb_l3a"] = Label("YouTube: @VUSOLO")
        self["cb_l3b"] = Label("Web: http://%s:%d" % (_get_receiver_ip(), PANEL_PORT))
        self["version_label"] = Label("PomBiss Plugin v%s" % self.PLUGIN_VERSION)

        self["title_logo"] = Pixmap()
        self["bg_main"] = Pixmap()
        self["sel_frame"] = Label("")
        self["sel_fill"] = Label("")

        for i in range(1, 11):
            self["feed_num_%d" % i] = Label("")
            self["feed_sat_%d" % i] = Label("")
            self["feed_type_%d" % i] = Label("")
            self["feed_freq_%d" % i] = Label("")
            self["feed_id_%d" % i] = Label("")

        self["label_category"] = Label("")
        self["label_satellite"] = Label("")
        self["label_frequency"] = Label("")
        self["label_id"] = Label("")
        self["label_cw"] = Label("")
        self["label_datetime"] = Label("")

        for b in ("btn_red_bg", "btn_green_bg", "btn_yellow_bg", "btn_blue_bg", "btn_m3u_bg"):
            self[b] = Label("")

        self["key_red"] = Label("EXIT")
        self["key_green"] = Label("SCAN")
        self["key_yellow"] = Label("Update")
        self["key_blue"] = Label("Clear")
        self["key_m3u"] = Label("0: M3U")

        self["feed_update_status"] = Label("Checking feed update time...")
        self._feed_last_commit_epoch = None
        self._feed_status_timer = eTimer()
        self._feed_commit_poll_timer = eTimer()

        self["nav_help"] = Label("OK: Scan | 0: M3U | INFO/HELP: QR Stream | 1: My Sats | MENU: Options")

        for line in ("preview_border_top", "preview_border_bot", "preview_border_left", "preview_border_right"):
            self[line] = Label("")

        check_and_auto_cleanup()
        self._load_cached_feeds_if_any()

        self.onLayoutFinish.append(self.apply_saved_theme)
        self.onLayoutFinish.append(self.download_feeds)
        self.onLayoutFinish.append(self.start_feed_update_status)
        self.onClose.append(self._on_screen_close)

    def _on_screen_close(self):
        self._closed = True
        signalfinder.stop_timer(self._feed_status_timer)
        signalfinder.stop_timer(self._feed_commit_poll_timer)

    def refresh_scanned_cache(self):
        self.scanned_freqs = set()
        spath = _services_path()
        try:
            if os.path.exists(spath):
                with open(spath, "r") as f:
                    data = json.load(f)
                for _, item in data.items():
                    fr = str(item.get("freq", "")).strip()
                    sr = str(item.get("sr", "")).strip()
                    if fr:
                        self.scanned_freqs.add("%s_%s" % (fr, sr))
        except Exception:
            pass

    def _load_cached_feeds_if_any(self):
        try:
            if os.path.exists(FEEDS_CACHE_FILE):
                with open(FEEDS_CACHE_FILE, "rb") as f:
                    text = f.read().decode("utf-8", "ignore")
                lines = [line.strip() for line in text.splitlines() if line.strip()]
                if lines:
                    self.master_feeds = lines
                    self._apply_filter(None)
        except Exception:
            pass

    def start_feed_update_status(self):
        self.refresh_feed_commit_time()
        signalfinder.start_timer(self._feed_status_timer, FEED_STATUS_REFRESH_MS, False, self.update_feed_status_text)
        signalfinder.start_timer(self._feed_commit_poll_timer, FEED_COMMIT_POLL_MS, False, self.refresh_feed_commit_time)

    def refresh_feed_commit_time(self):
        state = {"done": False, "epoch": None}

        def worker():
            code, text, _ = _http_get(
                FEEDS_COMMITS_URL,
                headers={"Accept": "application/vnd.github+json"},
                timeout=7
            )
            if code == 200 and text:
                try:
                    commits = json.loads(text)
                    if isinstance(commits, list) and commits:
                        cinfo = commits[0].get("commit", {})
                        dinfo = cinfo.get("committer") or cinfo.get("author") or {}
                        dtext = dinfo.get("date", "")
                        if dtext:
                            utc_tuple = datetime.strptime(dtext[:19], "%Y-%m-%dT%H:%M:%S").timetuple()
                            state["epoch"] = calendar.timegm(utc_tuple)
                except Exception as e:
                    log_debug("commit parse error: %s" % str(e))
            state["done"] = True

        th = threading.Thread(target=worker)
        th.daemon = True
        th.start()

        poll_t = eTimer()

        def finish():
            if not state["done"]:
                return
            signalfinder.stop_timer(poll_t)
            if self._closed:
                return
            if state["epoch"]:
                prev = self._feed_last_commit_epoch
                self._feed_last_commit_epoch = state["epoch"]
                if prev is not None and state["epoch"] > prev:
                    self.download_feeds()
            elif self._feed_last_commit_epoch is None and os.path.exists(FEEDS_CACHE_FILE):
                self._feed_last_commit_epoch = int(os.path.getmtime(FEEDS_CACHE_FILE))
            self.update_feed_status_text()

        signalfinder.start_timer(poll_t, 200, False, finish)

    def update_feed_status_text(self):
        if self._closed:
            return
        try:
            if not self._feed_last_commit_epoch:
                text = "Feed update time: checking GitHub..."
            else:
                updated_text = datetime.fromtimestamp(self._feed_last_commit_epoch).strftime("%H:%M")
                elapsed = max(0, int(time.time() - self._feed_last_commit_epoch))
                if elapsed >= FEED_UPDATE_INTERVAL:
                    next_text = "Waiting for new feed publication..."
                else:
                    minutes = ((FEED_UPDATE_INTERVAL - elapsed) + 59) // 60
                    next_text = "Next hourly update in %d min" % minutes
                text = "Updated: %s  |  %s" % (updated_text, next_text)
            self["feed_update_status"].setText(text)
        except Exception:
            pass

    def download_feeds(self):
        if self._downloading:
            return
        self._downloading = True
        if not self.master_feeds:
            self["label_category"].setText(_("Downloading live feeds..."))

        state = {"done": False, "code": 0, "text": None}

        def worker():
            code, text, _ = _http_get(FEEDS_URL, timeout=12)
            state["code"] = code
            state["text"] = text
            state["done"] = True

        th = threading.Thread(target=worker)
        th.daemon = True
        th.start()

        poll_t = eTimer()

        def finish():
            if not state["done"]:
                return
            signalfinder.stop_timer(poll_t)
            self._downloading = False
            if self._closed:
                return

            if state["code"] != 200 or not state["text"]:
                if not self.master_feeds:
                    self["label_category"].setText(_("Network Error (HTTP %s)") % state["code"])
                return

            lines = [line.strip() for line in state["text"].splitlines() if line.strip()]
            if not lines:
                self["label_category"].setText(_("No active feeds right now"))
                return

            def get_datetime_key(line):
                parts = line.split("=", 8)
                return parts[8].strip() if len(parts) > 8 else ""

            lines.sort(key=get_datetime_key, reverse=True)
            self.master_feeds = lines
            try:
                with open(FEEDS_CACHE_FILE, "wb") as cf:
                    cf.write("\n".join(lines).encode("utf-8"))
            except Exception:
                pass

            self.refresh_scanned_cache()
            if not self._apply_filter(self.filter_spec):
                self._apply_filter(None)

        signalfinder.start_timer(poll_t, 150, False, finish)

    def open_menu(self):
        menu_list = [
            ("Filter / Search Feeds", "filter"),
            ("M3U & TV Bouquet Manager", "m3u"),
            ("Mobile Web & Stream QR Code", "qr"),
            ("Theme / Colors", "theme"),
            ("Refresh Feeds Now", "refresh"),
            ("Contact Us", "contact"),
        ]
        self.session.openWithCallback(
            self._menu_callback,
            PomBissOptionsBox,
            title="PomBiss v%s Options" % self.PLUGIN_VERSION,
            list=menu_list
        )

    def _menu_callback(self, answer):
        if not answer:
            return
        choice = answer[1]
        if choice == "filter":
            self.open_filter_menu()
        elif choice == "m3u":
            self.m3u_manager()
        elif choice == "qr":
            self.open_qr_for_current()
        elif choice == "theme":
            self.open_theme_menu()
        elif choice == "refresh":
            self.download_feeds()
        elif choice == "contact":
            self.session.open(PomBissContactScreen)

    def m3u_manager(self):
        self.session.open(PomBissM3UManager, parent=self)

    def open_qr_for_current(self):
        stream_url = None
        stream_title = None
        feed = self._parse_current_feed()
        spath = _services_path()
        if feed and os.path.exists(spath):
            try:
                with open(spath, "r") as f:
                    services = json.load(f)
                for _, item in services.items():
                    if str(item.get("freq", "")) == str(feed.get("freq", "")):
                        sref = str(item.get("service_ref", "")).strip()
                        if sref:
                            ip = _get_receiver_ip()
                            stream_url = _stream_url_for_service_ref(ip, sref)
                            stream_title = item.get("display_name") or feed.get("feed_id") or feed.get("name")
                            break
            except Exception:
                pass
        self.session.open(PomBissQRScreen, stream_url=stream_url, stream_title=stream_title)

    def _is_line_receivable(self, line):
        if not self.my_sat_positions:
            return False
        parts = line.split("=", 8)
        fp = parts[0].split() if parts else []
        pos_str = fp[0] if fp else ""
        orb = signalfinder.position_to_int(pos_str)
        return orb in self.my_sat_positions

    def _is_line_scanned(self, line):
        parts = line.split("=", 8)
        fp = parts[0].split() if parts else []
        freq = fp[1] if len(fp) > 1 else ""
        sr = fp[3] if len(fp) > 3 else ""
        return ("%s_%s" % (freq, sr)) in self.scanned_freqs

    def update_list(self):
        if not self.allfeeds:
            for i in range(1, 11):
                for col_name in ("num", "sat", "type", "freq", "id"):
                    self["feed_%s_%d" % (col_name, i)].setText("")
            self["sel_frame"].hide()
            self["sel_fill"].hide()
            return

        total = len(self.allfeeds)
        page_num = (self.page_start // self.feeds_per_page) + 1
        total_pages = (total + self.feeds_per_page - 1) // self.feeds_per_page
        self["page_counter"].setText("[%d/%d]" % (page_num, total_pages))

        f = 1.0 if FULLHD else 0.667
        try:
            slot = self.current_index - self.page_start
            if 0 <= slot < self.feeds_per_page:
                row_y = 195 + 60 * slot
                self["sel_frame"].instance.move(ePoint(int(round(53 * f)), int(round((row_y - 2) * f))))
                self["sel_fill"].instance.move(ePoint(int(round(56 * f)), int(round((row_y + 1) * f))))
                self["sel_frame"].show()
                self["sel_fill"].show()
            else:
                self["sel_frame"].hide()
                self["sel_fill"].hide()
        except Exception as e:
            log_debug("highlight move error: %s" % str(e))

        for i in range(1, 11):
            feed_idx = self.page_start + i - 1
            if feed_idx < total:
                line = self.allfeeds[feed_idx]
                parts = [p.strip() for p in line.split("=", 8)]
                while len(parts) < 9:
                    parts.append("")
                freq_parts = parts[0].split() if parts else []
                pos = freq_parts[0] if len(freq_parts) > 0 else ""
                freq = freq_parts[1] if len(freq_parts) > 1 else ""
                pol = freq_parts[2] if len(freq_parts) > 2 else ""
                sr = freq_parts[3] if len(freq_parts) > 3 else ""
                sat_label = parts[3] if len(parts) > 3 else ""

                raw_id = parts[5] if len(parts) > 5 and parts[5] else (parts[4] if len(parts) > 4 else "")
                feed_id = _clean_feed_id(raw_id)
                if not feed_id and len(parts) > 2:
                    feed_id = parts[2][:28]

                if not sat_label or sat_label == "0":
                    sat_label = POSITION_FIX.get(pos, sat_label)
                short_sat = get_short_sat_name(sat_label, pos)

                feed_type = "4:2:2" if "4:2:2" in line else "4:2:0"
                if self._is_line_scanned(line):
                    feed_id = "* " + feed_id

                names = ("num", "sat", "type", "freq", "id")
                if feed_idx == self.current_index:
                    colors = (0xffff00, 0xa8d0ff, 0xffffff, 0xff8a95, 0x7dffb0)
                    num_text = ">[%d]" % (feed_idx + 1)
                else:
                    type_col = 0xffaa00 if feed_type == "4:2:2" else 0xffffff
                    colors = (0xffff00, self.row_colors[0], type_col, self.row_colors[1], self.row_colors[2])
                    num_text = " [%d]" % (feed_idx + 1)

                texts = (num_text, short_sat, feed_type, "%s %s %s" % (freq, pol, sr), feed_id)
                for n, col, txt in zip(names, colors, texts):
                    w = self["feed_%s_%d" % (n, i)]
                    try:
                        w.instance.setForegroundColor(gRGB(col))
                    except Exception:
                        pass
                    w.setText(txt)
            else:
                for col_name in ("num", "sat", "type", "freq", "id"):
                    self["feed_%s_%d" % (col_name, i)].setText("")

    def update_details(self):
        if not self.allfeeds or self.current_index >= len(self.allfeeds):
            return
        line = self.allfeeds[self.current_index]
        parts = [p.strip() for p in line.split("=", 8)]
        while len(parts) < 9:
            parts.append("")
        freq_parts = parts[0].split()
        pos = freq_parts[0] if len(freq_parts) > 0 else ""
        freq = freq_parts[1] if len(freq_parts) > 1 else ""
        pol = freq_parts[2] if len(freq_parts) > 2 else ""
        sr = freq_parts[3] if len(freq_parts) > 3 else ""

        cw_key = parts[1]
        title = parts[2]
        sat_label = parts[3]
        feed_id = _clean_feed_id(parts[5] or parts[4])
        feed_datetime = parts[8]

        if not sat_label or sat_label == "0":
            sat_label = POSITION_FIX.get(pos, sat_label)

        tuner_tag = "  [Tuner Ready]" if self._is_line_receivable(line) else ""
        ftype_tag = "4:2:2 (Stream/Mobile)" if "4:2:2" in line else "4:2:0 (TV Ready)"

        self["label_category"].setText("# %s  |  %s" % (title, ftype_tag))
        self["label_satellite"].setText("%s%s" % (sat_label, tuner_tag))
        self["label_frequency"].setText("Frequency: %s %s %s" % (freq, pol, sr))
        self["label_id"].setText("ID: %s" % (feed_id or "-"))
        self["label_cw"].setText("CW: %s" % (cw_key or "FTA"))
        self["label_datetime"].setText(feed_datetime)

    def keyUp(self):
        if self.current_index > 0:
            self.current_index -= 1
            if self.current_index < self.page_start:
                self.page_start -= self.feeds_per_page
            self.update_list()
            self.update_details()

    def keyDown(self):
        if self.current_index < len(self.allfeeds) - 1:
            self.current_index += 1
            if self.current_index >= self.page_start + self.feeds_per_page:
                self.page_start += self.feeds_per_page
            self.update_list()
            self.update_details()

    def keyLeft(self):
        if self.page_start >= self.feeds_per_page:
            self.page_start -= self.feeds_per_page
            self.current_index = self.page_start
            self.update_list()
            self.update_details()

    def keyRight(self):
        if self.page_start + self.feeds_per_page < len(self.allfeeds):
            self.page_start += self.feeds_per_page
            self.current_index = self.page_start
            self.update_list()
            self.update_details()

    def apply_saved_theme(self):
        self.apply_theme(self.theme[0], save=False)

    def apply_theme(self, key, save=True):
        t = _theme_by_key(key)
        if not os.path.exists(_theme_bg_path(t)):
            t = THEMES[0]
        self.theme = t
        self.row_colors = t[7]
        try:
            self["sel_frame"].instance.setBackgroundColor(gRGB(t[3]))
            self["sel_fill"].instance.setBackgroundColor(gRGB(t[4]))
            self["list_header"].instance.setForegroundColor(gRGB(t[5]))
            self["header_text"].instance.setForegroundColor(gRGB(t[6]))
            self["version_label"].instance.setForegroundColor(gRGB(t[6]))
        except Exception as e:
            log_debug("theme colors error: %s" % str(e))
        if save:
            save_theme(t[0])
        self.update_list()

    def open_theme_menu(self):
        items = []
        for t in available_themes():
            name = t[1] + ("   (current)" if t[0] == self.theme[0] else "")
            items.append((name, t[0]))
        if len(items) < 2:
            self.session.open(
                MessageBox,
                "Additional theme backgrounds not found in picon folder.",
                MessageBox.TYPE_INFO,
                timeout=4
            )
            return
        self.session.openWithCallback(self._theme_menu_cb, ChoiceBox, title="Select PomBiss Theme", list=items)

    def _theme_menu_cb(self, answer):
        if not answer or answer[1] == self.theme[0]:
            return
        save_theme(answer[1])
        _reopen_pombiss_list(self.session)
        self.close()

    def quick_filter_my_sats(self):
        if self.filter_spec == ("mysats", "My Sats"):
            self._apply_filter(None)
        else:
            if not self._apply_filter(("mysats", "My Sats")):
                self.session.open(
                    MessageBox,
                    "No active feeds match your configured tuner satellites right now.",
                    MessageBox.TYPE_INFO,
                    timeout=4
                )

    def _feed_fields(self, line):
        parts = [p.strip() for p in line.split("=", 8)]
        while len(parts) < 9:
            parts.append("")
        fp = parts[0].split()
        pos = fp[0] if fp else ""
        sat_label = parts[3]
        if not sat_label or sat_label == "0":
            sat_label = POSITION_FIX.get(pos, sat_label)
        short_sat = get_short_sat_name(sat_label, pos)
        ftype = "4:2:2" if "4:2:2" in line else "4:2:0"
        feed_id = _clean_feed_id(parts[5] or parts[4])
        text = ("%s %s %s %s" % (parts[2], feed_id, sat_label, parts[0])).lower()
        return short_sat, ftype, text

    def _match(self, line, spec):
        try:
            kind, val = spec
            if kind == "mysats":
                return self._is_line_receivable(line)
            if kind == "scanned":
                return self._is_line_scanned(line)
            short_sat, ftype, text = self._feed_fields(line)
            if kind == "sat":
                return short_sat == val
            if kind == "type":
                return ftype == val
            if kind == "text":
                return val.lower() in text
        except Exception:
            pass
        return False

    def _apply_filter(self, spec):
        master = self.master_feeds
        if spec is None:
            result = list(master)
        else:
            result = [line for line in master if self._match(line, spec)]
            if not result:
                return False
        self.filter_spec = spec
        self.allfeeds = result
        self.current_index = 0
        self.page_start = 0

        if spec is None:
            self["feed_count"].setText("[%d Feeds]" % len(master))
            self["header_text"].setText("PomBiss Feed Viewer")
        else:
            self["feed_count"].setText("[%d/%d Feeds]" % (len(result), len(master)))
            val = spec[1]
            if spec[0] == "text":
                val = '"%s"' % val[:14]
            self["header_text"].setText("Filter: %s" % val)

        self.update_list()
        self.update_details()
        return True

    def open_filter_menu(self):
        if not self.master_feeds:
            return
        self.refresh_scanned_cache()
        my_cnt = len([line for line in self.master_feeds if self._is_line_receivable(line)])
        sc_cnt = len([line for line in self.master_feeds if self._is_line_scanned(line)])

        items = [
            ("Show all feeds (%d)" % len(self.master_feeds), "all"),
            ("My Receivable Satellites (%d)" % my_cnt, "mysats"),
            ("Already Scanned Feeds (%d)" % sc_cnt, "scanned"),
            ("Filter by Satellite", "sat"),
            ("Filter by Video Type (4:2:0 / 4:2:2)", "type"),
            ("Search by Match / Feed Name", "text"),
        ]
        self.session.openWithCallback(self._filter_menu_cb, ChoiceBox, title="Filter / Search Feeds", list=items)

    def _filter_menu_cb(self, answer):
        if not answer:
            return
        choice = answer[1]
        if choice == "all":
            self._apply_filter(None)
        elif choice == "mysats":
            if not self._apply_filter(("mysats", "My Sats")):
                self.session.open(MessageBox, "No feeds on your configured tuner satellites.", MessageBox.TYPE_INFO, timeout=4)
        elif choice == "scanned":
            if not self._apply_filter(("scanned", "Scanned")):
                self.session.open(MessageBox, "No feeds from current list have been scanned yet.", MessageBox.TYPE_INFO, timeout=4)
        elif choice == "sat":
            counts = {}
            for line in self.master_feeds:
                sat = self._feed_fields(line)[0]
                counts[sat] = counts.get(sat, 0) + 1

            def sat_key(name):
                m = re.search(r"([\d\.]+)\s*([EW])", name, re.IGNORECASE)
                if not m:
                    return 9999.0
                try:
                    v = float(m.group(1))
                    return -v if m.group(2).upper() == "W" else v
                except Exception:
                    return 9999.0

            items = []
            for n, c in sorted(counts.items(), key=lambda kv: sat_key(kv[0])):
                items.append(("%s   (%d)" % (n, c), ("sat", n)))
            self.session.openWithCallback(self._filter_value_cb, ChoiceBox, title="Select Satellite", list=items)
        elif choice == "type":
            c420 = len([line for line in self.master_feeds if self._feed_fields(line)[1] == "4:2:0"])
            c422 = len(self.master_feeds) - c420
            items = [
                ("4:2:0 - Standard TV Ready   (%d)" % c420, ("type", "4:2:0")),
                ("4:2:2 - Mobile / PC Stream  (%d)" % c422, ("type", "4:2:2")),
            ]
            self.session.openWithCallback(self._filter_value_cb, ChoiceBox, title="Select Feed Type", list=items)
        elif choice == "text":
            try:
                from Screens.VirtualKeyBoard import VirtualKeyBoard
                self.session.openWithCallback(self._search_text_cb, VirtualKeyBoard, title="Search Feed / Event Name", text="")
            except Exception as e:
                log_debug("VirtualKeyBoard error: %s" % str(e))

    def _filter_value_cb(self, answer):
        if answer and not self._apply_filter(answer[1]):
            self.session.open(MessageBox, "No feeds match this filter.", MessageBox.TYPE_INFO, timeout=3)

    def _search_text_cb(self, text):
        if text and text.strip():
            if not self._apply_filter(("text", text.strip())):
                self.session.open(MessageBox, 'No feeds found for "%s"' % text.strip(), MessageBox.TYPE_INFO, timeout=3)

    def feedscanall(self):
        if not self.allfeeds:
            return
        feed = self._parse_current_feed()
        if not feed:
            self.session.open(MessageBox, _("Invalid feed data"), MessageBox.TYPE_ERROR, timeout=4)
            return
        signalfinder.open_signal_finder(self.session, feed)

    def update_plugin(self):
        updater.check_for_update(self.session, silent_if_no_update=False)

    def clear_keys(self):
        msg = (
            "Delete PomBiss + Live Feed keys from SoftCam.Key?\n\n"
            "Only keys marked with:\n"
            "  '; Edited by PomBiss'\n"
            "  'added by LIVE FEED'\n"
            "will be removed. Manual keys will NOT be touched.\n\n"
            "Backup saved to SoftCam.Key.bak.pombiss\n\n"
            "Proceed?"
        )
        self.session.openWithCallback(self._clear_keys_confirmed, MessageBox, msg, MessageBox.TYPE_YESNO)

    def _clear_keys_confirmed(self, answer):
        if not answer:
            return
        ok, removed, message = signalfinder.clear_pombiss_keys()
        if not ok:
            self.session.open(MessageBox, "Failed:\n%s" % message, MessageBox.TYPE_ERROR, timeout=6)
            return
        if removed == 0:
            self.session.open(MessageBox, "No PomBiss or Live Feed keys found in SoftCam.Key.", MessageBox.TYPE_INFO, timeout=4)
            return

        def on_restarted(restarted_ok):
            note = "Emulator reloaded." if restarted_ok else "Keys cleared (restart SoftCam manually if needed)."
            self.session.open(
                MessageBox,
                "%d BISS keys removed successfully!\n\n%s" % (removed, note),
                MessageBox.TYPE_INFO,
                timeout=6
            )

        signalfinder.restart_emulator_async(on_finished=on_restarted)

    def _parse_current_feed(self):
        try:
            if self.current_index >= len(self.allfeeds):
                return None
            line = self.allfeeds[self.current_index]
            parts = [p.strip() for p in line.split("=", 8)]
            while len(parts) < 9:
                parts.append("")
            freq_parts = parts[0].split()
            if len(freq_parts) < 4:
                return None
            feed_id = _clean_feed_id(parts[5] or parts[4])
            return {
                "position": freq_parts[0],
                "freq": freq_parts[1],
                "pol": freq_parts[2],
                "sr": freq_parts[3],
                "cw": parts[1].replace(" ", "").upper(),
                "name": parts[2],
                "sat": parts[3],
                "feed_id": feed_id,
            }
        except Exception as e:
            log_debug("parse error: %s" % str(e))
            return None

    def cancel(self):
        self.close()


# ============================================================
# Reopen & Entry Point Helpers
# ============================================================
def _reopen_pombiss_list(session):
    global _reopen_timer
    if _reopen_timer is not None:
        signalfinder.stop_timer(_reopen_timer)
    _reopen_timer = eTimer()

    def do_open():
        signalfinder.stop_timer(_reopen_timer)
        try:
            session.open(PomBissList)
        except Exception as e:
            log_debug("reopen error: %s" % str(e))

    signalfinder.start_timer(_reopen_timer, 200, True, do_open)


def _do_safe_restart(session):
    global _restart_timer
    try:
        if os.path.exists(RESTART_FLAG):
            os.remove(RESTART_FLAG)
    except Exception:
        pass
    session.open(
        MessageBox,
        "Update installed successfully!\n\nEnigma2 will now restart.",
        MessageBox.TYPE_INFO,
        timeout=3
    )
    _restart_timer = eTimer()

    def do_restart():
        signalfinder.stop_timer(_restart_timer)
        try:
            session.open(TryQuitMainloop, 3)
        except Exception as e:
            log_debug("TryQuitMainloop error: %s" % str(e))

    signalfinder.start_timer(_restart_timer, 3200, True, do_restart)


def _open_pombiss_list(session):
    if os.path.exists(RESTART_FLAG):
        _do_safe_restart(session)
        return

    def open_plugin():
        session.open(PomBissList)

    updater.check_for_update(
        session,
        silent_if_no_update=True,
        on_no_update=open_plugin
    )


def main(session, **kwargs):
    registration.check_registration(
        session,
        on_success=lambda: _open_pombiss_list(session),
        on_cancel=lambda: log_debug("Registration cancelled by user")
    )


def Plugins(**kwargs):
    try:
        webserver.start_server()
    except Exception as e:
        log_debug("Plugin webserver start error: %s" % str(e))
    return PluginDescriptor(
        name="PomBiss",
        description="Sports Feed Viewer v10.0",
        where=PluginDescriptor.WHERE_PLUGINMENU,
        icon="PomBiss_logo.png",
        fnc=main
    )