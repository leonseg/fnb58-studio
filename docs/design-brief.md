# FNB58 Studio : brief de design « outil d'ingénierie »

Version du code analysée : `fnb58_studio.py` v1.1 (1737 lignes, commit `fa618cf`).
Cible : Windows 11, écran 1920×1080 à 150 % → **1280×694 px logiques utilisables** (mesuré : `availableGeometry()` = `QRect(0, 26, 1280, 694)`, DPR 1,5).
Pile : PySide6 6.12.1, pyqtgraph 0.14.0, style Qt `Fusion` (les styles `windows11`, `windowsvista` et `Windows` sont aussi disponibles).

Ce document ne modifie rien. Il dit quoi changer, où, et avec quelles valeurs.

---

## 0. Résumé en 10 lignes

1. Remplacer toutes les icônes en caractères Unicode ou emoji (● ⏸ ↺ ■ ▶ ⚡ ⇩) par des SVG **Fluent UI System Icons** (MIT), embarqués et teintés selon le thème.
2. Ajouter une **barre de menus** (Fichier / Acquisition / Affichage / Appareil / Outils / Aide) et une **barre d'état** pour la connexion, l'enregistrement, éch/s, CRC et l'alarme. Le texte d'état sort de la barre d'outils.
3. Refaire les cartes de mesure : plus de bordure gauche colorée, plus de couleur par grandeur sur les chiffres. Une seule couleur de texte, une petite pastille de la couleur de la courbe, des chiffres à chasse fixe (`tnum`) alignés à droite.
4. Palette **grise neutre** (pas de gris ardoise bleuté). La couleur ne sert qu'aux courbes, à l'accent système, et au rouge pour l'enregistrement et les alarmes. Aujourd'hui tout bouton coché devient rouge.
5. Suivre le **thème Windows** (clair ou sombre) avec un choix manuel dans Affichage › Thème. Le gros QSS sombre disparaît au profit de `QPalette` + Fusion.
6. **Virgule décimale partout** : les axes Y affichent `5.03` alors que les mesures affichent `5,0000`. C'est le signe d'inachevé le plus visible.
7. Graphiques : traits de 1 px, grille discrète, police d'axe 9 pt, unité en étiquette dans le tracé plutôt qu'en titre pivoté, boutons segmentés pour la fenêtre de temps, mode « Suivre ».
8. Police : `Segoe UI Variable` 9 pt pour l'interface, `Segoe UI Variable Display` Semibold + `tnum` pour les mesures. Consolas ne reste que dans le journal.
9. Retirer les paragraphes explicatifs : une ligne d'avertissement avec icône, le reste en infobulles. Casse de phrase, pas de « EN CHARGE ».
10. Corriger les raccourcis qui détournent les conventions : Ctrl+Z pour la remise à zéro, Espace global pour Figer.

---

## 1. Références réelles : ce qui les fait paraître « vraies »

### 1.1 Sources vérifiées (lues ou téléchargées)

**Joulescope UI** (Jetperch, Qt6/Python, open source). C'est la référence la plus proche, car même pile technique.
- Fenêtre (`docs/oscilloscope.png`, `docs/multimeter.png` du dépôt) :
  - barre de menus classique `File / View / Widgets / Tools / Help` ;
  - rail d'icônes vertical à gauche, avec des boutons d'état : alimentation verte, lecture, arrêt et enregistrement rouges ;
  - widgets en **onglets ancrables** (« Waveform ×», boutons flotter/fermer) ;
  - barre d'outils compacte **sous** le graphique : `Markers: | || ⊗  X-Axis: zoom…  Min/Max: fill 2  Signals: i v p r 0 1 2 3 T`.
- Graphique :
  - fond quasi noir `#101010` ;
  - **une couleur par grandeur, avec la convention oscilloscope** : courant jaune `#ffff00`, tension cyan `#00ffff`, puissance magenta `#ff00ff` ;
  - grille majeure blanche à 25 % (`#ffffff40`), grille mineure à ~6 % (`#80808010`) ;
  - unité seule sur l'axe (« mA », « V »), sans titre pivoté ;
  - marqueurs Δt avec étiquette de durée (« 643.770 ms ») ;
  - statistiques en colonnes alignées dans le tracé : `avg / std / rms / min / max / p2p / ∫`, avec signe explicite `+`.
- Multimètre :
  - **toutes les valeurs dans la même couleur** (`value.main_color = #20C020`), police Lato Black 42 pt ;
  - unité séparée, stats secondaires en 11 pt bold à droite ;
  - pas de bordure colorée ; filets gris `#80808080` entre les lignes.
- Schémas de couleurs livrés en **sombre ET clair** (`color_scheme_dark.txt` / `color_scheme_light.txt`) :
  - sombre : fond `#31363b`, texte `#E0E0E0`, texte secondaire `#A0A0A0`, accent de focus et de sélection `#3580D3`, saisie `#202020`, bordures `#76797c` ;
  - clair : fond `#E0E0E0`, texte `#202020`, saisie `#F0F0F0`.
- Police d'interface unique : `base.body_font = 10pt "Lato"`, embarquée. Polices fournies : Lato, Hack, SourceCodePro, DSEG14 (7 segments, non utilisée par défaut).
- Icônes : SVG embarqués (`styles/js1/*.svg`, `widgets/waveform/styles/*.svg` : `zoom_in.svg`, `marker_add1.svg`, `pin_left.svg`…).

**Nordic Power Profiler (nRF Connect for Desktop)**. Doc officielle + capture `ppk2_standard_view_connected.png`.
- **Thème clair**. Panneau latéral gauche de réglages, avec des titres de section en petites capitales espacées (`POWER SUPPLY MODE`, `SAMPLING PARAMETERS`, `DISPLAY OPTIONS`) qu'on peut replier.
- Appareil affiché en haut à gauche : nom + numéro de série (« PPK2 / FAF19966FE23 ») + bouton d'éjection. La barre de titre reprend « Power Profiler v4.0.0: FAF19966FE23 ».
- Un seul bouton primaire **Start** qui devient **Stop**. Save/Export et Screenshot restent désactivés tant qu'il n'y a pas de données.
- Fenêtre de temps en **boutons segmentés** `10ms 100ms 1s 3s 10s 1min`, interrupteur **Lock Y-axis**, interrupteur **LIVE VIEW**.
- Bandeau **Window / Selection** sous le graphique :
  - valeurs `average / max / time / charge` en gros, avec l'unité en petit (« 0.00 µA ») et le libellé en dessous ;
  - sélection par Maj + glisser.
- **Minimap** de toute la session sous le graphique.
- **Journal** horodaté en panneau bas (ms : `10:05:05.401`), avec `CLEAR LOG`, `OPEN LOG FILE`, `AUTOSCROLL LOG`, `SHOW LOG`.

**Microsoft, typographie Windows 11.** Segoe UI Variable, rampe en epx :
- Caption 12/16 ;
- Body 14/20 ; Body Strong 14/20 semibold ; Body Large 18/24 ;
- Subtitle 20/28 ; Title 28/36.

Règles associées :
- minimum **12 px Regular / 14 px Semibold** ;
- **casse de phrase** partout ;
- Semibold plutôt que Bold ; pas d'italique ;
- une seule police pour toute l'interface.

**Saleae Logic 2.**
- Panneau latéral droit « Timing Markers, Measurements & Notes ».
- Mesures créées par glisser (Maj + glisser).
- Marqueurs simples ou par paire, affichés en haut, colorables.

**Keysight PathWave BenchVue DMM.**
- Instruments en tuiles (1, 2 ou 4).
- Vue Trend chart, plus Histogram et Table en mode tuile unique.
- Marqueurs « comme un oscilloscope ».
- Data logger rangé par défaut dans Mes Documents, avec un Data Manager.

### 1.2 Consultées sans vérification visuelle complète

- **Qoitech Otii 3** (extraits de recherche de docs.qoitech.com ; les pages ont renvoyé 404 au moment de la lecture) :
  - bouton d'enregistrement en haut à gauche, qui **devient rouge pendant l'enregistrement** ;
  - section RECORDINGS dans la barre latérale ;
  - mode **Follow** (suivre la fin) ;
  - statistiques recalculées sur la sélection ;
  - réglage du nombre de chiffres significatifs ;
  - centre de notifications.
- **ChargerLAB POWER-Z KM003C** : logiciel Windows (« Mtools ») qui affiche et journalise les mesures et propose une mise à jour du firmware. Aucune description exploitable de la mise en page (l'article AnandTech redirige vers le forum).
- **Monsoon PowerTool, Rohde & Schwarz, Rigol, Siglent** : aucune source exploitable obtenue. Ce brief ne s'appuie pas sur eux.

### 1.3 Ce qui fait « vrai logiciel » (synthèse)

| Convention | Joulescope | Nordic PPK | Otii (extraits) | FNB58 Studio actuel |
|---|---|---|---|---|
| Barre de menus | oui | non (application web) | n/d | **non** |
| Appareil et état visibles en permanence | rail + titre | en-tête + titre | barre latérale | texte vert dans la barre d'outils |
| Enregistrement = rouge, et seulement lui | oui | n/d | oui | **tout bouton coché est rouge** |
| Couleur des valeurs | 1 seule | 1 seule | n/d | **7 couleurs** |
| Unités | séparées, plus petites | en indice, petites | n/d | même taille, même couleur |
| Fenêtre de temps | zoom + barre | boutons segmentés | Follow | liste déroulante |
| Stats sur une sélection | oui | oui | oui | non |
| Journal | widget | panneau bas | notifications | onglet |
| Icônes | SVG monochromes | SVG | n/d | **caractères Unicode/emoji** |
| Thème clair | oui | oui (défaut) | n/d | non |

---

## 2. Les marqueurs « AI slop » dans le code actuel

Les numéros de ligne renvoient à `fnb58_studio.py` v1.1.

| # | Marqueur | Où | Pourquoi ça fait générique |
|---|---|---|---|
| 1 | **Caractères Unicode/emoji en guise d'icônes** : `"● Enregistrer"`, `"⏸ Figer"`, `"↺ Zéro compteurs"` | 597, 599, 601 | `⏸` et `⚡` s'affichent en **emoji couleur** (Segoe UI Emoji) : carré bleu et éclair orange sur les captures. Aucun logiciel pro ne fait ça. |
| | idem : `"■ Arrêter"`, `"● Enregistrer"`, `"▶ Reprendre"`, `"⏸ Figer"` | 1455, 1467, 1541 | |
| | idem : `"⚡ Déclencher"`, `"▶ Démarrer"`, `"⏸ Pause"`, `"■ Arrêter"` | 870, 916-918 | |
| | idem : `"⇩ Importer depuis l'appareil"` | 1159 | |
| | idem : `"⚡ " + level`, `f"● {text}"`, `f"● {basename}…"` | 1605, 1298, 1502 | |
| 2 | **Cartes à bordure gauche colorée** (`border-left:5px solid`, `border-radius:10px`) | 497-498, 529-530 | C'est le motif de tableau de bord « Tailwind/Material » par excellence. |
| 3 | **Une couleur par chiffre** (`color:{color}` sur la valeur) | 505 | Arc-en-ciel V/I/P/R/T/D+/D−. Les instruments affichent tout dans une seule couleur (Joulescope : tout vert). |
| 4 | **Palette Material 300 brute** : `#4FC3F7 #FFB74D #E57373 #81C784 #BA68C8 #FFF176 #90A4AE` | 79-82 | Ce sont les teintes « 300 » de Material Design sans aucune adaptation, donc immédiatement reconnaissables. |
| 5 | **Fond ardoise bleutée** `#14181d / #1e2329 / #2a313a` | 1688-1700, 498, 803, 1176 | Le « dark GitHub » générique. Windows 11 et Joulescope utilisent des gris neutres. |
| 6 | **Tout bouton coché devient rouge** (`QToolButton:checked { background:#7a2228 }`) | 1694 | « Démo » et « Figer » prennent le rouge des alarmes. Le rouge perd son sens. |
| 7 | **État en texte vert dans la barre d'outils** : « ● Mode DÉMO (données simulées) » | 341, 590-591, 1297-1299 | Pas de barre d'état. Le mode démo est annoncé comme une bannière. |
| 8 | **Décimales incohérentes** : axe Y `5.03` / `1.75`, mesures `5,0000` | `TimeAxis` 430-438 ne traite que l'axe X ; axes Y 825 et 1182 | Le français à moitié fait trahit l'inachevé. |
| 9 | **Paragraphes explicatifs dans l'interface** : bloc orange de 4 lignes (onglet Déclenchement) | 852-859 | L'interface devient une notice. |
| | idem : explication de l'onglet Hors-ligne | 1153-1156 | |
| | idem : phrase longue « Ondulation VBUS (1 s, crête-à-crête) : … » | 1603 | |
| | idem : « Tension non standard → PPS / AVS / QC3 probable » (flèche Unicode) | 455 | |
| 10 | **Majuscules criardes** : « Session : EN CHARGE » | 1613 | Contraire à la casse de phrase de Windows. |
| 11 | **Consolas pour les grandes valeurs** | 505, 681-682, 799, 1173, 1271 | Aspect terminal. Consolas a un zéro pointé et une chasse large. Les vrais logiciels utilisent la police d'interface avec chiffres tabulaires. |
| 12 | **Taille unique en px** (`font-size:13px` global, 21 px, 17 px, 15 px, 11 px) | 1688, 505-507, 681, 876 | Mélange px et pt (police par défaut 9 pt). Il n'y a pas de rampe typographique. |
| 13 | **Barre d'outils = 7 boutons texte identiques**, sans séparateur. « Effacer graphe » (destructif) est collé à « Exporter CSV ». | 597-610 | Pas de hiérarchie : primaire, secondaire et destructif ont le même poids. |
| 14 | **Boîtes dans des boîtes** (`QGroupBox` 8 px arrondi partout) | 1689, 638, 674, 693, 710, 728, 743, 862, 886 | Effet « cartes empilées ». |
| 15 | **Marges et espacements arbitraires** | `(10,3,8,3)` 500 ; marge droite 10 655 ; `(0,4,0,0)` 776 ; `"   Fenêtre :"` avec espaces 790 | Aucune échelle d'espacement. |
| | idem : boutons du plan en deux rangées coupées à « Vider » | 901-913 | |
| 16 | **Sous-ligne redondante** « 1789,3 mA » sous « 1,7893 A » | 1595 | Bruit visuel. |
| 17 | **Accent des cases à cocher = couleur de la courbe Tension** (`#4FC3F7`) | 1704 | La couleur de l'interface se confond avec une couleur de donnée. |
| 18 | **Statistiques centrées** (`AlignCenter`) | 1624 | Les nombres se lisent alignés à droite. |
| 19 | **Raccourcis détournés** : Ctrl+Z = remise à zéro (c'est Annuler) ; Espace global = Figer (vole la barre d'espace aux cases et boutons qui ont le focus) | 600, 602 | Un ingénieur le remarque tout de suite. |
| 20 | **Réglages et Journal en onglets** au même niveau que les vues de données | 669-671, 768 | Les vrais outils utilisent Outils › Options… et un panneau de journal en bas. |
| 21 | **Pas d'icône d'application**, titre statique « FNB58 Studio 1.1 » | 550 | Pas d'appareil ni de fichier dans le titre. |
| 22 | **Traits de 1,4 px sans anticrénelage** | 841, 1193, 1710 | Le rendu est irrégulier (marches). |
| 23 | Message de déclenchement 15 px gras, jaune, vert ou rouge | 876, 963, 977, 1026 | Couleur et graisse remplacent une vraie zone d'état. |

---

## 3. Système visuel

### 3.1 Thème : suivre Windows (recommandé)

Un vrai logiciel Windows suit le thème système : Joulescope livre un schéma clair et un sombre, Nordic PPK est clair. Recommandation :
- **par défaut** : `Système`, lu via `QApplication.styleHints().colorScheme()`, et réappliqué sur le signal `colorSchemeChanged`. Les deux API sont présentes dans PySide6 6.12, vérifié ;
- **forcer** : Affichage › Thème › Système / Clair / Sombre, mémorisé dans QSettings. `styleHints().setColorScheme(...)` existe aussi ;
- **style** : garder `Fusion`, et construire une `QPalette` par thème. `windows11` paraît plus natif, mais il ignore une partie des QSS et ses contrôles ne s'accordent pas avec pyqtgraph : à évaluer plus tard, pas comme premier pas ;
- **réduire `DARK_QSS` (1687-1706) au strict minimum** : la palette fait 90 % du travail. Ne garder que les règles indispensables (barre d'outils, segments de fenêtre, panneau Mesures), sans couleurs en dur, en les régénérant depuis le dictionnaire de thème ;
- **pyqtgraph ignore la QPalette** : il faut réappliquer fond, axes et traits sur `colorSchemeChanged`.

### 3.2 Palette (rôles → hex)

Ce sont des gris neutres, sans teinte bleue. L'accent est celui du système : `app.palette().color(QPalette.Accent)` (Qt ≥ 6.6), lu **avant** d'appliquer la palette maison, avec un repli. Sur cette machine (thème sombre, Fusion), il vaut `#4cc2ff` et `Highlight` vaut `#0078d4`. Comme l'accent dépend de l'utilisateur, la couleur du texte posé dessus (`on_accent`) doit être **calculée** et non codée en dur.

| Rôle | Sombre | Clair | Usage |
|---|---|---|---|
| `window` | `#1F1F1F` | `#F3F3F3` | fond de fenêtre (`QPalette.Window`) |
| `surface` | `#272727` | `#FFFFFF` | panneau Mesures, onglets, tableaux (`Base`) |
| `surface_alt` | `#2E2E2E` | `#F7F7F7` | lignes alternées (`AlternateBase`), survol |
| `control` | `#2D2D2D` | `#FBFBFB` | boutons, combos, spinbox (`Button`) |
| `control_hover` | `#363636` | `#F0F0F0` | |
| `control_pressed` | `#242424` | `#E8E8E8` | |
| `border` | `#3C3C3C` | `#D0D0D0` | contours de contrôles et de panneaux |
| `divider` | `#303030` | `#E5E5E5` | filets entre les lignes de mesures |
| `text` | `#E4E4E4` | `#1A1A1A` | texte et valeurs (`WindowText`, `Text`) |
| `text_2` | `#A3A3A3` | `#5E5E5E` | libellés, unités, graduations (`PlaceholderText`) |
| `text_disabled` | `#6A6A6A` | `#A0A0A0` | groupe `Disabled` |
| `accent` (repli) | `#4F9FE6` | `#0F6CBD` | focus, sélection, cases cochées, segment actif (`Highlight`, `Accent`) |
| `on_accent` | calculé | calculé | `HighlightedText` : blanc `#FFFFFF` si la luminance relative de l'accent est < 0,4, sinon `#0A0A0A` |
| `ok` | `#4CB867` | `#107C10` | pastille « connecté » |
| `warn` | `#E0A526` | `#9D5D00` | démo, avertissement de tension, CRC > 0 |
| `error` / `alarm` | `#F0524F` | `#C42B1C` | alarmes, échec |
| `rec` | `#E5484D` | `#C42B1C` | **seulement** l'enregistrement en cours |
| `plot_bg` | `#141414` | `#FFFFFF` | fond des graphiques |
| `plot_axis` | `#6B6B6B` | `#8A8A8A` | trait d'axe, et base de la grille |
| `plot_tick_text` | `#A8A8A8` | `#5C5C5C` | texte des graduations |
| `plot_cursor` | `#A3A3A3` | `#5E5E5E` | curseur vertical, en pointillé |

**Couleurs de courbes**, convention oscilloscope reprise de Joulescope (I jaune, V cyan, P magenta), ajustée pour le confort et pour le fond clair :

| Grandeur | Sombre | Clair |
|---|---|---|
| V (VBUS) | `#3CC8E0` | `#007C99` |
| I | `#F2C744` | `#A87C00` |
| P | `#E06BD8` | `#A2389C` |
| D+ | `#67C76F` | `#2B7A33` |
| D− | `#F0954A` | `#B85A0F` |
| T | `#A99BF0` | `#5B4BC4` |
| R (calcul) | `text_2` | `text_2` |

Règles :
- les couleurs de courbe n'apparaissent **que** sur les courbes et sur les pastilles-légendes de 3×14 px. Jamais sur les chiffres, les bordures ou les boutons ;
- **le rouge est réservé** à l'enregistrement et aux alarmes. Aucune courbe n'est rouge : T passe en lavande. « Démo » prend `warn` ;
- l'état coché d'un bouton de barre d'outils utilise un fond `control_pressed` et un contour `accent`, pas une couleur pleine. Seul `act_rec` coché prend `rec`, et seulement sur son icône.

### 3.3 Typographie

Mesuré sur la machine avec `QFontMetricsF.horizontalAdvance`, 16 pt :

| Police | `"1111"` | `"0000"` | chiffres tabulaires ? |
|---|---|---|---|
| Segoe UI Variable Text | 31,8 | 45,3 | **non** : le « 1 » est étroit, les valeurs sautent |
| Segoe UI Variable Text + `tnum` | 45,3 | 45,3 | **oui** |
| Segoe UI Variable Display + `tnum` | 45,3 | 45,3 | oui |
| Segoe UI (classique) | 45,3 | 45,3 | oui, par défaut |
| Bahnschrift + `tnum` | 44,7 | 44,7 | oui (style DIN) |
| Consolas | 46,1 | 46,1 | oui, mais virgule et espace aussi larges qu'un chiffre |

Conséquence : avec Segoe UI Variable, **il faut activer `tnum`** sur chaque police qui affiche des valeurs. Les QSS ne savent pas le faire : il faut le faire en code (Qt ≥ 6.7) :

```python
def num_font(family="Segoe UI Variable Display", pt=20, weight=QFont.DemiBold):
    f = QFont(family)
    if QFontInfo(f).family() != family:      # Windows 10 : repli
        f = QFont("Segoe UI")
    f.setPointSizeF(pt)
    f.setWeight(weight)
    f.setFeature(QFont.Tag("tnum"), 1)       # chiffres à chasse fixe
    return f
```

**Attention à l'ordre : le QSS l'emporte sur `setFont()`.** Mesuré : avec la règle actuelle `QWidget { font-size:13px; }` (1688), un `QLabel` auquel on donne `num_font(pt=20)` sort à **9,75 pt / 13 px**. Sans cette règle, il sort bien à 20,25 pt. Donc :
- retirer **toute** propriété `font-size` / `font-family` / `font-weight` du QSS global **avant** de construire le panneau Mesures. C'est fait en P1 (§10) ;
- le nouveau `Readout` ne règle jamais ses polices par `setStyleSheet`, contrairement à `ValueCard` aujourd'hui (505-507). Toujours `setFont(...)`, et la couleur passe par `QPalette` ou par un QSS limité à `color:`.

Rampe (en **pt**, plus de px dans les QSS). Correspondance epx → pt à 96 dpi : 12 epx = 9 pt, 14 = 10,5, 18 = 13,5, 20 = 15.

| Rôle | Police | Taille | Graisse | Couleur |
|---|---|---|---|---|
| Interface (défaut `app.setFont`) | Segoe UI Variable Text → repli Segoe UI | 9 pt | Regular | `text` |
| Libellés de mesure, unités, graduations | idem | 9 pt | Regular | `text_2` |
| Titres de section (remplacent les titres de QGroupBox) | idem | 9 pt | Semibold | `text_2` |
| Mesures principales V, I, P | Segoe UI Variable Display + `tnum` | 20 pt | Semibold | `text` |
| Mesures secondaires R, T, D+, D−, compteurs | Segoe UI Variable Text + `tnum` | 13,5 pt | Semibold | `text` |
| Unités des mesures principales | Segoe UI Variable Text | 10,5 pt | Regular | `text_2` |
| Tableaux (Statistiques, plan) | Segoe UI Variable Text + `tnum` | 9 pt | Regular | `text` |
| Journal | Cascadia Mono → repli Consolas | 9 pt | Regular | `text`, horodatage en `text_2` |

Pas de gras (Bold), seulement Semibold. Pas d'italique. Pas de majuscules.

### 3.4 Espacement et formes

- **Échelle de 4 px** : 4 / 8 / 12 / 16 / 24. Aucune autre valeur.
- Marges de la fenêtre centrale : 8. Intérieur des panneaux : 8 horizontal, 8 vertical. Entre sections : 12. Lignes de formulaire : 8 (le code utilise aujourd'hui 6, par exemple `setSpacing(6)` en 619 et 628). Libellé → champ : 8.
- Hauteur des contrôles : 24 px logiques (défaut Fusion à 9 pt, 22-24).
- Rayons : **4 px** pour les contrôles et les panneaux, 0 pour les graphiques. Plus de 6, 8 ou 10 px.
- Bordures : 1 px `border`. Pas d'ombres, pas de dégradés.
- Sections : un titre Semibold `text_2` + un filet `divider`, au lieu de `QGroupBox` encadrés. Si vous gardez des QGroupBox, mettez `QGroupBox { border:none; border-top:1px solid divider; margin-top:16px; }`.

### 3.5 Format des nombres

- **Virgule décimale partout** : mesures, axes, curseur, tableaux, info-bulles. Le CSV garde son option actuelle.
- Espace fine insécable **U+202F** entre la valeur et l'unité (`5,0000 V`) et comme séparateur de milliers (`12 345 mAh`). Pas d'espace normale qui pourrait casser la ligne.
- Signe moins typographique **U+2212** (`−0,0012 A`) dans les mesures et sur les axes.
- Décimales **fixes** par grandeur pour que les chiffres ne sautent pas :

  | Grandeur | Format |
  |---|---|
  | V | 4 décimales |
  | I | 4 décimales |
  | P | 3 décimales |
  | R | 2 décimales |
  | D+ / D− | 3 décimales |
  | T | 1 décimale |
  | mAh | 2 décimales |
  | Wh | 4 décimales |

  On garde ce que fait le code, mais on retire la sous-ligne mA (1595).
- Pas de valeur : `—` en `text_2`. Circuit ouvert : `∞ Ω` ou `—` avec l'info-bulle « circuit ouvert ».
- Durées : `h:mm:ss` en chiffres tabulaires, comme `fmt_dur` aujourd'hui.

---

## 4. Icônes

### 4.1 Choix

| Option | Licence | Hors ligne avec PyInstaller | Avis |
|---|---|---|---|
| **Fluent UI System Icons** (Microsoft) | **MIT** | oui (SVG embarqués) | **Recommandé**. Même famille que Windows 11, tailles 16 et 20 natives, variantes `regular` et `filled`. |
| Lucide | ISC | oui | Bon, mais plus « web/SaaS ». |
| Tabler Icons | MIT | oui | Bon, trait de 2 px plus épais. |
| Police Segoe Fluent Icons | **non redistribuable** (« you may not ship it ») | seulement si présente : Windows 11, sinon Segoe MDL2 Assets sous Windows 10 | Acceptable comme police système, mais les glyphes en zone privée deviennent des carrés si elle manque. À éviter comme source principale. |
| `QStyle.standardIcon` | Qt | oui | Trop daté (style Windows XP/Vista) et incomplet (pas d'enregistrement, pas d'éclair). |

Noms de fichiers vérifiés dans le dépôt : `assets/<Nom>/SVG/ic_fluent_<nom>_<16|20>_<regular|filled>.svg`. Le remplissage est codé en dur à `fill="#212121"`, ce qui facilite la teinte.

### 4.2 Correspondance actions → icônes (20 px regular, rendues à 16 px logiques)

| Action | Fichier Fluent |
|---|---|
| Démarrer / arrêter l'enregistrement | `record_20_regular` (inactif), `record_20_filled` teinté `rec` (actif). `stop_20_regular` dans le menu « Arrêter ». |
| Figer / Reprendre | `pause_20_regular` / `play_20_regular` |
| Remettre les compteurs à zéro | `arrow_counterclockwise_20_regular` |
| Effacer le graphique | `delete_20_regular` |
| Exporter CSV | `arrow_export_up_20_regular` |
| Capture PNG | `camera_20_regular` |
| Importer depuis l'appareil (hors-ligne) | `arrow_download_20_regular` |
| Importer / exporter un plan | `arrow_import_20_regular` / `arrow_export_up_20_regular` |
| Déclencher | `flash_20_regular` |
| Démarrer / pause / arrêter le plan | `play_20_regular` / `pause_20_regular` / `stop_20_regular` |
| Connecté / déconnecté (barre d'état) | `plug_connected_20_regular` (`ok`) / `plug_disconnected_20_regular` (`text_2`) |
| Démo | `pulse_20_regular` (`warn`) |
| Alarme | `warning_20_regular` (`error`) |
| Réglages / Options | `settings_20_regular` |
| Ajuster les axes | `zoom_fit_20_regular` |
| Ouvrir le dossier | `folder_open_20_regular` |
| Onglets (facultatif) | `data_line_20_regular`, `table_20_regular`, `document_text_20_regular` |

### 4.3 Rendu teinté et adapté au DPI

```python
import os, sys
from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

def res_path(*p):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *p)

_ICON_CACHE = {}

def make_icon(name, color, disabled_color, size=16):
    key = (name, color, disabled_color, size)
    if key in _ICON_CACHE:
        return _ICON_CACHE[key]
    raw = open(res_path("icons", f"ic_fluent_{name}.svg"), encoding="utf-8").read()
    icon = QIcon()
    for mode, col in ((QIcon.Normal, color), (QIcon.Disabled, disabled_color)):
        r = QSvgRenderer(QByteArray(raw.replace("#212121", col).encode()))
        for dpr in (1.0, 1.25, 1.5, 2.0):            # 1,5 = écran de l'utilisateur
            pm = QPixmap(round(size * dpr), round(size * dpr))
            pm.setDevicePixelRatio(dpr)
            pm.fill(Qt.transparent)
            p = QPainter(pm)
            r.render(p, QRectF(0, 0, size, size))      # coordonnées logiques
            p.end()
            icon.addPixmap(pm, mode)
    _ICON_CACHE[key] = icon
    return icon
```

- Régénérer les icônes au changement de thème : vider le cache et réappeler `setIcon`.
- **Embarquement** : copier seulement les SVG utilisés (~25 fichiers) dans `fnb58-app/icons/` avec le `LICENSE` MIT du dépôt Fluent. Ajouter au build du README (le `.spec` est ignoré par `.gitignore`, c'est donc la commande du README qui fait foi) :
  `--add-data "icons;icons" --hidden-import PySide6.QtSvg` (le séparateur `;` fonctionne toujours sous Windows).
- **À vérifier dans l'exe `--onefile`** : les icônes apparaissent bien. Sans `QtSvg`, les icônes ressortent vides sans aucun message d'erreur.
- `QToolBar.setIconSize(QSize(16, 16))`.

---

## 5. Structure de la fenêtre

### 5.1 Budget vertical (mesuré, px logiques, Fusion 9 pt)

Toutes les valeurs ci-dessous ont été mesurées avec `sizeHint()` sous PySide6 6.12.1, Fusion, 9 pt, sauf la ligne de contrôles actuelle, qui est estimée.

| Élément | Actuel | Proposé |
|---|---|---|
| Barre de menus | 0 | 21 |
| Barre d'outils | 41 (QSS `padding:4px` + boutons `5px 10px`) | 35 (icônes 16 px, `QToolBar{padding:2px 4px}`, `QToolButton{padding:3px 6px}`) |
| Barre d'onglets | 30 (`padding:7px 16px`) | 24 (`padding:4px 12px`) |
| Ligne de contrôles du graphique | ~30 (estimé) | 0 : voir la répartition ci-dessous |
| Barre d'état | 0 | 22 |
| **Total de l'habillage** | ~101 | ~102 |

**Largeurs mesurées.** Pourquoi on ne met pas tout dans le coin des onglets :
- La zone d'onglets fait environ 920 px dans une fenêtre par défaut de 1203 px (1203 − 262 de colonne − marges). Elle tombe à environ 700 px au minimum de 980 px.
- Barre d'onglets : 492 px avec 6 onglets, 357 px avec 4 onglets (après P11).
- Ligne complète V I P D T + 7 segments + Suivre + Y : **504 px**.
- 6 onglets + ligne complète = 996 px : **ne tient pas**.

Répartition retenue :
- **Coin des onglets** (`setCornerWidget`) : seulement `V I P D T` (≈ 120 px), plus `Suivre`.
- **Segments de fenêtre de temps** (≈ 330 px) et « Ajuster les axes » : à droite de la **barre d'outils principale**, après un étirement. Il reste environ 800 px libres sur cette ligne, et ça ne coûte aucune hauteur.
- **Lecture du curseur** : plus de `QLabel` dans une rangée. Chaque tracé affiche sa valeur au curseur dans un `TextItem` en haut à droite (§7.3), comme les statistiques intégrées de Joulescope.

Résultat net : on ajoute le menu et la barre d'état **sans perdre de hauteur de graphique**. On respecte donc le travail « petits écrans » de la v1.1.

### 5.2 Disposition

```
┌ FNB58 Studio — FNIRSI FNB58 ─────────────────────────────────────────────┐
│ Fichier  Acquisition  Affichage  Appareil  Outils  Aide                  │
│ [rec Enregistrer] [pause Figer] │ [reset] [delete] │ [export] [camera]      10 s│30 s│[1 min]│5 min│15 min│1 h│Tout  [fit] │
├───────────────┬──────────────────────────────────────────────────────────┤
│ MESURES       │ Graphiques  Statistiques  Déclenchement  Hors-ligne      [V][I][P][D][T] [Suivre] │
│ ▍Tension      │┌────────────────────────────────────────────────────────┐│
│      5,0012 V ││ Tension · V                                            ││
│ ▍Courant      ││                                                        ││
│      1,7893 A ││ Courant · A                                            ││
│ ▍Puissance    ││                                                        ││
│      8,947  W ││ Puissance · W                                          ││
│ R 2,79 Ω  T 30,2 °C                                                      │
│ D+ 2,700 V  D− 2,700 V                                                   │
│ ─ Compteurs ─ │                                                          │
│ Capacité  1,38 mAh                                                       │
│ Énergie   6,91 mWh                                                       │
│ Durée     00:02                                                          │
│ ─ Protocole ─ │                                                          │
│ VBUS   5 V fixe                                                          │
│ D+/D−  Apple 2,4 A                                                       │
│ Ondul. 50 mV c-c                                                         │
├───────────────┴──────────────────────────────────────────────────────────┤
│ [plug] FNB58 connecté │ [warn] Surtension 21,3 V │ QC 2.0 · 9,00 V │ [rec] 00:12:34 · FNB58_….csv │ 100,0 éch/s │
└──────────────────────────────────────────────────────────────────────────┘
```

(« ▍ » = pastille de la couleur de la courbe.)

### 5.3 Barre de menus (en français) : où va chaque action existante

**Fichier**
- Démarrer l'enregistrement… — `act_rec` (597) — **Ctrl+R** (inchangé). Le libellé devient « Arrêter l'enregistrement » quand il est actif.
- Exporter les données (CSV)… — `act_exp` (604) — **Ctrl+E** (inchangé).
- Exporter l'enregistrement hors-ligne (CSV)… — `btn_off_csv` → `export_offline_csv` (1246).
- Capture d'écran (PNG)… — `act_png` (606) — Ctrl+Maj+C.
- ─
- Importer un plan de déclenchement… / Exporter le plan… — `plan_import` / `plan_export` (1079 / 1070).
- ─
- Ouvrir le dossier des enregistrements — nouveau : `QDesktopServices.openUrl` sur `~/Documents`.
- ─
- Quitter — **Ctrl+Q**.

**Acquisition**
- Figer l'affichage / Reprendre — `act_pause` (599). Raccourci **Ctrl+Espace** dans toute l'application. Espace seul uniquement sur la zone graphique (`QShortcut(Qt.Key_Space, self.glw, context=Qt.WidgetWithChildrenShortcut)`).
- Suivre en direct (case cochée) — l'inverse de Figer, comme « Follow » chez Otii et « LIVE VIEW » chez Nordic.
- ─
- Remettre les compteurs à zéro — `act_reset` (601). **Pas de Ctrl+Z** (c'est Annuler) : aucun raccourci (action destructrice) ou Ctrl+Maj+Retour arrière.
- Effacer le graphique — `act_clear` (603). Aucun raccourci.

**Affichage**
- Courbes ▸ Tension / Courant / Puissance / D+ et D− / Température — cases cochées liées à `plot_chk` (778-785). Ctrl+1…5, à tester sur clavier AZERTY.
- Fenêtre de temps ▸ 10 s · 30 s · 1 min · 5 min · 15 min · 1 h · Tout — radio, synchronisé avec les segments (`WINDOWS`, 545).
- Axe Y automatique — `chk_auto_y` (786).
- Ajuster les axes — nouveau, `autoRange()`.
- Lissage des valeurs ▸ Instantané / 0,25 s / 1 s / 3 s — `cb_smooth` (745).
- ─
- Panneau Mesures — affiche ou masque la colonne gauche (`lw`, 656).
- Journal — affiche ou masque le dock journal (Ctrl+J).
- ─
- Thème ▸ Système / Clair / Sombre.

**Appareil**
- (ligne d'information désactivée) « FNIRSI FNB58 — connecté » ou « Aucun appareil ».
- Importer l'enregistrement hors-ligne… — `on_import_clicked` (1198).
- Déclencher… / Relâcher (retour 5 V) — `on_trigger_clicked` / `on_release_clicked` (968 / 972). Ouvre l'onglet Déclenchement.
- ─
- Mode démonstration (case cochée) — `act_demo` (607), **retiré de la barre d'outils**.

**Outils**
- Alarmes… / Session de charge… — si les réglages deviennent une boîte de dialogue, voir P11.
- Options… — **Ctrl+,** — ouvre le contenu actuel de l'onglet Réglages (693-768).

**Aide**
- Raccourcis clavier
- À propos de FNB58 Studio — version, protocole, licence des icônes (MIT, Microsoft).

### 5.4 Barre d'outils

- `setIconSize(16,16)`. `ToolButtonTextBesideIcon` **seulement** pour Enregistrer et Figer, les deux actions principales. Les autres sont des icônes seules avec info-bulle « Libellé (raccourci) ».
- Groupes séparés par `addSeparator()` : **[Enregistrer, Figer] | [Zéro compteurs, Effacer] | [Exporter CSV, Capture]**.
- Puis un étirement, et à droite les segments de fenêtre de temps + « Ajuster les axes » (§7.4). Pas de texte d'état (`lbl_status`, 590-595, va dans la barre d'état). Pas de bouton Démo.
- QSS minimal : `QToolBar { border:none; padding:2px 4px; spacing:2px; } QToolButton { padding:3px 6px; border-radius:4px; } QToolButton:checked { background:control_pressed; border:1px solid accent; }`.

### 5.5 Barre d'état (`self.statusBar()`, aujourd'hui seulement 1399 et 1702)

| Position | Widget | Contenu et état |
|---|---|---|
| gauche `addWidget` | icône 16 px + QLabel | `plug_connected` `ok` + « FNIRSI FNB58 » / `plug_disconnected` `text_2` + « Aucun appareil — branchez le FNB58 sur le port PC » / « Reconnexion… » / `pulse` `warn` + « Démo (données simulées) ». Alimenté par `on_status` (1295). |
| gauche | QLabel `error` + `warning` | « Surtension 21,3 V ». Visible seulement si `alarm_active` n'est pas vide (1404-1427). |
| droite `addPermanentWidget` | QLabel | état du déclenchement : « QC 2.0 · 9,00 V » (`text`) / « Négociation… » (`warn`). Masqué si inactif. |
| droite | icône `record_filled` `rec` + QLabel | « 00:12:34 · FNB58_2026-12-05_….csv · 1 234 lignes ». Remplace `lbl_rec` (736, 1502). Masqué hors enregistrement. |
| droite | QLabel `text_2` | « 100,0 éch/s ». Remplace `lbl_rate` (748, 1587). |
| droite | QLabel `warn` | « CRC 3 ». **Masqué tant que c'est 0.** |

- Messages temporaires (`showMessage(msg, 5000)`) pour « Export terminé », « Capture enregistrée », « Fin de charge… » (1399).
- Retirer `QStatusBar { color:#81C784; }` (1702).
- Titre de fenêtre : `FNB58 Studio — FNIRSI FNB58`, avec ` — Démo` ou ` — enregistrement` selon l'état. Ajouter `setWindowIcon` et `--icon app.ico` au build.

### 5.6 Journal et Réglages

- **Journal** (669-671) : `QDockWidget("Journal")` en bas, masqué par défaut, ouvert par Affichage › Journal (Ctrl+J). Horodatage `HH:MM:SS.mmm` en `text_2`. Boutons « Effacer » et « Copier ». Modèle : panneau de log de Nordic.
- **Réglages** (768) : déplacer vers Outils › Options… (`QDialog`) avec une liste à gauche (Session de charge, Alarmes, Enregistrement, Affichage). Les vues de données gardent 4 onglets : Graphiques, Statistiques, Déclenchement, Hors-ligne. Priorité plus basse (P11), car c'est purement structurel.

---

## 6. Panneau Mesures (remplace `ValueCard`, 491-531)

Un seul panneau `surface`, bord 1 px `border`, rayon 4. Des lignes séparées par des filets `divider`, **sans cartes**.

```
┌─────────────────────────────┐   largeur actuelle 262 px (lw.setFixedWidth, 659)
│▍Tension VBUS                │   libellé 9 pt text_2
│              5,0012  V      │   valeur 20 pt Display Semibold tnum, alignée à droite, text
│─────────────────────────────│   unité 10,5 pt text_2, colonne fixe
│▍Courant                     │
│              1,7893  A      │
│─────────────────────────────│
│▍Puissance                   │
│              8,947   W      │
│─────────────────────────────│
│ Résistance     Température  │   2 colonnes, valeurs 13,5 pt
│   2,79 Ω         30,2 °C    │
│ D+             D−           │
│   2,700 V        2,700 V    │
└─────────────────────────────┘
```

Spécification :
- `class Readout(QWidget)` avec un `QGridLayout`, colonnes `[pastille 3×14 px][libellé]` sur la première ligne et `[valeur ⟶ droite][unité]` sur la deuxième. Marges `(8, 6, 8, 6)`, espacement 2.
- Valeur : `setMinimumWidth(fm.horizontalAdvance("−00,0000"))` et `AlignRight | AlignVCenter`, pour que rien ne bouge quand les chiffres changent.
- Unité : `QLabel` séparé, largeur fixe = `fm.horizontalAdvance("mAh")`, `text_2`. Les virgules s'alignent verticalement d'une ligne à l'autre.
- Pastille : `QFrame` 3×14 px `background: <couleur courbe>`. C'est la **seule** couleur du panneau, et elle sert de légende aux graphiques.
- **Alarme** : la valeur passe en `error`, la ligne prend un fond `error` à 12 % d'opacité (`QColor(error).setAlphaF(0.12)`), un petit libellé « max » ou « min » apparaît en `error` à côté du titre, et le message va dans la barre d'état. On ne colore plus toute la carte en `#5a1e22` (528-530).
- Compteurs (674-691) et Protocole (638-651) suivent le même gabarit en **paires clé–valeur** (libellé `text_2` à gauche, valeur `tnum` à droite) sous un titre de section Semibold et un filet :
  - « Compteurs » : Capacité, Énergie, Durée, puis « Session : en charge / en attente / comptage continu » en casse de phrase (1613-1615) ;
  - « Protocole détecté » (au lieu de « Mode de charge (estimation) ») : `VBUS` → « 5 V fixe », `D+/D−` → « Apple 2,4 A », `Ondulation` → « 50 mV c-c ». Plus de « ⚡ » (1605), plus de phrase (1603). Le détail des seuils va dans l'info-bulle.
- Supprimer la sous-ligne « 1789,3 mA » (1595).

---

## 7. Graphiques pyqtgraph

### 7.1 Réglages globaux (`main`, 1710)

```python
pg.setConfigOptions(antialias=False, foreground=T["plot_tick_text"], background=T["plot_bg"])
```

Garder `antialias=False` (100 éch/s × 20 min, downsampling `peak`), mais passer les traits à **1 px cosmétique**. Le 1,4 px sans anticrénelage (841, 1193) produit les marches visibles.

### 7.2 Axe Y avec virgule (corrige le marqueur #8)

```python
class FrAxis(pg.AxisItem):
    def tickStrings(self, values, scale, spacing):
        return [s.replace(".", ",").replace("-", "−")
                for s in super().tickStrings(values, scale, spacing)]
```

À utiliser dans `rebuild_plots` (825) et dans le graphique hors-ligne (1182) : `axisItems={"bottom": TimeAxis("bottom"), "left": FrAxis("left")}`.

### 7.3 Style d'un tracé (méthodes vérifiées dans pyqtgraph 0.14 : `setTickFont`, `setTextPen`, `setTickPen`, `setPen`, `setStyle`, `setWidth`)

```python
def style_plot(p, T, label, unit, last):
    tick_font = QFont("Segoe UI Variable Text"); tick_font.setPointSizeF(9)
    tick_font.setFeature(QFont.Tag("tnum"), 1)
    for side in ("left", "bottom"):
        ax = p.getAxis(side)
        ax.setPen(pg.mkPen(T["plot_axis"], width=1))
        ax.setTextPen(pg.mkPen(T["plot_tick_text"]))
        ax.setTickFont(tick_font)
        ax.setStyle(tickLength=4, tickTextOffset=4)   # graduations courtes vers l'extérieur
    p.getAxis("left").setWidth(48)                    # 60 → 48 : plus de titre pivoté
    p.getAxis("left").enableAutoSIPrefix(False)
    p.showGrid(x=True, y=True, alpha=0.30)            # sombre : ≈ #2E2E2E sur #141414
    # clair : alpha=0.25 → ≈ #E2E2E2 sur blanc
    p.getAxis("bottom").setStyle(showValues=last)
    p.hideButtons()                                   # retire le « A » d'autorange en bas à gauche
    # étiquette dans le tracé au lieu de setLabel("left", "Tension (V)") (826)
    tag = pg.TextItem(f"{label} · {unit}", color=T["text_2"], anchor=(0, 0))
    tag.setFont(tick_font)
    tag.setParentItem(p.vb)                           # enfant du ViewBox = position fixe en pixels
    tag.setPos(6, 4)
```

- Courbes : `p.plot(pen=pg.mkPen(color, width=1))` (`cosmetic` est vrai par défaut).
- Curseur (842) : `pg.mkPen(T["plot_cursor"], width=1, style=Qt.DashLine)` au lieu de `#ffffff55`.
- Espacement des tracés empilés : `self.glw.ci.layout.setSpacing(0)` + `setContentsMargins(0, 4, 8, 0)`.
- Fond : `glw.setBackground(T["plot_bg"])` (803, 1176), à réappliquer au changement de thème.
- Lecture du curseur (`lbl_cursor`, 798-800, 1579-1581) : supprimer le QLabel de la rangée de contrôles. Chaque tracé reçoit un second `pg.TextItem` parenté au ViewBox, ancré en haut à droite (`anchor=(1, 0)`, repositionné sur `p.vb.sigResized` à `(vb.width() − 6, 4)`). Il affiche la valeur de **sa** grandeur à la position du curseur, par exemple `5,0031 V`, plus `t 00:12` sur le tracé du haut. Police d'interface `tnum`, couleur `text`. Rien quand la souris est hors du graphique.

### 7.4 Contrôles du graphique (ligne 777-801)

La rangée disparaît. Les largeurs mesurées sont au §5.1.
- **Coin des onglets** (`self.tabs.setCornerWidget(w, Qt.TopRightCorner)`, masqué hors de l'onglet Graphiques) : petits `QToolButton` cochables `V I P D T` + `Suivre`. Le bouton coché a un fond `control_pressed` et un soulignement de 2 px de la couleur de la courbe. C'est le modèle des boutons « Signals: i v p r » de Joulescope. Les cases à cocher (781-785) disparaissent.
- **Barre d'outils principale, à droite** (après un `QWidget` extensible) : **boutons segmentés** exclusifs (`QButtonGroup`) `10 s | 30 s | 1 min | 5 min | 15 min | 1 h | Tout` au lieu de `cb_window` (791), sur le modèle des boutons de Nordic. Ensuite, l'icône `zoom_fit` cochable « Axe Y automatique », qui remplace `chk_auto_y` (786).
- Si l'on préfère garder la barre d'outils globale propre, autre solution : une bande de 24-26 px **sous** les tracés, comme la barre de Joulescope. Elle coûte cette hauteur au graphique.
- **Plus tard (fonction, pas cosmétique)** : sélection par Maj + glisser (`pg.LinearRegionItem`) et bandeau « Fenêtre / Sélection » sous les tracés, avec moyenne, max, Δt, mAh et mWh. C'est le motif commun à Nordic, Otii et Joulescope, et c'est ce qui fait le plus « outil de mesure ».

---

## 8. Texte de l'interface

- Onglet Déclenchement (852-859) : remplacer le paragraphe orange par **une seule ligne d'avertissement**. `QFrame` fond `warn` à 12 %, icône `warning` : « La tension demandée est appliquée au port de sortie du FNB58. » Le reste (protocoles pris en charge, PD indisponible par USB) va dans une info-bulle ou dans Aide.
- Onglet Hors-ligne (1153-1156) : supprimer le paragraphe. Le texte du bouton (« Importer depuis l'appareil ») suffit, avec une info-bulle « Récupère la courbe enregistrée sur l'appareil sans PC (tension et courant) ». `lbl_off` (1171-1174) devient un bandeau de stats en paires clé–valeur, comme le bandeau Window de Nordic : Points, Cadence, Durée, V min–max, I max, P max, Capacité, Énergie.
- `guess_charge_mode` (441-487) : textes courts. Par exemple « VBUS variable (PPS / AVS / QC 3) » au lieu de « Tension non standard → PPS / AVS / QC3 probable ».
- Casse de phrase partout. « Session : en charge » (1613).
- Plan d'étapes (886-927) :
  - une **barre d'outils d'icônes au-dessus du tableau** : Ajouter, Supprimer, Monter, Descendre, Vider, Importer, Exporter ;
  - une **ligne de commande en dessous** : Démarrer, Pause, Arrêter, Boucler, état ;
  - cela remplace les deux rangées coupées à « Vider ».
- `lbl_trig` (874-876, 963, 977, 1026) : 9 pt Semibold, icône d'état à gauche (`ok` / `warn` / `error`), plus de 15 px gras coloré.

---

## 9. Tableaux

- Statistiques (1264-1273) :
  - en-têtes « Min · Max · Moyenne · Actuel » ;
  - police d'interface 9 pt `tnum` au lieu de `QFont("Consolas", 13)` ;
  - **alignement à droite** (`Qt.AlignRight | Qt.AlignVCenter`, 1624) ;
  - `setAlternatingRowColors(True)`, `verticalHeader` en `text_2` ;
  - grille `divider`, en-tête sans fond (`QHeaderView::section { background: transparent; border:none; border-bottom:1px solid divider; }`) ;
  - le chiffre « Actuel » en Semibold.
- Plan : mêmes règles. Durée alignée à droite, en secondes avec unité.

---

## 10. Liste de changements par priorité (plus fort impact visuel d'abord)

| P | Changement | Emplacement dans le code | Effort |
|---|---|---|---|
| **P0a** | Virgule sur les axes Y (`FrAxis`) | nouvelle classe près de `TimeAxis` (430) ; 825, 1182 | 10 min |
| **P0b** | Le rouge n'est plus l'état coché par défaut. Seul l'enregistrement est rouge. Démo devient un menu avec statut `warn`. | QSS 1694 ; 607 | 10 min |
| **P0c** | Raccourcis : retirer Ctrl+Z et Espace global, ajouter Ctrl+Espace et Espace limité au graphique | 600, 602 | 10 min |
| **P0d** | Retirer tous les glyphes Unicode et emoji des libellés | 597, 599, 601, 870, 916-918, 1159, 1298, 1455, 1467, 1502, 1541, 1605 | 15 min |
| **P1** | Palette neutre + `QPalette` claire et sombre qui suit Windows. QSS réduit et généré depuis le thème. Courbes recolorées. **Doit retirer `font-size:13px` du QSS global (1688) et poser `app.setFont(Segoe UI Variable Text 9 pt)`**, sinon P2 ne fonctionne pas (§3.3). | `COLORS` 79-82 ; `DARK_QSS` 1687-1706 ; `main` 1710-1714 ; 803, 1176 | 2-3 h |
| **P2** | Panneau Mesures (`Readout`) : une couleur, pastille, `tnum` via `setFont` (jamais via QSS), unités séparées, alarme sobre | `ValueCard` 491-531 ; 620-636 ; 1594-1600 ; compteurs 674-691 ; protocole 638-651 | 2 h |
| **P3** | Icônes Fluent SVG (`make_icon`, dossier `icons/`, `--add-data`) + barre d'outils en 3 groupes, 16 px | 587-610 ; README (build) | 1-2 h |
| **P4** | Barre de menus (§5.3) + barre d'état (§5.5) ; `lbl_status`, `lbl_rate`, `lbl_rec` déplacés ; titre dynamique ; icône d'application | 550, 587-610, 590-595, 736, 748, 1295-1305, 1399, 1502, 1587 | 2-3 h |
| **P5** | Style des graphiques (`style_plot`, 1 px, grille, étiquette dans le tracé, curseur pointillé, valeur au curseur dans chaque tracé) + `V I P D T` / Suivre dans le coin des onglets + segments de fenêtre dans la barre d'outils (§5.1, §7.4) | 773-846, 1175-1193, 1567-1582, 1710 ; 777-801 | 2 h |
| **P6** | Typographie restante : `num_font()` avec `tnum` partout où il y a des chiffres, Consolas réservée au journal, suppression des `font-size:` en px restants dans les `setStyleSheet` locaux | 505-507, 681-682, 799, 876, 1173, 1271, 1701 | 1 h |
| **P7** | Texte : paragraphes → ligne d'avertissement ou info-bulles, casse de phrase, libellés courts | 852-859, 1153-1156, 1603-1606, 1613, 441-487 | 1 h |
| **P8** | Espacement à l'échelle de 4 px ; sections à filet au lieu de QGroupBox arrondies ; barre d'outils du plan | 500, 615, 619, 628, 655, 776, 790, 894-927, 1689 | 1-2 h |
| **P9** | Statistiques alignées à droite, `tnum`, lignes alternées | 1264-1273, 1617-1625 | 20 min |
| **P10** | Bandeau de stats hors-ligne en paires clé–valeur | 1171-1174, 1238-1242 | 30 min |
| **P11** | Journal → `QDockWidget` en bas ; Réglages → Outils › Options… (`QDialog`) | 669-671, 693-768 | 2 h |
| **P12** | Fonction : sélection Maj + glisser + bandeau Fenêtre / Sélection (moyenne, max, Δt, mAh) ; minimap facultative | `_build_graph_tab` 773-810 ; `_mouse_moved` 1567 | ½ journée |

Ordre conseillé : P0 (≈ 45 min, la gêne disparaît déjà en grande partie) → P1 + P2 (le plus gros saut visuel) → P3 + P4 (le « vrai logiciel ») → le reste.

---

## 11. Vérification après implémentation

- **Ne pas lancer l'application pour des captures si le FNB58 est branché** : `__init__` appelle `start_acq(demo=False)` (583) **avant** que `--demo` soit traité (1717-1719). Même avec `--demo`, l'application ouvre donc d'abord le vrai périphérique HID. Débrancher l'appareil, ou passer le mode démo au constructeur avant `start_acq`.
- `python -m py_compile fnb58_studio.py` (= `node --check` côté Python).
- Captures à 1280×694 logiques, en thème clair **et** sombre (`styleHints().setColorScheme`). Contrôler :
  - aucun glyphe emoji ;
  - virgule sur les axes ;
  - le rouge n'apparaît qu'en enregistrement ou en alarme ;
  - les chiffres ne « dansent » pas (`tnum`) ;
  - la barre d'état est complète.
- Build `--onefile`, puis vérifier sur l'exe que les **icônes SVG s'affichent** : c'est le point de panne habituel quand `QtSvg` ou `--add-data` manque.
- Test clavier : Espace sur une case cochée a le focus (elle doit se cocher, pas figer). Ctrl+Z dans un champ (Annuler, pas de remise à zéro).

---

## 12. Sources

Vérifiées (lues ou téléchargées le 2026-12-05) :
- Joulescope UI, dépôt : https://github.com/jetperch/pyjoulescope_ui
  - schéma sombre : https://raw.githubusercontent.com/jetperch/pyjoulescope_ui/main/joulescope_ui/styles/color_scheme_dark.txt
  - schéma clair : https://raw.githubusercontent.com/jetperch/pyjoulescope_ui/main/joulescope_ui/styles/color_scheme_light.txt
  - polices : https://raw.githubusercontent.com/jetperch/pyjoulescope_ui/main/joulescope_ui/styles/font_scheme_js1.txt
  - couleurs du graphique : https://raw.githubusercontent.com/jetperch/pyjoulescope_ui/main/joulescope_ui/widgets/waveform/styles/color_scheme_dark.txt
  - multimètre (couleurs et polices) : https://raw.githubusercontent.com/jetperch/pyjoulescope_ui/main/joulescope_ui/widgets/value/styles/color_scheme_dark.txt et `.../font_scheme_js1.txt`
  - captures : https://raw.githubusercontent.com/jetperch/pyjoulescope_ui/main/docs/oscilloscope.png et https://raw.githubusercontent.com/jetperch/pyjoulescope_ui/main/docs/multimeter.png
  - PyPI : https://pypi.org/project/joulescope-ui/1.1.11
- Nordic Power Profiler :
  - doc : https://docs.nordicsemi.com/r/bundle/nrf-connect-for-desktop/page/app/pc-nrfconnect-ppk/using_ppk_app.html
  - source de la doc d'interface : https://github.com/NordicSemiconductor/pc-nrfconnect-ppk/blob/main/doc/docs/overview.md
  - capture : https://raw.githubusercontent.com/NordicSemiconductor/pc-nrfconnect-ppk/main/doc/docs/screenshots/ppk2_standard_view_connected.png
- Microsoft, typographie Windows 11 : https://learn.microsoft.com/en-us/windows/apps/design/signature-experiences/typography
- Microsoft, police Segoe Fluent Icons (licence, tailles, points de code) : https://learn.microsoft.com/en-us/windows/apps/design/style/segoe-fluent-icons-font
- Fluent UI System Icons (MIT, noms de fichiers vérifiés via l'API GitHub) : https://github.com/microsoft/fluentui-system-icons
- Saleae Logic 2, marqueurs et mesures : https://www.saleae.com/support/logic-software/viewing-and-analyzing-data/measurements-timing-markers
- Keysight BenchVue DMM :
  - https://helpfiles.keysight.com/Standalone_BenchVueSoftware_PW_HelpFiles/PWDMMApp/Content/Welcome.htm
  - https://helpfiles.keysight.com/Standalone_BenchVueSoftware_PW_HelpFiles/PWDMMApp/Content/GUI/Data%20Logger/Data%20Logger%20Mode.htm

Consultées sans vérification complète (extraits de recherche seulement) :
- Qoitech Otii 3 :
  - https://docs.qoitech.com/user-manual/otii/software/otii3-desktop-app
  - https://docs.qoitech.com/user-manual/otii3/additional-features/notifications
  - (pages renvoyant 404 lors de la lecture directe)
- ChargerLAB POWER-Z KM003C :
  - https://www.chargerlab.com/km003c-km002c-technical-support
  - https://www.chargerlab.com/v207-the-new-software-version-of-chargerlab-power-z-km003c/
  - https://gigazine.net/gsc_news/en/20250308-power-z-km003c-update
- Joulescope JS220 User's Guide (PDF) : https://assets.testequity.com/te1/Documents/pdf/joulescope/Joulescope_JS220_Users_Guide-v1_9_0125.pdf
- Lucide (licence ISC) : https://lucide.dev — Tabler Icons (licence MIT) : https://tabler.io/icons

Non couverts (aucune source exploitable obtenue) : Monsoon PowerTool, Rohde & Schwarz, Rigol, Siglent.

Mesures locales (PySide6 6.12.1 sur cette machine) :
- largeurs de chiffres par police (§3.3) ;
- hauteurs de barres en Fusion 9 pt :
  - menu 21, barre d'état 22 ;
  - barre d'outils 16 px : 31 sans QSS, 35 avec le QSS proposé ; actuelle : 41 ;
  - onglets : 28 sans QSS, 24 avec `padding:4px 12px`, 30 avec le QSS actuel ;
- largeurs : barre d'onglets 492 px (6 onglets) / 357 px (4 onglets) ; ligne de contrôles complète 504 px ;
- priorité QSS/`setFont` : 9,75 pt imposés par `font-size:13px` au lieu de 20 pt ;
- accent système lu par Fusion : `#4cc2ff` ;
- `availableGeometry` 1280×694 à DPR 1,5 ;
- présence de `setColorScheme`, `colorSchemeChanged`, `QFont.setFeature`, et des styles `windows11` et `Fusion`.
