import importlib.util
import math
import sys
import types
from pathlib import Path

import pytest

import first_layer_strip_any as fls
from orca_gcode import CONFIG, orca_gcode

PLUGIN_FILE = Path(fls.__file__)


@pytest.fixture(autouse=True)
def russian():
    """Тексты проверяются на русском; язык модуля общий, после теста - как было."""
    before = fls.current_language()
    fls.set_language("ru")
    yield
    fls.set_language(before)


def params(**overrides):
    config = dict(CONFIG, **overrides)
    return fls.read_print_params(config.get)


def settings(**overrides):
    return fls.load_settings(fls.json.dumps(overrides) if overrides else None)


def rect_for(p, s, segments=()):
    return fls.place_strip(p, s, list(segments)).rect


def square(x0, y0, x1, y1):
    """Контур прямоугольника отрезками первого слоя."""
    pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    return list(zip(pts, pts[1:]))


def strip_block(text):
    lines = text.splitlines()
    start, end = lines.index(fls.START_MARK), lines.index(fls.END_MARK)
    return lines[start:end + 1]


def extruded(lines, state=None):
    """Отрезки с экструзией и количество выдавленного филамента в строках G-code."""
    state = state or fls.MotionState(relative_e=True)
    segments = []
    e_start = state.e
    for line in lines:
        fls.advance(state, line, lambda pts: segments.append((pts[0], pts[-1])))
    return segments, state.e - e_start


# --- настройки и параметры -------------------------------------------------

def test_defaults_and_overrides():
    s = settings()
    assert (s.length_mm, s.min_length_mm, s.width_mm, s.edge_margin_mm, s.x_start_mm,
            s.language) == (180, 60, 12, 5, None, "auto")
    assert settings(length_mm=150, x_start_mm=10).x_start_mm == 10


def test_legacy_front_margin_is_edge_margin():
    # Так настройки 0.1.0 сохранены в orca_plugins/config.json.
    assert settings(front_margin_mm=7).edge_margin_mm == 7


@pytest.mark.parametrize("bad", [{"lenght_mm": 1}, {"width_mm": 0}, {"speed_mm_s": "fast"},
                                 {"clearance_mm": -1}, {"flow_percent": True},
                                 {"min_length_mm": 0}, {"language": "ja"}, {"language": ""},
                                 {"language": 5}])
def test_bad_settings_rejected(bad):
    with pytest.raises(fls.StripError):
        fls.load_settings(fls.json.dumps(bad))


def test_print_params_parsing():
    p = params(initial_layer_line_width="125%", nozzle_diameter="0.4,0.4",
               filament_flow_ratio="0.95,1", print_flow_ratio="1.02")
    assert p.line_width == pytest.approx(0.5)
    assert p.flow_ratio == pytest.approx(0.95 * 1.02)
    assert p.deretract_speed == p.retract_speed == 30
    assert p.bed == (0, 0, 235, 235)
    assert p.flavor == "klipper"


def test_auto_line_width_falls_back():
    assert params(initial_layer_line_width="0").line_width == pytest.approx(0.42)
    assert params(initial_layer_line_width="0", line_width="0").line_width == pytest.approx(0.45)


def test_missing_required_param():
    config = dict(CONFIG)
    del config["initial_layer_print_height"]
    with pytest.raises(fls.StripError, match="initial_layer_print_height"):
        fls.read_print_params(config.get)


def test_config_from_gcode_roundtrip():
    config = fls.config_from_gcode(orca_gcode())
    assert config == CONFIG


# --- геометрия ленты -------------------------------------------------------

def test_strip_centered_at_front():
    placement = fls.place_strip(params(), settings(), [])
    rect = placement.rect
    assert (rect.x0, rect.y0, rect.x1, rect.y1) == (27.5, 5, 207.5, 17)
    assert (placement.edge, placement.moved, placement.shortened) == ("front", False, False)


def test_centered_strip_is_capped_to_bed():
    rect = rect_for(params(), settings(length_mm=240))
    assert (rect.x0, rect.x1) == (5, 230)
    small = params(printable_area="0x0,180x0,180x180,0x180")
    assert (rect_for(small, settings()).x0, rect_for(small, settings()).x1) == (5, 175)


def test_strip_must_fit_on_bed():
    with pytest.raises(fls.StripError, match="не помещается"):
        rect_for(params(), settings(x_start_mm=100))
    with pytest.raises(fls.StripError, match="не помещается"):
        rect_for(params(), settings(width_mm=240))
    with pytest.raises(fls.StripError, match="слишком мала"):
        rect_for(params(), settings(width_mm=1))


def test_strip_gcode_geometry_and_volume():
    p, s = params(), settings()
    rect = rect_for(p, s)
    block = fls.strip_gcode(p, s, rect, relative_e=True, e_before=0, klipper_object=True)
    segments, amount = extruded(block)

    inner = rect.expanded(-p.line_width / 2 + 1e-6)
    for a, b in segments:
        for x, y in (a, b):
            assert inner.x0 <= x <= inner.x1 and inner.y0 <= y <= inner.y1

    perimeter, infill = segments[:4], segments[4:]
    assert all(a[0] == b[0] for a, b in infill), "заполнение должно идти вдоль Y"
    xs = [a[0] for a, _ in infill]
    assert xs == sorted(xs), "заполнение должно идти слева направо"
    assert len(perimeter) == 4

    # Выдавленный объём примерно равен объёму ленты (с учётом коэффициента потока).
    filament_area = math.pi * (p.filament_diameter / 2) ** 2
    volume = amount * filament_area / p.flow_ratio
    expected = s.length_mm * s.width_mm * p.layer_height
    assert volume == pytest.approx(expected, rel=0.06)


def test_strip_gcode_restores_absolute_e():
    p, s = params(), settings()
    rect = rect_for(p, s)
    block = fls.strip_gcode(p, s, rect, relative_e=False, e_before=2.5, klipper_object=False)
    assert block[2].startswith("M83")
    assert block[-3:] == ["M82 ; back to absolute extrusion", "G92 E2.50000", fls.END_MARK]
    assert not any("EXCLUDE_OBJECT" in line for line in block)


# --- вставка в G-code ------------------------------------------------------

def test_add_strip_klipper_object():
    original = orca_gcode()
    text, message = fls.add_strip(original, params(), settings())
    lines = text.splitlines()

    define = lines.index(fls.define_line(rect_for(params(), settings())))
    assert lines[define - 1].startswith("EXCLUDE_OBJECT_DEFINE NAME=cube")
    assert define < next(i for i, l in enumerate(lines) if l.startswith("MY_PRINT_START"))

    start, end = lines.index(fls.START_MARK), lines.index(fls.END_MARK)
    assert lines[end + 1] == ";LAYER_CHANGE"
    assert lines.index(";LAYER_CHANGE") == end + 1
    assert lines[start + 2] == f"EXCLUDE_OBJECT_START NAME={fls.OBJECT_NAME}"
    assert lines[end - 1] == f"EXCLUDE_OBJECT_END NAME={fls.OBJECT_NAME}"
    assert fls.OBJECT_NAME in message
    assert message.startswith("лента 180x12 мм у переднего края: X 27.5..207.5, Y 5..17;")

    # Кроме вставленных строк, файл не изменился.
    remaining = lines[:define] + lines[define + 1:start] + lines[end + 1:]
    assert remaining == original.splitlines()


def test_add_strip_is_idempotent():
    once, _ = fls.add_strip(orca_gcode(), params(), settings())
    twice, message = fls.add_strip(once, params(), settings())
    assert twice is once
    assert "уже" in message


def test_absolute_e_state_detected():
    text, _ = fls.add_strip(orca_gcode(relative=False), params(), settings())
    block = strip_block(text)
    assert "M83 ; strip uses relative extrusion" in block
    assert "G92 E2.50000" in block


def test_without_defines_no_klipper_object():
    text, message = fls.add_strip(orca_gcode(defines=False), params(), settings())
    assert "EXCLUDE_OBJECT" not in text
    assert "Exclude objects" in message


def test_non_klipper_flavor_has_no_klipper_commands():
    text, _ = fls.add_strip(orca_gcode(), params(gcode_flavor="marlin2"), settings())
    assert not any(line.startswith(f"EXCLUDE_OBJECT_DEFINE NAME={fls.OBJECT_NAME}")
                   for line in text.splitlines())
    assert f"EXCLUDE_OBJECT_START NAME={fls.OBJECT_NAME}" not in text


def test_crlf_preserved():
    original = orca_gcode(eol="\r\n")
    text, _ = fls.add_strip(original, params(), settings())
    assert "\n" not in text.replace("\r\n", "")


def test_missing_layer_marker():
    with pytest.raises(fls.StripError, match="LAYER_CHANGE"):
        fls.add_strip("G1 X1 Y1 E1\n", params(), settings())


# --- место ленты рядом с деталью --------------------------------------------
# Стол 235x235, лента 180x12 по центру у переднего края: X 27.5..207.5, Y 5..17.
# Зазор 3 мм + половина линии 0.25 мм: деталь мешает, если подходит ближе 3.25 мм.

def test_part_beside_strip_keeps_usual_place():
    placement = fls.place_strip(params(), settings(), square(215, 5, 230, 15))
    assert (placement.rect.x0, placement.moved) == (27.5, False)


def test_clearance_respected():
    # Край детали ровно за зазором (Y 20.3) не мешает, на 0.5 мм ближе - мешает.
    assert not fls.place_strip(params(), settings(), square(100, 20.3, 120, 40)).moved
    assert fls.place_strip(params(), settings(), square(100, 19.8, 120, 40)).moved


def test_strip_moves_sideways_when_it_fits_whole():
    # Деталь слева занимает X до 40 (+3.25): лента 180 мм встаёт вплотную справа от неё.
    placement = fls.place_strip(params(), settings(), square(5, 10, 40, 30))
    rect = placement.rect
    assert (rect.x0, rect.x1, rect.y0) == pytest.approx((43.25, 223.25, 5))
    assert (placement.edge, placement.moved, placement.shortened) == ("front", True, False)


def test_strip_moves_toward_usual_place():
    # Свободно и слева (5..96.75), и справа: лента целиком справа, ближе к центру стола.
    placement = fls.place_strip(params(), settings(length_mm=80), square(100, 10, 120, 30))
    assert placement.rect.x0 == pytest.approx(123.25)
    assert not placement.shortened


def test_strip_shortened_to_longest_free_stretch():
    # Деталь X 100..120 у переднего края: свободно 5..96.75 и 123.25..230 - берётся правый.
    placement = fls.place_strip(params(), settings(), square(100, 10, 120, 30))
    assert (placement.rect.x0, placement.rect.x1) == pytest.approx((123.25, 230))
    assert (placement.edge, placement.shortened) == ("front", True)


def test_long_edge_without_vertices_in_band_blocks():
    # Нижний край детали 195 мм пересекает полосу ленты целиком, его концы - за ней.
    placement = fls.place_strip(params(), settings(), square(20, 10, 215, 210))
    assert placement.edge == "back"
    assert (placement.rect.x0, placement.rect.y0, placement.rect.y1) == (27.5, 218, 230)
    assert not placement.moved


def test_min_length_decides_between_short_front_and_back():
    # Свободно у переднего края 51.75 мм: при min_length_mm 50 лента остаётся спереди.
    part = square(60, 10, 200, 200)
    assert fls.place_strip(params(), settings(), part).edge == "back"
    short = fls.place_strip(params(), settings(min_length_mm=50), part)
    assert (short.edge, short.rect.x0, short.rect.x1) == ("front", 5, pytest.approx(56.75))


def test_no_room_explains_and_suggests_shift():
    with pytest.raises(fls.StripError) as error:
        fls.place_strip(params(), settings(), square(20, 10, 215, 222))
    message = str(error.value)
    assert message.startswith("Для тестовой ленты нет места")
    assert "у переднего края — 11.8 мм, у заднего — 11.8 мм" in message
    assert "не короче 60 мм" in message
    # Передний край зоны: 17 + 3.25 = 20.25; деталь с Y=10 - сдвиг 10.5, задний край 232.5.
    assert "примерно на 10.5 мм" in message
    assert "min_length_mm до" not in message  # 11 мм - слишком мало, чтобы советовать
    assert "Slicing Pipeline Plugin" in message


def test_no_room_without_shift_when_part_is_deep():
    with pytest.raises(fls.StripError) as error:
        fls.place_strip(params(), settings(), square(20, 10, 215, 232))
    assert "сдвинуть" not in str(error.value)


def test_no_room_suggests_lower_min_length():
    # У переднего края свободно 5..56.75 (51.75 мм), у заднего - ничего.
    part = square(60, 10, 230, 225) + square(5, 214, 60, 225)
    with pytest.raises(fls.StripError, match="уменьшить min_length_mm до 51 мм"):
        fls.place_strip(params(), settings(), part)


def test_second_layer_is_not_checked():
    # Во втором слое synthetic G-code есть линия вдоль Y=1 - это не мешает.
    _, message = fls.add_strip(orca_gcode(), params(), settings())
    assert "сдвинута" not in message


def test_skirt_in_zone_moves_strip():
    skirt = ["G1 X60 Y60 F12000", ";TYPE:Skirt", "G1 X60 Y15 E1", "G1 X150 Y15 E1"]
    text, message = fls.add_strip(orca_gcode(first_layer_extra=skirt), params(), settings())
    assert "X 153.2..230" in message or "X 153.3..230" in message
    assert "укорочена" in message
    assert fls.define_line(fls.Rect(153.25, 5, 230, 17)) in text


def test_travel_through_zone_is_fine():
    travel = ["G1 X60 Y60 F12000", "G1 X60 Y5 F12000", "G1 X100 Y100 F12000"]
    _, message = fls.add_strip(orca_gcode(first_layer_extra=travel), params(), settings())
    assert "X 27.5..207.5" in message


def test_arc_dipping_into_zone_moves_strip():
    # Дуга от (60,30) до (80,30) против часовой стрелки проходит через (70,20).
    arc = ["G1 X60 Y30 F12000", "G3 X80 Y30 I10 J0 E1"]
    _, message = fls.add_strip(orca_gcode(first_layer_extra=arc), params(), settings())
    assert "X 27.5..207.5" not in message
    # Та же дуга по часовой стрелке уходит вверх, к Y=40.
    _, message = fls.add_strip(orca_gcode(first_layer_extra=["G1 X60 Y30 F12000",
                                                            "G2 X80 Y30 I10 J0 E1"]),
                               params(), settings())
    assert "X 27.5..207.5" in message


def test_strip_at_back_edge_in_gcode():
    text, message = fls.add_strip(orca_gcode(square=(20, 10, 215, 210)), params(), settings())
    assert "у заднего края" in message and "у переднего края нет места" in message
    assert fls.define_line(fls.Rect(27.5, 218, 207.5, 230)) in text


# --- ширина линии и высота слоя ленты (0.3.0) -------------------------------

def test_strip_line_defaults_to_preset():
    s = settings()
    assert (s.line_width_mm, s.layer_height_mm) == (None, None)
    p = params()
    assert fls.strip_print_params(p, s) is p
    explicit_null = settings(line_width_mm=None, layer_height_mm=None)
    assert fls.strip_print_params(p, explicit_null) is p


@pytest.mark.parametrize("bad", [{"line_width_mm": 0}, {"line_width_mm": -0.4},
                                 {"layer_height_mm": "thick"}, {"layer_height_mm": True}])
def test_strip_line_settings_rejected(bad):
    with pytest.raises(fls.StripError):
        settings(**bad)


def test_strip_line_overrides():
    strip = fls.strip_print_params(params(), settings(line_width_mm=0.6, layer_height_mm=0.3))
    assert (strip.line_width, strip.layer_height) == (0.6, 0.3)
    only_width = fls.strip_print_params(params(), settings(line_width_mm=0.45))
    assert (only_width.line_width, only_width.layer_height) == (0.45, 0.2)


@pytest.mark.parametrize("overrides, message", [
    ({"line_width_mm": 0.1}, "0.2..0.8 мм"),
    ({"line_width_mm": 1.0}, "0.2..0.8 мм"),
    ({"layer_height_mm": 0.4}, "не больше 0.32 мм"),
    ({"line_width_mm": 0.3, "layer_height_mm": 0.3}, "меньше ширины её линии"),
])
def test_strip_line_limits(overrides, message):
    with pytest.raises(fls.StripError, match=message):
        fls.strip_print_params(params(), settings(**overrides))


def test_strip_gcode_uses_own_line_and_layer():
    text = orca_gcode()
    s = settings(line_width_mm=0.6, layer_height_mm=0.3)
    new_text, _ = fls.add_strip(text, params(), s)
    block = strip_block(new_text)
    assert "line width 0.6, layer height 0.3" in block[1]
    assert "G1 Z0.3 F600" in block  # лента на своей высоте слоя
    assert block[block.index("G1 Z0.3 F600") - 1].startswith("G1 X27.8 Y5.3 ")  # край + w/2
    strip = fls.strip_print_params(params(), s)
    segments, e = extruded(block)
    length = sum(math.dist(a, b) for a, b in segments)
    # Координаты в G-code округлены до тысячных, отсюда допуск.
    assert e == pytest.approx(length * fls.extrusion_per_mm(strip), rel=1e-3)
    # Деталь печатается как раньше: всё с первого слоя не изменилось.
    assert new_text.endswith(text[text.index(";LAYER_CHANGE"):])


def test_clearance_counts_from_part_lines():
    # Линия детали поперёк ленты по центру: лента укорачивается вплотную к зазору.
    # Зазор - от оси линии детали: 3 мм + половина ЕЁ ширины (0.5), а не ширины ленты (0.8).
    p = params()
    strip = fls.strip_print_params(p, settings(line_width_mm=0.8))
    line = [((117.5, 0.0), (117.5, 30.0))]
    rect = fls.place_strip(strip, settings(line_width_mm=0.8), line,
                           part_line_width=p.line_width).rect
    gap = min(abs(rect.x1 - 117.5), abs(rect.x0 - 117.5))
    assert gap == pytest.approx(3 + 0.25)


# --- столы и порядок печати других принтеров -------------------------------

def test_round_bed_rejected():
    # Стол дельты - круг (многоугольник из многих точек): лента у "края" габаритов - вне стола.
    circle = ",".join(f"{100 * math.cos(a / 16 * math.tau):.3f}x{100 * math.sin(a / 16 * math.tau):.3f}"
                      for a in range(16))
    with pytest.raises(fls.StripError, match="не прямоугольный"):
        rect_for(params(printable_area=circle), settings())


def test_bed_exclude_area_is_avoided():
    # Зона X 0..18, Y 0..28 (как у Bambu Lab) задевает ленту с левым краем на X 10.
    p = params(bed_exclude_area="0x0,18x0,18x28,0x28")
    placement = fls.place_strip(p, settings(x_start_mm=10), [])
    assert placement.moved and placement.rect.x0 >= 18 + 3
    assert not fls.place_strip(p, settings(), []).moved  # по центру зона не мешает
    assert params(bed_exclude_area="0x0").exclude_boxes == ()


def _by_object_gcode(second_object):
    """Два объекта по очереди: первый в центре (2 слоя), затем первый слой второго."""
    x0, y0, x1, y1 = second_object
    text = orca_gcode(config=dict(CONFIG, print_sequence="by object"))
    head, tail = text.split("; CONFIG_BLOCK_START")
    extra = [";LAYER_CHANGE", ";Z:0.2", ";HEIGHT:0.2", "G1 Z.2 F720", f"G1 X{x0} Y{y0} F12000",
             f"G1 X{x1} Y{y0} E0.7", f"G1 X{x1} Y{y1} E0.7", f"G1 X{x0} Y{y1} E0.7",
             f"G1 X{x0} Y{y0} E0.7", ""]
    return head + "\n".join(extra) + "; CONFIG_BLOCK_START" + tail


def test_by_object_checks_first_layers_of_all_objects():
    text = _by_object_gcode((100, 8, 120, 30))
    p = fls.read_print_params(fls.config_from_gcode(text).get)
    assert p.sequential
    _, message = fls.add_strip(text, p, settings())
    assert "X 27.5..207.5" not in message  # второй объект в зоне ленты - лента ушла
    # Тот же файл, если бы печать шла по слоям: второй "объект" - это третий слой, не мешает.
    _, message = fls.add_strip(text, params(), settings())
    assert "X 27.5..207.5" in message


def test_by_object_needs_layer_heights():
    text = _by_object_gcode((100, 8, 120, 30)).replace(";Z:", ";ZZ:")
    p = fls.read_print_params(fls.config_from_gcode(text).get)
    with pytest.raises(fls.StripError, match="высот слоёв"):
        fls.add_strip(text, p, settings())


def test_bambu_layer_height_marker():
    lines = ["; CHANGE_LAYER", "; Z_HEIGHT: 0.2", "; LAYER_HEIGHT: 0.2"]
    assert fls.layer_z(lines, 0) == 0.2


# --- переводы ----------------------------------------------------------------

def test_languages():
    assert fls.LANGUAGES == ("en", "ru", "de", "es", "fr", "pt_BR", "zh_CN", "zh_TW")


@pytest.mark.parametrize("language", fls.LANGUAGES[1:])
def test_translations_complete(language):
    en, messages = fls.MESSAGES["en"], fls.MESSAGES[language]
    assert messages.keys() == en.keys(), language
    for key, text in messages.items():
        assert fls.placeholders(text) == fls.placeholders(en[key]), key
        assert text.count("\n") == en[key].count("\n"), key
    # Строка, совпавшая с английской, - скорее всего, забытый перевод.
    assert {key for key in en if messages[key] == en[key]} <= {"separator"}


@pytest.mark.parametrize("raw, expected", [("auto", "auto"), ("EN", "en"), ("de", "de"),
                                           ("zh-tw", "zh_TW"), ("zh", "zh_CN"),
                                           ("pt", "pt_BR"), ("fr_CA", "fr")])
def test_settings_language(raw, expected):
    assert settings(language=raw).language == expected


def test_settings_language_error_lists_codes():
    with pytest.raises(fls.StripError, match="auto или один из кодов en, ru, de, es, fr, pt_BR, "
                                             "zh_CN, zh_TW, а не 'ja'"):
        settings(language="ja")


@pytest.mark.parametrize("language, start, separator", [
    ("de", "Streifen 180x12 mm am hinteren Rand: X 27.5..207.5", "; "),
    ("es", "tira de 180x12 mm en el borde trasero: X 27.5..207.5", "; "),
    ("fr", "bande de 180x12 mm au bord arrière\u00a0: X 27.5..207.5", "\u00a0; "),
    ("pt_BR", "faixa de 180x12 mm na beirada de trás: X 27.5..207.5", "; "),
    ("zh_CN", "后边缘的 180x12 mm 测试条：X 27.5..207.5", "；"),
    ("zh_TW", "後緣的 180x12 mm 測試條：X 27.5..207.5", "；"),
])
def test_other_language_messages(language, start, separator):
    fls.set_language(language)
    _, message = fls.add_strip(orca_gcode(square=(20, 10, 215, 210)), params(), settings())
    assert message.startswith(start)
    assert message.count(separator) == 2  # «нет места спереди» и объект Klipper
    assert "{" not in message


@pytest.mark.parametrize("language", fls.LANGUAGES)
def test_errors_format_in_every_language(language):
    """Ошибки с подстановками и подсказками собираются на каждом языке."""
    fls.set_language(language)
    with pytest.raises(fls.StripError) as error:
        fls.place_strip(params(), settings(), square(20, 10, 215, 232))
    assert "{" not in str(error.value) and "min_length_mm" in str(error.value)
    for bad in ({"language": "ja"}, {"width_mm": 0}, {"speed_mm_s": "fast"}, {"x": 1}):
        with pytest.raises(fls.StripError) as error:
            fls.load_settings(fls.json.dumps(bad))
        assert str(error.value) and "{" not in str(error.value).replace("{'", "")


def test_english_messages():
    fls.set_language("en")
    with pytest.raises(fls.StripError, match="^There is no room for the test strip"):
        fls.place_strip(params(), settings(), square(20, 10, 215, 232))
    _, message = fls.add_strip(orca_gcode(square=(20, 10, 215, 210)), params(), settings())
    assert message.startswith("180x12 mm strip at the back edge: X 27.5..207.5, Y 218..230; "
                              "no room at the front edge")


@pytest.mark.parametrize("code, expected", [("ru_RU", "ru"), ("de_DE", "de"), ("es_MX", "es"),
                                            ("fr_FR", "fr"), ("pt_BR", "pt_BR"), ("pt_PT", "pt_BR"),
                                            ("zh_CN", "zh_CN"), ("zh_TW", "zh_TW"),
                                            ("zh-HK", "zh_TW"), ("ja_JP", "en"), (None, "en")])
def test_pick_language(code, expected):
    assert fls.pick_language(code) == expected


# --- обёртка плагина с поддельным модулем orca -----------------------------

class _Result:
    def __init__(self, status, message="", data=""):
        self.status, self.message, self.data = status, message, data

    @classmethod
    def success(cls, message="", data=""):
        return cls("Success", message, data)

    @classmethod
    def failure(cls, status, message, data=""):
        return cls(status, message, data)


def _load_plugin_with_fake_orca(monkeypatch):
    fake = types.ModuleType("orca")

    class Capability:
        config = "{}"

        def get_config(self):
            return self.config

    fake.base = object
    fake.plugin = lambda cls: cls
    fake.registered = []
    fake.register_capability = fake.registered.append
    fake.slicing = types.SimpleNamespace(
        SlicingPipelineCapabilityBase=Capability,
        Step=types.SimpleNamespace(psGCodePostProcess="post", posSlice="slice"))
    fake.PluginResult = types.SimpleNamespace(RecoverableError="RecoverableError")
    fake.ExecutionResult = _Result
    fake.host = types.SimpleNamespace(app_info=lambda: {"language": "ru_RU"})
    monkeypatch.setitem(sys.modules, "orca", fake)

    # OrcaSlicer импортирует плагин обычным импортом (PyImport_ImportModule), так что модуль
    # лежит в sys.modules; без этого dataclass не найдёт модуль при разборе аннотаций.
    spec = importlib.util.spec_from_file_location("fls_with_orca", PLUGIN_FILE)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "fls_with_orca", module)
    spec.loader.exec_module(module)
    module.FirstLayerStripPlugin().register_capabilities()
    assert fake.registered == [module.FirstLayerStrip]
    module.fake_orca = fake
    return module


def _ctx(step, path):
    return types.SimpleNamespace(step=step, gcode_path=str(path), config_value=CONFIG.get)


def test_plugin_execute(monkeypatch, tmp_path):
    module = _load_plugin_with_fake_orca(monkeypatch)
    cap = module.FirstLayerStrip()
    assert cap.get_name() == "First Layer Strip"
    assert cap.get_default_config() == fls.DEFAULTS

    gcode = tmp_path / "plate_1.gcode"
    gcode.write_text(orca_gcode(), encoding="utf-8", newline="")

    assert cap.execute(_ctx("slice", gcode)).status == "Success"
    assert fls.START_MARK not in gcode.read_text(encoding="utf-8")

    result = cap.execute(_ctx("post", gcode))
    assert result.status == "Success", result.message
    assert fls.START_MARK in gcode.read_text(encoding="utf-8")


def test_plugin_execute_reports_overlap(monkeypatch, tmp_path):
    module = _load_plugin_with_fake_orca(monkeypatch)
    cap = module.FirstLayerStrip()
    gcode = tmp_path / "plate_1.gcode"
    original = orca_gcode(square=(20, 10, 215, 232))
    gcode.write_text(original, encoding="utf-8", newline="")

    module.set_language("ru")
    result = cap.execute(_ctx("post", gcode))
    assert result.status == "RecoverableError"
    assert "нет места" in result.message
    assert gcode.read_text(encoding="utf-8") == original


def test_plugin_execute_reports_bad_config(monkeypatch, tmp_path):
    module = _load_plugin_with_fake_orca(monkeypatch)
    cap = module.FirstLayerStrip()
    cap.config = '{"width_mm": -1}'
    gcode = tmp_path / "plate_1.gcode"
    gcode.write_text(orca_gcode(), encoding="utf-8", newline="")
    assert cap.execute(_ctx("post", gcode)).status == "RecoverableError"


def test_plugin_language_from_orca(monkeypatch):
    module = _load_plugin_with_fake_orca(monkeypatch)
    cap = module.FirstLayerStrip()
    cap.on_load()
    assert module.current_language() == "ru" and cap.language_known

    cap.config = '{"language": "en"}'  # настройка сильнее языка OrcaSlicer
    cap.on_load()
    assert module.current_language() == "en"


def test_plugin_language_from_ui_event(monkeypatch):
    """В on_load (не UI-поток) язык не узнать; его узнаёт событие из UI-потока."""
    module = _load_plugin_with_fake_orca(monkeypatch)
    ui_thread = False

    def app_info():
        if not ui_thread:
            raise RuntimeError("must be called from the main thread")
        return {"language": "ru_RU"}

    module.fake_orca.host.app_info = app_info
    module.set_language("en")
    cap = module.FirstLayerStrip()
    cap.on_load()
    assert module.current_language() == "en" and not cap.language_known
    cap.on_lifecycle_event("SliceGeometryFinished", None)  # поток слайсинга
    assert not cap.language_known
    ui_thread = True
    cap.on_lifecycle_event("ObjectAdded", None)
    assert module.current_language() == "ru" and cap.language_known
