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
QMessageBox.warning = staticmethod(lambda *a, **k: QMessageBox.Ok)   # jamais de boite bloquante
OUT = os.path.join(ROOT, "design_shots", THEME)
os.makedirs(OUT, exist_ok=True)
problems = []

app = fs.setup_app([])
w = fs.Main(no_usb=True)
assert w.acq.no_usb, "l'acquisition doit etre en mode --no-usb"
w.show()
w.showMaximized()


def shot(name):
    w._flash_timer.stop()                # messages temporaires des verifications : hors capture
    w.lbl_flash.setText("")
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


def expect(cond, msg):
    if not cond:
        problems.append(msg)


def journal():
    return "\n".join(t for _, t in w._log_entries)


def s0():
    shot("0_sans_appareil")
    check_scroll("sans appareil")
    if not w.btn_try_demo.isVisible():
        problems.append("« Essayer la démo » absent sans appareil")
    # classification USB-PD (fonction pure)
    for v, key, label, nom in ((0.0, "none", "Pas de VBUS", None), (0.3, "none", "Pas de VBUS", None),
                               (5.04, "5v", "5 V (par défaut)", 5000), (9.1, "fixed", "PD fixe 9 V", 9000),
                               (19.2, "fixed", "PD fixe 20 V", 20000), (20.0, "fixed", "PD fixe 20 V", 20000),
                               (7.3, "pps", "PPS / AVS ≈ 7,30 V", 7300), (47.0, "fixed", "PD fixe 48 V", 48000)):
        got = fs.pd_level(v)
        expect(got == (key, label, nom), f"pd_level({v}) = {got}, attendu {(key, label, nom)}")
    # mode par defaut : USB-PD, case PC cachee, plan desactive, rien d'envoyable
    expect(w.cb_trig_mode.currentIndex() == 0, "mode par défaut ≠ USB-PD")
    expect(w.trig_stack.currentIndex() == 0, "page USB-PD non affichée par défaut")
    expect(w.trig_single_box.title() == "USB-PD — menu du FNB58", "titre du groupe USB-PD")
    expect(not w.plan_box.isEnabled(), "plan actif en mode USB-PD")
    expect(not w.act_plan_import.isEnabled() and not w.act_plan_export.isEnabled(),
           "menu Fichier › plan actif en mode USB-PD / plan vide")
    expect(not w.do_trigger(0, 9000, confirm=False), "do_trigger accepté sans appareil / en mode PD")
    w._hint_demo()


def s0b():
    """Mode USB-PD avec la demo : detection 0 / 5 / 9 / 20 / 7,3 V sur le panneau en direct."""
    w.tabs.setCurrentIndex(2)
    real = w._vbus_now
    out = {}
    for v in (None, 0.0, 5.02, 9.05, 20.01, 7.31):
        w._vbus_now = (lambda x=v: x)
        w._trig_tick()
        out[v] = (w.lbl_pd_level.text(), w.lbl_trig_badge.text(), w.lbl_live_tgt.text(), w.lbl_pd_note.text())
    w._vbus_now = real
    del w._vbus_now                     # retour a la methode de la classe
    expect(out[None][0] == "—", f"PD sans mesure : {out[None]}")
    expect(out[0.0][0] == "Pas de VBUS" and out[0.0][1] == "Pas de VBUS"
           and "aucune tension tant que rien ne la demande" in out[0.0][3], f"PD 0 V : {out[0.0]}")
    expect(out[5.02][0] == "5 V (par défaut)" and out[5.02][1] == "5 V"
           and out[5.02][2] == "Cible  5,00 V", f"PD 5 V : {out[5.02]}")
    expect(out[9.05][0] == "PD fixe 9 V" and out[9.05][1] == "PD 9 V", f"PD 9 V : {out[9.05]}")
    expect(out[20.01][0] == "PD fixe 20 V" and out[20.01][1] == "PD 20 V"
           and out[20.01][2] == "Cible  20,00 V", f"PD 20 V : {out[20.01]}")
    expect(out[7.31][0] == "PPS / AVS ≈ 7,31 V" and out[7.31][1] == "PPS 7,3 V", f"PD 7,3 V : {out[7.31]}")
    print("PD :", {k: v[:2] for k, v in out.items()})
    # tension reelle de la demo : 20 V (simulation d'un menu PD regle a 20 V)
    w.acq.send_trigger(0, 20000)


def s0c():
    expect(w.lbl_pd_level.text() == "PD fixe 20 V", f"demo 20 V : {w.lbl_pd_level.text()!r}")
    expect(w.lbl_trig_badge.text() == "PD 20 V", f"pastille : {w.lbl_trig_badge.text()!r}")
    expect("USB-PD : 20 V détecté" in journal(), "journal : « USB-PD : 20 V détecté » absent (anti-rebond)")
    expect("20 V" in w.lbl_trig_sb.text(), f"barre d'état PD : {w.lbl_trig_sb.text()!r}")
    shot("2a_declenchement_pd")
    check_scroll("declenchement PD")
    w.btn_trig_info.setChecked(True)
    shot("2b_declenchement_pd_details")
    check_scroll("declenchement PD details")
    w.btn_trig_info.setChecked(False)
    w.acq.send_release()


def s1():
    # mode PC : boutons bloques tant que l'envoi n'est pas autorise
    calls = []
    orig = w.acq.send_trigger
    w.acq.send_trigger = lambda *a: calls.append(a)
    w.cb_trig_mode.setCurrentIndex(1)
    app.processEvents()
    w._trig_tick()
    expect(w.trig_stack.currentIndex() == 1 and w.chk_trig_pc.isVisible() and w.plan_box.isEnabled(),
           "mode PC : page / case / plan")
    expect(w.trig_single_box.title() == "Déclenchement depuis le PC", "titre du groupe PC")
    expect(not w.btn_trig.isEnabled(), "Déclencher actif sans la case")
    expect("Cochez" in w.btn_trig.toolTip(), f"infobulle Déclencher : {w.btn_trig.toolTip()!r}")
    expect(w.lbl_trig.text() == w.TRIG_PC_LOCKED_TEXT, f"texte mode PC verrouillé : {w.lbl_trig.text()!r}")
    w.cb_trig_proto.setCurrentIndex(0)
    w.set_trig_mv(9000)
    w.plan_add()
    w.set_trig_mv(12000)
    w.plan_add()
    w._trig_tick()
    expect(not w.btn_plan_start.isEnabled(), "Démarrer (plan) actif sans la case")
    expect(not w.do_trigger(0, 9000, confirm=False), "do_trigger accepté sans la case")
    w.plan_start()
    expect(not w._plan_active(), "plan démarré sans la case")
    expect(not calls, f"commande envoyée sans la case : {calls}")
    # refus de l'avertissement : la case reste decochee
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.No)
    w.chk_trig_pc.setChecked(True)
    expect(not w.chk_trig_pc.isChecked(), "case cochée malgré le refus")
    expect("laissé désactivé (avertissement non accepté)" in journal(), "refus non journalisé")
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
    w.chk_trig_pc.setChecked(True)
    expect(w.chk_trig_pc.isChecked(), "case non cochée après acceptation")
    expect("autorisé pour cette session" in journal(), "acceptation non journalisée")
    w._trig_tick()
    expect(w.btn_trig.isEnabled() and w.btn_plan_start.isEnabled(), "boutons inactifs après acceptation")
    w.acq.send_trigger = orig
    w.on_trigger_clicked()


def s2():
    print("declenchement :", w.lbl_trig.text(), "| barre d'etat :", w.lbl_trig_sb.text())
    shot("2_declenchement")
    check_scroll("declenchement")
    if w.plan_table.viewport().height() < 2 * 24:
        problems.append(f"plan : moins de 2 lignes visibles ({w.plan_table.viewport().height()} px)")
    w.btn_trig_info.setChecked(True)
    app.processEvents()
    check_scroll("declenchement details")
    if w.plan_table.viewport().height() < 2 * 24:
        problems.append(f"plan (détails ouverts) : moins de 2 lignes ({w.plan_table.viewport().height()} px)")
    shot("2c_declenchement_pc_details")
    w.btn_trig_info.setChecked(False)
    w.on_release_clicked()
    expect(w.lbl_trig.text() == "Relâché", f"libellé relâché : {w.lbl_trig.text()!r}")


def s2b():
    expect(w.lbl_trig.text().startswith("Relâché — VBUS mesuré ") and "5 V" not in w.btn_release.text(),
           f"libellé 1,5 s après relâchement : {w.lbl_trig.text()!r}")
    print("relachement :", w.lbl_trig.text())
    expect("retour" not in w.act_release.text(), "menu Relâcher : texte périmé")
    # decocher la case : boutons a nouveau bloques
    w.chk_trig_pc.setChecked(False)
    w._trig_tick()
    expect(not w.btn_trig.isEnabled(), "Déclencher actif après décochage")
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


for t, fn in ((1500, s0), (3500, s0b), (6000, s0c), (7500, s1), (11500, s2), (13300, s2b),
              (15500, s3), (17500, s4), (19500, s5)):
    QTimer.singleShot(t, fn)
app.exec()
