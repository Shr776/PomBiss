# -*- coding: utf-8 -*-
"""
Signalfinder Implementation for OpenBlackHole / Satfinder - PomBiss v10.0
- Uses unified core engine from signalfinder.py
- Smart multi-tuner & DiSEqC selection via core.get_tuner_for_position
- Clean fallback to ScanSetup if Satfinder plugin is unavailable
"""
from __future__ import print_function
from enigma import (
    eDVBFrontendParametersSatellite,
    eTimer,
)
from Screens.MessageBox import MessageBox

from . import signalfinder as core


def log_debug(msg):
    core.log_debug("[OBH] %s" % msg)


def _build_custom_satfinder(feed, feid, sat_idx):
    from Plugins.SystemPlugins.Satfinder.plugin import Satfinder

    freq = int(feed.get("freq", 0))
    sr = int(feed.get("sr", 0))
    pol_int = core.pol_to_int(feed.get("pol", "H"))
    SP = eDVBFrontendParametersSatellite

    class PomBissOBHSatfinder(Satfinder):
        def __init__(self, session):
            Satfinder.__init__(self, session)
            self._pombiss_applied = False
            self._pombiss_retries = 0
            self._pombiss_timer = eTimer()
            self.onClose.append(self._pombiss_cleanup)
            core.start_timer(self._pombiss_timer, 350, False, self._pombiss_apply)

        def _pombiss_cleanup(self):
            core.stop_timer(self._pombiss_timer)

        def _pombiss_apply(self):
            if self._pombiss_applied:
                return
            self._pombiss_retries += 1
            if not getattr(self, "tuner", None) or not getattr(self, "frontend", None):
                if self._pombiss_retries >= 22:
                    core.stop_timer(self._pombiss_timer)
                return

            self._pombiss_applied = True
            core.stop_timer(self._pombiss_timer)
            log_debug("Satfinder frontend ready -> applying feed params")

            try:
                if getattr(self, "scan_nims", None):
                    try:
                        self.scan_nims.value = str(feid)
                    except Exception:
                        pass

                if sat_idx is not None and hasattr(self, "scan_satselection"):
                    try:
                        if len(self.scan_satselection) > feid:
                            self.scan_satselection[feid].value = sat_idx
                    except Exception:
                        pass

                for tune_attr in ("tuning_type", "scan_type"):
                    if getattr(self, tune_attr, None):
                        try:
                            getattr(self, tune_attr).value = "single_transponder"
                        except Exception:
                            pass

                ss = getattr(self, "scan_sat", None)
                if ss is not None:
                    for attr, val in [
                        ("frequency", freq),
                        ("symbolrate", sr),
                        ("polarization", pol_int),
                        ("system", SP.System_DVB_S2),
                        ("modulation", SP.Modulation_8PSK),
                        ("fec_s2", SP.FEC_Auto),
                        ("fec", SP.FEC_Auto),
                        ("pilot", getattr(SP, "Pilot_Auto", 2)),
                        ("rolloff", getattr(SP, "RollOff_alpha_0_35", 0)),
                        ("inversion", SP.Inversion_Unknown),
                    ]:
                        try:
                            if hasattr(ss, attr):
                                getattr(ss, attr).value = val
                        except Exception:
                            pass

                try:
                    self.createSetup()
                except Exception as e:
                    log_debug("createSetup warning: %s" % str(e))

                try:
                    if hasattr(self, "retune"):
                        self.retune()
                except Exception as e:
                    log_debug("retune warning: %s" % str(e))
            except Exception as e:
                log_debug("_pombiss_apply error: %s" % str(e))

    return PomBissOBHSatfinder


def open_signal_finder(session, feed):
    saved_ref = None
    try:
        saved_ref = session.nav.getCurrentlyPlayingServiceReference()
    except Exception:
        pass

    try:
        log_debug("=== START OpenBlackHole Satfinder v10.0 ===")
        satpos = core.position_to_int(feed.get("position", "0"))
        sat_name = feed.get("sat", "")
        feid, sat_idx = core.get_tuner_for_position(satpos, sat_name)

        if feid is None:
            session.open(MessageBox, "No configured DVB-S/S2 tuner found!", MessageBox.TYPE_ERROR, timeout=6)
            return

        if sat_idx is None:
            sat_idx = 0

        CustomSatfinder = None
        try:
            CustomSatfinder = _build_custom_satfinder(feed, feid, sat_idx)
        except ImportError as e:
            log_debug("Satfinder import unavailable (%s) -> using ScanSetup fallback" % str(e))
        except Exception as e:
            log_debug("Satfinder build error: %s" % str(e))

        if CustomSatfinder is not None:
            def on_close(answer=None):
                log_debug("OBH Satfinder closed -> running post-scan processor")
                core.push_key_to_keyadder(session, feed.get("cw", ""), feed)

            session.openWithCallback(on_close, CustomSatfinder)
            return

        # Fallback to Enigma2 built-in ScanSetup
        from Screens.ScanSetup import ScanSetup
        SP = eDVBFrontendParametersSatellite

        class PomBissFallbackScanSetup(ScanSetup):
            def __init__(self, session):
                ScanSetup.__init__(self, session)
                self.onLayoutFinish.append(self._apply)

            def _apply(self):
                try:
                    if getattr(self, "scan_nims", None):
                        self.scan_nims.value = str(feid)
                    if hasattr(self, "scan_satselection") and len(self.scan_satselection) > feid:
                        self.scan_satselection[feid].value = sat_idx
                    ss = getattr(self, "scan_sat", None)
                    if ss is not None:
                        ss.frequency.value = int(feed.get("freq", 0))
                        ss.symbolrate.value = int(feed.get("sr", 0))
                        ss.polarization.value = core.pol_to_int(feed.get("pol", "H"))
                        ss.system.value = SP.System_DVB_S2
                        ss.modulation.value = SP.Modulation_8PSK
                    self.createSetup()
                except Exception as e:
                    log_debug("ScanSetup apply error: %s" % str(e))

            def startScanCallback(self, answer=None):
                self.doCloseRecursive()
                if answer:
                    core.push_key_to_keyadder(self.session, feed.get("cw", ""), feed)

        session.open(PomBissFallbackScanSetup)

    except Exception as e:
        log_debug("OBH open_signal_finder error: %s" % str(e))
        try:
            if saved_ref:
                session.nav.playService(saved_ref)
        except Exception:
            pass
        session.open(MessageBox, "Satfinder Error:\n%s" % str(e), MessageBox.TYPE_ERROR, timeout=6)


def push_key_to_keyadder(session, cw, feed=None):
    core.push_key_to_keyadder(session, cw, feed)