"""Добавить тестовую ленту в уже экспортированный G-code без OrcaSlicer.

Использует ту же логику, что и плагин; параметры печати берёт из блока CONFIG_BLOCK
в конце G-code, который пишет OrcaSlicer.

    uv run tools/add_strip.py plate_1.gcode
    uv run tools/add_strip.py plate_1.gcode -o out.gcode --config "{\"length_mm\": 150}"

Без -o результат пишется рядом с исходным файлом с суффиксом _strip.
"""

import argparse
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
import first_layer_strip_any as fls  # noqa: E402


def estimate_seconds(lines: list[str]) -> float:
    """Грубая оценка времени печати блока: длина перемещений / скорость, без разгонов."""
    x = y = z = 0.0
    feed = 1500.0
    total = 0.0
    for line in lines:
        cmd, words = fls.parse_words(line)
        if cmd not in fls.MOVES:
            continue
        feed = words.get("F", feed)
        nx, ny, nz = words.get("X", x), words.get("Y", y), words.get("Z", z)
        total += math.dist((x, y, z), (nx, ny, nz)) / (feed / 60)
        x, y, z = nx, ny, nz
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("input", type=Path, help="G-code, экспортированный из OrcaSlicer")
    parser.add_argument("-o", "--output", type=Path, help="куда записать результат")
    parser.add_argument("--config", help="настройки ленты в JSON, как во вкладке Config плагина")
    args = parser.parse_args()
    fls.set_language("ru")  # утилита для себя: сообщения по-русски, если не задано иначе

    with open(args.input, encoding="utf-8", errors="surrogateescape", newline="") as f:
        text = f.read()
    config = fls.config_from_gcode(text)
    if not config:
        print("Ошибка: в G-code нет блока CONFIG_BLOCK с настройками OrcaSlicer.", file=sys.stderr)
        return 1

    try:
        params = fls.read_print_params(config.get)
        settings = fls.load_settings(args.config)
        if settings.language != "auto":
            fls.set_language(settings.language)
        new_text, message = fls.add_strip(text, params, settings)
    except fls.StripError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1

    output = args.output or args.input.with_name(f"{args.input.stem}_strip{args.input.suffix}")
    with open(output, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
        f.write(new_text)

    lines = new_text.splitlines()
    block = lines[lines.index(fls.START_MARK):lines.index(fls.END_MARK) + 1]
    print(message)
    strip = fls.strip_print_params(params, settings)
    print(f"параметры ленты: линия {strip.line_width:.3f} мм, слой {strip.layer_height:g} мм, "
          f"скорость {settings.speed_mm_s:g} мм/с, строк G-code в ленте: {len(block)}")
    print(f"примерное время ленты: {estimate_seconds(block) / 60:.1f} мин (без учёта разгонов)")
    print(f"записано: {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
