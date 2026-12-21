# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "First Layer Strip"
# description = "Prints a one-layer test strip along the front edge of the bed before the part's first layer, so the first layer can be tuned live (Z offset). If the part is in the way, the strip moves aside, gets shorter or goes to the back edge. On Klipper the strip is a separate object that can be cancelled with Exclude Object."
# version = "0.4.0"
# ///
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vladimir Gamalyan
# https://github.com/vladimirgamalyan/orcaslicer-first-layer-strip
"""First Layer Strip: тестовая лента первого слоя.

Плагин типа slicing pipeline. На шаге psGCodePostProcess он дописывает в готовый G-code
ленту в один слой вдоль оси X у края стола:

* один контур по периметру ленты;
* заполнение короткими линиями вдоль оси Y, слева направо: по ним видно, как меняется
  первый слой после каждой правки Z-offset во время печати.

Лента печатается после стартового G-code и до первого слоя детали. На Klipper она
оформлена отдельным объектом (EXCLUDE_OBJECT_*): её можно отменить из Fluidd/Mainsail,
а адаптивная сетка стола и продувка KAMP учитывают её область.

Место ленты (с 0.2.0). Стол должен быть прямоугольным; запретные зоны стола
(bed_exclude_area) лента обходит, при печати по объектам учитываются первые слои всех
объектов. Обычное место - у переднего края, по центру (или с x_start_mm).
Если там мешает первый слой детали (вместе с юбкой, каймой, поддержками), лента:
1. сдвигается вдоль переднего края туда, где помещается целиком;
2. иначе занимает самый длинный свободный участок у переднего края, если он не короче
   min_length_mm;
3. иначе то же самое у заднего края.
Если места нет нигде, плагин возвращает ошибку, и OrcaSlicer не даёт экспортировать или
отправить G-code: печать без ленты - только если выключить плагин в пресете процесса.

Ширину линии и высоту слоя ленты можно задать в настройках (line_width_mm,
layer_height_mm, с 0.3.0); по умолчанию они как у первого слоя в пресете процесса.

Тексты - на английском, русском, немецком, испанском, французском, португальском
(бразильском) и китайском (упрощённом и традиционном), по языку OrcaSlicer (настройка
language: auto или код языка).
Вся логика - чистые функции без `orca`; их проверяют тесты в tests/ и утилита
tools/add_strip.py.
"""

from __future__ import annotations

import json
import math
import string
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace

try:
    import orca
except ModuleNotFoundError:  # вне OrcaSlicer: тесты и tools/
    orca = None

CAPABILITY_NAME = "First Layer Strip"
OBJECT_NAME = "first_layer_strip"
START_MARK = "; FIRST_LAYER_STRIP_START"
END_MARK = "; FIRST_LAYER_STRIP_END"
# Маркер смены слоя: обычный вариант OrcaSlicer и вариант для принтеров Bambu Lab.
LAYER_MARKERS = (";LAYER_CHANGE", "; CHANGE_LAYER")

DEFAULTS = {
    "length_mm": 180.0,  # длина ленты вдоль X (по центру - не длиннее стола без отступов)
    "min_length_mm": 60.0,  # самая короткая лента, если полная не помещается рядом с деталью
    "width_mm": 12.0,  # ширина ленты вдоль Y
    "line_width_mm": None,  # ширина линии ленты; None - как у первого слоя в пресете
    "layer_height_mm": None,  # высота слоя ленты; None - как у первого слоя в пресете
    "edge_margin_mm": 5.0,  # отступ от края стола
    "x_start_mm": None,  # левый край ленты; None - лента по центру стола
    "speed_mm_s": 25.0,  # скорость печати ленты
    "clearance_mm": 3.0,  # минимальный зазор между лентой и первым слоем детали
    "flow_percent": 100.0,  # поток ленты относительно расчётного
    "language": "auto",  # язык сообщений: auto (как у OrcaSlicer) или код из MESSAGES
}
# Старые имена настроек -> новые (OrcaSlicer хранит сохранённые настройки как есть).
LEGACY_KEYS = {"front_margin_mm": "edge_margin_mm"}

LIFT_MM = 1.0  # подъём сопла над лентой для перемещений к ней и от неё
Z_FEED = 600  # мм/мин для перемещений по Z
INFILL_OVERLAP = 0.15  # перекрытие линий заполнения с контуром, доля ширины линии
ARC_STEP_MM = 1.0  # шаг разбиения дуг G2/G3 при проверке наложения
HINT_MIN_LENGTH_MM = 20.0  # короче этого уменьшать min_length_mm не предлагаем


# ---------------------------------------------------------------------------
# Тексты

MESSAGES = {
    "en": {
        "settings_json": "Plugin settings are not valid JSON: {error}",
        "settings_object": "Plugin settings must be a JSON object.",
        "settings_unknown": "Unknown plugin settings: {keys}.",
        "settings_number": "Setting {key} must be a number, not {value}.",
        "settings_positive": "Setting {key} must be greater than zero.",
        "settings_negative": "Setting {key} cannot be negative.",
        "settings_language": ("Setting language must be auto or one of the codes {languages}, not "
                              "{value}."),
        "param_missing": "The slicing settings have no {key} parameter.",
        "param_bad": "Cannot read parameter {key} = {value}.",
        "width_bad": "Cannot read line width {value}.",
        "bed_missing": "The slicing settings have no bed shape (printable_area).",
        "bed_bad": "Cannot read the bed shape printable_area = {value}.",
        "no_fit": ("The strip X {x0}..{x1}, Y {y0}..{y1} mm does not fit on the bed "
                   "X {bx0}..{bx1}, Y {by0}..{by1} mm. Make the strip shorter or change its "
                   "position in the plugin settings."),
        "too_narrow": ("The strip width of {width} mm is too small for a {line} mm line: "
                       "it needs at least {need} mm."),
        "line_width_bad": ("line_width_mm = {width} does not suit a {nozzle} mm nozzle: use "
                           "{lo}..{hi} mm."),
        "layer_height_bad": ("layer_height_mm = {height} is too thick for a {nozzle} mm nozzle: "
                             "at most {max} mm (80% of the nozzle)."),
        "layer_vs_line": ("The strip layer height ({height} mm) must be smaller than its line "
                          "width ({width} mm)."),
        "bed_not_rect": ("The bed is not a rectangle (printable_area): the plugin only works "
                         "with rectangular beds."),
        "no_layer_z": ("The objects are printed one by one, but the G-code has no layer heights "
                       "(;Z:) after the layer changes, so the first layers of all objects cannot "
                       "be found."),
        "no_room": ("There is no room for the test strip: the part's first layer (with skirt, "
                    "brim and supports) takes up both the front and the back edge of the bed.\n"
                    "The longest free stretch is {front} mm at the front edge and {back} mm at "
                    "the back edge; the strip must be at least {min} mm long (min_length_mm) and "
                    "at least {clearance} mm away from the part.\n"
                    "{hints}"
                    "To print without the strip, turn the plugin off: clear the Slicing Pipeline "
                    "Plugin field in the process preset."),
        "hint_shift": "You can move the model back (along Y) by about {shift} mm.\n",
        "hint_min": "You can lower min_length_mm to {length} mm.\n",
        "no_layer": ("No layer change marker (;LAYER_CHANGE) in the G-code: there is no way "
                     "to tell where to insert the strip."),
        "already": "the strip is already there, the file is unchanged",
        "added": "{length}x{width} mm strip {where}: X {x0}..{x1}, Y {y0}..{y1}",
        "where_front": "at the front edge",
        "where_back": "at the back edge",
        "note_back": "no room at the front edge",
        "note_moved": "moved sideways: the part is in the way at the usual place",
        "note_shortened": "shortened: a full-length strip does not fit next to the part",
        "klipper_object": "Klipper object {name}",
        "no_defines": ("the G-code has no EXCLUDE_OBJECT_DEFINE (Exclude objects is off), so the "
                       "strip cannot be cancelled on its own"),
        "no_gcode": "no G-code file",
        "separator": "; ",
    },
    "ru": {
        "settings_json": "Настройки плагина не читаются как JSON: {error}",
        "settings_object": "Настройки плагина должны быть JSON-объектом.",
        "settings_unknown": "Неизвестные настройки плагина: {keys}.",
        "settings_number": "Настройка {key} должна быть числом, а не {value}.",
        "settings_positive": "Настройка {key} должна быть больше нуля.",
        "settings_negative": "Настройка {key} не может быть отрицательной.",
        "settings_language": ("Настройка language: auto или один из кодов {languages}, а не "
                              "{value}."),
        "param_missing": "В настройках слайса нет параметра {key}.",
        "param_bad": "Не удалось прочитать параметр {key} = {value}.",
        "width_bad": "Не удалось прочитать ширину линии {value}.",
        "bed_missing": "В настройках слайса нет формы стола (printable_area).",
        "bed_bad": "Не удалось прочитать форму стола printable_area = {value}.",
        "no_fit": ("Лента X {x0}..{x1}, Y {y0}..{y1} мм не помещается на стол "
                   "X {bx0}..{bx1}, Y {by0}..{by1} мм. Уменьшите длину ленты или поправьте её "
                   "положение в настройках плагина."),
        "too_narrow": ("Ширина ленты {width} мм слишком мала для линии {line} мм: нужно хотя "
                       "бы {need} мм."),
        "line_width_bad": ("line_width_mm = {width} не подходит к соплу {nozzle} мм: нужно "
                           "{lo}..{hi} мм."),
        "layer_height_bad": ("layer_height_mm = {height} слишком толсто для сопла {nozzle} мм: "
                             "не больше {max} мм (80% сопла)."),
        "layer_vs_line": ("Высота слоя ленты ({height} мм) должна быть меньше ширины её линии "
                          "({width} мм)."),
        "bed_not_rect": ("Стол не прямоугольный (printable_area): плагин работает только с "
                         "прямоугольными столами."),
        "no_layer_z": ("Детали печатаются по очереди, но в G-code нет высот слоёв (;Z:) после "
                       "смены слоя, поэтому первые слои всех деталей не найти."),
        "no_room": ("Для тестовой ленты нет места: первый слой детали (вместе с юбкой, каймой и "
                    "поддержками) занимает и передний, и задний край стола.\n"
                    "Самый длинный свободный участок у переднего края — {front} мм, у заднего — "
                    "{back} мм, а лента должна быть не короче {min} мм (min_length_mm) и не "
                    "ближе {clearance} мм к детали.\n"
                    "{hints}"
                    "Чтобы напечатать без ленты, выключите плагин: в пресете процесса очистите "
                    "поле «Плагин конвейера нарезки» (Slicing Pipeline Plugin)."),
        "hint_shift": "Можно сдвинуть модель назад (по Y) примерно на {shift} мм.\n",
        "hint_min": "Можно уменьшить min_length_mm до {length} мм.\n",
        "no_layer": ("В G-code не найден маркер смены слоя (;LAYER_CHANGE): не понятно, куда "
                     "вставлять ленту."),
        "already": "лента уже добавлена, файл не изменён",
        "added": "лента {length}x{width} мм {where}: X {x0}..{x1}, Y {y0}..{y1}",
        "where_front": "у переднего края",
        "where_back": "у заднего края",
        "note_back": "у переднего края нет места",
        "note_moved": "сдвинута в сторону: на обычном месте мешает деталь",
        "note_shortened": "укорочена: полная лента не помещается рядом с деталью",
        "klipper_object": "объект Klipper {name}",
        "no_defines": ("в G-code нет EXCLUDE_OBJECT_DEFINE (опция Exclude objects выключена), "
                       "поэтому ленту нельзя отменить отдельно"),
        "no_gcode": "нет файла G-code",
        "separator": "; ",
    },
    "de": {
        "settings_json": "Die Plugin-Einstellungen sind kein gültiges JSON: {error}",
        "settings_object": "Die Plugin-Einstellungen müssen ein JSON-Objekt sein.",
        "settings_unknown": "Unbekannte Plugin-Einstellungen: {keys}.",
        "settings_number": "Die Einstellung {key} muss eine Zahl sein, nicht {value}.",
        "settings_positive": "Die Einstellung {key} muss größer als null sein.",
        "settings_negative": "Die Einstellung {key} darf nicht negativ sein.",
        "settings_language": ("Die Einstellung language muss auto oder einer der Codes "
                              "{languages} sein, nicht {value}."),
        "param_missing": "In den Slicing-Einstellungen fehlt der Parameter {key}.",
        "param_bad": "Der Parameter {key} = {value} ist nicht lesbar.",
        "width_bad": "Die Linienbreite {value} ist nicht lesbar.",
        "bed_missing": "In den Slicing-Einstellungen fehlt die Bettform (printable_area).",
        "bed_bad": "Die Bettform printable_area = {value} ist nicht lesbar.",
        "no_fit": ("Der Streifen X {x0}..{x1}, Y {y0}..{y1} mm passt nicht auf das Bett X "
                   "{bx0}..{bx1}, Y {by0}..{by1} mm. Machen Sie den Streifen kürzer oder ändern "
                   "Sie seine Position in den Plugin-Einstellungen."),
        "too_narrow": ("Die Streifenbreite von {width} mm ist für eine {line}-mm-Linie zu klein: "
                       "Nötig sind mindestens {need} mm."),
        "line_width_bad": ("line_width_mm = {width} passt nicht zu einer {nozzle}-mm-Düse: "
                           "Zulässig sind {lo}..{hi} mm."),
        "layer_height_bad": ("layer_height_mm = {height} ist für eine {nozzle}-mm-Düse zu hoch: "
                             "höchstens {max} mm (80 % der Düse)."),
        "layer_vs_line": ("Die Schichthöhe des Streifens ({height} mm) muss kleiner sein als "
                          "seine Linienbreite ({width} mm)."),
        "bed_not_rect": ("Das Bett ist nicht rechteckig (printable_area): Das Plugin funktioniert "
                         "nur mit rechteckigen Betten."),
        "no_layer_z": ("Die Objekte werden nacheinander gedruckt, aber im G-Code stehen nach den "
                       "Schichtwechseln keine Schichthöhen (;Z:), daher lassen sich die ersten "
                       "Schichten aller Objekte nicht finden."),
        "no_room": ("Für den Teststreifen ist kein Platz: Die erste Schicht des Teils (mit "
                    "Umrandung, Rand (Brim) und Stützen) belegt sowohl den vorderen als auch den "
                    "hinteren Bettrand.\nDer längste freie Abschnitt ist {front} mm am vorderen "
                    "und {back} mm am hinteren Rand; der Streifen muss mindestens {min} mm lang "
                    "sein (min_length_mm) und mindestens {clearance} mm Abstand zum Teil "
                    "haben.\n{hints}Um ohne Streifen zu drucken, schalten Sie das Plugin aus: "
                    "Leeren Sie im Prozessprofil das Feld „Slicing-Pipeline-Plugin“."),
        "hint_shift": ("Sie können das Modell um etwa {shift} mm nach hinten (entlang Y) "
                       "verschieben.\n"),
        "hint_min": "Sie können min_length_mm auf {length} mm senken.\n",
        "no_layer": ("Im G-Code fehlt die Schichtwechsel-Markierung (;LAYER_CHANGE): Es ist nicht "
                     "erkennbar, wo der Streifen eingefügt werden soll."),
        "already": "der Streifen ist bereits vorhanden, die Datei bleibt unverändert",
        "added": "Streifen {length}x{width} mm {where}: X {x0}..{x1}, Y {y0}..{y1}",
        "where_front": "am vorderen Rand",
        "where_back": "am hinteren Rand",
        "note_back": "am vorderen Rand ist kein Platz",
        "note_moved": "zur Seite verschoben: Am üblichen Platz ist das Teil im Weg",
        "note_shortened": "gekürzt: Ein Streifen voller Länge passt nicht neben das Teil",
        "klipper_object": "Klipper-Objekt {name}",
        "no_defines": ("im G-Code fehlt EXCLUDE_OBJECT_DEFINE („Objekte ausschließen“ ist aus), "
                       "daher lässt sich der Streifen nicht einzeln abbrechen"),
        "no_gcode": "keine G-Code-Datei",
        "separator": "; ",
    },
    "es": {
        "settings_json": "Los ajustes del plugin no son un JSON válido: {error}",
        "settings_object": "Los ajustes del plugin deben ser un objeto JSON.",
        "settings_unknown": "Ajustes del plugin desconocidos: {keys}.",
        "settings_number": "El ajuste {key} debe ser un número, no {value}.",
        "settings_positive": "El ajuste {key} debe ser mayor que cero.",
        "settings_negative": "El ajuste {key} no puede ser negativo.",
        "settings_language": ("El ajuste language debe ser auto o uno de los códigos {languages}, "
                              "no {value}."),
        "param_missing": "Los ajustes de laminado no tienen el parámetro {key}.",
        "param_bad": "No se puede leer el parámetro {key} = {value}.",
        "width_bad": "No se puede leer el ancho de línea {value}.",
        "bed_missing": "Los ajustes de laminado no tienen la forma de la cama (printable_area).",
        "bed_bad": "No se puede leer la forma de la cama printable_area = {value}.",
        "no_fit": ("La tira X {x0}..{x1}, Y {y0}..{y1} mm no cabe en la cama X {bx0}..{bx1}, Y "
                   "{by0}..{by1} mm. Acorte la tira o cambie su posición en los ajustes del "
                   "plugin."),
        "too_narrow": ("El ancho de la tira, {width} mm, es demasiado pequeño para una línea de "
                       "{line} mm: hace falta al menos {need} mm."),
        "line_width_bad": ("line_width_mm = {width} no sirve para una boquilla de {nozzle} mm: "
                           "use {lo}..{hi} mm."),
        "layer_height_bad": ("layer_height_mm = {height} es demasiado alta para una boquilla de "
                             "{nozzle} mm: como máximo {max} mm (80 % de la boquilla)."),
        "layer_vs_line": ("La altura de capa de la tira ({height} mm) debe ser menor que su ancho "
                          "de línea ({width} mm)."),
        "bed_not_rect": ("La cama no es rectangular (printable_area): el plugin solo funciona con "
                         "camas rectangulares."),
        "no_layer_z": ("Los objetos se imprimen uno a uno, pero el G-code no tiene alturas de "
                       "capa (;Z:) después de los cambios de capa, así que no se pueden encontrar "
                       "las primeras capas de todos los objetos."),
        "no_room": ("No hay sitio para la tira de prueba: la primera capa de la pieza (con falda, "
                    "borde de adherencia y soportes) ocupa tanto el borde delantero como el "
                    "trasero de la cama.\nEl tramo libre más largo mide {front} mm en el borde "
                    "delantero y {back} mm en el trasero; la tira debe medir al menos {min} mm "
                    "(min_length_mm) y quedar al menos a {clearance} mm de la pieza.\n{hints}Para "
                    "imprimir sin la tira, desactive el plugin: vacíe el campo «Plugin de la "
                    "canalización de laminado» (Slicing Pipeline Plugin) en el perfil de proceso."),
        "hint_shift": "Puede mover el modelo hacia atrás (en Y) unos {shift} mm.\n",
        "hint_min": "Puede bajar min_length_mm a {length} mm.\n",
        "no_layer": ("El G-code no tiene el marcador de cambio de capa (;LAYER_CHANGE): no se "
                     "sabe dónde insertar la tira."),
        "already": "la tira ya está, el archivo no cambia",
        "added": "tira de {length}x{width} mm {where}: X {x0}..{x1}, Y {y0}..{y1}",
        "where_front": "en el borde delantero",
        "where_back": "en el borde trasero",
        "note_back": "no hay sitio en el borde delantero",
        "note_moved": "desplazada a un lado: la pieza estorba en el sitio habitual",
        "note_shortened": "acortada: una tira completa no cabe junto a la pieza",
        "klipper_object": "objeto de Klipper {name}",
        "no_defines": ("el G-code no tiene EXCLUDE_OBJECT_DEFINE (Excluir objetos está "
                       "desactivado), así que la tira no se puede cancelar por separado"),
        "no_gcode": "no hay archivo G-code",
        "separator": "; ",
    },
    "fr": {
        "settings_json": "Les réglages du plugin ne sont pas un JSON valide\u00a0: {error}",
        "settings_object": "Les réglages du plugin doivent être un objet JSON.",
        "settings_unknown": "Réglages du plugin inconnus\u00a0: {keys}.",
        "settings_number": "Le réglage {key} doit être un nombre, pas {value}.",
        "settings_positive": "Le réglage {key} doit être supérieur à zéro.",
        "settings_negative": "Le réglage {key} ne peut pas être négatif.",
        "settings_language": ("Le réglage language doit valoir auto ou l’un des codes "
                              "{languages}, pas {value}."),
        "param_missing": "Les réglages de découpe n’ont pas de paramètre {key}.",
        "param_bad": "Impossible de lire le paramètre {key} = {value}.",
        "width_bad": "Impossible de lire la largeur de ligne {value}.",
        "bed_missing": "Les réglages de découpe n’ont pas de forme de plateau (printable_area).",
        "bed_bad": "Impossible de lire la forme du plateau printable_area = {value}.",
        "no_fit": ("La bande X {x0}..{x1}, Y {y0}..{y1} mm ne tient pas sur le plateau X "
                   "{bx0}..{bx1}, Y {by0}..{by1} mm. Raccourcissez la bande ou changez sa "
                   "position dans les réglages du plugin."),
        "too_narrow": ("La largeur de bande de {width} mm est trop faible pour une ligne de "
                       "{line} mm\u00a0: il faut au moins {need} mm."),
        "line_width_bad": ("line_width_mm = {width} ne convient pas à une buse de {nozzle} "
                           "mm\u00a0: utilisez {lo}..{hi} mm."),
        "layer_height_bad": ("layer_height_mm = {height} est trop élevée pour une buse de "
                             "{nozzle} mm\u00a0: au plus {max} mm (80\u00a0% de la buse)."),
        "layer_vs_line": ("La hauteur de couche de la bande ({height} mm) doit être inférieure à "
                          "sa largeur de ligne ({width} mm)."),
        "bed_not_rect": ("Le plateau n’est pas rectangulaire (printable_area)\u00a0: le plugin ne "
                         "fonctionne qu’avec des plateaux rectangulaires."),
        "no_layer_z": ("Les objets sont imprimés l’un après l’autre, mais le G-code n’indique pas "
                       "la hauteur des couches (;Z:) après les changements de couche\u00a0: "
                       "impossible de trouver les premières couches de tous les objets."),
        "no_room": ("Pas de place pour la bande de test\u00a0: la première couche de la pièce "
                    "(avec jupe, bordure et supports) occupe à la fois le bord avant et le bord "
                    "arrière du plateau.\nLe plus long segment libre mesure {front} mm au bord "
                    "avant et {back} mm au bord arrière\u00a0; la bande doit mesurer au moins "
                    "{min} mm (min_length_mm) et rester à au moins {clearance} mm de la "
                    "pièce.\n{hints}Pour imprimer sans la bande, désactivez le plugin\u00a0: "
                    "videz le champ «\u00a0Plugin de pipeline de découpe\u00a0» (Slicing Pipeline "
                    "Plugin) du préréglage de traitement."),
        "hint_shift": "Vous pouvez reculer le modèle (selon Y) d’environ {shift} mm.\n",
        "hint_min": "Vous pouvez réduire min_length_mm à {length} mm.\n",
        "no_layer": ("Aucun marqueur de changement de couche (;LAYER_CHANGE) dans le "
                     "G-code\u00a0: impossible de savoir où insérer la bande."),
        "already": "la bande est déjà là, le fichier n’est pas modifié",
        "added": "bande de {length}x{width} mm {where}\u00a0: X {x0}..{x1}, Y {y0}..{y1}",
        "where_front": "au bord avant",
        "where_back": "au bord arrière",
        "note_back": "pas de place au bord avant",
        "note_moved": "décalée sur le côté\u00a0: la pièce gêne à l’emplacement habituel",
        "note_shortened": ("raccourcie\u00a0: une bande pleine longueur ne tient pas à côté de la "
                           "pièce"),
        "klipper_object": "objet Klipper {name}",
        "no_defines": ("le G-code n’a pas d’EXCLUDE_OBJECT_DEFINE (Exclure des objets est "
                       "désactivé), la bande ne peut donc pas être annulée seule"),
        "no_gcode": "pas de fichier G-code",
        "separator": "\u00a0; ",
    },
    "pt_BR": {
        "settings_json": "As configurações do plugin não são um JSON válido: {error}",
        "settings_object": "As configurações do plugin devem ser um objeto JSON.",
        "settings_unknown": "Configurações do plugin desconhecidas: {keys}.",
        "settings_number": "A configuração {key} deve ser um número, não {value}.",
        "settings_positive": "A configuração {key} deve ser maior que zero.",
        "settings_negative": "A configuração {key} não pode ser negativa.",
        "settings_language": ("A configuração language deve ser auto ou um dos códigos "
                              "{languages}, não {value}."),
        "param_missing": "As configurações de fatiamento não têm o parâmetro {key}.",
        "param_bad": "Não foi possível ler o parâmetro {key} = {value}.",
        "width_bad": "Não foi possível ler a largura de linha {value}.",
        "bed_missing": "As configurações de fatiamento não têm o formato da mesa (printable_area).",
        "bed_bad": "Não foi possível ler o formato da mesa printable_area = {value}.",
        "no_fit": ("A faixa X {x0}..{x1}, Y {y0}..{y1} mm não cabe na mesa X {bx0}..{bx1}, Y "
                   "{by0}..{by1} mm. Encurte a faixa ou mude a posição dela nas configurações do "
                   "plugin."),
        "too_narrow": ("A largura da faixa, {width} mm, é pequena demais para uma linha de {line} "
                       "mm: são necessários pelo menos {need} mm."),
        "line_width_bad": ("line_width_mm = {width} não serve para um bico de {nozzle} mm: use "
                           "{lo}..{hi} mm."),
        "layer_height_bad": ("layer_height_mm = {height} é alta demais para um bico de {nozzle} "
                             "mm: no máximo {max} mm (80% do bico)."),
        "layer_vs_line": ("A altura de camada da faixa ({height} mm) deve ser menor que a largura "
                          "da linha dela ({width} mm)."),
        "bed_not_rect": ("A mesa não é retangular (printable_area): o plugin só funciona com "
                         "mesas retangulares."),
        "no_layer_z": ("Os objetos são impressos um por vez, mas o G-code não tem alturas de "
                       "camada (;Z:) depois das trocas de camada, então não dá para encontrar as "
                       "primeiras camadas de todos os objetos."),
        "no_room": ("Não há espaço para a faixa de teste: a primeira camada da peça (com saia, "
                    "borda (brim) e suportes) ocupa tanto a beirada da frente quanto a de trás da "
                    "mesa.\nO maior trecho livre tem {front} mm na beirada da frente e {back} mm "
                    "na de trás; a faixa precisa ter pelo menos {min} mm (min_length_mm) e ficar "
                    "a pelo menos {clearance} mm da peça.\n{hints}Para imprimir sem a faixa, "
                    "desative o plugin: esvazie o campo “Plugin de Pipeline de Fatiamento” "
                    "(Slicing Pipeline Plugin) na predefinição de processo."),
        "hint_shift": "Você pode mover o modelo para trás (em Y) cerca de {shift} mm.\n",
        "hint_min": "Você pode reduzir min_length_mm para {length} mm.\n",
        "no_layer": ("Não há marcador de troca de camada (;LAYER_CHANGE) no G-code: não dá para "
                     "saber onde inserir a faixa."),
        "already": "a faixa já está lá, o arquivo não foi alterado",
        "added": "faixa de {length}x{width} mm {where}: X {x0}..{x1}, Y {y0}..{y1}",
        "where_front": "na beirada da frente",
        "where_back": "na beirada de trás",
        "note_back": "não há espaço na beirada da frente",
        "note_moved": "deslocada para o lado: a peça atrapalha no lugar de costume",
        "note_shortened": "encurtada: uma faixa inteira não cabe ao lado da peça",
        "klipper_object": "objeto do Klipper {name}",
        "no_defines": ("o G-code não tem EXCLUDE_OBJECT_DEFINE (Excluir objetos está desligado), "
                       "então a faixa não pode ser cancelada separadamente"),
        "no_gcode": "sem arquivo G-code",
        "separator": "; ",
    },
    "zh_CN": {
        "settings_json": "插件设置不是有效的 JSON：{error}",
        "settings_object": "插件设置必须是 JSON 对象。",
        "settings_unknown": "未知的插件设置：{keys}。",
        "settings_number": "设置 {key} 必须是数字，而不是 {value}。",
        "settings_positive": "设置 {key} 必须大于零。",
        "settings_negative": "设置 {key} 不能为负数。",
        "settings_language": "设置 language 必须是 auto 或 {languages} 之一，而不是 {value}。",
        "param_missing": "切片设置中没有参数 {key}。",
        "param_bad": "无法读取参数 {key} = {value}。",
        "width_bad": "无法读取线宽 {value}。",
        "bed_missing": "切片设置中没有热床形状（printable_area）。",
        "bed_bad": "无法读取热床形状 printable_area = {value}。",
        "no_fit": ("测试条 X {x0}..{x1}、Y {y0}..{y1} mm 放不进热床 X {bx0}..{bx1}、Y {by0}..{by1} mm。"
                   "请缩短测试条，或在插件设置中修改它的位置。"),
        "too_narrow": "测试条宽度 {width} mm 对 {line} mm 的线宽来说太窄：至少需要 {need} mm。",
        "line_width_bad": "line_width_mm = {width} 不适合 {nozzle} mm 喷嘴：请使用 {lo}..{hi} mm。",
        "layer_height_bad": ("layer_height_mm = {height} 对 {nozzle} mm 喷嘴来说太高：最多 {max} mm（喷嘴直径的 "
                             "80%）。"),
        "layer_vs_line": "测试条的层高（{height} mm）必须小于它的线宽（{width} mm）。",
        "bed_not_rect": "热床不是矩形（printable_area）：插件只支持矩形热床。",
        "no_layer_z": "对象逐个打印，但 G-code 中换层之后没有层高（;Z:），因此无法找到所有对象的首层。",
        "no_room": ("没有放测试条的位置：零件的首层（连同裙边、Brim 和支撑）同时占据了热床的前边缘和后边缘。\n最长的空闲段在前边缘为 {front} mm，在后边缘为 "
                    "{back} mm；测试条至少要 {min} mm 长（min_length_mm），并且距离零件至少 {clearance} mm。"
                    "\n{hints}如果要不带测试条打印，请关闭插件：在工艺预设中清空“切片流水线插件”（Slicing Pipeline Plugin）字段。"),
        "hint_shift": "可以把模型向后（沿 Y）移动约 {shift} mm。\n",
        "hint_min": "可以把 min_length_mm 减小到 {length} mm。\n",
        "no_layer": "G-code 中没有换层标记（;LAYER_CHANGE）：无法确定在哪里插入测试条。",
        "already": "测试条已存在，文件未修改",
        "added": "{where}的 {length}x{width} mm 测试条：X {x0}..{x1}，Y {y0}..{y1}",
        "where_front": "前边缘",
        "where_back": "后边缘",
        "note_back": "前边缘没有空间",
        "note_moved": "已移到一侧：常规位置被零件挡住",
        "note_shortened": "已缩短：完整长度的测试条放不到零件旁边",
        "klipper_object": "Klipper 对象 {name}",
        "no_defines": "G-code 中没有 EXCLUDE_OBJECT_DEFINE（“对象排除”未开启），因此无法单独取消测试条",
        "no_gcode": "没有 G-code 文件",
        "separator": "；",
    },
    "zh_TW": {
        "settings_json": "外掛設定不是有效的 JSON：{error}",
        "settings_object": "外掛設定必須是 JSON 物件。",
        "settings_unknown": "未知的外掛設定：{keys}。",
        "settings_number": "設定 {key} 必須是數字，而不是 {value}。",
        "settings_positive": "設定 {key} 必須大於零。",
        "settings_negative": "設定 {key} 不能為負數。",
        "settings_language": "設定 language 必須是 auto 或 {languages} 之一，而不是 {value}。",
        "param_missing": "切片設定中沒有參數 {key}。",
        "param_bad": "無法讀取參數 {key} = {value}。",
        "width_bad": "無法讀取線寬 {value}。",
        "bed_missing": "切片設定中沒有熱床形狀（printable_area）。",
        "bed_bad": "無法讀取熱床形狀 printable_area = {value}。",
        "no_fit": ("測試條 X {x0}..{x1}、Y {y0}..{y1} mm 放不進熱床 X {bx0}..{bx1}、Y {by0}..{by1} mm。"
                   "請縮短測試條，或在外掛設定中修改它的位置。"),
        "too_narrow": "測試條寬度 {width} mm 對 {line} mm 的線寬來說太窄：至少需要 {need} mm。",
        "line_width_bad": "line_width_mm = {width} 不適合 {nozzle} mm 噴嘴：請使用 {lo}..{hi} mm。",
        "layer_height_bad": ("layer_height_mm = {height} 對 {nozzle} mm 噴嘴來說太高：最多 {max} mm（噴嘴直徑的 "
                             "80%）。"),
        "layer_vs_line": "測試條的層高（{height} mm）必須小於它的線寬（{width} mm）。",
        "bed_not_rect": "熱床不是矩形（printable_area）：外掛只支援矩形熱床。",
        "no_layer_z": "物件逐一列印，但 G-code 中換層之後沒有層高（;Z:），因此無法找到所有物件的首層。",
        "no_room": ("沒有放測試條的位置：零件的首層（連同 Skirt、Brim 和支撐）同時佔據了熱床的前緣和後緣。\n最長的空閒段在前緣為 {front} mm，在後緣為 "
                    "{back} mm；測試條至少要 {min} mm 長（min_length_mm），並且距離零件至少 {clearance} mm。"
                    "\n{hints}如果要不帶測試條列印，請關閉外掛：在列印參數預設中清空「切片管線外掛」（Slicing Pipeline Plugin）欄位。"),
        "hint_shift": "可以把模型向後（沿 Y）移動約 {shift} mm。\n",
        "hint_min": "可以把 min_length_mm 減小到 {length} mm。\n",
        "no_layer": "G-code 中沒有換層標記（;LAYER_CHANGE）：無法確定在哪裡插入測試條。",
        "already": "測試條已存在，檔案未修改",
        "added": "{where}的 {length}x{width} mm 測試條：X {x0}..{x1}，Y {y0}..{y1}",
        "where_front": "前緣",
        "where_back": "後緣",
        "note_back": "前緣沒有空間",
        "note_moved": "已移到一側：常規位置被零件擋住",
        "note_shortened": "已縮短：完整長度的測試條放不到零件旁邊",
        "klipper_object": "Klipper 物件 {name}",
        "no_defines": "G-code 中沒有 EXCLUDE_OBJECT_DEFINE（「物件排除」未開啟），因此無法單獨取消測試條",
        "no_gcode": "沒有 G-code 檔案",
        "separator": "；",
    },
}

LANGUAGES = tuple(MESSAGES)
_language = "en"
# Китайский без региона - упрощённый; традиционный - для Тайваня, Гонконга, Макао и «Hant».
TRADITIONAL_CHINESE = ("tw", "hk", "mo", "hant")


def language_key(code: str | None) -> str | None:
    """Ключ MESSAGES по коду языка ("ru_RU" -> "ru", "zh-TW" -> "zh_TW", "pt" -> "pt_BR").

    Регион различается только у китайского; у остальных языков перевод один на все регионы.
    Без перевода - None.
    """
    lower = (code or "").strip().lower().replace("-", "_")
    base, _, region = lower.partition("_")
    if base == "zh":
        return "zh_TW" if region.split("_")[0] in TRADITIONAL_CHINESE else "zh_CN"
    return next((key for key in MESSAGES if key.lower().split("_")[0] == base), None)


def pick_language(code: str | None) -> str:
    """Язык плагина по коду языка OrcaSlicer ("ru_RU" -> "ru"); без перевода - "en"."""
    return language_key(code) or "en"


def set_language(language: str) -> None:
    global _language
    _language = language if language in MESSAGES else "en"


def current_language() -> str:
    return _language


def t(name: str, /, **params) -> str:
    """Строка на текущем языке; если её нет в переводе - английская."""
    text = MESSAGES[_language].get(name) or MESSAGES["en"][name]
    return text.format(**params) if params else text


def placeholders(text: str) -> set[str]:
    """Имена подстановок {name} в строке (для проверки переводов)."""
    return {field for _, field, _, _ in string.Formatter().parse(text) if field}


class StripError(Exception):
    """Ленту добавить нельзя; текст ошибки показывается пользователю."""


# ---------------------------------------------------------------------------
# Настройки плагина

@dataclass(frozen=True)
class StripSettings:
    length_mm: float
    min_length_mm: float
    width_mm: float
    edge_margin_mm: float
    x_start_mm: float | None
    speed_mm_s: float
    clearance_mm: float
    flow_percent: float
    language: str
    line_width_mm: float | None = None
    layer_height_mm: float | None = None


OPTIONAL_KEYS = ("x_start_mm", "line_width_mm", "layer_height_mm")  # null - значение по умолчанию


def load_settings(config_json: str | None) -> StripSettings:
    """Настройки capability (JSON из OrcaSlicer) поверх значений по умолчанию."""
    merged = dict(DEFAULTS)
    if config_json:
        try:
            saved = json.loads(config_json)
        except ValueError as exc:
            raise StripError(t("settings_json", error=exc)) from exc
        if not isinstance(saved, dict):
            raise StripError(t("settings_object"))
        saved = {LEGACY_KEYS.get(key, key): value for key, value in saved.items()}
        unknown = sorted(set(saved) - set(DEFAULTS))
        if unknown:
            raise StripError(t("settings_unknown", keys=", ".join(unknown)))
        merged.update(saved)

    raw = merged.pop("language")
    language = None
    if raw == "auto":
        language = raw
    elif isinstance(raw, str) and raw:
        language = language_key(raw)
    if language is None:
        raise StripError(t("settings_language", value=repr(raw), languages=", ".join(LANGUAGES)))

    values: dict[str, float | None] = {}
    for key, value in merged.items():
        if key in OPTIONAL_KEYS and value is None:
            values[key] = None
            continue
        if isinstance(value, bool):
            raise StripError(t("settings_number", key=key, value=repr(value)))
        try:
            values[key] = float(value)
        except (TypeError, ValueError):
            raise StripError(t("settings_number", key=key, value=repr(value))) from None

    for key in ("length_mm", "min_length_mm", "width_mm", "speed_mm_s", "flow_percent",
                "line_width_mm", "layer_height_mm"):
        if values[key] is not None and values[key] <= 0:
            raise StripError(t("settings_positive", key=key))
    for key in ("edge_margin_mm", "clearance_mm"):
        if values[key] < 0:
            raise StripError(t("settings_negative", key=key))
    return StripSettings(language=language, **values)


# ---------------------------------------------------------------------------
# Параметры печати из конфигурации слайса

@dataclass(frozen=True)
class PrintParams:
    bed: tuple[float, float, float, float]  # min_x, min_y, max_x, max_y
    layer_height: float
    line_width: float
    filament_diameter: float
    flow_ratio: float
    flavor: str
    retract_length: float
    retract_speed: float  # мм/с
    deretract_speed: float  # мм/с
    travel_speed: float  # мм/с
    z_offset: float
    bed_is_rect: bool = True
    # Запретные зоны стола (bed_exclude_area, например у Bambu Lab): габариты x0, y0, x1, y1.
    exclude_boxes: tuple[tuple[float, float, float, float], ...] = ()
    sequential: bool = False  # печать по объектам (print_sequence = by object)
    nozzle_diameter: float = 0.0  # 0 - неизвестен, ширину линии ленты не проверять


ConfigGetter = Callable[[str], "str | None"]
Point = tuple[float, float]
Segment = tuple[Point, Point]


def _first_item(raw: str) -> str:
    """Первое значение векторной настройки ("0.4,0.4" -> "0.4")."""
    return raw.split(",")[0].strip()


def _number(get: ConfigGetter, key: str, default: float | None = None) -> float:
    value = get(key)
    if value is None or str(value).strip() == "":
        if default is not None:
            return default
        raise StripError(t("param_missing", key=key))
    try:
        return float(_first_item(str(value)))
    except ValueError:
        raise StripError(t("param_bad", key=key, value=repr(value))) from None


def _width(raw: str | None, nozzle: float) -> float:
    """Ширина линии: мм или процент от диаметра сопла; 0 - автоматически."""
    if raw is None:
        return 0.0
    text = _first_item(str(raw))
    try:
        if text.endswith("%"):
            return nozzle * float(text[:-1]) / 100.0
        return float(text)
    except ValueError:
        raise StripError(t("width_bad", value=repr(raw))) from None


def parse_points(raw: str) -> list[Point]:
    """Многоугольник вида "0x0,235x0,235x235,0x235" -> список точек; ValueError - не читается."""
    points = []
    for part in raw.split(","):
        x, y = part.strip().split("x")
        points.append((float(x), float(y)))
    return points


def _box(points: list[Point]) -> tuple[float, float, float, float]:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def parse_bed(raw: str) -> tuple[float, float, float, float]:
    """printable_area вида "0x0,235x0,235x235,0x235" -> габариты стола."""
    try:
        return _box(parse_points(raw))
    except ValueError:
        raise StripError(t("bed_bad", value=repr(raw))) from None


def is_rectangle(raw: str) -> bool:
    """Стол - прямоугольник со сторонами вдоль осей (у дельт стол - круг из многих точек)."""
    points = set(parse_points(raw))
    return (len(points) == 4 and len({x for x, _ in points}) == 2
            and len({y for _, y in points}) == 2)


def parse_exclude_area(raw: str | None) -> tuple[tuple[float, float, float, float], ...]:
    """bed_exclude_area -> габариты запретной зоны; "0x0" и пустая строка - зоны нет."""
    if not raw or not str(raw).strip():
        return ()
    try:
        x0, y0, x1, y1 = _box(parse_points(str(raw)))
    except ValueError:
        raise StripError(t("param_bad", key="bed_exclude_area", value=repr(raw))) from None
    return ((x0, y0, x1, y1),) if x1 > x0 and y1 > y0 else ()


def read_print_params(get: ConfigGetter) -> PrintParams:
    """Параметры печати по ключам конфигурации OrcaSlicer (значения - строки)."""
    nozzle = _number(get, "nozzle_diameter")
    line_width = (
        _width(get("initial_layer_line_width"), nozzle)
        or _width(get("line_width"), nozzle)
        or nozzle * 1.125
    )
    bed_raw = get("printable_area")
    if not bed_raw:
        raise StripError(t("bed_missing"))
    retract_speed = _number(get, "retraction_speed", 30.0)
    return PrintParams(
        bed=parse_bed(str(bed_raw)),
        layer_height=_number(get, "initial_layer_print_height"),
        line_width=line_width,
        filament_diameter=_number(get, "filament_diameter"),
        flow_ratio=_number(get, "filament_flow_ratio", 1.0) * _number(get, "print_flow_ratio", 1.0),
        flavor=str(get("gcode_flavor") or "").strip().lower(),
        retract_length=_number(get, "retraction_length", 0.0),
        retract_speed=retract_speed,
        deretract_speed=_number(get, "deretraction_speed", 0.0) or retract_speed,
        travel_speed=_number(get, "travel_speed", 150.0),
        z_offset=_number(get, "z_offset", 0.0),
        bed_is_rect=is_rectangle(str(bed_raw)),
        exclude_boxes=parse_exclude_area(get("bed_exclude_area")),
        sequential=str(get("print_sequence") or "").strip().lower() == "by object",
        nozzle_diameter=nozzle,
    )


def _small_mm(value: float) -> str:
    """Миллиметры для сообщений о линиях: до сотых, без лишних нулей."""
    return f"{round(value, 2):g}"


def strip_print_params(params: PrintParams, settings: StripSettings) -> PrintParams:
    """Параметры печати ленты: ширина линии и высота слоя из настроек плагина, если они
    заданы, иначе - как у первого слоя детали."""
    if settings.line_width_mm is None and settings.layer_height_mm is None:
        return params
    width = settings.line_width_mm if settings.line_width_mm is not None else params.line_width
    height = (settings.layer_height_mm if settings.layer_height_mm is not None
              else params.layer_height)
    nozzle = params.nozzle_diameter
    eps = 1e-9
    if nozzle > 0:
        if settings.line_width_mm is not None and not (
                0.5 * nozzle - eps <= width <= 2 * nozzle + eps):
            raise StripError(t("line_width_bad", width=f"{width:g}", nozzle=f"{nozzle:g}",
                               lo=_small_mm(0.5 * nozzle), hi=_small_mm(2 * nozzle)))
        if settings.layer_height_mm is not None and height > 0.8 * nozzle + eps:
            raise StripError(t("layer_height_bad", height=f"{height:g}", nozzle=f"{nozzle:g}",
                               max=_small_mm(0.8 * nozzle)))
    if height >= width:
        raise StripError(t("layer_vs_line", height=_small_mm(height), width=_small_mm(width)))
    return replace(params, line_width=width, layer_height=height)


def config_from_gcode(text: str) -> dict[str, str]:
    """Настройки из блока CONFIG_BLOCK в конце G-code ("; key = value")."""
    config: dict[str, str] = {}
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "; CONFIG_BLOCK_START":
            inside = True
        elif stripped == "; CONFIG_BLOCK_END":
            inside = False
        elif inside and stripped.startswith(";") and " = " in stripped:
            key, value = stripped[1:].split(" = ", 1)
            config[key.strip()] = value.strip()
    return config


# ---------------------------------------------------------------------------
# Геометрия и генерация G-code ленты

@dataclass(frozen=True)
class Rect:
    x0: float
    y0: float
    x1: float
    y1: float

    def expanded(self, d: float) -> Rect:
        return Rect(self.x0 - d, self.y0 - d, self.x1 + d, self.y1 + d)


def _mm(value: float) -> str:
    """Миллиметры для сообщений: одна цифра после точки, без лишних нулей."""
    text = f"{value:.1f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def preferred_span(params: PrintParams, settings: StripSettings) -> tuple[float, float]:
    """Обычное место ленты по X: левый край и длина.

    По центру лента не длиннее стола без отступов; с x_start_mm - ровно как задано.
    """
    if not params.bed_is_rect:
        raise StripError(t("bed_not_rect"))
    min_x, min_y, max_x, max_y = params.bed
    margin = settings.edge_margin_mm
    if settings.x_start_mm is None:
        length = min(settings.length_mm, max_x - min_x - 2 * margin)
        x0 = (min_x + max_x) / 2 - length / 2
    else:
        length, x0 = settings.length_mm, settings.x_start_mm
    y0 = min_y + margin
    y1 = y0 + settings.width_mm
    eps = 1e-6
    if length <= 0 or x0 < min_x - eps or x0 + length > max_x + eps or y1 > max_y + eps:
        raise StripError(t("no_fit", x0=_mm(x0), x1=_mm(x0 + max(length, 0.0)), y0=_mm(y0),
                           y1=_mm(y1), bx0=f"{min_x:g}", bx1=f"{max_x:g}", by0=f"{min_y:g}",
                           by1=f"{max_y:g}"))
    if settings.width_mm < 4 * params.line_width:
        raise StripError(t("too_narrow", width=f"{settings.width_mm:g}",
                           line=f"{params.line_width:.2f}", need=_mm(4 * params.line_width)))
    return x0, length


def edge_bands(params: PrintParams, settings: StripSettings) -> list[tuple[str, float, float]]:
    """Полосы ленты по Y: у переднего края, затем у заднего."""
    _, min_y, _, max_y = params.bed
    margin, width = settings.edge_margin_mm, settings.width_mm
    return [("front", min_y + margin, min_y + margin + width),
            ("back", max_y - margin - width, max_y - margin)]


def _clip(a: Point, b: Point, lo: float, hi: float, axis: int) -> tuple[float, float] | None:
    """Параметры t0..t1 части отрезка a-b, где координата axis лежит в lo..hi; None - нет."""
    pa, d = a[axis], b[axis] - a[axis]
    if abs(d) < 1e-12:
        return (0.0, 1.0) if lo <= pa <= hi else None
    t0, t1 = sorted(((lo - pa) / d, (hi - pa) / d))
    t0, t1 = max(t0, 0.0), min(t1, 1.0)
    return (t0, t1) if t0 <= t1 else None


def extent_in_band(a: Point, b: Point, lo: float, hi: float, axis: int
                   ) -> tuple[float, float] | None:
    """Размах другой координаты у части отрезка, лежащей в полосе lo..hi по оси axis."""
    clip = _clip(a, b, lo, hi, axis)
    if clip is None:
        return None
    other = 1 - axis
    v0 = a[other] + (b[other] - a[other]) * clip[0]
    v1 = a[other] + (b[other] - a[other]) * clip[1]
    return min(v0, v1), max(v0, v1)


def free_spans(segments: Iterable[Segment], y0: float, y1: float, x_lo: float, x_hi: float,
               pad: float, boxes: Iterable[tuple[float, float, float, float]] = ()
               ) -> list[tuple[float, float]]:
    """Участки x_lo..x_hi, где лента в полосе y0..y1 не ближе pad к линиям первого слоя
    и к запретным зонам стола (boxes)."""
    blocked = []
    for a, b in segments:
        ext = extent_in_band(a, b, y0 - pad, y1 + pad, axis=1)
        if ext is not None:
            blocked.append((ext[0] - pad, ext[1] + pad))
    for bx0, by0, bx1, by1 in boxes:
        if by1 >= y0 - pad and by0 <= y1 + pad:
            blocked.append((bx0 - pad, bx1 + pad))
    blocked.sort()
    spans = []
    cursor = x_lo
    for b0, b1 in blocked:
        if cursor >= x_hi:
            break
        if b0 > cursor:
            spans.append((cursor, min(b0, x_hi)))
        cursor = max(cursor, b1)
    if cursor < x_hi:
        spans.append((cursor, x_hi))
    return [(a, b) for a, b in spans if b - a > 1e-9]


@dataclass(frozen=True)
class Placement:
    rect: Rect
    edge: str  # "front" или "back"
    moved: bool = False  # не на обычном месте по X
    shortened: bool = False


def place_strip(params: PrintParams, settings: StripSettings, segments: list[Segment], *,
                part_line_width: float | None = None) -> Placement:
    """Место ленты рядом с первым слоем детали (segments - его линии с экструзией).

    Порядок: обычное место у переднего края; там же целиком, но со сдвигом по X (ближе к
    обычному месту); там же самый длинный свободный участок не короче min_length_mm; затем
    то же у заднего края. Места нет - StripError с подсказками.
    params - параметры печати ленты; part_line_width - ширина линий первого слоя детали
    (по умолчанию та же, что у ленты): от их оси отсчитывается зазор.
    """
    x0, length = preferred_span(params, settings)
    min_x, _, max_x, max_y = params.bed
    margin = settings.edge_margin_mm
    part_width = params.line_width if part_line_width is None else part_line_width
    pad = settings.clearance_mm + part_width / 2
    shortest = max(min(settings.min_length_mm, length), 4 * params.line_width)
    x_lo, x_hi = min(min_x + margin, x0), max(max_x - margin, x0 + length)
    center = x0 + length / 2
    eps = 1e-6

    longest: dict[str, float] = {}
    for edge, y0, y1 in edge_bands(params, settings):
        spans = free_spans(segments, y0, y1, x_lo, x_hi, pad, params.exclude_boxes)
        if any(a <= x0 + eps and x0 + length <= b + eps for a, b in spans):
            return Placement(Rect(x0, y0, x0 + length, y1), edge)
        whole = [(a, b) for a, b in spans if b - a >= length - eps]
        if whole:
            starts = [min(max(center - length / 2, a), b - length) for a, b in whole]
            nx = min(starts, key=lambda s: abs(s + length / 2 - center))
            return Placement(Rect(nx, y0, nx + length, y1), edge, moved=True)
        a, b = max(spans, key=lambda s: s[1] - s[0], default=(0.0, 0.0))
        longest[edge] = b - a
        if b - a >= shortest - eps:
            return Placement(Rect(a, y0, b, y1), edge, moved=True, shortened=True)

    hints = ""
    # Насколько сдвинуть модель назад, чтобы лента встала на обычное место.
    _, front_y0, front_y1 = edge_bands(params, settings)[0]
    in_front = [ext for a, b in segments
                if (ext := extent_in_band(a, b, x0 - pad, x0 + length + pad, axis=0))]
    if in_front:
        shift = math.ceil((front_y1 + pad - min(lo for lo, _ in in_front)) * 2) / 2
        top = max(max(a[1], b[1]) for a, b in segments)
        if shift > 0 and top + shift <= max_y:
            hints += t("hint_shift", shift=f"{shift:g}")
    best = math.floor(max(longest.values(), default=0.0))
    if best >= HINT_MIN_LENGTH_MM:
        hints += t("hint_min", length=f"{best:g}")
    raise StripError(t("no_room", front=_mm(longest.get("front", 0.0)),
                       back=_mm(longest.get("back", 0.0)), min=_mm(shortest),
                       clearance=f"{settings.clearance_mm:g}", hints=hints))


def line_spacing(params: PrintParams) -> float:
    """Шаг между соседними линиями (модель сечения линии как в Slic3r)."""
    return params.line_width - params.layer_height * (1 - math.pi / 4)


def extrusion_per_mm(params: PrintParams, flow_percent: float = 100.0) -> float:
    """Миллиметры филамента на миллиметр линии."""
    w, h = params.line_width, params.layer_height
    area = (w - h) * h + math.pi * (h / 2) ** 2
    filament_area = math.pi * (params.filament_diameter / 2) ** 2
    return area / filament_area * params.flow_ratio * flow_percent / 100.0


def _fmt(value: float) -> str:
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def define_line(rect: Rect) -> str:
    """Описание ленты как объекта Klipper (для Exclude Object, сетки и продувки)."""
    corners = [(rect.x0, rect.y0), (rect.x1, rect.y0), (rect.x1, rect.y1),
               (rect.x0, rect.y1), (rect.x0, rect.y0)]
    polygon = ",".join(f"[{_fmt(x)},{_fmt(y)}]" for x, y in corners)
    center = f"{_fmt((rect.x0 + rect.x1) / 2)},{_fmt((rect.y0 + rect.y1) / 2)}"
    return f"EXCLUDE_OBJECT_DEFINE NAME={OBJECT_NAME} CENTER={center} POLYGON=[{polygon}]"


def strip_gcode(params: PrintParams, settings: StripSettings, rect: Rect, *,
                relative_e: bool, e_before: float, klipper_object: bool) -> list[str]:
    """G-code ленты: контур и линии вдоль Y слева направо.

    relative_e и e_before - режим и положение оси E в месте вставки: лента всегда
    печатает в относительном режиме, а после себя восстанавливает исходное состояние.
    """
    w = params.line_width
    spacing = line_spacing(params)
    epm = extrusion_per_mm(params, settings.flow_percent)
    z = params.layer_height + params.z_offset
    safe_z = z + LIFT_MM
    feed = settings.speed_mm_s * 60
    travel = params.travel_speed * 60

    out = [
        START_MARK,
        f"; strip X {_fmt(rect.x0)}..{_fmt(rect.x1)} Y {_fmt(rect.y0)}..{_fmt(rect.y1)},"
        f" line width {_fmt(w)}, layer height {_fmt(params.layer_height)}",
    ]
    if klipper_object:
        out.append(f"EXCLUDE_OBJECT_START NAME={OBJECT_NAME}")
    if not relative_e:
        out.append("M83 ; strip uses relative extrusion")

    pos = [0.0, 0.0]

    def move_to(x: float, y: float, f: float) -> None:
        out.append(f"G1 X{_fmt(x)} Y{_fmt(y)} F{f:.0f}")
        pos[0], pos[1] = x, y

    def extrude_to(x: float, y: float) -> None:
        length = math.hypot(x - pos[0], y - pos[1])
        out.append(f"G1 X{_fmt(x)} Y{_fmt(y)} E{length * epm:.5f} F{feed:.0f}")
        pos[0], pos[1] = x, y

    # Подход сверху: сначала подъём, затем перемещение, затем опускание на высоту слоя.
    px0, py0, px1, py1 = rect.x0 + w / 2, rect.y0 + w / 2, rect.x1 - w / 2, rect.y1 - w / 2
    out.append(f"G1 Z{_fmt(safe_z)} F{Z_FEED}")
    move_to(px0, py0, travel)
    out.append(f"G1 Z{_fmt(z)} F{Z_FEED}")

    out.append("; perimeter")
    for x, y in ((px1, py0), (px1, py1), (px0, py1), (px0, py0)):
        extrude_to(x, y)

    out.append("; infill: lines along Y, left to right")
    ix0, ix1 = px0 + spacing, px1 - spacing
    iy0 = py0 + spacing - INFILL_OVERLAP * w
    iy1 = py1 - spacing + INFILL_OVERLAP * w
    count = max(1, round((ix1 - ix0) / spacing) + 1)
    step = (ix1 - ix0) / (count - 1) if count > 1 else 0.0
    for i in range(count):
        x = ix0 + i * step
        y_from, y_to = (iy0, iy1) if i % 2 == 0 else (iy1, iy0)
        move_to(x, y_from, feed)
        extrude_to(x, y_to)

    # Уход: откат, подъём, возврат филамента - дальше OrcaSlicer ведёт себя как без ленты.
    if params.retract_length > 0:
        out.append(f"G1 E-{params.retract_length:.5f} F{params.retract_speed * 60:.0f}")
    out.append(f"G1 Z{_fmt(safe_z)} F{Z_FEED}")
    if params.retract_length > 0:
        out.append(f"G1 E{params.retract_length:.5f} F{params.deretract_speed * 60:.0f}")
    if klipper_object:
        out.append(f"EXCLUDE_OBJECT_END NAME={OBJECT_NAME}")
    if not relative_e:
        out.append("M82 ; back to absolute extrusion")
        out.append(f"G92 E{e_before:.5f}")
    out.append(END_MARK)
    return out


# ---------------------------------------------------------------------------
# Разбор G-code: положение, режим E, линии с экструзией

def parse_words(line: str) -> tuple[str | None, dict[str, float]]:
    """Команда и числовые параметры строки G-code ("G1 X1 E.5 ; c" -> G1, {X:1, E:.5})."""
    code = line.split(";", 1)[0].strip()
    if not code:
        return None, {}
    parts = code.split()
    words: dict[str, float] = {}
    for part in parts[1:]:
        if len(part) >= 2 and part[0].isalpha():
            try:
                words[part[0].upper()] = float(part[1:])
            except ValueError:
                pass  # параметры макросов Klipper вида NAME=value
    return parts[0].upper(), words


@dataclass
class MotionState:
    x: float | None = None
    y: float | None = None
    e: float = 0.0
    relative_e: bool = False


MOVES = {"G0", "G1", "G00", "G01"}
ARCS = {"G2", "G3", "G02", "G03"}


def _arc_points(start: Point, end: Point, i: float, j: float, clockwise: bool) -> list[Point]:
    cx, cy = start[0] + i, start[1] + j
    radius = math.hypot(i, j)
    a0 = math.atan2(start[1] - cy, start[0] - cx)
    a1 = math.atan2(end[1] - cy, end[0] - cx)
    if clockwise:
        if a1 >= a0:
            a1 -= 2 * math.pi
    elif a1 <= a0:
        a1 += 2 * math.pi
    sweep = a1 - a0
    n = max(2, math.ceil(abs(sweep) * radius / ARC_STEP_MM))
    points = [(cx + radius * math.cos(a0 + sweep * k / n), cy + radius * math.sin(a0 + sweep * k / n))
              for k in range(n)]
    points.append(end)
    return [start] + points[1:]


def advance(state: MotionState, line: str,
            on_extrude: Callable[[list[Point]], None] | None = None) -> None:
    """Обновить состояние по строке G-code; для линий с экструзией вызвать on_extrude."""
    cmd, words = parse_words(line)
    if cmd is None:
        return
    if cmd == "M82":
        state.relative_e = False
    elif cmd == "M83":
        state.relative_e = True
    elif cmd == "G92":
        if "E" in words:
            state.e = words["E"]
    elif cmd in MOVES or cmd in ARCS:
        nx, ny = words.get("X", state.x), words.get("Y", state.y)
        extruding = False
        if "E" in words:
            if state.relative_e:
                extruding = words["E"] > 0
                state.e += words["E"]
            else:
                extruding = words["E"] > state.e + 1e-9
                state.e = words["E"]
        known = None not in (state.x, state.y, nx, ny)
        if extruding and on_extrude is not None and known:
            start, end = (state.x, state.y), (nx, ny)
            if cmd in ARCS and ("I" in words or "J" in words):
                points = _arc_points(start, end, words.get("I", 0.0), words.get("J", 0.0),
                                     clockwise=cmd in ("G2", "G02"))
            else:
                points = [start, end]
            on_extrude(points)
        state.x, state.y = nx, ny


def layer_z(lines: list[str], marker: int) -> float | None:
    """Высота слоя из строк после маркера смены слоя (";Z:0.2" или "; Z_HEIGHT: 0.2")."""
    for line in lines[marker + 1:marker + 6]:
        text = line.strip()
        for prefix in (";Z:", "; Z_HEIGHT:"):
            if text.startswith(prefix):
                try:
                    return float(text[len(prefix):])
                except ValueError:
                    return None
    return None


def first_layer_ranges(lines: list[str], markers: list[int], sequential: bool
                       ) -> list[tuple[int, int]]:
    """Строки первого слоя: [начало, конец). При печати по объектам первый слой есть у
    каждого объекта - это все слои на высоте самого первого."""
    ends = markers[1:] + [len(lines)]
    if not sequential:
        return [(markers[0], ends[0])]
    z0 = layer_z(lines, markers[0])
    if z0 is None:
        raise StripError(t("no_layer_z"))
    ranges = []
    for start, end in zip(markers, ends):
        z = layer_z(lines, start)
        if z is None:
            raise StripError(t("no_layer_z"))
        if abs(z - z0) < 1e-6:
            ranges.append((start, end))
    return ranges


def extrusion_segments(lines: Iterable[str], state: MotionState) -> list[Segment]:
    """Отрезки с экструзией в строках G-code (дуги - ломаными); state сдвигается."""
    segments: list[Segment] = []

    def on_extrude(points: list[Point]) -> None:
        segments.extend(zip(points, points[1:]))

    for line in lines:
        advance(state, line, on_extrude)
    return segments


# ---------------------------------------------------------------------------
# Вставка ленты в G-code

def describe(placement: Placement) -> str:
    """Сообщение для лога: где лента и почему не на обычном месте."""
    rect = placement.rect
    text = t("added", length=_mm(rect.x1 - rect.x0), width=_mm(rect.y1 - rect.y0),
             where=t("where_front" if placement.edge == "front" else "where_back"),
             x0=_mm(rect.x0), x1=_mm(rect.x1), y0=_mm(rect.y0), y1=_mm(rect.y1))
    notes = []
    if placement.edge != "front":
        notes.append(t("note_back"))
    if placement.shortened:
        notes.append(t("note_shortened"))
    elif placement.moved:
        notes.append(t("note_moved"))
    return t("separator").join([text] + notes)


def add_strip(text: str, params: PrintParams, settings: StripSettings) -> tuple[str, str]:
    """Вернуть G-code с лентой и сообщение для лога; StripError - если нельзя."""
    if START_MARK in text:
        return text, t("already")

    lines = text.splitlines(keepends=True)
    eol = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"

    layer_starts: list[int] = []
    for index, line in enumerate(lines):
        if line.rstrip("\r\n") in LAYER_MARKERS:
            layer_starts.append(index)
            if len(layer_starts) == 2 and not params.sequential:
                break  # нужен только первый слой; по объектам - все маркеры
    if not layer_starts:
        raise StripError(t("no_layer"))
    first = layer_starts[0]

    state = MotionState()
    define_index: int | None = None
    for index in range(first):
        advance(state, lines[index])
        if lines[index].startswith("EXCLUDE_OBJECT_DEFINE"):
            define_index = index
    relative_e, e_before = state.relative_e, state.e

    segments: list[Segment] = []
    position = first
    for start, end in first_layer_ranges(lines, layer_starts, params.sequential):
        for line in lines[position:start]:  # между первыми слоями: только положение и E
            advance(state, line)
        segments += extrusion_segments(lines[start:end], state)
        position = end
    strip = strip_print_params(params, settings)
    placement = place_strip(strip, settings, segments, part_line_width=params.line_width)
    rect = placement.rect

    klipper_object = params.flavor == "klipper" and define_index is not None
    block = strip_gcode(strip, settings, rect, relative_e=relative_e, e_before=e_before,
                        klipper_object=klipper_object)
    block_lines = [line + eol for line in block]

    if klipper_object:
        result = (lines[:define_index + 1] + [define_line(rect) + eol]
                  + lines[define_index + 1:first] + block_lines + lines[first:])
    else:
        result = lines[:first] + block_lines + lines[first:]

    message = describe(placement)
    if klipper_object:
        message += t("separator") + t("klipper_object", name=OBJECT_NAME)
    elif params.flavor == "klipper":
        message += t("separator") + t("no_defines")
    return "".join(result), message


def process_file(path: str, params: PrintParams, settings: StripSettings) -> str:
    """Добавить ленту в G-code файл на месте; вернуть сообщение."""
    # newline="" и surrogateescape сохраняют файл байт в байт, кроме вставки.
    with open(path, encoding="utf-8", errors="surrogateescape", newline="") as f:
        text = f.read()
    new_text, message = add_strip(text, params, settings)
    if new_text is not text:
        with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
            f.write(new_text)
    return message


# ---------------------------------------------------------------------------
# Плагин OrcaSlicer

def app_language() -> str | None:
    """Код языка интерфейса OrcaSlicer ("ru_RU") или None, если его не узнать.

    В 2.5.3 язык отдаёт orca.host.app_info()["language"], но только в UI-потоке. Плагины
    грузятся в другом потоке, и в on_load() вызов не проходит (проверено в 2.5.3), поэтому
    плагин пробует ещё и в on_lifecycle_event(): часть событий приходит из UI-потока
    (добавление модели, выбор пресета) раньше, чем нарезка и экспорт.
    """
    if orca is None:
        return None
    try:
        return orca.host.app_info().get("language") or None
    except Exception:
        return None


if orca is not None:

    class FirstLayerStrip(orca.slicing.SlicingPipelineCapabilityBase):
        def get_name(self):
            return CAPABILITY_NAME

        def get_default_config(self):
            return dict(DEFAULTS)

        language_known = False  # язык сообщений уже выбран (из настройки или OrcaSlicer)

        def _apply_language(self) -> bool:
            """Язык из настройки language или как у OrcaSlicer; False - пока не узнать."""
            try:
                language = load_settings(self.get_config()).language
            except StripError:
                language = "auto"
            if language != "auto":
                set_language(language)
                return True
            code = app_language()
            if code is None:
                return False
            set_language(pick_language(code))
            return True

        def on_load(self):
            self.language_known = self._apply_language()

        def on_lifecycle_event(self, event, ctx):
            # Язык OrcaSlicer отдаёт только в UI-потоке; пробуем, пока не получится.
            if not self.language_known:
                self.language_known = self._apply_language()

        def execute(self, ctx):
            # На геометрических шагах конвейера плагину делать нечего.
            if ctx.step != orca.slicing.Step.psGCodePostProcess:
                return orca.ExecutionResult.success()
            if not ctx.gcode_path:
                return orca.ExecutionResult.success("First Layer Strip: " + t("no_gcode"))
            try:
                settings = load_settings(self.get_config())
                if settings.language != "auto":
                    set_language(settings.language)
                params = read_print_params(ctx.config_value)
                message = process_file(ctx.gcode_path, params, settings)
            except StripError as exc:
                return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, str(exc))
            return orca.ExecutionResult.success("First Layer Strip: " + message)

    @orca.plugin
    class FirstLayerStripPlugin(orca.base):
        def register_capabilities(self):
            orca.register_capability(FirstLayerStrip)
