"""Genere mac/fnb58.icns (icone de l'app Mac) a partir de l'icone dessinee en code. macOS seulement."""
import os
import subprocess
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from PySide6.QtGui import QGuiApplication  # noqa: E402
import fnb58_studio as fs  # noqa: E402

app = QGuiApplication([])
iconset = os.path.join(ROOT, "mac", "fnb58.iconset")
os.makedirs(iconset, exist_ok=True)
for base in (16, 32, 128, 256, 512):
    fs.app_icon_image(base).save(os.path.join(iconset, f"icon_{base}x{base}.png"))
    fs.app_icon_image(base * 2).save(os.path.join(iconset, f"icon_{base}x{base}@2x.png"))
out = os.path.join(ROOT, "mac", "fnb58.icns")
subprocess.run(["iconutil", "-c", "icns", iconset, "-o", out], check=True)
print(out)
