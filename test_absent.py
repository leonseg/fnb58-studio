import os, sys
os.environ["QT_QPA_PLATFORM"]="offscreen"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fnb58_studio as fs
fs.hid.enumerate = lambda *a, **k: []
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QTimer
app=QApplication([]); w=fs.Main()
def fin():
    print("status:", w.lbl_status.text()); print("V:", w.c_v.v.text()); print(w.log.toPlainText()); w.close(); app.quit()
QTimer.singleShot(3000, fin); app.exec()
