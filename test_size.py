import os, sys, tempfile
os.environ["FNB58_NO_USB"] = "1"          # jamais d'acces USB pendant les tests
os.environ.setdefault("FNB58_SETTINGS", os.path.join(tempfile.mkdtemp(), "test.ini"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fnb58_studio as fs
fs.hid.enumerate = lambda *a, **k: []
from PySide6.QtCore import QTimer
app=fs.setup_app([])
w=fs.Main(no_usb=True); w.show(); w.showMaximized()
w.act_demo.setChecked(True); w.toggle_demo(True)
def shot(i): w.tabs.setCurrentIndex(i); w.grab().save(f"size_tab{i}.png")
QTimer.singleShot(3000,lambda: shot(0)); QTimer.singleShot(3500,lambda: shot(2)); QTimer.singleShot(3700,lambda: shot(4))
QTimer.singleShot(4000,lambda: (print(w.size()), w.close(), app.quit()))
app.exec()
