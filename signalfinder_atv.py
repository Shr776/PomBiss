# -*- coding: utf-8 -*-
"""
Signalfinder Implementation for OpenATV - PomBiss v10.0
- Uses unified core engine from signalfinder.py
- Supports OpenATV SignalFinder with automatic fallback to Satfinder / ScanSetup
- Registers scanned feeds into M3U & Enigma2 TV Bouquet (same logic as OBH)
- No duplicate BISS keys, feed name from `main` field, grouped by satellite
"""
from __future__ import print_function
from enigma import (
    eDVBFrontendParametersSatellite,
    eTimer,
    eComponentScan,
)
from Components.NimManager import nimmanager
from Screens.MessageBox import MessageBox
from Screens.ServiceScan import ServiceScan

from . import signalfinder as core
from . import signalfinder_obh


def log_debug(msg):
    core.log_debug("[ATV] %s" % msg)


def open_signal_finder(session, feed):
    try:
        log_debug("=== START OpenATV SignalFinder v10.0 ===")
        satpos = core.position_to_int(feed.get("position", "0"))
        sat_name = feed.get("sat", "")
        feid, sat_idx = core.get_tuner_for_position(satpos, sat_name)

        if feid is None:
            session.open(MessageBox, "No configured DVB-S/S2 tuner found!", MessageBox.TYPE_ERROR, timeout=6)
            return

        try:
            from Plugins.SystemPlugins.Signalfinder.plugin import SignalFinder
        except ImportError:
            log_debug("SystemPlugins.Signalfinder missing -> falling back to Satfinder/OBH handler")
            signalfinder_obh.open_signal_finder(session, feed)
            return

        FEED_FREQ = int(feed.get("freq", 0))
        FEED_SR = int(feed.get("sr", 0))
        FEED_POL = core.pol_to_int(feed.get("pol", "H"))
        FEED_FEID = feid
        FEED_SAT_IDX = sat_idx

        SP = eDVBFrontendParametersSatellite
        NO_STREAM = getattr(SP, "No_Stream_Id_Filter", -1)
        NO_T2MI = getattr(SP, "No_T2MI_PLP_Id", -1)
        T2MI_DEFAULT_PID = getattr(SP, "T2MI_Default_Pid", 0x1FFF)
        PLS_DEFAULT_GOLD = getattr(SP, "PLS_Default_Gold_Code", 0)
        PLS_GOLD = getattr(SP, "PLS_Gold", 0)

        scan_state = {"triggered": False}

        class PomBissATVSignalFinder(SignalFinder):
            def __init__(self, session):
                SignalFinder.__init__(self, session)
                self._pombiss_ready = False
                self._pombiss_retries = 0
                self._pombiss_timer = eTimer()
                self.onClose.append(self._pombiss_cleanup)
                core.start_timer(self._pombiss_timer, 300, False, self._pombiss_apply)

            def _pombiss_cleanup(self):
                core.stop_timer(self._pombiss_timer)

            def _pombiss_apply(self):
                if self._pombiss_ready:
                    return
                self._pombiss_retries += 1
                if not getattr(self, "frontend", None) or not getattr(self, "tuner", None):
                    if self._pombiss_retries > 25:
                        core.stop_timer(self._pombiss_timer)
                    return

                self._pombiss_ready = True
                core.stop_timer(self._pombiss_timer)
                log_debug("Frontend ready -> applying feed transponder parameters")

                try:
                    if getattr(self, "scan_nims", None):
                        try:
                            self.scan_nims.value = str(FEED_FEID)
                        except Exception:
                            pass

                    if FEED_SAT_IDX is not None and hasattr(self, "scan_satselection"):
                        try:
                            if len(self.scan_satselection) > FEED_FEID:
                                self.scan_satselection[FEED_FEID].value = FEED_SAT_IDX
                        except Exception:
                            pass

                    if getattr(self, "scan_type", None):
                        try:
                            self.scan_type.value = "single_transponder"
                        except Exception:
                            pass

                    ss = getattr(self, "scan_sat", None)
                    if ss is not None:
                        for attr, val in [
                            ("frequency", FEED_FREQ),
                            ("symbolrate", FEED_SR),
                            ("polarization", FEED_POL),
                            ("system", SP.System_DVB_S2),
                            ("modulation", SP.Modulation_8PSK),
                            ("fec", SP.FEC_Auto),
                            ("fec_s2", SP.FEC_Auto),
                            ("rolloff", getattr(SP, "RollOff_alpha_0_35", 0)),
                            ("inversion", SP.Inversion_Unknown),
                            ("is_id_bool", False),
                            ("is_id", NO_STREAM),
                            ("pls_mode", PLS_GOLD),
                            ("pls_code", PLS_DEFAULT_GOLD),
                            ("t2mi_plp_id_bool", False),
                            ("t2mi_plp_id", NO_T2MI),
                            ("t2mi_pid", T2MI_DEFAULT_PID),
                        ]:
                            try:
                                if hasattr(ss, attr):
                                    getattr(ss, attr).value = val
                            except Exception:
                                pass
                        try:
                            if hasattr(ss, "pilot"):
                                ss.pilot.value = getattr(SP, "Pilot_Unknown", getattr(SP, "Pilot_Auto", 2))
                        except Exception:
                            pass

                    try:
                        self.createSetup()
                    except Exception as e:
                        log_debug("createSetup warning: %s" % str(e))
                    try:
                        self.retune()
                    except Exception as e:
                        log_debug("retune warning: %s" % str(e))
                except Exception as e:
                    log_debug("_pombiss_apply error: %s" % str(e))

            def keyGo(self):
                if not self._pombiss_ready:
                    return
                try:
                    parm = SP()
                    parm.frequency = FEED_FREQ * 1000
                    parm.symbol_rate = FEED_SR * 1000
                    parm.polarisation = FEED_POL
                    parm.system = SP.System_DVB_S2
                    parm.modulation = SP.Modulation_8PSK
                    parm.fec = SP.FEC_Auto
                    parm.inversion = SP.Inversion_Unknown

                    if hasattr(SP, "RollOff_alpha_0_35"):
                        try:
                            parm.rolloff = SP.RollOff_alpha_0_35
                        except Exception:
                            pass
                    try:
                        parm.pilot = getattr(SP, "Pilot_Unknown", getattr(SP, "Pilot_Auto", 2))
                    except Exception:
                        pass

                    for attr, val in [
                        ("is_id", NO_STREAM),
                        ("pls_mode", PLS_GOLD),
                        ("pls_code", PLS_DEFAULT_GOLD),
                        ("t2mi_plp_id", NO_T2MI),
                        ("t2mi_pid", T2MI_DEFAULT_PID),
                    ]:
                        try:
                            if hasattr(parm, attr):
                                setattr(parm, attr, val)
                        except Exception:
                            pass

                    try:
                        sat_list = nimmanager.getSatListForNim(FEED_FEID)
                        if FEED_SAT_IDX is not None and FEED_SAT_IDX < len(sat_list):
                            parm.orbital_position = sat_list[FEED_SAT_IDX][0]
                        else:
                            parm.orbital_position = satpos
                    except Exception:
                        parm.orbital_position = satpos

                    tlist = [parm]
                except Exception as e:
                    log_debug("transponder build error: %s" % str(e))
                    return

                flags = 0
                try:
                    if getattr(self, "scan_networkScan", None) and self.scan_networkScan.value:
                        flags |= eComponentScan.scanNetworkSearch
                    if getattr(self, "scan_onlyfree", None) and self.scan_onlyfree.value:
                        flags |= eComponentScan.scanOnlyFree
                    for x in self["config"].list:
                        try:
                            x[1].save()
                        except Exception:
                            pass
                except Exception:
                    pass

                try:
                    self.tuneTimer.stop()
                except Exception:
                    pass
                try:
                    self.deInitFrontend()
                except Exception:
                    pass

                scan_state["triggered"] = True
                self.session.openWithCallback(
                    self.serviceScanFinished,
                    ServiceScan,
                    [{"transponders": tlist, "feid": FEED_FEID, "flags": flags}]
                )

            def serviceScanFinished(self, answer=None):
                log_debug("ServiceScan finished: %s" % str(answer))
                try:
                    if answer is not True:
                        self.session.openWithCallback(
                            self.restartSignalFinder,
                            MessageBox,
                            "Do you want to scan another transponder/satellite?",
                            MessageBox.TYPE_YESNO,
                            timeout=10
                        )
                    elif answer is True:
                        self.restartPrevService(True)
                except Exception as e:
                    log_debug("serviceScanFinished error: %s" % str(e))

        def on_closed(answer=None):
            log_debug("ATV SignalFinder closed (scan_triggered=%s)" % scan_state["triggered"])
            cw = feed.get("cw", "")
            if cw:
                core.push_key_to_keyadder(session, cw, feed)

        session.openWithCallback(on_closed, PomBissATVSignalFinder)

    except Exception as e:
        log_debug("FATAL error: %s" % str(e))
        session.open(MessageBox, "SignalFinder Error:\n%s" % str(e), MessageBox.TYPE_ERROR, timeout=6)


def push_key_to_keyadder(session, cw, feed=None):
    core.push_key_to_keyadder(session, cw, feed)