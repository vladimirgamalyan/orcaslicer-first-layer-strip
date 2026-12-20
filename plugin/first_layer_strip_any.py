# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "First Layer Strip"
# description = "Prints a one-layer test strip along the front edge of the bed before the part's first layer, so the first layer can be tuned live (Z offset). If the part is in the way, the strip moves aside, gets shorter or goes to the back edge. On Klipper the strip is a separate object that can be cancelled with Exclude Object."
# version = "0.3.0"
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

Тексты - на русском и английском, по языку OrcaSlicer (настройка language).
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
    "language": "auto",  # язык сообщений: auto (как у OrcaSlicer), ru, en
}
# Старые имена настроек -> новые (OrcaSlicer хранит сохранённые настройки как есть).
LEGACY_KEYS = {"front_margin_mm": "edge_margin_mm"}
LANGUAGES = ("auto", "ru", "en")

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
        "settings_language": "Setting language must be auto, ru or en, not {value}.",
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
    },
    "ru": {
        "settings_json": "Настройки плагина не читаются как JSON: {error}",
        "settings_object": "Настройки плагина должны быть JSON-объектом.",
        "settings_unknown": "Неизвестные настройки плагина: {keys}.",
        "settings_number": "Настройка {key} должна быть числом, а не {value}.",
        "settings_positive": "Настройка {key} должна быть больше нуля.",
        "settings_negative": "Настройка {key} не может быть отрицательной.",
        "settings_language": "Настройка language: auto, ru или en, а не {value}.",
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
    },
}

_language = "en"


def pick_language(code: str | None) -> str:
    """Язык плагина по коду языка OrcaSlicer ("ru_RU" -> "ru"); без перевода - "en"."""
    base = (code or "").strip().lower().replace("-", "_").split("_")[0]
    return base if base in MESSAGES else "en"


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

    language = merged.pop("language")
    if language not in LANGUAGES:
        raise StripError(t("settings_language", value=repr(language)))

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
    return "; ".join([text] + notes)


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
        message += "; " + t("klipper_object", name=OBJECT_NAME)
    elif params.flavor == "klipper":
        message += "; " + t("no_defines")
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
