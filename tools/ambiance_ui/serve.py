# /// script
# requires-python = ">=3.11"
# ///
"""Ambiance's editor without Home Assistant: the real page (custom_components/ambiance/www/editor.html) in a fake
Home Assistant (web/fake_ha.js). The integration's own engine runs in the browser (Pyodide, boot.py) on the demo
rooms (data/rooms/*.yaml).

    uv run tools/ambiance_ui/serve.py              # http://127.0.0.1:4016
    uv run tools/ambiance_ui/serve.py --out site/  # the same as static files (a hosted demo)
    uv run tools/ambiance_ui/serve.py room.yaml ... --export-dir DIR   # these rooms; the docs' pictures go to DIR

The page is read again at each load: edit www/editor.html and reload. Save and the live preview on lamps write and
send nothing. The day shown is 5 December 2026 (Paris), whatever the date today; `?date=YYYY-MM-DD` shows another.
The docs' pictures (SVGs of the timeline, the dimmer view and a panel, drawn by the real editor): see export.js and
"The docs' pictures" in custom_components/ambiance/docs/design.md. The page fetches Pyodide and the
packages it installs (ruamel.yaml, astral) from CDNs: the first load takes a few seconds.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
AMBIANCE = HERE.parents[1] / "custom_components" / "ambiance"
WEB, ROOMS = HERE / "web", HERE / "data" / "rooms"
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".json": "application/json",
         ".py": "text/plain; charset=utf-8", ".svg": "image/svg+xml", ".yaml": "text/plain; charset=utf-8"}


def editor_html() -> str:
    """The editor page, with the demo clock before any of its own scripts (the same Date in both windows)."""
    clock = (WEB / "clock.js").read_text()
    html = (AMBIANCE / "www" / "editor.html").read_text()
    # The editor is dark by the visitor's system (prefers-color-scheme); here by the switch on the page around it:
    # the dark variables apply under `html.dark`, which web/index.html sets.
    html, n = re.subn(r"@media \(prefers-color-scheme: dark\) \{\s*:root \{(.*?)\}\s*\}", r":root.dark {\1}", html, flags=re.S)
    assert n == 1, "editor.html's dark theme changed: adapt editor_html()"
    # The demo page's tab already says Ambiance: the title is hidden, except in the docs' pictures (`html.pictures`).
    style = "<style>html:not(.pictures) h1 { display: none; }</style>"
    sync = ('try { const p = parent.document.documentElement.classList; '
            'document.documentElement.classList.toggle("dark", p.contains("dark")); '
            'document.documentElement.classList.toggle("pictures", !!parent.DEMO_PICTURES); } catch (_) {}')
    return html.replace("<head>", f"<head>\n{style}\n<script>\n{clock}{sync}</script>", 1)


def files(rooms_files: list[Path]) -> dict[str, bytes]:
    out = {"/editor.html": editor_html().encode()}
    for f in WEB.iterdir():
        out["/" + ("" if f.name == "index.html" else f.name)] = f.read_bytes()
    for f in (HERE / "boot.py", HERE / "answer.py", AMBIANCE / "engine.py", AMBIANCE / "yamlio.py"):
        out[f"/py/{f.name}"] = f.read_bytes()
    rooms = rooms_files or sorted(ROOMS.glob("*.yaml"))
    for f in rooms:
        out[f"/rooms/{f.name}"] = f.read_bytes()
    out["/rooms/index.json"] = json.dumps([f.name for f in rooms]).encode()
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=4016)
    ap.add_argument("--out", type=Path, help="write static files there instead of serving")
    ap.add_argument("rooms", nargs="*", type=Path, help="room files to show instead of data/rooms/*.yaml")
    ap.add_argument("--export-dir", type=Path, help="where the page's /out/<name> posts go (the docs' pictures)")
    args = ap.parse_args()
    if args.out:
        shutil.rmtree(args.out, ignore_errors=True)
        for path, body in files(args.rooms).items():
            dest = args.out / (path.lstrip("/") or "index.html")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(body)
        print(f"wrote {args.out}")
        return

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            body = files(args.rooms).get(path)
            if body is None and path.startswith("/out/") and args.export_dir:  # what the page posted, to look at it
                f = args.export_dir / Path(path).name
                body = f.read_bytes() if f.exists() else None
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", TYPES.get(Path(path).suffix, TYPES[".html"]))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if not (self.path.startswith("/out/") and args.export_dir):
                self.send_error(404)
                return
            args.export_dir.mkdir(parents=True, exist_ok=True)
            (args.export_dir / Path(self.path).name).write_bytes(body)
            print(f"wrote {args.export_dir / Path(self.path).name}")
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a) -> None:
            pass

    print(f"http://127.0.0.1:{args.port}")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
