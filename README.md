# FNB58 Studio

Logiciel Windows et macOS pour le testeur USB FNIRSI FNB58 (compatible FNB48S, FNB48, C1).

- Lecture HID directe (pas de pilote), ~100 mesures/s, contrôle CRC, reconnexion auto
- Tension, courant, puissance, résistance, D+/D−, température (chiffres tabulaires, virgule décimale)
- Graphiques temps réel (10 s à tout), curseur, axe Y auto, figer (Ctrl+Espace, ou Espace sur le graphique)
- mAh / Wh, durée, min/max/moyenne (onglet Statistiques, copiable vers Excel)
- Session de charge : seuil de courant, fin de charge auto, arrêt de l'enregistrement
- Alarmes V max/min, I max, P max, température (mesure en rouge, barre d'état, son, Journal)
- Enregistrement CSV (100/s, 10/s, 1/s, 1/10 s), format Excel FR
- Déclenchement USB-PD choisi dans le menu du FNB58 : niveau détecté et confirmé d'après VBUS
  (PD fixe 5 à 48 V, PPS / AVS), journalisé
- Déclenchement QC 2.0 / QC 3.0 / FCP / SCP / AFC depuis le PC, **expérimental** (à autoriser à
  chaque session : la commande peut figer certains FNB58, notamment si le chargeur ne prend pas en
  charge le protocole demandé), avec plan d'étapes
- Import de l'enregistrement hors-ligne
- Export CSV, capture PNG, mode démo, réglages mémorisés
- Thème clair ou sombre selon Windows / macOS (ou forcé : Affichage › Thème), couleur d'accentuation du système
- Estimation du mode de charge (niveau VBUS + signature D+/D−)

## Lancer

```
python fnb58_studio.py              # normal
python fnb58_studio.py --demo       # démarre directement en mode démo
python fnb58_studio.py --no-usb     # aucune détection USB (aussi : FNB58_NO_USB=1)
```

Variables utiles pour les tests : `FNB58_THEME=light|dark|system`, `FNB58_SETTINGS=<fichier.ini>`
(réglages isolés, ne touche pas ceux de l'utilisateur). `python test_design.py dark|light [--toggle]`
capture chaque onglet dans `design_shots/` sans jamais accéder à l'appareil.

## Construire l'exe

```
python -m PyInstaller --noconfirm --onefile --windowed --name FNB58Studio --icon fnb58.ico --add-data "icons;icons" --hidden-import hid --hidden-import PySide6.QtSvg --hidden-import PySide6.QtOpenGL --hidden-import PySide6.QtOpenGLWidgets --exclude-module PySide6.QtWebEngineCore --exclude-module PySide6.QtWebEngineWidgets --exclude-module PySide6.QtPdf --exclude-module PySide6.QtQuick --exclude-module PySide6.QtQml --exclude-module PySide6.Qt3DCore --exclude-module PySide6.QtMultimedia --exclude-module PySide6.QtSql --exclude-module PySide6.QtNetwork --exclude-module PySide6.QtCharts --exclude-module PySide6.QtDataVisualization --exclude-module PyQt5 --exclude-module PyQt6 --exclude-module tkinter --exclude-module matplotlib --exclude-module scipy --exclude-module pandas --exclude-module IPython fnb58_studio.py
```

`--add-data "icons;icons"` embarque les icônes (lues depuis `sys._MEIPASS` dans l'exe) ;
`PySide6.QtSvg` est nécessaire pour les dessiner. Les traductions Qt (`qtbase_fr`, boutons
Oui / Non, menus contextuels) sont reprises de PySide6.

Test rapide de l'exe, sans appareil : `dist\FNB58Studio.exe --no-usb --demo --selftest 6`
(écrit `selftest.txt` et `selftest.png` à côté de l'exe).

## Version Mac

Construite par GitHub Actions (`.github/workflows/build-mac.yml`) sur un Mac Apple Silicon et un
Mac Intel : icône `.icns` (`mac/make_icns.py`), tests d'interface, `FNB58 Studio.app` signée ad hoc,
test de l'app en démo, puis `.dmg`. Lancement manuel (Actions › Build macOS › Run workflow) ou
en poussant une étiquette `v*`, qui joint les `.dmg` à la release.

Sur Mac : barre de menus native (Options et À propos dans le menu de l'app), ⌘ au lieu de Ctrl,
Figer = ⌘P (⌘Espace est Spotlight). Pas de pilote ; macOS 13 ou plus récent. L'app n'est pas
notariée : au premier lancement, Réglages Système › Confidentialité et sécurité › Ouvrir quand même.

## Licences

Icônes : [Fluent UI System Icons](https://github.com/microsoft/fluentui-system-icons),
© Microsoft Corporation, licence MIT (voir `icons/LICENSE`).
