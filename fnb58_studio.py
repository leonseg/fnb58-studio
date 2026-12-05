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


# ----------------------------------------------------------------------------- identite / theme
import html as _html          # noqa: E402
import tempfile               # noqa: E402
from PySide6.QtCore import QPointF, QRectF                                    # noqa: E402
from PySide6.QtGui import (QIcon, QPixmap, QPainter, QImage, QPolygonF, QPen,  # noqa: E402
                           QLinearGradient, QGuiApplication)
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


def _ui_assets():
    """Petits SVG (coche, fleches) pour la feuille de style ; chemin avec / pour le QSS."""
    d = os.path.join(tempfile.gettempdir(), "fnb58studio_ui")
    svg = '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">{}</svg>'
    line = '<path d="{}" fill="none" stroke="{}" stroke-width="{}" stroke-linecap="round" stroke-linejoin="round"/>'
    files = {
        "check.svg": line.format("M3.5 8.3l3 3 6-6.6", "#0b1015", 2.4),
        "down.svg": line.format("M4 6l4 4 4-4", "#c3cdd6", 1.8),
        "up.svg": line.format("M4 10l4-4 4 4", "#c3cdd6", 1.8),
        "down_off.svg": line.format("M4 6l4 4 4-4", "#56616d", 1.8),
        "up_off.svg": line.format("M4 10l4-4 4 4", "#56616d", 1.8),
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


# niveaux du journal : (mots-cles, couleur, gras) — l'ordre compte ("Déconnecté" contient "connecté")
LOG_LEVELS = [
    ("alarm", ("ALARME",), "#FF8A80", True),
    ("warn", ("nouvel essai", "Déconnecté", "Connexion perdue", "Interrompu", "interrompu",
              "mais VBUS", "Paquet inconnu", "aucune donnée"), "#FFD180", False),
    ("error", ("Échec", "échoué", "Erreur", "Impossible", "invalide", "refusé"), "#FF9E80", False),
    ("ok", ("Réussi", "Connecté", "Accepté", "terminé", "exporté", "Export :", "enregistrée",
            "importé", "Import hors-ligne :", "Fin de charge"), "#A5D6A7", False),
]


def log_level(text):
    for name, keys, color, bold in LOG_LEVELS:
        if any(k in text for k in keys):
            return name, color, bold
    return "info", "#d5dde4", False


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
        self.badge = QLabel("Alarme")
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
        self._install_polish()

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
            "QToolBar#mainToolbar QToolButton#tbDemo:checked { color:#E0A526; }"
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

        self.act_rec = QAction("Enregistrer", self, checkable=True, triggered=self.toggle_record)
        self.act_rec.setShortcut(QKeySequence("Ctrl+R"))
        self.act_pause = QAction("Figer", self, checkable=True, triggered=self.toggle_pause)
        self.act_pause.setShortcut(QKeySequence("Ctrl+Space"))
        self.act_pause.setShortcutContext(Qt.ApplicationShortcut)
        self.act_reset = QAction("Zéro compteurs", self, triggered=lambda: self.reset_counters(True))
        self.act_reset.setShortcut(QKeySequence("Ctrl+Shift+Backspace"))
        self.act_clear = QAction("Effacer", self, triggered=self.clear_graph)
        self.act_exp = QAction("Exporter CSV", self, triggered=self.export_csv)
        self.act_exp.setShortcut(QKeySequence("Ctrl+E"))
        self.act_png = QAction("Capture", self, triggered=self.export_png)
        self.act_png.setShortcut(QKeySequence("Ctrl+Shift+C"))
        self.act_demo = QAction("Démo", self, checkable=True, triggered=self.toggle_demo)
        tips = {
            self.act_rec: ("Enregistrer les mesures dans un fichier CSV (cliquer à nouveau pour "
                           "arrêter)", "Ctrl+R"),
            self.act_pause: ("Figer / reprendre l'affichage des graphiques "
                             "(l'acquisition continue)", "Ctrl+Espace"),
            self.act_reset: ("Remettre à zéro les compteurs mAh / Wh / durée et les statistiques",
                             "Ctrl+Maj+Retour arrière"),
            self.act_clear: ("Effacer l'historique des graphiques", None),
            self.act_exp: ("Exporter les données du graphique en CSV", "Ctrl+E"),
            self.act_png: ("Capture d'écran de la fenêtre en PNG", "Ctrl+Maj+C"),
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
        self.tabs.addTab(self._build_journal_tab(), "Journal")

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

        # ---- onglet Reglages : 2 colonnes equilibrees (session + enregistrement | alarmes + affichage)
        def hint(text):
            l = QLabel(text)
            l.setObjectName("hint")
            l.setWordWrap(True)
            return l

        def grid(box):
            g = QGridLayout(box)
            g.setHorizontalSpacing(12)
            g.setVerticalSpacing(7)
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
        for r, (key, name, lo, hi, val, dec, step, suf) in enumerate(rows):
            chk = QCheckBox(name)
            chk.setToolTip(f"Activer l'alarme « {name.lower()} »")
            sp = dspin(lo, hi, val, dec, step, suf)
            sp.setMinimumWidth(110)
            ag.addWidget(chk, r, 0)
            ag.addWidget(sp, r, 1)
            self.alarms[key] = (chk, sp)
        self.chk_beep = QCheckBox("Son (bip toutes les 1,5 s)")
        self.chk_beep.setToolTip("Bip système pendant une alarme et à la fin de charge.")
        self.chk_beep.setChecked(True)
        ag.addWidget(self.chk_beep, len(rows), 0, 1, 3)
        ag.addWidget(hint("Une alarme colore la carte de valeur en rouge et s'inscrit au Journal. "
                          "La tension min ignore l'absence de VBUS (< 0,5 V)."), len(rows) + 1, 0, 1, 3)

        rec = QGroupBox("Enregistrement")
        rl = grid(rec)
        self.cb_rec_rate = QComboBox()
        self.cb_rec_rate.addItems(["Toutes les mesures (~100/s)", "10 par seconde (moy.)",
                                   "1 par seconde (moy.)", "1 par 10 s (moy.)"])
        self.cb_rec_rate.setCurrentIndex(2)
        self.cb_rec_rate.setToolTip("Nombre de lignes écrites dans le CSV (moyennes sur la période).")
        self.chk_excel_fr = QCheckBox("Format Excel FR ( ; et virgule)")
        self.chk_excel_fr.setToolTip("Séparateur « ; » et virgule décimale : s'ouvre directement "
                                     "dans Excel en français. Décoché : « , » et point décimal.")
        self.chk_excel_fr.setChecked(True)
        self.lbl_rec = QLabel("Inactif")
        self.lbl_rec.setObjectName("status")
        self.lbl_rec.setWordWrap(True)
        rl.addWidget(QLabel("Cadence"), 0, 0)
        rl.addWidget(self.cb_rec_rate, 0, 1)
        rl.addWidget(self.chk_excel_fr, 1, 0, 1, 3)
        rl.addWidget(self.lbl_rec, 2, 0, 1, 3)
        rl.addWidget(hint("Ctrl+R démarre / arrête ; le nom du fichier CSV est demandé au départ. "
                          "Ces options sont figées pendant un enregistrement."), 3, 0, 1, 3)

        disp = QGroupBox("Affichage")
        dl = grid(disp)
        self.cb_smooth = QComboBox()
        self.cb_smooth.addItems(["Instantané", "Moyenne 0,25 s", "Moyenne 1 s", "Moyenne 3 s"])
        self.cb_smooth.setCurrentIndex(1)
        self.cb_smooth.setToolTip("Lissage des valeurs affichées dans les cartes (pas des graphiques "
                                  "ni des fichiers).")
        self.lbl_rate = QLabel("—")
        self.lbl_rate.setToolTip("Cadence réelle reçue de l'appareil et nombre de paquets rejetés "
                                 "(erreurs CRC).")
        dl.addWidget(QLabel("Valeurs affichées"), 0, 0)
        dl.addWidget(self.cb_smooth, 0, 1)
        dl.addWidget(QLabel("Échantillonnage"), 1, 0)
        dl.addWidget(self.lbl_rate, 1, 1, 1, 2)

        sg = QHBoxLayout()
        sg.setContentsMargins(10, 6, 10, 6)
        sg.setSpacing(12)
        for boxes in ((sess, rec), (al_box, disp)):
            col = QVBoxLayout()
            col.setSpacing(8)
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
        self.tabs.insertTab(4, scroll, "Réglages")

        root.addWidget(lw)
        root.addWidget(self.tabs, 1)

    def _sync_toolbar(self, *_):
        """Textes des boutons + indicateur REC clignotant (appele aussi toutes les 500 ms)."""
        recording = self.rec_file is not None
        self.act_rec.setText("Arrêter" if recording else "Enregistrer")
        self.act_pause.setText("Reprendre" if self.paused else "Figer")
        if recording:
            if self._rec_ui_t0 is None:
                self._rec_ui_t0 = time.monotonic()
                self._rec_blink = False
            self._rec_blink = not self._rec_blink
            dot = "#ff5252" if self._rec_blink else "#5a1e22"
            n = f"{self.rec_count:,}".replace(",", " ")
            self.lbl_rec_ind.setText(
                f"<span style='color:{dot}'>REC</span> "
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
            self.glw.set_badge("Affichage figé" if self.paused else "")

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
                lines.append(f"<span style='color:{color}'>{name}</span>&nbsp; {vals}")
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
    # etat -> (libelle, couleur du texte, fond de la pastille)
    TRIG_STATES = {
        "off": ("Non connecté", "#9aa5b1", "#262c33"),
        "idle": ("Prêt", "#cfd8dc", "#262c33"),
        "nego": ("Négociation…", "#14181d", "#FFF176"),
        "ok": ("Actif", "#14181d", "#81C784"),
        "fail": ("Échec", "#14181d", "#E57373"),
        "released": ("Relâché — 5 V", "#14181d", "#4FC3F7"),
    }
    TRIG_NOTICE_LONG = (
        "Branchez un chargeur compatible sur l'<b>entrée</b> du FNB58. La tension demandée "
        "sort sur le port de <b>sortie</b> : débranchez ce qui ne la supporte pas.<br>"
        "Protocoles pilotables par USB (comme le logiciel officiel) : QC 2.0, QC 3.0, "
        "Huawei FCP, Huawei SCP, Samsung AFC. Le déclenchement USB-PD n'existe pas dans le "
        "protocole USB de l'appareil (seulement depuis son menu).<br>"
        "La réussite est vérifiée en surveillant VBUS ; 3 essais au maximum.")
    TRIG_IDLE_TEXT = "Choisissez un protocole et une tension, puis « Déclencher »."
    TRIG_QSS = """
#trigNotice { background:#2a2418; border:none; border-left:3px solid #FFB74D; border-radius:4px; }
#trigNotice QLabel, #trigNotice QToolButton { background:transparent; color:#FFCC80; }
#trigNotice QToolButton { border:1px solid #6b5a3a; border-radius:4px; padding:1px 8px; }
#trigNotice QToolButton:checked { background:#4a3c22; }
QLabel#trigDetails { color:#cfb48a; background:#201c14; border-radius:4px; padding:6px 8px; }
QPushButton#chip { background:#1e2329; border:1px solid #2f3742; border-radius:10px;
                   padding:1px 9px; min-height:18px; }
QPushButton#chip:hover { border-color:#4FC3F7; }
QPushButton#chip:checked { background:#4FC3F7; color:#14181d; border-color:#4FC3F7; font-weight:600; }
QPushButton#trigGo { background:#c97a10; color:#14181d; font-weight:700; border:none;
                     border-radius:6px; padding:6px 14px; }
QPushButton#trigGo:hover { background:#e08d1c; }
QPushButton#trigGo:disabled { background:#3a3326; color:#7d7360; }
QFrame#livePanel { background:#1a1f25; border:1px solid #2a313a; border-radius:8px; }
QFrame#livePanel QLabel { background:transparent; }
QLabel#muted { color:#8a96a3; font-size:12px; }
QPushButton:disabled { color:#5b6672; }
"""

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

    def _build_trigger_tab(self):
        from PySide6.QtWidgets import QSlider, QStyledItemDelegate, QToolButton
        w = QWidget()
        w.setObjectName("trigTab")
        w.setStyleSheet(self.TRIG_QSS)
        self._trig_page = w
        v = QVBoxLayout(w)
        v.setContentsMargins(8, 8, 8, 6)
        v.setSpacing(6)

        # ---- avertissement compact (details repliables + infobulle)
        notice = QFrame()
        notice.setObjectName("trigNotice")
        nl = QHBoxLayout(notice)
        nl.setContentsMargins(8, 3, 6, 3)
        nl.setSpacing(8)
        warn = QLabel("La tension demandée sort sur le port de <b>sortie</b> du FNB58 : "
                      "débranchez ce qui ne la supporte pas.")
        warn.setToolTip(self.TRIG_NOTICE_LONG)
        warn.setWordWrap(True)
        self.btn_trig_info = QToolButton()
        self.btn_trig_info.setText("Détails")
        self.btn_trig_info.setCheckable(True)
        self.btn_trig_info.setToolTip(self.TRIG_NOTICE_LONG)
        nl.addWidget(warn, 1)
        nl.addWidget(self.btn_trig_info)
        v.addWidget(notice)
        self.lbl_trig_details = QLabel(self.TRIG_NOTICE_LONG)
        self.lbl_trig_details.setObjectName("trigDetails")
        self.lbl_trig_details.setWordWrap(True)
        self.lbl_trig_details.setVisible(False)
        self.btn_trig_info.toggled.connect(self.lbl_trig_details.setVisible)
        v.addWidget(self.lbl_trig_details)

        # ---- declenchement unique (a gauche) + etat / VBUS en direct (a droite)
        top = QHBoxLayout()
        top.setSpacing(8)
        single = QGroupBox("Déclenchement unique")
        g = QGridLayout(single)
        g.setHorizontalSpacing(8)
        g.setVerticalSpacing(6)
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
        chips.setSpacing(6)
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
        self.btn_trig.setObjectName("trigGo")
        self.btn_trig.clicked.connect(self.on_trigger_clicked)
        self.btn_release = QPushButton("Relâcher (retour 5 V)")
        self.btn_release.setToolTip("Toujours disponible : coupe le déclenchement (et le plan en cours)")
        self.btn_release.clicked.connect(self.on_release_clicked)
        g.addWidget(QLabel("Protocole"), 0, 0)
        g.addWidget(self.cb_trig_proto, 0, 1, 1, 2)
        g.addWidget(QLabel("Tension"), 1, 0)
        g.addWidget(self.sp_trig_volt, 1, 1)
        g.addWidget(self.sl_trig_volt, 1, 2)
        g.addLayout(chips, 2, 1, 1, 2)
        btns = QHBoxLayout()
        btns.addWidget(self.btn_trig, 3)
        btns.addWidget(self.btn_release, 2)
        g.addLayout(btns, 3, 0, 1, 3)
        hint = QLabel("VBUS vérifié automatiquement (±5 %) en 4 s, 3 essais max. "
                      "Confirmation demandée au-delà de 5,5 V.")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        g.addWidget(hint, 4, 0, 1, 3, Qt.AlignBottom)
        # details ouverts : ils contiennent deja cette info, on rend la place au plan
        self.btn_trig_info.toggled.connect(lambda on: hint.setVisible(not on))
        g.setColumnStretch(2, 1)
        g.setRowStretch(4, 1)
        top.addWidget(single, 5)

        live = QGroupBox("État et VBUS en direct")
        ll = QVBoxLayout(live)
        ll.setSpacing(4)
        panel = QFrame()
        panel.setObjectName("livePanel")
        pg_ = QGridLayout(panel)
        pg_.setContentsMargins(10, 6, 10, 6)
        pg_.setHorizontalSpacing(12)
        pg_.setVerticalSpacing(0)
        self.lbl_trig_badge = QLabel("")
        self.lbl_trig_badge.setAlignment(Qt.AlignCenter)
        self.lbl_trig_badge.setMinimumWidth(110)
        self.lbl_live_v = QLabel("—")
        self.lbl_live_v.setStyleSheet(f"color:{COLORS['V']};font-size:24px;font-weight:600;"
                                      "font-family:Consolas,monospace;")
        self.lbl_live_tgt = QLabel("Cible : —")
        self.lbl_live_tgt.setStyleSheet("font-family:Consolas,monospace;color:#cfd8dc;")
        self.lbl_live_delta = QLabel("")
        self.lbl_live_delta.setStyleSheet("font-family:Consolas,monospace;")
        cap = QLabel("VBUS mesuré")
        cap.setObjectName("muted")
        pg_.addWidget(cap, 0, 0)
        pg_.addWidget(self.lbl_live_v, 1, 0, 2, 1)
        pg_.addWidget(self.lbl_trig_badge, 0, 1, 1, 1, Qt.AlignRight)
        pg_.addWidget(self.lbl_live_tgt, 1, 1, Qt.AlignRight)
        pg_.addWidget(self.lbl_live_delta, 2, 1, Qt.AlignRight)
        pg_.setColumnStretch(0, 1)
        ll.addWidget(panel)
        self.trig_spark = pg.PlotWidget(background="#14181d", axisItems={"left": FrAxis("left")})
        self.trig_spark.setFixedHeight(74)
        self.trig_spark.setMouseEnabled(False, False)
        self.trig_spark.setMenuEnabled(False)
        self.trig_spark.hideButtons()
        self.trig_spark.hideAxis("bottom")
        self.trig_spark.getAxis("left").setWidth(30)
        self.trig_spark.getAxis("left").enableAutoSIPrefix(False)
        self.trig_spark.showGrid(x=False, y=True, alpha=0.15)
        self.trig_spark.setToolTip("VBUS, 20 dernières secondes (ligne pointillée = cible)")
        self.trig_spark_curve = self.trig_spark.plot(pen=pg.mkPen(COLORS["V"], width=1.4))
        self.trig_spark_tgt = pg.InfiniteLine(angle=0, movable=False,
                                              pen=pg.mkPen("#FFB74D", width=1, style=Qt.DashLine))
        self.trig_spark.addItem(self.trig_spark_tgt, ignoreBounds=True)
        self.trig_spark_tgt.setVisible(False)
        ll.addWidget(self.trig_spark)
        self.lbl_trig = QLabel(self.TRIG_IDLE_TEXT)
        self.lbl_trig.setWordWrap(True)
        self.lbl_trig.setStyleSheet("font-size:13px;font-weight:600;color:#8a96a3;")
        self.lbl_trig.setMinimumHeight(2 * self.lbl_trig.fontMetrics().lineSpacing() + 6)
        self.lbl_trig.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        ll.addWidget(self.lbl_trig)
        ll.addStretch(1)
        top.addWidget(live, 6)
        v.addLayout(top)

        # ---- plan d'etapes
        plan = QGroupBox("Déclenchement intelligent (plan d'étapes)")
        pl = QVBoxLayout(plan)
        pl.setSpacing(6)
        self.plan_table = QTableWidget(0, 3)
        self.plan_table.setHorizontalHeaderLabels(["Protocole", "Tension", "Durée"])
        self.plan_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.plan_table.verticalHeader().setDefaultSectionSize(24)
        self.plan_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.plan_table.setEditTriggers(QTableWidget.DoubleClicked | QTableWidget.EditKeyPressed)
        self.plan_table.setToolTip("Double-clic sur une durée : la modifier.\n"
                                   "Double-clic sur un protocole ou une tension : "
                                   "le recharger dans « Déclenchement unique ».")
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
                return f"{s} s" if s < 60 else f"{s} s  ({fmt_dur(s)})"

        self._plan_dur_delegate = _DurDelegate(self.plan_table)
        self.plan_table.setItemDelegateForColumn(2, self._plan_dur_delegate)
        self.plan_table.cellDoubleClicked.connect(self._plan_load_row)
        self.plan_table.itemChanged.connect(
            lambda it: it.column() == 2 and self._plan_update_total())
        pl.addWidget(self.plan_table, 1)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.sp_step_dur = QSpinBox()
        self.sp_step_dur.setRange(1, 86400)
        self.sp_step_dur.setValue(10)
        self.sp_step_dur.setSuffix(" s")
        self.sp_step_dur.setAccelerated(True)
        row.addWidget(QLabel("Durée"))
        row.addWidget(self.sp_step_dur)
        self.plan_edit_btns = []
        for text, tip, fn in (
                ("Ajouter", "Ajoute au plan le protocole + la tension choisis, avec cette durée",
                 self.plan_add),
                ("Supprimer", "Supprime les étapes sélectionnées", self.plan_del),
                ("Monter", "Monter l'étape", lambda: self.plan_move(-1)),
                ("Descendre", "Descendre l'étape", lambda: self.plan_move(1)),
                ("Vider", "Supprime toutes les étapes", self.plan_clear),
                (None, None, None),
                ("Importer…", "Charger un plan JSON", self.plan_import),
                ("Exporter…", "Enregistrer le plan en JSON", self.plan_export)):
            if text is None:
                row.addStretch(1)
                continue
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(fn)
            row.addWidget(b)
            if text != "Exporter…":
                self.plan_edit_btns.append(b)
            else:
                self.btn_plan_export = b
        pl.addLayout(row)

        row2 = QHBoxLayout()
        row2.setSpacing(6)
        self.btn_plan_start = QPushButton("Démarrer")
        self.btn_plan_pause = QPushButton("Pause")
        self.btn_plan_stop = QPushButton("Arrêter")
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
        self.lbl_plan_total = QLabel("")
        self.lbl_plan_total.setObjectName("muted")
        self.lbl_plan = QLabel("Plan inactif")
        for b in (self.btn_plan_start, self.btn_plan_pause, self.btn_plan_stop):
            row2.addWidget(b)
        row2.addWidget(self.chk_plan_loop)
        row2.addWidget(self.prog_plan, 1)
        pl.addLayout(row2)
        row3 = QHBoxLayout()
        row3.addWidget(self.lbl_plan, 1)
        row3.addWidget(self.lbl_plan_total)
        pl.addLayout(row3)
        v.addWidget(plan, 1)

        self.trig_target = None       # [nom, mV, tentatives, t_envoi, proto, confirme]
        self.trig_active = None       # (nom, mV) apres reussite, jusqu'au relachement
        self.trig_state = "idle"
        self._trig_acq = None
        self._trig_ui_cache = {}
        self.trig_timer = QTimer(self, interval=200, timeout=self._check_trigger)
        self.plan_timer = QTimer(self, singleShot=True, timeout=self._plan_next)
        self.plan_idx = -1
        self.plan_remaining_ms = None
        self._fill_trig_volts(0)
        self._plan_update_total()
        self.trig_ui_timer = QTimer(self, interval=250, timeout=self._trig_tick)
        self.trig_ui_timer.start()
        self._trig_tick()
        return w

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

    def do_trigger(self, proto, mv, confirm=True):
        if not self.connected or not self.acq:
            QMessageBox.warning(self, "Déclenchement", "Aucun appareil connecté.")
            return False
        vals = TRIGGER_PROTOCOLS[proto][1]
        mv = min(vals, key=lambda x: abs(x - int(mv)))       # jamais hors des paliers valides
        assert mv in vals
        if confirm and not self._confirm_voltage(mv):
            return False
        name = TRIGGER_PROTOCOLS[proto][0]
        self.acq.send_trigger(proto, mv)
        self.trig_target = [name, mv, 0, time.monotonic(), proto, False]
        self.trig_active = None
        self.trig_timer.start()
        self._set_trig_state("nego", f"Négociation {name} {fmt_num(mv / 1000, 2)} V…", "#FFF176")
        self.logmsg(f"Déclenchement : {name} {fmt_num(mv / 1000, 2)} V")
        return True

    def on_trigger_clicked(self):
        proto = self.cb_trig_proto.currentIndex()
        self.do_trigger(proto, self.current_trig_mv())

    def _do_release(self):
        if self.acq:
            self.acq.send_release()
        self.trig_timer.stop()
        self.trig_target = None
        self.trig_active = None
        self._set_trig_state("released", "Relâché — retour à 5 V", "#4FC3F7")
        self.logmsg("Déclenchement relâché")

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
        if tries < 2:
            self.trig_target = [name, mv, tries + 1, time.monotonic(), proto, False]
            self.acq.send_trigger(proto, mv)
            self.logmsg(f"Échec ({why}) — nouvel essai {tries + 2}/3")
            self._set_trig_state("nego", f"Négociation {name} {fmt_num(mv / 1000, 2)} V… "
                                         f"(essai {tries + 2}/3 : {why})", "#FFF176")
            return
        self._trigger_finished(False, f"Échec : {name} {fmt_num(mv / 1000, 2)} V ({why}). "
                                      f"Le chargeur supporte-t-il ce protocole ?")

    def _trigger_finished(self, ok, text):
        tgt = self.trig_target
        self.trig_timer.stop()
        self.trig_target = None
        self.trig_active = (tgt[0], tgt[1]) if ok and tgt else None
        self._set_trig_state("ok" if ok else "fail", text, "#81C784" if ok else "#E57373")
        self.logmsg(text)

    def _set_trig_state(self, state, detail=None, color=None):
        self.trig_state = state
        if detail is not None:
            self.lbl_trig.setText(detail)
            self.lbl_trig.setStyleSheet(f"font-size:13px;font-weight:600;color:{color or '#cfd8dc'};")
        if hasattr(self, "trig_ui_timer"):
            self._trig_tick()

    def _ui_set(self, key, fn, val):
        """Applique fn(val) seulement si la valeur a change (evite les re-mises en page)."""
        if self._trig_ui_cache.get(key, object()) != val:
            self._trig_ui_cache[key] = val
            fn(val)

    def _trig_tick(self):
        """Rafraichit l'etat visible (pastille, VBUS en direct, boutons, progression du plan)."""
        if self.acq is not self._trig_acq:             # changement demo <-> appareil
            self._trig_acq = self.acq
            if self.trig_target is None and self.trig_state in ("ok", "released", "fail"):
                self.trig_active = None
                self._set_trig_state("idle", self.TRIG_IDLE_TEXT, "#8a96a3")
                return
        conn = bool(self.connected and self.acq)
        if not conn and self.trig_state == "ok":
            self.trig_active = None
            self.trig_state = "idle"
        state = self.trig_state if conn else "off"
        text, fg, bg = self.TRIG_STATES[state]
        if state == "nego" and self.trig_target:
            text = f"Négociation… {self.trig_target[2] + 1}/3"
        self._ui_set("badge", self.lbl_trig_badge.setText, text)
        self._ui_set("badge_css", self.lbl_trig_badge.setStyleSheet,
                     f"background:{bg};color:{fg};border-radius:9px;padding:1px 12px;font-weight:700;")

        # ---- boutons
        plan_on = self._plan_active()
        paused = self.plan_remaining_ms is not None
        busy = self.trig_target is not None
        if not conn:
            why = "Aucun appareil connecté (branchez le FNB58 ou activez la Démo)"
        elif plan_on:
            why = "Un plan est en cours : arrêtez-le d'abord"
        elif busy:
            why = "Négociation en cours…"
        else:
            why = "Envoie la demande au chargeur branché sur l'entrée"
        self._ui_set("go_en", self.btn_trig.setEnabled, conn and not busy and not plan_on)
        self._ui_set("go_tip", self.btn_trig.setToolTip, why)
        self._ui_set("rel_en", self.btn_release.setEnabled, conn)
        n_rows = self.plan_table.rowCount()
        self._ui_set("pl_start", self.btn_plan_start.setEnabled,
                     conn and n_rows > 0 and (not plan_on or paused))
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
        tgt_mv = (self.trig_target[1] if self.trig_target
                  else self.trig_active[1] if self.trig_active else None)
        self._ui_set("live_v", self.lbl_live_v.setText, "—" if v is None else f"{fmt_num(v, 2)} V")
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
                             "font-family:Consolas,monospace;color:"
                             + ("#81C784" if ok else "#FFB74D" if busy else "#E57373") + ";")
        else:
            self._ui_set("live_t", self.lbl_live_tgt.setText, "Cible  —")
            self._ui_set("live_d", self.lbl_live_delta.setText, "aucun déclenchement actif")
            self._ui_set("live_dc", self.lbl_live_delta.setStyleSheet,
                         "font-family:Consolas,monospace;color:#6b7785;")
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
                pad = max(0.25, 0.08 * (hi - lo))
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
                    it.setData(Qt.BackgroundRole, QColor("#1f3a2a") if cur else None)
                    it.setData(Qt.ForegroundRole, QColor("#81C784") if cur
                               else QColor("#6b7785") if 0 <= idx and r < idx else None)
                    f = it.font()
                    f.setBold(cur)
                    it.setFont(f)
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
        it = QTableWidgetItem(f"{fmt_num(mv / 1000, 2)} V")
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
            self.plan_stop("Plan interrompu (appareil déconnecté)")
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
    OFF_QSS = """
QFrame#offEmpty { background:#1a1f25; border:1px dashed #2f3742; border-radius:10px; }
QFrame#offEmpty QLabel { background:transparent; }
QLabel#offTitle { font-size:16px; font-weight:600; color:#dfe6ec; }
QLabel#muted { color:#8a96a3; font-size:12px; }
QFrame#offTile { background:#1e2329; border-radius:8px; }
QFrame#offTile QLabel { background:transparent; }
QPushButton#offImport { background:#1f6f99; color:#ffffff; font-weight:600; border:none;
                        border-radius:6px; padding:6px 14px; }
QPushButton#offImport:hover { background:#2683b4; }
QPushButton#offImport:disabled { background:#253039; color:#6b7785; }
QPushButton:disabled { color:#5b6672; }
"""
    OFF_TILES = [("dur", "Durée", "#cfd8dc"), ("vmin", "Tension min", COLORS["V"]),
                 ("vmax", "Tension max", COLORS["V"]), ("imax", "Courant max", COLORS["I"]),
                 ("pmax", "Puissance max", COLORS["P"]), ("mah", "Capacité", COLORS["I"]),
                 ("wh", "Énergie", COLORS["P"])]

    def _build_offline_tab(self):
        from PySide6.QtWidgets import QStackedWidget
        w = QWidget()
        w.setObjectName("offTab")
        w.setStyleSheet(self.OFF_QSS)
        self._off_page = w
        v = QVBoxLayout(w)
        v.setContentsMargins(8, 8, 8, 6)
        v.setSpacing(6)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_import = QPushButton("Importer depuis l'appareil")
        self.btn_import.setObjectName("offImport")
        self.btn_import.clicked.connect(self.on_import_clicked)
        self.prog_import = QProgressBar()
        self.prog_import.setRange(0, 100)
        self.prog_import.setValue(0)
        self.prog_import.setMaximumHeight(20)
        self.prog_import.setVisible(False)
        self.lbl_off = QLabel("Aucun enregistrement importé.")
        self.lbl_off.setWordWrap(True)
        self.btn_off_csv = QPushButton("Exporter CSV…")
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
        card.setObjectName("offEmpty")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(24, 18, 24, 18)
        cl.setSpacing(8)
        self.lbl_off_empty_title = QLabel("Aucun enregistrement importé")
        self.lbl_off_empty_title.setObjectName("offTitle")
        cl.addWidget(self.lbl_off_empty_title)
        intro = QLabel("Le FNB58 peut enregistrer une courbe <b>tension + courant</b> dans sa mémoire, "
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
        self.lbl_off_conn = QLabel("")
        self.lbl_off_conn.setWordWrap(True)
        cl.addWidget(self.lbl_off_conn)
        cl.addStretch(1)
        el.addStretch(1)
        el.addWidget(card, 0)
        el.addStretch(2)
        self.off_stack.addWidget(empty)

        # ---- page 1 : resultats (tuiles + courbes + curseur)
        res = QWidget()
        rl = QVBoxLayout(res)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(6)
        tiles = QHBoxLayout()
        tiles.setSpacing(6)
        self.off_tiles = {}
        for key, title, color in self.OFF_TILES:
            f = QFrame()
            f.setObjectName("offTile")
            f.setStyleSheet(f"QFrame#offTile{{border-top:3px solid {color};}}")
            fl = QVBoxLayout(f)
            fl.setContentsMargins(8, 3, 8, 4)
            fl.setSpacing(0)
            t = QLabel(title)
            t.setStyleSheet("color:#9aa5b1;font-size:11px;")
            val = QLabel("—")
            val.setStyleSheet(f"color:{color};font-size:16px;font-weight:600;"
                              "font-family:Consolas,monospace;")
            sub = QLabel("")
            sub.setStyleSheet("color:#6b7785;font-size:11px;")
            fl.addWidget(t)
            fl.addWidget(val)
            fl.addWidget(sub)
            tiles.addWidget(f, 1)
            self.off_tiles[key] = (val, sub)
        rl.addLayout(tiles)
        self.lbl_off_cursor = QLabel("Survolez les courbes pour lire les valeurs · molette = zoom, "
                                     "clic droit > « View All » = vue complète")
        self.lbl_off_cursor.setStyleSheet("font-family:Consolas,monospace;color:#9aa5b1;")
        rl.addWidget(self.lbl_off_cursor)
        self.off_glw = pg.GraphicsLayoutWidget()
        self.off_glw.setBackground("#14181d")
        self.off_curves = {}
        self.off_plots = []
        self.off_vlines = []
        first = None
        specs = (("V", "Tension (V)", COLORS["V"]), ("I", "Courant (A)", COLORS["I"]),
                 ("P", "Puissance (W)", COLORS["P"]))
        for n, (key, label, col) in enumerate(specs):
            p = self.off_glw.addPlot(row=n, col=0, axisItems={"bottom": TimeAxis("bottom"),
                                                              "left": FrAxis("left")})
            p.setLabel("left", label)
            p.showGrid(x=True, y=True, alpha=0.18)
            p.getAxis("left").setWidth(60)
            p.getAxis("left").enableAutoSIPrefix(False)
            p.setDownsampling(auto=True, mode="peak")
            p.setClipToView(True)
            if n < len(specs) - 1:
                p.getAxis("bottom").setStyle(showValues=False)
            if first is None:
                first = p
            else:
                p.setXLink(first)
            self.off_curves[key] = p.plot(pen=pg.mkPen(col, width=1.4))
            vl = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#ffffff55"))
            vl.setVisible(False)
            p.addItem(vl, ignoreBounds=True)
            self.off_vlines.append(vl)
            self.off_plots.append(p)
        self.off_glw.scene().sigMouseMoved.connect(self._off_mouse_moved)
        rl.addWidget(self.off_glw, 1)
        self.off_stack.addWidget(res)

        self.offline = None            # (t, V, I, rate)
        self._off_busy = False
        self._off_acq = None
        self.off_ui_timer = QTimer(self, interval=400, timeout=self._off_tick)
        self.off_ui_timer.start()
        self._off_tick()
        return w

    def _off_status(self, text, color="#cfd8dc"):
        self.lbl_off.setText(text)
        self.lbl_off.setStyleSheet(f"color:{color};")

    def _off_tick(self):
        if self._off_busy and self.acq is not self._off_acq:      # acquisition relancee
            self._off_busy = False
            self.prog_import.setVisible(False)
            self._off_status("Import interrompu (acquisition redémarrée)", "#E57373")
        conn = bool(self.connected and self.acq)
        en = conn and not self._off_busy
        if self.btn_import.isEnabled() != en:
            self.btn_import.setEnabled(en)
        tip = ("Transfert en cours…" if self._off_busy else
               "Lit la courbe stockée dans la mémoire du FNB58" if conn else
               "Aucun appareil connecté : branchez le port PC du FNB58 (ou activez la Démo)")
        if self.btn_import.toolTip() != tip:
            self.btn_import.setToolTip(tip)
        ctext = ("<span style='color:#81C784'>Appareil connecté : prêt à importer.</span>" if conn
                 else "<span style='color:#E57373'>Aucun appareil connecté.</span>")
        if self.lbl_off_conn.text() != ctext:
            self.lbl_off_conn.setText(ctext)
        has = self.offline is not None and not self._off_busy
        if self.btn_off_csv.isEnabled() != has:
            self.btn_off_csv.setEnabled(has)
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
        self._off_status(f"Échec de l'import : {why}", "#E57373")
        self.logmsg(f"Import hors-ligne échoué : {why}")
        self._off_tick()

    def on_rec_done(self, arr, rate):
        self._off_busy = False
        self.prog_import.setVisible(False)
        self._off_tick()
        if len(arr) == 0:
            self._off_status("L'appareil ne contient aucun enregistrement.", "#FFB74D")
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
        tiles = {
            "dur": (fmt_dur(len(arr) * dt), f"{len(arr)} pts · {fmt_num(rate, 2)} éch/s"),
            "vmin": (f"{fmt_num(V.min(), 3)} V", f"moy. {fmt_num(V.mean(), 3)} V"),
            "vmax": (f"{fmt_num(V.max(), 3)} V", f"écart {fmt_num((V.max() - V.min()) * 1000, 0)} mV"),
            "imax": (f"{fmt_num(I.max(), 3)} A", f"moy. {fmt_num(I.mean(), 3)} A"),
            "pmax": (f"{fmt_num(P.max(), 2)} W", f"moy. {fmt_num(P.mean(), 2)} W"),
            "mah": (f"{fmt_num(mah, 1)} mAh", ""),
            "wh": (f"{fmt_num(mwh / 1000, 4)} Wh", f"{fmt_num(mwh, 1)} mWh"),
        }
        for key, (val, sub) in tiles.items():
            self.off_tiles[key][0].setText(val)
            self.off_tiles[key][1].setText(sub)
        self.off_stack.setCurrentIndex(1)
        self._off_status(f"Importé à {datetime.now():%H:%M} : {len(arr)} points, "
                         f"{fmt_dur(len(arr) * dt)}", "#81C784")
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
                self.lbl_off_cursor.setText(
                    f"Curseur  t {fmt_dur(t[k])}   {fmt_num(V[k], 3)} V   {fmt_num(I[k], 3)} A   "
                    f"{fmt_num(V[k] * I[k], 2)} W   (point {k + 1}/{len(t)})")
                self.lbl_off_cursor.setStyleSheet("font-family:Consolas,monospace;color:#cfd8dc;")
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
        self._off_status(f"Exporté : {os.path.basename(path)} ({len(t)} lignes)", "#81C784")
        self.logmsg(f"Enregistrement hors-ligne exporté : {path}")

    STAT_ROWS = [("Tension", "V", "V", 4), ("Courant", "A", "I", 4), ("Puissance", "W", "P", 3),
                 ("D+", "V", "DP", 3), ("D−", "V", "DN", 3), ("Température", "°C", "T", 1)]
    STAT_COLS = ["Minimum", "Maximum", "Moyenne", "Actuel", "Écart (max − min)"]

    def _build_stats_tab(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(10, 8, 10, 8)
        v.setSpacing(8)
        head = QHBoxLayout()
        self.lbl_stats_info = QLabel("Aucune mesure depuis la remise à zéro")
        self.lbl_stats_info.setObjectName("status")
        head.addWidget(self.lbl_stats_info, 1)
        b_copy = QPushButton("Copier le tableau")
        b_copy.setToolTip("Copie le tableau (séparé par des tabulations) pour le coller dans Excel.")
        b_copy.clicked.connect(self._stats_copy)
        b_zero = QPushButton("Remettre à zéro")
        b_zero.setToolTip("Remet à zéro les statistiques et les compteurs mAh / Wh.")
        b_zero.clicked.connect(lambda: (self.reset_counters(True), self._refresh_stats()))
        head.addWidget(b_copy)
        head.addWidget(b_zero)
        v.addLayout(head)

        # colonne 0 = grandeur (pastille de la couleur des courbes), puis les valeurs
        self.stats = QTableWidget(len(self.STAT_ROWS), len(self.STAT_COLS) + 1)
        self.stats.setObjectName("statsTable")
        self.stats.setHorizontalHeaderLabels(["Grandeur"] + self.STAT_COLS)
        self.stats.horizontalHeaderItem(0).setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._stat_items = []
        for r, (name, unit, ck, _) in enumerate(self.STAT_ROWS):
            lab = QLabel(f"<span style='color:{COLORS[ck]};'>&#9646;</span>&nbsp;&nbsp;"
                         f"{name} <span style='color:#9aa5b1;'>({unit})</span>")
            lab.setObjectName("statName")
            self.stats.setCellWidget(r, 0, lab)
            self.stats.setItem(r, 0, QTableWidgetItem(""))
            row = []
            for c in range(len(self.STAT_COLS)):
                it = QTableWidgetItem("—")
                it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if c == 3:
                    it.setForeground(QColor(COLORS[ck]))
                self.stats.setItem(r, c + 1, it)
                row.append(it)
            self._stat_items.append(row)
        hh = self.stats.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.Stretch)
        hh.setSectionResizeMode(0, QHeaderView.Fixed)
        hh.resizeSection(0, 190)
        hh.setDefaultAlignment(Qt.AlignRight | Qt.AlignVCenter)
        vh = self.stats.verticalHeader()
        vh.setSectionResizeMode(QHeaderView.Fixed)
        vh.setDefaultSectionSize(40)
        vh.setVisible(False)
        self.stats.setEditTriggers(QTableWidget.NoEditTriggers)
        self.stats.setAlternatingRowColors(True)
        self.stats.setShowGrid(False)
        self.stats.setFocusPolicy(Qt.NoFocus)
        self.stats.setSelectionMode(QTableWidget.NoSelection)
        self.stats.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.stats.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.stats.setFixedHeight(hh.sizeHint().height() + 40 * len(self.STAT_ROWS) + 4)
        v.addWidget(self.stats)
        note = QLabel("Minimum, maximum et moyenne portent sur toutes les mesures reçues (~100/s) "
                      "depuis la dernière remise à zéro. « Actuel » suit le lissage choisi dans "
                      "Réglages › Affichage.")
        note.setObjectName("hint")
        note.setWordWrap(True)
        v.addWidget(note)
        v.addStretch(1)
        self.stats_page = page
        self._stats_cur = None
        return page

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
        self.lbl_status.setText(text)
        self.lbl_status.setStyleSheet(f"font-weight:600;padding:0 10px;color:{color};")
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
        v = QVBoxLayout(page)
        v.setContentsMargins(10, 8, 10, 8)
        v.setSpacing(8)
        row = QHBoxLayout()
        row.addWidget(QLabel("Afficher"))
        self.cb_log_filter = QComboBox()
        for name, _ in self.LOG_FILTERS:
            self.cb_log_filter.addItem(name)
        self.cb_log_filter.currentIndexChanged.connect(self._log_rebuild)
        row.addWidget(self.cb_log_filter)
        self.lbl_log_count = QLabel("")
        self.lbl_log_count.setObjectName("status")
        row.addWidget(self.lbl_log_count, 1)
        for text, tip, fn in (("Copier", "Copier le journal affiché", self._log_copy),
                              ("Exporter…", "Enregistrer tout le journal dans un fichier texte",
                               self._log_export),
                              ("Effacer", "Vider le journal", self._log_clear)):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(fn)
            row.addWidget(b)
        v.addLayout(row)
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setObjectName("logView")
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
        line = (f"{datetime.now():%H:%M:%S}", str(text))
        # compteur d'alarmes tenu a jour sans reparcourir tout le journal
        if len(self._log_entries) == self._log_entries.maxlen                 and log_level(self._log_entries[0][1])[0] == "alarm":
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
        weight = "font-weight:700;" if bold else ""
        self.log.appendHtml(f'<span style="color:#8d99a6;">{ts}</span>&nbsp;&nbsp;'
                            f'<span style="color:{color};{weight}">{_html.escape(text)}</span>')

    def _log_rebuild(self):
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
        """Icone, aide F1 (bouton « ? » a cote des onglets) et indication de premier lancement."""
        self.setWindowIcon(app_icon())
        self.act_help = QAction("Aide / À propos", self, triggered=self.show_about)
        self.act_help.setShortcut(QKeySequence("F1"))
        self.act_help.setShortcutContext(Qt.ApplicationShortcut)
        self.addAction(self.act_help)

        corner = QWidget()
        corner.setObjectName("tabCorner")
        h = QHBoxLayout(corner)
        h.setContentsMargins(0, 0, 4, 2)
        h.setSpacing(6)
        self.hint_box = QFrame()
        self.hint_box.setObjectName("hintChip")
        hb = QHBoxLayout(self.hint_box)
        hb.setContentsMargins(10, 0, 2, 0)
        hb.setSpacing(4)
        msg = QLabel("Branchez le port <b>PC</b> du FNB58")
        msg.setObjectName("hintText")
        tip = ("<b>Aucun FNB58 détecté.</b><br>Reliez le port USB marqué <b>PC</b> du testeur à "
               "l'ordinateur avec un câble de données. La connexion est automatique, sans pilote "
               "(FNB58, FNB48S, FNB48, C1).<br><br>Pour découvrir le logiciel sans appareil, "
               "essayez le mode <b>Démo</b>. Aide complète : <b>F1</b>.")
        self.hint_box.setToolTip(tip)
        self._hint_tip = tip
        b_demo = QToolButton(text="Essayer la démo")
        b_demo.setObjectName("hintAction")
        b_demo.setCursor(Qt.PointingHandCursor)
        b_demo.clicked.connect(self._hint_demo)
        b_x = QToolButton(text="Masquer")
        b_x.setObjectName("hintClose")
        b_x.setToolTip("Masquer cette indication")
        b_x.setCursor(Qt.PointingHandCursor)
        b_x.clicked.connect(self._hint_dismiss)
        hb.addWidget(msg)
        hb.addWidget(b_demo)
        hb.addWidget(b_x)
        h.addWidget(self.hint_box)
        b_help = QToolButton(text="?")
        b_help.setObjectName("helpButton")
        b_help.setToolTip("Aide, raccourcis et à propos (F1)")
        b_help.setCursor(Qt.PointingHandCursor)
        b_help.clicked.connect(self.show_about)
        h.addWidget(b_help)
        self._hint_parts = (msg, b_demo, b_x, b_help)
        self.tabs.setCornerWidget(corner, Qt.TopRightCorner)
        self._hint_dismissed = False
        self.hint_box.setVisible(False)
        self._hint_timer = QTimer(self, interval=400, timeout=self._hint_refresh)
        self._hint_timer.start()
        self.tabs.currentChanged.connect(
            lambda _: self.tabs.currentWidget() is self.stats_page and self._refresh_stats())

    def _hint_refresh(self):
        absent = not self.connected and not self.act_demo.isChecked()
        show = absent and not self._hint_dismissed
        msg, b_demo, b_x, b_help = self._hint_parts
        # place restante a droite des onglets : on retire le texte, puis la bulle, plutot que
        # de faire defiler les onglets (fenetre etroite, onglets renommes...)
        free = self.tabs.width() - self.tabs.tabBar().sizeHint().width() - b_help.sizeHint().width() - 28
        rest = b_demo.sizeHint().width() + b_x.sizeHint().width() + 20
        msg_ok = rest + msg.sizeHint().width() + 4 <= free
        show = show and rest <= free
        changed = False
        if msg.isHidden() == msg_ok:
            msg.setHidden(not msg_ok)
            changed = True
        if self.hint_box.isHidden() == show:
            self.hint_box.setHidden(not show)
            changed = True
        if changed:
            self.hint_box.adjustSize()
            self.tabs.cornerWidget(Qt.TopRightCorner).adjustSize()
        tip = self._hint_tip if absent else ""
        if self.lbl_status.toolTip() != tip:
            self.lbl_status.setToolTip(tip)

    def _hint_demo(self):
        self.act_demo.setChecked(True)
        self.toggle_demo(True)
        self._hint_refresh()

    def _hint_dismiss(self):
        self._hint_dismissed = True
        self._hint_refresh()

    def _shortcut_rows(self):
        rows = []
        for a in self.findChildren(QAction):
            ks = a.shortcut()
            if ks.isEmpty():
                continue
            name = a.text().replace("&", "").strip()
            keys = ks.toString(QKeySequence.NativeText).replace("Space", "Espace")
            if (keys, name) not in rows:
                rows.append((keys, name))
        rows.append(("Espace", "Figer / reprendre (graphique sélectionné)"))
        rows.sort(key=lambda r: (r[0] != "F1", len(r[0]) > 3, r[0]))
        return rows

    def show_about(self):
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Aide — {APP_NAME}")
        dlg.setWindowIcon(app_icon())
        v = QVBoxLayout(dlg)
        v.setContentsMargins(16, 14, 16, 12)
        v.setSpacing(10)
        head = QHBoxLayout()
        ico = QLabel()
        ico.setPixmap(app_icon().pixmap(56, 56))
        head.addWidget(ico)
        title = QLabel(f"<span style='font-size:19px;font-weight:700;'>{APP_NAME}</span>"
                       f"&nbsp;&nbsp;<span style='color:#9aa5b1;'>version {VERSION}</span><br>"
                       "<span style='color:#b8c2cc;'>Logiciel PC pour testeurs USB FNIRSI "
                       "FNB58 · FNB48S · FNB48 · C1</span>")
        head.addWidget(title, 1)
        v.addLayout(head)
        keys = "".join(f"<tr><td style='padding:2px 14px 2px 0;'><code>{_html.escape(k)}</code></td>"
                       f"<td>{_html.escape(n)}</td></tr>" for k, n in self._shortcut_rows())
        body = QTextBrowser()
        body.setObjectName("aboutText")
        body.setOpenExternalLinks(False)
        body.setHtml(f"""
<h3>Fonctions</h3>
<ul>
<li>Mesure en direct par USB (HID, sans pilote) : tension, courant, puissance, résistance, D+/D−,
température, environ 100 mesures par seconde, reconnexion automatique.</li>
<li>Graphiques temps réel (10 s à toute la session), curseur, axe Y auto, figer l'affichage.</li>
<li>Statistiques min / max / moyenne, compteurs mAh et Wh, session de charge avec fin auto.</li>
<li>Alarmes tension / courant / puissance / température (carte rouge, son, Journal).</li>
<li>Enregistrement CSV en continu, export CSV, capture PNG, format Excel FR.</li>
<li>Déclenchement QC 2.0, QC 3.0, Huawei FCP / SCP, Samsung AFC, avec plan d'étapes.</li>
<li>Import de l'enregistrement hors-ligne de l'appareil.</li>
<li>Estimation du mode de charge d'après VBUS et D+/D− (indicative).</li>
</ul>
<h3>Raccourcis clavier</h3>
<table>{keys}</table>
<h3>Limites connues</h3>
<p>Le <b>déclenchement USB-PD</b> (PD, PPS) et la <b>lecture des messages PD</b> ne sont pas
accessibles par la liaison USB de cet appareil : ils se font seulement depuis le menu du FNB58,
sur son écran. Le « mode de charge » affiché ici est une estimation, pas une lecture du protocole.</p>
<h3>Pour commencer</h3>
<p>Reliez le port USB marqué <b>PC</b> du testeur à l'ordinateur (câble de données). Sans appareil,
le mode <b>Démo</b> génère des mesures simulées.</p>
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
            self.act_rec.setText("Arrêter")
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
            self.act_rec.setText("Enregistrer")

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
        self.act_pause.setText("Reprendre" if on else "Figer")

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
                parts.insert(0, f"<span style='color:#9aa5b1'>t {fmt_t(tx)}</span>")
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
            self.lbl_level.setText("—")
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
            self.lbl_level.setText(level)
            self.lbl_proto.setText("D+/D− : " + proto)

        self.lbl_mah.setText(f"{fmt_num(self.mah, 2)} mAh")
        self.lbl_wh.setText(f"{fmt_num(self.mwh / 1000, 4)} Wh" if self.mwh >= 1000
                            else f"{fmt_num(self.mwh, 2)} mWh")
        self.lbl_dur.setText(fmt_dur(self.acc_time))
        if self.chk_autostop.isChecked() or self.chk_count_only_load.isChecked():
            self.lbl_sess.setText("Session : EN CHARGE" if self.session_active else "Session : en attente")
        else:
            self.lbl_sess.setText("Session : comptage continu")

        if self.tabs.currentWidget() is self.stats_page:
            self._refresh_stats([v, i, p, m[C_DP], m[C_DN], m[C_TEMP]])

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


# Theme sombre. Palette : fond #14181d, surfaces #1a1f25 / #1e2329, bordures #2a313a / #343e4a,
# texte #dfe6ec, texte secondaire #9aa5b1 (contraste >= 6:1 sur le fond), accent #4FC3F7.
# Les etats (focus, survol, desactive) ne changent que les couleurs : aucune taille ne bouge.
DARK_QSS = """
QWidget { background:#14181d; color:#dfe6ec; font-size:13px; }
QLabel, QCheckBox, QRadioButton { background:transparent; }
QLabel:disabled, QCheckBox:disabled { color:#6b7785; }
QLabel#hint { color:#9aa5b1; font-size:12px; }
QLabel#status { color:#b8c2cc; }

QToolTip { background:#232a33; color:#eef2f5; border:1px solid #3a4450; padding:5px 7px; border-radius:4px; }

QGroupBox { border:1px solid #2a313a; border-radius:8px; margin-top:12px; padding:10px 8px 8px 8px; }
QGroupBox::title { subcontrol-origin: margin; left:10px; padding:0 5px; color:#b8c2cc; font-weight:600; }

QToolBar { background:#1a1f25; border:none; border-bottom:1px solid #232a33; spacing:4px; padding:4px; }
QToolBar > .QWidget { background:transparent; }
QToolButton { padding:5px 10px; border-radius:6px; border:1px solid transparent; }
QToolButton:hover { background:#2a313a; }
QToolButton:pressed { background:#323b46; }
QToolButton:focus { border-color:#4FC3F7; }
QToolButton:checked { background:#242a31; border-color:#4FC3F7; }
QToolButton:disabled { color:#5f6b78; }

QPushButton { background:#232a33; border:1px solid #343e4a; border-radius:6px; padding:5px 12px; }
QPushButton:hover { background:#2c3540; border-color:#46525f; }
QPushButton:pressed { background:#1b2129; }
QPushButton:focus { border-color:#4FC3F7; }
QPushButton:disabled { background:#1a1f25; color:#5f6b78; border-color:#262d35; }

QTabWidget::pane { border:1px solid #2a313a; border-radius:6px; top:-1px; }
QTabBar::tab { background:transparent; color:#9aa5b1; padding:7px 16px; border:none;
               border-bottom:2px solid transparent; border-top-left-radius:6px; border-top-right-radius:6px; }
QTabBar::tab:hover:!selected { background:#1a1f25; color:#dfe6ec; }
QTabBar::tab:selected { background:#222930; color:#ffffff; border-bottom:2px solid #4FC3F7; }
QTabBar::tab:focus { color:#ffffff; }

QComboBox, QAbstractSpinBox, QLineEdit { background:#1e2329; border:1px solid #343e4a; border-radius:5px;
               padding:3px 6px; selection-background-color:#24506a; selection-color:#ffffff; }
QComboBox:hover, QAbstractSpinBox:hover, QLineEdit:hover { border-color:#46525f; }
QComboBox:focus, QComboBox:on, QAbstractSpinBox:focus, QLineEdit:focus { border-color:#4FC3F7; }
QComboBox:disabled, QAbstractSpinBox:disabled, QLineEdit:disabled { background:#191d22; color:#5f6b78; border-color:#262d35; }
QComboBox { padding-right:24px; }
QComboBox::drop-down { subcontrol-origin:padding; subcontrol-position:center right; width:22px; border:none; }
QComboBox::down-arrow { image:url("@UI@/down.svg"); width:12px; height:12px; }
QComboBox::down-arrow:disabled { image:url("@UI@/down_off.svg"); }
QComboBox QAbstractItemView { background:#1e2329; color:#dfe6ec; border:1px solid #3a4450; padding:2px;
               outline:0; selection-background-color:#24506a; selection-color:#ffffff; }
QAbstractSpinBox { padding-right:22px; }
QAbstractSpinBox::up-button, QAbstractSpinBox::down-button { subcontrol-origin:border; width:20px;
               background:#232a33; border-left:1px solid #343e4a; }
QAbstractSpinBox::up-button { subcontrol-position:top right; border-top-right-radius:5px; }
QAbstractSpinBox::down-button { subcontrol-position:bottom right; border-bottom-right-radius:5px; }
QAbstractSpinBox::up-button:hover, QAbstractSpinBox::down-button:hover { background:#2f3843; }
QAbstractSpinBox::up-button:pressed, QAbstractSpinBox::down-button:pressed { background:#1b2129; }
QAbstractSpinBox::up-arrow { image:url("@UI@/up.svg"); width:10px; height:10px; }
QAbstractSpinBox::down-arrow { image:url("@UI@/down.svg"); width:10px; height:10px; }
QAbstractSpinBox::up-arrow:disabled, QAbstractSpinBox::up-arrow:off { image:url("@UI@/up_off.svg"); }
QAbstractSpinBox::down-arrow:disabled, QAbstractSpinBox::down-arrow:off { image:url("@UI@/down_off.svg"); }

QCheckBox { spacing:7px; }
QCheckBox::indicator { width:15px; height:15px; border:1px solid #5b6672; border-radius:3px; background:#1e2329; }
QCheckBox::indicator:hover { border-color:#8a96a3; }
QCheckBox:focus { color:#ffffff; }
QCheckBox::indicator:focus { border-color:#4FC3F7; }
QCheckBox::indicator:checked { background:#4FC3F7; border-color:#4FC3F7; image:url("@UI@/check.svg"); }
QCheckBox::indicator:disabled { background:#2a313a; border-color:#3a4450; }
QCheckBox::indicator:checked:disabled { background:#3d6578; border-color:#3d6578; }

QProgressBar { background:#1e2329; border:1px solid #343e4a; border-radius:5px; text-align:center;
               color:#eef2f5; min-height:18px; }
QProgressBar::chunk { background:#1f6f99; border-radius:4px; }

QTableView { background:#171c22; alternate-background-color:#1b2128; gridline-color:#262d35;
             border:1px solid #2a313a; border-radius:6px; selection-background-color:#24506a; selection-color:#ffffff; }
QHeaderView { background:#1e2329; border:none; }
QHeaderView::section { background:#1e2329; color:#9aa5b1; padding:5px 8px; border:none;
             border-bottom:1px solid #2a313a; }
QHeaderView::section:vertical { border-bottom:none; border-right:1px solid #2a313a; }
QTableCornerButton::section { background:#1e2329; border:none; border-bottom:1px solid #2a313a; }
QTableWidget#statsTable { font-family:Consolas,monospace; font-size:15px; }
QTableWidget#statsTable QHeaderView::section { font-family:"Segoe UI"; font-size:13px; padding:5px 12px; }
QLabel#statName { font-family:"Segoe UI"; font-size:13px; padding-left:12px; color:#dfe6ec; }

QPlainTextEdit, QTextBrowser { background:#101418; border:1px solid #2a313a; border-radius:6px;
             selection-background-color:#24506a; selection-color:#ffffff; }
QPlainTextEdit { font-family:Consolas,monospace; }
QPlainTextEdit:focus, QTextBrowser:focus { border-color:#3b5566; }
QTextBrowser { padding:4px 8px; }

QScrollBar:vertical { background:transparent; width:11px; margin:2px; }
QScrollBar:horizontal { background:transparent; height:11px; margin:2px; }
QScrollBar::handle:vertical { background:#3a4450; border-radius:3px; min-height:28px; }
QScrollBar::handle:horizontal { background:#3a4450; border-radius:3px; min-width:28px; }
QScrollBar::handle:hover { background:#52606e; }
QScrollBar::handle:pressed { background:#64748a; }
QScrollBar::add-line, QScrollBar::sub-line { width:0; height:0; border:none; background:none; }
QScrollBar::add-page, QScrollBar::sub-page { background:none; }

QMenu { background:#1e2329; border:1px solid #3a4450; padding:4px; }
QMenu::item { padding:5px 22px 5px 14px; border-radius:4px; }
QMenu::item:selected { background:#24506a; }
QMenu::item:disabled { color:#5f6b78; }
QMenu::separator { height:1px; background:#2a313a; margin:4px 8px; }

QStatusBar { background:#1a1f25; color:#81C784; border-top:1px solid #232a33; }
QDialog, QMessageBox { background:#171c22; }

QWidget#tabCorner { background:transparent; }
QFrame#hintChip { background:#2a2516; border:1px solid #6b5a2a; border-radius:6px; }
QLabel#hintText { color:#ffe0a3; }
QToolButton#hintAction { color:#4FC3F7; font-weight:600; padding:2px 8px; }
QToolButton#hintAction:hover { background:#3a3320; }
QToolButton#hintClose { color:#c9b98f; padding:2px 6px; }
QToolButton#hintClose:hover { background:#3a3320; color:#ffffff; }
QToolButton#helpButton { background:#232a33; border:1px solid #343e4a; border-radius:13px; min-width:16px;
             font-weight:700; color:#b8c2cc; padding:2px 6px; }
QToolButton#helpButton:hover { background:#2c3540; color:#ffffff; border-color:#4FC3F7; }
""".replace("@UI@", _ui_assets())


def main():
    pg.setConfigOptions(antialias=False, foreground="#b0bec5")
    if sys.platform == "win32":       # icone propre dans la barre des taches (et pas celle de Python)
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("leonseg.FNB58Studio")
        except Exception:  # noqa: BLE001
            pass
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setWindowIcon(app_icon())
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
