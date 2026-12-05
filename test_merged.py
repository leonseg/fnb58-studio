import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fnb58_studio as fs
fs.hid.enumerate = lambda *a, **k: []
import pyqtgraph as pg
from PySide6.QtWidgets import QApplication, QMessageBox
from PySide6.QtCore import QTimer
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
pg.setConfigOptions(antialias=False, foreground="#b0bec5")
app=QApplication([]); app.setStyle("Fusion"); app.setStyleSheet(fs.DARK_QSS)
w=fs.Main(); w.show(); w.showMaximized()
os.makedirs("merged", exist_ok=True)
def shot(i): w.tabs.setCurrentIndex(i); app.processEvents(); w.grab().save(f"merged/tab{i}.png")
def s0(): shot(0); w.grab().save("merged/disconnected.png"); w.act_demo.setChecked(True); w.toggle_demo(True)
def s1(): w.tabs.setCurrentIndex(2); w.cb_trig_proto.setCurrentIndex(0); w.set_trig_mv(9000); w.on_trigger_clicked()
def s2(): print("trig:", w.lbl_trig.text()); shot(2); w.tabs.setCurrentIndex(3); w.on_import_clicked()
def s3():
    shot(3); shot(1); shot(4); shot(5); shot(0)
    w.act_rec  # exists
    print("tabs:", [w.tabs.tabText(i) for i in range(w.tabs.count())])
    print(w.log.toPlainText()[-600:]); w.close(); app.quit()
QTimer.singleShot(1500,s0); QTimer.singleShot(4000,s1); QTimer.singleShot(8000,s2); QTimer.singleShot(11000,s3)
app.exec()
