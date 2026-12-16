# Ambiance UI

Ambiance's editor without Home Assistant, on two demo rooms: for working on the editor, and for a hosted demo.

```bash
uv run tools/ambiance_ui/serve.py              # http://127.0.0.1:4016
uv run tools/ambiance_ui/serve.py --out site/  # the same as static files
```

The integration's own engine runs in the browser, in [Pyodide](https://pyodide.org) (Python compiled to WebAssembly),
so the page is static. The first load takes a few seconds and fetches Pyodide, `ruamel.yaml` and `astral` from CDNs.

| File | What it is |
|---|---|
| `data/rooms/*.yaml` | The demo rooms' files (a bedroom, a living room, a desk room: the house's own, in English, with generic lamp ids), in the format of `custom_components/ambiance/docs/room-file.md`. Check them with `uv run tools/ambiance_check.py --lat 48.85 --lon 2.35 --tz Europe/Paris tools/ambiance_ui/data/rooms/*.yaml`. |
| `serve.py` | The local server (`--out` writes static files). Reads `www/editor.html`, `engine.py` and `yamlio.py` at each load: edit them and reload. |
| `boot.py`, `answer.py` | What runs in Pyodide: `boot.py` loads the engine and the rooms; `answer.py` answers the editor's `ambiance/editor/*` commands. |
| `web/` | The demo page (light / dark switch), the fake Home Assistant (`fake_ha.js`: starts Pyodide and answers the editor's commands), the demo clock (5 December 2026, 17:00), `export.js` (the docs' pictures). |

The day shown is 5 December 2026, Paris (`?date=YYYY-MM-DD` for another). Save and the live preview on lamps write and send nothing.

`serve.py room.yaml … --export-dir DIR` shows your own room files and takes the docs' pictures (SVGs of the timeline, the keyframe panel and the dimmer view, drawn by the real editor, with `?export=…`): the procedure is in `custom_components/ambiance/docs/design.md`, "The docs' pictures".
