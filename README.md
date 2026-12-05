# FNB58 Studio

Logiciel Windows pour le testeur USB FNIRSI FNB58 (compatible FNB48S, FNB48, C1).

- Lecture HID directe (pas de pilote), ~100 mesures/s, contrôle CRC, reconnexion auto
- Tension, courant, puissance, résistance, D+/D−, température
- Graphiques temps réel (10 s → tout), curseur, axe Y auto, figer
- mAh / Wh, durée, min/max/moyenne
- Session de charge : seuil de courant, fin de charge auto, arrêt de l'enregistrement
- Alarmes V max/min, I max, P max, température (son + carte rouge)
- Enregistrement CSV (100/s, 10/s, 1/s, 1/10 s), format Excel FR
- Export CSV, capture PNG, mode démo, réglages mémorisés
- Estimation du mode de charge (niveau VBUS + signature D+/D−)

Build : `python -m PyInstaller --onefile --windowed --name FNB58Studio --hidden-import hid --hidden-import PySide6.QtOpenGL --hidden-import PySide6.QtOpenGLWidgets fnb58_studio.py`
