# -*- coding: utf-8 -*-
"""
PomBiss Registration Module v10.0
- Python 2 & Python 3 compatible urllib + SSL CERT_NONE
- Non-blocking threaded API requests (no Enigma2 spinner freeze)
- Smart session cache + background block verification
- Fixed PendingScreen background timer leak on close
- Auto-scaled skins for both HD (720p) and FullHD (1080p)
"""
from __future__ import print_function
import os
import glob
import json
import hashlib
import time
import ssl
import threading

try:
    from urllib.request import Request, urlopen
except ImportError:
    from urllib2 import Request, urlopen

from Screens.Screen import Screen
from Screens.MessageBox import MessageBox
from Screens.ChoiceBox import ChoiceBox
from Screens.InputBox import InputBox
from Components.Label import Label
from Components.Pixmap import Pixmap
from Components.ActionMap import ActionMap
from enigma import eTimer, getDesktop, gRGB
from Tools.Directories import resolveFilename, SCOPE_PLUGINS

try:
    plugin_dir = resolveFilename(SCOPE_PLUGINS, "Extensions/PomBiss")
except Exception:
    plugin_dir = "/usr/lib/enigma2/python/Plugins/Extensions/PomBiss"

API_URL = "https://script.google.com/macros/s/AKfycbzG7c8KHNhMA1mvrJWa8TooyXgKY3Ss0ZT5Dizmjibzo3yFI-awBoim-c9QAzx2sIBz/exec"
CACHE_TTL_SECONDS = 900  # 15 minutes fast-open cache (still re-verified in background)
_auth_cache = {"mac": "", "status": "", "ts": 0}
_active_timers = []

FULLHD = getDesktop(0).size().width() > 1800


def _scale_skin(skin_xml):
    if FULLHD:
        return skin_xml
    import re
    f = 0.667

    def scale_pair(m):
        attr = m.group(1)
        x = m.group(2).strip()
        y = m.group(3).strip()
        nx = x if not x.isdigit() else str(max(1, int(round(int(x) * f))))
        ny = y if not y.isdigit() else str(max(1, int(round(int(y) * f))))
        return '%s="%s,%s"' % (attr, nx, ny)

    def scale_font(m):
        fname = m.group(1)
        fsize = int(m.group(2))
        nsize = 1 if fsize <= 1 else max(11, int(round(fsize * f)))
        return 'font="%s;%d"' % (fname, nsize)

    out = re.sub(r'(position|size)="([^,"]+),([^"]+)"', scale_pair, skin_xml)
    out = re.sub(r'font="([^;"]+);(\d+)"', scale_font, out)
    return out


def _start_timer(timer, ms, single_shot, callback):
    try:
        timer.timeout.connect(callback)
    except AttributeError:
        timer.callback.append(callback)
    if timer not in _active_timers:
        _active_timers.append(timer)
    timer.start(ms, single_shot)


def _stop_timer(timer):
    if timer is None:
        return
    try:
        timer.stop()
    except Exception:
        pass
    if timer in _active_timers:
        _active_timers.remove(timer)


def log_debug(msg):
    try:
        with open("/tmp/PomBiss_Registration.log", "a") as f:
            f.write("[Registration] %s\n" % msg)
    except Exception:
        pass


# ============================================================
# MAC Address
# ============================================================
def get_mac_address():
    preferred = ["/sys/class/net/eth0/address", "/sys/class/net/eth1/address"]
    for i in range(4):
        preferred.append("/sys/class/net/wlan%d/address" % i)
    for path in glob.glob("/sys/class/net/*/address"):
        iface = os.path.basename(os.path.dirname(path))
        if iface not in ("lo",) and not iface.startswith(("tun", "tap", "wg", "docker")):
            if path not in preferred:
                preferred.append(path)

    for path in preferred:
        try:
            if os.path.exists(path):
                with open(path, "r") as f:
                    mac = f.read().strip().upper()
                if mac and mac != "00:00:00:00:00:00":
                    return mac
        except Exception as e:
            log_debug("MAC read error (%s): %s" % (path, str(e)))
    log_debug("No MAC found!")
    return ""


def hash_password(password):
    try:
        raw = password.encode("utf-8") if not isinstance(password, bytes) else password
        return hashlib.sha256(raw).hexdigest()
    except Exception:
        return str(password)


# ============================================================
# API Request (Sync + Async Wrapper)
# ============================================================
def api_request(data, timeout=18):
    try:
        json_bytes = json.dumps(data).encode("utf-8")
        req = Request(
            API_URL,
            data=json_bytes,
            headers={"Content-Type": "application/json", "User-Agent": "PomBiss/10.0"}
        )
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
        result = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
        if not result:
            return None
        return json.loads(result)
    except Exception as e:
        log_debug("api_request error: %s" % str(e))
        return None


def api_request_async(data, callback, timeout=18):
    """Run API call in background thread and deliver result on Enigma2 main thread."""
    state = {"done": False, "result": None}

    def worker():
        state["result"] = api_request(data, timeout=timeout)
        state["done"] = True

    th = threading.Thread(target=worker)
    th.daemon = True
    th.start()

    poll_timer = eTimer()

    def poll():
        if not state["done"]:
            return
        _stop_timer(poll_timer)
        try:
            callback(state["result"])
        except Exception as e:
            log_debug("async callback error: %s" % str(e))

    _start_timer(poll_timer, 150, False, poll)


def api_check_status_async(mac, callback):
    api_request_async({"action": "check", "mac": mac}, callback)


# ============================================================
# Lists
# ============================================================
RECEIVERS = [
    "VU+", "Dreambox", "Zgemma", "Gigablue", "Octagon",
    "Mutant", "Edision", "Formuler", "Xtrent", "Other"
]

GENDERS = ["Male", "Female"]

COUNTRIES = [
    "Iran", "Turkey", "Germany", "Iraq", "Afghanistan",
    "United Arab Emirates", "Saudi Arabia", "Pakistan", "India",
    "Azerbaijan", "Armenia", "Russia", "United Kingdom",
    "United States", "France", "Italy", "Spain", "Netherlands",
    "Belgium", "Sweden", "Norway", "Denmark", "Austria",
    "Switzerland", "Greece", "Egypt", "Morocco", "Algeria",
    "Tunisia", "Libya", "Lebanon", "Jordan", "Kuwait", "Qatar",
    "Bahrain", "Oman", "Yemen", "Syria", "Other"
]


# ============================================================
# Registration Screen
# ============================================================
class RegistrationScreen(Screen):
    RAW_SKIN = '''
    <screen name="RegistrationScreen" position="center,center" size="900,680"
            title="PomBiss Registration" flags="wfNoBorder" backgroundColor="#0a0a1a">
        <widget name="line_top" position="50,20" size="800,3"
                font="Regular;1" transparent="0" backgroundColor="#00aaff" />
        <widget name="title" position="0,35" size="900,50"
                font="Regular;36" transparent="1" foregroundColor="#00ff88"
                halign="center" valign="center" />
        <widget name="subtitle" position="0,90" size="900,35"
                font="Regular;20" transparent="1" foregroundColor="#8888aa"
                halign="center" valign="center" />
        <widget name="line_top2" position="50,135" size="800,3"
                font="Regular;1" transparent="0" backgroundColor="#00aaff" />
        <widget name="label_user" position="80,160" size="350,40"
                font="Regular;22" transparent="1" foregroundColor="#ffffff"
                halign="left" valign="center" />
        <widget name="value_user" position="450,160" size="400,40"
                font="Regular;22" transparent="1" foregroundColor="#ffaa00"
                halign="left" valign="center" />
        <widget name="label_pass" position="80,210" size="350,40"
                font="Regular;22" transparent="1" foregroundColor="#ffffff"
                halign="left" valign="center" />
        <widget name="value_pass" position="450,210" size="400,40"
                font="Regular;22" transparent="1" foregroundColor="#ffaa00"
                halign="left" valign="center" />
        <widget name="label_country" position="80,260" size="350,40"
                font="Regular;22" transparent="1" foregroundColor="#ffffff"
                halign="left" valign="center" />
        <widget name="value_country" position="450,260" size="400,40"
                font="Regular;22" transparent="1" foregroundColor="#ffaa00"
                halign="left" valign="center" />
        <widget name="label_receiver" position="80,310" size="350,40"
                font="Regular;22" transparent="1" foregroundColor="#ffffff"
                halign="left" valign="center" />
        <widget name="value_receiver" position="450,310" size="400,40"
                font="Regular;22" transparent="1" foregroundColor="#ffaa00"
                halign="left" valign="center" />
        <widget name="label_model" position="80,360" size="350,40"
                font="Regular;22" transparent="1" foregroundColor="#8888aa"
                halign="left" valign="center" />
        <widget name="value_model" position="450,360" size="400,40"
                font="Regular;22" transparent="1" foregroundColor="#ffaa00"
                halign="left" valign="center" />
        <widget name="label_age" position="80,410" size="350,40"
                font="Regular;22" transparent="1" foregroundColor="#ffffff"
                halign="left" valign="center" />
        <widget name="value_age" position="450,410" size="400,40"
                font="Regular;22" transparent="1" foregroundColor="#ffaa00"
                halign="left" valign="center" />
        <widget name="label_email" position="80,460" size="350,40"
                font="Regular;22" transparent="1" foregroundColor="#8888aa"
                halign="left" valign="center" />
        <widget name="value_email" position="450,460" size="400,40"
                font="Regular;22" transparent="1" foregroundColor="#ffaa00"
                halign="left" valign="center" />
        <widget name="label_team" position="80,510" size="350,40"
                font="Regular;22" transparent="1" foregroundColor="#8888aa"
                halign="left" valign="center" />
        <widget name="value_team" position="450,510" size="400,40"
                font="Regular;22" transparent="1" foregroundColor="#ffaa00"
                halign="left" valign="center" />
        <widget name="label_gender" position="80,560" size="350,40"
                font="Regular;22" transparent="1" foregroundColor="#8888aa"
                halign="left" valign="center" />
        <widget name="value_gender" position="450,560" size="400,40"
                font="Regular;22" transparent="1" foregroundColor="#ffaa00"
                halign="left" valign="center" />
        <widget name="line_bot" position="50,610" size="800,3"
                font="Regular;1" transparent="0" backgroundColor="#00aaff" />
        <widget name="mac_label" position="0,625" size="900,30"
                font="Regular;18" transparent="1" foregroundColor="#00ffff"
                halign="center" valign="center" />
        <widget name="help" position="0,655" size="900,25"
                font="Regular;15" transparent="1" foregroundColor="#aaaaaa"
                halign="center" valign="center" />
    </screen>'''

    def __init__(self, session, on_success=None, on_cancel=None):
        self.skin = _scale_skin(self.RAW_SKIN)
        Screen.__init__(self, session)
        self.on_success = on_success
        self.on_cancel = on_cancel
        self._submitting = False
        self.mac = get_mac_address()

        self.data = {
            "username": "",
            "password": "",
            "country": "Iran",
            "receiver": "VU+",
            "receiver_model": "",
            "age": "",
            "email": "",
            "favorite_team": "",
            "gender": "Male",
        }
        self.fields = [
            ("username", "Username", True),
            ("password", "Password", True),
            ("country", "Country", True),
            ("receiver", "Receiver", True),
            ("receiver_model", "Model (opt)", False),
            ("age", "Age", True),
            ("email", "Email (opt)", False),
            ("favorite_team", "Team (opt)", False),
            ("gender", "Gender (opt)", False),
        ]
        self.current_field = 0

        self["line_top"] = Label("")
        self["title"] = Label("PomBiss Registration")
        self["subtitle"] = Label("First time? Complete your registration below")
        self["line_top2"] = Label("")
        self["line_bot"] = Label("")
        self["label_user"] = Label("")
        self["value_user"] = Label("(empty)")
        self["label_pass"] = Label("")
        self["value_pass"] = Label("(empty)")
        self["label_country"] = Label("")
        self["value_country"] = Label("Iran")
        self["label_receiver"] = Label("")
        self["value_receiver"] = Label("VU+")
        self["label_model"] = Label("")
        self["value_model"] = Label("(empty)")
        self["label_age"] = Label("")
        self["value_age"] = Label("(empty)")
        self["label_email"] = Label("")
        self["value_email"] = Label("(empty)")
        self["label_team"] = Label("")
        self["value_team"] = Label("(empty)")
        self["label_gender"] = Label("")
        self["value_gender"] = Label("Male")
        self["mac_label"] = Label("MAC: %s" % self.mac)
        self["help"] = Label("Up/Down: Select  |  OK: Edit  |  GREEN: Register  |  RED: Cancel")

        self["actions"] = ActionMap(
            ["OkCancelActions", "DirectionActions", "ColorActions"],
            {
                "ok": self.edit_field,
                "cancel": self.cancel,
                "red": self.cancel,
                "green": self.register,
                "up": self.key_up,
                "down": self.key_down,
            },
            -1
        )
        self.onLayoutFinish.append(self._update_labels)

    def _update_labels(self):
        labels_map = [
            ("label_user", "Username", True),
            ("label_pass", "Password", True),
            ("label_country", "Country", True),
            ("label_receiver", "Receiver", True),
            ("label_model", "Model (opt)", False),
            ("label_age", "Age", True),
            ("label_email", "Email (opt)", False),
            ("label_team", "Team (opt)", False),
            ("label_gender", "Gender (opt)", False),
        ]
        for i, (lbl_name, text, required) in enumerate(labels_map):
            try:
                if i == self.current_field:
                    self[lbl_name].setText("> %s:" % text)
                    self[lbl_name].instance.setForegroundColor(gRGB(0xffff00))
                else:
                    self[lbl_name].setText("   %s:" % text)
                    col = 0xffffff if required else 0x8888aa
                    self[lbl_name].instance.setForegroundColor(gRGB(col))
            except Exception:
                pass

    def key_up(self):
        self.current_field = (self.current_field - 1) % len(self.fields)
        self._update_labels()

    def key_down(self):
        self.current_field = (self.current_field + 1) % len(self.fields)
        self._update_labels()

    def edit_field(self):
        if self._submitting:
            return
        field_key = self.fields[self.current_field][0]
        if field_key == "country":
            self._select_from_list("Country", COUNTRIES, "country")
        elif field_key == "receiver":
            self._select_from_list("Receiver", RECEIVERS, "receiver")
        elif field_key == "gender":
            self._select_from_list("Gender", GENDERS, "gender")
        else:
            self._input_text(field_key)

    def _select_from_list(self, title, items, data_key):
        tuple_list = [(str(item), str(item)) for item in items]

        def cb(answer):
            if answer and answer[1]:
                self.data[data_key] = answer[1]
                self._update_display()

        self.session.openWithCallback(cb, ChoiceBox, title=title, list=tuple_list)

    def _input_text(self, field_key):
        current_value = self.data.get(field_key, "")
        title = "Enter %s" % field_key.replace("_", " ").capitalize()

        def cb(answer):
            if answer is not None:
                self.data[field_key] = answer.strip()
                self._update_display()

        self.session.openWithCallback(cb, InputBox, title=title, text=current_value)

    def _update_display(self):
        try:
            self["value_user"].setText(self.data["username"] or "(empty)")
            self["value_pass"].setText("*" * len(self.data["password"]) if self.data["password"] else "(empty)")
            self["value_country"].setText(self.data["country"] or "Iran")
            self["value_receiver"].setText(self.data["receiver"] or "VU+")
            self["value_model"].setText(self.data["receiver_model"] or "(empty)")
            self["value_age"].setText(self.data["age"] or "(empty)")
            self["value_email"].setText(self.data["email"] or "(empty)")
            self["value_team"].setText(self.data["favorite_team"] or "(empty)")
            self["value_gender"].setText(self.data["gender"] or "Male")
        except Exception as e:
            log_debug("_update_display error: %s" % str(e))

    def register(self):
        if self._submitting:
            return
        if not self.data["username"] or len(self.data["username"]) < 3:
            self.session.open(MessageBox, "Username must be at least 3 characters.", MessageBox.TYPE_ERROR, timeout=4)
            return
        if not self.data["password"] or len(self.data["password"]) < 6:
            self.session.open(MessageBox, "Password must be at least 6 characters.", MessageBox.TYPE_ERROR, timeout=4)
            return
        try:
            age_int = int(self.data["age"])
            if age_int < 10 or age_int > 100:
                raise ValueError()
        except Exception:
            self.session.open(MessageBox, "Please enter a valid Age (10 - 100).", MessageBox.TYPE_ERROR, timeout=4)
            return
        if not self.mac:
            self.session.open(MessageBox, "Cannot read receiver MAC address.", MessageBox.TYPE_ERROR, timeout=4)
            return

        self._submitting = True
        self["subtitle"].setText("Submitting registration, please wait...")

        register_data = {
            "action": "register",
            "username": self.data["username"],
            "password_hash": hash_password(self.data["password"]),
            "country": self.data["country"],
            "receiver": self.data["receiver"],
            "receiver_model": self.data["receiver_model"],
            "age": str(self.data["age"]),
            "mac": self.mac,
            "email": self.data["email"],
            "favorite_team": self.data["favorite_team"],
            "gender": self.data["gender"],
        }

        def on_result(result):
            self._submitting = False
            self["subtitle"].setText("First time? Complete your registration below")
            if result is None:
                self.session.open(MessageBox, "Network error.\nPlease check your internet connection.", MessageBox.TYPE_ERROR, timeout=6)
                return
            status = result.get("status", "")
            message = result.get("message", "")
            if status == "ok":
                self._show_pending()
            elif status == "error":
                self.session.open(MessageBox, "Registration Error:\n%s" % message, MessageBox.TYPE_ERROR, timeout=6)
            else:
                self.session.open(MessageBox, "Unexpected response:\n%s" % str(result)[:200], MessageBox.TYPE_ERROR, timeout=6)

        api_request_async(register_data, on_result)

    def _show_pending(self):
        mac = self.mac
        on_ok = self.on_success
        self.close()
        self.session.open(PendingScreen, mac, on_ok)

    def cancel(self):
        if self.on_cancel:
            self.on_cancel()
        self.close()


# ============================================================
# Pending Screen
# ============================================================
class PendingScreen(Screen):
    RAW_SKIN = '''
    <screen name="PendingScreen" position="center,center" size="1000,600"
            title="Pending Approval" flags="wfNoBorder" backgroundColor="#0a0a1a">
        <widget name="bg_frame" position="20,20" size="960,560"
                font="Regular;1" transparent="0" backgroundColor="#111827"
                zPosition="-1" />
        <widget name="border_top" position="50,25" size="900,3"
                font="Regular;1" transparent="0" backgroundColor="#ffaa00" />
        <widget name="border_bot" position="50,570" size="900,3"
                font="Regular;1" transparent="0" backgroundColor="#ffaa00" />
        <ePixmap name="logo" position="400,40" size="200,80"
                 pixmap="''' + plugin_dir + '''/picon/PomBiss_logo.png" alphatest="on" zPosition="1" />
        <widget name="title" position="0,130" size="1000,60"
                font="Regular;40" transparent="1" foregroundColor="#ffaa00"
                halign="center" valign="center" />
        <widget name="msg1" position="0,210" size="1000,40"
                font="Regular;26" transparent="1" foregroundColor="#ffffff"
                halign="center" valign="center" />
        <widget name="msg2" position="0,260" size="1000,40"
                font="Regular;24" transparent="1" foregroundColor="#ffffff"
                halign="center" valign="center" />
        <widget name="contact_title" position="0,330" size="1000,35"
                font="Regular;22" transparent="1" foregroundColor="#00ffff"
                halign="center" valign="center" />
        <widget name="contact_id" position="0,380" size="1000,45"
                font="Regular;34" transparent="1" foregroundColor="#00ff88"
                halign="center" valign="center" />
        <widget name="contact_channel" position="0,435" size="1000,40"
                font="Regular;26" transparent="1" foregroundColor="#00aaff"
                halign="center" valign="center" />
        <widget name="mac_label" position="0,510" size="1000,30"
                font="Regular;18" transparent="1" foregroundColor="#94a3b8"
                halign="center" valign="center" />
        <widget name="help" position="0,545" size="1000,25"
                font="Regular;16" transparent="1" foregroundColor="#aaaaaa"
                halign="center" valign="center" />
    </screen>'''

    def __init__(self, session, mac, on_success=None):
        self.skin = _scale_skin(self.RAW_SKIN)
        Screen.__init__(self, session)
        self.mac = mac
        self.on_success = on_success
        self._checking = False
        self._closed = False
        self._check_timer = eTimer()

        self["bg_frame"] = Label("")
        self["border_top"] = Label("")
        self["border_bot"] = Label("")
        self["logo"] = Pixmap()
        self["title"] = Label("Pending Approval")
        self["msg1"] = Label("Your registration is waiting for approval.")
        self["msg2"] = Label("Please contact admin to activate your MAC:")
        self["contact_title"] = Label("Telegram Support:")
        self["contact_id"] = Label("ID: @Shr776")
        self["contact_channel"] = Label("Channel: https://t.me/VuSolo")
        self["mac_label"] = Label("MAC: %s" % mac)
        self["help"] = Label("GREEN / OK: Check Status Now  |  RED / EXIT: Close")

        self["actions"] = ActionMap(
            ["OkCancelActions", "ColorActions"],
            {
                "ok": self.check_now,
                "cancel": self.close_clean,
                "red": self.close_clean,
                "green": self.check_now,
            },
            -1
        )
        self.onClose.append(self._cleanup_timers)
        _start_timer(self._check_timer, 12000, False, self.check_now)

    def _cleanup_timers(self):
        self._closed = True
        _stop_timer(self._check_timer)

    def close_clean(self):
        self._cleanup_timers()
        self.close()

    def check_now(self):
        if self._checking or self._closed:
            return
        self._checking = True
        self["help"].setText("Checking activation status...")

        def on_res(result):
            self._checking = False
            if self._closed:
                return
            self["help"].setText("GREEN / OK: Check Status Now  |  RED / EXIT: Close")
            if not result or result.get("status") != "ok":
                return
            user_status = result.get("user_status", "")
            if user_status == "active":
                _auth_cache["mac"] = self.mac
                _auth_cache["status"] = "active"
                _auth_cache["ts"] = time.time()
                saved_cb = self.on_success
                self.close_clean()
                open_t = eTimer()

                def launch():
                    _stop_timer(open_t)
                    if saved_cb:
                        saved_cb()

                _start_timer(open_t, 350, True, launch)
            elif user_status == "blocked":
                self.close_clean()
                self.session.open(BlockedScreen, self.mac)

        api_check_status_async(self.mac, on_res)


# ============================================================
# Blocked Screen
# ============================================================
class BlockedScreen(Screen):
    RAW_SKIN = '''
    <screen name="BlockedScreen" position="center,center" size="800,400"
            title="Access Denied" flags="wfNoBorder" backgroundColor="#0a0a1a">
        <widget name="line_top" position="50,30" size="700,3"
                font="Regular;1" transparent="0" backgroundColor="#ff0000" />
        <widget name="icon" position="0,60" size="800,80"
                font="Regular;56" transparent="1" foregroundColor="#ff0000"
                halign="center" valign="center" />
        <widget name="title" position="0,150" size="800,60"
                font="Regular;36" transparent="1" foregroundColor="#ff0000"
                halign="center" valign="center" />
        <widget name="msg1" position="0,220" size="800,40"
                font="Regular;22" transparent="1" foregroundColor="#ffffff"
                halign="center" valign="center" />
        <widget name="msg2" position="0,265" size="800,40"
                font="Regular;22" transparent="1" foregroundColor="#ffffff"
                halign="center" valign="center" />
        <widget name="mac_label" position="0,320" size="800,35"
                font="Regular;18" transparent="1" foregroundColor="#00ffff"
                halign="center" valign="center" />
        <widget name="line_bot" position="50,360" size="700,3"
                font="Regular;1" transparent="0" backgroundColor="#ff0000" />
        <widget name="help" position="0,370" size="800,25"
                font="Regular;15" transparent="1" foregroundColor="#aaaaaa"
                halign="center" valign="center" />
    </screen>'''

    def __init__(self, session, mac):
        self.skin = _scale_skin(self.RAW_SKIN)
        Screen.__init__(self, session)
        self.mac = mac
        self["line_top"] = Label("")
        self["icon"] = Label("[ X ]")
        self["title"] = Label("Access Denied")
        self["msg1"] = Label("Your account has been blocked.")
        self["msg2"] = Label("Contact @Shr776 on Telegram for support.")
        self["mac_label"] = Label("MAC: %s" % mac)
        self["line_bot"] = Label("")
        self["help"] = Label("Press OK or EXIT to close")
        self["actions"] = ActionMap(
            ["OkCancelActions"],
            {"ok": self.close, "cancel": self.close},
            -1
        )


# ============================================================
# Entry Check
# ============================================================
def check_registration(session, on_success, on_cancel=None):
    mac = get_mac_address()
    log_debug("=== check_registration (MAC=%s) ===" % mac)
    if not mac:
        session.open(MessageBox, "Cannot read receiver MAC address!", MessageBox.TYPE_ERROR, timeout=6)
        if on_cancel:
            on_cancel()
        return

    now = time.time()
    # Instant open if recently verified active, while re-checking in background
    if (
        _auth_cache.get("mac") == mac
        and _auth_cache.get("status") == "active"
        and (now - _auth_cache.get("ts", 0)) < CACHE_TTL_SECONDS
    ):
        log_debug("Fast-path active cache hit -> opening immediately + background verify")
        if on_success:
            on_success()

        def bg_verify(res):
            if res and res.get("status") == "ok":
                st = res.get("user_status", "")
                _auth_cache["status"] = st
                _auth_cache["ts"] = time.time()
                if st == "blocked":
                    session.open(BlockedScreen, mac)

        api_check_status_async(mac, bg_verify)
        return

    def handle_result(result):
        if result is None:
            session.openWithCallback(
                lambda ans: check_registration(session, on_success, on_cancel) if ans else (on_cancel() if on_cancel else None),
                MessageBox,
                "Cannot connect to registration server.\n\nPlease check your internet connection.\n\nTry again?",
                MessageBox.TYPE_YESNO
            )
            return

        status = result.get("status", "")
        if status == "not_found":
            session.open(RegistrationScreen, on_success, on_cancel)
        elif status == "ok":
            user_status = result.get("user_status", "")
            if user_status == "active":
                _auth_cache["mac"] = mac
                _auth_cache["status"] = "active"
                _auth_cache["ts"] = time.time()
                if on_success:
                    on_success()
            elif user_status == "pending":
                session.open(PendingScreen, mac, on_success)
            elif user_status == "blocked":
                _auth_cache["status"] = "blocked"
                session.open(BlockedScreen, mac)
                if on_cancel:
                    on_cancel()
            else:
                session.open(MessageBox, "Unknown account status: %s" % user_status, MessageBox.TYPE_ERROR, timeout=6)
                if on_cancel:
                    on_cancel()
        else:
            session.open(MessageBox, "Server error:\n%s" % str(result)[:200], MessageBox.TYPE_ERROR, timeout=6)
            if on_cancel:
                on_cancel()

    api_check_status_async(mac, handle_result)