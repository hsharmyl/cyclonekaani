"""Screenshot the site once for every new IMD bulletin, so there is a record of what people saw.

Saves data/archive/<storm id>/<bulletin number>/desktop.jpg and phone.jpg (full page). Run after fetch.py.
  python scripts/snapshot.py --check   exit 0 if the current bulletin has no snapshot yet, 1 otherwise
  python scripts/snapshot.py           take the snapshot (needs: pip install playwright; playwright install chromium)
"""
import functools
import http.server
import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "data.json"


def target() -> Path | None:
    d = json.loads(DATA.read_text())
    s = d.get("system") or {}
    if not s.get("bulletin"):
        return None
    return ROOT / "data" / "archive" / (s.get("id") or "unknown").replace("/", "-") / f"{int(s['bulletin']):03d}"


def main() -> int:
    out = target()
    if "--check" in sys.argv:
        return 0 if out and not (out / "desktop.jpg").exists() else 1
    if not out or (out / "desktop.jpg").exists():
        return 0
    from playwright.sync_api import sync_playwright
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ROOT))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/index.html"
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        b = p.chromium.launch()
        for name, w, h, scale in (("desktop", 1280, 900, 1), ("phone", 390, 844, 2)):
            pg = b.new_page(viewport={"width": w, "height": h}, device_scale_factor=scale)
            pg.goto(url, wait_until="networkidle")
            pg.wait_for_timeout(5000)                     # fonts, data and the first map frames
            pg.screenshot(path=str(out / f"{name}.jpg"), full_page=True, type="jpeg", quality=72)
            pg.close()
        b.close()
    srv.shutdown()
    print("snapshot saved to", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
