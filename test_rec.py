import os, sys, csv
os.environ["QT_QPA_PLATFORM"]="offscreen"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fnb58_studio as fs
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
from PySide6.QtCore import QTimer
out=os.path.abspath("test_out"); os.makedirs(out, exist_ok=True)
paths=iter([os.path.join(out,"rec1s.csv"), os.path.join(out,"exp.csv")])
QFileDialog.getSaveFileName=staticmethod(lambda *a, **k: (next(paths), "Moyennes 1 s, toute la session (*.csv)"))
app=QApplication([]); w=fs.Main(); w.act_demo.setChecked(True); w.toggle_demo(True)
w.chk_autostop.setChecked(True); w.sp_stop_s.setValue(2); w.chk_stop_rec.setChecked(True)
def start(): w.act_rec.setChecked(True); w.toggle_record(True)
def finish():
    w.export_csv()
    print("log:\n"+w.log.toPlainText())
    w.close(); app.quit()
QTimer.singleShot(500,start); QTimer.singleShot(80000,finish)
app.exec()
for f in ("rec1s.csv","exp.csv"):
    rows=list(csv.reader(open(os.path.join(out,f),encoding="utf-8-sig"),delimiter=";"))
    print(f,len(rows),rows[0][:4],rows[1][:5],rows[-1][:5])
