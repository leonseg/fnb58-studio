"""FNB58 Studio — logiciel PC pour testeur USB FNIRSI FNB58 (et FNB48 / FNB48S / C1).

Protocole HID (interface 3) : init aa81, aa82, aa82 puis aa83 chaque seconde.
Paquets type 0x04 = 4 echantillons de 15 octets, CRC-8 (poly 0x39, init 0x42), ~100 ech/s.
"""
import csv
import json
import math
import os
import sys
import time
from collections import deque
from datetime import datetime

import numpy as np
import hid
from PySide6.QtCore import Qt, QThread, Signal, QTimer, QSettings
from PySide6.QtGui import QFont, QColor, QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
    QGridLayout, QGroupBox, QCheckBox, QDoubleSpinBox, QSpinBox, QComboBox, QTabWidget,
    QTableWidget, QTableWidgetItem, QPlainTextEdit, QFileDialog, QMessageBox, QFrame,
    QScrollArea, QHeaderView, QToolBar, QSizePolicy, QProgressBar,
)
import pyqtgraph as pg

APP_NAME = "FNB58 Studio"
VERSION = "1.5"

# --no-usb (ou FNB58_NO_USB=1) : aucune detection USB, pour tester l'interface sans risque
NO_USB = os.environ.get("FNB58_NO_USB", "").strip() == "1"

IS_MAC = sys.platform == "darwin"
OS_NAME = "macOS" if IS_MAC else "Windows"
# macOS compte 72 pt par pouce (Windows 96) : memes tailles visuelles qu'a l'ecran Windows
FONT_SCALE = 4 / 3 if IS_MAC else 1.0
# Cmd+Espace = Spotlight sur Mac : figer devient Cmd+P (Ctrl = Cmd pour Qt sur Mac)
PAUSE_KEY = "Ctrl+P" if IS_MAC else "Ctrl+Space"


def key_text(seq):
    """Raccourci lisible en francais (⌘R sur Mac, Ctrl+R sur Windows)."""
    ks = QKeySequence(seq).toString(QKeySequence.NativeText)
    return ks.replace("Space", "Espace").replace("Shift", "Maj")


def make_settings():
    """Reglages de l'application ; FNB58_SETTINGS=<fichier.ini> les isole (tests, captures)."""
    path = os.environ.get("FNB58_SETTINGS", "").strip()
    if path:
        return QSettings(path, QSettings.IniFormat)
    return QSettings("leonseg", "FNB58Studio")

# (vid, pid, nom, fnb58_like)
DEVICES = [
    (0x2E3C, 0x5558, "FNIRSI FNB58", True),
    (0x2E3C, 0x0049, "FNIRSI FNB48S", True),
    (0x0483, 0x003A, "FNIRSI FNB48", False),
    (0x0483, 0x003B, "FNIRSI C1", False),
]

def crc8(data, poly=0x39, init=0x42):
    c = init
    for b in data:
        c ^= b
        for _ in range(8):
            c = ((c << 1) ^ poly) & 0xFF if c & 0x80 else (c << 1) & 0xFF
    return c


# Commandes HID (trames 64 octets : AA, cmd, donnees, zeros, CRC-8 sur octets 1..62).
# Reconstituees du logiciel officiel FNIRSI UsbMeter v0.0.6 (analyse statique) et verifiees
# sur l'appareil : 81 info, 82 demarrer flux, 83 maintien, 84 info enregistrement hors-ligne,
# 85 debut transfert, 86 paquet suivant, 87 abandon transfert, 88 declencher, 89 relacher.
CMD_GET_INFO, CMD_START_STREAM, CMD_KEEPALIVE = 0x81, 0x82, 0x83
CMD_REC_INFO, CMD_REC_BEGIN, CMD_REC_NEXT, CMD_REC_ABORT = 0x84, 0x85, 0x86, 0x87
CMD_TRIGGER, CMD_RELEASE = 0x88, 0x89

# Declenchement : index de protocole (octet 2) + tension en mV (u16 LE)
TRIGGER_PROTOCOLS = [
    ("QC 2.0", [5000, 9000, 12000, 20000]),
    ("QC 3.0", list(range(3600, 20001, 200))),
    ("Huawei FCP", [5000, 9000, 12000]),
    ("Huawei SCP", list(range(3300, 10001, 20))),
    ("Samsung AFC", [9000, 12000]),
]


def make_frame(cmd, payload=b""):
    inner = bytes([cmd]) + bytes(payload) + bytes(61 - len(payload))
    return b"\xaa" + inner + bytes([crc8(inner)])


CMD_INFO = make_frame(CMD_GET_INFO)
CMD_START = make_frame(CMD_START_STREAM)
CMD_REFRESH = make_frame(CMD_KEEPALIVE)
assert CMD_INFO[-1] == 0x8E and CMD_START[-1] == 0x96 and CMD_REFRESH[-1] == 0x9E

# colonnes des echantillons
C_T, C_V, C_I, C_P, C_DP, C_DN, C_TEMP = range(7)
NCOL = 7

# Themes : gris neutres (pas de teinte bleue). La couleur ne sert qu'aux courbes, a l'accent
# systeme, au rouge de l'enregistrement et des alarmes. Courbes : convention oscilloscope
# (V cyan, I jaune, P magenta) ; aucune courbe n'est rouge.
THEMES = {
    "dark": {
        "window": "#1F1F1F", "surface": "#272727", "surface_alt": "#2E2E2E",
        "control": "#2D2D2D", "control_hover": "#363636", "control_pressed": "#242424",
        "border": "#3C3C3C", "divider": "#303030", "text": "#E4E4E4", "text_2": "#A3A3A3",
        "text_disabled": "#6A6A6A", "accent": "#4F9FE6", "ok": "#4CB867", "warn": "#E0A526",
        "error": "#F0524F", "rec": "#E5484D", "plot_bg": "#141414", "plot_axis": "#6B6B6B",
        "plot_tick_text": "#A8A8A8", "plot_cursor": "#A3A3A3", "grid_alpha": 0.30,
        "V": "#3CC8E0", "I": "#F2C744", "P": "#E06BD8", "DP": "#67C76F", "DN": "#F0954A",
        "T": "#A99BF0",
    },
    "light": {
        "window": "#F3F3F3", "surface": "#FFFFFF", "surface_alt": "#F7F7F7",
        "control": "#FBFBFB", "control_hover": "#F0F0F0", "control_pressed": "#E8E8E8",
        "border": "#D0D0D0", "divider": "#E5E5E5", "text": "#1A1A1A", "text_2": "#5E5E5E",
        "text_disabled": "#A0A0A0", "accent": "#0F6CBD", "ok": "#107C10", "warn": "#9D5D00",
        "error": "#C42B1C", "rec": "#C42B1C", "plot_bg": "#FFFFFF", "plot_axis": "#8A8A8A",
        "plot_tick_text": "#5C5C5C", "plot_cursor": "#5E5E5E", "grid_alpha": 0.25,
        "V": "#007C99", "I": "#A87C00", "P": "#A2389C", "DP": "#2B7A33", "DN": "#B85A0F",
        "T": "#5B4BC4",
    },
}
# theme courant : rempli par set_theme() ; on lit toujours T[...] au moment de dessiner
T = {}


def decode_packet(r):
    """Retourne (type, contenu) ; ("crc", None) si CRC faux ; None si inconnu."""
    if len(r) < 64 or r[0] != 0xAA:
        return None
    if crc8(r[1:63]) != r[63]:
        return ("crc", None)
    t = r[1]
    if t == 0x04:
        out = []
        for k in range(4):
            o = 2 + 15 * k
            v = int.from_bytes(r[o:o + 4], "little") / 1e5
            i = int.from_bytes(r[o + 4:o + 8], "little") / 1e5
            dp = int.from_bytes(r[o + 8:o + 10], "little") / 1e3
            dn = int.from_bytes(r[o + 10:o + 12], "little") / 1e3
            temp = int.from_bytes(r[o + 13:o + 15], "little") / 10.0
            if r[o + 12] == 0:          # octet 12 = signe de la temperature
                temp = -temp
            out.append((v, i, dp, dn, temp))
        return ("data", out)
    if t == 0x03:
        return ("info", bytes(r[2:18]))
    if t == 0x05:                       # en-tete enregistrement hors-ligne
        count = int.from_bytes(r[2:4], "little")
        rate = int.from_bytes(r[6:10], "little") / 1000.0   # ech/s
        return ("rec_info", (count, rate))
    if t == 0x06:                       # paquet de points : n x (V u32, I u32) / 1e5
        n = min(r[2], 7)
        pts = []
        for k in range(n):
            o = 3 + 8 * k
            pts.append((int.from_bytes(r[o:o + 4], "little") / 1e5,
                        int.from_bytes(r[o + 4:o + 8], "little") / 1e5))
        return ("rec_chunk", pts)
    if t == 0x07:
        return ("trig_ok", None)
    if t == 0x08:
        return ("trig_fail", None)
    return ("other", bytes(r[:16]))


# ----------------------------------------------------------------------------- acquisition
class Acquisition(QThread):
    samples = Signal(object)          # np.ndarray (n, NCOL)
    status = Signal(str, bool)        # texte, connecte
    info = Signal(str)                # journal
    rec_progress = Signal(int, int)   # recus, total
    rec_done = Signal(object, float)  # np.ndarray (n, 2) V/I, ech/s
    rec_failed = Signal(str)
    trig_result = Signal(bool)        # reponse 07/08 de l'appareil

    REC_TIMEOUT = 3.0

    def __init__(self, demo=False, no_usb=False):
        super().__init__()
        self.demo = demo
        self.no_usb = no_usb or NO_USB    # --no-usb : jamais d'enumeration ni d'ouverture HID
        self._stop = False
        self.rate = 100.0             # ech/s mesure
        self.crc_errors = 0
        self.t_index = 0              # compteur d'echantillons -> temps base sur l'echantillonnage
        self._cmds = deque()          # commandes a envoyer (thread-safe pour append/popleft)
        self.trigger_active = False
        self._rec = None              # etat du transfert hors-ligne

    def stop(self):
        self._stop = True

    # --- API appelee depuis l'interface (thread GUI) ---
    def send_trigger(self, proto_index, millivolts):
        self._cmds.append(("trigger", proto_index, millivolts))

    def send_release(self):
        self._cmds.append(("release",))

    def start_import(self):
        self._cmds.append(("import",))

    def _find(self):
        for vid, pid, name, like58 in DEVICES:
            for d in hid.enumerate(vid, pid):
                # FNB58/48S : HID sur interface 3 ; FNB48/C1 : interface 0
                if d.get("interface_number") in (3, 0, -1):
                    if like58 and d.get("interface_number") != 3:
                        continue
                    return d, name, like58
        return None

    def _emit(self, buf):
        if not buf:
            return
        a = np.empty((len(buf), NCOL))
        period = 1.0 / self.rate
        for n, (v, i, dp, dn, t) in enumerate(buf):
            a[n] = (self.t_index * period, v, i, v * i, dp, dn, t)
            self.t_index += 1
        self.samples.emit(a)

    def run(self):
        if self.demo:
            self._run_demo()
            return
        if self.no_usb:
            self.status.emit("USB désactivé (--no-usb)", False)
            while not self._stop:
                self._fail_pending("USB désactivé")
                self.msleep(200)
            return
        announced_absent = False
        while not self._stop:
            found = self._find()
            if not found:
                if not announced_absent:
                    self.status.emit("Déconnecté — branchez le FNB58 (port PC)", False)
                    announced_absent = True
                self._fail_pending("appareil déconnecté")
                self.msleep(700)
                continue
            announced_absent = False
            d, name, like58 = found
            h = hid.device()
            try:
                h.open_path(d["path"])
            except Exception as e:  # noqa: BLE001
                self.status.emit(f"Impossible d'ouvrir {name} : {e}", False)
                self.msleep(1500)
                continue
            try:
                self._session(h, name, like58)
            except Exception as e:  # noqa: BLE001
                self.info.emit(f"Erreur de communication : {e}")
            finally:
                if self.trigger_active:
                    try:
                        self._write(h, make_frame(CMD_RELEASE))
                        self.trigger_active = False
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    h.close()
                except Exception:  # noqa: BLE001
                    pass
            self._fail_pending("connexion perdue")
            if not self._stop:
                self.status.emit("Connexion perdue — reconnexion…", False)
                self.msleep(800)

    def _fail_pending(self, why):
        if self._rec is not None:
            self._rec = None
            self.rec_failed.emit(why)
        while self._cmds:
            c = self._cmds.popleft()
            if c[0] == "import":
                self.rec_failed.emit(why)

    def _write(self, h, cmd):
        r = h.write(b"\x00" + cmd)
        if r <= 0:
            raise IOError(f"écriture HID refusée ({h.error()})")

    def _do_command(self, h, c):
        if c[0] == "trigger":
            _, p, mv = c
            self._write(h, make_frame(CMD_TRIGGER, bytes([p]) + int(mv).to_bytes(2, "little")))
            self.trigger_active = True
        elif c[0] == "release":
            self._write(h, make_frame(CMD_RELEASE))
            self.trigger_active = False
        elif c[0] == "import":
            if self._rec is not None:
                return
            self._rec = {"state": "info", "deadline": time.monotonic() + self.REC_TIMEOUT,
                         "pts": [], "count": 0, "rate": 0.0}
            self._write(h, make_frame(CMD_REC_INFO))

    def _on_rec(self, h, kind, val):
        rec = self._rec
        if rec is None:
            return
        if kind == "rec_info" and rec["state"] == "info":
            count, rate = val
            if count == 0:
                self._rec = None
                self.rec_done.emit(np.zeros((0, 2)), rate)
                return
            rec.update(state="data", count=count, rate=rate if rate > 0 else 1.0)
            self.rec_progress.emit(0, count)
            self._write(h, make_frame(CMD_REC_BEGIN))
            self._write(h, make_frame(CMD_REC_NEXT))
        elif kind == "rec_chunk" and rec["state"] == "data":
            rec["pts"].extend(val)
            got = len(rec["pts"])
            self.rec_progress.emit(min(got, rec["count"]), rec["count"])
            if got >= rec["count"] or not val:
                self._rec = None
                arr = np.array(rec["pts"][:rec["count"]], dtype=float).reshape(-1, 2)
                self.rec_done.emit(arr, rec["rate"])
                return
            self._write(h, make_frame(CMD_REC_NEXT))
        else:
            return
        if self._rec is not None:
            self._rec["deadline"] = time.monotonic() + self.REC_TIMEOUT

    def _session(self, h, name, like58):
        self._write(h, CMD_INFO)
        self.msleep(50)
        self._write(h, CMD_START)
        self.msleep(50)
        self._write(h, CMD_START if like58 else CMD_REFRESH)
        refresh = 1.0 if like58 else 0.003
        self.status.emit(f"Connecté : {name}", True)
        self.info.emit(f"Connecté à {name}")
        next_refresh = time.monotonic() + refresh
        last_alive = time.monotonic()
        last_emit = time.monotonic()
        rate_t0, rate_n = time.monotonic(), 0
        buf = []
        while not self._stop:
            while self._cmds:
                self._do_command(h, self._cmds.popleft())
            r = h.read(64, 50)
            now = time.monotonic()
            if r:
                res = decode_packet(bytes(r))
                if res is not None:
                    kind, val = res
                    if kind == "crc":
                        self.crc_errors += 1
                    else:
                        last_alive = now
                        if kind == "data":
                            buf.extend(val)
                            rate_n += len(val)
                        elif kind in ("rec_info", "rec_chunk"):
                            self._on_rec(h, kind, val)
                        elif kind in ("trig_ok", "trig_fail"):
                            self.trig_result.emit(kind == "trig_ok")
                        elif kind == "other":
                            self.info.emit(f"Paquet inconnu reçu : {val.hex()}")
            if self._rec is not None and now > self._rec["deadline"]:
                self._rec = None
                try:
                    self._write(h, make_frame(CMD_REC_ABORT))
                finally:
                    self.rec_failed.emit("l'appareil ne répond plus (délai dépassé)")
            if now - rate_t0 >= 5.0:
                if rate_n > 0:
                    meas = rate_n / (now - rate_t0)
                    self.rate = 0.8 * self.rate + 0.2 * meas
                rate_t0, rate_n = now, 0
            if now - last_emit >= 0.05 and buf:
                self._emit(buf)
                buf = []
                last_emit = now
            if now >= next_refresh:
                self._write(h, CMD_REFRESH)
                next_refresh = now + refresh
            if now - last_alive > 6.0:
                raise IOError("aucune donnée depuis 6 s")

    def _run_demo(self):
        self.status.emit("Mode DÉMO (données simulées)", True)
        self.info.emit("Mode démo démarré")
        t0 = time.monotonic()
        n = 0
        demo_v = None
        while not self._stop:
            self.msleep(50)
            while self._cmds:
                c = self._cmds.popleft()
                if c[0] == "trigger":
                    demo_v = c[2] / 1000.0
                    self.trigger_active = True
                    self.trig_result.emit(True)
                elif c[0] == "release":
                    demo_v = None
                    self.trigger_active = False
                elif c[0] == "import":
                    m = 600
                    k = np.arange(m)
                    pts = np.column_stack((5.05 + 0.02 * np.sin(k / 9),
                                           np.clip(2.1 - k / 400, 0.05, None)))
                    for done in range(0, m + 1, 140):
                        self.rec_progress.emit(min(done, m), m)
                        self.msleep(60)
                    self.rec_done.emit(pts, 1.0)
            target = int((time.monotonic() - t0) * 100)
            buf = []
            while n < target:
                s = n / 100.0
                phase = (s // 20) % 4
                vset = demo_v if demo_v is not None else [5.0, 9.0, 15.0, 20.0][int(phase)]
                v = vset + 0.02 * math.sin(s * 50) + np.random.normal(0, 0.005)
                i = max(0.0, 1.6 + 0.5 * math.sin(s / 7) + np.random.normal(0, 0.02))
                if s % 80 > 70:
                    i = 0.004
                buf.append((v, i, 0.6 if phase else 2.7, 0.0 if phase else 2.7, 30 + 5 * math.sin(s / 60)))
                n += 1
            self._emit(buf)


# ----------------------------------------------------------------------------- utilitaires
class Ring:
    def __init__(self, cap, cols):
        self.a = np.zeros((cap, cols))
        self.cap = cap
        self.n = 0
        self.i = 0

    def clear(self):
        self.n = 0
        self.i = 0

    def extend(self, x):
        m = len(x)
        if m >= self.cap:
            self.a[:] = x[-self.cap:]
            self.i, self.n = 0, self.cap
            return
        end = self.i + m
        if end <= self.cap:
            self.a[self.i:end] = x
        else:
            k = self.cap - self.i
            self.a[self.i:] = x[:k]
            self.a[:m - k] = x[k:]
        self.i = end % self.cap
        self.n = min(self.cap, self.n + m)

    def last(self, k=None):
        k = self.n if k is None else min(k, self.n)
        if k == 0:
            return self.a[:0]
        start = (self.i - k) % self.cap
        if start + k <= self.cap:
            return self.a[start:start + k]
        return np.concatenate((self.a[start:], self.a[:self.i]))


def fmt_dur(s):
    s = int(max(0, s))
    h, r = divmod(s, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_num(x, dec):
    return f"{x:.{dec}f}".replace(".", ",")


def fmt_t(s, tenths=True):
    """Temps de graphique : mm:ss (ou h:mm:ss), avec dixiemes optionnels."""
    base = fmt_dur(s)
    if not tenths:
        return base
    return f"{base},{int((max(0.0, s) % 1) * 10)}"


class TimeAxis(pg.AxisItem):
    def tickStrings(self, values, scale, spacing):
        return [fmt_t(v, tenths=spacing < 1) for v in values]


class FrAxis(pg.AxisItem):
    """Axe de valeurs avec virgule decimale et signe moins typographique."""
    def tickStrings(self, values, scale, spacing):
        return [s.replace(".", ",").replace("-", "\u2212")
                for s in super().tickStrings(values, scale, spacing)]


def guess_charge_mode(v, i, dp, dn):
    """Estimation du mode de charge d'apres VBUS et D+/D- (indicatif)."""
    def near(x, y, tol=0.25):
        return abs(x - y) <= tol

    level = ""
    for lv in (5, 9, 12, 15, 20, 28, 36, 48):
        if abs(v - lv) <= lv * 0.06:
            level = f"{lv} V fixe"
            break
    if not level:
        if v < 0.5:
            level = "absent"
        elif 3.0 <= v <= 21.5:
            level = "variable (PPS / AVS / QC 3)"
        else:
            level = f"{fmt_num(v, 2)} V"

    if v < 0.5:
        data = "—"
    elif near(dp, 2.7) and near(dn, 2.7):
        data = "Apple 2,4 A"
    elif near(dp, 2.7) and near(dn, 2.0):
        data = "Apple 2,1 A"
    elif near(dp, 2.0) and near(dn, 2.7):
        data = "Apple 1 A"
    elif near(dp, 2.0) and near(dn, 2.0):
        data = "Apple 0,5 A"
    elif near(dp, 1.2, 0.15) and near(dn, 1.2, 0.15):
        data = "Samsung 2 A (1,2 V)"
    elif near(dp, 3.3, 0.35) and near(dn, 0.6, 0.2):
        data = "QC 2.0 9 V"
    elif near(dp, 0.6, 0.2) and near(dn, 0.6, 0.2) and v > 10.5:
        data = "QC 2.0 12 V"
    elif near(dp, 3.3, 0.35) and near(dn, 3.3, 0.35):
        data = "QC 2.0 20 V"
    elif near(dp, 0.6, 0.2) and near(dn, 3.3, 0.35):
        data = "QC 3.0 (continu)"
    elif near(dp, 0.6, 0.2) and dn < 0.3:
        data = "BC1.2 / QC 5 V"
    elif abs(dp - dn) < 0.08 and 0.3 < dp < 2.2:
        data = "BC1.2 DCP (D+ = D−)"
    elif dp < 0.15 and dn < 0.15:
        data = "inactives (PD ou câble)"
    else:
        data = "inconnu"
    return level, data


PD_FIXED_MV = (5000, 9000, 12000, 15000, 20000, 28000, 36000, 48000)


def pd_level(v):
    """Niveau USB-PD d'apres VBUS mesure (V) -> (cle, libelle, tension nominale en mV ou None).

    cle : « none » (pas de VBUS), « 5v » (defaut), « fixed » (palier PD fixe), « pps » (PPS / AVS).
    Tolerance d'un palier fixe : max(0,3 V ; 5 %)."""
    if v is None or v < 0.5:
        return "none", "Pas de VBUS", None
    for mv in PD_FIXED_MV:
        nom = mv / 1000
        if abs(v - nom) <= max(0.3, 0.05 * nom):
            if mv == 5000:
                return "5v", "5 V (par défaut)", mv
            return "fixed", f"PD fixe {mv // 1000} V", mv
    return "pps", f"PPS / AVS ≈ {fmt_num(v, 2)} V", int(round(v * 50)) * 20


# ----------------------------------------------------------------------------- identite / theme
import html as _html          # noqa: E402
import tempfile               # noqa: E402
from PySide6.QtCore import QPointF, QRectF, QByteArray, QSize, QUrl              # noqa: E402
from PySide6.QtGui import (QIcon, QPixmap, QPainter, QImage, QPolygonF, QPen,  # noqa: E402
                           QLinearGradient, QGuiApplication, QPalette, QFontDatabase,
                           QFontMetricsF, QDesktopServices, QActionGroup)
from PySide6.QtSvg import QSvgRenderer                                         # noqa: E402
from PySide6.QtWidgets import QDialog, QTextBrowser, QToolButton, QDialogButtonBox  # noqa: E402


def app_icon_image(size):
    """Icone de l'application dessinee en code : carre arrondi sombre, eclair ambre, liseré cyan."""
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    s = float(size)
    m = max(0.5, s * 0.03)
    rect = QRectF(m, m, s - 2 * m, s - 2 * m)
    g = QLinearGradient(0, 0, 0, s)
    g.setColorAt(0, QColor("#24313d"))
    g.setColorAt(1, QColor("#12171c"))
    p.setBrush(g)
    p.setPen(QPen(QColor("#4FC3F7"), max(1.0, s * 0.045)))
    p.drawRoundedRect(rect, s * 0.22, s * 0.22)
    if size >= 48:                      # petite onde de mesure en bas (lisible seulement en grand)
        pen = QPen(QColor(79, 195, 247, 150), max(1.0, s * 0.022))
        p.setPen(pen)
        pts = [QPointF(s * (0.16 + 0.68 * k / 40),
                       s * (0.80 + 0.035 * math.sin(k / 40 * 4 * math.pi))) for k in range(41)]
        p.drawPolyline(QPolygonF(pts))
    bolt = [(0.60, 0.10), (0.27, 0.56), (0.47, 0.56), (0.40, 0.90),
            (0.74, 0.42), (0.53, 0.42), (0.60, 0.10)]
    gb = QLinearGradient(0, s * 0.1, 0, s * 0.9)
    gb.setColorAt(0, QColor("#FFE082"))
    gb.setColorAt(1, QColor("#FFA726"))
    p.setBrush(gb)
    if size >= 32:
        p.setPen(QPen(QColor("#12171c"), s * 0.02))
        k = 1.0
    else:                               # petites tailles : eclair plus gros, sans contour (plus net)
        p.setPen(Qt.NoPen)
        k = 1.14
    p.drawPolygon(QPolygonF([QPointF((0.5 + (x - 0.5) * k) * s, (0.5 + (y - 0.5) * k) * s)
                             for x, y in bolt]))
    p.end()
    return img


def app_icon():
    icon = QIcon()
    for sz in (16, 20, 24, 32, 40, 48, 64, 128, 256):
        icon.addPixmap(QPixmap.fromImage(app_icon_image(sz)))
    return icon


def save_icon_file(path="fnb58.ico"):
    """Ecrit l'icone .ico multi-tailles (pour PyInstaller --icon). Outil de build : Pillow requis."""
    from io import BytesIO
    from PIL import Image                   # import local : pas une dependance de l'application
    from PySide6.QtCore import QBuffer
    _app = QGuiApplication.instance() or QGuiApplication([])  # noqa: F841
    sizes = (16, 20, 24, 32, 40, 48, 64, 128, 256)
    imgs = []
    for sz in sizes:
        buf = QBuffer()
        buf.open(QBuffer.WriteOnly)
        app_icon_image(sz).save(buf, "PNG")
        imgs.append(Image.open(BytesIO(bytes(buf.data()))).convert("RGBA"))
    imgs[-1].save(path, format="ICO", sizes=[(s, s) for s in sizes], append_images=imgs[:-1])
    return path


def res_path(*parts):
    """Chemin d'une ressource, depuis les sources ou depuis l'exe PyInstaller --onefile."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *parts)


def rgba(color, alpha):
    c = QColor(color)
    return f"rgba({c.red()},{c.green()},{c.blue()},{alpha:.2f})"


def qcolor(color, alpha=1.0):
    c = QColor(color)
    c.setAlphaF(alpha)
    return c


_SYS_ACCENT = None


def _system_accent():
    """Accent Windows, lu une seule fois avant que la palette maison ne le masque."""
    global _SYS_ACCENT
    if _SYS_ACCENT is None:
        app = QGuiApplication.instance()
        c = None
        if app is not None:
            role = getattr(QPalette, "Accent", QPalette.Highlight)
            c = app.palette().color(role)
        _SYS_ACCENT = c.name() if c is not None and c.isValid() else ""
    return _SYS_ACCENT


def _accent_for(name):
    """Accent systeme ajuste au fond : clair sur fond sombre, fonce sur fond clair (contraste)."""
    base = _system_accent()
    if not base:
        return THEMES[name]["accent"]
    h, s, l, _a = QColor(base).getHslF()
    if s < 0.15:                                    # accent gris : repli sur le bleu par defaut
        return THEMES[name]["accent"]
    l = min(max(l, 0.55), 0.70) if name == "dark" else min(max(l, 0.30), 0.38)
    return QColor.fromHslF(max(h, 0.0), s, l).name()


def _luminance(color):
    c = QColor(color)

    def ch(x):
        x /= 255.0
        return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4
    return 0.2126 * ch(c.red()) + 0.7152 * ch(c.green()) + 0.0722 * ch(c.blue())


def set_theme(name):
    """Remplit T (theme courant) : palette de base + accent systeme + couleurs derivees."""
    T.clear()
    T.update(THEMES[name])
    T["name"] = name
    T["accent"] = _accent_for(name)
    T["on_accent"] = "#FFFFFF" if _luminance(T["accent"]) < 0.4 else "#0A0A0A"
    acc = QColor(T["accent"])
    T["accent_hover"] = (acc.lighter(112) if name == "dark" else acc.darker(112)).name()
    T["R"] = T["text_2"]
    return T


def resolve_theme(pref):
    """« system » suit Windows (clair / sombre) ; « light » / « dark » forcent."""
    if pref in ("light", "dark"):
        return pref
    hints = QGuiApplication.styleHints()
    try:
        return "light" if hints.colorScheme() == Qt.ColorScheme.Light else "dark"
    except AttributeError:
        return "dark"


def build_palette(t):
    pal = QPalette()
    roles = {
        QPalette.Window: t["window"], QPalette.WindowText: t["text"], QPalette.Base: t["surface"],
        QPalette.AlternateBase: t["surface_alt"], QPalette.ToolTipBase: t["surface"],
        QPalette.ToolTipText: t["text"], QPalette.PlaceholderText: t["text_2"],
        QPalette.Text: t["text"], QPalette.Button: t["control"], QPalette.ButtonText: t["text"],
        QPalette.BrightText: t["error"], QPalette.Highlight: t["accent"],
        QPalette.HighlightedText: t["on_accent"], QPalette.Link: t["accent"],
        QPalette.LinkVisited: t["accent"], QPalette.Light: t["control_hover"],
        QPalette.Midlight: t["border"], QPalette.Mid: t["border"], QPalette.Dark: t["divider"],
        QPalette.Shadow: t["window"],
    }
    if hasattr(QPalette, "Accent"):
        roles[QPalette.Accent] = t["accent"]
    for role, col in roles.items():
        pal.setColor(role, QColor(col))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, QColor(t["text_disabled"]))
    pal.setColor(QPalette.Disabled, QPalette.Highlight, QColor(t["border"]))
    return pal


def _ui_assets(t):
    """Petits SVG (coche, fleches) teintes pour la feuille de style ; chemin avec / pour le QSS."""
    d = os.path.join(tempfile.gettempdir(), "fnb58studio_ui", t["name"] + t["accent"].lstrip("#"))
    svg = '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">{}</svg>'
    line = ('<path d="{}" fill="none" stroke="{}" stroke-width="{}" stroke-linecap="round" '
            'stroke-linejoin="round"/>')
    files = {
        "check.svg": line.format("M3.5 8.3l3 3 6-6.6", t["on_accent"], 1.8),
        "down.svg": line.format("M4 6l4 4 4-4", t["text_2"], 1.4),
        "up.svg": line.format("M4 10l4-4 4 4", t["text_2"], 1.4),
        "down_off.svg": line.format("M4 6l4 4 4-4", t["text_disabled"], 1.4),
        "up_off.svg": line.format("M4 10l4-4 4 4", t["text_disabled"], 1.4),
    }
    try:
        os.makedirs(d, exist_ok=True)
        for name, body in files.items():
            fp = os.path.join(d, name)
            data = svg.format(body)
            if not os.path.exists(fp) or open(fp, encoding="utf-8").read() != data:
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(data)
    except OSError:
        pass                        # sans images : les etats restent lisibles par les couleurs
    return d.replace("\\", "/")


# Feuille de style generee depuis le theme : couleurs, bordures et marges seulement.
# Aucune police ici (le QSS l'emporterait sur setFont) : les polices passent par setFont.
QSS_TEMPLATE = """
QToolTip { color:@text; background:@surface; border:1px solid @border; padding:4px 6px; }
QLabel#muted, QLabel#hint, QLabel#status, QLabel#rdLabel, QLabel#rdUnit, QLabel#kvKey,
QLabel#sectionTitle { color:@text_2; }
QFrame#divider { background:@divider; border:none; }

QGroupBox { border:none; border-top:1px solid @divider; margin-top:18px; padding-top:8px; }
QGroupBox::title { subcontrol-origin:margin; subcontrol-position:top left; left:0; padding:0 6px 0 0;
                   color:@text_2; }

QMenuBar { background:@window; border:none; }
QMenuBar::item { background:transparent; padding:3px 8px; border-radius:4px; }
QMenuBar::item:selected, QMenuBar::item:pressed { background:@control_hover; }
QMenu { background:@surface; border:1px solid @border; padding:4px; }
QMenu::item { padding:4px 28px 4px 8px; border-radius:4px; background:transparent; }
QMenu::item:selected { background:@control_hover; }
QMenu::item:disabled { color:@text_disabled; }
QMenu::separator { height:1px; background:@divider; margin:4px 6px; }

QToolBar { background:@window; border:none; border-bottom:1px solid @divider; padding:2px 4px; spacing:2px; }
QToolBar::separator { background:@divider; width:1px; margin:5px 6px; }
QToolButton { background:transparent; border:1px solid transparent; border-radius:4px; padding:3px 6px; }
QToolButton:hover { background:@control_hover; }
QToolButton:pressed { background:@control_pressed; }
QToolButton:checked { background:@control_pressed; border-color:@accent; }
QToolButton:disabled { color:@text_disabled; }
QToolButton#segment { padding:2px 8px; border-radius:0; border:1px solid @border; background:@control; }
QToolButton#segment:hover { background:@control_hover; }
QToolButton#segment:checked { background:@accent; color:@on_accent; border-color:@accent; }

QStatusBar { background:@window; border-top:1px solid @divider; }
QStatusBar::item { border:none; }

QPushButton { background:@control; border:1px solid @border; border-radius:4px; padding:3px 12px;
              min-height:18px; }
QPushButton:hover { background:@control_hover; }
QPushButton:pressed { background:@control_pressed; }
QPushButton:focus { border-color:@accent; }
QPushButton:checked { background:@control_pressed; border-color:@accent; }
QPushButton:disabled { background:@window; color:@text_disabled; border-color:@divider; }
QPushButton#primary { background:@accent; color:@on_accent; border-color:@accent; }
QPushButton#primary:hover { background:@accent_hover; border-color:@accent_hover; }
QPushButton#primary:disabled { background:@control; color:@text_disabled; border-color:@border; }

QComboBox, QAbstractSpinBox, QLineEdit { background:@control; border:1px solid @border; border-radius:4px;
               padding:2px 6px; min-height:18px; selection-background-color:@accent;
               selection-color:@on_accent; }
QComboBox:hover, QAbstractSpinBox:hover, QLineEdit:hover { background:@control_hover; }
QComboBox:focus, QComboBox:on, QAbstractSpinBox:focus, QLineEdit:focus { border-color:@accent; }
QComboBox:disabled, QAbstractSpinBox:disabled, QLineEdit:disabled { background:@window;
               color:@text_disabled; border-color:@divider; }
QComboBox { padding-right:22px; }
QComboBox::drop-down { subcontrol-origin:padding; subcontrol-position:center right; width:20px; border:none; }
QComboBox::down-arrow { image:url("@UI/down.svg"); width:12px; height:12px; }
QComboBox::down-arrow:disabled { image:url("@UI/down_off.svg"); }
QComboBox QAbstractItemView { background:@surface; border:1px solid @border; padding:2px; outline:0;
               selection-background-color:@control_hover; selection-color:@text; }
QAbstractSpinBox { padding-right:20px; }
QAbstractSpinBox::up-button, QAbstractSpinBox::down-button { subcontrol-origin:border; width:18px;
               background:transparent; border:none; }
QAbstractSpinBox::up-button { subcontrol-position:top right; }
QAbstractSpinBox::down-button { subcontrol-position:bottom right; }
QAbstractSpinBox::up-button:hover, QAbstractSpinBox::down-button:hover { background:@control_pressed; }
QAbstractSpinBox::up-arrow { image:url("@UI/up.svg"); width:10px; height:10px; }
QAbstractSpinBox::down-arrow { image:url("@UI/down.svg"); width:10px; height:10px; }
QAbstractSpinBox::up-arrow:disabled, QAbstractSpinBox::up-arrow:off { image:url("@UI/up_off.svg"); }
QAbstractSpinBox::down-arrow:disabled, QAbstractSpinBox::down-arrow:off { image:url("@UI/down_off.svg"); }

QCheckBox { spacing:8px; }
QCheckBox::indicator { width:14px; height:14px; border:1px solid @text_2; border-radius:3px;
               background:@control; }
QCheckBox::indicator:hover { border-color:@text; }
QCheckBox::indicator:focus { border-color:@accent; }
QCheckBox::indicator:checked { background:@accent; border-color:@accent; image:url("@UI/check.svg"); }
QCheckBox::indicator:disabled { background:@window; border-color:@border; }
QCheckBox::indicator:checked:disabled { background:@border; border-color:@border; }

QSlider::groove:horizontal { height:4px; background:@border; border-radius:2px; }
QSlider::sub-page:horizontal { background:@accent; border-radius:2px; }
QSlider::handle:horizontal { width:14px; height:14px; margin:-6px 0; border-radius:7px;
               background:@accent; border:2px solid @surface; }

QProgressBar { background:@control; border:1px solid @border; border-radius:4px; text-align:center;
               min-height:16px; }
QProgressBar::chunk { background:@accent; border-radius:3px; }

QTabWidget::pane { border:1px solid @border; border-radius:4px; top:-1px; background:@surface; }
QTabBar::tab { background:transparent; color:@text_2; padding:4px 12px; border:none;
               border-bottom:2px solid transparent; }
QTabBar::tab:hover:!selected { color:@text; }
QTabBar::tab:selected { color:@text; border-bottom:2px solid @accent; }

QTableView { background:@surface; alternate-background-color:@surface_alt; gridline-color:@divider;
             border:1px solid @border; border-radius:4px; selection-background-color:@selection;
             selection-color:@text; }
QHeaderView { background:transparent; border:none; }
QHeaderView::section { background:@surface; color:@text_2; padding:4px 8px; border:none;
             border-bottom:1px solid @divider; }
QHeaderView::section:vertical { border-bottom:none; border-right:1px solid @divider; padding:0 6px; }
QTableCornerButton::section { background:@surface; border:none; border-bottom:1px solid @divider; }

QPlainTextEdit, QTextBrowser { background:@surface; border:1px solid @border; border-radius:4px;
             selection-background-color:@selection; selection-color:@text; }
QTextBrowser { padding:4px 8px; }

QScrollBar:vertical { background:transparent; width:10px; margin:2px; }
QScrollBar:horizontal { background:transparent; height:10px; margin:2px; }
QScrollBar::handle:vertical { background:@border; border-radius:3px; min-height:28px; }
QScrollBar::handle:horizontal { background:@border; border-radius:3px; min-width:28px; }
QScrollBar::handle:hover { background:@text_disabled; }
QScrollBar::add-line, QScrollBar::sub-line { width:0; height:0; border:none; background:none; }
QScrollBar::add-page, QScrollBar::sub-page { background:none; }

QFrame#measPanel { background:@surface; border:1px solid @border; border-radius:4px; }
QFrame#measPanel QLabel { background:transparent; }
QFrame#warnBar { background:@warn_bg; border:none; border-radius:4px; }
QFrame#warnBar QLabel { background:transparent; }
QFrame#tile { background:@surface_alt; border:1px solid @divider; border-radius:4px; }
QFrame#tile QLabel { background:transparent; }
QFrame#emptyState { background:@surface; border:1px solid @border; border-radius:4px; }
QFrame#emptyState QLabel { background:transparent; }
QFrame#livePanel { background:@surface_alt; border:1px solid @divider; border-radius:4px; }
QFrame#livePanel QLabel { background:transparent; }
QPushButton#chip { padding:1px 10px; min-height:16px; }
QPushButton#chip:checked { background:@accent; color:@on_accent; border-color:@accent; }
QToolButton#curveToggle { padding:1px 6px; border:1px solid transparent; }
QToolButton#curveToggle:checked { background:@control_pressed; border-color:@border; }
QToolButton#linkButton { color:@accent; padding:0 4px; }
QToolButton#linkButton:hover { background:transparent; text-decoration:underline; }
"""


def build_qss(t):
    vals = dict(t)
    vals["selection"] = rgba(t["accent"], 0.30)
    vals["warn_bg"] = rgba(t["warn"], 0.12)
    vals["UI"] = _ui_assets(t)
    out = QSS_TEMPLATE
    for k in sorted(vals, key=len, reverse=True):          # @text_2 avant @text
        if isinstance(vals[k], str):
            out = out.replace("@" + k, vals[k])
    return out


# ----------------------------------------------------------------------------- polices
_FONT_FAMS = None


def _font_family(*candidates):
    global _FONT_FAMS
    if _FONT_FAMS is None:
        _FONT_FAMS = set(QFontDatabase.families())
    for c in candidates:
        if c in _FONT_FAMS:
            return c
    return candidates[-1]


def _tnum(f):
    if hasattr(QFont, "Tag") and hasattr(f, "setFeature"):
        f.setFeature(QFont.Tag("tnum"), 1)             # chiffres a chasse fixe : rien ne « danse »
    return f


def ui_font(pt=9.0, semibold=False, tnum=False):
    """Police d'interface : Segoe UI Variable Text (Windows 11), repli Segoe UI."""
    if IS_MAC:
        fam = _font_family("SF Pro Text", ".AppleSystemUIFont", "Helvetica Neue")
    elif semibold:
        fam = _font_family("Segoe UI Variable Text Semibold", "Segoe UI Semibold", "Segoe UI")
    else:
        fam = _font_family("Segoe UI Variable Text", "Segoe UI")
    f = QFont(fam)
    f.setPointSizeF(pt * FONT_SCALE)
    if semibold and "Semibold" not in fam:
        f.setWeight(QFont.DemiBold)
    return _tnum(f) if tnum else f


def num_font(pt=20.0, display=True):
    """Chiffres des mesures : Semibold, chiffres tabulaires."""
    if IS_MAC:
        fam = _font_family("SF Pro Display" if display else "SF Pro Text",
                           ".AppleSystemUIFont", "Helvetica Neue")
    elif display:
        fam = _font_family("Segoe UI Variable Display Semibold", "Segoe UI Semibold", "Segoe UI")
    else:
        fam = _font_family("Segoe UI Variable Text Semibold", "Segoe UI Semibold", "Segoe UI")
    f = QFont(fam)
    f.setPointSizeF(pt * FONT_SCALE)
    if "Semibold" not in fam:
        f.setWeight(QFont.DemiBold)
    return _tnum(f)


def mono_font(pt=9.0):
    """Seulement pour le journal."""
    f = QFont(_font_family("SF Mono", "Menlo") if IS_MAC else _font_family("Consolas", "Cascadia Mono"))
    f.setPointSizeF(pt * FONT_SCALE)
    return f


# ----------------------------------------------------------------------------- icones
# Fluent UI System Icons (Microsoft, licence MIT, voir icons/LICENSE), teintees a l'execution.
_ICON_CACHE = {}


def make_icon(name, color=None, size=16):
    """Icone SVG teintee ; color = cle du theme (« text », « rec »...) ou #hex."""
    color = T.get(color, color) if color else T.get("text", "#E4E4E4")
    dis = T.get("text_disabled", "#6A6A6A")
    key = (name, color, dis, size)
    if key in _ICON_CACHE:
        return _ICON_CACHE[key]
    icon = QIcon()
    try:
        with open(res_path("icons", f"ic_fluent_{name}.svg"), encoding="utf-8") as fh:
            raw = fh.read()
    except OSError:
        _ICON_CACHE[key] = icon
        return icon
    for mode, col in ((QIcon.Normal, color), (QIcon.Disabled, dis)):
        r = QSvgRenderer(QByteArray(raw.replace("#212121", col).encode()))
        for dpr in (1.0, 1.25, 1.5, 2.0):
            pm = QPixmap(round(size * dpr), round(size * dpr))
            pm.setDevicePixelRatio(dpr)
            pm.fill(Qt.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.Antialiasing)
            r.render(p, QRectF(0, 0, size, size))
            p.end()
            icon.addPixmap(pm, mode)
    _ICON_CACHE[key] = icon
    return icon


# niveaux du journal : (mots-cles, cle de couleur du theme, semi-gras)
# l'ordre compte ("Déconnecté" contient "connecté")
LOG_LEVELS = [
    ("alarm", ("ALARME",), "error", True),
    ("warn", ("nouvel essai", "Déconnecté", "Connexion perdue", "Interrompu", "interrompu",
              "mais VBUS", "Paquet inconnu", "aucune donnée", "USB désactivé"), "warn", False),
    ("error", ("Échec", "échoué", "Erreur", "Impossible", "invalide", "refusé"), "error", False),
    ("ok", ("Réussi", "Connecté", "Accepté", "terminé", "exporté", "Export :", "enregistrée",
            "importé", "Import hors-ligne :", "Fin de charge"), "ok", False),
]


def log_level(text):
    """(niveau, couleur du theme courant, semi-gras)."""
    for name, keys, color, bold in LOG_LEVELS:
        if any(k in text for k in keys):
            return name, T.get(color, "#E4E4E4"), bold
    return "info", T.get("text", "#E4E4E4"), False


# ----------------------------------------------------------------------------- widgets
class Readout(QFrame):
    """Ligne du panneau Mesures : pastille de la couleur de la courbe + libelle, puis la valeur
    alignee a droite (chiffres tabulaires) et l'unite dans une colonne fixe.

    Etats : normal, alarme (valeur rouge, fond rouge leger, « max » / « min » a cote du titre),
    perime (appareil absent : « — » en gris). `self.v` ne contient que les chiffres.
    """

    def __init__(self, title, unit, key, dec, big=False, sample="−00,0000"):
        super().__init__()
        self.setObjectName("readout")
        self.dec = dec
        self.unit = unit
        self.key = key
        self.big = big
        self._alarm = ""
        self._stale = True
        lay = QGridLayout(self)
        lay.setContentsMargins(8, 6, 8, 6) if big else lay.setContentsMargins(8, 4, 8, 4)
        lay.setHorizontalSpacing(4)
        lay.setVerticalSpacing(0)
        self.sw = QFrame()
        self.sw.setFixedSize(3, 12)
        self.t = QLabel(title)
        self.t.setObjectName("rdLabel")
        self.flag = QLabel("")
        self.flag.setVisible(False)
        self.v = QLabel("—")
        self.v.setFont(num_font(20 if big else 13.5, display=big))
        self.v.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.v.setMinimumWidth(int(QFontMetricsF(self.v.font()).horizontalAdvance(sample)) + 2)
        self.u = QLabel(unit)
        self.u.setObjectName("rdUnit")
        self.u.setFont(ui_font(10.5 if big else 9))
        self.u.setFixedWidth(int(QFontMetricsF(self.u.font()).horizontalAdvance("mAh")) + 2)
        self.u.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        head = QHBoxLayout()
        head.setSpacing(6)
        head.addWidget(self.sw, 0, Qt.AlignVCenter)
        head.addWidget(self.t)
        head.addStretch(1)
        head.addWidget(self.flag)
        lay.addLayout(head, 0, 0, 1, 2)
        lay.addWidget(self.v, 1, 0)
        lay.addWidget(self.u, 1, 1)
        lay.setColumnStretch(0, 1)
        self.restyle()

    def restyle(self):
        """(Re)applique les couleurs du theme courant (appele aussi au changement de theme)."""
        self.sw.setStyleSheet(f"background:{T[self.key]};border:none;" if self.key
                              else "background:transparent;border:none;")
        if self._alarm:
            self.setStyleSheet(f"QFrame#readout{{background:{rgba(T['error'], 0.12)};border:none;}}")
            c = T["error"]
        else:
            self.setStyleSheet("QFrame#readout{background:transparent;border:none;}")
            c = T["text_disabled"] if self._stale else T["text"]
        self.v.setStyleSheet(f"color:{c};")
        self.flag.setStyleSheet(f"color:{T['error']};")
        self.flag.setText(self._alarm)
        self.flag.setVisible(bool(self._alarm))

    def set(self, x, sub=None):
        if self._stale:
            self._stale = False
            self.restyle()
        if x is None or (isinstance(x, float) and math.isnan(x)):
            self.v.setText("—")
        elif isinstance(x, float) and math.isinf(x):
            self.v.setText("∞")
        else:
            self.v.setText(fmt_num(x, self.dec).replace("-", "−"))
        if sub is not None:
            self.setToolTip(sub)

    def set_stale(self):
        """Appareil absent / plus de donnees : pas de valeur figee trompeuse."""
        if self._stale and not self._alarm:
            return
        self.v.setText("—")
        self._alarm = ""
        self._stale = True
        self.restyle()

    def alarm(self, on, which="max"):
        which = which if on else ""
        if which == self._alarm:
            return
        self._alarm = which
        self.restyle()


def hdivider():
    d = QFrame()
    d.setObjectName("divider")
    d.setFixedHeight(1)
    return d


def section_title(text):
    l = QLabel(text)
    l.setObjectName("sectionTitle")
    l.setFont(ui_font(9, semibold=True))
    return l


class PlotArea(pg.GraphicsLayoutWidget):
    """Zone de graphiques : signale la sortie de la souris (pour cacher le curseur) et
    affiche un badge d'etat (ex. « Affichage fige ») dans le coin superieur droit."""
    mouse_left = Signal()

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.badge = QLabel(self)
        self.badge.setFont(ui_font(9, semibold=True))
        self.badge.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.badge.hide()
        self.restyle()

    def restyle(self):
        self.badge.setStyleSheet(f"background:{T['surface']};color:{T['warn']};"
                                 f"border:1px solid {T['warn']};border-radius:4px;padding:2px 8px;")

    def set_badge(self, text):
        if not text:
            self.badge.hide()
            return
        self.badge.setText(text)
        self.badge.adjustSize()
        self._place_badge()
        self.badge.show()
        self.badge.raise_()

    def _place_badge(self):
        self.badge.move(self.width() - self.badge.width() - 12, 8)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, "badge"):        # appele des le constructeur de GraphicsView
            self._place_badge()

    def leaveEvent(self, e):
        self.mouse_left.emit()
        super().leaveEvent(e)


def style_plot(p, last=True):
    """Style d'un tracé pyqtgraph : traits de 1 px, grille discrete, graduations 9 pt."""
    tick_font = ui_font(9, tnum=True)
    for side in ("left", "bottom"):
        ax = p.getAxis(side)
        ax.setPen(pg.mkPen(T["plot_axis"], width=1))
        ax.setTextPen(pg.mkPen(T["plot_tick_text"]))
        ax.setTickFont(tick_font)
        ax.setStyle(tickTextOffset=4)
    p.getAxis("left").setWidth(48)
    p.getAxis("left").enableAutoSIPrefix(False)
    p.showGrid(x=True, y=True, alpha=T["grid_alpha"])
    p.getAxis("bottom").setStyle(showValues=last)
    p.hideButtons()
    p.setMenuEnabled(False)      # menu contextuel pyqtgraph en anglais : double-clic = vue complete


def plot_tag(p, text):
    """Etiquette fixe en haut a gauche du trace (nom · unite), au lieu d'un titre d'axe pivote."""
    tag = pg.TextItem(text, color=T["text_2"], anchor=(0, 0), fill=qcolor(T["plot_bg"], 0.85))
    tag.setFont(ui_font(9))
    tag.setParentItem(p.vb)
    tag.setZValue(1000)                      # au-dessus des courbes
    tag.setPos(6, 4)
    tag.setAcceptedMouseButtons(Qt.NoButton)
    return tag


def dspin(lo, hi, val, dec, step, suffix):
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setDecimals(dec)
    s.setSingleStep(step)
    s.setValue(val)
    s.setSuffix(suffix)
    return s


# ----------------------------------------------------------------------------- fenetre
class SegmentedButtons(QWidget):
    """Boutons segmentes exclusifs (fenetre de temps), API de type QComboBox pour les reglages."""
    currentIndexChanged = Signal(int)

    def __init__(self, labels, tips=None):
        super().__init__()
        from PySide6.QtWidgets import QButtonGroup
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons = []
        for k, text in enumerate(labels):
            b = QToolButton()
            b.setText(text)
            b.setObjectName("segment")
            b.setCheckable(True)
            b.setAutoRaise(False)
            b.setFocusPolicy(Qt.TabFocus)
            if tips:
                b.setToolTip(tips[k])
            self.group.addButton(b, k)
            h.addWidget(b)
            self.buttons.append(b)
        self._round()
        self.group.idToggled.connect(self._toggled)

    def _round(self):
        n = len(self.buttons)
        for k, b in enumerate(self.buttons):
            r = []
            if k == 0:
                r.append("border-top-left-radius:4px;border-bottom-left-radius:4px;")
            if k == n - 1:
                r.append("border-top-right-radius:4px;border-bottom-right-radius:4px;")
            if k > 0:
                r.append("border-left:none;")
            b.setStyleSheet("QToolButton#segment{" + "".join(r) + "}" if r else "")

    def _toggled(self, k, on):
        if on:
            self.currentIndexChanged.emit(k)

    def currentIndex(self):
        return self.group.checkedId()

    def setCurrentIndex(self, k):
        if 0 <= k < len(self.buttons) and k != self.currentIndex():
            self.buttons[k].setChecked(True)

    def count(self):
        return len(self.buttons)


class Main(QMainWindow):
    WINDOWS = [("10 s", 10), ("30 s", 30), ("1 min", 60), ("5 min", 300), ("15 min", 900),
               ("1 h", 3600), ("Tout", None)]

    def __init__(self, demo=False, no_usb=False):
        super().__init__()
        self.no_usb = bool(no_usb or NO_USB)
        avail = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1400, int(avail.width() * 0.94)), min(860, int(avail.height() * 0.9)))
        self.setMinimumSize(980, 560)
        self.settings = make_settings()
        pref = os.environ.get("FNB58_THEME") or str(self.settings.value("theme", "system"))
        self.theme_pref = pref if pref in ("system", "light", "dark") else "system"
        self._applying_theme = False
        self._apply_app_theme()

        self.raw = Ring(100 * 60 * 20, NCOL)      # 20 min brutes a 100 Hz
        self.hist = []                             # moyennes 1 s : liste de lignes
        self._sec_acc = []
        self._sec_start = None
        self.recent = deque(maxlen=1000)
        self.acq = None
        self.connected = False
        self.paused = False
        self.t_last = 0.0
        self.device_name = ""

        self.reset_counters(log=False)
        self.rec_file = None
        self.rec_writer = None
        self.rec_acc = []
        self.rec_count = 0
        self.alarm_last_beep = 0.0
        self.alarm_active = set()
        self.alarm_text = {}
        self.low_since = None
        self.session_active = False
        self._icon_specs = []                      # (objet, icone, couleur) : reteinte au theme

        self._build_ui()
        self._build_menus()
        self._build_statusbar()
        self._load_settings()
        self._start_update_service()
        self._install_polish()
        self.restyle_all()
        hints = QGuiApplication.styleHints()
        if hasattr(hints, "colorSchemeChanged"):
            hints.colorSchemeChanged.connect(self._on_scheme_changed)

        self.plot_timer = QTimer(self, interval=100, timeout=self.update_plots)
        self.plot_timer.start()
        self.ui_timer = QTimer(self, interval=200, timeout=self.update_values)
        self.ui_timer.start()
        if demo:
            self.act_demo.setChecked(True)
        self.start_acq(demo=demo)
        self._sync_toolbar()

    # ---------------------------------------------------------------- theme
    def _apply_app_theme(self):
        """Palette + QSS de l'application pour le theme choisi (Systeme / Clair / Sombre)."""
        _system_accent()                           # lu avant que la palette maison ne le masque
        hints = QGuiApplication.styleHints()
        if hasattr(hints, "setColorScheme"):       # barre de titre Windows assortie
            self._applying_theme = True
            try:
                hints.setColorScheme({"light": Qt.ColorScheme.Light, "dark": Qt.ColorScheme.Dark}
                                     .get(self.theme_pref, Qt.ColorScheme.Unknown))
            finally:
                self._applying_theme = False
        set_theme(resolve_theme(self.theme_pref))
        app = QApplication.instance()
        app.setPalette(build_palette(T))
        app.setStyleSheet(build_qss(T))
        pg.setConfigOptions(foreground=T["plot_tick_text"], background=T["plot_bg"])

    def _on_scheme_changed(self, *_):
        if self._applying_theme or self.theme_pref != "system":
            return
        if T.get("name") != resolve_theme("system"):
            self._apply_app_theme()
            self.restyle_all()

    def set_theme_pref(self, pref):
        if pref not in ("system", "light", "dark"):
            return
        self.theme_pref = pref
        self.settings.setValue("theme", pref)
        for a in self.theme_actions.actions():
            a.setChecked(a.data() == pref)
        k = ("system", "light", "dark").index(pref)
        if self.cb_theme.currentIndex() != k:
            self.cb_theme.blockSignals(True)
            self.cb_theme.setCurrentIndex(k)
            self.cb_theme.blockSignals(False)
        self._apply_app_theme()
        self.restyle_all()

    def _icon(self, obj, name, color="text"):
        """Pose une icone Fluent teintee et la memorise pour la reteindre au changement de theme."""
        self._icon_specs = [s for s in self._icon_specs if s[0] is not obj]
        self._icon_specs.append((obj, name, color))
        ic = make_icon(name, color)
        if isinstance(obj, QLabel):
            obj.setPixmap(ic.pixmap(QSize(16, 16), self.devicePixelRatioF()))
        else:
            obj.setIcon(ic)

    def restyle_all(self):
        """Reapplique tout ce que la palette et le QSS ne couvrent pas (pyqtgraph, couleurs locales)."""
        for obj, name, color in list(self._icon_specs):
            self._icon(obj, name, color)
        for c in self.readouts:
            c.restyle()
        self._acc_dim = None
        self._style_counters(bool(getattr(self, "_acc_dim_state", True)))
        self.glw.restyle()
        self.glw.setBackground(T["plot_bg"])
        self.rebuild_plots()
        self._restyle_stats()
        self._restyle_trigger()
        self._restyle_offline()
        self._log_rebuild()
        self._sb_restyle()
        self._sync_toolbar()

    # ---------------------------------------------------------------- UI
    def _build_ui(self):
        # ---- actions principales (aussi dans les menus)
        self.act_rec = QAction("Démarrer l'enregistrement…", self, checkable=True,
                               triggered=self.toggle_record)
        self.act_rec.setIconText("Enregistrer")
        self.act_rec.setShortcut(QKeySequence("Ctrl+R"))
        self.act_pause = QAction("Figer l'affichage", self, checkable=True, triggered=self.toggle_pause)
        self.act_pause.setIconText("Figer")
        self.act_pause.setShortcut(QKeySequence(PAUSE_KEY))
        self.act_pause.setShortcutContext(Qt.ApplicationShortcut)
        self.act_follow = QAction("Suivre en direct", self, checkable=True, checked=True)
        self.act_follow.setIconText("Suivre")
        self.act_follow.triggered.connect(lambda on: self.act_pause.isChecked() == on
                                          and self.act_pause.trigger())
        self.act_reset = QAction("Remettre les compteurs à zéro", self,
                                 triggered=lambda: self.reset_counters(True))
        self.act_reset.setShortcut(QKeySequence("Ctrl+Shift+Backspace"))
        self.act_clear = QAction("Effacer le graphique", self, triggered=self.clear_graph)
        self.act_exp = QAction("Exporter les données (CSV)…", self, triggered=self.export_csv)
        self.act_exp.setShortcut(QKeySequence("Ctrl+E"))
        self.act_png = QAction("Capture d'écran (PNG)…", self, triggered=self.export_png)
        self.act_png.setShortcut(QKeySequence("Ctrl+Shift+C"))
        self.act_demo = QAction("Mode démonstration", self, checkable=True, triggered=self.toggle_demo)
        self.act_auto_y = QAction("Axe Y automatique", self, checkable=True, checked=True)
        self.act_auto_y.toggled.connect(self.rebuild_plots)
        tips = {
            self.act_rec: "Enregistrer les mesures dans un fichier CSV (cliquer à nouveau pour arrêter)",
            self.act_pause: "Figer / reprendre l'affichage des graphiques (l'acquisition continue)",
            self.act_follow: "Suivre la fin des données en direct (l'inverse de Figer)",
            self.act_reset: "Remettre à zéro les compteurs mAh / Wh / durée et les statistiques",
            self.act_clear: "Effacer l'historique des graphiques",
            self.act_exp: "Exporter les données du graphique en CSV",
            self.act_png: "Capture d'écran de la fenêtre en PNG",
            self.act_demo: "Données simulées, sans appareil (remet les compteurs et le graphique à zéro)",
            self.act_auto_y: "Ajuste l'axe Y aux données visibles, avec une marge.\n"
                             "Désactivé : zoom libre à la souris sur l'axe Y.",
        }
        for a, tip in tips.items():
            ks = a.shortcut().toString(QKeySequence.NativeText)
            ks = ks.replace("Space", "Espace").replace("Shift", "Maj")
            a.setToolTip(f"{tip} ({ks})" if ks else tip)
        self._icon(self.act_rec, "record_20_regular")
        self._icon(self.act_pause, "pause_20_regular")
        self._icon(self.act_follow, "play_20_regular")
        self._icon(self.act_reset, "arrow_counterclockwise_20_regular")
        self._icon(self.act_clear, "delete_20_regular")
        self._icon(self.act_exp, "arrow_export_up_20_regular")
        self._icon(self.act_png, "camera_20_regular")
        self._icon(self.act_demo, "pulse_20_regular")
        self._icon(self.act_auto_y, "zoom_fit_20_regular")

        # ---- barre d'outils : [Enregistrer, Figer] | [Zero, Effacer] | [CSV, Capture] ... fenetre, axe Y
        tb = QToolBar("Barre d'outils")
        tb.setMovable(False)
        tb.setFloatable(False)
        tb.setObjectName("mainToolbar")
        tb.setIconSize(QSize(16, 16))
        tb.setToolButtonStyle(Qt.ToolButtonIconOnly)
        tb.setContextMenuPolicy(Qt.PreventContextMenu)
        self.addToolBar(tb)
        self.toolbar = tb
        for item in (self.act_rec, self.act_pause, None, self.act_reset, self.act_clear, None,
                     self.act_exp, self.act_png):
            if item is None:
                tb.addSeparator()
                continue
            tb.addAction(item)
        for a in (self.act_rec, self.act_pause):
            tb.widgetForAction(a).setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        # largeur fixe : « Enregistrer » / « Arrêter », « Figer » / « Reprendre » ne font pas bouger la barre
        for a, texts in ((self.act_rec, ("Enregistrer", "Arrêter")),
                         (self.act_pause, ("Figer", "Reprendre"))):
            b = tb.widgetForAction(a)
            fm = b.fontMetrics()
            b.setMinimumWidth(max(fm.horizontalAdvance(t) for t in texts) + 16 + 6 + 16)
        sp = QWidget()
        sp.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(sp)
        lbl_win = QLabel("Fenêtre")
        lbl_win.setObjectName("muted")
        lbl_win.setContentsMargins(0, 0, 6, 0)
        tb.addWidget(lbl_win)
        self.cb_window = SegmentedButtons(
            [n for n, _ in self.WINDOWS],
            [f"Afficher {'toute la session' if s is None else 'les ' + n + ' dernières'}"
             for n, s in self.WINDOWS])
        self.cb_window.setCurrentIndex(2)
        self.cb_window.currentIndexChanged.connect(self._on_window_changed)
        tb.addWidget(self.cb_window)
        tb.addSeparator()
        tb.addAction(self.act_auto_y)
        self.rec_ind_timer = QTimer(self, interval=500, timeout=self._sync_toolbar)
        self.rec_ind_timer.start()
        self._rec_ui_t0 = None

        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        # ---- colonne gauche : panneau Mesures (une seule surface, lignes separees par des filets)
        panel = QFrame()
        panel.setObjectName("measPanel")
        pv = QVBoxLayout(panel)
        pv.setContentsMargins(1, 2, 1, 8)
        pv.setSpacing(0)
        self.c_v = Readout("Tension VBUS", "V", "V", 4, big=True)
        self.c_i = Readout("Courant", "A", "I", 4, big=True)
        self.c_p = Readout("Puissance", "W", "P", 3, big=True, sample="000,000")
        self.c_r = Readout("Résistance", "Ω", "R", 2, sample="0000,00")
        self.c_t = Readout("Température", "°C", "T", 1, sample="−000,0")
        self.c_dp = Readout("D+", "V", "DP", 3, sample="0,000")
        self.c_dn = Readout("D−", "V", "DN", 3, sample="0,000")
        self.readouts = (self.c_v, self.c_i, self.c_p, self.c_r, self.c_t, self.c_dp, self.c_dn)
        self.c_r.setToolTip("Résistance de charge apparente R = V / I "
                            "(∞ : courant < 5 mA, circuit ouvert)")
        for c in (self.c_v, self.c_i, self.c_p):
            pv.addWidget(c)
            pv.addWidget(hdivider())
        g = QGridLayout()
        g.setContentsMargins(0, 0, 0, 0)
        g.setHorizontalSpacing(0)
        g.setVerticalSpacing(0)
        g.addWidget(self.c_r, 0, 0)
        g.addWidget(self.c_t, 0, 1)
        g.addWidget(self.c_dp, 1, 0)
        g.addWidget(self.c_dn, 1, 1)
        g.setColumnStretch(0, 1)
        g.setColumnStretch(1, 1)
        pv.addLayout(g)

        def kv_grid():
            gl = QGridLayout()
            gl.setContentsMargins(0, 0, 0, 0)
            gl.setHorizontalSpacing(8)
            gl.setVerticalSpacing(2)
            gl.setColumnStretch(1, 1)
            return gl

        def key(text):
            l = QLabel(text)
            l.setObjectName("kvKey")
            return l

        def section(title, grid):
            box = QVBoxLayout()
            box.setContentsMargins(8, 12, 8, 0)
            box.setSpacing(4)
            box.addWidget(section_title(title))
            box.addWidget(hdivider())
            box.addLayout(grid)
            pv.addLayout(box)

        # compteurs : paires cle-valeur, valeurs a droite en chiffres tabulaires
        al = kv_grid()
        self.lbl_mah = QLabel("0,00 mAh")
        self.lbl_wh = QLabel("0,00 mWh")
        self.lbl_dur = QLabel("00:00")
        self.lbl_sess = QLabel("inactive")
        for l in (self.lbl_mah, self.lbl_wh, self.lbl_dur):
            l.setFont(num_font(13.5, display=False))
        self.lbl_sess.setFont(ui_font(9))
        for r, (name, l) in enumerate((("Capacité", self.lbl_mah), ("Énergie", self.lbl_wh),
                                       ("Durée", self.lbl_dur), ("Session", self.lbl_sess))):
            l.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            al.addWidget(key(name), r, 0)
            al.addWidget(l, r, 1)
        self._acc_dim = None
        section("Compteurs", al)

        # protocole : estimation d'apres VBUS et D+/D-
        bl = kv_grid()
        self.lbl_level = QLabel("—")
        self.lbl_proto = QLabel("—")
        self.lbl_ripple = QLabel("—")
        for l in (self.lbl_level, self.lbl_proto, self.lbl_ripple):
            l.setFont(ui_font(9, tnum=True))
            l.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            l.setWordWrap(True)
        self.lbl_level.setToolTip("Niveau de VBUS : fixe (5 / 9 / 12 / 15 / 20 V… à ±6 %) ou variable "
                                  "(PPS, AVS, QC 3)")
        self.lbl_proto.setToolTip("Signature des lignes D+ / D− (Apple, Samsung, QC, BC1.2). "
                                  "Estimation indicative, pas une lecture du protocole.")
        self.lbl_ripple.setToolTip("Ondulation de VBUS : écart crête-à-crête (max − min) "
                                   "sur la dernière seconde")
        for r, (name, l) in enumerate((("VBUS", self.lbl_level), ("D+ / D−", self.lbl_proto),
                                       ("Ondulation", self.lbl_ripple))):
            al_k = key(name)
            al_k.setToolTip(l.toolTip())
            bl.addWidget(al_k, r, 0, Qt.AlignTop)
            bl.addWidget(l, r, 1)
        section("Protocole détecté", bl)
        pv.addStretch(1)

        lw = QScrollArea()
        lw.setWidget(panel)
        lw.setWidgetResizable(True)
        lw.setFixedWidth(262)
        lw.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        lw.setFrameShape(QFrame.NoFrame)
        lw.viewport().setAutoFillBackground(False)
        lw.setStyleSheet("QScrollArea{background:transparent;}")
        self.left_panel = lw

        # ---- centre : onglets
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(False)
        self.tabs.addTab(self._build_graph_tab(), "Graphiques")
        self.tabs.addTab(self._build_stats_tab(), "Statistiques")
        self.tabs.addTab(self._build_trigger_tab(), "Déclenchement")
        self.tabs.addTab(self._build_offline_tab(), "Hors-ligne")
        self.tabs.addTab(self._build_journal_tab(), "Journal")

        # ---- onglet Reglages : 2 colonnes equilibrees (session + enregistrement | alarmes + affichage)
        def hint(text):
            l = QLabel(text)
            l.setObjectName("hint")
            l.setWordWrap(True)
            return l

        def grid(box):
            g = QGridLayout(box)
            g.setContentsMargins(0, 4, 0, 0)
            g.setHorizontalSpacing(12)
            g.setVerticalSpacing(8)
            g.setColumnStretch(2, 1)
            return g

        sess = QGroupBox("Session de charge / test de batterie")
        sl = grid(sess)
        self.chk_count_only_load = QCheckBox("Compter seulement quand I > seuil")
        self.chk_count_only_load.setToolTip(
            "Les compteurs mAh / Wh et la durée n'avancent que lorsque le courant dépasse le seuil.")
        self.sp_thr = dspin(0, 5000, 20, 0, 5, " mA")
        self.sp_thr.setToolTip("Courant à partir duquel on considère qu'une charge est en cours.")
        self.chk_autostop = QCheckBox("Fin de charge auto si I < seuil pendant")
        self.chk_autostop.setToolTip(
            "Déclare la fin de charge (bip, message, résumé au Journal) quand le courant reste "
            "sous le seuil pendant la durée choisie.")
        self.sp_stop_s = QSpinBox()
        self.sp_stop_s.setRange(1, 3600)
        self.sp_stop_s.setValue(30)
        self.sp_stop_s.setSuffix(" s")
        self.sp_stop_s.setToolTip("Durée sous le seuil avant de déclarer la fin de charge.")
        self.chk_stop_rec = QCheckBox("Arrêter l'enregistrement à la fin de charge")
        for sp in (self.sp_thr, self.sp_stop_s):
            sp.setMinimumWidth(110)
        sl.addWidget(QLabel("Seuil de courant"), 0, 0)
        sl.addWidget(self.sp_thr, 0, 1)
        sl.addWidget(self.chk_count_only_load, 1, 0, 1, 3)
        sl.addWidget(self.chk_autostop, 2, 0)
        sl.addWidget(self.sp_stop_s, 2, 1)
        sl.addWidget(self.chk_stop_rec, 3, 0, 1, 3)
        sl.addWidget(hint("Pour mesurer une batterie : remettez les compteurs à zéro, "
                          "branchez, puis laissez la fin de charge auto clore la session."), 4, 0, 1, 3)

        al_box = QGroupBox("Alarmes")
        ag = grid(al_box)
        self.alarms = {}
        rows = [("vmax", "Tension max", 0, 60, 21, 2, 0.1, " V"),
                ("vmin", "Tension min", 0, 60, 4.5, 2, 0.1, " V"),
                ("imax", "Courant max", 0, 7, 5.2, 2, 0.1, " A"),
                ("pmax", "Puissance max", 0, 300, 120, 1, 1, " W"),
                ("tmax", "Température max", 0, 120, 60, 1, 1, " °C")]
        for r, (key_, name, lo, hi, val, dec, step, suf) in enumerate(rows):
            chk = QCheckBox(name)
            chk.setToolTip(f"Activer l'alarme « {name.lower()} »")
            sp = dspin(lo, hi, val, dec, step, suf)
            sp.setMinimumWidth(110)
            ag.addWidget(chk, r, 0)
            ag.addWidget(sp, r, 1)
            self.alarms[key_] = (chk, sp)
        self.chk_beep = QCheckBox("Son (bip toutes les 1,5 s)")
        self.chk_beep.setToolTip("Bip système pendant une alarme et à la fin de charge.")
        self.chk_beep.setChecked(True)
        ag.addWidget(self.chk_beep, len(rows), 0, 1, 3)
        ag.addWidget(hint("Une alarme colore la mesure en rouge, s'affiche dans la barre d'état et "
                          "s'inscrit au Journal. La tension min ignore l'absence de VBUS (< 0,5 V)."),
                     len(rows) + 1, 0, 1, 3)

        rec = QGroupBox("Enregistrement")
        rl = grid(rec)
        self.cb_rec_rate = QComboBox()
        self.cb_rec_rate.addItems(["Toutes les mesures (~100/s)", "10 par seconde (moy.)",
                                   "1 par seconde (moy.)", "1 par 10 s (moy.)"])
        self.cb_rec_rate.setCurrentIndex(2)
        self.cb_rec_rate.setToolTip("Nombre de lignes écrites dans le CSV (moyennes sur la période).")
        self.chk_excel_fr = QCheckBox("Format Excel FR ( ; et virgule)")
        self.chk_excel_fr.setToolTip("Séparateur « ; » et virgule décimale : s'ouvre directement "
                                     "dans Excel en français. Décoché : « , » et point décimal.")
        self.chk_excel_fr.setChecked(True)
        self.lbl_rec = QLabel("Aucun enregistrement en cours")
        self.lbl_rec.setObjectName("status")
        self.lbl_rec.setWordWrap(True)
        rl.addWidget(QLabel("Cadence"), 0, 0)
        rl.addWidget(self.cb_rec_rate, 0, 1)
        rl.addWidget(self.chk_excel_fr, 1, 0, 1, 3)
        rl.addWidget(self.lbl_rec, 2, 0, 1, 3)
        rl.addWidget(hint(f"{key_text('Ctrl+R')} démarre / arrête ; le nom du fichier CSV est demandé au départ. "
                          "Ces options sont figées pendant un enregistrement."), 3, 0, 1, 3)

        disp = QGroupBox("Affichage")
        dl = grid(disp)
        self.cb_smooth = QComboBox()
        self.cb_smooth.addItems(["Instantané", "Moyenne 0,25 s", "Moyenne 1 s", "Moyenne 3 s"])
        self.cb_smooth.setCurrentIndex(1)
        self.cb_smooth.setToolTip("Lissage des valeurs du panneau Mesures (pas des graphiques "
                                  "ni des fichiers).")
        self.cb_theme = QComboBox()
        self.cb_theme.addItems([f"Système ({OS_NAME})", "Clair", "Sombre"])
        self.cb_theme.setCurrentIndex(("system", "light", "dark").index(self.theme_pref))
        self.cb_theme.setToolTip("Thème de l'interface (aussi dans Affichage › Thème)")
        self.cb_theme.currentIndexChanged.connect(
            lambda k: self.set_theme_pref(("system", "light", "dark")[k]))
        dl.addWidget(QLabel("Lissage des valeurs"), 0, 0)
        dl.addWidget(self.cb_smooth, 0, 1)
        dl.addWidget(QLabel("Thème"), 1, 0)
        dl.addWidget(self.cb_theme, 1, 1)

        sg = QHBoxLayout()
        sg.setContentsMargins(12, 10, 12, 8)
        sg.setSpacing(32)
        upd_box = self._build_update_box(grid)
        for boxes in ((sess, rec, upd_box), (al_box, disp)):
            col = QVBoxLayout()
            col.setSpacing(20)
            for b in boxes:
                col.addWidget(b)
            col.addStretch(1)
            sg.addLayout(col, 1)
        rw = QWidget()
        rw.setLayout(sg)
        scroll = QScrollArea()
        scroll.setWidget(rw)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.viewport().setAutoFillBackground(False)
        scroll.setStyleSheet("QScrollArea{background:transparent;}")
        rw.setAutoFillBackground(False)
        self.settings_page = scroll
        self.tabs.insertTab(4, scroll, "Réglages")

        # ---- coin des onglets : courbes affichees + Suivre (visible sur l'onglet Graphiques)
        corner = QWidget()
        corner.setObjectName("tabCorner")
        ch = QHBoxLayout(corner)
        ch.setContentsMargins(0, 0, 4, 2)
        ch.setSpacing(2)
        for key_, _name, _unit, _dec, _span, _curves in self.GRAPH_SPECS:
            b = QToolButton()
            b.setDefaultAction(self.plot_chk[key_])
            b.setObjectName("curveToggle")
            b.setToolButtonStyle(Qt.ToolButtonTextOnly)
            ch.addWidget(b)
            self.curve_buttons[key_] = b
        sep = QFrame()
        sep.setObjectName("divider")
        sep.setFixedSize(1, 16)
        ch.addSpacing(4)
        ch.addWidget(sep)
        ch.addSpacing(4)
        b = QToolButton()
        b.setDefaultAction(self.act_follow)
        b.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        b.setIconSize(QSize(16, 16))
        b.setObjectName("curveToggle")
        ch.addWidget(b)
        h0 = self.tabs.tabBar().sizeHint().height()
        for w_ in corner.findChildren(QToolButton):
            w_.setFixedHeight(max(20, h0 - 6))
        self.tab_corner = corner
        self.tabs.setCornerWidget(corner, Qt.TopRightCorner)
        self.tabs.currentChanged.connect(self._on_tab_changed)

        root.addWidget(lw)
        root.addWidget(self.tabs, 1)

    def _on_tab_changed(self, _=None):
        on_graph = self.tabs.currentIndex() == 0
        self.tab_corner.setVisible(on_graph)
        if self.tabs.currentWidget() is self.stats_page:
            self._refresh_stats()

    def _on_window_changed(self, k):
        for a in self.window_actions.actions() if hasattr(self, "window_actions") else ():
            a.setChecked(a.data() == k)
        self.update_plots(force=True)

    # ---------------------------------------------------------------- menus
    def _build_menus(self):
        mb = self.menuBar()
        mb.setNativeMenuBar(IS_MAC)            # Mac : barre de menus en haut de l'ecran

        def act(text, fn=None, shortcut=None, icon=None, checkable=False, tip=None):
            a = QAction(text, self, checkable=checkable)
            a.setMenuRole(QAction.NoRole)          # Mac : pas de deplacement devine d'apres le texte
            if fn is not None:
                a.triggered.connect(fn)
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
            if icon:
                self._icon(a, icon)
            if tip:
                a.setToolTip(tip)
            return a

        docs = os.path.join(os.path.expanduser("~"), "Documents")
        m = mb.addMenu("&Fichier")
        m.addAction(self.act_rec)
        m.addAction(self.act_exp)
        self.act_off_csv = act("Exporter l'enregistrement hors-ligne (CSV)…", self.export_offline_csv)
        self.act_off_csv.setEnabled(False)
        m.addAction(self.act_off_csv)
        m.addAction(self.act_png)
        m.addSeparator()
        self.act_plan_import = act("Importer un plan de déclenchement…", self.plan_import,
                                   icon="arrow_import_20_regular")
        self.act_plan_export = act("Exporter le plan de déclenchement…", self.plan_export)
        m.addAction(self.act_plan_import)
        m.addAction(self.act_plan_export)
        m.addSeparator()
        m.addAction(act("Ouvrir le dossier des enregistrements", lambda: QDesktopServices.openUrl(
            QUrl.fromLocalFile(docs)), icon="folder_open_20_regular"))
        m.addSeparator()
        self.act_quit = act("Quitter", self.close, "Ctrl+Q")
        self.act_quit.setMenuRole(QAction.QuitRole)
        m.addAction(self.act_quit)

        m = mb.addMenu("&Acquisition")
        m.addAction(self.act_pause)
        m.addAction(self.act_follow)
        m.addSeparator()
        m.addAction(self.act_reset)
        m.addAction(self.act_clear)

        m = mb.addMenu("A&ffichage")
        sub = m.addMenu("Courbes")
        for k, (key_, name, unit, *_r) in enumerate(self.GRAPH_SPECS):
            sub.addAction(self.plot_chk[key_])
        sub = m.addMenu("Fenêtre de temps")
        self.window_actions = QActionGroup(self)
        for k, (name, _s) in enumerate(self.WINDOWS):
            a = QAction(name, self, checkable=True)
            a.setData(k)
            a.setChecked(k == self.cb_window.currentIndex())
            a.triggered.connect(lambda _=False, k=k: self.cb_window.setCurrentIndex(k))
            self.window_actions.addAction(a)
            sub.addAction(a)
        m.addAction(self.act_auto_y)
        self.act_fit = act("Ajuster les axes", self.fit_axes,
                           tip="Recadre l'axe Y sur les données visibles (même si l'axe Y "
                               "automatique est désactivé)")
        m.addAction(self.act_fit)
        sub = m.addMenu("Lissage des valeurs")
        self.smooth_actions = QActionGroup(self)
        for k in range(self.cb_smooth.count()):
            a = QAction(self.cb_smooth.itemText(k), self, checkable=True)
            a.setData(k)
            a.triggered.connect(lambda _=False, k=k: self.cb_smooth.setCurrentIndex(k))
            self.smooth_actions.addAction(a)
            sub.addAction(a)
        self.cb_smooth.currentIndexChanged.connect(self._sync_smooth_actions)
        self._sync_smooth_actions()
        m.addSeparator()
        self.act_panel = act("Panneau Mesures", checkable=True)
        self.act_panel.setChecked(True)
        self.act_panel.toggled.connect(self.left_panel.setVisible)
        m.addAction(self.act_panel)
        self.act_journal = act("Journal", lambda: self.tabs.setCurrentWidget(self.journal_page),
                               "Ctrl+J")
        m.addAction(self.act_journal)
        m.addSeparator()
        sub = m.addMenu("Thème")
        self.theme_actions = QActionGroup(self)
        for pref, name in (("system", f"Système ({OS_NAME})"), ("light", "Clair"), ("dark", "Sombre")):
            a = QAction(name, self, checkable=True)
            a.setData(pref)
            a.setChecked(pref == self.theme_pref)
            a.triggered.connect(lambda _=False, p=pref: self.set_theme_pref(p))
            self.theme_actions.addAction(a)
            sub.addAction(a)

        m = mb.addMenu("A&ppareil")
        self.act_dev_info = QAction("Aucun appareil", self)
        self.act_dev_info.setEnabled(False)
        m.addAction(self.act_dev_info)
        m.addSeparator()
        self.act_import = act("Importer l'enregistrement hors-ligne…", self._menu_import,
                              icon="arrow_download_20_regular")
        m.addAction(self.act_import)
        self.act_trig_open = act("Déclenchement…", lambda: self.tabs.setCurrentWidget(self._trig_page),
                                 icon="flash_20_regular")
        self.act_release = act("Relâcher le déclenchement", self.on_release_clicked,
                               tip="Coupe le déclenchement envoyé depuis le PC (et le plan en cours)")
        m.addAction(self.act_trig_open)
        m.addAction(self.act_release)
        m.addSeparator()
        m.addAction(self.act_demo)

        m = mb.addMenu("&Outils")
        m.addAction(act("Alarmes…", self._open_settings))
        m.addAction(act("Session de charge…", self._open_settings))
        self.act_options = act("Options…", self._open_settings, "Ctrl+,",
                               icon="settings_20_regular")
        self.act_options.setMenuRole(QAction.PreferencesRole)
        m.addAction(self.act_options)

        m = mb.addMenu("&Aide")
        self.act_help = act("Aide et raccourcis clavier", self.show_about, "F1",
                            icon="question_circle_20_regular")
        self.act_help.setShortcutContext(Qt.ApplicationShortcut)
        m.addAction(self.act_help)
        a_upd = act("Rechercher des mises à jour…", lambda: self.check_updates(manual=True),
                    icon="arrow_download_20_regular")
        a_upd.setMenuRole(QAction.ApplicationSpecificRole)
        m.addAction(a_upd)
        m.addAction(act("Toutes les versions (GitHub)",
                        lambda: QDesktopServices.openUrl(QUrl(RELEASES_PAGE))))
        m.addSeparator()
        a_about = act(f"À propos de {APP_NAME}", self.show_about)
        a_about.setMenuRole(QAction.AboutRole)
        m.addAction(a_about)

    def _sync_smooth_actions(self, *_):
        for a in self.smooth_actions.actions():
            a.setChecked(a.data() == self.cb_smooth.currentIndex())

    def _open_settings(self):
        self.tabs.setCurrentWidget(self.settings_page)

    def _menu_import(self):
        self.tabs.setCurrentWidget(self._off_page)
        self.on_import_clicked()

    def fit_axes(self):
        """Recadre une fois les axes (X suit la fenetre de temps, Y les donnees visibles)."""
        self._y_once = True
        self.update_plots(force=True)
        if self.paused:
            self._refresh_view()

    # ---------------------------------------------------------------- barre d'etat
    def _build_statusbar(self):
        sb = self.statusBar()
        sb.setSizeGripEnabled(False)
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(8, 0, 8, 0)
        h.setSpacing(6)

        def group(*widgets):
            g = QWidget()
            gl = QHBoxLayout(g)
            gl.setContentsMargins(0, 0, 0, 0)
            gl.setSpacing(5)
            for x in widgets:
                gl.addWidget(x)
            return g

        def icon_label():
            l = QLabel()
            l.setFixedSize(16, 16)
            return l

        def vsep():
            f = QFrame()
            f.setObjectName("divider")
            f.setFixedSize(1, 14)
            return f

        self.sb_conn_icon = icon_label()
        self.lbl_status = QLabel("…")
        self.btn_try_demo = QToolButton()
        self.btn_try_demo.setText("Essayer la démo")
        self.btn_try_demo.setObjectName("linkButton")
        self.btn_try_demo.setCursor(Qt.PointingHandCursor)
        self.btn_try_demo.setToolTip("Mesures simulées, sans appareil (Appareil › Mode démonstration)")
        self.btn_try_demo.clicked.connect(self._hint_demo)
        self.btn_try_demo.setVisible(False)
        h.addWidget(group(self.sb_conn_icon, self.lbl_status, self.btn_try_demo))
        self.sb_alarm_icon = icon_label()
        self.lbl_alarm = QLabel("")
        self.lbl_alarm.setFont(ui_font(9, semibold=True))
        self.sb_alarm = group(vsep(), self.sb_alarm_icon, self.lbl_alarm)
        self.sb_alarm.setVisible(False)
        h.addWidget(self.sb_alarm)
        self.lbl_flash = QLabel("")
        self.lbl_flash.setObjectName("muted")
        h.addWidget(self.lbl_flash, 1)
        self._flash_timer = QTimer(self, singleShot=True, timeout=lambda: self.lbl_flash.setText(""))

        self.btn_update_sb = QToolButton()
        self.btn_update_sb.setObjectName("linkButton")
        self.btn_update_sb.setCursor(Qt.PointingHandCursor)
        self.btn_update_sb.setToolTip("Voir la nouvelle version et l'installer")
        self.btn_update_sb.clicked.connect(self.show_update_dialog)
        self.btn_update_sb.setVisible(False)
        h.addWidget(self.btn_update_sb)

        self.sb_trig_icon = icon_label()
        self.lbl_trig_sb = QLabel("")
        self.lbl_trig_sb.setFont(ui_font(9, tnum=True))
        self.sb_trig = group(self.sb_trig_icon, self.lbl_trig_sb, vsep())
        self.sb_trig.setVisible(False)
        h.addWidget(self.sb_trig)
        self.sb_rec_icon = icon_label()
        self.lbl_rec_ind = QLabel("")
        self.lbl_rec_ind.setFont(ui_font(9, tnum=True))
        self.lbl_rec_ind.setToolTip("Enregistrement CSV en cours (durée · fichier · lignes écrites)")
        self.sb_rec = group(self.sb_rec_icon, self.lbl_rec_ind, vsep())
        self.sb_rec.setVisible(False)
        h.addWidget(self.sb_rec)
        self.lbl_rate = QLabel("—")
        self.lbl_rate.setObjectName("muted")
        self.lbl_rate.setFont(ui_font(9, tnum=True))
        self.lbl_rate.setToolTip("Cadence réelle reçue de l'appareil")
        h.addWidget(self.lbl_rate)
        self.lbl_crc = QLabel("")
        self.lbl_crc.setFont(ui_font(9, tnum=True))
        self.lbl_crc.setToolTip("Paquets rejetés (erreur de contrôle CRC)")
        self.sb_crc = group(vsep(), self.lbl_crc)
        self.sb_crc.setVisible(False)
        h.addWidget(self.sb_crc)
        sb.addPermanentWidget(w, 1)
        self._sb_state = {}

    def flash(self, text, ms=5000):
        """Message temporaire dans la barre d'etat (ne masque ni la connexion ni l'alarme)."""
        self.lbl_flash.setText(text)
        self._flash_timer.start(ms)

    def _sb_set(self, key, fn, val):
        if self._sb_state.get(key, object()) != val:
            self._sb_state[key] = val
            fn(val)

    def _sb_restyle(self):
        self._sb_state = {}
        self.lbl_alarm.setStyleSheet(f"color:{T['error']};")
        self._icon(self.sb_alarm_icon, "warning_20_filled", "error")
        self._icon(self.sb_rec_icon, "record_20_filled", "rec")
        self.lbl_crc.setStyleSheet(f"color:{T['warn']};")
        self._update_statusbar()

    def _update_statusbar(self):
        """Connexion, alarme, declenchement, enregistrement, cadence, CRC (appele toutes les 200 ms)."""
        demo = bool(self.acq and self.acq.demo)
        if demo:
            conn = ("pulse_20_regular", "warn", "Démo (données simulées)")
        elif self.connected:
            conn = ("plug_connected_20_regular", "ok", self.device_name or "Connecté")
        elif self.no_usb:
            conn = ("plug_disconnected_20_regular", "text_2", "USB désactivé (--no-usb)")
        else:
            conn = ("plug_disconnected_20_regular", "text_2", self._status_text or
                    "Aucun appareil — branchez le port PC du FNB58")
        if self._sb_state.get("conn") != conn:
            self._sb_state["conn"] = conn
            self._icon(self.sb_conn_icon, conn[0], conn[1])
            self.lbl_status.setText(conn[2])
        # alarme
        txt = " · ".join(self.alarm_text[k] for k in ("vmax", "vmin", "imax", "pmax", "tmax")
                         if k in self.alarm_active and k in self.alarm_text)
        self._sb_set("alarm", self.lbl_alarm.setText, txt)
        self._sb_set("alarm_v", self.sb_alarm.setVisible, bool(txt))
        # declenchement
        st = getattr(self, "trig_state", "idle")
        if self.connected and self.trig_active and st == "ok":
            t, ic, col = (f"{self.trig_active[0]} · {fmt_num(self.trig_active[1] / 1000, 2)} V",
                          "flash_20_regular", "text")
        elif self.connected and self.trig_target:
            t, ic, col = "Négociation…", "flash_20_regular", "warn"
        elif self.connected and st == "pd" and getattr(self, "_pd_sb", ""):
            t, ic, col = f"USB-PD · {self._pd_sb}", "flash_20_regular", "text"
        else:
            t, ic, col = "", None, None
        self._sb_set("trig_v", self.sb_trig.setVisible, bool(t))
        if t and self._sb_state.get("trig") != (t, ic, col):
            self._sb_state["trig"] = (t, ic, col)
            self._icon(self.sb_trig_icon, ic, col)
            self.lbl_trig_sb.setText(t)
            self.lbl_trig_sb.setStyleSheet(f"color:{T[col]};")
        # cadence et CRC
        if self.acq:
            rate = self.acq.rate if self.connected else 0.0
            self._sb_set("rate", self.lbl_rate.setText, f"{fmt_num(rate, 1)} éch/s")
            crc = self.acq.crc_errors
            self._sb_set("crc", self.lbl_crc.setText, f"CRC {crc}")
            self._sb_set("crc_v", self.sb_crc.setVisible, crc > 0)

    def _update_title(self):
        t = f"{APP_NAME} — "
        if self.acq and self.acq.demo:
            t += "Démo"
        elif self.connected and self.device_name:
            t += self.device_name
        else:
            t += "aucun appareil"
        if self.rec_file is not None:
            t += " — enregistrement"
        if self.windowTitle() != t:
            self.setWindowTitle(t)

    def _sync_toolbar(self, *_):
        """Textes et icones des actions, indicateur d'enregistrement, titre (aussi toutes les 500 ms)."""
        recording = self.rec_file is not None
        if self._sb_state.get("rec_mode") != (recording, self.paused, T.get("name")):
            self._sb_state["rec_mode"] = (recording, self.paused, T.get("name"))
            self.act_rec.setText("Arrêter l'enregistrement" if recording else "Démarrer l'enregistrement…")
            self.act_rec.setIconText("Arrêter" if recording else "Enregistrer")
            self._icon(self.act_rec, "record_20_filled" if recording else "record_20_regular",
                       "rec" if recording else "text")
            self.act_pause.setText("Reprendre l'affichage" if self.paused else "Figer l'affichage")
            self.act_pause.setIconText("Reprendre" if self.paused else "Figer")
            self._icon(self.act_pause, "play_20_regular" if self.paused else "pause_20_regular")
            if self.act_follow.isChecked() == self.paused:
                self.act_follow.setChecked(not self.paused)
        if recording:
            if self._rec_ui_t0 is None:
                self._rec_ui_t0 = time.monotonic()
            n = f"{self.rec_count:,}".replace(",", " ")
            self.lbl_rec_ind.setText(f"{fmt_dur(time.monotonic() - self._rec_ui_t0)} · "
                                     f"{os.path.basename(getattr(self, 'rec_path', ''))} · {n} lignes")
        else:
            self._rec_ui_t0 = None
        if self.sb_rec.isVisible() != recording:
            self.sb_rec.setVisible(recording)
        self._update_title()
        # badge sur le graphique : etat fige bien visible
        if self.paused != self._graph_hint:
            self._graph_hint = self.paused
            if self.paused and len(self._plot_data):
                # les donnees affichees sont une vue sur le tampon circulaire, qui continue
                # de se remplir : figer une copie pour que courbes et curseur restent coherents
                d = self._plot_data = self._plot_data.copy()
                for curve, col in self.curves.values():
                    curve.setData(d[:, C_T], d[:, col])
            self.glw.set_badge(f"Affichage figé · {key_text(PAUSE_KEY)} pour reprendre" if self.paused else "")

    def _style_counters(self, dim):
        """Compteurs : grises (mais conserves) quand l'appareil ne transmet plus."""
        self._acc_dim_state = dim
        if dim == self._acc_dim:
            return
        self._acc_dim = dim
        c = T["text_disabled"] if dim else T["text"]
        for l in (self.lbl_mah, self.lbl_wh, self.lbl_dur, self.lbl_sess, self.lbl_level,
                  self.lbl_proto, self.lbl_ripple):
            l.setStyleSheet(f"color:{c};")

    # cle, titre, unite, decimales (lecture), ecart Y minimal, courbes (cle de couleur, colonne, nom)
    # les couleurs sont lues dans le theme courant T au moment de dessiner
    GRAPH_SPECS = [
        ("V", "Tension", "V", 3, 0.2, [("V", C_V, "Tension VBUS")]),
        ("I", "Courant", "A", 3, 0.05, [("I", C_I, "Courant")]),
        ("P", "Puissance", "W", 2, 0.5, [("P", C_P, "Puissance")]),
        ("D", "D+ / D−", "V", 3, 0.4, [("DP", C_DP, "D+"), ("DN", C_DN, "D−")]),
        ("T", "Température", "°C", 1, 2.0, [("T", C_TEMP, "Température")]),
    ]
    CURVE_SHORT = {"V": "V", "I": "I", "P": "P", "D": "D±", "T": "T"}

    def _build_graph_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        # courbes affichees : actions cochables (menu Affichage › Courbes + boutons du coin des onglets)
        self.plot_chk = {}
        self.curve_buttons = {}
        for n, (key, name, unit, _dec, _span, curves) in enumerate(self.GRAPH_SPECS):
            a = QAction(self.CURVE_SHORT[key], self, checkable=True)
            a.setChecked(key in ("V", "I", "P"))
            a.setShortcut(QKeySequence(f"Ctrl+{n + 1}"))
            a.setToolTip(f"Afficher le graphique {name} ({unit}) — {key_text(f'Ctrl+{n + 1}')}")
            a.setIconText(self.CURVE_SHORT[key])
            a.setText(f"{name} ({unit})")
            a.toggled.connect(self.rebuild_plots)
            self.plot_chk[key] = a
        self.glw = PlotArea()
        self.glw.ci.layout.setSpacing(0)
        self.glw.ci.setContentsMargins(0, 4, 8, 0)
        # Espace seule fige l'affichage seulement quand le graphique a le focus : ailleurs elle
        # garde son role normal (cocher une case, presser un bouton)
        self.glw.setFocusPolicy(Qt.ClickFocus)
        sc = QShortcut(QKeySequence(Qt.Key_Space), self.glw)
        sc.setContext(Qt.WidgetWithChildrenShortcut)
        sc.activated.connect(self.act_pause.trigger)
        v.addWidget(self.glw, 1)
        self.plots = {}
        self.curves = {}
        self.vlines = []
        self._overlays = {}
        self._plot_data = np.zeros((0, NCOL))
        self._cursor_pos = None
        self._y_once = False
        self._graph_hint = None
        self.glw.scene().sigMouseMoved.connect(self._mouse_moved)
        self.glw.mouse_left.connect(self._hide_cursor)
        self.glw.scene().sigMouseClicked.connect(lambda ev: ev.double() and self.fit_axes())
        return w

    def rebuild_plots(self):
        if not hasattr(self, "glw") or not T:
            return
        self._hide_cursor()
        self.glw.clear()
        self.plots.clear()
        self.curves.clear()
        self.vlines = []
        self._overlays = {}
        auto = self.act_auto_y.isChecked()
        self._y_once = True          # cadrage Y initial meme si « Axe Y auto » est decoche
        first = None
        shown = [s for s in self.GRAPH_SPECS if self.plot_chk[s[0]].isChecked()]
        for n, (key, title, unit, dec, span, curves) in enumerate(shown):
            p = self.glw.addPlot(row=n, col=0, axisItems={"bottom": TimeAxis("bottom"),
                                                          "left": FrAxis("left")})
            # pas de titre d'axe vertical (illisible une fois pivote a 5 graphiques) :
            # nom et unite sont dans la legende incrustee en haut a gauche
            style_plot(p, last=(n == len(shown) - 1))
            p.setClipToView(True)
            p.setDownsampling(auto=True, mode="peak")
            if first is None:
                first = p
                p.sigXRangeChanged.connect(self._on_xrange)
            else:
                p.setXLink(first)
            # l'axe Y est cadre par _refresh_view (marge + ecart minimal), pas par pyqtgraph
            p.enableAutoRange(axis="y", enable=False)
            p.setMouseEnabled(x=True, y=not auto)
            for ck, col, name in curves:
                # D+ plus large dessous, D− fin dessus : les deux restent visibles s'ils se superposent
                c = p.plot(pen=pg.mkPen(T[ck], width=3 if ck == "DP" else 1))
                c.setZValue({"DP": 1, "DN": 2}.get(ck, 1))
                self.curves[ck] = (c, col)
            vl = pg.InfiniteLine(angle=90, movable=False,
                                 pen=pg.mkPen(T["plot_cursor"], width=1, style=Qt.DashLine))
            vl.setVisible(False)
            p.addItem(vl, ignoreBounds=True)
            self.vlines.append(vl)
            dots = []
            for ck, col, name in curves:
                d = pg.ScatterPlotItem(size=7, brush=pg.mkBrush(T[ck]),
                                       pen=pg.mkPen(T["plot_bg"], width=1.5))
                d.setZValue(20)
                d.setVisible(False)
                p.addItem(d, ignoreBounds=True)
                dots.append((d, col))
            cur = pg.TextItem(anchor=(0, 1), fill=pg.mkBrush(qcolor(T["surface"], 0.96)),
                              border=pg.mkPen(T["border"]))
            cur.setFont(ui_font(9, tnum=True))
            # etiquette en coordonnees pixel de la ViewBox : passe au-dessus de la legende
            cur.setParentItem(p.vb)
            cur.setZValue(30)
            cur.setVisible(False)
            cur.setAcceptedMouseButtons(Qt.NoButton)
            # legende + min / moy / max de la fenetre visible, fixee en haut a gauche
            stats = pg.TextItem(anchor=(0, 0), fill=pg.mkBrush(qcolor(T["plot_bg"], 0.85)))
            stats.setFont(ui_font(9, tnum=True))
            stats.setParentItem(p.vb)
            stats.setPos(4, 2)
            stats.setZValue(25)
            stats.setAcceptedMouseButtons(Qt.NoButton)
            self._overlays[key] = {"spec": (title, unit, dec, span, curves), "dots": dots,
                                   "cursor": cur, "stats": stats, "html": None}
            self.plots[key] = p
        self.update_plots(force=True)

    def _on_xrange(self, *_):
        # en direct, update_plots rafraichit deja ; fige, suivre le zoom / deplacement
        if self.paused:
            self._refresh_view()
            if self._cursor_pos is not None:
                self._mouse_moved(self._cursor_pos)

    @staticmethod
    def _html_box(body):
        return f"<div style='white-space:nowrap'>{body}</div>"

    @staticmethod
    def _swatch(color):
        """Pastille de couleur (legende) : espace fine sur fond colore, pas un glyphe."""
        return f"<span style='background-color:{color}'>&#8201;</span>"

    def _refresh_view(self):
        """Legende + min/moy/max de la fenetre visible ; cadrage Y avec marge et ecart minimal."""
        if not self.plots:
            return
        data = self._plot_data
        first = next(iter(self.plots.values()))
        x0, x1 = first.vb.viewRange()[0]
        if len(data):                       # temps croissant : tranche par recherche binaire
            t = data[:, C_T]
            vis = data[int(np.searchsorted(t, x0, side="left")):
                       int(np.searchsorted(t, x1, side="right"))]
        else:
            vis = data
        auto = self.act_auto_y.isChecked() or self._y_once
        if len(vis):
            self._y_once = False
        mute = f"color:{T['text_2']}"
        txt = f"color:{T['text']}"
        for key, p in self.plots.items():
            ov = self._overlays[key]
            title, unit, dec, span, curves = ov["spec"]
            lines = []
            lo, hi = math.inf, -math.inf
            for ck, col, name in curves:
                if len(vis):
                    y = vis[:, col]
                    mn, mx, av = float(y.min()), float(y.max()), float(y.mean())
                    lo, hi = min(lo, mn), max(hi, mx)
                    f = lambda x: fmt_num(x, dec).replace("-", "−")    # noqa: E731
                    vals = (f"<span style='{mute}'>min</span> {f(mn)}&nbsp; "
                            f"<span style='{mute}'>moy</span> {f(av)}&nbsp; "
                            f"<span style='{mute}'>max</span> {f(mx)}&nbsp;{unit}")
                else:
                    vals = f"<span style='{mute}'>en attente de données</span>"
                lines.append(f"{self._swatch(T[ck])}&nbsp;<span style='{txt}'>{name}</span>"
                             f"<span style='{mute}'>&nbsp;·&nbsp;{unit}</span>&nbsp;&nbsp; "
                             f"<span style='{txt}'>{vals}</span>")
            html = self._html_box("<br>".join(lines))
            if html != ov["html"]:
                ov["html"] = html
                ov["stats"].setHtml(html)
            if auto and len(vis) and math.isfinite(lo):
                s = max(hi - lo, span)
                mid = (hi + lo) / 2
                y0, y1 = mid - s / 2 - 0.08 * s, mid + s / 2 + 0.08 * s
                # reserver la hauteur de la legende pour qu'elle ne masque pas la courbe
                vb_h = max(1.0, p.vb.height())
                frac = min(0.45, (ov["stats"].boundingRect().height() + 6) / vb_h)
                y1 += (y1 - y0) * frac / (1 - frac)
                p.setYRange(y0, y1, padding=0)

    # ---------------------------------------------------------------- declenchement
    # etat -> (libelle, niveau de couleur du theme : None = neutre)
    TRIG_STATES = {
        "off": ("Non connecté", None),
        "idle": ("Prêt", None),
        "nego": ("Négociation…", "warn"),
        "ok": ("Actif", "ok"),
        "fail": ("Échec", "error"),
        "released": ("Relâché", None),
        "pd": ("USB-PD", "ok"),
    }
    TRIG_NOTICE_LONG = (
        "Branchez le chargeur sur l'<b>entrée</b> du FNB58. La tension négociée sort sur le "
        "port de <b>sortie</b> : débranchez ce qui ne la supporte pas.<br>"
        "<b>USB-PD</b> (5 à 48 V, PPS) : se demande seulement depuis le menu du FNB58, sur son "
        "écran ; le protocole USB de l'appareil ne le permet pas. FNB58 Studio détecte et "
        "confirme le niveau d'après VBUS. Un chargeur USB-C ne fournit aucune tension tant que "
        "rien ne la demande (menu PD du FNB58 ou appareil branché en sortie).<br>"
        "<b>Depuis le PC (expérimental)</b> : QC 2.0, QC 3.0, Huawei FCP / SCP, Samsung AFC, "
        "comme le logiciel officiel. Nécessite un chargeur compatible (souvent un port USB-A). "
        "Réussite vérifiée sur VBUS (±5 %), 3 essais au maximum. La commande peut figer "
        "l'appareil (constaté en firmware V1.15 et V1.18), notamment si le chargeur ne prend "
        "pas en charge le protocole demandé : vérifiez d'abord avec l'analyse de protocoles du "
        "FNB58. Pour le relancer, coupez toute son alimentation 10 s.")
    TRIG_NOTICE_PD = (
        "Branchez le chargeur sur l'<b>entrée</b> du FNB58 ; la tension négociée sort sur le port de "
        "<b>sortie</b>. L'USB-PD (5 à 48 V, PPS) se demande seulement depuis le menu du FNB58 : son "
        "protocole USB ne le permet pas. FNB58 Studio détecte et confirme le niveau d'après VBUS. Un "
        "chargeur USB-C ne fournit aucune tension tant que rien ne la demande.")
    TRIG_NOTICE_PC = (
        "Comme le logiciel officiel : QC 2.0, QC 3.0, Huawei FCP / SCP, Samsung AFC, avec un chargeur "
        "compatible (souvent un port USB-A). Réussite vérifiée sur VBUS (±5 %), 3 essais au maximum. "
        "<b>Expérimental :</b> la commande peut figer le FNB58 (constaté en firmware V1.15 et V1.18), "
        "notamment si le chargeur ne prend pas en charge le protocole demandé : vérifiez d'abord avec "
        "l'analyse de protocoles du FNB58. Pour le relancer, coupez toute son alimentation 10 s.")
    TRIG_MODES = ("USB-PD — tension choisie dans le menu du FNB58",
                  "QC / FCP / SCP / AFC — commandé depuis le PC (expérimental)")
    PD_HELP = ("Sur le FNB58 : ouvrez le menu de déclenchement PD, choisissez la tension "
               "(5, 9, 12, 15, 20 V, PPS…) et validez. L'appareil n'accepte pas cette demande "
               "par USB : FNB58 Studio détecte et confirme ici la tension négociée.")
    PD_NO_VBUS = ("Chargeur USB-C : aucune tension tant que rien ne la demande (activez le menu "
                  "PD du FNB58 ou branchez un appareil en sortie)")
    PC_RISK = ("La commande de déclenchement envoyée par le PC peut figer le FNB58 (écran figé, "
               "plus de mesures), notamment si le chargeur ne prend pas en charge le protocole "
               "demandé : vérifiez d'abord avec l'analyse de protocoles du FNB58. Pour le "
               "relancer, il faut couper toute son alimentation 10 s.\n\nActiver quand même le "
               "déclenchement depuis le PC pour cette session ?")
    PC_CHARGER_HINT = "Nécessite un chargeur compatible QC / FCP / SCP / AFC (souvent un port USB-A)"
    TRIG_IDLE_TEXT = "Choisissez un protocole et une tension, puis « Déclencher »."
    TRIG_PC_LOCKED_TEXT = "Cochez « Autoriser l'envoi depuis le PC » pour déclencher."
    PD_IDLE_TEXT = "En attente : choisissez la tension dans le menu PD du FNB58."

    class _VoltSpin(QDoubleSpinBox):
        """Tension en V limitée aux paliers valides du protocole (flèches = palier suivant)."""

        def __init__(self):
            from PySide6.QtCore import QLocale
            super().__init__()
            self.mv_list = [5000]
            self.setDecimals(2)
            self.setSuffix(" V")
            self.setKeyboardTracking(False)
            self.setAccelerated(True)
            self.setLocale(QLocale(QLocale.French, QLocale.Canada))

        def set_values(self, mv_list):
            self.mv_list = list(mv_list)
            steps = [b - a for a, b in zip(self.mv_list, self.mv_list[1:])]
            self.blockSignals(True)
            self.setRange(self.mv_list[0] / 1000, self.mv_list[-1] / 1000)
            self.setSingleStep(min(steps) / 1000 if steps else 1.0)
            self.blockSignals(False)

        def nearest(self, volts):
            mv = volts * 1000
            return min(self.mv_list, key=lambda x: abs(x - mv))

        def stepBy(self, n):
            k = self.mv_list.index(self.nearest(self.value()))
            k = max(0, min(len(self.mv_list) - 1, k + n))
            self.setValue(self.mv_list[k] / 1000)

    def _tool(self, icon, tip, fn, text=None):
        """Petit bouton d'outil a icone (barres d'outils locales : plan, journal...)."""
        b = QToolButton()
        b.setToolTip(tip)
        b.setAutoRaise(True)
        b.setIconSize(QSize(16, 16))
        if text:
            b.setText(text)
            b.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._icon(b, icon)
        b.clicked.connect(fn)
        return b

    def _build_trigger_tab(self):
        from PySide6.QtWidgets import QSlider, QStyledItemDelegate
        w = QWidget()
        w.setObjectName("trigTab")
        self._trig_page = w
        v = QVBoxLayout(w)
        v.setContentsMargins(12, 8, 12, 8)
        v.setSpacing(4)

        # ---- avertissement : une ligne (details repliables + infobulle)
        notice = QFrame()
        notice.setObjectName("warnBar")
        nl = QHBoxLayout(notice)
        nl.setContentsMargins(8, 2, 4, 2)
        nl.setSpacing(8)
        self.trig_warn_icon = QLabel()
        self.trig_warn_icon.setFixedSize(16, 16)
        self._icon(self.trig_warn_icon, "warning_20_regular", "warn")
        warn = QLabel("La tension demandée est appliquée au port de <b>sortie</b> du FNB58 : "
                      "débranchez ce qui ne la supporte pas.")
        warn.setToolTip(self.TRIG_NOTICE_LONG)
        self.btn_trig_info = QToolButton()
        self.btn_trig_info.setText("Détails")
        self.btn_trig_info.setCheckable(True)
        self.btn_trig_info.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._icon(self.btn_trig_info, "info_20_regular")
        self.btn_trig_info.setToolTip(self.TRIG_NOTICE_LONG)
        nl.addWidget(self.trig_warn_icon)
        nl.addWidget(warn, 1)
        nl.addWidget(self.btn_trig_info)
        v.addWidget(notice)
        self.lbl_trig_details = QLabel(self.TRIG_NOTICE_LONG)
        self.lbl_trig_details.setObjectName("hint")
        self.lbl_trig_details.setContentsMargins(32, 4, 8, 4)
        self.lbl_trig_details.setWordWrap(True)
        self.lbl_trig_details.setVisible(False)
        self.btn_trig_info.toggled.connect(self.lbl_trig_details.setVisible)
        v.addWidget(self.lbl_trig_details)

        # ---- mode : USB-PD (menu de l'appareil) / PC (experimental)
        from PySide6.QtWidgets import QStackedWidget
        mrow = QHBoxLayout()
        mrow.setSpacing(8)
        mrow.addWidget(QLabel("Mode"))
        self.cb_trig_mode = QComboBox()
        self.cb_trig_mode.addItems(self.TRIG_MODES)
        self.cb_trig_mode.setToolTip("USB-PD : vous choisissez la tension sur le FNB58, l'app la "
                                     "détecte.\nPC : QC 2.0 / 3.0, FCP, SCP, AFC envoyés par USB.")
        mrow.addWidget(self.cb_trig_mode)
        self.chk_trig_pc = QCheckBox("Autoriser l'envoi depuis le PC (peut figer l'appareil)")
        self.chk_trig_pc.setToolTip(self.PC_RISK.replace("\n\n", "\n"))
        self.chk_trig_pc.toggled.connect(self._on_trig_pc_toggled)
        mrow.addWidget(self.chk_trig_pc)
        mrow.addStretch(1)
        v.addLayout(mrow)

        # ---- declenchement unique (a gauche) + etat / VBUS en direct (a droite)
        top = QHBoxLayout()
        top.setSpacing(24)
        single = QGroupBox("Déclenchement depuis le PC")
        self.trig_single_box = single
        sv = QVBoxLayout(single)
        sv.setContentsMargins(0, 4, 0, 0)
        self.trig_stack = QStackedWidget()
        sv.addWidget(self.trig_stack)
        pd_w = QWidget()
        pdl = QVBoxLayout(pd_w)
        pdl.setContentsMargins(0, 0, 0, 0)
        pdl.setSpacing(8)
        pd_help = QLabel(self.PD_HELP)
        pd_help.setWordWrap(True)
        pdl.addWidget(pd_help)
        cap_pd = QLabel("Niveau détecté")
        cap_pd.setObjectName("muted")
        pdl.addWidget(cap_pd)
        self.lbl_pd_level = QLabel("—")
        self.lbl_pd_level.setFont(num_font(16))
        pdl.addWidget(self.lbl_pd_level)
        self.lbl_pd_note = QLabel("")
        self.lbl_pd_note.setObjectName("muted")
        self.lbl_pd_note.setWordWrap(True)
        pdl.addWidget(self.lbl_pd_note)
        pdl.addStretch(1)
        pc_w = QWidget()
        g = QGridLayout(pc_w)
        g.setContentsMargins(0, 0, 0, 0)
        g.setHorizontalSpacing(8)
        g.setVerticalSpacing(8)
        self.cb_trig_proto = QComboBox()
        for name, _ in TRIGGER_PROTOCOLS:
            self.cb_trig_proto.addItem(name)
        self.sp_trig_volt = self._VoltSpin()
        self.sp_trig_volt.setMinimumWidth(96)
        self.sp_trig_volt.setToolTip("Flèches / molette : palier valide suivant. "
                                     "Une valeur tapée est arrondie au palier le plus proche.")
        self.sl_trig_volt = QSlider(Qt.Horizontal)
        self.sl_trig_volt.setToolTip("Glisser pour choisir parmi les paliers valides")
        self.trig_chip_row = QHBoxLayout()
        self.trig_chip_row.setSpacing(4)
        self.trig_chips = []
        self.lbl_trig_range = QLabel("")
        self.lbl_trig_range.setObjectName("muted")
        chips = QHBoxLayout()
        chips.setSpacing(8)
        chips.addLayout(self.trig_chip_row)
        chips.addStretch(1)
        chips.addWidget(self.lbl_trig_range)
        self._trig_mv = 9000
        self.sp_trig_volt.valueChanged.connect(
            lambda x: self.set_trig_mv(self.sp_trig_volt.nearest(x)))
        self.sl_trig_volt.valueChanged.connect(
            lambda k: self.set_trig_mv(TRIGGER_PROTOCOLS[self.cb_trig_proto.currentIndex()][1][k]))
        self.cb_trig_proto.currentIndexChanged.connect(self._fill_trig_volts)
        self.btn_trig = QPushButton("Déclencher")
        self.btn_trig.setObjectName("primary")
        self.btn_trig.setIconSize(QSize(16, 16))
        self.btn_trig.clicked.connect(self.on_trigger_clicked)
        self.btn_release = QPushButton("Relâcher")
        self.btn_release.setToolTip("Toujours disponible : coupe le déclenchement (et le plan en cours)")
        self.btn_release.clicked.connect(self.on_release_clicked)
        g.addWidget(QLabel("Protocole"), 0, 0)
        g.addWidget(self.cb_trig_proto, 0, 1, 1, 2)
        g.addWidget(QLabel("Tension"), 1, 0)
        g.addWidget(self.sp_trig_volt, 1, 1)
        g.addWidget(self.sl_trig_volt, 1, 2)
        g.addLayout(chips, 2, 1, 1, 2)
        btns = QHBoxLayout()
        btns.setSpacing(8)
        btns.addWidget(self.btn_trig, 3)
        btns.addWidget(self.btn_release, 2)
        g.addLayout(btns, 3, 0, 1, 3)
        self.lbl_pc_charger = QLabel(self.PC_CHARGER_HINT)
        self.lbl_pc_charger.setObjectName("muted")
        self.lbl_pc_charger.setWordWrap(True)
        g.addWidget(self.lbl_pc_charger, 4, 0, 1, 3)
        hint = QLabel("VBUS vérifié automatiquement (±5 %) en 4 s, 3 essais max. "
                      "Confirmation demandée au-delà de 5,5 V.")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        g.addWidget(hint, 5, 0, 1, 3, Qt.AlignTop)
        # details ouverts : ils contiennent deja cette info, on rend la place au plan
        self.btn_trig_info.toggled.connect(lambda on: hint.setVisible(not on))
        self.btn_trig_info.toggled.connect(lambda on: self.lbl_pc_charger.setVisible(not on))
        g.setColumnStretch(2, 1)
        g.setRowStretch(5, 1)
        self.trig_stack.addWidget(pd_w)
        self.trig_stack.addWidget(pc_w)
        self.cb_trig_mode.currentIndexChanged.connect(self._on_trig_mode)
        top.addWidget(single, 5)

        live = QGroupBox("État et VBUS en direct")
        ll = QVBoxLayout(live)
        ll.setContentsMargins(0, 4, 0, 0)
        ll.setSpacing(6)
        panel = QFrame()
        panel.setObjectName("livePanel")
        pg_ = QGridLayout(panel)
        pg_.setContentsMargins(10, 6, 10, 6)
        pg_.setHorizontalSpacing(12)
        pg_.setVerticalSpacing(0)
        self.lbl_trig_badge = QLabel("")
        self.lbl_trig_badge.setAlignment(Qt.AlignCenter)
        self.lbl_trig_badge.setFont(ui_font(9, semibold=True))
        self.lbl_trig_badge.setMinimumWidth(110)
        self.lbl_live_v = QLabel("—")
        self.lbl_live_v.setFont(num_font(20))
        self.lbl_live_tgt = QLabel("Cible : —")
        self.lbl_live_tgt.setFont(ui_font(9, tnum=True))
        self.lbl_live_delta = QLabel("")
        self.lbl_live_delta.setFont(ui_font(9, tnum=True))
        cap = QLabel("VBUS mesuré")
        cap.setObjectName("muted")
        pg_.addWidget(cap, 0, 0)
        pg_.addWidget(self.lbl_live_v, 1, 0, 2, 1)
        pg_.addWidget(self.lbl_trig_badge, 0, 1, 1, 1, Qt.AlignRight)
        pg_.addWidget(self.lbl_live_tgt, 1, 1, Qt.AlignRight)
        pg_.addWidget(self.lbl_live_delta, 2, 1, Qt.AlignRight)
        pg_.setColumnStretch(0, 1)
        ll.addWidget(panel)
        self.trig_spark = pg.PlotWidget(axisItems={"left": FrAxis("left")})
        self.trig_spark.setFixedHeight(74)
        self.trig_spark.setMouseEnabled(False, False)
        self.trig_spark.setMenuEnabled(False)
        self.trig_spark.hideButtons()
        self.trig_spark.hideAxis("bottom")
        self.trig_spark.setToolTip("VBUS, 20 dernières secondes (ligne pointillée = cible)")
        self.trig_spark_curve = self.trig_spark.plot()
        self.trig_spark_tgt = pg.InfiniteLine(angle=0, movable=False)
        self.trig_spark.addItem(self.trig_spark_tgt, ignoreBounds=True)
        self.trig_spark_tgt.setVisible(False)
        ll.addWidget(self.trig_spark)
        st = QHBoxLayout()
        st.setSpacing(6)
        self.trig_state_icon = QLabel()
        self.trig_state_icon.setFixedSize(16, 16)
        self.lbl_trig = QLabel(self.TRIG_IDLE_TEXT)
        self.lbl_trig.setWordWrap(True)
        self.lbl_trig.setFont(ui_font(9, semibold=True))
        self.lbl_trig.setMinimumHeight(2 * self.lbl_trig.fontMetrics().lineSpacing() + 4)
        self.lbl_trig.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        st.addWidget(self.trig_state_icon, 0, Qt.AlignTop)
        st.addWidget(self.lbl_trig, 1)
        ll.addLayout(st)
        ll.addStretch(1)
        top.addWidget(live, 6)
        v.addLayout(top)

        # ---- plan d'etapes : barre d'outils au-dessus du tableau, commandes en dessous
        plan = QGroupBox("Plan d'étapes (déclenchement intelligent)")
        self.plan_box = plan
        pl = QVBoxLayout(plan)
        pl.setContentsMargins(0, 4, 0, 0)
        pl.setSpacing(4)
        bar = QHBoxLayout()
        bar.setSpacing(2)
        self.sp_step_dur = QSpinBox()
        self.sp_step_dur.setRange(1, 86400)
        self.sp_step_dur.setValue(10)
        self.sp_step_dur.setSuffix(" s")
        self.sp_step_dur.setAccelerated(True)
        self.sp_step_dur.setToolTip("Durée de la nouvelle étape")
        bar.addWidget(QLabel("Durée"))
        bar.addSpacing(6)
        bar.addWidget(self.sp_step_dur)
        bar.addSpacing(6)
        self.plan_edit_btns = []
        b_add = self._tool("add_20_regular", "Ajoute au plan le protocole + la tension choisis, "
                           "avec cette durée", self.plan_add, "Ajouter")
        b_del = self._tool("delete_20_regular", "Supprimer les étapes sélectionnées", self.plan_del)
        b_up = self._tool("arrow_up_20_regular", "Monter l'étape", lambda: self.plan_move(-1))
        b_dn = self._tool("arrow_down_20_regular", "Descendre l'étape", lambda: self.plan_move(1))
        b_clr = self._tool("broom_20_regular", "Vider le plan (supprime toutes les étapes)",
                           self.plan_clear)
        b_imp = self._tool("arrow_import_20_regular", "Importer un plan (JSON)…", self.plan_import)
        self.btn_plan_export = self._tool("arrow_export_up_20_regular", "Exporter le plan (JSON)…",
                                          self.plan_export)
        for b in (b_add, b_del, b_up, b_dn, b_clr):
            bar.addWidget(b)
            self.plan_edit_btns.append(b)
        bar.addStretch(1)
        self.lbl_plan_total = QLabel("")
        self.lbl_plan_total.setObjectName("muted")
        bar.addWidget(self.lbl_plan_total)
        bar.addSpacing(8)
        bar.addWidget(b_imp)
        self.plan_edit_btns.append(b_imp)
        bar.addWidget(self.btn_plan_export)
        pl.addLayout(bar)

        self.plan_table = QTableWidget(0, 3)
        self.plan_table.setHorizontalHeaderLabels(["Protocole", "Tension", "Durée"])
        hh = self.plan_table.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.Stretch)
        for c, al in ((0, Qt.AlignLeft), (1, Qt.AlignRight), (2, Qt.AlignRight)):
            self.plan_table.horizontalHeaderItem(c).setTextAlignment(al | Qt.AlignVCenter)
        self.plan_table.verticalHeader().setDefaultSectionSize(24)
        self.plan_table.setFont(ui_font(9, tnum=True))
        self.plan_table.setAlternatingRowColors(True)
        self.plan_table.setShowGrid(False)
        self.plan_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.plan_table.setEditTriggers(QTableWidget.DoubleClicked | QTableWidget.EditKeyPressed)
        self.plan_table.setToolTip("Double-clic sur une durée : la modifier.\n"
                                   "Double-clic sur un protocole ou une tension : "
                                   "le recharger dans « Déclenchement depuis le PC ».")
        self.plan_table.setMinimumHeight(70)

        class _DurDelegate(QStyledItemDelegate):
            def createEditor(self, parent, option, index):
                sp = QSpinBox(parent)
                sp.setRange(1, 86400)
                sp.setSuffix(" s")
                sp.setAccelerated(True)
                return sp

            def setEditorData(self, ed, index):
                ed.setValue(int(index.data(Qt.EditRole) or 1))

            def setModelData(self, ed, model, index):
                ed.interpretText()
                model.setData(index, int(ed.value()), Qt.EditRole)

            def displayText(self, value, locale):
                try:
                    s = int(value)
                except (TypeError, ValueError):
                    return str(value)
                return f"{s} s" if s < 60 else f"{fmt_dur(s)}  ({s} s)"

            def initStyleOption(self, option, index):
                super().initStyleOption(option, index)
                option.displayAlignment = Qt.AlignRight | Qt.AlignVCenter

        self._plan_dur_delegate = _DurDelegate(self.plan_table)
        self.plan_table.setItemDelegateForColumn(2, self._plan_dur_delegate)
        self.plan_table.cellDoubleClicked.connect(self._plan_load_row)
        self.plan_table.itemChanged.connect(
            lambda it: it.column() == 2 and self._plan_update_total())
        pl.addWidget(self.plan_table, 1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.btn_plan_start = QPushButton("Démarrer")
        self.btn_plan_pause = QPushButton("Pause")
        self.btn_plan_stop = QPushButton("Arrêter")
        for b, ic in ((self.btn_plan_start, "play_20_regular"), (self.btn_plan_pause, "pause_20_regular"),
                      (self.btn_plan_stop, "stop_20_regular")):
            b.setIconSize(QSize(16, 16))
            self._icon(b, ic)
        self.btn_plan_start.clicked.connect(self.plan_start)
        self.btn_plan_pause.clicked.connect(self.plan_pause)
        self.btn_plan_stop.clicked.connect(lambda: self.plan_stop("Plan arrêté"))
        self.chk_plan_loop = QCheckBox("Boucler")
        self.prog_plan = QProgressBar()
        self.prog_plan.setRange(0, 1000)
        self.prog_plan.setValue(0)
        self.prog_plan.setTextVisible(True)
        self.prog_plan.setFormat("")
        self.prog_plan.setMaximumHeight(20)
        self.lbl_plan = QLabel("Plan inactif")
        self.lbl_plan.setObjectName("muted")
        for b in (self.btn_plan_start, self.btn_plan_pause, self.btn_plan_stop):
            row2.addWidget(b)
        row2.addWidget(self.chk_plan_loop)
        row2.addSpacing(8)
        row2.addWidget(self.lbl_plan)
        row2.addWidget(self.prog_plan, 1)
        pl.addLayout(row2)
        v.addWidget(plan, 1)

        self.trig_target = None       # [nom, mV, tentatives, t_envoi, proto, confirme]
        self.trig_active = None       # (nom, mV) apres reussite, jusqu'au relachement
        self.trig_state = "idle"
        self._trig_level = None
        self._trig_acq = None
        self._trig_ui_cache = {}
        self.trig_timer = QTimer(self, interval=200, timeout=self._check_trigger)
        self.plan_timer = QTimer(self, singleShot=True, timeout=self._plan_next)
        self.plan_idx = -1
        self.plan_remaining_ms = None
        self._release_gen = 0         # invalide les messages « Relâché » differes
        self._pd_shown = None         # (cle, mV nominal) affiche en mode USB-PD
        self._pd_cand = None          # (cle, mV, t) candidat au journal (anti-rebond 0,7 s)
        self._pd_logged = None
        self._trig_mode_ready = False
        self._fill_trig_volts(0)
        self._plan_update_total()
        self.trig_ui_timer = QTimer(self, interval=250, timeout=self._trig_tick)
        self._on_trig_mode(self.cb_trig_mode.currentIndex())     # mode par defaut : USB-PD
        self._trig_mode_ready = True
        self.trig_ui_timer.start()
        return w

    def _restyle_trigger(self):
        """Couleurs du theme pour l'onglet Declenchement (mini-courbe, etat, plan)."""
        style_plot(self.trig_spark.getPlotItem())
        self.trig_spark.getAxis("left").setWidth(34)
        self.trig_spark.showGrid(x=False, y=True, alpha=T["grid_alpha"])
        self.trig_spark.setBackground(T["plot_bg"])
        self.trig_spark_curve.setPen(pg.mkPen(T["V"], width=1))
        self.trig_spark_tgt.setPen(pg.mkPen(T["warn"], width=1, style=Qt.DashLine))
        self._trig_ui_cache = {}
        self._set_trig_state(self.trig_state, None, self._trig_level)
        self._plan_mark(self.plan_idx if self._plan_active() else -1)

    # ---- choix de la tension
    def _fill_trig_volts(self, idx):
        vals = TRIGGER_PROTOCOLS[idx][1]
        self.sp_trig_volt.set_values(vals)
        self.sl_trig_volt.blockSignals(True)
        self.sl_trig_volt.setRange(0, len(vals) - 1)
        self.sl_trig_volt.setPageStep(max(1, len(vals) // 10))
        self.sl_trig_volt.blockSignals(False)
        # le curseur n'est utile que pour les protocoles a tension continue (QC 3.0, SCP)
        self.sl_trig_volt.setVisible(len(vals) > 6)
        while self.trig_chip_row.count():
            it = self.trig_chip_row.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self.trig_chips = []
        chip_vals = vals if len(vals) <= 6 else [m for m in (5000, 9000, 12000, 15000, 20000)
                                                 if m in vals]
        for mv in chip_vals:
            b = QPushButton(f"{fmt_num(mv / 1000, 0 if mv % 1000 == 0 else 1)} V")
            b.setObjectName("chip")
            b.setCheckable(True)
            b.setProperty("mv", mv)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, m=mv: self.set_trig_mv(m))
            self.trig_chip_row.addWidget(b)
            self.trig_chips.append(b)
        if len(vals) > 6:
            step = vals[1] - vals[0]
            self.lbl_trig_range.setText(f"{fmt_num(vals[0] / 1000, 1)} à {fmt_num(vals[-1] / 1000, 0)} V"
                                        f" · pas {fmt_num(step / 1000, 2)} V")
        else:
            self.lbl_trig_range.setText("paliers fixes")
        cur = getattr(self, "_trig_mv", 9000)
        self.set_trig_mv(cur if cur in vals else (9000 if 9000 in vals else vals[0]))

    def set_trig_mv(self, mv):
        """Selectionne la tension (arrondie au palier valide le plus proche)."""
        vals = TRIGGER_PROTOCOLS[self.cb_trig_proto.currentIndex()][1]
        mv = min(vals, key=lambda x: abs(x - int(mv)))
        self._trig_mv = mv
        for wdg, val in ((self.sp_trig_volt, mv / 1000), (self.sl_trig_volt, vals.index(mv))):
            wdg.blockSignals(True)
            wdg.setValue(val)
            wdg.blockSignals(False)
        for b in self.trig_chips:
            b.setChecked(b.property("mv") == mv)
        self.btn_trig.setText(f"Déclencher {fmt_num(mv / 1000, 2)} V")
        return mv

    def current_trig_mv(self):
        self.sp_trig_volt.interpretText()       # valeur tapee mais pas encore validee
        return self.set_trig_mv(self.sp_trig_volt.nearest(self.sp_trig_volt.value()))

    def _confirm_voltage(self, mv):
        if mv <= 5500:
            return True
        r = QMessageBox.question(
            self, "Confirmer la tension",
            f"Demander {fmt_num(mv / 1000, 2)} V ?\n\nTout appareil branché sur la sortie du FNB58 "
            f"recevra cette tension.")
        return r == QMessageBox.Yes

    # ---- mode USB-PD (menu de l'appareil) / depuis le PC (experimental)
    def _pc_mode(self):
        return self.cb_trig_mode.currentIndex() == 1

    def _pc_idle_text(self):
        return self.TRIG_IDLE_TEXT if self.chk_trig_pc.isChecked() else self.TRIG_PC_LOCKED_TEXT

    def _pc_send_allowed(self):
        """Seule porte vers la commande de declenchement (0x88) : mode PC, appareil connecte
        et envoi autorise par la case a cocher. -> (autorise, raison du refus)."""
        if not self._pc_mode():
            return False, "mode USB-PD (la tension se choisit dans le menu du FNB58)"
        if not (self.connected and self.acq):
            return False, "aucun appareil connecté"
        if not self.chk_trig_pc.isChecked():
            return False, "envoi depuis le PC non autorisé (case à cocher)"
        return True, ""

    def _stop_pc_activity(self, text):
        """Arrete plan / negociation / declenchement envoyes depuis le PC (et relache)."""
        if self._plan_active():
            self.plan_stop(text)
        elif self.trig_target or self.trig_active:
            self._do_release()

    def _on_trig_mode(self, idx):
        pc = idx == 1
        if not pc:
            self._stop_pc_activity("Plan arrêté (passage en mode USB-PD)")
        self.trig_stack.setCurrentIndex(1 if pc else 0)
        self.lbl_trig_details.setText(self.TRIG_NOTICE_PC if pc else self.TRIG_NOTICE_PD)
        self.trig_single_box.setTitle("Déclenchement depuis le PC" if pc else "USB-PD — menu du FNB58")
        self.chk_trig_pc.setVisible(pc)
        self.plan_box.setEnabled(pc)
        self.plan_box.setTitle("Plan d'étapes (déclenchement intelligent)" if pc else
                               "Plan d'étapes — disponible en mode « depuis le PC »")
        self.plan_box.setToolTip("" if pc else "Le plan d'étapes utilise le déclenchement depuis le "
                                               "PC : choisissez ce mode pour l'utiliser.")
        self._pd_shown = self._pd_cand = self._pd_logged = None
        self._trig_ui_cache = {}
        if pc:
            self.trig_active = None
            self._set_trig_state("idle", self._pc_idle_text(), None)
        else:
            self._set_trig_state("pd", self.PD_IDLE_TEXT, None)
        if self._trig_mode_ready:
            self.logmsg("Mode de déclenchement : " + (
                "depuis le PC (QC / FCP / SCP / AFC, expérimental)" if pc else "USB-PD (menu du FNB58)"))

    def _on_trig_pc_toggled(self, on):
        if on:
            r = QMessageBox.question(self, "Déclenchement depuis le PC", self.PC_RISK,
                                     QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                self.chk_trig_pc.blockSignals(True)
                self.chk_trig_pc.setChecked(False)
                self.chk_trig_pc.blockSignals(False)
                self.logmsg("Envoi depuis le PC laissé désactivé (avertissement non accepté)")
                return
            self.logmsg("Envoi depuis le PC autorisé pour cette session "
                        "(expérimental : peut figer l'appareil)")
        else:
            self._stop_pc_activity("Plan arrêté (envoi depuis le PC désactivé)")
            self.logmsg("Envoi depuis le PC désactivé")
        if self._pc_mode() and self.trig_state == "idle":
            self._set_trig_state("idle", self._pc_idle_text(), None)
        self._trig_tick()

    def do_trigger(self, proto, mv, confirm=True):
        ok, why = self._pc_send_allowed()
        if not ok:                                    # aucun chemin n'envoie 0x88 sans la case
            self.logmsg(f"Déclenchement refusé : {why}")
            self.flash(f"Déclenchement refusé : {why}")
            return False
        vals = TRIGGER_PROTOCOLS[proto][1]
        mv = min(vals, key=lambda x: abs(x - int(mv)))       # jamais hors des paliers valides
        assert mv in vals
        if confirm and not self._confirm_voltage(mv):
            return False
        name = TRIGGER_PROTOCOLS[proto][0]
        self._release_gen += 1
        self.acq.send_trigger(proto, mv)
        self.trig_target = [name, mv, 0, time.monotonic(), proto, False]
        self.trig_active = None
        self.trig_timer.start()
        self._set_trig_state("nego", f"Négociation {name} {fmt_num(mv / 1000, 2)} V…", "warn")
        self.logmsg(f"Déclenchement : {name} {fmt_num(mv / 1000, 2)} V")
        return True

    def on_trigger_clicked(self):
        proto = self.cb_trig_proto.currentIndex()
        self.do_trigger(proto, self.current_trig_mv())

    def _do_release(self):
        sent = bool(self.trig_target or self.trig_active or (self.acq and self.acq.trigger_active))
        if self.acq and sent:          # rien n'a ete demande : on n'envoie rien a l'appareil
            self.acq.send_release()
        self.trig_timer.stop()
        self.trig_target = None
        self.trig_active = None
        self._release_gen += 1
        gen = self._release_gen
        self._set_trig_state("released", "Relâché", None)
        self.logmsg("Déclenchement relâché")

        def measured():                # tension reellement revenue, mesuree 1,5 s plus tard
            if gen != self._release_gen or self.trig_state != "released":
                return
            v = self._vbus_now() if self.connected else None
            self._set_trig_state("released", "Relâché — VBUS mesuré " + (
                "indisponible" if v is None else f"{fmt_num(v, 2)} V"), None)
        QTimer.singleShot(1500, self, measured)

    def on_release_clicked(self):
        if self._plan_active():
            self.plan_stop("Plan arrêté (relâché)")     # plan_stop relache lui-meme
        else:
            self._do_release()

    def _vbus_now(self):
        if not self.recent:
            return None
        return float(np.mean([r[C_V] for r in list(self.recent)[-25:]]))

    def _check_trigger(self):
        if not self.trig_target:
            self.trig_timer.stop()
            return
        name, mv, tries, t0, proto, confirmed = self.trig_target
        v = self._vbus_now()
        target = mv / 1000
        tol = max(0.3, 0.05 * target)
        if v is not None and abs(v - target) <= tol and time.monotonic() - t0 > 0.4:
            extra = " (confirmé par l'appareil)" if confirmed else ""
            self._trigger_finished(True, f"Réussi : {name} — VBUS {fmt_num(v, 2)} V{extra}")
        elif time.monotonic() - t0 > 4.0:
            if confirmed:
                self._trigger_finished(True, f"Accepté par l'appareil, mais VBUS = {fmt_num(v or 0, 2)} V "
                                             f"(attendu {fmt_num(target, 2)} V)")
            else:
                self._trigger_failed(f"VBUS reste à {fmt_num(v or 0, 2)} V")

    def on_trig_result(self, ok):
        if not self.trig_target:
            return
        if ok:
            self.trig_target[5] = True
        else:
            self._trigger_failed("refusé par l'appareil")

    def _trigger_failed(self, why):
        name, mv, tries, t0, proto, _ = self.trig_target
        if tries < 2 and self._pc_send_allowed()[0]:
            self.trig_target = [name, mv, tries + 1, time.monotonic(), proto, False]
            self.acq.send_trigger(proto, mv)
            self.logmsg(f"Échec ({why}) — nouvel essai {tries + 2}/3")
            self._set_trig_state("nego", f"Négociation {name} {fmt_num(mv / 1000, 2)} V… "
                                         f"(essai {tries + 2}/3 : {why})", "warn")
            return
        self._trigger_finished(False, f"Échec : {name} {fmt_num(mv / 1000, 2)} V ({why}). "
                                      f"Le chargeur supporte-t-il ce protocole ?")

    def _trigger_finished(self, ok, text):
        tgt = self.trig_target
        self.trig_timer.stop()
        self.trig_target = None
        self.trig_active = (tgt[0], tgt[1]) if ok and tgt else None
        self._set_trig_state("ok" if ok else "fail", text, "ok" if ok else "error")
        self.logmsg(text)

    STATE_ICONS = {"ok": "checkmark_circle_20_filled", "warn": "flash_20_regular",
                   "error": "error_circle_20_filled", None: "info_20_regular"}

    def _set_trig_state(self, state, detail=None, level=None):
        """Etat du declenchement ; level = None (neutre) / « ok » / « warn » / « error »."""
        self.trig_state = state
        self._trig_level = level
        if detail is not None:
            self.lbl_trig.setText(detail)
        self.lbl_trig.setStyleSheet(f"color:{T[level] if level else T['text']};")
        self._icon(self.trig_state_icon, self.STATE_ICONS.get(level, "info_20_regular"),
                   level or "text_2")
        if hasattr(self, "trig_ui_timer"):
            self._trig_tick()

    def _ui_set(self, key, fn, val):
        """Applique fn(val) seulement si la valeur a change (evite les re-mises en page)."""
        if self._trig_ui_cache.get(key, object()) != val:
            self._trig_ui_cache[key] = val
            fn(val)

    PD_NOTES = {
        "5v": "Aucune tension PD demandée (ou chargeur non PD) : choisissez-la dans le menu PD du FNB58.",
        "fixed": "Tension fixe négociée depuis le menu PD du FNB58, confirmée sur VBUS.",
        "pps": "Tension réglable (PPS / AVS) : la valeur suit le réglage du FNB58.",
    }

    def _pd_tick(self, conn):
        """Mode USB-PD : niveau detecte d'apres VBUS -> (cle, nominal mV, cible mV, badge)."""
        v = self._vbus_now() if conn else None
        if not conn:
            key, label, nom = "off", "—", None
            note = "Branchez le FNB58 (port PC) ou activez la Démo."
        elif v is None:
            key, label, nom = "wait", "—", None
            note = "En attente de mesures…"
        else:
            key, label, nom = pd_level(v)
            note = self.PD_NO_VBUS if key == "none" else self.PD_NOTES[key]
        active = key in ("fixed", "pps")
        self._ui_set("pd_lvl", self.lbl_pd_level.setText, label)
        self._ui_set("pd_lvl_c", self.lbl_pd_level.setStyleSheet,
                     f"color:{T['ok'] if active else T['text']};")
        self._ui_set("pd_note", self.lbl_pd_note.setText, note)
        # journal : changement de niveau stable depuis au moins 0,7 s (anti-rebond)
        now = time.monotonic()
        cand = None
        if key in ("none", "5v", "fixed"):
            cand = (key, nom)
        elif key == "pps":
            cand = (key, int(round(v * 10)) * 100)
        if cand is None:
            self._pd_cand = None
        elif self._pd_cand is None or self._pd_cand[:2] != cand:
            self._pd_cand = (*cand, now)
        elif now - self._pd_cand[2] >= 0.7 and self._pd_logged != cand:
            self._pd_logged = cand
            k, mv = cand
            self.logmsg("USB-PD : " + ("pas de VBUS" if k == "none" else
                                       "5 V (par défaut)" if k == "5v" else
                                       f"{mv // 1000} V détecté" if k == "fixed" else
                                       f"PPS / AVS ≈ {fmt_num(mv / 1000, 1)} V détecté"))
        # etat (ligne sous la mini-courbe) : seulement quand le niveau change
        shown = (key, nom if key != "pps" else None)
        if shown != self._pd_shown:
            self._pd_shown = shown
            text, lvl = {
                "off": (self.PD_IDLE_TEXT, None),
                "wait": ("En attente de mesures…", None),
                "none": ("Pas de VBUS sur l'entrée du FNB58.", None),
                "5v": ("5 V par défaut : " + self.PD_IDLE_TEXT[len("En attente : "):], None),
                "fixed": (f"USB-PD {fmt_num((nom or 0) / 1000, 0)} V détecté et confirmé sur VBUS.", "ok"),
                "pps": ("PPS / AVS détecté : tension réglable, suivie en direct.", "ok"),
            }[key]
            self._set_trig_state("pd", text, lvl)
        # cible du panneau en direct : palier fixe, ou valeur PPS stable
        if key in ("5v", "fixed"):
            tgt = nom
        elif key == "pps" and self._pd_logged and self._pd_logged[0] == "pps":
            tgt = self._pd_logged[1]
        else:
            tgt = None
        if key == "fixed":
            badge = (f"PD {nom // 1000} V", "ok")
        elif key == "pps":
            badge = (f"PPS {fmt_num(v, 1)} V", "ok")
        elif key == "5v":
            badge = ("5 V", None)
        elif key == "none":
            badge = ("Pas de VBUS", None)
        else:
            badge = ("Non connecté" if key == "off" else "En attente", None)
        self._pd_sb = (f"{nom // 1000} V" if key == "fixed" else badge[0]) if active else ""
        return tgt, badge

    def _trig_tick(self):
        """Rafraichit l'etat visible (pastille, VBUS en direct, boutons, progression du plan)."""
        pc = self._pc_mode()
        if self.acq is not self._trig_acq:             # changement demo <-> appareil
            self._trig_acq = self.acq
            self._pd_shown = self._pd_cand = self._pd_logged = None
            if pc and self.trig_target is None and self.trig_state in ("ok", "released", "fail"):
                self.trig_active = None
                self._set_trig_state("idle", self._pc_idle_text(), None)
                return
        conn = bool(self.connected and self.acq)
        if not conn and self.trig_state == "ok":
            self.trig_active = None
            self.trig_state = "idle"
        if pc:
            self._pd_sb = ""
            state = self.trig_state if conn else "off"
            text, level = self.TRIG_STATES[state]
            if state == "nego" and self.trig_target:
                text = f"Négociation… {self.trig_target[2] + 1}/3"
            tgt_mv = (self.trig_target[1] if self.trig_target
                      else self.trig_active[1] if self.trig_active else None)
        else:
            tgt_mv, (text, level) = self._pd_tick(conn)
        fg = T[level] if level else T["text_2"]
        bg = rgba(T[level], 0.14) if level else T["control"]
        self._ui_set("badge", self.lbl_trig_badge.setText, text)
        self._ui_set("badge_css", self.lbl_trig_badge.setStyleSheet,
                     f"background:{bg};color:{fg};border:1px solid {rgba(fg, 0.35)};"
                     f"border-radius:4px;padding:1px 10px;")

        # ---- boutons (mode PC : connecte ET envoi autorise par la case a cocher)
        plan_on = self._plan_active()
        paused = self.plan_remaining_ms is not None
        busy = self.trig_target is not None
        allowed = self.chk_trig_pc.isChecked()
        if not conn:
            why = "Aucun appareil connecté (branchez le FNB58 ou activez la Démo)"
        elif not allowed:
            why = "Cochez « Autoriser l'envoi depuis le PC » (en haut) pour activer"
        elif plan_on:
            why = "Un plan est en cours : arrêtez-le d'abord"
        elif busy:
            why = "Négociation en cours…"
        else:
            why = "Envoie la demande au chargeur branché sur l'entrée"
        self._ui_set("go_en", self.btn_trig.setEnabled, pc and conn and allowed and not busy
                     and not plan_on)
        self._ui_set("go_tip", self.btn_trig.setToolTip, why)
        self._ui_set("rel_en", self.btn_release.setEnabled, conn)
        n_rows = self.plan_table.rowCount()
        if hasattr(self, "act_release"):          # menus : suivent le mode et le plan
            self._ui_set("rel_act", self.act_release.setEnabled, pc and conn)
            self._ui_set("pl_imp_act", self.act_plan_import.setEnabled, pc and not plan_on)
            self._ui_set("pl_exp_act", self.act_plan_export.setEnabled, n_rows > 0)
        can_start = pc and conn and allowed and n_rows > 0 and (not plan_on or paused)
        self._ui_set("pl_start", self.btn_plan_start.setEnabled, can_start)
        self._ui_set("pl_start_tip", self.btn_plan_start.setToolTip,
                     "Lance les étapes dans l'ordre" if can_start or (plan_on and not paused)
                     else "Plan vide : ajoutez au moins une étape" if conn and allowed and not n_rows
                     else why)
        self._ui_set("pl_start_t", self.btn_plan_start.setText, "Reprendre" if paused else "Démarrer")
        self._ui_set("pl_pause", self.btn_plan_pause.setEnabled, self.plan_timer.isActive())
        self._ui_set("pl_stop", self.btn_plan_stop.setEnabled, plan_on)
        self._ui_set("pl_exp", self.btn_plan_export.setEnabled, n_rows > 0)
        for k, b in enumerate(self.plan_edit_btns):
            self._ui_set(f"pl_ed{k}", b.setEnabled, not plan_on)
        self._ui_set("pl_trig", self.plan_table.setEditTriggers,
                     QTableWidget.NoEditTriggers if plan_on
                     else QTableWidget.DoubleClicked | QTableWidget.EditKeyPressed)

        # ---- VBUS en direct, cible et ecart
        v = self._vbus_now() if conn else None
        self._ui_set("live_v", self.lbl_live_v.setText, "—" if v is None else f"{fmt_num(v, 2)}\u202fV")
        if tgt_mv:
            tgt = tgt_mv / 1000
            self._ui_set("live_t", self.lbl_live_tgt.setText, f"Cible  {fmt_num(tgt, 2)} V")
            if v is None:
                self._ui_set("live_d", self.lbl_live_delta.setText, "")
            else:
                d = v - tgt
                ok = abs(d) <= max(0.3, 0.05 * tgt)
                sign = "±" if abs(d) < 0.005 else "+" if d > 0 else "−"
                self._ui_set("live_d", self.lbl_live_delta.setText,
                             f"Écart {sign}{fmt_num(abs(d), 2)} V")
                self._ui_set("live_dc", self.lbl_live_delta.setStyleSheet,
                             f"color:{T['ok'] if ok else T['warn'] if busy else T['error']};")
        else:
            self._ui_set("live_t", self.lbl_live_tgt.setText, "Cible  —")
            self._ui_set("live_d", self.lbl_live_delta.setText,
                         "aucun déclenchement actif" if pc else "aucune tension négociée")
            self._ui_set("live_dc", self.lbl_live_delta.setStyleSheet, f"color:{T['text_2']};")
        if self._trig_page.isVisible():
            rate = self.acq.rate if self.acq else 100.0
            data = self.raw.last(int(20 * rate)) if conn else self.raw.last(0)
            if len(data) > 1:
                step = max(1, len(data) // 400)
                t, vv = data[::step, C_T], data[::step, C_V]
                self.trig_spark_curve.setData(t - t[-1], vv)
                lo, hi = float(vv.min()), float(vv.max())
                if tgt_mv:
                    lo, hi = min(lo, tgt_mv / 1000), max(hi, tgt_mv / 1000)
                pad = max(0.25, 0.15 * (hi - lo))     # place pour les graduations extremes
                self.trig_spark.setYRange(lo - pad, hi + pad, padding=0)
                self.trig_spark.setXRange(-20, 0, padding=0)
            else:
                self.trig_spark_curve.setData([], [])
            self.trig_spark_tgt.setVisible(bool(tgt_mv))
            if tgt_mv:
                self.trig_spark_tgt.setPos(tgt_mv / 1000)

        # ---- progression du plan
        if plan_on and self.plan_idx >= 0:
            rows = self._plan_rows()
            if self.plan_idx < len(rows):
                rem_ms = (self.plan_timer.remainingTime() if self.plan_timer.isActive()
                          else (self.plan_remaining_ms or 0))
                rem = max(0.0, rem_ms / 1000)
                total = sum(d for _, _, d in rows) or 1
                done = sum(d for _, _, d in rows[:self.plan_idx]) + rows[self.plan_idx][2] - rem
                left = rem + sum(d for _, _, d in rows[self.plan_idx + 1:])
                self.prog_plan.setValue(int(1000 * min(1.0, done / total)))
                self.prog_plan.setFormat(f"Étape {self.plan_idx + 1}/{len(rows)} · reste {fmt_dur(rem)}"
                                         f" · plan {fmt_dur(left)}" + (" · en pause" if paused else ""))
        elif self.prog_plan.format():
            self.prog_plan.setValue(0)
            self.prog_plan.setFormat("")

    # ---- plan
    def _plan_active(self):
        return self.plan_timer.isActive() or self.plan_remaining_ms is not None or self.plan_idx >= 0

    def _plan_update_total(self):
        rows = self._plan_rows()
        if not rows:
            self.lbl_plan_total.setText("Plan vide : choisissez protocole + tension, puis « Ajouter »")
            return
        top = max(mv for _, mv, _ in rows)
        n = len(rows)
        self.lbl_plan_total.setText(f"{n} étape{'s' if n > 1 else ''} · durée totale "
                                    f"{fmt_dur(sum(d for _, _, d in rows))} · max {fmt_num(top / 1000, 2)} V")

    def _plan_mark(self, idx):
        """Met en evidence l'etape en cours (idx < 0 : aucune)."""
        t = self.plan_table
        t.blockSignals(True)
        try:
            for r in range(t.rowCount()):
                cur = r == idx
                t.setVerticalHeaderItem(r, QTableWidgetItem(str(r + 1)))
                for c in range(3):
                    it = t.item(r, c)
                    if it is None:
                        continue
                    it.setData(Qt.BackgroundRole, qcolor(T["accent"], 0.18) if cur else None)
                    it.setData(Qt.ForegroundRole, QColor(T["text_2"]) if 0 <= idx and r < idx
                               else None)
                    it.setFont(ui_font(9, semibold=cur, tnum=True))
        finally:
            t.blockSignals(False)
        t.viewport().update()
        if 0 <= idx < t.rowCount():
            t.clearSelection()
            t.scrollToItem(t.item(idx, 0))

    def _plan_load_row(self, r, c):
        if c >= 2 or self._plan_active():
            return
        p, mv, _ = self._plan_rows()[r]
        self.cb_trig_proto.setCurrentIndex(p)
        self.set_trig_mv(mv)

    def plan_add(self):
        proto = self.cb_trig_proto.currentIndex()
        mv = self.current_trig_mv()
        self.sp_step_dur.interpretText()
        self._plan_add_row(proto, mv, self.sp_step_dur.value())
        self.plan_table.scrollToBottom()

    def _plan_add_row(self, proto, mv, dur):
        t = self.plan_table
        t.blockSignals(True)
        r = t.rowCount()
        t.insertRow(r)
        it = QTableWidgetItem(TRIGGER_PROTOCOLS[proto][0])
        it.setData(Qt.UserRole, proto)
        it.setFlags(it.flags() & ~Qt.ItemIsEditable)
        t.setItem(r, 0, it)
        it = QTableWidgetItem(f"{fmt_num(mv / 1000, 2)}\u202fV")
        it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        it.setData(Qt.UserRole, mv)
        it.setFlags(it.flags() & ~Qt.ItemIsEditable)
        t.setItem(r, 1, it)
        it = QTableWidgetItem()
        it.setData(Qt.EditRole, int(dur))
        it.setToolTip("Double-clic pour modifier la durée")
        t.setItem(r, 2, it)
        t.blockSignals(False)
        self._plan_update_total()

    def _plan_rows(self):
        out = []
        for r in range(self.plan_table.rowCount()):
            out.append((self.plan_table.item(r, 0).data(Qt.UserRole),
                        self.plan_table.item(r, 1).data(Qt.UserRole),
                        max(1, int(self.plan_table.item(r, 2).data(Qt.EditRole) or 1))))
        return out

    def plan_del(self):
        rows = sorted({i.row() for i in self.plan_table.selectedIndexes()}, reverse=True)
        if not rows and self.plan_table.currentRow() >= 0:
            rows = [self.plan_table.currentRow()]
        for r in rows:
            self.plan_table.removeRow(r)
        self._plan_mark(-1)
        self._plan_update_total()

    def plan_clear(self):
        if not self.plan_table.rowCount():
            return
        if QMessageBox.question(self, "Vider le plan",
                                f"Supprimer les {self.plan_table.rowCount()} étapes du plan ?") \
                != QMessageBox.Yes:
            return
        self.plan_table.setRowCount(0)
        self._plan_update_total()

    def plan_move(self, d):
        r = self.plan_table.currentRow()
        rows = self._plan_rows()
        if r < 0 or not 0 <= r + d < len(rows):
            return
        rows[r], rows[r + d] = rows[r + d], rows[r]
        self.plan_table.setRowCount(0)
        for row in rows:
            self._plan_add_row(*row)
        self.plan_table.selectRow(r + d)

    def plan_export(self):
        path, _ = QFileDialog.getSaveFileName(self, "Exporter le plan", os.path.join(
            os.path.expanduser("~"), "Documents", "plan_declenchement.json"), "JSON (*.json)")
        if path:
            with open(path, "w", encoding="utf-8") as f:
                json.dump([{"protocole": TRIGGER_PROTOCOLS[p][0], "mV": mv, "duree_s": d}
                           for p, mv, d in self._plan_rows()], f, ensure_ascii=False, indent=1)
            self.logmsg(f"Plan exporté : {path}")

    def plan_import(self):
        path, _ = QFileDialog.getOpenFileName(self, "Importer un plan", os.path.join(
            os.path.expanduser("~"), "Documents"), "JSON (*.json)")
        if not path:
            return
        try:
            names = [n for n, _ in TRIGGER_PROTOCOLS]
            with open(path, encoding="utf-8") as fh:
                steps = json.load(fh)
            parsed = []
            for s in steps:
                p = names.index(s["protocole"])
                if int(s["mV"]) not in TRIGGER_PROTOCOLS[p][1]:
                    raise ValueError(f"tension {s['mV']} mV invalide pour {s['protocole']}")
                parsed.append((p, int(s["mV"]), max(1, int(s["duree_s"]))))
            self.plan_table.setRowCount(0)
            for row in parsed:
                self._plan_add_row(*row)
            self._plan_update_total()
            self.logmsg(f"Plan importé : {len(steps)} étapes")
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Importer", f"Plan invalide : {e}")

    def plan_start(self):
        if self.plan_remaining_ms is not None:          # reprise apres pause
            self.plan_timer.start(self.plan_remaining_ms)
            self.plan_remaining_ms = None
            self.lbl_plan.setText(f"Étape {self.plan_idx + 1} (reprise)")
            self.logmsg("Plan repris")
            self._trig_tick()
            return
        rows = self._plan_rows()
        if not rows:
            return
        ok, why = self._pc_send_allowed()
        if not ok:
            self.flash(f"Plan non démarré : {why}")
            return
        top = max(mv for _, mv, _ in rows)
        if not self._confirm_voltage(top):
            return
        self.plan_idx = -1
        self.logmsg("Plan démarré")
        self._plan_next()

    def _plan_next(self):
        rows = self._plan_rows()
        self.plan_idx += 1
        if self.plan_idx >= len(rows):
            if self.chk_plan_loop.isChecked() and rows:
                self.plan_idx = 0
            else:
                self.plan_stop("Plan terminé")
                return
        p, mv, d = rows[self.plan_idx]
        self._plan_mark(self.plan_idx)
        if not self.do_trigger(p, mv, confirm=False):
            self.plan_stop(f"Plan interrompu : {self._pc_send_allowed()[1] or 'déclenchement refusé'}")
            return
        self.lbl_plan.setText(f"Étape {self.plan_idx + 1}/{len(rows)} : "
                              f"{TRIGGER_PROTOCOLS[p][0]} {fmt_num(mv / 1000, 2)} V pendant {fmt_dur(d)}")
        self.plan_timer.start(d * 1000)
        self._trig_tick()

    def plan_pause(self):
        if self.plan_timer.isActive():
            self.plan_remaining_ms = max(1, self.plan_timer.remainingTime())
            self.plan_timer.stop()
            self.lbl_plan.setText(f"En pause à l'étape {self.plan_idx + 1} "
                                  f"(la tension reste appliquée)")
            self.logmsg("Plan en pause")
            self._trig_tick()

    def plan_stop(self, text):
        was = self.plan_timer.isActive() or self.plan_remaining_ms is not None or self.plan_idx >= 0
        self.plan_timer.stop()
        self.plan_remaining_ms = None
        self.plan_idx = -1
        self.lbl_plan.setText(text)
        self._plan_mark(-1)
        if was:
            self._do_release()
            self.logmsg(text)
        self._trig_tick()

    # ---------------------------------------------------------------- hors-ligne
    OFF_TILES = [("dur", "Durée"), ("vmin", "Tension min"), ("vmax", "Tension max"),
                 ("imax", "Courant max"), ("pmax", "Puissance max"), ("mah", "Capacité"),
                 ("wh", "Énergie")]

    def _build_offline_tab(self):
        from PySide6.QtWidgets import QStackedWidget
        w = QWidget()
        w.setObjectName("offTab")
        self._off_page = w
        v = QVBoxLayout(w)
        v.setContentsMargins(12, 8, 12, 8)
        v.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_import = QPushButton("Importer depuis l'appareil")
        self.btn_import.setObjectName("primary")
        self.btn_import.setIconSize(QSize(16, 16))
        self._icon(self.btn_import, "arrow_download_20_regular", "on_accent")
        self.btn_import.clicked.connect(self.on_import_clicked)
        self.prog_import = QProgressBar()
        self.prog_import.setRange(0, 100)
        self.prog_import.setValue(0)
        self.prog_import.setMaximumHeight(20)
        self.prog_import.setVisible(False)
        self.lbl_off = QLabel("Aucun enregistrement importé.")
        self.lbl_off.setWordWrap(True)
        self._off_level = None
        self.btn_off_csv = QPushButton("Exporter CSV…")
        self.btn_off_csv.setIconSize(QSize(16, 16))
        self._icon(self.btn_off_csv, "arrow_export_up_20_regular")
        self.btn_off_csv.clicked.connect(self.export_offline_csv)
        self.btn_off_csv.setEnabled(False)
        self.btn_off_csv.setToolTip("Importez d'abord un enregistrement")
        row.addWidget(self.btn_import)
        row.addWidget(self.prog_import, 2)
        row.addWidget(self.lbl_off, 3)
        row.addWidget(self.btn_off_csv)
        v.addLayout(row)

        self.off_stack = QStackedWidget()
        v.addWidget(self.off_stack, 1)

        # ---- page 0 : etat vide (mode d'emploi)
        empty = QWidget()
        el = QVBoxLayout(empty)
        el.setContentsMargins(0, 0, 0, 0)
        card = QFrame()
        card.setObjectName("emptyState")
        card.setMaximumWidth(760)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(24, 16, 24, 16)
        cl.setSpacing(8)
        self.lbl_off_empty_title = QLabel("Aucun enregistrement importé")
        self.lbl_off_empty_title.setFont(ui_font(13.5, semibold=True))
        cl.addWidget(self.lbl_off_empty_title)
        intro = QLabel("Le FNB58 peut enregistrer une courbe tension + courant dans sa mémoire, "
                       "sans PC (par exemple pendant une charge loin de l'ordinateur). "
                       "Cet onglet la récupère et l'affiche.")
        intro.setWordWrap(True)
        cl.addWidget(intro)
        steps = QLabel(
            "<ol style='margin-left:-20px'>"
            "<li>Sur le FNB58, lancez un enregistrement depuis son menu d'enregistrement "
            "hors-ligne (choisissez l'intervalle d'échantillonnage ; voir le manuel FNIRSI).</li>"
            "<li>Laissez la mesure se dérouler, puis arrêtez l'enregistrement sur l'appareil.</li>"
            "<li>Branchez le port <b>PC</b> du FNB58 à l'ordinateur : l'état passe à « Connecté ».</li>"
            "<li>Cliquez sur <b>Importer depuis l'appareil</b>. Le transfert prend quelques secondes.</li>"
            "</ol>")
        steps.setWordWrap(True)
        steps.setTextFormat(Qt.RichText)
        cl.addWidget(steps)
        note = QLabel("Seules la tension et le courant sont stockés ; la puissance, la capacité (mAh) "
                      "et l'énergie (Wh) sont calculées à l'import. Export possible en CSV.")
        note.setObjectName("muted")
        note.setWordWrap(True)
        cl.addWidget(note)
        conn = QHBoxLayout()
        conn.setSpacing(6)
        self.off_conn_icon = QLabel()
        self.off_conn_icon.setFixedSize(16, 16)
        self.lbl_off_conn = QLabel("")
        conn.addWidget(self.off_conn_icon)
        conn.addWidget(self.lbl_off_conn, 1)
        cl.addLayout(conn)
        cl.addStretch(1)
        el.addStretch(1)
        el.addWidget(card, 0, Qt.AlignHCenter)
        el.addStretch(2)
        self.off_stack.addWidget(empty)

        # ---- page 1 : resultats (bandeau de valeurs + courbes + curseur)
        res = QWidget()
        rl = QVBoxLayout(res)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(8)
        tiles = QHBoxLayout()
        tiles.setSpacing(8)
        self.off_tiles = {}
        for key, title in self.OFF_TILES:
            f = QFrame()
            f.setObjectName("tile")
            fl = QVBoxLayout(f)
            fl.setContentsMargins(8, 4, 8, 4)
            fl.setSpacing(0)
            t = QLabel(title)
            t.setObjectName("muted")
            val = QLabel("—")
            val.setFont(num_font(13.5, display=False))
            sub = QLabel("")
            sub.setObjectName("muted")
            sub.setFont(ui_font(9, tnum=True))
            fl.addWidget(t)
            fl.addWidget(val)
            fl.addWidget(sub)
            tiles.addWidget(f, 1)
            self.off_tiles[key] = (val, sub)
        rl.addLayout(tiles)
        self.lbl_off_cursor = QLabel("Survolez les courbes pour lire les valeurs · molette = zoom, "
                                     "glisser = déplacer, double-clic = vue complète")
        self.lbl_off_cursor.setObjectName("muted")
        self.lbl_off_cursor.setFont(ui_font(9, tnum=True))
        rl.addWidget(self.lbl_off_cursor)
        self.off_glw = pg.GraphicsLayoutWidget()
        self.off_glw.scene().sigMouseClicked.connect(
            lambda ev: ev.double() and [p.enableAutoRange() for p in self.off_plots])
        self.off_glw.ci.layout.setSpacing(0)
        self.off_glw.ci.setContentsMargins(0, 4, 8, 0)
        self.off_curves = {}
        self.off_plots = []
        self.off_vlines = []
        self.off_tags = []
        first = None
        specs = (("V", "Tension · V"), ("I", "Courant · A"), ("P", "Puissance · W"))
        for n, (key, label) in enumerate(specs):
            p = self.off_glw.addPlot(row=n, col=0, axisItems={"bottom": TimeAxis("bottom"),
                                                              "left": FrAxis("left")})
            p.setDownsampling(auto=True, mode="peak")
            p.setClipToView(True)
            if first is None:
                first = p
            else:
                p.setXLink(first)
            self.off_curves[key] = p.plot()
            vl = pg.InfiniteLine(angle=90, movable=False)
            vl.setVisible(False)
            p.addItem(vl, ignoreBounds=True)
            self.off_vlines.append(vl)
            self.off_plots.append(p)
            self.off_tags.append((p, key, label, n == len(specs) - 1))
        self.off_glw.scene().sigMouseMoved.connect(self._off_mouse_moved)
        rl.addWidget(self.off_glw, 1)
        self.off_stack.addWidget(res)

        self.offline = None            # (t, V, I, rate)
        self._off_busy = False
        self._off_acq = None
        self.off_ui_timer = QTimer(self, interval=400, timeout=self._off_tick)
        self.off_ui_timer.start()
        return w

    def _restyle_offline(self):
        self.off_glw.setBackground(T["plot_bg"])
        for p, key, label, last in self.off_tags:
            style_plot(p, last=last)
            if getattr(p, "_tag", None) is not None:
                p._tag.setParentItem(None)
                p.vb.scene() and p.vb.scene().removeItem(p._tag)
            p._tag = plot_tag(p, label)
            self.off_curves[key].setPen(pg.mkPen(T[key], width=1))
        for vl in self.off_vlines:
            vl.setPen(pg.mkPen(T["plot_cursor"], width=1, style=Qt.DashLine))
        self._off_status(self.lbl_off.text(), self._off_level)
        self._off_conn_cache = None
        self._off_tick()

    def _off_status(self, text, level=None):
        """Texte d'etat de l'import ; level = None / « ok » / « warn » / « error »."""
        self._off_level = level
        self.lbl_off.setText(text)
        self.lbl_off.setStyleSheet(f"color:{T[level] if level else T['text']};")

    def _off_tick(self):
        if self._off_busy and self.acq is not self._off_acq:      # acquisition relancee
            self._off_busy = False
            self.prog_import.setVisible(False)
            self._off_status("Import interrompu (acquisition redémarrée)", "error")
        conn = bool(self.connected and self.acq)
        en = conn and not self._off_busy
        if self.btn_import.isEnabled() != en:
            self.btn_import.setEnabled(en)
        tip = ("Transfert en cours…" if self._off_busy else
               "Lit la courbe stockée dans la mémoire du FNB58" if conn else
               "Aucun appareil connecté : branchez le port PC du FNB58 (ou activez la Démo)")
        if self.btn_import.toolTip() != tip:
            self.btn_import.setToolTip(tip)
        cstate = (conn, T.get("name"))
        if getattr(self, "_off_conn_cache", None) != cstate:
            self._off_conn_cache = cstate
            self.lbl_off_conn.setText("Appareil connecté : prêt à importer." if conn
                                      else "Aucun appareil connecté.")
            self.lbl_off_conn.setStyleSheet(f"color:{T['ok'] if conn else T['text_2']};")
            self._icon(self.off_conn_icon, "plug_connected_20_regular" if conn
                       else "plug_disconnected_20_regular", "ok" if conn else "text_2")
        has = self.offline is not None and not self._off_busy
        if self.btn_off_csv.isEnabled() != has:
            self.btn_off_csv.setEnabled(has)
            if hasattr(self, "act_off_csv"):
                self.act_off_csv.setEnabled(has)
            self.btn_off_csv.setToolTip("Enregistrer les points importés en CSV" if has
                                        else "Importez d'abord un enregistrement")

    def on_import_clicked(self):
        if not self.connected or not self.acq:
            QMessageBox.warning(self, "Importer", "Aucun appareil connecté.")
            return
        if self._off_busy:
            return
        if self.offline is not None and QMessageBox.question(
                self, "Importer", "L'enregistrement importé actuel sera remplacé. Continuer ?") \
                != QMessageBox.Yes:
            return
        self._off_busy = True
        self._off_acq = self.acq
        self.prog_import.setRange(0, 0)               # indetermine jusqu'a l'en-tete
        self.prog_import.setVisible(True)
        self._off_status("Lecture de l'en-tête de l'enregistrement…")
        self.logmsg("Import hors-ligne demandé")
        self._off_tick()
        self.acq.start_import()

    def on_rec_progress(self, got, total):
        self.prog_import.setRange(0, max(1, total))
        self.prog_import.setValue(got)
        self.prog_import.setFormat("%p %")
        self.prog_import.setVisible(True)
        self._off_status(f"Transfert : {got} / {total} points…")

    def on_rec_failed(self, why):
        self._off_busy = False
        self.prog_import.setVisible(False)
        self._off_status(f"Échec de l'import : {why}", "error")
        self.logmsg(f"Import hors-ligne échoué : {why}")
        self._off_tick()

    def on_rec_done(self, arr, rate):
        self._off_busy = False
        self.prog_import.setVisible(False)
        self._off_tick()
        if len(arr) == 0:
            self._off_status("L'appareil ne contient aucun enregistrement.", "warn")
            if self.offline is None:
                self.lbl_off_empty_title.setText("L'appareil ne contient aucun enregistrement")
                self.off_stack.setCurrentIndex(0)
            self.logmsg("Import : aucune donnée enregistrée dans l'appareil")
            return
        rate = rate if rate > 0 else 1.0
        t = np.arange(len(arr)) / rate
        V, I = arr[:, 0], arr[:, 1]
        P = V * I
        self.offline = (t, V, I, rate)
        for key, y in (("V", V), ("I", I), ("P", P)):
            self.off_curves[key].setData(t, y)
        for p in self.off_plots:
            p.enableAutoRange()
        dt = 1.0 / rate
        mah = float(np.sum(I)) * dt / 3.6
        mwh = float(np.sum(P)) * dt / 3.6
        u = "\u202f"
        tiles = {
            "dur": (fmt_dur(len(arr) * dt), f"{len(arr)} pts · {fmt_num(rate, 2)}{u}éch/s"),
            "vmin": (f"{fmt_num(V.min(), 3)}{u}V", f"moy. {fmt_num(V.mean(), 3)}{u}V"),
            "vmax": (f"{fmt_num(V.max(), 3)}{u}V",
                     f"écart {fmt_num((V.max() - V.min()) * 1000, 0)}{u}mV"),
            "imax": (f"{fmt_num(I.max(), 3)}{u}A", f"moy. {fmt_num(I.mean(), 3)}{u}A"),
            "pmax": (f"{fmt_num(P.max(), 2)}{u}W", f"moy. {fmt_num(P.mean(), 2)}{u}W"),
            "mah": (f"{fmt_num(mah, 1)}{u}mAh", ""),
            "wh": (f"{fmt_num(mwh / 1000, 4)}{u}Wh", f"{fmt_num(mwh, 1)}{u}mWh"),
        }
        for key, (val, sub) in tiles.items():
            self.off_tiles[key][0].setText(val)
            self.off_tiles[key][1].setText(sub)
        self.off_stack.setCurrentIndex(1)
        self._off_status(f"Importé à {datetime.now():%H:%M} : {len(arr)} points, "
                         f"{fmt_dur(len(arr) * dt)}", "ok")
        self._off_tick()
        self.logmsg(f"Import hors-ligne : {len(arr)} points, {fmt_num(mah, 1)} mAh")

    def _off_mouse_moved(self, pos):
        if self.offline is None:
            return
        for p in self.off_plots:
            if p.sceneBoundingRect().contains(pos):
                x = p.vb.mapSceneToView(pos).x()
                t, V, I, rate = self.offline
                k = int(np.clip(round(x * rate), 0, len(t) - 1))
                for vl in self.off_vlines:
                    vl.setPos(t[k])
                    vl.setVisible(True)
                u = "\u202f"
                self.lbl_off_cursor.setText(
                    f"Curseur   t {fmt_dur(t[k])}    {fmt_num(V[k], 3)}{u}V    "
                    f"{fmt_num(I[k], 3)}{u}A    {fmt_num(V[k] * I[k], 2)}{u}W    "
                    f"point {k + 1} / {len(t)}")
                self.lbl_off_cursor.setStyleSheet(f"color:{T['text']};")
                return

    def export_offline_csv(self):
        if self.offline is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Exporter l'enregistrement", os.path.join(
            os.path.expanduser("~"), "Documents",
            f"FNB58_horsligne_{datetime.now():%Y-%m-%d_%H-%M-%S}.csv"), "CSV (*.csv)")
        if not path:
            return
        t, V, I, rate = self.offline
        delim = ";" if self.chk_excel_fr.isChecked() else ","
        f = self._csv_fmt
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            wr = csv.writer(fh, delimiter=delim)
            wr.writerow(["Temps (s)", "Tension (V)", "Courant (A)", "Puissance (W)"])
            for k in range(len(t)):
                wr.writerow([f(t[k], 3), f(V[k], 5), f(I[k], 5), f(V[k] * I[k], 4)])
        self._off_status(f"Exporté : {os.path.basename(path)} ({len(t)} lignes)", "ok")
        self.logmsg(f"Enregistrement hors-ligne exporté : {path}")

    STAT_ROWS = [("Tension", "V", "V", 4), ("Courant", "A", "I", 4), ("Puissance", "W", "P", 3),
                 ("D+", "V", "DP", 3), ("D−", "V", "DN", 3), ("Température", "°C", "T", 1)]
    STAT_COLS = ["Minimum", "Maximum", "Moyenne", "Actuel", "Écart (max − min)"]

    def _build_stats_tab(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(12, 8, 12, 8)
        v.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(2)
        self.lbl_stats_info = QLabel("Aucune mesure depuis la remise à zéro")
        self.lbl_stats_info.setObjectName("status")
        self.lbl_stats_info.setFont(ui_font(9, tnum=True))
        head.addWidget(self.lbl_stats_info, 1)
        head.addWidget(self._tool("copy_20_regular", "Copier le tableau (séparé par des tabulations) "
                                  "pour le coller dans Excel", self._stats_copy, "Copier"))
        head.addWidget(self._tool("arrow_counterclockwise_20_regular",
                                  "Remettre à zéro les statistiques et les compteurs mAh / Wh",
                                  lambda: (self.reset_counters(True), self._refresh_stats()),
                                  "Remettre à zéro"))
        v.addLayout(head)

        # colonne 0 = grandeur (pastille de la couleur des courbes), puis les valeurs
        self.stats = QTableWidget(len(self.STAT_ROWS), len(self.STAT_COLS) + 1)
        self.stats.setObjectName("statsTable")
        self.stats.setFont(ui_font(9, tnum=True))
        self.stats.horizontalHeader().setFont(ui_font(9))
        self.stats.setHorizontalHeaderLabels(["Grandeur"] + self.STAT_COLS)
        self.stats.horizontalHeaderItem(0).setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._stat_items = []
        self._stat_swatches = []
        for r, (name, unit, ck, _) in enumerate(self.STAT_ROWS):
            cell = QWidget()
            hl = QHBoxLayout(cell)
            hl.setContentsMargins(10, 0, 4, 0)
            hl.setSpacing(8)
            sw = QFrame()
            sw.setFixedSize(3, 14)
            self._stat_swatches.append((sw, ck))
            n = QLabel(name)
            u = QLabel(unit)
            u.setObjectName("muted")
            hl.addWidget(sw)
            hl.addWidget(n)
            hl.addWidget(u)
            hl.addStretch(1)
            self.stats.setCellWidget(r, 0, cell)
            self.stats.setItem(r, 0, QTableWidgetItem(""))
            row = []
            for c in range(len(self.STAT_COLS)):
                it = QTableWidgetItem("—")
                it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if c == 3:
                    it.setFont(ui_font(9, semibold=True, tnum=True))
                self.stats.setItem(r, c + 1, it)
                row.append(it)
            self._stat_items.append(row)
        hh = self.stats.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.Stretch)
        hh.setSectionResizeMode(0, QHeaderView.Fixed)
        hh.resizeSection(0, 180)
        hh.setDefaultAlignment(Qt.AlignRight | Qt.AlignVCenter)
        vh = self.stats.verticalHeader()
        vh.setSectionResizeMode(QHeaderView.Fixed)
        vh.setDefaultSectionSize(28)
        vh.setVisible(False)
        self.stats.setEditTriggers(QTableWidget.NoEditTriggers)
        self.stats.setAlternatingRowColors(True)
        self.stats.setShowGrid(False)
        self.stats.setFocusPolicy(Qt.NoFocus)
        self.stats.setSelectionMode(QTableWidget.NoSelection)
        self.stats.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.stats.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.stats.setFixedHeight(hh.sizeHint().height() + 28 * len(self.STAT_ROWS) + 4)
        v.addWidget(self.stats)
        note = QLabel("Minimum, maximum et moyenne portent sur toutes les mesures reçues (~100/s) "
                      "depuis la dernière remise à zéro. « Actuel » suit le lissage choisi dans "
                      "Affichage › Lissage des valeurs.")
        note.setObjectName("hint")
        note.setWordWrap(True)
        v.addWidget(note)
        v.addStretch(1)
        self.stats_page = page
        self._stats_cur = None
        return page

    def _restyle_stats(self):
        for sw, ck in self._stat_swatches:
            sw.setStyleSheet(f"background:{T[ck]};border:none;")

    def _refresh_stats(self, cur=None):
        if cur is not None:
            self._stats_cur = cur
        if not self.st_n:
            for row in self._stat_items:
                for it in row:
                    it.setText("—")
            self.lbl_stats_info.setText("Aucune mesure depuis la remise à zéro")
            return
        avg = self.st_sum / self.st_n
        cur = self._stats_cur
        for r, (_, unit, _, dec) in enumerate(self.STAT_ROWS):
            vals = (self.st_min[r], self.st_max[r], avg[r],
                    cur[r] if cur is not None else float("nan"), self.st_max[r] - self.st_min[r])
            for c, val in enumerate(vals):
                self._stat_items[r][c].setText(fmt_num(val, dec) if math.isfinite(val) else "—")
        rate = self.acq.rate if self.acq and self.acq.rate > 0 else 100.0
        self.lbl_stats_info.setText(f"{self.st_n:,} mesures".replace(",", " ")
                                    + f" · environ {fmt_dur(self.st_n / rate)} d'acquisition")

    def _stats_copy(self):
        lines = ["\t".join(["Grandeur"] + self.STAT_COLS)]
        for r, (name, unit, _, _) in enumerate(self.STAT_ROWS):
            lines.append("\t".join([f"{name} ({unit})"] + [it.text() for it in self._stat_items[r]]))
        QApplication.clipboard().setText("\n".join(lines))
        self.logmsg("Statistiques copiées dans le presse-papiers")

    # ---------------------------------------------------------------- acquisition
    def start_acq(self, demo):
        if self.acq:
            self.acq.stop()
            self.acq.wait(3000)
        self.connected = False
        self.device_name = ""
        self.acq = Acquisition(demo=demo, no_usb=self.no_usb)
        self.acq.samples.connect(self.on_samples)
        self.acq.status.connect(self.on_status)
        self.acq.info.connect(self.logmsg)
        self.acq.rec_progress.connect(self.on_rec_progress)
        self.acq.rec_done.connect(self.on_rec_done)
        self.acq.rec_failed.connect(self.on_rec_failed)
        self.acq.trig_result.connect(self.on_trig_result)
        self.acq.start()
        self._update_statusbar()

    def toggle_demo(self, on):
        self.clear_graph()
        self.reset_counters(log=False)
        self.start_acq(demo=on)

    def on_status(self, text, ok):
        self.connected = ok
        self._status_text = "" if ok else text
        if ok and text.startswith("Connecté : "):
            self.device_name = text.split(" : ", 1)[1]
        elif not ok:
            self.device_name = ""
        if hasattr(self, "act_dev_info"):
            demo = bool(self.acq and self.acq.demo)
            self.act_dev_info.setText("Démo (données simulées)" if demo else
                                      f"{self.device_name} — connecté" if ok else "Aucun appareil")
        self._update_statusbar()
        if not ok:
            self.logmsg(text)
            if hasattr(self, "plan_timer") and (self.plan_timer.isActive() or self.plan_remaining_ms is not None):
                self.plan_stop("Plan interrompu (appareil déconnecté)")
            if hasattr(self, "trig_timer") and self.trig_target:
                self._trigger_finished(False, "Interrompu : appareil déconnecté")

    # ---------------------------------------------------------------- journal
    LOG_FILTERS = [("Tout", None), ("Alarmes et erreurs", {"alarm", "error", "warn"}),
                   ("Alarmes seulement", {"alarm"})]

    def _build_journal_tab(self):
        page = QWidget()
        self.journal_page = page
        v = QVBoxLayout(page)
        v.setContentsMargins(12, 8, 12, 8)
        v.setSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(2)
        row.addWidget(QLabel("Afficher"))
        row.addSpacing(6)
        self.cb_log_filter = QComboBox()
        for name, _ in self.LOG_FILTERS:
            self.cb_log_filter.addItem(name)
        self.cb_log_filter.currentIndexChanged.connect(self._log_rebuild)
        row.addWidget(self.cb_log_filter)
        row.addSpacing(12)
        self.lbl_log_count = QLabel("")
        self.lbl_log_count.setObjectName("status")
        row.addWidget(self.lbl_log_count, 1)
        row.addWidget(self._tool("copy_20_regular", "Copier le journal affiché", self._log_copy,
                                 "Copier"))
        row.addWidget(self._tool("save_20_regular", "Enregistrer tout le journal dans un fichier texte",
                                 self._log_export, "Exporter…"))
        row.addWidget(self._tool("delete_20_regular", "Vider le journal", self._log_clear, "Effacer"))
        v.addLayout(row)
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setObjectName("logView")
        self.log.setFont(mono_font(9))
        self.log.setMaximumBlockCount(5000)
        self.log.setPlaceholderText("Les événements (connexion, alarmes, déclenchements, "
                                    "enregistrements…) apparaîtront ici.")
        v.addWidget(self.log, 1)
        if not hasattr(self, "_log_entries"):
            self._log_entries = deque(maxlen=5000)
            self._log_alarms = 0
        self._log_update_count()
        return page

    def logmsg(self, text):
        if not hasattr(self, "_log_entries"):
            self._log_entries = deque(maxlen=5000)
            self._log_alarms = 0
        now = datetime.now()
        line = (f"{now:%H:%M:%S}.{now.microsecond // 1000:03d}", str(text))
        # compteur d'alarmes tenu a jour sans reparcourir tout le journal
        if len(self._log_entries) == self._log_entries.maxlen \
                and log_level(self._log_entries[0][1])[0] == "alarm":
            self._log_alarms -= 1
        if log_level(line[1])[0] == "alarm":
            self._log_alarms += 1
        self._log_entries.append(line)
        if hasattr(self, "log") and self._log_visible(line[1]):
            self._log_append(*line)
        if hasattr(self, "lbl_log_count"):
            self._log_update_count()

    def _log_visible(self, text):
        allowed = self.LOG_FILTERS[self.cb_log_filter.currentIndex()][1]
        return allowed is None or log_level(text)[0] in allowed

    def _log_append(self, ts, text):
        _, color, bold = log_level(text)
        weight = "font-weight:600;" if bold else ""
        self.log.appendHtml(f'<span style="color:{T["text_2"]};">{ts}</span>&nbsp;&nbsp;'
                            f'<span style="color:{color};{weight}">{_html.escape(text)}</span>')

    def _log_rebuild(self):
        if not hasattr(self, "log"):
            return
        self.log.clear()
        for ts, text in self._log_entries:
            if self._log_visible(text):
                self._log_append(ts, text)
        self._log_update_count()

    def _log_update_count(self):
        n = len(self._log_entries)
        al = self._log_alarms
        self.lbl_log_count.setText(f"{n} événement{'s' if n > 1 else ''}"
                                   + (f" · {al} alarme{'s' if al > 1 else ''}" if al else ""))

    def _log_text(self):
        return "\n".join(f"{ts}  {t}" for ts, t in self._log_entries)

    def _log_copy(self):
        QApplication.clipboard().setText(self.log.toPlainText())
        self.flash("Journal copié dans le presse-papiers")

    def _log_export(self):
        path, _ = QFileDialog.getSaveFileName(self, "Exporter le journal", os.path.join(
            os.path.expanduser("~"), "Documents", f"FNB58_journal_{datetime.now():%Y-%m-%d_%H-%M-%S}.txt"),
            "Texte (*.txt)")
        if path:
            with open(path, "w", encoding="utf-8-sig") as f:
                f.write(f"{APP_NAME} {VERSION} — journal du {datetime.now():%Y-%m-%d}\n"
                        + self._log_text() + "\n")
            self.logmsg(f"Journal exporté : {path}")

    def _log_clear(self):
        self._log_entries.clear()
        self._log_alarms = 0
        self.log.clear()
        self._log_update_count()

    # ---------------------------------------------------------------- aide / premier lancement
    def _install_polish(self):
        """Icone de fenetre et indication « aucun appareil » (barre d'etat : Essayer la demo)."""
        self.setWindowIcon(app_icon())
        self._status_text = ""
        self._hint_tip = ("<b>Aucun FNB58 détecté.</b><br>Reliez le port USB marqué <b>PC</b> du "
                          "testeur à l'ordinateur avec un câble de données. La connexion est "
                          "automatique, sans pilote (FNB58, FNB48S, FNB48, C1).<br><br>Pour découvrir "
                          "le logiciel sans appareil, essayez le mode <b>Démo</b>. Aide : <b>F1</b>.")
        self._hint_timer = QTimer(self, interval=400, timeout=self._hint_refresh)
        self._hint_timer.start()
        self._on_tab_changed()

    def _hint_refresh(self):
        absent = not self.connected and not self.act_demo.isChecked()
        if self.btn_try_demo.isHidden() == absent:
            self.btn_try_demo.setVisible(absent)
        tip = self._hint_tip if absent and not self.no_usb else ""
        if self.lbl_status.toolTip() != tip:
            self.lbl_status.setToolTip(tip)

    def _hint_demo(self):
        self.act_demo.setChecked(True)
        self.toggle_demo(True)
        self._hint_refresh()

    def _shortcut_rows(self):
        rows = []
        for a in self.findChildren(QAction):
            ks = a.shortcut()
            if ks.isEmpty():
                continue
            name = a.text().replace("&", "").rstrip("…").strip()
            keys = (ks.toString(QKeySequence.NativeText).replace("Space", "Espace")
                    .replace("Shift", "Maj").replace("Backspace", "Retour arrière"))
            if (keys, name) not in rows:
                rows.append((keys, name))
        rows.append(("Espace", "Figer / reprendre (graphique sélectionné)"))
        rows.sort(key=lambda r: (r[0] != "F1", len(r[0]) > 6, r[0]))
        return rows

    def show_about(self):
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Aide — {APP_NAME}")
        dlg.setWindowIcon(app_icon())
        v = QVBoxLayout(dlg)
        v.setContentsMargins(16, 16, 16, 12)
        v.setSpacing(12)
        head = QHBoxLayout()
        head.setSpacing(12)
        ico = QLabel()
        ico.setPixmap(app_icon().pixmap(48, 48))
        head.addWidget(ico, 0, Qt.AlignTop)
        tl = QVBoxLayout()
        tl.setSpacing(0)
        title = QLabel(APP_NAME)
        title.setFont(ui_font(15, semibold=True))
        sub = QLabel(f"Version {VERSION} · logiciel PC pour testeurs USB FNIRSI FNB58, FNB48S, "
                     "FNB48 et C1")
        sub.setObjectName("muted")
        tl.addWidget(title)
        tl.addWidget(sub)
        head.addLayout(tl, 1)
        v.addLayout(head)
        keys = "".join(f"<tr><td style='padding:2px 16px 2px 0;'>{_html.escape(k)}</td>"
                       f"<td>{_html.escape(n)}</td></tr>" for k, n in self._shortcut_rows())
        mute = T["text_2"]
        body = QTextBrowser()
        body.setObjectName("aboutText")
        body.setOpenExternalLinks(False)
        body.setHtml(f"""
<h4>Fonctions</h4>
<ul>
<li>Mesure en direct par USB (HID, sans pilote) : tension, courant, puissance, résistance, D+/D−,
température, environ 100 mesures par seconde, reconnexion automatique.</li>
<li>Graphiques temps réel (10 s à toute la session), curseur, axe Y automatique, figer l'affichage.</li>
<li>Statistiques min / max / moyenne, compteurs mAh et Wh, session de charge avec fin auto.</li>
<li>Alarmes tension / courant / puissance / température (mesure en rouge, barre d'état, son, Journal).</li>
<li>Enregistrement CSV en continu, export CSV, capture PNG, format Excel FR.</li>
<li>Déclenchement USB-PD choisi dans le menu du FNB58 : niveau détecté et confirmé ici (PD fixe
5 à 48 V, PPS / AVS). Depuis le PC, à titre expérimental : QC 2.0, QC 3.0, Huawei FCP / SCP,
Samsung AFC, avec plan d'étapes.</li>
<li>Import de l'enregistrement hors-ligne de l'appareil.</li>
<li>Estimation du mode de charge d'après VBUS et D+/D− (indicative).</li>
</ul>
<h4>Raccourcis clavier</h4>
<table>{keys}</table>
<h4>Limites connues</h4>
<p>Le <b>déclenchement USB-PD</b> (PD, PPS) et la <b>lecture des messages PD</b> ne sont pas
accessibles par la liaison USB de cet appareil : choisissez la tension dans le menu PD du FNB58,
sur son écran ; l'onglet Déclenchement (mode USB-PD) détecte et confirme alors le niveau d'après VBUS.
Un chargeur USB-C ne fournit aucune tension tant que rien ne la demande.</p>
<p>Le <b>déclenchement depuis le PC</b> (QC / FCP / SCP / AFC) est <b>expérimental</b> : il
nécessite un chargeur compatible (souvent un port USB-A) et peut figer le FNB58 (constaté en
firmware V1.15 et V1.18), notamment si le chargeur ne prend pas en charge le protocole demandé.
Vérifiez d'abord avec l'analyse de protocoles du FNB58. Pour relancer un appareil figé, coupez
toute son alimentation 10 s. L'envoi doit être autorisé à chaque session.</p>
<p>Le « protocole détecté » affiché dans le panneau Mesures est une estimation d'après VBUS et
D+/D−, pas une lecture du protocole.</p>
<h4>Pour commencer</h4>
<p>Reliez le port USB marqué <b>PC</b> du testeur à l'ordinateur (câble de données). Sans appareil,
le mode <b>Démo</b> (menu Appareil) génère des mesures simulées.</p>
<p style='color:{mute}'>Icônes : Fluent UI System Icons, © Microsoft Corporation, licence MIT.</p>
""")
        v.addWidget(body, 1)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.button(QDialogButtonBox.Close).setText("Fermer")
        bb.rejected.connect(dlg.reject)
        v.addWidget(bb)
        avail = self.screen().availableGeometry() if self.screen() else None
        h = min(600, int(avail.height() * 0.88)) if avail else 600
        dlg.resize(640, h)
        dlg.exec()

    # ---------------------------------------------------------------- traitement
    def reset_counters(self, log=True):
        self.mah = 0.0
        self.mwh = 0.0
        self.acc_time = 0.0
        self.st_min = np.full(6, np.inf)
        self.st_max = np.full(6, -np.inf)
        self.st_sum = np.zeros(6)
        self.st_n = 0
        self.low_since = None
        if log:
            self.logmsg("Compteurs remis à zéro")

    def clear_graph(self):
        self.raw.clear()
        self.hist = []
        self._sec_acc = []
        self._sec_start = None
        if self.acq:
            self.acq.t_index = 0
        self.update_plots(force=True)

    def on_samples(self, a):
        if not len(a):
            return
        self.raw.extend(a)
        self.t_last = a[-1, C_T]
        for row in a:
            self.recent.append(row)
        # historique 1 s
        for row in a:
            sec = int(row[C_T])
            if self._sec_start is None:
                self._sec_start = sec
            if sec != self._sec_start and self._sec_acc:
                m = np.mean(self._sec_acc, axis=0)
                m[C_T] = self._sec_start + 0.5
                self.hist.append(m)
                self._sec_acc = []
                self._sec_start = sec
            self._sec_acc.append(row)

        dt = 1.0 / (self.acq.rate if self.acq else 100.0)
        thr = self.sp_thr.value() / 1000.0
        cur = a[:, C_I]
        if self.chk_count_only_load.isChecked():
            mask = cur > thr
        else:
            mask = np.ones(len(a), bool)
        if mask.any():
            self.mah += float(np.sum(cur[mask])) * dt / 3.6
            self.mwh += float(np.sum(a[mask, C_P])) * dt / 3.6
            self.acc_time += mask.sum() * dt
            if not self.session_active and self.chk_count_only_load.isChecked():
                self.session_active = True
                self.logmsg("Session de charge démarrée (courant > seuil)")
        vals = a[:, [C_V, C_I, C_P, C_DP, C_DN, C_TEMP]]
        self.st_min = np.minimum(self.st_min, vals.min(axis=0))
        self.st_max = np.maximum(self.st_max, vals.max(axis=0))
        self.st_sum += vals.sum(axis=0)
        self.st_n += len(vals)

        # fin de charge
        if self.chk_autostop.isChecked():
            last_i = float(np.mean(cur[-10:]))
            if last_i < thr:
                if self.low_since is None:
                    self.low_since = self.t_last
                elif self.session_active and self.t_last - self.low_since >= self.sp_stop_s.value():
                    self.end_session()
            else:
                self.low_since = None
                if not self.session_active and not self.chk_count_only_load.isChecked():
                    self.session_active = True
                    self.logmsg("Session de charge démarrée")

        self.check_alarms(a[-1])
        self.record(a)

    def end_session(self):
        self.session_active = False
        msg = (f"Fin de charge détectée : {fmt_num(self.mah, 1)} mAh, "
               f"{fmt_num(self.mwh / 1000, 3)} Wh en {fmt_dur(self.acc_time)}")
        self.logmsg(msg)
        if self.chk_beep.isChecked():
            QApplication.beep()
        if self.chk_stop_rec.isChecked() and self.rec_file:
            self.act_rec.setChecked(False)
            self.toggle_record(False)
        self.flash(msg, 15000)
        box = QMessageBox(QMessageBox.Information, "Fin de charge", msg, parent=self)
        box.setModal(False)
        box.show()

    def check_alarms(self, row):
        v, i, p, t = row[C_V], row[C_I], row[C_P], row[C_TEMP]
        u = "\u202f"
        cond = {
            "vmax": (v > self.alarms["vmax"][1].value(), self.c_v, "max",
                     f"Surtension {fmt_num(v, 2)}{u}V"),
            "vmin": (0.5 < v < self.alarms["vmin"][1].value(), self.c_v, "min",
                     f"Sous-tension {fmt_num(v, 2)}{u}V"),
            "imax": (i > self.alarms["imax"][1].value(), self.c_i, "max",
                     f"Surintensité {fmt_num(i, 3)}{u}A"),
            "pmax": (p > self.alarms["pmax"][1].value(), self.c_p, "max",
                     f"Surpuissance {fmt_num(p, 1)}{u}W"),
            "tmax": (t > self.alarms["tmax"][1].value(), self.c_t, "max",
                     f"Surchauffe {fmt_num(t, 1)}{u}°C"),
        }
        cards_on = {}
        for key, (hit, card, which, text) in cond.items():
            hit = hit and self.alarms[key][0].isChecked()
            if hit:
                cards_on[card] = which
                self.alarm_text[key] = text
                if key not in self.alarm_active:
                    self.alarm_active.add(key)
                    self.logmsg("ALARME : " + text)
            else:
                self.alarm_active.discard(key)
        for card in (self.c_v, self.c_i, self.c_p, self.c_t):
            card.alarm(card in cards_on, cards_on.get(card, "max"))
        if cards_on and self.chk_beep.isChecked() and time.monotonic() - self.alarm_last_beep > 1.5:
            self.alarm_last_beep = time.monotonic()
            QApplication.beep()

    # ---------------------------------------------------------------- enregistrement
    def _csv_fmt(self, x, dec):
        s = f"{x:.{dec}f}"
        return s.replace(".", ",") if self.chk_excel_fr.isChecked() else s

    def toggle_record(self, on):
        if on:
            default = os.path.join(os.path.expanduser("~"), "Documents",
                                   f"FNB58_{datetime.now():%Y-%m-%d_%H-%M-%S}.csv")
            path, _ = QFileDialog.getSaveFileName(self, "Enregistrer sous", default, "CSV (*.csv)")
            if not path:
                self.act_rec.setChecked(False)
                return
            self.rec_file = open(path, "w", newline="", encoding="utf-8-sig")
            delim = ";" if self.chk_excel_fr.isChecked() else ","
            self.rec_writer = csv.writer(self.rec_file, delimiter=delim)
            self.rec_writer.writerow(["Horodatage", "Temps (s)", "Tension (V)", "Courant (A)",
                                      "Puissance (W)", "D+ (V)", "D- (V)", "Température (°C)",
                                      "Capacité (mAh)", "Énergie (mWh)"])
            self.rec_acc = []
            self.rec_count = 0
            self.rec_t0 = None
            self.rec_path = path
            self.rec_last_flush = time.monotonic()
            self.cb_rec_rate.setEnabled(False)
            self.chk_excel_fr.setEnabled(False)
            self._sync_toolbar()
            self.logmsg(f"Enregistrement démarré : {path}")
        else:
            if self.rec_file:
                self._flush_rec(force=True)
                self.rec_file.close()
                self.logmsg(f"Enregistrement terminé : {self.rec_count} lignes dans {self.rec_path}")
                self.lbl_rec.setText(f"Dernier fichier : {self.rec_path} ({self.rec_count} lignes)")
            self.rec_file = None
            self.rec_writer = None
            self.cb_rec_rate.setEnabled(True)
            self.chk_excel_fr.setEnabled(True)
            self._sync_toolbar()

    def _write_row(self, row):
        if self.rec_t0 is None:
            self.rec_t0 = row[C_T]
            self.rec_wall0 = time.time() - 0.0
        ts = datetime.fromtimestamp(self.rec_wall0 + (row[C_T] - self.rec_t0))
        f = self._csv_fmt
        self.rec_writer.writerow([ts.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3], f(row[C_T] - self.rec_t0, 2),
                                  f(row[C_V], 5), f(row[C_I], 5), f(row[C_P], 4), f(row[C_DP], 3),
                                  f(row[C_DN], 3), f(row[C_TEMP], 1), f(self.mah, 3), f(self.mwh, 3)])
        self.rec_count += 1

    def record(self, a):
        if not self.rec_writer:
            return
        mode = self.cb_rec_rate.currentIndex()
        if mode == 0:
            for row in a:
                self._write_row(row)
        else:
            period = {1: 0.1, 2: 1.0, 3: 10.0}[mode]
            for row in a:
                if self.rec_acc and int(row[C_T] / period) != int(self.rec_acc[0][C_T] / period):
                    m = np.mean(self.rec_acc, axis=0)
                    m[C_T] = self.rec_acc[0][C_T]
                    self._write_row(m)
                    self.rec_acc = []
                self.rec_acc.append(row)
        self._flush_rec()

    def _flush_rec(self, force=False):
        if self.rec_file and (force or time.monotonic() - self.rec_last_flush > 2):
            self.rec_file.flush()
            self.rec_last_flush = time.monotonic()
            self.lbl_rec.setText(f"En cours : {os.path.basename(self.rec_path)} — {self.rec_count} lignes")

    # ---------------------------------------------------------------- export
    def export_csv(self):
        if not self.hist and self.raw.n == 0:
            QMessageBox.information(self, "Exporter", "Aucune donnée à exporter.")
            return
        default = os.path.join(os.path.expanduser("~"), "Documents",
                               f"FNB58_export_{datetime.now():%Y-%m-%d_%H-%M-%S}.csv")
        path, filt = QFileDialog.getSaveFileName(
            self, "Exporter les données", default,
            "Moyennes 1 s, toute la session (*.csv);;Mesures brutes, 20 dernières min (*.csv)")
        if not path:
            return
        data = np.array(self.hist) if "Moyennes" in filt else self.raw.last()
        if not len(data):
            data = self.raw.last()
        delim = ";" if self.chk_excel_fr.isChecked() else ","
        f = self._csv_fmt
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh, delimiter=delim)
            w.writerow(["Temps (s)", "Tension (V)", "Courant (A)", "Puissance (W)", "D+ (V)",
                        "D- (V)", "Température (°C)"])
            for r in data:
                w.writerow([f(r[C_T], 2), f(r[C_V], 5), f(r[C_I], 5), f(r[C_P], 4),
                            f(r[C_DP], 3), f(r[C_DN], 3), f(r[C_TEMP], 1)])
        self.logmsg(f"Export : {len(data)} lignes dans {path}")
        self.flash(f"Export terminé : {os.path.basename(path)} ({len(data)} lignes)")

    def export_png(self):
        default = os.path.join(os.path.expanduser("~"), "Pictures",
                               f"FNB58_{datetime.now():%Y-%m-%d_%H-%M-%S}.png")
        path, _ = QFileDialog.getSaveFileName(self, "Capture", default, "PNG (*.png)")
        if path:
            self.grab().save(path)
            self.logmsg(f"Capture enregistrée : {path}")
            self.flash(f"Capture enregistrée : {os.path.basename(path)}")

    # ---------------------------------------------------------------- affichage
    def toggle_pause(self, on):
        self.paused = on
        self._sync_toolbar()

    def update_plots(self, force=False):
        if (self.paused and not force) or not self.plots:
            return
        win = self.WINDOWS[self.cb_window.currentIndex()][1]
        if win is not None and win <= 1200:
            data = self.raw.last(int(win * (self.acq.rate if self.acq else 100) * 1.02) + 10)
        else:
            data = np.array(self.hist) if self.hist else self.raw.last()
            if win is not None and len(data):
                data = data[data[:, C_T] >= data[-1, C_T] - win]
        if self.paused:
            data = np.array(data)          # fige : ne pas garder une vue sur le tampon circulaire
        self._plot_data = data if len(data) else np.zeros((0, NCOL))
        for key, (curve, col) in self.curves.items():
            if len(data):
                curve.setData(data[:, C_T], data[:, col])
            else:
                curve.setData([], [])
        if len(data):
            t1 = data[-1, C_T]
            first = next(iter(self.plots.values()))
            if win:
                t0 = max(0.0, t1 - win)
                first.setXRange(t0, t0 + win, padding=0.0)
            else:
                first.setXRange(data[0, C_T], max(t1, data[0, C_T] + 1), padding=0.01)
        self._refresh_view()
        if self._cursor_pos is not None:          # la souris reste immobile, les donnees defilent
            self._mouse_moved(self._cursor_pos)

    def _hide_cursor(self, keep_pos=False):
        if not keep_pos:
            self._cursor_pos = None
        for vl in self.vlines:
            vl.setVisible(False)
        for ov in self._overlays.values():
            ov["cursor"].setVisible(False)
            for d, _ in ov["dots"]:
                d.setVisible(False)

    def _mouse_moved(self, pos):
        """Curseur : ligne verticale, point sur chaque courbe et etiquette flottante."""
        target = next((p for p in self.plots.values() if p.vb.sceneBoundingRect().contains(pos)),
                      None)
        if target is None:
            self._hide_cursor()
            return
        self._cursor_pos = pos
        data = self._plot_data
        (x0, x1), _ = target.vb.viewRange()
        x = target.vb.mapSceneToView(pos).x()
        if not len(data):
            self._hide_cursor(keep_pos=True)
            return
        t = data[:, C_T]
        margin = 0.02 * (x1 - x0)
        if x < t[0] - margin or x > t[-1] + margin:
            self._hide_cursor(keep_pos=True)
            return
        k = int(np.clip(np.searchsorted(t, x), 1, len(t) - 1)) if len(t) > 1 else 0
        if len(t) > 1 and abs(t[k - 1] - x) < abs(t[k] - x):
            k -= 1
        r = data[k]
        tx = float(r[C_T])
        flip_x = (tx - x0) > 0.6 * (x1 - x0)       # pres du bord droit : etiquette a gauche
        for i, (key, p) in enumerate(self.plots.items()):
            self.vlines[i].setPos(tx)
            self.vlines[i].setVisible(True)
            ov = self._overlays[key]
            title, unit, dec, span, curves = ov["spec"]
            parts = []
            ys = []
            for (d, col), (ck, _c, name) in zip(ov["dots"], curves):
                y = float(r[col])
                ys.append(y)
                d.setData([tx], [y])
                d.setVisible(True)
                prefix = f"<span style='color:{T['text_2']}'>{name}</span>&nbsp;" if len(curves) > 1 else ""
                parts.append(f"{self._swatch(T[ck])}&nbsp;{prefix}"
                             f"<span style='color:{T['text']};font-weight:600'>"
                             f"{fmt_num(y, dec).replace('-', '−')}</span>"
                             f"<span style='color:{T['text_2']}'>&nbsp;{unit}</span>")
            if i == 0:
                parts.insert(0, f"<span style='color:{T['text_2']}'>t&nbsp;{fmt_t(tx)}</span>")
            cur = ov["cursor"]
            cur.setHtml(self._html_box("<br>".join(parts)))
            pt = p.vb.mapFromView(pg.Point(tx, max(ys)))      # pixels dans la ViewBox
            below = pt.y() < 0.45 * p.vb.height()               # point haut : etiquette dessous
            cur.setAnchor((1.0 if flip_x else 0.0, 0.0 if below else 1.0))
            cur.setPos(pt.x() + (-9 if flip_x else 9), pt.y() + (6 if below else -6))
            cur.setVisible(True)

    def update_values(self):
        self._update_statusbar()
        # donnees perimees : appareil deconnecte, ou plus aucun echantillon depuis 1,5 s
        now = time.monotonic()
        if self.t_last != getattr(self, "_seen_t_last", None):
            self._seen_t_last = self.t_last
            self._seen_t_mono = now
        stale = (not self.connected or not self.recent
                 or now - getattr(self, "_seen_t_mono", 0.0) > 1.5)
        cards = (self.c_v, self.c_i, self.c_p, self.c_r, self.c_dp, self.c_dn, self.c_t)
        if stale:
            for c in cards:
                c.set_stale()
            self.lbl_level.setText("—")
            self.lbl_proto.setText("—")
            self.lbl_ripple.setText("—")
            self._style_counters(True)
        else:
            self._style_counters(False)
        if not self.recent:
            return
        n = {0: 1, 1: 25, 2: 100, 3: 300}[self.cb_smooth.currentIndex()]
        rec = np.array(list(self.recent)[-n:])
        m = rec.mean(axis=0)
        v, i, p = m[C_V], m[C_I], m[C_P]
        if not stale:
            self.c_v.set(v)
            self.c_i.set(i)
            self.c_p.set(p)
            self.c_r.set(v / i if i > 0.005 else float("inf"),
                         self.c_r.toolTip() if i > 0.005 else "Circuit ouvert (courant < 5 mA)")
            self.c_dp.set(m[C_DP])
            self.c_dn.set(m[C_DN])
            self.c_t.set(m[C_TEMP])
            last1s = np.array(list(self.recent)[-100:])
            rip = (last1s[:, C_V].max() - last1s[:, C_V].min()) * 1000
            self.lbl_ripple.setText(f"{fmt_num(rip, 0)}\u202fmV c-c")
            level, proto = guess_charge_mode(v, i, m[C_DP], m[C_DN])
            self.lbl_level.setText(level)
            self.lbl_proto.setText(proto)

        self.lbl_mah.setText(f"{fmt_num(self.mah, 2)}\u202fmAh")
        self.lbl_wh.setText(f"{fmt_num(self.mwh / 1000, 4)}\u202fWh" if self.mwh >= 1000
                            else f"{fmt_num(self.mwh, 2)}\u202fmWh")
        self.lbl_dur.setText(fmt_dur(self.acc_time))
        if self.chk_autostop.isChecked() or self.chk_count_only_load.isChecked():
            self.lbl_sess.setText("en charge" if self.session_active else "en attente")
        else:
            self.lbl_sess.setText("comptage continu")

        self._stats_cur = [v, i, p, m[C_DP], m[C_DN], m[C_TEMP]]
        if self.tabs.currentWidget() is self.stats_page:
            self._refresh_stats()

    # ---------------------------------------------------------------- reglages
    def _settings_widgets(self):
        w = {"thr": self.sp_thr, "stop_s": self.sp_stop_s, "only_load": self.chk_count_only_load,
             "autostop": self.chk_autostop, "stop_rec": self.chk_stop_rec, "beep": self.chk_beep,
             "rec_rate": self.cb_rec_rate, "excel_fr": self.chk_excel_fr, "smooth": self.cb_smooth,
             "window": self.cb_window, "auto_y": self.act_auto_y, "panel": self.act_panel,
             "trig_mode": self.cb_trig_mode, "upd_auto": self.chk_upd_auto}     # chk_trig_pc : jamais memorise (a reconfirmer)
        for k, (chk, sp) in self.alarms.items():
            w[f"al_{k}_on"] = chk
            w[f"al_{k}_val"] = sp
        for k, c in self.plot_chk.items():
            w[f"plot_{k}"] = c
        return w

    def _load_settings(self):
        s = self.settings
        for key, wid in self._settings_widgets().items():
            val = s.value(key)
            if val is None:
                continue
            try:
                if isinstance(wid, (QCheckBox, QAction)):
                    wid.setChecked(str(val).lower() in ("true", "1"))
                    if wid is self.act_panel:
                        self.left_panel.setVisible(wid.isChecked())
                elif isinstance(wid, (QDoubleSpinBox,)):
                    wid.setValue(float(val))
                elif isinstance(wid, QSpinBox):
                    wid.setValue(int(val))
                elif isinstance(wid, (QComboBox, SegmentedButtons)):
                    wid.setCurrentIndex(int(val))
            except (TypeError, ValueError):
                pass
        geo = s.value("geometry")
        if geo is not None:
            self.restoreGeometry(geo)
            avail = QApplication.primaryScreen().availableGeometry()
            if self.width() > avail.width() or self.height() > avail.height():
                self.resize(min(self.width(), int(avail.width() * 0.94)),
                            min(self.height(), int(avail.height() * 0.9)))
                self.move(avail.topLeft())

    def _save_settings(self):
        s = self.settings
        for key, wid in self._settings_widgets().items():
            if isinstance(wid, (QCheckBox, QAction)):
                s.setValue(key, wid.isChecked())
            elif isinstance(wid, (QDoubleSpinBox, QSpinBox)):
                s.setValue(key, wid.value())
            elif isinstance(wid, (QComboBox, SegmentedButtons)):
                s.setValue(key, wid.currentIndex())
        s.setValue("geometry", self.saveGeometry())

    # ---------------------------------------------------------------- mises a jour
    def _build_update_box(self, grid):
        box = QGroupBox("Mises à jour")
        g = grid(box)
        self.chk_upd_auto = QCheckBox("Rechercher une nouvelle version au démarrage")
        self.chk_upd_auto.setChecked(True)
        self.chk_upd_auto.setToolTip(f"Consulte les versions publiées sur GitHub ({GITHUB_REPO})")
        self.lbl_upd = QLabel(f"Version installée : {CURRENT_VERSION}")
        self.lbl_upd.setObjectName("muted")
        self.lbl_upd.setWordWrap(True)
        self.btn_upd = QPushButton("Rechercher maintenant")
        self.btn_upd.clicked.connect(lambda: self.check_updates(manual=True))
        g.addWidget(self.chk_upd_auto, 0, 0, 1, 3)
        g.addWidget(self.btn_upd, 1, 0)
        g.addWidget(self.lbl_upd, 1, 1, 1, 2)
        return box

    def _start_update_service(self):
        self._upd_checker = None
        self._upd_dl = None
        self._upd_info = None
        self._restart_path = None
        if not cleanup_old_update():
            QTimer.singleShot(8000, cleanup_old_update)
        quiet = (os.environ.get("FNB58_NO_UPDATE", "").strip() == "1"
                 or bool(os.environ.get("FNB58_SETTINGS", "").strip()) or "--selftest" in sys.argv)
        if not quiet and self.chk_upd_auto.isChecked():
            QTimer.singleShot(4000, lambda: self.check_updates(manual=False))

    def check_updates(self, manual=False):
        if self._upd_checker is not None and self._upd_checker.isRunning():
            return
        self.lbl_upd.setText("Recherche d'une nouvelle version…")
        self.btn_upd.setEnabled(False)
        c = self._upd_checker = UpdateChecker(self)
        c.found.connect(lambda info: self._on_update_info(info, manual))
        c.failed.connect(lambda why: self._on_update_failed(why, manual))
        c.start()

    def _on_update_failed(self, why, manual):
        self.btn_upd.setEnabled(True)
        self.lbl_upd.setText(f"Version installée : {CURRENT_VERSION} · vérification impossible ({why})")
        if manual:
            QMessageBox.warning(self, "Mises à jour", f"Impossible de vérifier les mises à jour :\n{why}.")

    def _on_update_info(self, info, manual):
        self.btn_upd.setEnabled(True)
        now = datetime.now().strftime("%d/%m %H:%M")
        if not is_newer(info["version"]):
            self.lbl_upd.setText(f"Version installée : {CURRENT_VERSION} · à jour (vérifié le {now})")
            if manual:
                QMessageBox.information(self, "Mises à jour",
                                        f"{APP_NAME} {CURRENT_VERSION} est la version la plus récente.")
            return
        self._upd_info = info
        self.lbl_upd.setText(f"Version installée : {CURRENT_VERSION} · "
                             f"version {info['version']} disponible")
        self.btn_update_sb.setText(f"Mise à jour {info['version']} disponible")
        self.btn_update_sb.setVisible(True)
        self.logmsg(f"Mise à jour disponible : {APP_NAME} {info['version']} "
                    f"(installée : {CURRENT_VERSION})")
        skipped = str(self.settings.value("upd_skip", "") or "")
        if manual or skipped != info["version"]:
            self.show_update_dialog()

    def show_update_dialog(self):
        info = self._upd_info
        if info is None:
            self.check_updates(manual=True)
            return
        asset = info.get("asset")
        dlg = QDialog(self)
        dlg.setWindowTitle("Mise à jour disponible")
        dlg.setWindowIcon(app_icon())
        dlg.resize(520, 420)
        v = QVBoxLayout(dlg)
        v.setContentsMargins(16, 16, 16, 12)
        v.setSpacing(10)
        title = QLabel(f"{APP_NAME} {info['version']} est disponible")
        title.setFont(ui_font(13, semibold=True))
        sub = QLabel(f"Version installée : {CURRENT_VERSION}")
        sub.setObjectName("muted")
        v.addWidget(title)
        v.addWidget(sub)
        notes = QTextBrowser()
        notes.setOpenExternalLinks(True)
        notes.setMarkdown(info.get("notes") or "Aucune note de version.")
        v.addWidget(notes, 1)
        bar = QProgressBar()
        bar.setVisible(False)
        state = QLabel("")
        state.setWordWrap(True)
        state.setObjectName("muted")
        v.addWidget(bar)
        v.addWidget(state)
        auto = asset is not None and can_self_install()
        if auto and self.rec_file:
            state.setText("Un enregistrement est en cours : il sera arrêté et fermé proprement "
                          "avant le redémarrage.")
        elif asset is None:
            state.setText("Aucun fichier pour cet ordinateur dans cette version : "
                          "ouvrez la page GitHub.")
        elif not auto:
            state.setText("Lancé depuis les sources : le fichier sera téléchargé, "
                          "sans remplacer l'application.")
        bb = QDialogButtonBox()
        b_go = bb.addButton("Installer et redémarrer" if auto else "Télécharger",
                            QDialogButtonBox.AcceptRole)
        b_go.setObjectName("primary")
        b_go.setEnabled(asset is not None)
        b_web = bb.addButton("Voir sur GitHub", QDialogButtonBox.HelpRole)
        b_skip = bb.addButton("Ignorer cette version", QDialogButtonBox.RejectRole)
        b_later = bb.addButton("Plus tard", QDialogButtonBox.RejectRole)
        v.addWidget(bb)
        b_web.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(info["url"])))

        def skip():
            self.settings.setValue("upd_skip", info["version"])
            self.btn_update_sb.setVisible(False)
            dlg.reject()
        b_skip.clicked.connect(skip)
        b_later.clicked.connect(dlg.reject)

        def failed(why):
            bar.setVisible(False)
            state.setText(f"Échec du téléchargement : {why}")
            for b in (b_go, b_skip):
                b.setEnabled(True)
            self.logmsg(f"Mise à jour : échec du téléchargement ({why})")

        def progress(got, total):
            bar.setRange(0, max(total, 1) if total else 0)
            if total:
                bar.setValue(got)
            state.setText(f"Téléchargement… {got / 1e6:.1f} / {total / 1e6:.1f} Mo".replace(".", ","))

        def downloaded(path):
            bar.setVisible(False)
            if not auto:
                dest = os.path.join(os.path.expanduser("~"), "Downloads", os.path.basename(path))
                try:
                    import shutil
                    shutil.move(path, dest)
                    path = dest
                except OSError:
                    pass
                QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path)))
                state.setText(f"Téléchargé : {path}")
                return
            state.setText("Installation…")
            QApplication.processEvents()
            try:
                new = install_update(path, relaunch=True)
            except Exception as e:  # noqa: BLE001
                failed(f"installation impossible ({e})")
                return
            self.logmsg(f"Mise à jour {info['version']} installée, redémarrage")
            self._restart_path = new if sys.platform == "win32" else None
            dlg.accept()
            self.close()

        def go():
            b_go.setEnabled(False)
            b_skip.setEnabled(False)
            bar.setVisible(True)
            bar.setRange(0, 0)
            state.setText("Téléchargement…")
            d = self._upd_dl = UpdateDownloader(asset, self)
            d.progress.connect(progress)
            d.done.connect(downloaded)
            d.failed.connect(failed)
            d.start()
        b_go.clicked.connect(go)

        def on_close(_r):
            if self._upd_dl is not None and self._upd_dl.isRunning():
                self._upd_dl.cancel()
        dlg.finished.connect(on_close)
        dlg.exec()

    def closeEvent(self, e):
        self._save_settings()
        if self.rec_file:
            self.toggle_record(False)
        if self.acq:
            self.acq.stop()
            self.acq.wait(3000)
        e.accept()
        if getattr(self, "_restart_path", None):
            try:
                relaunch_app(self._restart_path)
            except Exception:  # noqa: BLE001
                pass


# ----------------------------------------------------------------------------- mises a jour
# Verifie la derniere release GitHub publique, telecharge le fichier de la plateforme et
# remplace l'application (exe Windows renomme puis remplace ; app Mac echangee apres fermeture).
GITHUB_REPO = "leonseg/fnb58-studio"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases"
RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
# FNB58_FAKE_VERSION=1.0 : se faire passer pour une vieille version (tests de mise a jour)
CURRENT_VERSION = os.environ.get("FNB58_FAKE_VERSION", "").strip() or VERSION


def parse_version(text):
    """« v1.10 » -> (1, 10) ; ce qui n'est pas un nombre est ignore."""
    out = []
    for part in str(text).strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        if not digits:
            break
        out.append(int(digits))
    return tuple(out)


def is_newer(remote, local=None):
    r, l = parse_version(remote), parse_version(local or CURRENT_VERSION)
    return bool(r) and r > l


def _ssl_context():
    import ssl
    if IS_MAC:                     # Python embarque sur Mac : pas toujours les certificats systeme
        try:
            import certifi
            return ssl.create_default_context(cafile=certifi.where())
        except Exception:  # noqa: BLE001
            pass
    return ssl.create_default_context()


def _http_get(url, timeout=15):
    import urllib.request
    req = urllib.request.Request(url, headers={
        "User-Agent": f"FNB58Studio/{CURRENT_VERSION}",
        "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, timeout=timeout, context=_ssl_context())


def _mac_is_arm():
    import platform
    if platform.machine() == "arm64":
        return True
    try:                            # app Intel lancee par Rosetta sur un Mac Apple Silicon
        import subprocess
        r = subprocess.run(["sysctl", "-n", "hw.optional.arm64"], capture_output=True, text=True,
                           timeout=3)
        return r.stdout.strip() == "1"
    except Exception:  # noqa: BLE001
        return False


def platform_asset(assets):
    """Fichier de la release pour cette machine (exe Windows, dmg Mac Apple Silicon / Intel)."""
    if IS_MAC:
        suffix = "-mac-apple-silicon.dmg" if _mac_is_arm() else "-mac-intel.dmg"
    elif sys.platform == "win32":
        suffix = "-windows.exe"
    else:
        return None
    for a in assets or []:
        if str(a.get("name", "")).lower().endswith(suffix):
            return a
    return None


def can_self_install():
    """Remplacement automatique seulement depuis l'app construite (pas depuis les sources)."""
    if not getattr(sys, "frozen", False):
        return False
    if sys.platform == "win32":
        return sys.executable.lower().endswith(".exe")
    if IS_MAC:
        return _mac_bundle() is not None
    return False


def _mac_bundle():
    p = os.path.realpath(sys.executable)
    while p not in ("/", "") and not p.endswith(".app"):
        p = os.path.dirname(p)
    return p if p.endswith(".app") else None


def install_update(path, relaunch=True):
    """Remplace l'application par le fichier telecharge. Windows : l'exe en cours est renomme
    en .old (permis meme s'il tourne) puis remplace ; le relancement se fait apres fermeture.
    Mac : l'app du .dmg est copiee a cote, puis un petit script l'echange apres la fermeture."""
    import shutil
    import subprocess
    if sys.platform == "win32":
        cur = sys.executable
        old = cur + ".old"
        try:
            os.remove(old)
        except FileNotFoundError:
            pass
        os.replace(cur, old)
        try:
            shutil.move(path, cur)
        except Exception:
            os.replace(old, cur)
            raise
        return cur
    if IS_MAC:
        bundle = _mac_bundle()
        if bundle is None:
            raise RuntimeError("application Mac introuvable")
        if not os.access(os.path.dirname(bundle), os.W_OK):
            raise PermissionError(f"pas le droit d'écrire dans {os.path.dirname(bundle)}")
        mnt = tempfile.mkdtemp(prefix="fnb58_dmg_")
        subprocess.run(["hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen",
                        "-mountpoint", mnt, path], check=True, capture_output=True, timeout=120)
        staged = bundle + ".new"
        try:
            apps = [n for n in os.listdir(mnt) if n.endswith(".app")]
            if not apps:
                raise RuntimeError("aucune application dans l'image disque")
            shutil.rmtree(staged, ignore_errors=True)
            subprocess.run(["ditto", os.path.join(mnt, apps[0]), staged], check=True,
                           capture_output=True, timeout=300)
        finally:
            subprocess.run(["hdiutil", "detach", mnt, "-force"], capture_output=True, timeout=60)
        subprocess.run(["xattr", "-dr", "com.apple.quarantine", staged], capture_output=True)
        # apres la fin de ce processus : ancienne app de cote, nouvelle en place (retour arriere
        # si l'echange echoue), puis relance
        script = ('while kill -0 "$3" 2>/dev/null; do sleep 0.2; done; '
                  'rm -rf "$1.old"; mv "$1" "$1.old" && '
                  '{ mv "$2" "$1" && rm -rf "$1.old" || mv "$1.old" "$1"; }; '
                  + ('open "$1"' if relaunch else "true"))
        subprocess.Popen(["/bin/sh", "-c", script, "sh", bundle, staged, str(os.getpid())],
                         start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return bundle
    raise RuntimeError("installation automatique non prise en charge sur ce système")


def relaunch_app(path):
    """Relance l'exe Windows mis a jour, independant de ce processus (PyInstaller onefile)."""
    import subprocess
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    env.pop("FNB58_FAKE_VERSION", None)
    flags = 0x00000008 | 0x00000200          # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([path], env=env, creationflags=flags, close_fds=True,
                     cwd=os.path.dirname(path))


def cleanup_old_update():
    """Supprime l'ancien exe (.old) laisse par une mise a jour Windows."""
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        try:
            os.remove(sys.executable + ".old")
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False                     # ancien processus encore en train de se fermer
    return True


class UpdateChecker(QThread):
    """Lit la derniere release GitHub (sans compte : API publique)."""
    found = Signal(dict)
    failed = Signal(str)

    def run(self):
        try:
            with _http_get(RELEASES_API) as r:
                data = json.loads(r.read().decode("utf-8"))
            self.found.emit({
                "version": str(data.get("tag_name", "")).lstrip("vV"),
                "name": data.get("name") or data.get("tag_name", ""),
                "notes": data.get("body") or "",
                "url": data.get("html_url") or RELEASES_PAGE,
                "asset": platform_asset(data.get("assets")),
            })
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", None)
            if code == 404:
                self.failed.emit("aucune version publiée sur GitHub")
            elif code == 403:
                self.failed.emit("GitHub limite les vérifications ; réessayez dans une heure")
            else:
                self.failed.emit(f"GitHub injoignable ({getattr(e, 'reason', None) or e})")


class UpdateDownloader(QThread):
    """Telecharge le fichier de la release, controle la taille et l'empreinte SHA-256."""
    progress = Signal(int, int)
    done = Signal(str)
    failed = Signal(str)

    def __init__(self, asset, parent=None):
        super().__init__(parent)
        self.asset = asset
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        import hashlib
        name = self.asset["name"]
        dest_dir = tempfile.mkdtemp(prefix="fnb58_update_")
        dest = os.path.join(dest_dir, name)
        total = int(self.asset.get("size") or 0)
        h = hashlib.sha256()
        got = 0
        try:
            with _http_get(self.asset["browser_download_url"], timeout=30) as r, \
                    open(dest, "wb") as f:
                total = int(r.headers.get("Content-Length") or total)
                while True:
                    if self._cancel:
                        raise RuntimeError("annulé")
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    got += len(chunk)
                    self.progress.emit(got, total)
            if total and got != total:
                raise RuntimeError(f"fichier incomplet ({got} / {total} octets)")
            digest = str(self.asset.get("digest") or "")
            if digest.startswith("sha256:") and digest[7:].lower() != h.hexdigest():
                raise RuntimeError("empreinte SHA-256 différente de celle de GitHub")
            self.done.emit(dest)
        except Exception as e:  # noqa: BLE001
            try:
                os.remove(dest)
            except OSError:
                pass
            self.failed.emit(str(e))



def _install_fr_translation(app):
    """Boutons standard (Oui / Non, Annuler…), menus contextuels et dialogues Qt en francais."""
    from PySide6.QtCore import QTranslator, QLibraryInfo
    if getattr(app, "_fr_translator", None) is not None:
        return
    dirs = [QLibraryInfo.path(QLibraryInfo.TranslationsPath)]
    if hasattr(sys, "_MEIPASS"):
        dirs.append(os.path.join(sys._MEIPASS, "PySide6", "translations"))
    for d in dirs:
        tr = QTranslator(app)
        if tr.load("qtbase_fr", d):
            app.installTranslator(tr)
            app._fr_translator = tr
            return


def setup_app(argv=None):
    """Cree (ou reprend) la QApplication : style Fusion, police d'interface, icone.
    Le theme (palette + QSS) est applique par Main selon le reglage Systeme / Clair / Sombre."""
    if sys.platform == "win32":       # icone propre dans la barre des taches (et pas celle de Python)
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("leonseg.FNB58Studio")
        except Exception:  # noqa: BLE001
            pass
    app = QApplication.instance() or QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName(APP_NAME)
    app.setWindowIcon(app_icon())
    _system_accent()                  # accent Windows lu avant toute palette maison
    app.setStyle("Fusion")
    _install_fr_translation(app)
    app.setFont(ui_font(9))
    pg.setConfigOptions(antialias=False)
    return app


def main():
    global NO_USB
    if "--no-usb" in sys.argv:
        NO_USB = True
    if "--install-update" in sys.argv:     # test de l'installation (CI) : remplace et quitte
        dest = install_update(sys.argv[sys.argv.index("--install-update") + 1], relaunch=False)
        print(f"installe : {dest}")
        sys.exit(0)
    app = setup_app()
    w = Main(demo="--demo" in sys.argv, no_usb=NO_USB)
    w.show()
    if "--selftest" in sys.argv:
        QTimer.singleShot(int(sys.argv[sys.argv.index("--selftest") + 1]) * 1000, lambda: _selftest(w))
    sys.exit(app.exec())


def _selftest(w):
    out = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "selftest.txt")
    with open(out, "w", encoding="utf-8") as f:
        f.write(f"status={w.lbl_status.text()}\nsamples={w.raw.n}\nrate={w.acq.rate:.1f}\n"
                f"crc={w.acq.crc_errors}\nV={w.c_v.v.text()}\nI={w.c_i.v.text()}\n"
                f"T={w.c_t.v.text()}\nDP={w.c_dp.v.text()}\nmode={w.lbl_level.text()} | {w.lbl_proto.text()}\n"
                f"mah={w.lbl_mah.text()}\n")
    w.grab().save(out.replace(".txt", ".png"))
    w.close()


if __name__ == "__main__":
    main()
