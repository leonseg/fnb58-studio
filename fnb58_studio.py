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
from PySide6.QtGui import QFont, QColor, QAction, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
    QGridLayout, QGroupBox, QCheckBox, QDoubleSpinBox, QSpinBox, QComboBox, QTabWidget,
    QTableWidget, QTableWidgetItem, QPlainTextEdit, QFileDialog, QMessageBox, QFrame,
    QSplitter, QScrollArea, QHeaderView, QToolBar, QSizePolicy, QProgressBar,
)
import pyqtgraph as pg

APP_NAME = "FNB58 Studio"
VERSION = "1.1"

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

COLORS = {
    "V": "#4FC3F7", "I": "#FFB74D", "P": "#E57373", "DP": "#81C784",
    "DN": "#BA68C8", "T": "#FFF176", "R": "#90A4AE",
}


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

    def __init__(self, demo=False):
        super().__init__()
        self.demo = demo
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
    """Axe de valeurs avec virgule decimale."""
    def tickStrings(self, values, scale, spacing):
        return [s.replace(".", ",") for s in super().tickStrings(values, scale, spacing)]


def guess_charge_mode(v, i, dp, dn):
    """Estimation du mode de charge d'apres VBUS et D+/D- (indicatif)."""
    def near(x, y, tol=0.25):
        return abs(x - y) <= tol

    level = ""
    for lv in (5, 9, 12, 15, 20, 28, 36, 48):
        if abs(v - lv) <= lv * 0.06:
            level = f"VBUS ≈ {lv} V fixe"
            break
    if not level:
        if v < 0.5:
            level = "Pas de VBUS"
        elif 3.0 <= v <= 21.5:
            level = "Tension non standard → PPS / AVS / QC3 probable"
        else:
            level = f"VBUS {fmt_num(v, 2)} V"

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
        data = "Samsung AFC / 2 A (1,2 V)"
    elif near(dp, 3.3, 0.35) and near(dn, 0.6, 0.2):
        data = "Qualcomm QC 9 V"
    elif near(dp, 0.6, 0.2) and near(dn, 0.6, 0.2) and v > 10.5:
        data = "Qualcomm QC 12 V"
    elif near(dp, 3.3, 0.35) and near(dn, 3.3, 0.35):
        data = "Qualcomm QC 20 V"
    elif near(dp, 0.6, 0.2) and near(dn, 3.3, 0.35):
        data = "Qualcomm QC 3.0 (mode continu)"
    elif near(dp, 0.6, 0.2) and dn < 0.3:
        data = "BC1.2 / QC (négociation 5 V)"
    elif abs(dp - dn) < 0.08 and 0.3 < dp < 2.2:
        data = f"D+ ≈ D− ({fmt_num(dp, 2)} V) : BC1.2 DCP / data court-circuitées"
    elif dp < 0.15 and dn < 0.15:
        data = "Lignes data inactives (USB-C PD / câble simple)"
    else:
        data = f"Inconnu (D+ {fmt_num(dp, 2)} V, D− {fmt_num(dn, 2)} V)"
    return level, data


# ----------------------------------------------------------------------------- widgets
class ValueCard(QFrame):
    """Carte de mesure : titre, valeur (chiffres + unite), sous-texte optionnel.

    Etats : normal, alarme (fond rouge + badge), perime (appareil absent : « — » grise).
    `self.v` ne contient que les chiffres ; l'unite est dans `self.u`.
    """
    DIM = "#5b6672"

    def __init__(self, title, unit, color, dec, big=False):
        super().__init__()
        self.dec = dec
        self.unit = unit
        self.color = color
        self.big = big
        self._alarm = False
        self._stale = True
        self.setObjectName("card")
        lay = QGridLayout(self)
        lay.setContentsMargins(10, 4 if big else 3, 10, 4 if big else 3)
        lay.setHorizontalSpacing(4)
        lay.setVerticalSpacing(0)
        self.t = QLabel(title)
        self.badge = QLabel("⚠ ALARME")
        self.badge.setStyleSheet("color:#ffcdd2;background:#c62828;border-radius:4px;"
                                 "font-size:10px;font-weight:700;padding:0 4px;")
        self.badge.setVisible(False)
        self.v = QLabel("—")
        self.v.setAlignment(Qt.AlignRight | Qt.AlignBottom)
        self.u = QLabel(unit)
        self.u.setAlignment(Qt.AlignLeft | Qt.AlignBottom)
        self.u.setMinimumWidth(24 if big else 20)
        # sous-texte (ex. mA, « circuit ouvert ») a gauche de la valeur, sur la meme ligne :
        # aucune hauteur ajoutee a la colonne de gauche
        self.sub = QLabel("")
        self.sub.setAlignment(Qt.AlignLeft | Qt.AlignBottom)
        self.sub.setVisible(False)
        lay.addWidget(self.t, 0, 0, 1, 2)
        lay.addWidget(self.badge, 0, 2, Qt.AlignRight)
        lay.addWidget(self.sub, 1, 0)
        lay.addWidget(self.v, 1, 1)
        lay.addWidget(self.u, 1, 2)
        lay.setColumnStretch(0, 1)
        self._restyle()

    def _restyle(self):
        c = self.DIM if self._stale else self.color
        if self._alarm:
            frame = (f"#card{{background:#4a1a1f;border:1px solid #e57373;border-radius:10px;"
                     f"border-left:5px solid #ff5252;}}")
            title_c = "#ffcdd2"
        else:
            frame = (f"#card{{background:#1e2329;border:1px solid #1e2329;border-radius:10px;"
                     f"border-left:5px solid {'#2f3742' if self._stale else self.color};}}")
            title_c = "#9aa5b1"
        self.setStyleSheet(frame)
        vs, us = (25, 17) if self.big else (18, 14)
        self.t.setStyleSheet(f"color:{title_c};font-size:11px;background:transparent;")
        self.v.setStyleSheet(f"color:{c};font-size:{vs}px;font-weight:600;"
                             f"font-family:Consolas,monospace;background:transparent;")
        self.u.setStyleSheet(f"color:{c};font-size:{us}px;font-family:Consolas,monospace;"
                             f"padding-bottom:{2 if self.big else 1}px;background:transparent;")
        self.sub.setStyleSheet(f"color:#6b7785;font-size:11px;background:transparent;"
                               f"padding-bottom:{5 if self.big else 3}px;")
        self.badge.setVisible(self._alarm)

    def set(self, x, sub=None):
        if self._stale:
            self._stale = False
            self._restyle()
        if x is None or (isinstance(x, float) and not math.isfinite(x)):
            self.v.setText("—")
        else:
            self.v.setText(fmt_num(x, self.dec))
        if sub is not None:
            self.sub.setText(sub)
            self.sub.setVisible(bool(sub))

    def set_stale(self):
        """Appareil absent / plus de donnees : pas de valeur figee trompeuse."""
        if self._stale and not self._alarm:
            return
        self.v.setText("—")
        self.sub.setText("")              # garde la hauteur de la carte (pas de saut de mise en page)
        self._alarm = False
        self._stale = True
        self._restyle()

    def alarm(self, on):
        if on == self._alarm:
            return
        self._alarm = on
        self._restyle()


class PlotArea(pg.GraphicsLayoutWidget):
    """Zone de graphiques : signale la sortie de la souris (pour cacher le curseur) et
    affiche un badge d'etat (ex. « Affichage fige ») dans le coin superieur droit."""
    mouse_left = Signal()

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.badge = QLabel(self)
        self.badge.setStyleSheet("background:#7a5c00;color:#fff3c4;font-weight:600;"
                                 "border-radius:5px;padding:3px 10px;")
        self.badge.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.badge.hide()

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
        self.badge.move(self.width() - self.badge.width() - 14, 6)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, "badge"):        # appele des le constructeur de GraphicsView
            self._place_badge()

    def leaveEvent(self, e):
        self.mouse_left.emit()
        super().leaveEvent(e)


def dspin(lo, hi, val, dec, step, suffix):
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setDecimals(dec)
    s.setSingleStep(step)
    s.setValue(val)
    s.setSuffix(suffix)
    return s


# ----------------------------------------------------------------------------- fenetre
class Main(QMainWindow):
    WINDOWS = [("10 s", 10), ("30 s", 30), ("1 min", 60), ("5 min", 300), ("15 min", 900),
               ("1 h", 3600), ("Tout", None)]

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} {VERSION}")
        avail = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1400, int(avail.width() * 0.94)), min(860, int(avail.height() * 0.9)))
        self.setMinimumSize(980, 560)
        self.settings = QSettings("leonseg", "FNB58Studio")

        self.raw = Ring(100 * 60 * 20, NCOL)      # 20 min brutes a 100 Hz
        self.hist = []                             # moyennes 1 s : liste de lignes
        self._sec_acc = []
        self._sec_start = None
        self.recent = deque(maxlen=1000)
        self.acq = None
        self.connected = False
        self.paused = False
        self.t_last = 0.0

        self.reset_counters(log=False)
        self.rec_file = None
        self.rec_writer = None
        self.rec_acc = []
        self.rec_count = 0
        self.alarm_last_beep = 0.0
        self.alarm_active = set()
        self.low_since = None
        self.session_active = False

        self._build_ui()
        self._load_settings()

        self.plot_timer = QTimer(self, interval=100, timeout=self.update_plots)
        self.plot_timer.start()
        self.ui_timer = QTimer(self, interval=200, timeout=self.update_values)
        self.ui_timer.start()
        self.start_acq(demo=False)

    # ---------------------------------------------------------------- UI
    def _build_ui(self):
        tb = QToolBar("Actions")
        tb.setMovable(False)
        tb.setObjectName("mainToolbar")
        tb.setStyleSheet(
            "QToolBar#mainToolbar QToolButton { padding:5px 9px; }"
            "QToolBar#mainToolbar QToolButton#tbRec:checked { background:#c62828; color:#ffffff; }"
            "QToolBar#mainToolbar QToolButton#tbPause:checked { background:#7a5c00; color:#fff3c4; }"
            "QToolBar#mainToolbar QToolButton#tbDemo:checked { background:#16465a; color:#b3e5fc; }"
            "QToolBar#mainToolbar::separator { background:#2f3742; width:1px; margin:6px 5px; }")
        self.addToolBar(tb)
        self.lbl_status = QLabel("…")
        self.lbl_status.setStyleSheet("font-weight:600;padding:0 10px;")
        self.lbl_status.setMaximumWidth(330)
        tb.addWidget(self.lbl_status)
        # indicateur d'enregistrement (point rouge clignotant + duree + lignes)
        self.lbl_rec_ind = QLabel()
        self.lbl_rec_ind.setFixedWidth(165)
        self.lbl_rec_ind.setStyleSheet(
            "background:#3a1418;border:1px solid #c62828;border-radius:6px;padding:3px 8px;"
            "color:#ffcdd2;font-weight:700;font-family:Consolas,monospace;")
        self.lbl_rec_ind.setToolTip("Enregistrement CSV en cours (durée · lignes écrites)")
        self._rec_ind_act = tb.addWidget(self.lbl_rec_ind)
        self._rec_ind_act.setVisible(False)
        self._rec_ui_t0 = None
        self._rec_blink = False
        sp = QWidget()
        sp.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(sp)

        self.act_rec = QAction("● Enregistrer", self, checkable=True, triggered=self.toggle_record)
        self.act_rec.setShortcut(QKeySequence("Ctrl+R"))
        self.act_pause = QAction("❚❚ Figer", self, checkable=True, triggered=self.toggle_pause)
        self.act_pause.setShortcut(QKeySequence("Space"))
        self.act_reset = QAction("↺ Zéro compteurs", self, triggered=lambda: self.reset_counters(True))
        self.act_reset.setShortcut(QKeySequence("Ctrl+Z"))
        self.act_clear = QAction("⌫ Effacer", self, triggered=self.clear_graph)
        self.act_clear.setShortcut(QKeySequence("Ctrl+Shift+Del"))
        self.act_exp = QAction("⇩ CSV", self, triggered=self.export_csv)
        self.act_exp.setShortcut(QKeySequence("Ctrl+E"))
        self.act_png = QAction("▣ PNG", self, triggered=self.export_png)
        self.act_png.setShortcut(QKeySequence("Ctrl+P"))
        self.act_demo = QAction("Démo", self, checkable=True, triggered=self.toggle_demo)
        tips = {
            self.act_rec: ("Enregistrer les mesures dans un fichier CSV (cliquer à nouveau pour "
                           "arrêter)", "Ctrl+R"),
            self.act_pause: ("Figer / reprendre l'affichage des graphiques "
                             "(l'acquisition continue)", "Espace"),
            self.act_reset: ("Remettre à zéro les compteurs mAh / Wh / durée et les statistiques",
                             "Ctrl+Z"),
            self.act_clear: ("Effacer l'historique des graphiques", "Ctrl+Maj+Suppr"),
            self.act_exp: ("Exporter les données du graphique en CSV", "Ctrl+E"),
            self.act_png: ("Capture d'écran de la fenêtre en PNG", "Ctrl+P"),
            self.act_demo: ("Mode démo : données simulées, sans appareil "
                            "(remet les compteurs et le graphique à zéro)", None),
        }
        for a, (tip, key) in tips.items():
            a.setToolTip(f"{tip}  [{key}]" if key else tip)
        groups = ((self.act_rec, "tbRec"), (self.act_pause, "tbPause"), None,
                  (self.act_reset, None), (self.act_clear, None), None,
                  (self.act_exp, None), (self.act_png, None), None, (self.act_demo, "tbDemo"))
        for item in groups:
            if item is None:
                tb.addSeparator()
                continue
            a, name = item
            tb.addAction(a)
            if name:
                tb.widgetForAction(a).setObjectName(name)
        # toggle_record / toggle_pause reecrivent le texte : resynchroniser apres eux
        self.act_rec.triggered.connect(self._sync_toolbar)
        self.act_pause.triggered.connect(self._sync_toolbar)
        self.rec_ind_timer = QTimer(self, interval=500, timeout=self._sync_toolbar)
        self.rec_ind_timer.start()

        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)

        # ---- colonne gauche : valeurs
        left = QVBoxLayout()
        left.setSpacing(6)
        self.c_v = ValueCard("Tension VBUS", "V", COLORS["V"], 4, big=True)
        self.c_i = ValueCard("Courant", "A", COLORS["I"], 4, big=True)
        self.c_p = ValueCard("Puissance", "W", COLORS["P"], 3, big=True)
        self.c_r = ValueCard("Résistance", "Ω", COLORS["R"], 2)
        self.c_dp = ValueCard("D+", "V", COLORS["DP"], 3)
        self.c_dn = ValueCard("D−", "V", COLORS["DN"], 3)
        self.c_t = ValueCard("Température", "°C", COLORS["T"], 1)
        self.c_r.setToolTip("Résistance de charge apparente R = V / I "
                            "(« à vide » : courant < 5 mA, circuit ouvert)")
        g = QGridLayout()
        g.setSpacing(6)
        g.setColumnStretch(0, 1)
        g.setColumnStretch(1, 1)
        g.addWidget(self.c_v, 0, 0, 1, 2)
        g.addWidget(self.c_i, 1, 0, 1, 2)
        g.addWidget(self.c_p, 2, 0, 1, 2)
        g.addWidget(self.c_r, 3, 0)
        g.addWidget(self.c_t, 3, 1)
        g.addWidget(self.c_dp, 4, 0)
        g.addWidget(self.c_dn, 4, 1)
        left.addLayout(g)

        box_mode = QGroupBox("Mode de charge (estimation)")
        bl = QVBoxLayout(box_mode)
        self.lbl_level = QLabel("—")
        self.lbl_proto = QLabel("—")
        for l in (self.lbl_level, self.lbl_proto):
            l.setWordWrap(True)
            l.setStyleSheet("font-size:13px;")
        self.lbl_level.setStyleSheet("font-size:13px;font-weight:600;")
        self.lbl_ripple = QLabel("Ondulation : —")
        self.lbl_ripple.setStyleSheet("color:#9aa5b1;")
        self.lbl_ripple.setWordWrap(True)
        self.lbl_ripple.setToolTip("Ondulation de VBUS : écart crête-à-crête (max − min) "
                                   "sur la dernière seconde")
        bl.addWidget(self.lbl_level)
        bl.addWidget(self.lbl_proto)
        bl.addWidget(self.lbl_ripple)
        left.addWidget(box_mode)
        left.addStretch(1)
        lw_inner = QWidget()
        lw_inner.setLayout(left)
        left.setContentsMargins(0, 0, 10, 0)
        lw = QScrollArea()
        lw.setWidget(lw_inner)
        lw.setWidgetResizable(True)
        lw.setFixedWidth(262)
        lw.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        lw.setFrameShape(QFrame.NoFrame)

        # ---- centre : onglets
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_graph_tab(), "Graphiques")
        self.tabs.addTab(self._build_stats_tab(), "Statistiques")
        self.tabs.addTab(self._build_trigger_tab(), "Déclenchement")
        self.tabs.addTab(self._build_offline_tab(), "Hors-ligne")
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(5000)
        self.tabs.addTab(self.log, "Journal")

        # ---- accumulateurs (colonne gauche) + reglages (onglet)
        acc = QGroupBox("Compteurs (depuis remise à zéro)")
        al = QGridLayout(acc)
        self.lbl_mah = QLabel("0 mAh")
        self.lbl_wh = QLabel("0 mWh")
        self.lbl_dur = QLabel("00:00")
        self.lbl_sess = QLabel("Session : inactive")
        for l in (self.lbl_mah, self.lbl_wh, self.lbl_dur):
            l.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.lbl_sess.setWordWrap(True)
        self._acc_dim = None
        self._style_counters(False)
        al.setVerticalSpacing(3)
        al.setColumnStretch(1, 1)
        for r, name in enumerate(("Capacité", "Énergie", "Durée")):
            k = QLabel(name)
            k.setStyleSheet("color:#9aa5b1;")
            al.addWidget(k, r, 0)
        al.addWidget(self.lbl_mah, 0, 1)
        al.addWidget(self.lbl_wh, 1, 1)
        al.addWidget(self.lbl_dur, 2, 1)
        al.addWidget(self.lbl_sess, 3, 0, 1, 2)
        left.insertWidget(left.indexOf(box_mode), acc)

        sess = QGroupBox("Session de charge / test de batterie")
        sl = QGridLayout(sess)
        self.chk_count_only_load = QCheckBox("Compter seulement quand I > seuil")
        self.sp_thr = dspin(0, 5000, 20, 0, 5, " mA")
        self.chk_autostop = QCheckBox("Fin de charge auto si I < seuil pendant")
        self.sp_stop_s = QSpinBox()
        self.sp_stop_s.setRange(1, 3600)
        self.sp_stop_s.setValue(30)
        self.sp_stop_s.setSuffix(" s")
        self.chk_stop_rec = QCheckBox("Arrêter l'enregistrement à la fin de charge")
        sl.addWidget(QLabel("Seuil de courant"), 0, 0)
        sl.addWidget(self.sp_thr, 0, 1)
        sl.addWidget(self.chk_count_only_load, 1, 0, 1, 2)
        sl.addWidget(self.chk_autostop, 2, 0)
        sl.addWidget(self.sp_stop_s, 2, 1)
        sl.addWidget(self.chk_stop_rec, 3, 0, 1, 2)

        al_box = QGroupBox("Alarmes")
        ag = QGridLayout(al_box)
        self.alarms = {}
        rows = [("vmax", "Tension max", 0, 60, 21, 2, 0.1, " V"),
                ("vmin", "Tension min", 0, 60, 4.5, 2, 0.1, " V"),
                ("imax", "Courant max", 0, 7, 5.2, 2, 0.1, " A"),
                ("pmax", "Puissance max", 0, 300, 120, 1, 1, " W"),
                ("tmax", "Température max", 0, 120, 60, 1, 1, " °C")]
        for r, (key, name, lo, hi, val, dec, step, suf) in enumerate(rows):
            chk = QCheckBox(name)
            sp = dspin(lo, hi, val, dec, step, suf)
            ag.addWidget(chk, r, 0)
            ag.addWidget(sp, r, 1)
            self.alarms[key] = (chk, sp)
        self.chk_beep = QCheckBox("Son")
        self.chk_beep.setChecked(True)
        ag.addWidget(self.chk_beep, len(rows), 0)

        rec = QGroupBox("Enregistrement")
        rl = QGridLayout(rec)
        self.cb_rec_rate = QComboBox()
        self.cb_rec_rate.addItems(["Toutes les mesures (~100/s)", "10 par seconde (moy.)",
                                   "1 par seconde (moy.)", "1 par 10 s (moy.)"])
        self.cb_rec_rate.setCurrentIndex(2)
        self.chk_excel_fr = QCheckBox("Format Excel FR ( ; et virgule)")
        self.chk_excel_fr.setChecked(True)
        self.lbl_rec = QLabel("Inactif")
        self.lbl_rec.setWordWrap(True)
        rl.addWidget(QLabel("Cadence"), 0, 0)
        rl.addWidget(self.cb_rec_rate, 0, 1)
        rl.addWidget(self.chk_excel_fr, 1, 0, 1, 2)
        rl.addWidget(self.lbl_rec, 2, 0, 1, 2)

        disp = QGroupBox("Affichage")
        dl = QGridLayout(disp)
        self.cb_smooth = QComboBox()
        self.cb_smooth.addItems(["Instantané", "Moyenne 0,25 s", "Moyenne 1 s", "Moyenne 3 s"])
        self.cb_smooth.setCurrentIndex(1)
        self.lbl_rate = QLabel("—")
        dl.addWidget(QLabel("Valeurs"), 0, 0)
        dl.addWidget(self.cb_smooth, 0, 1)
        dl.addWidget(QLabel("Échantillonnage"), 1, 0)
        dl.addWidget(self.lbl_rate, 1, 1)
        sg = QGridLayout()
        sg.addWidget(sess, 0, 0)
        sg.addWidget(al_box, 1, 0)
        sg.addWidget(rec, 0, 1)
        sg.addWidget(disp, 1, 1, Qt.AlignTop)
        sg.setColumnStretch(0, 1)
        sg.setColumnStretch(1, 1)
        sg.setRowStretch(2, 1)
        rw = QWidget()
        rw.setLayout(sg)
        scroll = QScrollArea()
        scroll.setWidget(rw)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tabs.insertTab(4, scroll, "Réglages")

        root.addWidget(lw)
        root.addWidget(self.tabs, 1)

    def _sync_toolbar(self, *_):
        """Textes des boutons + indicateur REC clignotant (appele aussi toutes les 500 ms)."""
        recording = self.rec_file is not None
        self.act_rec.setText("■ Arrêter" if recording else "● Enregistrer")
        self.act_pause.setText("► Reprendre" if self.paused else "❚❚ Figer")
        if recording:
            if self._rec_ui_t0 is None:
                self._rec_ui_t0 = time.monotonic()
                self._rec_blink = False
            self._rec_blink = not self._rec_blink
            dot = "#ff5252" if self._rec_blink else "#5a1e22"
            n = f"{self.rec_count:,}".replace(",", " ")
            self.lbl_rec_ind.setText(
                f"<span style='color:{dot}'>●</span> REC "
                f"{fmt_dur(time.monotonic() - self._rec_ui_t0)} · {n}")
        else:
            self._rec_ui_t0 = None
        if self._rec_ind_act.isVisible() != recording:
            self._rec_ind_act.setVisible(recording)
        # badge sur le graphique : etat fige bien visible
        if self.paused != self._graph_hint:
            self._graph_hint = self.paused
            if self.paused and len(self._plot_data):
                # les donnees affichees sont une vue sur le tampon circulaire, qui continue
                # de se remplir : figer une copie pour que courbes et curseur restent coherents
                d = self._plot_data = self._plot_data.copy()
                for curve, col in self.curves.values():
                    curve.setData(d[:, C_T], d[:, col])
            self.glw.set_badge("❚❚ Affichage figé" if self.paused else "")

    def _style_counters(self, dim):
        """Compteurs : grises (mais conserves) quand l'appareil ne transmet plus."""
        if dim == self._acc_dim:
            return
        self._acc_dim = dim
        c = "#6b7785" if dim else "#dfe6ec"
        for l in (self.lbl_mah, self.lbl_wh):
            l.setStyleSheet(f"font-size:17px;font-weight:600;font-family:Consolas,monospace;color:{c};")
        self.lbl_dur.setStyleSheet(f"font-size:14px;font-family:Consolas,monospace;color:{c};")

    # cle, titre, unite, decimales (lecture), ecart Y minimal, courbes (cle, colonne, couleur, nom)
    GRAPH_SPECS = [
        ("V", "Tension", "V", 3, 0.2, [("V", C_V, COLORS["V"], "Tension VBUS")]),
        ("I", "Courant", "A", 3, 0.05, [("I", C_I, COLORS["I"], "Courant")]),
        ("P", "Puissance", "W", 2, 0.5, [("P", C_P, COLORS["P"], "Puissance")]),
        ("D", "D+ / D−", "V", 3, 0.4, [("DP", C_DP, COLORS["DP"], "D+"),
                                       ("DN", C_DN, COLORS["DN"], "D−")]),
        ("T", "Température", "°C", 1, 2.0, [("T", C_TEMP, COLORS["T"], "Température")]),
    ]

    def _build_graph_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 4, 0, 0)
        v.setSpacing(2)
        row = QHBoxLayout()
        row.setContentsMargins(6, 0, 6, 0)
        row.setSpacing(10)
        self.plot_chk = {}
        for key, name, unit, _dec, _span, curves in self.GRAPH_SPECS:
            color = curves[0][2]
            c = QCheckBox(name)
            c.setChecked(key in ("V", "I", "P"))
            c.setToolTip(f"Afficher le graphique {name} ({unit})")
            c.setStyleSheet(
                f"QCheckBox {{ color:{color}; }} QCheckBox:!checked {{ color:#7b8794; }}"
                f"QCheckBox::indicator:checked {{ background:{color}; border-color:{color}; }}")
            c.toggled.connect(self.rebuild_plots)
            row.addWidget(c)
            self.plot_chk[key] = c
        sep = QFrame()
        sep.setFrameShape(QFrame.VLine)
        sep.setStyleSheet("color:#2f3742;")
        row.addWidget(sep)
        self.chk_auto_y = QCheckBox("Axe Y auto")
        self.chk_auto_y.setChecked(True)
        self.chk_auto_y.setToolTip("Ajuste l'axe Y aux données visibles, avec une marge.\n"
                                   "Décochez pour zoomer librement à la souris sur l'axe Y.")
        self.chk_auto_y.toggled.connect(self.rebuild_plots)
        row.addWidget(self.chk_auto_y)
        lw = QLabel("Fenêtre")
        lw.setStyleSheet("color:#9aa5b1;")
        row.addWidget(lw)
        self.cb_window = QComboBox()
        for name, _ in self.WINDOWS:
            self.cb_window.addItem(name)
        self.cb_window.setCurrentIndex(2)
        self.cb_window.setToolTip("Durée affichée sur l'axe du temps")
        self.cb_window.currentIndexChanged.connect(lambda _: self.update_plots(force=True))
        row.addWidget(self.cb_window)
        row.addStretch(1)
        v.addLayout(row)
        self.glw = PlotArea()
        self.glw.setBackground("#14181d")
        self.glw.ci.setSpacing(2)
        v.addWidget(self.glw, 1)
        self.plots = {}
        self.curves = {}
        self.vlines = []
        self._overlays = {}
        self._plot_data = np.zeros((0, NCOL))
        self._cursor_pos = None
        self._y_once = False
        self._graph_hint = None
        self.rebuild_plots()
        self.glw.scene().sigMouseMoved.connect(self._mouse_moved)
        self.glw.mouse_left.connect(self._hide_cursor)
        return w

    def rebuild_plots(self):
        self._hide_cursor()
        self.glw.clear()
        self.plots.clear()
        self.curves.clear()
        self.vlines = []
        self._overlays = {}
        auto = self.chk_auto_y.isChecked()
        self._y_once = True          # cadrage Y initial meme si « Axe Y auto » est decoche
        first = None
        shown = [s for s in self.GRAPH_SPECS if self.plot_chk[s[0]].isChecked()]
        for n, (key, title, unit, dec, span, curves) in enumerate(shown):
            p = self.glw.addPlot(row=n, col=0, axisItems={"bottom": TimeAxis("bottom"),
                                                          "left": FrAxis("left")})
            # pas de titre d'axe vertical (illisible une fois pivote a 5 graphiques) :
            # nom, couleur et unite sont dans la legende incrustee en haut a gauche
            p.showGrid(x=True, y=True, alpha=0.18)
            p.setClipToView(True)
            p.setDownsampling(auto=True, mode="peak")
            p.getAxis("left").setWidth(50)
            p.getAxis("left").enableAutoSIPrefix(False)
            if n < len(shown) - 1:
                p.getAxis("bottom").setStyle(showValues=False)
            if first is None:
                first = p
                p.sigXRangeChanged.connect(self._on_xrange)
            else:
                p.setXLink(first)
            # l'axe Y est cadre par _refresh_view (marge + ecart minimal), pas par pyqtgraph
            p.enableAutoRange(axis="y", enable=False)
            p.setMouseEnabled(x=True, y=not auto)
            for ck, col, color, name in curves:
                # D+ large dessous, D− fin dessus : les deux restent visibles s'ils se superposent
                width = {"DP": 6, "DN": 2}.get(ck, 1.4)
                c = p.plot(pen=pg.mkPen(color, width=width))
                c.setZValue({"DP": 1, "DN": 2}.get(ck, 1))
                self.curves[ck] = (c, col)
            vl = pg.InfiniteLine(angle=90, movable=False,
                                 pen=pg.mkPen("#ffffff80", width=1, style=Qt.DashLine))
            vl.setVisible(False)
            p.addItem(vl, ignoreBounds=True)
            self.vlines.append(vl)
            dots = []
            for ck, col, color, name in curves:
                d = pg.ScatterPlotItem(size=8, brush=pg.mkBrush(color),
                                       pen=pg.mkPen("#14181d", width=1.5))
                d.setZValue(20)
                d.setVisible(False)
                p.addItem(d, ignoreBounds=True)
                dots.append((d, col))
            cur = pg.TextItem(anchor=(0, 1), fill=pg.mkBrush(16, 20, 25, 235),
                              border=pg.mkPen("#46515e"))
            # etiquette en coordonnees pixel de la ViewBox : passe au-dessus de la legende
            cur.setParentItem(p.vb)
            cur.setZValue(30)
            cur.setVisible(False)
            cur.setAcceptedMouseButtons(Qt.NoButton)
            # legende + min / moy / max de la fenetre visible, fixee en haut a gauche
            stats = pg.TextItem(anchor=(0, 0), fill=pg.mkBrush(20, 24, 29, 190))
            stats.setParentItem(p.vb)
            stats.setPos(4, 3)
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
        return f"<div style='font-family:Consolas,monospace;font-size:11px;'>{body}</div>"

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
        auto = self.chk_auto_y.isChecked() or self._y_once
        if len(vis):
            self._y_once = False
        mute = "color:#7b8794"
        for key, p in self.plots.items():
            ov = self._overlays[key]
            title, unit, dec, span, curves = ov["spec"]
            lines = []
            lo, hi = math.inf, -math.inf
            for ck, col, color, name in curves:
                if len(vis):
                    y = vis[:, col]
                    mn, mx, av = float(y.min()), float(y.max()), float(y.mean())
                    lo, hi = min(lo, mn), max(hi, mx)
                    vals = (f"<span style='{mute}'>min</span> {fmt_num(mn, dec)} "
                            f"<span style='{mute}'>moy</span> {fmt_num(av, dec)} "
                            f"<span style='{mute}'>max</span> {fmt_num(mx, dec)} {unit}")
                else:
                    vals = f"<span style='{mute}'>en attente de données</span>"
                lines.append(f"<span style='color:{color}'>■ {name}</span>&nbsp; {vals}")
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
    def _build_trigger_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        warn = QLabel(
            "Branchez un chargeur compatible sur l'<b>entrée</b> du FNB58. La tension demandée "
            "sort sur le port de <b>sortie</b> : débranchez ce qui ne la supporte pas. "
            "Protocoles pilotables par USB (comme le logiciel officiel) : QC 2.0, QC 3.0, "
            "Huawei FCP, Huawei SCP, Samsung AFC. Le déclenchement USB-PD n'existe pas dans le "
            "protocole USB de l'appareil (seulement depuis son menu).")
        warn.setWordWrap(True)
        warn.setStyleSheet("color:#FFB74D;")
        v.addWidget(warn)

        single = QGroupBox("Déclenchement unique")
        g = QGridLayout(single)
        self.cb_trig_proto = QComboBox()
        for name, _ in TRIGGER_PROTOCOLS:
            self.cb_trig_proto.addItem(name)
        self.cb_trig_volt = QComboBox()
        self.cb_trig_proto.currentIndexChanged.connect(self._fill_trig_volts)
        self._fill_trig_volts(0)
        self.btn_trig = QPushButton("⚡ Déclencher")
        self.btn_trig.clicked.connect(self.on_trigger_clicked)
        self.btn_release = QPushButton("Relâcher (retour 5 V)")
        self.btn_release.clicked.connect(self.on_release_clicked)
        self.lbl_trig = QLabel("—")
        self.lbl_trig.setWordWrap(True)
        self.lbl_trig.setStyleSheet("font-size:15px;font-weight:600;")
        g.addWidget(QLabel("Protocole"), 0, 0)
        g.addWidget(self.cb_trig_proto, 0, 1)
        g.addWidget(QLabel("Tension"), 1, 0)
        g.addWidget(self.cb_trig_volt, 1, 1)
        g.addWidget(self.btn_trig, 0, 2)
        g.addWidget(self.btn_release, 1, 2)
        g.addWidget(self.lbl_trig, 2, 0, 1, 3)
        v.addWidget(single)

        plan = QGroupBox("Déclenchement intelligent (plan d'étapes)")
        pl = QVBoxLayout(plan)
        self.plan_table = QTableWidget(0, 3)
        self.plan_table.setHorizontalHeaderLabels(["Protocole", "Tension", "Durée (s)"])
        self.plan_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.plan_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.plan_table.setEditTriggers(QTableWidget.NoEditTriggers)
        pl.addWidget(self.plan_table, 1)
        row = QHBoxLayout()
        self.sp_step_dur = QSpinBox()
        self.sp_step_dur.setRange(1, 86400)
        self.sp_step_dur.setValue(10)
        self.sp_step_dur.setSuffix(" s")
        row.addWidget(QLabel("Durée de l'étape"))
        row.addWidget(self.sp_step_dur)
        for text, fn in (("Ajouter la sélection", self.plan_add), ("Supprimer", self.plan_del),
                         ("Monter", lambda: self.plan_move(-1)), ("Descendre", lambda: self.plan_move(1)),
                         ("Vider", lambda: self.plan_table.setRowCount(0)),
                         ("Importer…", self.plan_import), ("Exporter…", self.plan_export)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            if text == "Vider":
                row.addStretch(1)
                pl.addLayout(row)
                row = QHBoxLayout()
            row.addWidget(b)
        row.addStretch(1)
        pl.addLayout(row)
        row2 = QHBoxLayout()
        self.chk_plan_loop = QCheckBox("Boucler")
        self.btn_plan_start = QPushButton("▶ Démarrer")
        self.btn_plan_pause = QPushButton("⏸ Pause")
        self.btn_plan_stop = QPushButton("■ Arrêter")
        self.btn_plan_start.clicked.connect(self.plan_start)
        self.btn_plan_pause.clicked.connect(self.plan_pause)
        self.btn_plan_stop.clicked.connect(lambda: self.plan_stop("Plan arrêté"))
        self.lbl_plan = QLabel("Plan inactif")
        for b in (self.btn_plan_start, self.btn_plan_pause, self.btn_plan_stop):
            row2.addWidget(b)
        row2.addWidget(self.chk_plan_loop)
        row2.addWidget(self.lbl_plan, 1)
        pl.addLayout(row2)
        v.addWidget(plan, 1)

        self.trig_target = None       # (nom, mV, tentatives, t_envoi)
        self.trig_timer = QTimer(self, interval=200, timeout=self._check_trigger)
        self.plan_timer = QTimer(self, singleShot=True, timeout=self._plan_next)
        self.plan_idx = -1
        self.plan_remaining_ms = None
        return w

    def _fill_trig_volts(self, idx):
        self.cb_trig_volt.clear()
        for mv in TRIGGER_PROTOCOLS[idx][1]:
            self.cb_trig_volt.addItem(f"{fmt_num(mv / 1000, 2)} V", mv)
        if 9000 in TRIGGER_PROTOCOLS[idx][1]:
            self.cb_trig_volt.setCurrentIndex(TRIGGER_PROTOCOLS[idx][1].index(9000))

    def _confirm_voltage(self, mv):
        if mv <= 5500:
            return True
        r = QMessageBox.question(
            self, "Confirmer la tension",
            f"Demander {fmt_num(mv / 1000, 2)} V ?\n\nTout appareil branché sur la sortie du FNB58 "
            f"recevra cette tension.")
        return r == QMessageBox.Yes

    def do_trigger(self, proto, mv, confirm=True):
        if not self.connected or not self.acq:
            QMessageBox.warning(self, "Déclenchement", "Aucun appareil connecté.")
            return False
        if confirm and not self._confirm_voltage(mv):
            return False
        name = TRIGGER_PROTOCOLS[proto][0]
        self.acq.send_trigger(proto, mv)
        self.trig_target = [name, mv, 0, time.monotonic(), proto, False]
        self.trig_timer.start()
        self.lbl_trig.setStyleSheet("font-size:15px;font-weight:600;color:#FFF176;")
        self.lbl_trig.setText(f"Négociation {name} {fmt_num(mv / 1000, 2)} V…")
        self.logmsg(f"Déclenchement : {name} {fmt_num(mv / 1000, 2)} V")
        return True

    def on_trigger_clicked(self):
        proto = self.cb_trig_proto.currentIndex()
        self.do_trigger(proto, self.cb_trig_volt.currentData())

    def on_release_clicked(self):
        if self.acq:
            self.acq.send_release()
        self.trig_timer.stop()
        self.trig_target = None
        self.lbl_trig.setStyleSheet("font-size:15px;font-weight:600;")
        self.lbl_trig.setText("Relâché — retour à 5 V")
        self.logmsg("Déclenchement relâché")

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
        if tries < 2:
            self.trig_target = [name, mv, tries + 1, time.monotonic(), proto, False]
            self.acq.send_trigger(proto, mv)
            self.logmsg(f"Échec ({why}) — nouvel essai {tries + 2}/3")
            return
        self._trigger_finished(False, f"Échec : {name} {fmt_num(mv / 1000, 2)} V ({why}). "
                                      f"Le chargeur supporte-t-il ce protocole ?")

    def _trigger_finished(self, ok, text):
        self.trig_timer.stop()
        self.trig_target = None
        color = "#81C784" if ok else "#E57373"
        self.lbl_trig.setStyleSheet(f"font-size:15px;font-weight:600;color:{color};")
        self.lbl_trig.setText(text)
        self.logmsg(text)

    # ---- plan
    def plan_add(self):
        proto = self.cb_trig_proto.currentIndex()
        mv = self.cb_trig_volt.currentData()
        self._plan_add_row(proto, mv, self.sp_step_dur.value())

    def _plan_add_row(self, proto, mv, dur):
        r = self.plan_table.rowCount()
        self.plan_table.insertRow(r)
        it = QTableWidgetItem(TRIGGER_PROTOCOLS[proto][0])
        it.setData(Qt.UserRole, proto)
        self.plan_table.setItem(r, 0, it)
        it = QTableWidgetItem(f"{fmt_num(mv / 1000, 2)} V")
        it.setData(Qt.UserRole, mv)
        self.plan_table.setItem(r, 1, it)
        self.plan_table.setItem(r, 2, QTableWidgetItem(str(dur)))

    def _plan_rows(self):
        out = []
        for r in range(self.plan_table.rowCount()):
            out.append((self.plan_table.item(r, 0).data(Qt.UserRole),
                        self.plan_table.item(r, 1).data(Qt.UserRole),
                        int(self.plan_table.item(r, 2).text())))
        return out

    def plan_del(self):
        for r in sorted({i.row() for i in self.plan_table.selectedIndexes()}, reverse=True):
            self.plan_table.removeRow(r)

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
            steps = json.load(open(path, encoding="utf-8"))
            self.plan_table.setRowCount(0)
            for s in steps:
                p = names.index(s["protocole"])
                if int(s["mV"]) not in TRIGGER_PROTOCOLS[p][1]:
                    raise ValueError(f"tension {s['mV']} mV invalide pour {s['protocole']}")
                self._plan_add_row(p, int(s["mV"]), int(s["duree_s"]))
            self.logmsg(f"Plan importé : {len(steps)} étapes")
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Importer", f"Plan invalide : {e}")

    def plan_start(self):
        if self.plan_remaining_ms is not None:          # reprise apres pause
            self.plan_timer.start(self.plan_remaining_ms)
            self.plan_remaining_ms = None
            self.lbl_plan.setText(f"Étape {self.plan_idx + 1} (reprise)")
            self.logmsg("Plan repris")
            return
        rows = self._plan_rows()
        if not rows:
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
        self.plan_table.selectRow(self.plan_idx)
        if not self.do_trigger(p, mv, confirm=False):
            self.plan_stop("Plan interrompu (appareil déconnecté)")
            return
        self.lbl_plan.setText(f"Étape {self.plan_idx + 1}/{len(rows)} : "
                              f"{TRIGGER_PROTOCOLS[p][0]} {fmt_num(mv / 1000, 2)} V pendant {d} s")
        self.plan_timer.start(d * 1000)

    def plan_pause(self):
        if self.plan_timer.isActive():
            self.plan_remaining_ms = max(1, self.plan_timer.remainingTime())
            self.plan_timer.stop()
            self.lbl_plan.setText(f"En pause à l'étape {self.plan_idx + 1}")
            self.logmsg("Plan en pause")

    def plan_stop(self, text):
        was = self.plan_timer.isActive() or self.plan_remaining_ms is not None or self.plan_idx >= 0
        self.plan_timer.stop()
        self.plan_remaining_ms = None
        self.plan_idx = -1
        self.lbl_plan.setText(text)
        if was:
            self.on_release_clicked()
            self.logmsg(text)

    # ---------------------------------------------------------------- hors-ligne
    def _build_offline_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        expl = QLabel("Récupère la courbe enregistrée <b>hors-ligne</b> dans la mémoire du FNB58 "
                      "(enregistrement lancé depuis l'écran de l'appareil, sans PC). "
                      "L'appareil stocke la tension et le courant.")
        expl.setWordWrap(True)
        v.addWidget(expl)
        row = QHBoxLayout()
        self.btn_import = QPushButton("⇩ Importer depuis l'appareil")
        self.btn_import.clicked.connect(self.on_import_clicked)
        self.prog_import = QProgressBar()
        self.prog_import.setRange(0, 100)
        self.prog_import.setValue(0)
        self.btn_off_csv = QPushButton("Exporter CSV")
        self.btn_off_csv.clicked.connect(self.export_offline_csv)
        self.btn_off_csv.setEnabled(False)
        row.addWidget(self.btn_import)
        row.addWidget(self.prog_import, 1)
        row.addWidget(self.btn_off_csv)
        v.addLayout(row)
        self.lbl_off = QLabel("Aucun enregistrement importé.")
        self.lbl_off.setWordWrap(True)
        self.lbl_off.setStyleSheet("font-family:Consolas,monospace;")
        v.addWidget(self.lbl_off)
        self.off_glw = pg.GraphicsLayoutWidget()
        self.off_glw.setBackground("#14181d")
        self.off_curves = {}
        first = None
        for n, (key, label, col) in enumerate((("V", "Tension (V)", COLORS["V"]),
                                               ("I", "Courant (A)", COLORS["I"]),
                                               ("P", "Puissance (W)", COLORS["P"]))):
            p = self.off_glw.addPlot(row=n, col=0, axisItems={"bottom": TimeAxis("bottom")})
            p.setLabel("left", label)
            p.showGrid(x=True, y=True, alpha=0.18)
            p.getAxis("left").setWidth(60)
            p.getAxis("left").enableAutoSIPrefix(False)
            p.setDownsampling(auto=True, mode="peak")
            p.setClipToView(True)
            if first is None:
                first = p
            else:
                p.setXLink(first)
            self.off_curves[key] = p.plot(pen=pg.mkPen(col, width=1.4))
        v.addWidget(self.off_glw, 1)
        self.offline = None            # (t, V, I) np arrays
        return w

    def on_import_clicked(self):
        if not self.connected or not self.acq:
            QMessageBox.warning(self, "Importer", "Aucun appareil connecté.")
            return
        if self.offline is not None and QMessageBox.question(
                self, "Importer", "L'enregistrement importé actuel sera remplacé. Continuer ?") \
                != QMessageBox.Yes:
            return
        self.btn_import.setEnabled(False)
        self.prog_import.setValue(0)
        self.lbl_off.setText("Lecture de l'enregistrement…")
        self.logmsg("Import hors-ligne demandé")
        self.acq.start_import()

    def on_rec_progress(self, got, total):
        self.prog_import.setValue(int(100 * got / total) if total else 0)
        self.lbl_off.setText(f"Transfert : {got} / {total} points…")

    def on_rec_failed(self, why):
        self.btn_import.setEnabled(True)
        self.lbl_off.setText(f"Échec de l'import : {why}")
        self.logmsg(f"Import hors-ligne échoué : {why}")

    def on_rec_done(self, arr, rate):
        self.btn_import.setEnabled(True)
        if len(arr) == 0:
            self.prog_import.setValue(0)
            self.lbl_off.setText("Aucune donnée enregistrée dans l'appareil.")
            self.logmsg("Import : aucune donnée enregistrée dans l'appareil")
            return
        self.prog_import.setValue(100)
        t = np.arange(len(arr)) / rate
        V, I = arr[:, 0], arr[:, 1]
        P = V * I
        self.offline = (t, V, I, rate)
        for key, y in (("V", V), ("I", I), ("P", P)):
            self.off_curves[key].setData(t, y)
        dt = 1.0 / rate
        mah = float(np.sum(I)) * dt / 3.6
        mwh = float(np.sum(P)) * dt / 3.6
        self.lbl_off.setText(
            f"{len(arr)} points à {fmt_num(rate, 2)} éch/s — durée {fmt_dur(len(arr) * dt)}\n"
            f"Tension {fmt_num(V.min(), 3)} → {fmt_num(V.max(), 3)} V   "
            f"Courant max {fmt_num(I.max(), 3)} A   Puissance max {fmt_num(P.max(), 2)} W\n"
            f"Capacité {fmt_num(mah, 1)} mAh   Énergie {fmt_num(mwh / 1000, 4)} Wh")
        self.btn_off_csv.setEnabled(True)
        self.logmsg(f"Import hors-ligne : {len(arr)} points, {fmt_num(mah, 1)} mAh")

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
        self.logmsg(f"Enregistrement hors-ligne exporté : {path}")

    def _build_stats_tab(self):
        self.stats = QTableWidget(6, 4)
        self.stats.setHorizontalHeaderLabels(["Minimum", "Maximum", "Moyenne", "Actuel"])
        self.stats.setVerticalHeaderLabels(["Tension (V)", "Courant (A)", "Puissance (W)",
                                            "D+ (V)", "D− (V)", "Température (°C)"])
        self.stats.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.stats.setEditTriggers(QTableWidget.NoEditTriggers)
        f = QFont("Consolas", 13)
        self.stats.setFont(f)
        return self.stats

    # ---------------------------------------------------------------- acquisition
    def start_acq(self, demo):
        if self.acq:
            self.acq.stop()
            self.acq.wait(3000)
        self.acq = Acquisition(demo=demo)
        self.acq.samples.connect(self.on_samples)
        self.acq.status.connect(self.on_status)
        self.acq.info.connect(self.logmsg)
        self.acq.rec_progress.connect(self.on_rec_progress)
        self.acq.rec_done.connect(self.on_rec_done)
        self.acq.rec_failed.connect(self.on_rec_failed)
        self.acq.trig_result.connect(self.on_trig_result)
        self.acq.start()

    def toggle_demo(self, on):
        self.clear_graph()
        self.reset_counters(log=False)
        self.start_acq(demo=on)

    def on_status(self, text, ok):
        self.connected = ok
        color = "#81C784" if ok else "#E57373"
        self.lbl_status.setText(f"● {text}")
        self.lbl_status.setStyleSheet(f"font-weight:600;padding:0 10px;color:{color};")
        if not ok:
            self.logmsg(text)
            if hasattr(self, "plan_timer") and (self.plan_timer.isActive() or self.plan_remaining_ms is not None):
                self.plan_stop("Plan interrompu (appareil déconnecté)")
            if hasattr(self, "trig_timer") and self.trig_target:
                self._trigger_finished(False, "Interrompu : appareil déconnecté")

    def logmsg(self, text):
        self.log.appendPlainText(f"{datetime.now():%H:%M:%S}  {text}")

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
        self.statusBar().showMessage(msg)
        box = QMessageBox(QMessageBox.Information, "Fin de charge", msg, parent=self)
        box.setModal(False)
        box.show()

    def check_alarms(self, row):
        v, i, p, t = row[C_V], row[C_I], row[C_P], row[C_TEMP]
        cond = {
            "vmax": (v > self.alarms["vmax"][1].value(), self.c_v, f"Surtension {fmt_num(v, 2)} V"),
            "vmin": (0.5 < v < self.alarms["vmin"][1].value(), self.c_v, f"Sous-tension {fmt_num(v, 2)} V"),
            "imax": (i > self.alarms["imax"][1].value(), self.c_i, f"Surintensité {fmt_num(i, 3)} A"),
            "pmax": (p > self.alarms["pmax"][1].value(), self.c_p, f"Surpuissance {fmt_num(p, 1)} W"),
            "tmax": (t > self.alarms["tmax"][1].value(), self.c_t, f"Surchauffe {fmt_num(t, 1)} °C"),
        }
        cards_on = set()
        for key, (hit, card, text) in cond.items():
            hit = hit and self.alarms[key][0].isChecked()
            if hit:
                cards_on.add(card)
                if key not in self.alarm_active:
                    self.alarm_active.add(key)
                    self.logmsg("ALARME : " + text)
            else:
                self.alarm_active.discard(key)
        for card in (self.c_v, self.c_i, self.c_p, self.c_t):
            card.alarm(card in cards_on)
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
            self.act_rec.setText("■ Arrêter")
            self.logmsg(f"Enregistrement démarré : {path}")
        else:
            if self.rec_file:
                self._flush_rec(force=True)
                self.rec_file.close()
                self.logmsg(f"Enregistrement terminé : {self.rec_count} lignes → {self.rec_path}")
                self.lbl_rec.setText(f"Dernier fichier : {self.rec_path} ({self.rec_count} lignes)")
            self.rec_file = None
            self.rec_writer = None
            self.cb_rec_rate.setEnabled(True)
            self.chk_excel_fr.setEnabled(True)
            self.act_rec.setText("● Enregistrer")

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
            self.lbl_rec.setText(f"● {os.path.basename(self.rec_path)} — {self.rec_count} lignes")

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
        self.logmsg(f"Export : {len(data)} lignes → {path}")

    def export_png(self):
        default = os.path.join(os.path.expanduser("~"), "Pictures",
                               f"FNB58_{datetime.now():%Y-%m-%d_%H-%M-%S}.png")
        path, _ = QFileDialog.getSaveFileName(self, "Capture", default, "PNG (*.png)")
        if path:
            self.grab().save(path)
            self.logmsg(f"Capture enregistrée : {path}")

    # ---------------------------------------------------------------- affichage
    def toggle_pause(self, on):
        self.paused = on
        self.act_pause.setText("▶ Reprendre" if on else "⏸ Figer")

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
            for (d, col), (ck, _c, color, name) in zip(ov["dots"], curves):
                y = float(r[col])
                ys.append(y)
                d.setData([tx], [y])
                d.setVisible(True)
                prefix = f"{name} " if len(curves) > 1 else ""
                parts.append(f"<span style='color:{color}'>{prefix}"
                             f"<b style='font-size:13px'>{fmt_num(y, dec)}</b> {unit}</span>")
            if i == 0:
                parts.insert(0, f"<span style='color:#9aa5b1'>⌖ {fmt_t(tx)}</span>")
            cur = ov["cursor"]
            cur.setHtml(self._html_box("<br>".join(parts)))
            pt = p.vb.mapFromView(pg.Point(tx, max(ys)))      # pixels dans la ViewBox
            below = pt.y() < 0.45 * p.vb.height()               # point haut : etiquette dessous
            cur.setAnchor((1.0 if flip_x else 0.0, 0.0 if below else 1.0))
            cur.setPos(pt.x() + (-9 if flip_x else 9), pt.y() + (6 if below else -6))
            cur.setVisible(True)

    def update_values(self):
        if self.acq:
            rate = self.acq.rate if self.connected else 0
            self.lbl_rate.setText(f"{fmt_num(rate, 1)} éch/s · CRC err {self.acq.crc_errors}")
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
            self.lbl_level.setText("⚡ —")
            self.lbl_proto.setText("D+/D− : —")
            self.lbl_ripple.setText("Ondulation : —")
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
            self.c_i.set(i, f"{fmt_num(i * 1000, 1)} mA")
            self.c_p.set(p)
            self.c_r.set(v / i if i > 0.005 else float("inf"), "" if i > 0.005 else "à vide")
            self.c_dp.set(m[C_DP])
            self.c_dn.set(m[C_DN])
            self.c_t.set(m[C_TEMP])
            last1s = np.array(list(self.recent)[-100:])
            rip = (last1s[:, C_V].max() - last1s[:, C_V].min()) * 1000
            self.lbl_ripple.setText(f"Ondulation : {fmt_num(rip, 0)} mV c.-à-c. (1 s)")
            level, proto = guess_charge_mode(v, i, m[C_DP], m[C_DN])
            self.lbl_level.setText("⚡ " + level)
            self.lbl_proto.setText("D+/D− : " + proto)

        self.lbl_mah.setText(f"{fmt_num(self.mah, 2)} mAh")
        self.lbl_wh.setText(f"{fmt_num(self.mwh / 1000, 4)} Wh" if self.mwh >= 1000
                            else f"{fmt_num(self.mwh, 2)} mWh")
        self.lbl_dur.setText(fmt_dur(self.acc_time))
        if self.chk_autostop.isChecked() or self.chk_count_only_load.isChecked():
            self.lbl_sess.setText("Session : EN CHARGE" if self.session_active else "Session : en attente")
        else:
            self.lbl_sess.setText("Session : comptage continu")

        if self.st_n and self.tabs.currentIndex() == 1:
            avg = self.st_sum / self.st_n
            cur = [v, i, p, m[C_DP], m[C_DN], m[C_TEMP]]
            decs = [4, 4, 3, 3, 3, 1]
            for r in range(6):
                for c, val in enumerate((self.st_min[r], self.st_max[r], avg[r], cur[r])):
                    item = QTableWidgetItem(fmt_num(val, decs[r]))
                    item.setTextAlignment(Qt.AlignCenter)
                    self.stats.setItem(r, c, item)

    # ---------------------------------------------------------------- reglages
    def _settings_widgets(self):
        w = {"thr": self.sp_thr, "stop_s": self.sp_stop_s, "only_load": self.chk_count_only_load,
             "autostop": self.chk_autostop, "stop_rec": self.chk_stop_rec, "beep": self.chk_beep,
             "rec_rate": self.cb_rec_rate, "excel_fr": self.chk_excel_fr, "smooth": self.cb_smooth,
             "window": self.cb_window, "auto_y": self.chk_auto_y}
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
                if isinstance(wid, QCheckBox):
                    wid.setChecked(str(val).lower() in ("true", "1"))
                elif isinstance(wid, (QDoubleSpinBox,)):
                    wid.setValue(float(val))
                elif isinstance(wid, QSpinBox):
                    wid.setValue(int(val))
                elif isinstance(wid, QComboBox):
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
            if isinstance(wid, QCheckBox):
                s.setValue(key, wid.isChecked())
            elif isinstance(wid, (QDoubleSpinBox, QSpinBox)):
                s.setValue(key, wid.value())
            elif isinstance(wid, QComboBox):
                s.setValue(key, wid.currentIndex())
        s.setValue("geometry", self.saveGeometry())

    def closeEvent(self, e):
        self._save_settings()
        if self.rec_file:
            self.toggle_record(False)
        if self.acq:
            self.acq.stop()
            self.acq.wait(3000)
        e.accept()


DARK_QSS = """
QWidget { background:#14181d; color:#dfe6ec; font-size:13px; }
QGroupBox { border:1px solid #2a313a; border-radius:8px; margin-top:12px; padding:8px 6px 6px 6px; }
QGroupBox::title { subcontrol-origin: margin; left:10px; padding:0 4px; color:#9aa5b1; }
QToolBar { background:#1a1f25; border:none; spacing:4px; padding:4px; }
QToolButton { padding:5px 10px; border-radius:6px; }
QToolButton:hover { background:#2a313a; }
QToolButton:checked { background:#7a2228; }
QTabWidget::pane { border:1px solid #2a313a; border-radius:6px; }
QTabBar::tab { background:#1a1f25; padding:7px 16px; border-top-left-radius:6px; border-top-right-radius:6px; }
QTabBar::tab:selected { background:#2a313a; }
QComboBox, QSpinBox, QDoubleSpinBox { background:#1e2329; border:1px solid #2f3742; border-radius:5px; padding:3px 6px; }
QTableWidget { gridline-color:#2a313a; }
QHeaderView::section { background:#1e2329; padding:5px; border:none; color:#9aa5b1; }
QPlainTextEdit { font-family:Consolas,monospace; }
QStatusBar { color:#81C784; }
QCheckBox::indicator { width:15px; height:15px; border:1px solid #5b6672; border-radius:3px; background:#1e2329; }
QCheckBox::indicator:checked { background:#4FC3F7; border-color:#4FC3F7; }
QCheckBox::indicator:disabled { background:#2a313a; }
"""


def main():
    pg.setConfigOptions(antialias=False, foreground="#b0bec5")
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setStyle("Fusion")
    app.setStyleSheet(DARK_QSS)
    w = Main()
    w.show()
    if "--demo" in sys.argv:
        w.act_demo.setChecked(True)
        w.toggle_demo(True)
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
