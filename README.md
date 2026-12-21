# First Layer Strip

An [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer) plugin that prints a one-layer **test strip** along the edge of the bed right before your part's first layer. While the strip prints, watch it and adjust the Z offset live (baby-stepping): by the time the part starts, the first layer is dialed in.

Install it from [Orca Cloud Plugin Hub](https://cloud.orcaslicer.com/app/plugins/plugin-hub/10824ca1-1acc-426f-b14d-39a9978746e2) (subscribe, then activate it in OrcaSlicer), or download `plugin/first_layer_strip_any.py` and add it in OrcaSlicer under **File → Plugins**.

## How it works

- Runs on the G-code post-processing step: the strip is added to the G-code you export or send to the printer. It is not shown in the preview or in the time estimate.
- By default the strip is 180 × 12 mm, centred at the front edge, 5 mm from the edge: one perimeter, then short lines along Y from left to right, so every Z-offset change is easy to see.
- It keeps clear of the part. If the part's first layer (with skirt, brim and supports) is in the way, the strip moves sideways, gets shorter (down to 60 mm) or goes to the back edge. If there is no room anywhere, export stops with an error that says why: the plugin never drops the strip silently.
- Klipper: the strip is a separate object (`EXCLUDE_OBJECT_DEFINE`), so you can cancel it from Mainsail or Fluidd, and KAMP adaptive mesh and purge take it into account. This needs **Exclude objects** enabled in the printer settings; without it the strip is printed as usual.
- Uses the preset's first layer height and line width, flow ratio, retraction, travel speed and Z offset; works with relative and absolute extrusion.
- Rectangular beds only. Bed exclusion areas are avoided; with the "by object" print sequence the first layers of all objects are checked.

## Setup

1. Activate the plugin in OrcaSlicer (**File → Plugins**).
2. In the process preset, set **Slicing Pipeline Plugin** to **First Layer Strip**.
3. Optional settings, in the plugin's **Config** tab as JSON, for example `{"length_mm": 150, "width_mm": 15}`:

| Key | Default | Meaning |
|---|---|---|
| `length_mm` | 180 | strip length |
| `min_length_mm` | 60 | shortest strip allowed when the part is in the way |
| `width_mm` | 12 | strip width (along Y) |
| `line_width_mm` | `null` | strip line width; `null` uses the first-layer line width of the process preset |
| `layer_height_mm` | `null` | strip layer height; `null` uses the first-layer height of the process preset |
| `edge_margin_mm` | 5 | distance from the bed edge |
| `x_start_mm` | `null` | left end of the strip; `null` centres it |
| `speed_mm_s` | 25 | print speed |
| `clearance_mm` | 3 | minimum gap to the part's first layer |
| `flow_percent` | 100 | extra flow multiplier |
| `language` | `auto` | messages: `auto` (follows OrcaSlicer) or a language: `en`, `ru`, `de`, `es`, `fr`, `pt_BR`, `zh_CN`, `zh_TW` |

Only the strip uses `line_width_mm` and `layer_height_mm`; the part is printed with the preset. The line width must be 0.5–2 × the nozzle diameter, and the layer height at most 80% of the nozzle and smaller than the line width.

Messages are in English, Russian, German, Spanish, French, Portuguese (Brazil) and Chinese (Simplified and Traditional), following the language of OrcaSlicer; other languages get English. The translations were not written by native speakers: corrections are welcome in [Issues](https://github.com/vladimirgamalyan/orcaslicer-first-layer-strip/issues).

Tested with OrcaSlicer 2.5.3 and 2.5.4 on an Elegoo Neptune 4 Pro running Klipper. Other printers and firmwares should work but have not been tested: reports are welcome.

## Development

```sh
uv run pytest                                              # tests
uv run tools/add_strip.py plate_1.gcode -o with_strip.gcode  # add the strip to a sliced file
```

The plugin is a single file; all its logic is in pure functions that the tests call without OrcaSlicer. Code comments and some test names are in Russian.

## Support

Questions and bug reports: [GitHub Issues](https://github.com/vladimirgamalyan/orcaslicer-first-layer-strip/issues) or the comments on the Plugin Hub page.

## License

[MIT](LICENSE)
