import os, sys
os.environ["QT_QPA_PLATFORM"]="offscreen"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fnb58_studio as fs
fs.hid.enumerate = lambda *a, **k: []  # jamais de vrai USB
from PySide6.QtWidgets import QApplication, QMessageBox
from PySide6.QtCore import QTimer
QMessageBox.question=staticmethod(lambda *a, **k: QMessageBox.Yes)
app=QApplication([]); w=fs.Main(); w.act_demo.setChecked(True); w.toggle_demo(True)
steps=[]
def t1():
    w.cb_trig_proto.setCurrentIndex(0); w.set_trig_mv(12000)  # QC2 12V
    w.on_trigger_clicked()
def t2():
    print("trigger:", w.lbl_trig.text()); w.on_import_clicked()
def t3():
    print("offline:", w.lbl_off.text().replace("\n"," | "))
    w.cb_trig_proto.setCurrentIndex(1); w.set_trig_mv(3600); w.sp_step_dur.setValue(2); w.plan_add()
    w.cb_trig_proto.setCurrentIndex(3); w.set_trig_mv(5000); w.plan_add()
    w.plan_start()
def t4():
    print("plan:", w.lbl_plan.text()); 
    w.tabs.setCurrentIndex(2); w.grab().save("v11_trigger.png")
    w.tabs.setCurrentIndex(3); w.grab().save("v11_offline.png")
    print(w.log.toPlainText()); w.close(); app.quit()
QTimer.singleShot(1500,t1); QTimer.singleShot(4000,t2); QTimer.singleShot(6000,t3); QTimer.singleShot(11500,t4)
app.exec()
