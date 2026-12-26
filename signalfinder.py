# -*- coding: utf-8 -*-
"""
PomBiss Unified Core Engine & Signalfinder Dispatcher v10.0
============================================================
- Auto-detects Image (OpenATV / OpenBlackHole / OpenPLi / DreamOS) & Python 2/3
- Shared BISS CRC32 + 21.5E/21.6E SID/VPID SoftCam.Key engine
- One key per channel: no duplicate lines in SoftCam.Key
- Saves M3U service_ref for ALL scanned feeds (BISS, duplicate-CW, and FTA!)
- Auto-creates the "PomBiss" bouquet in the receiver channel list
- Non-blocking background Emulator Restart (Py2 & Py3 safe, zero UI freeze)
"""
from __future__ import print_function
import sys
import os
import re
import time
import glob
import signal
import binascii
import subprocess
import threading
import json
from array import array
from datetime import datetime
from enigma import (
    eDVBFrontendParametersSatellite,
    eTimer,
    iServiceInformation,
    getDesktop,
)
from Components.NimManager import nimmanager
from Screens.MessageBox import MessageBox
from Screens.Screen import Screen
from Components.Label import Label
from Components.ActionMap import ActionMap

CAID_BISS = 0x2600
POLL_MS = 1000
POLL_MAX_TRIES = 30
TUNE_WAIT_TRIES = 10
BOUQUET_NAME = u"PomBiss"
BOUQUET_FILENAME = "userbouquet.pombiss_feeds.tv"
BOUQUET_INDEX_FILE = "/etc/enigma2/bouquets.tv"
_active_timers = []
_timer_conns = {}
_pusher = None
_impl = None
_impl_loaded = False
FULLHD = getDesktop(0).size().width() > 1800


def log_debug(msg):
    try:
        with open("/tmp/PomBiss.log", "a") as f:
            f.write("[PomBiss-Core] %s\n" % msg)
    except Exception:
        pass


def start_timer(timer, ms, single_shot, callback):
    """Start a timer with exactly one callback, even when it is restarted."""
    try:
        callbacks = timer.callback
    except AttributeError:
        callbacks = None
    if callbacks is not None:
        if callback not in callbacks:
            del callbacks[:]
            callbacks.append(callback)
    else:
        old = _timer_conns.get(id(timer))
        if old is None or old[1] != callback:
            _timer_conns[id(timer)] = (
                timer, callback, timer.timeout.connect(callback))
    if timer not in _active_timers:
        _active_timers.append(timer)
    timer.start(ms, single_shot)


def stop_timer(timer):
    if timer is None:
        return
    try:
        timer.stop()
    except Exception:
        pass
    if timer in _active_timers:
        _active_timers.remove(timer)


def safe_text(value):
    try:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        try:
            if isinstance(value, unicode):
                return value.encode("utf-8", "ignore")
        except NameError:
            pass
        if isinstance(value, bytes):
            return value.decode("utf-8", "ignore")
        return str(value)
    except Exception:
        return ""


def _to_text(value):
    """Always return unicode text (Python 2 and 3)."""
    if value is None:
        return u""
    if isinstance(value, bytes):
        return value.decode("utf-8", "ignore")
    return u"%s" % value


# ============================================================
# Smart Storage Paths (Preserves /media/hdd for AJPanel!)
# ============================================================
def get_storage_dir():
    """Prefer /media/hdd if mounted or writable (for AJPanel compatibility), fallback safely."""
    for candidate in ("/media/hdd", "/media/usb"):
        try:
            if os.path.ismount(candidate):
                return candidate
        except Exception:
            pass
    if os.path.exists("/media/hdd/PomBiss_services.json"):
        return "/media/hdd"
    try:
        st_root = os.stat("/")
        if os.path.exists("/media/hdd"):
            st_hdd = os.stat("/media/hdd")
            if st_hdd.st_dev != st_root.st_dev:
                return "/media/hdd"
        statvfs = os.statvfs("/media/hdd" if os.path.exists("/media/hdd") else "/")
        free_mb = (statvfs.f_bavail * statvfs.f_frsize) // (1024 * 1024)
        if free_mb > 10:
            if not os.path.exists("/media/hdd"):
                os.makedirs("/media/hdd")
            return "/media/hdd"
    except Exception:
        pass
    return "/tmp"


def get_services_path():
    return os.path.join(get_storage_dir(), "PomBiss_services.json")


def _read_services():
    path = get_services_path()
    try:
        if os.path.exists(path):
            with open(path, "rb") as f:
                data = json.loads(f.read().decode("utf-8", "ignore"))
            if isinstance(data, dict):
                return data
    except Exception as e:
        log_debug("read services error: %s" % str(e))
    return {}


# ============================================================
# Tuner & Satellite Position Helpers
# ============================================================
def pol_to_int(pol_str):
    p = str(pol_str or "H").upper().strip()
    if p == "V":
        return eDVBFrontendParametersSatellite.Polarisation_Vertical
    if p == "L":
        return eDVBFrontendParametersSatellite.Polarisation_CircularLeft
    if p == "R":
        return eDVBFrontendParametersSatellite.Polarisation_CircularRight
    return eDVBFrontendParametersSatellite.Polarisation_Horizontal


def position_to_int(position_str):
    """
    Convert feed orbital position string to Enigma2 integer tenths-of-degree:
    '130' -> 130 (13.0E), '3.1' -> 31, '7.0W' -> 3530, '-70' -> 3530, '3530' -> 3530
    """
    try:
        s = str(position_str or "").strip().upper()
        if not s:
            return 0
        is_west = s.endswith("W") or s.startswith("-")
        s_clean = s.rstrip("EW").lstrip("+-").strip()
        if not s_clean:
            return 0
        val = float(s_clean)
        if "." in s_clean or val <= 180 and ("E" in s or "W" in s):
            tenths = int(round(val * 10))
        else:
            tenths = int(round(val))
        if is_west and 0 < tenths < 1800:
            tenths = 3600 - tenths
        return tenths
    except Exception:
        return 0


def _get_nim_config_mode(slot):
    try:
        if hasattr(slot, "config") and hasattr(slot.config, "dvbs"):
            return slot.config.dvbs.configMode.value
    except Exception:
        pass
    try:
        return slot.config_mode
    except Exception:
        return None


def get_all_dvbs_tuners():
    tuners = []
    for slot in nimmanager.nim_slots:
        try:
            if not slot.isCompatible("DVB-S"):
                continue
        except Exception:
            continue
        mode = _get_nim_config_mode(slot) or "simple"
        if mode in ("loopthrough", "satposdepends", "nothing"):
            continue
        try:
            sat_list = nimmanager.getSatListForNim(slot.slot)
            if sat_list:
                tuners.append((slot.slot, sat_list))
        except Exception:
            continue
    return tuners


def get_configured_sat_positions():
    """Return set of all orbital positions (int tenths) configured on user's tuners."""
    positions = set()
    for _, sat_list in get_all_dvbs_tuners():
        for sat in sat_list:
            try:
                positions.add(int(sat[0]))
            except Exception:
                pass
    return positions


def _normalize_sat_name(s):
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def find_sat_index_for_nim(feid, satpos, sat_name=""):
    try:
        sat_list = nimmanager.getSatListForNim(feid)
        if not sat_list:
            return None
        sp = int(satpos)
        variants = {sp}
        if 0 < sp < 360:
            variants.add(sp * 10)
        if sp >= 360 and sp % 10 == 0 and sp < 1800:
            variants.add(sp // 10)
        matches = []
        for idx, sat in enumerate(sat_list):
            try:
                s_pos = int(float(sat[0]))
                if s_pos in variants:
                    matches.append((idx, s_pos, sat[1] if len(sat) > 1 else ""))
            except Exception:
                continue
        if len(matches) == 1:
            return matches[0][0]
        if len(matches) > 1 and sat_name:
            target = _normalize_sat_name(sat_name)
            for idx, _, name in matches:
                if target and target[:5] in _normalize_sat_name(name):
                    return idx
            return matches[0][0]
        if sat_name:
            for word in str(sat_name).upper().split():
                w = re.sub(r"[^A-Z0-9]", "", word)
                if len(w) >= 4:
                    for idx, sat in enumerate(sat_list):
                        if w in _normalize_sat_name(sat[1] if len(sat) > 1 else ""):
                            return idx
    except Exception as e:
        log_debug("find_sat_index_for_nim error: %s" % str(e))
    return None


def get_tuner_for_position(satpos, sat_name=""):
    tuners = get_all_dvbs_tuners()
    for slot_id, _ in tuners:
        idx = find_sat_index_for_nim(slot_id, satpos, sat_name)
        if idx is not None:
            return slot_id, idx
    if tuners:
        return tuners[0][0], 0
    return None, None


# ============================================================
# SoftCam.Key & BISS Hash Engine
# ============================================================
def find_softcam_key():
    paths = [
        "/etc/tuxbox/config/oscam-emu",
        "/etc/tuxbox/config/oscam-trunk",
        "/etc/tuxbox/config/oscam",
        "/etc/tuxbox/config/ncam",
        "/etc/tuxbox/config/gcam",
        "/etc/tuxbox/config",
        "/usr/keys",
        "/var/keys",
        "/etc",
    ]
    for version_file, marker in [
        ("/tmp/.oscam/oscam.version", "configdir:"),
        ("/tmp/.ncam/ncam.version", "configdir:"),
        ("/tmp/.gcam/gcam.version", "configdir:"),
    ]:
        if os.path.exists(version_file):
            try:
                with open(version_file, "r") as f:
                    for line in f:
                        if marker in line.lower():
                            cfgdir = line.split(":", 1)[1].strip()
                            if cfgdir:
                                paths.insert(0, cfgdir)
                            break
            except Exception:
                pass
    for path in paths:
        k = os.path.join(path, "SoftCam.Key")
        if os.path.exists(k):
            return k
    return "/etc/tuxbox/config/SoftCam.Key"


_crc_table = array("L")
for _byte in range(256):
    _crc = 0
    _b = _byte
    for _bit in range(8):
        if (_b ^ _crc) & 1:
            _crc = (_crc >> 1) ^ 0xEDB88320
        else:
            _crc >>= 1
        _b >>= 1
    _crc_table.append(_crc & 0xFFFFFFFF)


def _crc32_biss(data):
    value = 0x2600 ^ 0xFFFFFFFF
    for ch in data:
        b = ch if isinstance(ch, int) else ord(ch)
        value = _crc_table[(b ^ value) & 0xFF] ^ (value >> 8)
    return (value ^ 0xFFFFFFFF) & 0xFFFFFFFF


def get_biss_hash(session):
    try:
        ref = session.nav.getCurrentlyPlayingServiceReference()
        if ref is None:
            return None
        sid = ref.getUnsignedData(1)
        tsid = ref.getUnsignedData(2)
        onid = ref.getUnsignedData(3)
        ns = ref.getUnsignedData(4) | 0xA0000000
        if (ns & 0xFFFF) == 0:
            hex_data = "%04X%04X%04X%08X" % (sid, tsid, onid, ns)
        else:
            hex_data = "%04X%08X" % (sid, ns)
        return _crc32_biss(binascii.unhexlify(hex_data))
    except Exception as e:
        log_debug("get_biss_hash error: %s" % str(e))
        return None


def get_current_orb_str(session):
    try:
        ref = session.nav.getCurrentlyPlayingServiceReference()
        if ref is None:
            return "?"
        op = ref.getUnsignedData(4) >> 16
        if op == 0xFFFF:
            return "C"
        if op == 0xEEEE:
            return "T"
        if op > 1800:
            op = 3600 - op
            hemi = "W"
        else:
            hemi = "E"
        return "%d.%d%s" % (op // 10, op % 10, hemi)
    except Exception:
        return "?"


def clean_cw(cw):
    cleaned = re.sub(r"[^0-9A-Fa-f]", "", str(cw or "")).upper()
    if len(cleaned) == 16 and cleaned != "0000000000000000":
        return cleaned
    return ""


_KEY_LINE_RE = re.compile(
    r"^\s*F\s+([0-9A-F]{8})\s+00\s+([0-9A-F]{16})(?![0-9A-F])",
    re.IGNORECASE)


def _read_key_lines(path):
    with open(path, "rb") as f:
        text = f.read().decode("latin-1")
    lines = text.replace("\r\n", "\n").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _write_key_lines(path, lines):
    with open(path, "wb") as f:
        f.write((u"\n".join(lines) + u"\n").encode("latin-1"))


def _is_pombiss_line(line):
    low = line.lower()
    return ("edited by pombiss" in low or
            "added by live feed" in low or
            "disabled by pombiss" in low)


def _feed_already_has_key(session, feed):
    """بررسی اینکه آیا این فرکانس قبلاً کلید BISS ذخیره شده دارد یا نه."""
    try:
        if not feed:
            return False
        softcam_path = find_softcam_key()
        if not os.path.exists(softcam_path):
            return False
        feed_pos = str(feed.get("position", "")).strip()
        feed_freq = str(feed.get("freq", "")).strip()
        feed_pol = str(feed.get("pol", "")).strip()
        if not feed_freq:
            return False
        tag = "[PB:%s-%s-%s-" % (feed_pos, feed_freq, feed_pol)
        lines = _read_key_lines(softcam_path)
        for line in lines:
            if tag in line and _is_pombiss_line(line):
                return True
        return False
    except Exception as e:
        log_debug("_feed_already_has_key error: %s" % str(e))
        return False


def save_biss_key_directly(session, softcam_path, cw, feed=None):
    """
    Returns (ok, keystr, already_existed).
    Keeps exactly one active key per channel.
    """
    from ServiceReference import ServiceReference
    try:
        ref = session.nav.getCurrentlyPlayingServiceReference()
        if ref is None:
            return False, "", False
        service = session.nav.getCurrentService()
        info = service and service.info()
        orb = get_current_orb_str(session)
        cw = cw.upper()

        key_id = ""
        if orb in ("21.5E", "21.6E") and info:
            sid = info.getInfo(iServiceInformation.sSID)
            vpid = info.getInfo(iServiceInformation.sVideoPID)
            if sid > 0 and vpid > 0:
                key_id = "%04X%04X" % (sid & 0xFFFF, vpid & 0xFFFF)
        if not key_id:
            h = get_biss_hash(session)
            if h is None:
                return False, "", False
            key_id = "%08X" % h
        keystr = "F %s 00 %s" % (key_id, cw)

        feed = feed or {}
        tag = ""
        if feed.get("freq"):
            sid_raw = ref.getUnsignedData(1)
            if sid_raw is None or sid_raw < 0:
                sid_raw = 0
            tag = "[PB:%s-%s-%s-%04X]" % (
                feed.get("position", ""), feed.get("freq", ""),
                feed.get("pol", ""), sid_raw & 0xFFFF)

        lines = []
        if os.path.exists(softcam_path):
            lines = _read_key_lines(softcam_path)
        else:
            parent_dir = os.path.dirname(softcam_path)
            if parent_dir and not os.path.exists(parent_dir):
                os.makedirs(parent_dir)

        found = False
        changed = False
        new_lines = []
        for line in lines:
            m = _KEY_LINE_RE.match(line)
            if m:
                same_id = m.group(1).upper() == key_id
                same_cw = m.group(2).upper() == cw
                if same_id and same_cw:
                    if found:
                        changed = True
                        continue
                    found = True
                elif same_id:
                    changed = True
                    if not _is_pombiss_line(line):
                        new_lines.append(u"; [disabled by PomBiss] " + line)
                    continue
                elif tag and tag in line and _is_pombiss_line(line):
                    changed = True
                    continue
            new_lines.append(line)

        if found and not changed:
            log_debug("Key already exists, nothing written: %s" % keystr)
            return True, keystr, True

        if not found:
            name = ServiceReference(ref).getServiceName() or "Feed"
            if not isinstance(name, bytes):
                name = name.encode("utf-8")
            name = name.decode("latin-1").replace("\n", " ").replace("\r", " ")
            new_lines.append(
                u"%s ; Added by PomBiss on %s for %s at %s %s ; Edited by PomBiss" % (
                    keystr,
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    name, orb, tag))

        _write_key_lines(softcam_path, new_lines)
        log_debug("SoftCam.Key updated: %s" % keystr)
        return True, keystr, False
    except Exception as e:
        log_debug("save_biss_key_directly error: %s" % str(e))
        return False, "", False
def clear_pombiss_keys():
    softcam_path = find_softcam_key()
    if not os.path.exists(softcam_path):
        return False, 0, "SoftCam.Key not found: %s" % softcam_path
    try:
        lines = _read_key_lines(softcam_path)
        new_lines = [l for l in lines if not _is_pombiss_line(l)]
        removed = len(lines) - len(new_lines)
        if removed == 0:
            return True, 0, "No PomBiss or Live Feed keys found"
        _write_key_lines(softcam_path + ".bak.pombiss", lines)
        _write_key_lines(softcam_path, new_lines)
        return True, removed, "OK"
    except Exception as e:
        return False, 0, str(e)


# ============================================================
# Non-Blocking Py2/Py3 Safe Emulator Restart
# ============================================================
def _restart_emulator_sync():
    """Python 2.7 & Python 3.x safe softcam restart (runs inside worker thread)."""
    emu_prefixes = (
        "oscam", "ncam", "gcam", "cccam", "mgcamd",
        "wicardd", "gbox", "doscam", "supcam", "camd"
    )
    found_pids = []
    my_pid = os.getpid()
    for proc_dir in glob.glob("/proc/[0-9]*"):
        try:
            pid = int(os.path.basename(proc_dir))
            if pid == my_pid:
                continue
            comm_path = os.path.join(proc_dir, "comm")
            if not os.path.exists(comm_path):
                continue
            with open(comm_path, "r") as f:
                comm = f.read().strip()
            comm_low = comm.lower()
            if not comm_low.startswith(emu_prefixes):
                continue
            exe_real = ""
            try:
                exe_real = os.readlink(os.path.join(proc_dir, "exe"))
                if exe_real.endswith(" (deleted)"):
                    exe_real = exe_real[:-10]
            except Exception:
                pass
            cmdline = ""
            try:
                with open(os.path.join(proc_dir, "cmdline"), "rb") as f:
                    raw = f.read()
                cmdline = raw.replace(b"\x00", b" ").decode("utf-8", "ignore").strip()
            except Exception:
                pass
            found_pids.append({"pid": pid, "comm": comm, "exe": exe_real, "cmdline": cmdline})
        except Exception:
            continue
    if not found_pids:
        log_debug("restart_emulator: no active softcam process found")
        return False
    for info in found_pids:
        try:
            os.kill(info["pid"], signal.SIGTERM)
        except Exception:
            pass
    time.sleep(1.5)
    for info in found_pids:
        try:
            os.kill(info["pid"], signal.SIGKILL)
        except Exception:
            pass
    time.sleep(0.6)
    restarted = False
    seen_cmds = set()
    for info in found_pids:
        exe = info["exe"]
        cmdline = info["cmdline"]
        if not exe or not os.path.exists(exe):
            continue
        if cmdline:
            parts = cmdline.split()
            if parts:
                parts[0] = exe
                full_cmd = parts
            else:
                full_cmd = [exe]
        else:
            full_cmd = [exe]
        cmd_key = " ".join(full_cmd)
        if cmd_key in seen_cmds:
            continue
        seen_cmds.add(cmd_key)
        try:
            devnull_out = open(os.devnull, "wb")
            devnull_in = open(os.devnull, "rb")
            kwargs = {
                "stdout": devnull_out,
                "stderr": devnull_out,
                "stdin": devnull_in,
                "close_fds": True,
            }
            if hasattr(os, "setsid"):
                kwargs["preexec_fn"] = os.setsid
            subprocess.Popen(full_cmd, **kwargs)
            log_debug("restarted softcam: %s" % cmd_key)
            restarted = True
        except Exception as e:
            log_debug("Popen softcam error (%s): %s" % (cmd_key, str(e)))
    if restarted:
        time.sleep(1.8)
    return restarted


def restart_emulator_async(on_finished=None):
    """Run emulator restart in background thread and fire callback on main Enigma2 thread."""
    state = {"done": False, "ok": False}

    def worker():
        try:
            state["ok"] = _restart_emulator_sync()
        except Exception as e:
            log_debug("restart worker error: %s" % str(e))
        state["done"] = True

    th = threading.Thread(target=worker)
    th.daemon = True
    th.start()
    poll_t = eTimer()

    def check():
        if not state["done"]:
            return
        stop_timer(poll_t)
        if on_finished:
            try:
                on_finished(state["ok"])
            except Exception as e:
                log_debug("restart_emulator_async callback error: %s" % str(e))

    start_timer(poll_t, 200, False, check)


# ============================================================
# M3U Services JSON & Auto-Bouquet Engine
# ============================================================
def save_service_reference(session, feed, service_ref=None, update_bouquet=True):
    try:
        if not service_ref:
            ref_obj = session.nav.getCurrentlyPlayingServiceReference()
            if ref_obj is None:
                return False
            service_ref = ref_obj.toString()
        services_path = get_services_path()
        services_dir = os.path.dirname(services_path)
        if services_dir and not os.path.exists(services_dir):
            os.makedirs(services_dir)
        services = _read_services()
        feed_id = _to_text(feed.get("feed_id")).strip()
        feed_name = _to_text(feed.get("name")).strip()
        freq = _to_text(feed.get("freq")).strip()
        pol = _to_text(feed.get("pol")).strip()
        pos = _to_text(feed.get("position")).strip()
        base_key = feed_id or feed_name or (u"feed_%s_%s%s" % (pos, freq, pol))
        feed_key = re.sub(r"[^\w\-]", "_", base_key.replace(" ", "_"))[:80]
        # Read the actual scanned service name from Enigma2.
        scanned_name = u""
        try:
            from enigma import eServiceReference
            from ServiceReference import ServiceReference

            scanned_ref = eServiceReference(_to_text(service_ref))
            scanned_name = _to_text(
                ServiceReference(scanned_ref).getServiceName()
            ).strip()

            # Remove Enigma2 highlighting and line breaks.
            scanned_name = scanned_name.replace(u"\u0086", u"")
            scanned_name = scanned_name.replace(u"\u0087", u"")
            scanned_name = scanned_name.replace(u"\n", u" ")
            scanned_name = scanned_name.replace(u"\r", u" ").strip()
        except Exception as e:
            log_debug("Read scanned service name error: %s" % str(e))

        display_name = (
            scanned_name
            or feed_id
            or feed_name
            or (u"Feed %s %s" % (freq, pol))
        )

        if len(display_name) > 100:
            display_name = display_name[:97] + u"..."
        services[feed_key] = {
            "service_ref": _to_text(service_ref),
            "name": feed_name or display_name,
            "display_name": display_name,
            "sat": _to_text(feed.get("sat")),
            "position": pos,
            "freq": freq,
            "pol": pol,
            "sr": _to_text(feed.get("sr")),
            "cw": _to_text(feed.get("cw")),
            "feed_id": feed_id,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        tmp_path = services_path + ".tmp"
        with open(tmp_path, "w") as wf:
            json.dump(services, wf, indent=2)
        try:
            os.replace(tmp_path, services_path)
        except Exception:
            os.rename(tmp_path, services_path)
        log_debug("Saved service_ref -> %s" % services_path)
        if update_bouquet:
            build_enigma2_bouquet(services)
        return True
    except Exception as e:
        log_debug("save_service_reference error: %s" % str(e))
        return False


def build_enigma2_bouquet(services=None):
    """Create/update the 'PomBiss' bouquet in the receiver channel list.
    Feeds are grouped by satellite orbital position (e.g. 13.0E, 21.5E, 7.0W).
    """
    try:
        if services is None:
            services = _read_services()
        if not services:
            return False, 0

        sat_groups = {}
        for key, data in services.items():
            fields = _to_text(data.get("service_ref")).strip().split(":")
            if len(fields) < 10:
                continue
            sref = u":".join(fields[:10]) + u":"
            dname = (
                _to_text(data.get("display_name")).strip()
                or _to_text(data.get("feed_id")).strip()
                or _to_text(data.get("name") or key)
            )
            pos = _to_text(data.get("position")).strip()
            sat = _to_text(data.get("sat") or pos)

            if pos:
                try:
                    p = position_to_int(pos)
                    if p > 1800:
                        dir_label = u"%.1fW" % ((3600 - p) / 10.0)
                    elif p > 0:
                        dir_label = u"%.1fE" % (p / 10.0)
                    else:
                        dir_label = sat or u"Other"
                except Exception:
                    dir_label = sat or u"Other"
            else:
                dir_label = sat or u"Other"

            if dir_label not in sat_groups:
                sat_groups[dir_label] = []
            sat_groups[dir_label].append((sref, dname, sat))

        if not sat_groups:
            return False, 0

        lines = [u"#NAME " + BOUQUET_NAME]
        count = 0
        for dir_label in sorted(sat_groups.keys()):
            marker_id = u"1:64:0:0:0:0:0:0:0:0::" + dir_label
            lines.append(u"#SERVICE " + marker_id)
            lines.append(u"#DESCRIPTION " + dir_label)
            for sref, dname, sat in sat_groups[dir_label]:
                label = (
                    dname.replace(u"\n", u" ")
                    .replace(u"\r", u" ")
                    .strip()
                )
                lines.append(u"#SERVICE " + sref)
                lines.append(u"#DESCRIPTION " + label)
                count += 1

        if count == 0:
            return False, 0

        bouquet_path = os.path.join("/etc/enigma2", BOUQUET_FILENAME)
        tmp_b = bouquet_path + ".tmp"
        with open(tmp_b, "wb") as bf:
            bf.write((u"\n".join(lines) + u"\n").encode("utf-8"))
        try:
            os.replace(tmp_b, bouquet_path)
        except Exception:
            os.rename(tmp_b, bouquet_path)

        index = b""
        if os.path.exists(BOUQUET_INDEX_FILE):
            with open(BOUQUET_INDEX_FILE, "rb") as f:
                index = f.read()
        if BOUQUET_FILENAME.encode("ascii") not in index:
            if not index:
                index = b"#NAME Bouquets (TV)\n"
            elif not index.endswith(b"\n"):
                index += b"\n"
            entry = (
                '#SERVICE 1:7:1:0:0:0:0:0:0:0:FROM BOUQUET "%s" '
                'ORDER BY bouquet\n' % BOUQUET_FILENAME
            )
            idx_tmp = BOUQUET_INDEX_FILE + ".tmp"
            with open(idx_tmp, "wb") as f:
                f.write(index + entry.encode("ascii"))
            try:
                os.replace(idx_tmp, BOUQUET_INDEX_FILE)
            except Exception:
                os.rename(idx_tmp, BOUQUET_INDEX_FILE)

        from enigma import eDVBDB
        db = eDVBDB.getInstance()
        try:
            db.saveServicelist()
        except Exception as e:
            log_debug("saveServicelist warning: %s" % str(e))
        db.reloadBouquets()
        log_debug("PomBiss bouquet updated: %d feeds in %d groups" % (count, len(sat_groups)))
        return True, count
    except Exception as e:
        log_debug("build_enigma2_bouquet error: %s" % str(e))
        return False, 0
# ============================================================
# Success Popup Screen
# ============================================================
class PomBissSuccessScreen(Screen):
    skin = '''
    <screen name="PomBissSuccess" position="center,center" size="760,285"
            title="PomBiss" flags="wfNoBorder" backgroundColor="#0a0a1a">
        <widget name="line_top" position="30,10" size="700,3"
                font="Regular;1" transparent="0" backgroundColor="#00aaff" />
        <widget name="msg" position="0,20" size="760,45"
                font="Regular;28" transparent="1" foregroundColor="#00ff88"
                halign="center" valign="center" />
        <widget name="service_name" position="20,68" size="720,65"
                font="Regular;22" transparent="1" foregroundColor="#ffffff"
                halign="center" valign="center" />
        <widget name="freq_info" position="0,138" size="760,32"
                font="Regular;22" transparent="1" foregroundColor="#ffaa00"
                halign="center" valign="center" />
        <widget name="orbit" position="0,174" size="760,28"
                font="Regular;20" transparent="1" foregroundColor="#00ffff"
                halign="center" valign="center" />
        <widget name="cw_label" position="0,208" size="760,28"
                font="Regular;18" transparent="1" foregroundColor="#a5b4fc"
                halign="center" valign="center" />
        <widget name="line_bot" position="30,252" size="700,3"
                font="Regular;1" transparent="0" backgroundColor="#00aaff" />
    </screen>'''

    def __init__(self, session, msg="Key saved successfully!",
                 service_name="", freq_info="", orbit="", cw="", timeout=4,
                 on_close=None):
        Screen.__init__(self, session)
        self.on_close_cb = on_close
        self._done = False
        self.base_msg = msg
        self.countdown = timeout
        self["line_top"] = Label("")
        self["line_bot"] = Label("")
        self["msg"] = Label(safe_text("%s  (%d)" % (self.base_msg, self.countdown)))
        self["service_name"] = Label(safe_text(service_name))
        self["freq_info"] = Label(safe_text(freq_info))
        self["orbit"] = Label(safe_text(
            "Satellite: %s  |  Added to M3U & TV Bouquet" % orbit
            if orbit else "Added to M3U & TV Bouquet"))
        self["cw_label"] = Label(safe_text("CW: %s" % cw if cw else "FTA / Stream Ready"))
        self["actions"] = ActionMap(
            ["OkCancelActions"],
            {"ok": self._finish_now, "cancel": self._finish_now},
            -1
        )
        self.timer = eTimer()
        start_timer(self.timer, 1000, False, self._tick)
        self._cb_timer = None

    def _tick(self):
        self.countdown -= 1
        if self.countdown <= 0:
            self._finish_now()
        else:
            try:
                self["msg"].setText(safe_text("%s  (%d)" % (self.base_msg, self.countdown)))
            except Exception:
                pass

    
    def _finish_now(self):
        if self._done:
            return

        self._done = True

        stop_timer(self.timer)

        cb = self.on_close_cb
        self.on_close_cb = None

        try:
            self.close()
        except Exception:
            pass

        if not cb:
            return

        # Keep a local reference to the callback timer.
        cb_timer = eTimer()
        self._cb_timer = cb_timer

        def run_cb():
            stop_timer(cb_timer)

            try:
                cb()
            except Exception as e:
                log_debug("SuccessScreen callback error: %s" % str(e))

        start_timer(cb_timer, 250, True, run_cb)



# ============================================================
# Unified Post-Scan Key & Service Handler
# ============================================================
def _service_has_biss(session):
    try:
        service = session.nav.getCurrentService()
        info = service and service.info()
        caids = info and info.getInfoObject(iServiceInformation.sCAIDs)
        return bool(caids and CAID_BISS in caids)
    except Exception:
        return False


class _PostScanProcessor(object):
    def __init__(self, session, cw, feed=None):
        self.session = session
        self.cw = clean_cw(cw)
        self.feed = feed or {}
        self.tries = 0
        self.saved_ref_once = False
        self.timer = eTimer()
        start_timer(self.timer, POLL_MS, True, self._tick)

    def _is_on_expected_transponder(self):
        try:
            if not self.feed:
                return True
            feed_freq = str(self.feed.get("freq", "")).strip()
            feed_sr = str(self.feed.get("sr", "")).strip()
            feed_pos = str(self.feed.get("position", "")).strip()
            service = self.session.nav.getCurrentService()
            if not service:
                return False
            feinfo = service.frontendInfo()
            if not feinfo:
                return False
            data = feinfo.getAll(True)
            if not data:
                return False
            cur_freq = data.get("frequency", 0) // 1000
            cur_sr = data.get("symbol_rate", 0) // 1000
            cur_orb = int(data.get("orbital_position", 0) or 0)
            if feed_freq and abs(int(cur_freq) - int(feed_freq)) > 4:
                return False
            if feed_sr and abs(int(cur_sr) - int(feed_sr)) > 15:
                return False
            exp_orb = position_to_int(feed_pos)
            if exp_orb and cur_orb:
                diff = abs(cur_orb - exp_orb) % 3600
                if min(diff, 3600 - diff) > 5:
                    return False
            return True
        except Exception:
            return False

    def _tick(self):
        global _pusher
        self.tries += 1
        stop_timer(self.timer)
        try:
            if not self._is_on_expected_transponder():
                if self.tries >= TUNE_WAIT_TRIES:
                    log_debug("PostScan: not on expected transponder, stopping")
                    _pusher = None
                else:
                    start_timer(self.timer, POLL_MS, True, self._tick)
                return

            if not self.cw:
                if self._is_on_expected_transponder():
                    ref = self.session.nav.getCurrentlyPlayingServiceReference()
                    if ref is not None:
                        save_service_reference(self.session, self.feed, ref.toString(), update_bouquet=False)
                        build_enigma2_bouquet()
                _pusher = None
                return

            if _service_has_biss(self.session):
                _pusher = None
                if _feed_already_has_key(self.session, self.feed):
                    log_debug("PostScan: feed already has key, skipping silently")
                    return
                self._apply_biss_key()
            elif self.tries >= POLL_MAX_TRIES:
                log_debug("PostScan: BISS CAID not detected within timeout (FTA or slow PMT)")
                _pusher = None
            else:
                start_timer(self.timer, POLL_MS, True, self._tick)
        except Exception as e:
            log_debug("_PostScanProcessor._tick error: %s" % str(e))
            _pusher = None

    def _apply_biss_key(self):
        session = self.session
        softcam = find_softcam_key()
        ok, keystr, already_existed = save_biss_key_directly(
            session, softcam, self.cw, self.feed)
        if not ok:
            session.open(
                MessageBox,
                "Failed to write BISS key to SoftCam.Key:\n%s" % softcam,
                MessageBox.TYPE_ERROR,
                timeout=6
            )
            return
        ref = session.nav.getCurrentlyPlayingServiceReference()
        if ref is not None:
            save_service_reference(session, self.feed, ref.toString(), update_bouquet=False)
            build_enigma2_bouquet()
        service_name = ""
        orb = get_current_orb_str(session)
        try:
            from ServiceReference import ServiceReference
            if ref:
                service_name = ServiceReference(ref).getServiceName()
        except Exception:
            pass
        freq_info = "%s %s %s" % (
            self.feed.get("freq", ""),
            self.feed.get("pol", ""),
            self.feed.get("sr", ""),
        )
        if already_existed:
            session.open(
                PomBissSuccessScreen,
                "Feed Ready (Key Already Active)!",
                service_name,
                freq_info,
                orb,
                self.cw,
                3,
                None
            )
            return

        def after_popup():
            def on_emu_restarted(_ok):
                try:
                    if hasattr(session, "nav") and session.nav:
                        ref_now = session.nav.getCurrentlyPlayingServiceReference()
                        if ref_now:
                            session.nav.playService(ref_now)
                except Exception as e:
                    log_debug("retune after emu restart error: %s" % str(e))

            restart_emulator_async(on_finished=on_emu_restarted)

        session.open(
            PomBissSuccessScreen,
            "BISS Key Saved! Reloading Cam...",
            service_name,
            freq_info,
            orb,
            self.cw,
            4,
            after_popup
        )


def push_key_to_keyadder(session, cw, feed=None):
    """Unified post-scan entry point for BISS key injection + M3U/Bouquet save."""
    global _pusher
    if _pusher is not None:
        stop_timer(_pusher.timer)
    _pusher = _PostScanProcessor(session, cw, feed)


# ============================================================
# Image Detection & Lazy Dispatcher
# ============================================================
def _detect_python():
    return 2 if sys.version_info[0] == 2 else 3


def _read_file_safe(path):
    try:
        if os.path.exists(path):
            with open(path, "r") as f:
                return f.read().lower()
    except Exception:
        pass
    return ""


def _detect_image():
    combined = " ".join([
        _read_file_safe("/etc/issue"),
        _read_file_safe("/etc/image-version"),
        _read_file_safe("/etc/os-release"),
        _read_file_safe("/etc/version"),
    ])
    if "openbh" in combined or "blackhole" in combined or "openblackhole" in combined:
        return "obh"
    if "openpli" in combined:
        return "pli"
    if "openatv" in combined:
        return "atv"
    if "dreamos" in combined or "dreamelite" in combined or "newenigma" in combined:
        return "dream"
    if os.path.exists("/etc/opkg/openbh-feed.conf"):
        return "obh"
    if os.path.exists("/etc/opkg/openpli-feed.conf"):
        return "pli"
    if os.path.exists("/etc/opkg/openatv-feed.conf"):
        return "atv"
    return "unknown"


def _try_import(module_name):
    try:
        full_path = "Plugins.Extensions.PomBiss." + module_name
        mod = __import__(full_path, fromlist=[module_name])
        log_debug("Loaded signalfinder impl: %s" % module_name)
        return mod
    except Exception as e:
        log_debug("Failed loading %s: %s" % (module_name, str(e)))
        return None


def _get_impl():
    global _impl, _impl_loaded
    if _impl_loaded:
        return _impl
    _impl_loaded = True
    image = _detect_image()
    log_debug("Dispatcher detected: Python %d, Image %s" % (_detect_python(), image))
    order_map = {
        "obh": ["signalfinder_obh", "signalfinder_atv", "signalfinder_pli_py2"],
        "pli": ["signalfinder_pli_py2", "signalfinder_atv", "signalfinder_obh"],
        "atv": ["signalfinder_atv", "signalfinder_obh", "signalfinder_pli_py2"],
        "dream": ["signalfinder_atv", "signalfinder_obh", "signalfinder_pli_py2"],
    }
    candidates = order_map.get(image, ["signalfinder_atv", "signalfinder_obh", "signalfinder_pli_py2"])
    for name in candidates:
        mod = _try_import(name)
        if mod is not None:
            _impl = mod
            return _impl
    return None


def open_signal_finder(session, feed):
    impl = _get_impl()
    if impl is None:
        session.open(
            MessageBox,
            "Signal finder module could not be loaded!\nPlease reinstall PomBiss.",
            MessageBox.TYPE_ERROR,
            timeout=6
        )
        return
    try:
        impl.open_signal_finder(session, feed)
    except Exception as e:
        log_debug("open_signal_finder error: %s" % str(e))
        session.open(MessageBox, "SignalFinder Error:\n%s" % str(e), MessageBox.TYPE_ERROR, timeout=6)


def get_info():
    impl = _get_impl()
    return {
        "python": _detect_python(),
        "image": _detect_image(),
        "loaded_module": impl.__name__ if impl else None,
    }        