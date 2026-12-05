import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fnb58_studio as fs
import pyqtgraph as pg
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QTimer
pg.setConfigOptions(antialias=False, foreground="#b0bec5")
app=QApplication([]); app.setStyle("Fusion"); app.setStyleSheet(fs.DARK_QSS)
w=fs.Main(); w.show()
def a1():
    print("status:", w.lbl_status.text()); w.tabs.setCurrentIndex(3); w.on_import_clicked()
def a2():
    print("offline:", w.lbl_off.text()); w.grab().save("real_offline.png")
    w.tabs.setCurrentIndex(2); w.cb_trig_proto.setCurrentIndex(0); w.cb_trig_volt.setCurrentIndex(0)
    w.on_trigger_clicked()
def a3():
    print("trigger:", w.lbl_trig.text()); w.grab().save("real_trigger.png")
    w.on_release_clicked()
def a4():
    print(w.log.toPlainText()); w.close(); app.quit()
QTimer.singleShot(3000,a1); QTimer.singleShot(7000,a2); QTimer.singleShot(14500,a3); QTimer.singleShot(16000,a4)
app.exec()
