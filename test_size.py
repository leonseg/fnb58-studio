import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fnb58_studio as fs
fs.hid.enumerate = lambda *a, **k: []
import pyqtgraph as pg
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QTimer
pg.setConfigOptions(antialias=False, foreground="#b0bec5")
app=QApplication([]); app.setStyle("Fusion"); app.setStyleSheet(fs.DARK_QSS)
w=fs.Main(); w.show(); w.showMaximized()
w.act_demo.setChecked(True); w.toggle_demo(True)
def shot(i): w.tabs.setCurrentIndex(i); w.grab().save(f"size_tab{i}.png")
QTimer.singleShot(3000,lambda: shot(0)); QTimer.singleShot(3500,lambda: shot(2)); QTimer.singleShot(3700,lambda: shot(4))
QTimer.singleShot(4000,lambda: (print(w.size()), w.close(), app.quit()))
app.exec()
