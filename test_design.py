"""Test de l'interface (sans USB) : captures de chaque onglet + controles automatiques.

usage : python test_design.py [dark|light|system] [--toggle]
Ne touche jamais l'appareil (FNB58_NO_USB + hid.enumerate neutralise) ni les reglages reels
(FNB58_SETTINGS vers un .ini temporaire). Captures dans design_shots/<theme>/.
"""
import os
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
THEME = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else "dark"
os.environ["FNB58_NO_USB"] = "1"
os.environ["FNB58_THEME"] = THEME
os.environ["FNB58_SETTINGS"] = os.path.join(tempfile.mkdtemp(), "fnb58_test.ini")
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import fnb58_studio as fs  # noqa: E402

fs.hid.enumerate = lambda *a, **k: []          # ceinture et bretelles : jamais d'enumeration HID
from PySide6.QtCore import QTimer, Qt  # noqa: E402
from PySide6.QtGui import QFontMetricsF  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QMessageBox, QAbstractScrollArea, QDoubleSpinBox  # noqa: E402

QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
OUT = os.path.join(ROOT, "design_shots", THEME)
os.makedirs(OUT, exist_ok=True)
problems = []

app = fs.setup_app([])
w = fs.Main(no_usb=True)
assert w.acq.no_usb, "l'acquisition doit etre en mode --no-usb"
w.show()
w.showMaximized()


def shot(name):
    app.processEvents()
    w.grab().save(os.path.join(OUT, f"{name}.png"))


def check_scroll(tag):
    for sa in w.findChildren(QAbstractScrollArea):
        if not sa.isVisible() or sa is w.log or sa.objectName() == "aboutText":
            continue
        if sa is w.plan_table:
            continue
        if sa.verticalScrollBar().isVisible():
            problems.append(f"{tag}: barre de defilement visible sur {type(sa).__name__} "
                            f"{sa.objectName()!r}")


def s0():
    shot("0_sans_appareil")
    check_scroll("sans appareil")
    if not w.btn_try_demo.isVisible():
        problems.append("« Essayer la démo » absent sans appareil")
    w._hint_demo()


def s1():
    w.tabs.setCurrentIndex(2)
    w.cb_trig_proto.setCurrentIndex(0)
    w.set_trig_mv(9000)
    w.on_trigger_clicked()
    w.plan_add()
    w.set_trig_mv(12000)
    w.plan_add()


def s2():
    print("declenchement :", w.lbl_trig.text(), "| barre d'etat :", w.lbl_trig_sb.text())
    shot("2_declenchement")
    check_scroll("declenchement")
    if w.plan_table.viewport().height() < 2 * 24:
        problems.append(f"plan : moins de 2 lignes visibles ({w.plan_table.viewport().height()} px)")
    w.tabs.setCurrentIndex(3)
    w.on_import_clicked()


def s3():
    names = {0: "0_graphiques", 1: "1_statistiques", 3: "3_hors_ligne", 4: "4_reglages", 5: "5_journal"}
    for i, n in names.items():
        w.tabs.setCurrentIndex(i)
        shot(n)
        check_scroll(n)
    # alarme : seuil bas pour voir l'etat sobre
    w.alarms["vmax"][0].setChecked(True)
    w.alarms["vmax"][1].setValue(1.0)
    w.tabs.setCurrentIndex(0)


def s4():
    shot("6_alarme")
    w.alarms["vmax"][0].setChecked(False)
    w.act_pause.trigger()
    shot("7_fige")
    w.act_pause.trigger()
    # clavier : Espace sur une case qui a le focus la coche (ne fige pas)
    cb = w.chk_beep
    w.tabs.setCurrentWidget(w.settings_page)
    app.processEvents()
    cb.setFocus()
    before, paused = cb.isChecked(), w.paused
    QTest.keyClick(cb, Qt.Key_Space)
    if cb.isChecked() == before or w.paused != paused:
        problems.append("Espace sur une case cochable : mauvais comportement")
    # Ctrl+Z dans un champ : pas de remise a zero des compteurs
    mah = w.mah
    sp = w.findChildren(QDoubleSpinBox)[0]
    sp.setFocus()
    QTest.keyClick(sp, Qt.Key_Z, Qt.ControlModifier)
    if w.mah < mah:
        problems.append("Ctrl+Z a remis les compteurs a zero")
    # chiffres tabulaires
    for f, tag in ((w.c_v.v.font(), "mesure"), (w.stats.font(), "tableau")):
        fm = QFontMetricsF(f)
        if abs(fm.horizontalAdvance("1111") - fm.horizontalAdvance("0000")) > 0.01:
            problems.append(f"tnum inactif ({tag})")
    # icones : toutes presentes et non vides
    for obj, name, color in w._icon_specs:
        if not os.path.exists(fs.res_path("icons", f"ic_fluent_{name}.svg")):
            problems.append(f"icone manquante : {name}")
    img = fs.make_icon("record_20_regular").pixmap(16, 16).toImage()
    if not any(img.pixelColor(x, y).alpha() for x in range(16) for y in range(16)):
        problems.append("icone rendue vide (QtSvg ?)")
    # aide F1 : capture du dialogue sans bloquer la boucle
    def fake_exec(dlg):
        dlg.show()
        app.processEvents()
        dlg.grab().save(os.path.join(OUT, "9_aide.png"))
        dlg.close()
    fs.QDialog.exec = fake_exec
    w.act_help.trigger()
    if "--toggle" in sys.argv:
        w.set_theme_pref("light" if fs.T["name"] == "dark" else "dark")
        w.tabs.setCurrentIndex(0)


def s5():
    if "--toggle" in sys.argv:
        shot("8_bascule_theme")
    print("titre :", w.windowTitle(), "| taille :", w.size().width(), "x", w.size().height())
    print("statut :", w.lbl_status.text(), "|", w.lbl_rate.text())
    print("PROBLEMES :" if problems else "aucun probleme detecte", *problems, sep="\n  ")
    w.close()
    app.quit()


for t, fn in ((1500, s0), (4000, s1), (8500, s2), (11500, s3), (13500, s4), (15500, s5)):
    QTimer.singleShot(t, fn)
app.exec()
