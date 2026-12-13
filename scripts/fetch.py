"""Data fetch for the Maldives cyclone tracker (run by GitHub Actions every 15 minutes).

Writes data/data.json for index.html. Every source is optional: if one fails,
the previous value in data.json is kept and the error is recorded.

Sources
- IMD cyclone page -> latest National Bulletin PDF -> track table, issue time,
  Maldives wind/sea text, Maldives wind by day, and the wind bands per atoll read from
  IMD's quadrant wind graphic (once per bulletin; check picture in data/imd_bands_check.jpg)
- Open-Meteo forecast -> daily max wind and gusts per atoll, wind grid for the map (hourly)
- Open-Meteo marine -> Malé sea level, daily wave height per atoll (every 3 h)
- Open-Meteo ensemble -> chance of gale per atoll in 3-hour steps (every 3 h)
  Open-Meteo sources are refetched less often than the workflow runs, to stay
  inside the free tier (10,000 weighted calls a day; each location counts).
- aviationweather.gov -> METAR for Maldivian airports
"""
from __future__ import annotations

import io
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "data.json"
HIST = ROOT / "data" / "history.json"
UA = {"User-Agent": "maldives-cyclone-tracker (github actions)"}
IST = timezone(timedelta(hours=5, minutes=30))
MVT = timezone(timedelta(hours=5))

CYCLONE_PAGE = "https://mausam.imd.gov.in/responsive/cycloneinformation.php"
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
METAR_URL = "https://aviationweather.gov/api/data/metar"
STATIONS = ["VRMM", "VRMH", "VRMK", "VRMT", "VRMG"]

ATOLLS = [
    ("Dhidhdhoo", 6.89, 73.11), ("Kulhudhuffushi", 6.62, 73.07), ("Funadhoo", 6.15, 73.29),
    ("Manadhoo", 5.77, 73.41), ("Ungoofaaru", 5.67, 73.03), ("Naifaru", 5.44, 73.37),
    ("Eydhafushi", 5.10, 73.07), ("Malé", 4.175, 73.51), ("Rasdhoo", 4.26, 72.99),
    ("Mahibadhoo", 3.757, 72.969), ("Felidhoo", 3.47, 73.55), ("Nilandhoo", 3.06, 72.89),
    ("Muli", 2.92, 73.58), ("Kudahuvadhoo", 2.67, 72.89), ("Veymandoo", 2.19, 73.10),
    ("Fonadhoo", 1.83, 73.50), ("Viligili", 0.76, 73.44), ("Thinadhoo", 0.53, 73.00),
    ("Fuvahmulah", -0.30, 73.42), ("Hithadhoo", -0.61, 73.09),
]
# Wind grid over the map area, 1 degree, every 3 hours
GRID = {"lat0": -2.0, "lon0": 71.0, "d": 1.0, "nx": 14, "ny": 11}
FORECAST_DAYS = 6  # model data runs this many days past today
SHOW_FROM = "2026-12-09"  # model tables start here (Maldives date), as Hussain asked, so the days the storm came in stay visible
MARINE = "https://marine-api.open-meteo.com/v1/marine"
ENSEMBLE = "https://ensemble-api.open-meteo.com/v1/ensemble"
ENS_MODELS = ["ecmwf_ifs025", "gfs025", "icon_seamless"]   # first one that answers is used
GALE_KMH = 62   # IMD: cyclonic storm / gale threshold, sustained wind
TIDE_AT = (4.175, 73.51)  # Malé

ROW = re.compile(
    r"(\d{2})\.(\d{2})\.(\d{2})\s*/\s*(\d{4})\s*\|?\s*"
    r"(-?\d+(?:\.\d)?)\s*([NS])?\s*/\s*(\d+(?:\.\d)?)\s*E?\s*\|?\s*"
    r"(\d+\s*-\s*\d+)\s*gusting\s*to\s*(\d+)\s*\|?\s*"
    r"([A-Za-z][A-Za-z ]+?)\s*(?=\n|\||$)",
    re.I,
)
ISSUE = re.compile(r"TIME OF ISSUE:\s*(\d{4})\s*HOURS\s*IST\s*\|?\s*DATED:\s*(\d{2})\.(\d{2})\.(\d{4})", re.I)
SYSID = re.compile(r"\(((?:BOB|ARB|LAND)/\d+/\d{4})\)")
BULNO = re.compile(r"NATIONAL BULLETIN NO\.?\s*(\d+)", re.I)
NAME = re.compile(r"(?:Cyclonic Storm|Cyclone)\s*[“\"']([A-Z][A-Za-z]+)", re.I)


def get(url: str, **kw) -> requests.Response:
    r = requests.get(url, headers=UA, timeout=60, **kw)
    r.raise_for_status()
    return r


# ---------- IMD ----------
DEBUG = ROOT / "data" / "debug_imd.txt"


def guess_slots(since: datetime | None, expect: datetime | None) -> list[datetime]:
    """Every :00 and :30 (IST) from now back to just before the last bulletin, expected time first.
    File names can be an hour or so off the printed issue time, so the window starts 2 h early."""
    now = datetime.now(IST).replace(second=0, microsecond=0)
    now = now.replace(minute=0 if now.minute < 30 else 30)
    start = max((since - timedelta(hours=2)) if since else now - timedelta(hours=26), now - timedelta(hours=26))
    slots, t = [], now
    while t >= start:
        slots.append(t)
        t -= timedelta(minutes=30)
    if expect:
        slots.sort(key=lambda s: abs((s - expect).total_seconds()))
    return slots


def guess_bulletin_url(last_no: int, since: datetime | None = None, expect: datetime | None = None) -> str | None:
    """IMD file names follow two patterns; try the next two numbers at each half-hour since the last bulletin."""
    fails = 0
    for no in (last_no + 1, last_no + 2):
        for t in guess_slots(since, expect):
            ds, hhmm = t.strftime("%d%b%Y"), t.strftime("%H%M")
            for url in (f"https://mausam.imd.gov.in/backend/assets/cyclone_pdf/{no}__National_Bulletin_No_{no}-{ds}_{hhmm}IST.pdf",
                        f"https://mausam.imd.gov.in/Forecast/marquee_data/{no}.%20National%20Bulletin%20No%20{no}-{ds}_{hhmm}IST.pdf"):
                try:
                    r = requests.head(url, headers=UA, timeout=6, allow_redirects=True)
                    if r.ok and "pdf" in r.headers.get("content-type", "").lower():
                        return url
                except requests.RequestException:
                    fails += 1
                    if fails > 6:  # IMD unreachable from here; stop probing
                        return None
    return None


def latest_bulletin_url(last_no: int = 0, since: datetime | None = None, expect: datetime | None = None) -> str:
    r = get(CYCLONE_PAGE)
    html = r.text
    links = re.findall(r'["\']([^"\'<>]+?\.pdf)["\']', html, re.I)
    DEBUG.write_text(f"status {r.status_code} bytes {len(html)}\n" + "\n".join(sorted(set(links))[:200]) + "\n")
    best, best_key = None, None
    for href in links:
        name = requests.utils.unquote(href)
        if "national" not in name.lower() or "bulletin" not in name.lower():
            continue
        m = re.search(r"No[ _.]*(\d+)", name, re.I)
        no = int(m.group(1)) if m else 0
        dm = re.search(r"(\d{2})([A-Za-z]{3})(\d{4})_(\d{4})IST", name)
        when = datetime.strptime("".join(dm.groups()[:3]) + dm.group(4), "%d%b%Y%H%M") if dm else datetime.min
        key = (when, no)  # newest issue first, bulletin number breaks ties
        if best_key is None or key > best_key:
            best, best_key = urljoin(CYCLONE_PAGE, href.replace(" ", "%20")), key
    guess = guess_bulletin_url(max(last_no, best_key[1] if best_key else 0), since, expect)
    if guess and (not best or int(re.search(r"No[ _.%20]*(\d+)", requests.utils.unquote(guess)).group(1)) > best_key[1]):
        return guess
    if not best:
        raise RuntimeError("no National Bulletin PDF found on the IMD page or by file name")
    return best


def fetch_pdf(url: str) -> bytes:
    r = get(url)
    if not r.content.startswith(b"%PDF"):
        raise RuntimeError(f"not a PDF: {url}")
    return r.content


def pdf_text(pdf: bytes) -> str:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        return "\n".join((p.extract_text() or "") for p in doc.pages)


def section(text: str, start: str, stops: list[str], limit: int = 700) -> str:
    i = text.lower().find(start.lower())
    if i < 0:
        return ""
    chunk = text[i + len(start): i + len(start) + limit]
    for s in stops:
        j = chunk.lower().find(s.lower())
        if j > 0:
            chunk = chunk[:j]
    return re.sub(r"\s+", " ", chunk).strip(" :-")


def parse_bulletin(text: str) -> dict:
    rows = []
    for m in ROW.finditer(text):
        dd, mo, yy, hhmm, lat, ns, lon, w, g, cat = m.groups()
        t = datetime(2000 + int(yy), int(mo), int(dd), int(hhmm[:2]), int(hhmm[2:]), tzinfo=IST)
        la = float(lat) * (-1 if (ns or "").upper() == "S" else 1)
        rows.append({"t": t.isoformat(), "lat": la, "lon": float(lon), "w": re.sub(r"\s", "", w),
                     "g": int(g), "cat": cat.strip().capitalize(), "obs": False})
    if not rows:
        raise RuntimeError("no track rows found in bulletin text")
    seen, track = set(), []
    for r in rows:  # the table can repeat on the track figure page
        if r["t"] not in seen:
            seen.add(r["t"])
            track.append(r)
    track.sort(key=lambda r: r["t"])
    track[0]["obs"] = True

    m = ISSUE.search(text)
    issued = None
    if m:
        hhmm, dd, mo, yyyy = m.groups()
        issued = datetime(int(yyyy), int(mo), int(dd), int(hhmm[:2]), int(hhmm[2:]), tzinfo=IST).isoformat()
    sysid = (SYSID.search(text) or [None, None])[1]
    no = int((BULNO.search(text) or [None, 0])[1])
    nm = NAME.search(text)

    stops = ["Sea condition", "Fishermen", "West Equatorial", "East Equatorial", "Gulf of Mannar",
             "Comorin", "Southeast Arabian", "Adjoining areas", "Next Message", "Next bulletin"]
    wind_part = text.split("Sea condition")[0] if "Sea condition" in text else text
    sea_part = text.split("Sea condition", 1)[1] if "Sea condition" in text else ""
    # drop a following section's numbering and heading that pdf text runs into, e.g. "(iv) Fisherman warning: •"
    tidy = lambda x: re.sub(r"\s*\bAdjoining\s+areas?(?:\s+of)?\s*$", "", re.sub(r"\s*\((?:i{1,3}|iv|vi{0,3}|ix|x)\)(?:\s.*)?$", "", x)).strip(" •")
    sea_stops = [x for x in stops if x != "Sea condition"]
    mtext = {
        "wind": tidy(section(wind_part, "along & off Maldives", stops)),
        "sea": tidy(section(sea_part, "along & off Maldives", sea_stops)),
        "fishermen": tidy("Fishermen " + section(text, "Fishermen", ["Next Message", "Next bulletin"], 500)) if "fishermen" in text.lower() else "",
    }
    # storm surge is its own numbered section; keep it only when it names the Maldives
    sg = re.search(r"Storm\s+Surge\s+Warning\s*:?\s*(.+?)(?=\s*\((?:i{1,3}|iv|v|vi{1,3}|ix|x)\)|\s*Swell|\s*Fisherm|$)", text, re.I | re.S)
    mtext["surge"] = re.sub(r"\s+", " ", sg.group(1)).strip(" •") if sg and "maldives" in sg.group(1).lower() else ""
    nxt = None
    MON = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
    m2 = re.search(r"(?<!no )Next\s+(?:message|bulletin)\s+(?:will\s+be\s+)?issued\s+at\s+(\d{4})\s*(?:hours|hrs)?\s*IST"
                   r"(?:\s*(?:of|on)?\s*(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9}))?", text, re.I)
    if m2 and issued:
        base = datetime.fromisoformat(issued)
        hh, mm = int(m2.group(1)[:2]), int(m2.group(1)[2:])
        if hh < 24 and mm < 60:
            mon = MON.get((m2.group(3) or "")[:3].lower())
            if m2.group(2) and mon:   # explicit day and month name
                year = base.year + (1 if mon < base.month else 0)
                try: nxt = datetime(year, mon, int(m2.group(2)), hh, mm, tzinfo=IST).isoformat()
                except ValueError: nxt = None
            else:                     # time only: the first such time after issue
                cand = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if cand <= base: cand += timedelta(days=1)
                nxt = cand.isoformat()
    # IMD's headline crossing statement, e.g. "across Maldives between latitude 2.0°N and 3.5°N during morning to noon of 11th December"
    crossing = None
    flat = re.sub(r"\s+", " ", text)
    cm = re.search(r"\b(a?cross(?:ing|ed)?)\s+(?:the\s+)?(?:(?:east|west|eastern|western)\s+coast\s+of\s+)?Maldives\s+between\s+(?:latitudes?\s+)?([\d.]+)\s*°?\s*N\s*(?:and|&|to|-)\s*([\d.]+)\s*°?\s*N\s*(?:,\s*([^,]{3,60}?))?\s*,?\s+(?:during|in|on|by)\s+(?:the\s+)?(.{3,60}?)\s+(?:of|on)\s+(?:today,?\s+)?(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)",
                   flat, re.I)
    crossing_text = None
    # where the centre lies now, in IMD's words: "about 80 km west-northwest of Kadhdhoo (Maldives)"
    now = None
    nm = re.search(r"lay\s+cent(?:e?r)ed\b.{0,400}?\babout\s+(\d+)\s*km\s+([a-z]+(?:-\s*[a-z]+)?)\s+of\s+([A-Z][A-Za-z' .-]{1,40}?)\s*\(", flat, re.I | re.S)
    if nm:
        now = {"km": int(nm.group(1)), "dir": re.sub(r"-\s+", "-", nm.group(2).lower()), "place": nm.group(3).strip()}
        mv = re.search(r"moved\s+(?:nearly\s+|mainly\s+)?([a-z]+(?:-\s*[a-z]+)?)wards?\b(?:\s+with\s+a\s+speed\s+of\s+(\d+)\s*kmph)?", flat, re.I)
        if mv:
            now["moving"] = re.sub(r"-\s+", "-", mv.group(1).lower())
            if mv.group(2): now["kmph"] = int(mv.group(2))
    else:
        print("position not parsed")
    if not cm:
        i = flat.lower().find("maldives between")
        print("crossing not parsed:", flat[max(0, i - 200):i + 300] if i >= 0 else "no 'Maldives between' in text")
        # keep IMD's own words so the site can show them instead of hiding the headline
        tm = re.search(r"\b(a?cross\w*\s[^.]{0,80}?Maldives\s+between\s.{5,220}?)(?=,\s*as\s|,\s*and\s+lay|\.\s|$)", flat, re.I)
        if tm:
            crossing_text = tm.group(1).strip()
    if cm and MON.get(cm.group(7)[:3].lower()) and issued:
        base = datetime.fromisoformat(issued)
        mon = MON[cm.group(7)[:3].lower()]
        try:
            day = datetime(base.year + (1 if mon < base.month else 0), mon, int(cm.group(6))).date().isoformat()
            when = cm.group(5).strip().lower()
            tm = re.fullmatch(r"(\d{2})(\d{2})\s*(?:to|-)\s*(\d{2})(\d{2})\s*(?:hrs?|hours)?\s*ist", when)
            if tm:   # e.g. "0130 to 0230 hrs ist" -> Maldives time (IST minus 30 min)
                f = lambda h, m: ((int(h) * 60 + int(m) - 30) % 1440)
                a, b = f(tm.group(1), tm.group(2)), f(tm.group(3), tm.group(4))
                when = f"{a // 60:02d}:{a % 60:02d} to {b // 60:02d}:{b % 60:02d}"
            crossing = {"lat": [float(cm.group(2)), float(cm.group(3))], "when": when, "date": day}
            if cm.group(4):   # e.g. "close to north of Kadhdhoo"
                crossing["near"] = cm.group(4).strip()
            if cm.group(1).lower().endswith("ed"):
                crossing["past"] = True
        except ValueError:
            crossing = None
    return {"system": {"id": sysid, "name": nm.group(1) if nm else None, "bulletin": no, "issued": issued, "next": nxt,
                       "crossing": crossing, "crossing_text": crossing_text, "now": now},
            "track": track, "maldives_text": mtext}


def merge_history(track: list[dict], sysid: str | None) -> list[dict]:
    """Keep every observed centre from earlier bulletins of the same system so the past track stays drawn."""
    store = json.loads(HIST.read_text()) if HIST.exists() else {}
    if isinstance(store, list):  # older format: one storm, no key
        store = {sysid or "unknown": store}
    key = sysid or "unknown"
    obs = {h["t"]: h for h in store.get(key, [])}
    for r in track:
        if r["obs"]:
            obs[r["t"]] = r
    hist = sorted(obs.values(), key=lambda r: r["t"])
    store[key] = hist
    HIST.write_text(json.dumps(store, ensure_ascii=False, indent=1))
    first_fc = track[0]["t"]
    past = [dict(h, obs=True) for h in hist if h["t"] < first_fc]
    return past + track


# ---------- IMD wind bands (quadrant wind graphic) ----------
# Bulletin page "FORECAST TRACK ALONG WITH QUADRANT WIND DISTRIBUTION": a map of the forecast swath with
# IMD's wind areas. We read the band outlines from the picture and georeference it from its own straight
# zone lines, anchored on the first forecast dot. Every step is gated; any doubt returns None.
BANDS = [  # id, km/h range, kt range (IMD legend)
    (0, [52, 61], [28, 33]), (1, [62, 91], [34, 49]), (2, [92, 117], [50, 63]), (3, [118, None], [64, None]),
]
BANDS_TITLE = "QUADRANT WIND DISTRIBUTION"
BANDS_TITLE_LOOSE = re.compile(r"Q?U?ADRANT\s+W?IND\s+DISTRIB\s*U?TION", re.I)
BANDS_CHECK = ROOT / "data" / "imd_bands_check.jpg"
ISLANDS = ROOT / "data" / "islands.json"   # inhabited islands + operating resorts with coordinates (CC0 dataset)
BANDS_LINE_TOL = 0.05     # deg: every zone line must sit this close to a whole or half degree
BANDS_SCALE_TOL = 0.01    # lon and lat scales must agree within 1 %
BANDS_ANCHOR_KM = 15      # first forecast dot to table row 1
BANDS_RING_MAX = 150


class BandsError(RuntimeError):
    pass


def _merc(lat):
    import numpy as np
    return np.degrees(np.log(np.tan(np.pi / 4 + np.radians(lat) / 2)))


def _imerc(m):
    import numpy as np
    return np.degrees(2 * np.arctan(np.exp(np.radians(m))) - np.pi / 2)


def _shift_or(m, out=None):
    """4-neighbour dilation by one pixel; pixels outside the array count as False."""
    o = m.copy() if out is None else out
    o[1:] |= m[:-1]; o[:-1] |= m[1:]; o[:, 1:] |= m[:, :-1]; o[:, :-1] |= m[:, 1:]
    return o


def _dilate(m, n):
    for _ in range(n):
        m = _shift_or(m)
    return m


def _erode(m, n):
    """4-neighbour erosion; pixels outside the array count as True (callers pad first)."""
    for _ in range(n):
        m = ~_shift_or(~m)
    return m


def _close(m, n=4):
    import numpy as np
    p = np.pad(m, n + 1)
    return _erode(_dilate(p, n), n)[n + 1:-n - 1, n + 1:-n - 1]


def _open(m, n):
    import numpy as np
    p = np.pad(m, n + 1)
    return _dilate(_erode(p, n), n)[n + 1:-n - 1, n + 1:-n - 1]


def _components(m):
    """4-connected components of a boolean image, by runs. Returns (runs, comp_id_per_run, n_comps);
    runs is an array of (row, start, end) with end exclusive."""
    import numpy as np
    H, W = m.shape
    p = np.zeros((H, W + 2), np.int8)
    p[:, 1:-1] = m
    d = np.diff(p, axis=1)
    sy, sx = np.nonzero(d == 1)
    ey, ex = np.nonzero(d == -1)
    runs = np.stack([sy, sx, ex], 1) if len(sy) else np.zeros((0, 3), int)
    n = len(runs)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    row_start = np.searchsorted(runs[:, 0], np.arange(H + 1)) if n else np.zeros(H + 1, int)
    rs = runs[:, 1].tolist(); re_ = runs[:, 2].tolist()
    for y in range(H - 1):
        a0, a1, b0, b1 = row_start[y], row_start[y + 1], row_start[y + 1], row_start[y + 2]
        i, j = a0, b0
        while i < a1 and j < b1:
            if rs[i] < re_[j] and rs[j] < re_[i]:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[max(ri, rj)] = min(ri, rj)
            if re_[i] < re_[j]:
                i += 1
            else:
                j += 1
    roots = np.array([find(i) for i in range(n)], int)
    uniq, comp = np.unique(roots, return_inverse=True) if n else (np.zeros(0, int), np.zeros(0, int))
    return runs, comp, len(uniq)


def _paint(shape, runs, sel):
    import numpy as np
    out = np.zeros(shape, bool)
    for y, s, e in runs[sel]:
        out[y, s:e] = True
    return out


def _largest(m):
    """Largest component, and the size of the second largest relative to it (label boxes in band colours
    make small pieces; a band split into two large pieces is a different picture)."""
    import numpy as np
    runs, comp, n = _components(m)
    if not n:
        return m.copy(), 1.0
    size = np.bincount(comp, weights=runs[:, 2] - runs[:, 1], minlength=n)
    order = np.argsort(size)[::-1]
    second = float(size[order[1]] / size[order[0]]) if n > 1 else 0.0
    return _paint(m.shape, runs, comp == order[0]), second


def _fill_holes(m):
    import numpy as np
    H, W = m.shape
    runs, comp, n = _components(~m)
    if not n:
        return m.copy()
    edge = (runs[:, 0] == 0) | (runs[:, 0] == H - 1) | (runs[:, 1] == 0) | (runs[:, 2] == W)
    outside = np.zeros(n, bool)
    outside[comp[edge]] = True
    return ~_paint(m.shape, runs, outside[comp])


def _band_colours(im):
    """Raw colour masks for IMD's translucent band fills (tuned on bulletin 13, checked at 0.7x and JPEG q40)."""
    r, g, b = (im[..., i].astype(int) for i in range(3))
    green = (g > 160) & (g - r > 55) & (g - b > 15) & (b < 170)
    blue = (b > 180) & (b - g > 30) & (r < 150) & (g < 170) & (r > 95)
    grey = (g > 160) & (g < 192) & (r > 130) & (r < 172) & (b > 172) & (b < 200) & (b - g < 22) & (g - r < 40)
    # IMD's translucent yellow (118+ km/h) sits on top of the green, so it reads yellow-green, about (140, 200, 104):
    # first seen in bulletin 21. Pure legend yellow (248, 248, 0) is kept too.
    yellow = ((r > 115) & (r < 175) & (g > 185) & (b > 70) & (b < 125) & (g - b > 70) & (r - b > 15)) | \
             ((r > 190) & (g > 170) & (b < 140) & (r - b > 80) & (g - b > 60))
    green = green & ~yellow
    # label boxes (white, navy border and text) give blue and grey edge pixels: leave them out
    label = _dilate((r > 235) & (g > 235) & (b > 235), 4)
    return {0: grey & ~label, 1: blue & ~label, 2: green & ~label, 3: yellow & ~label}


def _band_masks(im):
    """Cumulative masks: mask[k] = area with wind in band k or stronger. Closing bridges leader lines, outlines,
    the track line and label boxes; hole fill and largest component keep one solid area. Raises BandsError."""
    raw = _band_colours(im)
    H, W = im.shape[:2]
    masks, acc = {}, None
    for k in (3, 2, 1, 0):
        acc = raw[k] if acc is None else (acc | raw[k])
        if raw[k].sum() < (0.0005 if k == 3 else 0.002) * H * W:   # too few pixels: band not in the picture (the 118+ core is small)
            continue
        masks[k] = _largest(_fill_holes(_close(acc, max(4, round(W / 160)))))   # wide enough to bridge the black track and storm symbols
    return masks


def _check_masks(masks, H, W):
    ids = sorted(masks)
    # a weak system can have only the outer 52-61 km/h area (bulletin 34); a lone other colour is not a wind
    # area (the green cone of uncertainty on the track page reads as band 2)
    if len(ids) < 2 and ids != [0]:
        raise BandsError(f"fewer than two band colours found ({ids})")
    if ids != list(range(ids[0], ids[-1] + 1)):
        raise BandsError(f"band colours not contiguous: {ids}")
    for k in ids:
        m, second = masks[k]
        area = m.sum() / (H * W)
        if not (0.0008 if k == 3 else 0.003) <= area <= 0.6:
            raise BandsError(f"band {k} area {area:.3f} of the map is not sane")
        if second > 0.1:
            raise BandsError(f"band {k} is not one area (second piece {second:.2f} of the largest)")
    for inner, outer in zip(ids[1:], ids[:-1]):
        a, b = masks[inner][0], masks[outer][0]
        spill = (a & ~b).sum() / a.sum()
        if spill > 0.01:
            raise BandsError(f"band {inner} not inside band {outer} ({spill:.3f})")
        if a.sum() > 0.97 * b.sum():
            raise BandsError(f"band {outer} has no area outside band {inner}")


def _blocked(im, skip=None):
    """Pixels where a zone line cannot be seen or must not be looked for: brown box lines, navy label boxes
    and text, and (skip) the band areas, whose long outlines are nearly straight too."""
    a = im.astype(int)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    m = ((r - b > 30) & (r >= g)) | (b - r > 90)
    return m if skip is None else (m | skip)


def _zone_lines(im, axis, blocked):
    """Straight 1 px zone lines. axis 0: vertical lines. Returns [(position, run start, run end)]."""
    import numpy as np
    L = im.astype(int).sum(2)
    if axis == 1:
        L, blocked = L.T, blocked.T
    rid = np.zeros(L.shape, bool)
    rid[:, 2:-2] = (L[:, 2:-2] - L[:, :-4] < -40) & (L[:, 2:-2] - L[:, 4:] < -40) & ~blocked[:, 2:-2]
    # a line drawn over one background: the same colour on both sides (box shadows and band edges are not)
    rid[:, 3:-3] &= np.abs(L[:, :-6] - L[:, 6:]) < 45
    rid[:, :3] = rid[:, -3:] = False
    n_along = L.shape[0]
    min_len = max(90, int(0.07 * n_along))
    cols = []
    for x in range(L.shape[1]):
        idx = np.nonzero(rid[:, x])[0]
        if len(idx) < min_len:
            continue
        br = np.nonzero(np.diff(idx) > 4)[0]
        st, en = np.r_[0, br + 1], np.r_[br, len(idx) - 1]
        k = int(np.argmax(idx[en] - idx[st]))
        if idx[en[k]] - idx[st[k]] >= min_len:
            cols.append((x, int(idx[st[k]]), int(idx[en[k]])))
    # merge neighbouring columns (an antialiased line covers two); sub-pixel centre per 40 px piece along the
    # line, median of the pieces. A line that is not straight (a curved or tilted boundary) is not used.
    lines, group = [], []
    for c in cols + [(10 ** 9, 0, 0)]:
        if group and c[0] - group[-1][0] > 2:
            top = max(group, key=lambda g_: g_[2] - g_[1])
            lo, hi = max(group[0][0] - 4, 0), min(group[-1][0] + 5, L.shape[1])
            cs = []
            for y in range(top[1], top[2] - 19, 40):
                prof = L[y:min(y + 40, top[2] + 1), lo:hi].mean(0)
                w = prof.max() - prof
                w[w < 0.3 * w.max()] = 0
                if w.sum() > 0:
                    cs.append(lo + (w * np.arange(hi - lo)).sum() / w.sum())
            if len(cs) >= 3:
                med = float(np.median(cs))
                # IMD's zone lines are mid grey over the sea; black dashed leader lines from the label boxes are not
                xi = int(round(med))
                run = np.sort(L[top[1]:top[2] + 1, max(xi - 1, 0):xi + 2].min(1))
                dark = run[:max(1, len(run) // 3)].mean() < 300
                if np.mean(np.abs(np.array(cs) - med) <= 1.0) >= 0.6 and not dark:
                    lines.append((med, top[1], top[2]))
            group = []
        group.append(c)
    return lines


def _red_dots(im):
    """Centres of the red forecast dots (the thin red track line is removed by an opening)."""
    import numpy as np
    a = im.astype(int)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    small = im.shape[1] < 900   # zoomed-out maps draw dots of about 3 px radius, darker where they sit on a band
    red = (r > 130) & (r - g > 80) & (r - b > 70) if small else (r > 150) & (r - g > 100) & (r - b > 80)
    m = _open(red, 1 if small else 2)
    runs, comp, n = _components(m)
    out = []
    for k in range(n):
        rr = runs[comp == k]
        w = rr[:, 2] - rr[:, 1]
        area = w.sum()
        if area < (6 if small else 12):
            continue
        cy = (rr[:, 0] * w).sum() / area
        cx = ((rr[:, 1] + rr[:, 2] - 1) / 2 * w).sum() / area
        out.append((float(cx), float(cy)))
    return out


def _grid_fit(vals, pos_ref, deg_ref, scales, tol, merc=False):
    """For each candidate scale, how many lines land on a .0/.5 degree, given the anchor (pos_ref <-> deg_ref).
    Returns arrays (inliers, best_shift) per scale. Lines map to deg_ref + sign*(v - pos_ref)/s (+ shift)."""
    import numpy as np
    v = np.asarray(vals, float)[None, :]
    s = np.asarray(scales, float)[:, None]
    if merc:   # horizontal lines: y grows southward; Mercator latitude
        u = _imerc(_merc(deg_ref) - (v - pos_ref) / s)
    else:
        u = deg_ref + (v - pos_ref) / s
    shifts = np.arange(-0.2, 0.2001, 0.005)
    best_n = np.zeros(len(scales), int); best_sh = np.zeros(len(scales))
    best_err = np.full(len(scales), 9.0)
    for sh in shifts:
        e = np.abs((u + sh) * 2 - np.round((u + sh) * 2)) / 2
        n = (e <= tol).sum(1)
        err = np.where(e <= tol, e, 0).sum(1)
        better = (n > best_n) | ((n == best_n) & (err < best_err))
        best_n = np.where(better, n, best_n); best_sh = np.where(better, sh, best_sh); best_err = np.where(better, err, best_err)
    return best_n, best_sh


def _georef(im, track, skip=None):
    """Pixel <-> lat/lon from the zone lines, anchored on the first forecast dot. Returns dict or raises."""
    import numpy as np
    H, W = im.shape[:2]
    blk = _blocked(im, skip)
    xs = [l[0] for l in _zone_lines(im, 0, blk)]
    ys = [l[0] for l in _zone_lines(im, 1, blk)]
    if len(xs) < 2 or len(ys) < 2:
        raise BandsError(f"zone lines: {len(xs)} vertical, {len(ys)} horizontal (need 2 each)")
    dots = _red_dots(im)
    if not dots:
        raise BandsError("no forecast dots found")
    r0, r1 = track[0], track[-1]
    # the first dot is the one furthest back along the forecast direction (pixel x east, y south)
    dv = np.array([r1["lon"] - r0["lon"], -(r1["lat"] - r0["lat"])])
    if np.hypot(*dv) < 0.3:
        raise BandsError("forecast track too short to orient")
    P = np.array(dots)
    order = [int(k) for k in np.argsort(P @ dv)]
    scales = np.arange(25.0, 300.0, 0.02)

    def anchored(first, row):
        lat1, lon1 = row["lat"], row["lon"]
        nv, shv = _grid_fit(xs, first[0], lon1, scales, BANDS_LINE_TOL)
        nh, shh = _grid_fit(ys, first[1], lat1, scales, BANDS_LINE_TOL, merc=True)
        ok = (nv >= 2) & (nh >= 2)
        if not ok.any():
            return None, "zone lines do not sit on whole or half degrees at any scale"
        tot = np.where(ok, nv + nh, 0)
        cand = np.nonzero(tot >= tot.max() - 1)[0]
        # several scales can fit the lines (e.g. half the true scale). Keep fits that pass every gate, then the one
        # with most lines on the grid, then the one whose dots follow the table best.
        best, why = None, "no consistent grid from the zone lines"
        for grp in np.split(cand, np.nonzero(np.diff(cand) > 1)[0] + 1):
            i = grp[np.argmax(tot[grp])]
            fit = _refine(xs, ys, first, lat1, lon1, scales[i], shv[i], shh[i])
            if fit is None:
                continue
            if abs(fit["s_lon"] / fit["s_lat"] - 1) > BANDS_SCALE_TOL:
                why = f"lon scale {fit['s_lon']:.2f} and lat scale {fit['s_lat']:.2f} px/deg differ by more than 1%"
                continue
            if fit["max_line_err"] > max(BANDS_LINE_TOL, 2.0 / fit["s_lon"]):   # 2 px on zoomed-out maps
                why = f"a zone line is {fit['max_line_err']:.3f} deg off a half degree"
                continue
            # a stray line or two (an inset box, a label leader) is allowed only when at least 4 lines each way fit
            if fit["rejected"] and not (len(fit["rejected"]) <= 2 and fit["n_v"] >= 4 and fit["n_h"] >= 4):
                why = f"straight lines off the half-degree grid at {fit['rejected']} (scale {fit['s_lon']:.1f} px/deg)"
                continue
            d1 = _km(fit, first[0], first[1], lat1, lon1)
            if d1 > BANDS_ANCHOR_KM:
                why = f"first forecast dot is {d1:.0f} km from table row 1"
                continue
            d = [min(_km(fit, px, py, r["lat"], r["lon"]) for px, py in P) for r in track]
            key = (fit["n_v"] + fit["n_h"], -float(np.median(d)))
            if best is None or key > best[0]:
                best = (key, fit, d1, tuple(first))
        return best, why

    # normal case: the first dot is table row 1. On small maps the dots at the start of the forecast can sit
    # on the black observed track and go unseen (bulletin 31), so then try the first dot as row 2 or row 3,
    # with every gate unchanged; the dots must still follow the whole table.
    best, why = anchored(P[order[0]], track[0])
    if best is None:
        for j in (1, 2):
            if j < len(track):
                alt, _ = anchored(P[order[0]], track[j])
                if alt is not None and alt[0][1] > -BANDS_ANCHOR_KM:
                    best = alt
                    print(f"imd_bands: first dot seen is table row {j + 1}")
                    break
    if best is None:
        raise BandsError(why)
    (n_lines, neg_score), fit, d1, first = best
    score = -neg_score
    fit.update(anchor_km=round(d1, 1), track_median_km=round(score, 1), dots=dots, first=first)
    return fit


def _refine(xs, ys, first, lat1, lon1, s, shv, shh):
    """Assign each line its half degree (from the anchor), then least squares per axis."""
    import numpy as np
    xs, ys = np.asarray(xs), np.asarray(ys)
    u = lon1 + (xs - first[0]) / s + shv
    du = np.round(u * 2) / 2
    iv = np.abs(u - du) <= BANDS_LINE_TOL
    w = _imerc(_merc(lat1) - (ys - first[1]) / s) + shh
    dw = np.round(w * 2) / 2
    ih = np.abs(w - dw) <= BANDS_LINE_TOL
    if iv.sum() < 2 or ih.sum() < 2 or len(set(du[iv])) < 2 or len(set(dw[ih])) < 2:
        return None
    A = np.c_[du[iv], np.ones(iv.sum())]
    s_lon, x0 = np.linalg.lstsq(A, xs[iv], rcond=None)[0]          # x = x0 + s_lon * lon
    B = np.c_[-_merc(dw[ih]), np.ones(ih.sum())]
    s_lat, y0 = np.linalg.lstsq(B, ys[ih], rcond=None)[0]          # y = y0 - s_lat * merc(lat)
    if s_lon <= 0 or s_lat <= 0:
        return None
    err_v = np.abs((xs[iv] - x0) / s_lon - du[iv])
    err_h = np.abs(_imerc((y0 - ys[ih]) / s_lat) - dw[ih])
    return {"s_lon": float(s_lon), "x0": float(x0), "s_lat": float(s_lat), "y0": float(y0),
            "n_v": int(iv.sum()), "n_h": int(ih.sum()), "lines_v": sorted(zip(xs[iv].round(1).tolist(), du[iv].tolist())),
            "lines_h": sorted(zip(ys[ih].round(1).tolist(), dw[ih].tolist())),
            "rejected": [round(float(v), 1) for v in np.r_[xs[~iv], ys[~ih]]],
            "max_line_err": float(max(err_v.max(), err_h.max()))}


def _px2ll(fit, x, y):
    return float(_imerc((fit["y0"] - y) / fit["s_lat"])), float((x - fit["x0"]) / fit["s_lon"])


def _ll2px(fit, lat, lon):
    return fit["x0"] + lon * fit["s_lon"], fit["y0"] - float(_merc(lat)) * fit["s_lat"]


def _km(fit, x, y, lat, lon):
    la, lo = _px2ll(fit, x, y)
    return 111.19 * math.hypot(la - lat, (lo - lon) * math.cos(math.radians((la + lat) / 2)))


def _trace(m):
    """Outer boundary of a solid one-component mask (Moore neighbour tracing), as pixel (x, y) points."""
    import numpy as np
    H, W = m.shape
    p = np.zeros((H + 2, W + 2), bool)
    p[1:-1, 1:-1] = m
    ys, xs = np.nonzero(p)
    start = (int(ys[0]), int(xs[0]))          # topmost, then leftmost
    nb = [(-1, 0), (-1, 1), (0, 1), (1, 1), (1, 0), (1, -1), (0, -1), (-1, -1)]   # clockwise from north
    out, cur, look = [start], start, 6
    for _ in range(4 * (H + W) * 8):
        for i in range(8):
            dd = (look + i) % 8
            ny, nx = cur[0] + nb[dd][0], cur[1] + nb[dd][1]
            if p[ny, nx]:
                cur, look = (ny, nx), (dd + 6) % 8
                break
        else:
            break                             # single pixel
        if cur == start:
            break
        out.append(cur)
    return [(x - 1, y - 1) for y, x in out]


def _dp(pts, eps):
    """Douglas-Peucker on an open polyline."""
    import numpy as np
    P = np.asarray(pts, float)
    keep = np.zeros(len(P), bool); keep[0] = keep[-1] = True
    stack = [(0, len(P) - 1)]
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        seg = P[b] - P[a]
        L = math.hypot(*seg) or 1e-9
        d = np.abs(seg[0] * (P[a + 1:b, 1] - P[a, 1]) - seg[1] * (P[a + 1:b, 0] - P[a, 0])) / L
        i = int(np.argmax(d))
        if d[i] > eps:
            keep[a + 1 + i] = True
            stack += [(a, a + 1 + i), (a + 1 + i, b)]
    return P[keep].tolist()


def _simplify_ring(ring, max_pts):
    import numpy as np
    P = np.asarray(ring, float)
    j = int(np.argmax(((P - P[0]) ** 2).sum(1)))
    eps = 1.0
    while True:
        out = _dp(P[:j + 1], eps)[:-1] + _dp(np.r_[P[j:], P[:1]], eps)[:-1]
        if len(out) <= max_pts:
            return out
        eps *= 1.5


def _page_images(pdf_bytes):
    """[(page index, page text, [PIL images])] for every page of the PDF."""
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(pdf_bytes)
    out = []
    try:
        for i in range(len(doc)):
            page = doc[i]
            txt = page.get_textpage().get_text_bounded() or ""
            ims = []
            for obj in page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,), max_depth=3):
                try:
                    im = obj.get_bitmap(render=False).to_pil()
                except Exception:
                    continue
                if im.width * im.height >= 200_000:
                    ims.append(im.convert("RGB"))
            out.append((i, re.sub(r"\s+", " ", txt), ims))
    finally:
        doc.close()
    return out


BASED_ON = re.compile(r"BASED\s+ON\s+(\d{2})(\d{2})\s*UTC.*?OF\s+(\d{1,2})\s*(?:ST|ND|RD|TH)?\s+([A-Z]{3})[A-Z]*\s+(\d{4})", re.I | re.S)


def _based_on(txt):
    m = BASED_ON.search(txt)
    if not m:
        return None
    hh, mm, dd, mon, yyyy = m.groups()
    try:
        t = datetime.strptime(f"{dd} {mon.title()} {yyyy} {hh}{mm}", "%d %b %Y %H%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return t


def _map_crop(a):
    """Box (x0, y0, x1, y1) of the map: the largest block of rows and columns that are mostly sea. Leaves out
    the title, legend and the "impact over the sea" table, whose rows use the band colours."""
    import numpy as np
    r, g, b = (a[..., i].astype(int) for i in range(3))
    sea = (b > 190) & (b - r > 40) & (g > 150)

    def longest(v, gap=6):
        idx = np.nonzero(v)[0]
        if not len(idx):
            return None
        br = np.nonzero(np.diff(idx) > gap)[0]
        st, en = np.r_[0, br + 1], np.r_[br, len(idx) - 1]
        k = int(np.argmax(idx[en] - idx[st]))
        return int(idx[st[k]]), int(idx[en[k]])

    rows = longest(sea.mean(1) > 0.15)
    if not rows:
        raise BandsError("no map (sea) area in the picture")
    cols = longest(sea[rows[0]:rows[1] + 1].mean(0) > 0.15)
    if not cols:
        raise BandsError("no map (sea) area in the picture")
    x0, y0, x1, y1 = cols[0] + 3, rows[0] + 3, cols[1] - 2, rows[1] - 2
    if (x1 - x0) < 400 or (y1 - y0) < 300 or (x1 - x0) * (y1 - y0) < 0.3 * a.shape[0] * a.shape[1]:
        raise BandsError(f"map area too small ({x1 - x0}x{y1 - y0})")
    return x0, y0, x1, y1


def bands_from_image(im, track: list[dict]) -> tuple[dict, dict]:
    """Band masks and georeference from one picture. Returns (result without bulletin fields, debug). Raises BandsError."""
    import numpy as np
    full = np.asarray(im.convert("RGB"))
    box = _map_crop(full)
    a = full[box[1]:box[3], box[0]:box[2]]
    H, W = a.shape[:2]
    masks = _band_masks(a)
    _check_masks(masks, H, W)
    fit = _georef(a, track, _dilate(masks[min(masks)][0], 6))
    # kt gate: a band only counts if the table's winds reach its lower limit somewhere in the forecast
    # (upper end of IMD's range: bulletin 30 has 85-95 km/h, 50 kt on the map, and draws the 92-117 area)
    top = max(max(int(v) for v in re.findall(r"\d+", r["w"])) for r in track)
    keep = [k for k in sorted(masks) if BANDS[k][1][0] <= top]
    if not keep:
        raise BandsError("no band reached by the forecast winds")
    bands, outlines = [], {}
    for k in keep:
        ring_px = _trace(masks[k][0])
        if len(ring_px) < 20:
            raise BandsError(f"band {k} outline too short")
        simple = _simplify_ring(ring_px, BANDS_RING_MAX)
        outlines[k] = simple
        ring = [[round(la, 2), round(lo, 2)] for la, lo in (_px2ll(fit, x, y) for x, y in simple)]
        bands.append({"id": k, "kmh": BANDS[k][1], "kt": BANDS[k][2], "rings": [ring]})

    def band_at(lat, lon):
        x, y = _ll2px(fit, lat, lon)
        xi, yi = int(round(x)), int(round(y))
        if not (0 <= xi < W and 0 <= yi < H):
            raise BandsError(f"atoll point {lat},{lon} is outside the picture")
        hit = [k for k in keep if masks[k][0][yi, xi]]
        return max(hit) if hit else None

    rank = lambda v: -1 if v is None else v
    atolls, points = {}, []
    for name, lat, lon in ATOLLS:
        cap = band_at(lat, lon)
        vals = [cap] + [band_at(la, lo) for la, lo in ATOLL_SAMPLES.get(name, [])]
        atolls[name] = {"capital": cap, "max": max(vals, key=rank), "min": min(vals, key=rank)}
        points.append((name, [(lat, lon)] + list(ATOLL_SAMPLES.get(name, []))))
    # every inhabited island and operating resort (data/islands.json): band at the island's own coordinates
    islands = {}
    try:
        isl = json.loads(ISLANDS.read_text())
        for kind in ("inhabited", "resorts"):
            rows = []
            for name, atoll, la, lo in isl.get(kind, []):
                try:
                    rows.append([name, atoll, band_at(la, lo)])
                except BandsError:
                    rows.append([name, atoll, None])   # outside the picture: no reading
            islands[kind] = rows
    except Exception as e:
        print("imd_bands islands skipped:", repr(e))
    dbg = {"fit": fit, "outlines": outlines, "points": points, "masks": {k: masks[k][0] for k in keep}, "box": box}
    out = {"bands": bands, "atolls": atolls}
    if islands:
        out["islands"] = islands
    return out, dbg


def write_bands_check(im, dbg, path=BANDS_CHECK, title=""):
    """IMD's picture with our band outlines, zone lines, anchor dot and atoll points drawn on top."""
    from PIL import ImageDraw
    fit = dbg["fit"]
    out = im.convert("RGB").crop(dbg["box"])
    d = ImageDraw.Draw(out)
    H = out.height; W = out.width
    for x, _ in fit["lines_v"]:
        d.line([(x, 0), (x, H)], fill=(255, 0, 255), width=2)
    for y, _ in fit["lines_h"]:
        d.line([(0, y), (W, y)], fill=(255, 0, 255), width=2)
    col = {0: (40, 40, 40), 1: (0, 0, 230), 2: (0, 110, 0), 3: (200, 150, 0)}
    for k, ring in dbg["outlines"].items():
        d.line([tuple(p) for p in ring] + [tuple(ring[0])], fill=col[k], width=3)
    fx, fy = fit["first"]
    d.ellipse([fx - 9, fy - 9, fx + 9, fy + 9], outline=(255, 0, 255), width=3)
    for name, pts in dbg["points"]:
        for i, (la, lo) in enumerate(pts):
            x, y = _ll2px(fit, la, lo)
            if i == 0:
                d.ellipse([x - 4, y - 4, x + 4, y + 4], fill=(0, 0, 0))
                d.text((x + 6, y - 6), name, fill=(0, 0, 0))
            else:
                d.line([(x - 4, y), (x + 4, y)], fill=(0, 0, 0)); d.line([(x, y - 4), (x, y + 4)], fill=(0, 0, 0))
    d.text((8, H - 20), title, fill=(0, 0, 0))
    path.parent.mkdir(exist_ok=True)
    if out.width > 1000:   # keep the committed check picture small (it is rewritten once per bulletin)
        out = out.resize((1000, round(out.height * 1000 / out.width)))
    out.convert("RGB").save(path, "JPEG", quality=70, optimize=True)


def imd_bands(pdf_bytes: bytes, text: str, system: dict, track_table: list[dict], errors: dict | None = None,
              check: Path | None = BANDS_CHECK) -> dict | None:
    """data.imd_bands per the data contract, or None (with errors["imd_bands"]) if any gate fails."""
    errors = {} if errors is None else errors
    try:
        if not track_table:
            raise BandsError("no forecast table")
        pages = _page_images(pdf_bytes)
        # the title's font sometimes drops letters in the text layer ("ADRANT IND DISTRIB TION"), so match loosely
        titled = [p for p in pages if BANDS_TITLE.lower() in p[1].lower() or BANDS_TITLE_LOOSE.search(p[1])]
        # some bulletins carry the title as text; others are scanned pages with no text layer, so the
        # picture is then picked by content alone (it must pass every gate, and only one may)
        pool = titled or [p for p in pages if not p[1].strip()]
        if not pool:
            raise BandsError(f"no page titled {BANDS_TITLE!r} and no image-only pages")
        t0 = datetime.fromisoformat(track_table[0]["t"]).astimezone(timezone.utc)
        found, why = [], []
        for page_no, page_txt, ims in pool:
            based = _based_on(page_txt)
            if titled and based is None:
                # garbled text layer: the hour is lost but the day survives ("BASED ON 3 TC ... 11TH DECEMBER");
                # accept the page only when that day is the day of table row 1, then the picture gates decide
                dm = re.search(r"BASED\s+ON\b.{0,60}?\b(\d{1,2})\s*(?:ST|ND|RD|TH)\s+DECEMBER", page_txt, re.I | re.S)
                if not dm or int(dm.group(1)) != t0.astimezone(IST).day:
                    why.append(f"page {page_no + 1}: BASED ON time not found")
                    continue
                # the UTC hour survives with its zeros dropped ("0600 UTC" -> "6 TC", "1200 UTC" -> "12 TC"):
                # it must match table row 1 the same way, or the picture is older than the table (bulletin 32)
                hm = re.search(r"BASED\s+ON\s+([1-9]*)\s*U?TC\b", page_txt, re.I)
                want = f"{t0.astimezone(timezone.utc):%H%M}".replace("0", "")
                if not hm or hm.group(1) != want:
                    why.append(f"page {page_no + 1}: graphic UTC time reads '{hm.group(1) if hm else '?'}' but table row 1 is {t0:%d %H%MZ}")
                    continue
                print(f"imd_bands: page {page_no + 1} BASED ON day {dm.group(1)} and UTC hour match table row 1")
            if based is not None and abs((based - t0).total_seconds()) > 60:
                why.append(f"page {page_no + 1}: graphic based on {based:%d %H%MZ} but table row 1 is {t0:%d %H%MZ}")
                continue
            for im in ims:   # the picture must hold at least two nested band colours and pass the georeference
                try:
                    res, dbg = bands_from_image(im, track_table)
                except BandsError as e:
                    why.append(f"page {page_no + 1} {im.width}x{im.height}: {e}")
                    continue
                found.append((page_no, based or t0, im, res, dbg))
        if not found:
            raise BandsError("; ".join(why) or "no picture to read")
        if len(found) > 1:
            raise BandsError("more than one picture passes the band checks: pages " + ", ".join(str(f[0] + 1) for f in found))
        page_no, based, im, res, dbg = found[0]
        out = {"bulletin": system.get("bulletin"), "based_on": based.strftime("%Y-%m-%dT%H:%MZ"),
               "source": f"IMD quadrant wind graphic, national bulletin page {page_no + 1}", **res}
        f = dbg["fit"]
        print(f"imd_bands: scale {f['s_lon']:.2f}/{f['s_lat']:.2f} px/deg, anchor {f['anchor_km']} km, "
              f"lines v {f['lines_v']} h {f['lines_h']} rejected {f['rejected']}")
        if check:
            try:
                write_bands_check(im, dbg, check, f"bulletin {system.get('bulletin')} based on {out['based_on']}")
            except Exception as e:
                print("imd_bands check image failed:", repr(e))
        return out
    except Exception as e:
        errors["imd_bands"] = f"bulletin {system.get('bulletin')}: {e}" if isinstance(e, BandsError) else \
            f"retry bulletin {system.get('bulletin')}: {e!r}"   # unexpected error: try again next run
        if check and check.exists():
            check.unlink()      # an old bulletin's check picture would mislead
        return None


# ---------- Maldives wind by day (bulletin text) ----------
_TOD = r"(early\s+morning|morning|forenoon|afternoon|evening|night|midnight)"
_MON = r"(?:\s*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?)?"
_DAY = r"(\d{1,2})\s*(?:st|nd|rd|th)?" + _MON
WIND_TRIPLE = re.compile(r"(\d{2,3})\s*-\s*(\d{2,3})\s*(?:kmph|km/h|kmh)?\s*gusting\s+to\s+(\d{2,3})\s*(?:kmph|km/h|kmh)?", re.I)
WIND_RANGE = re.compile(rf"^from\s+(?:(?:the\s+)?{_TOD}\s+of\s+)?{_DAY}(?:\s+{_TOD})?\s+(?:till|until|to|up\s*to)\s+"
                        rf"(?:(?:the\s+)?{_TOD}\s+of\s+)?{_DAY}(?:\s+{_TOD})?\b", re.I)
WIND_ONE = re.compile(rf"^(?:(?:would|will)\s+(?:prevail|continue)\s+)?(on|by|during|till|until)\s+(?:the\s+)?"
                      rf"(?:{_TOD}\s+of\s+)?{_DAY}(?:\s+{_TOD})?\b", re.I)
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def _resolve_day(day: str, mon: str | None, base) -> str | None:
    d = int(day)
    if mon:
        m = _MONTHS.index(mon[:3].lower()) + 1
        y = base.year + (1 if m < base.month - 6 else 0) - (1 if m > base.month + 6 else 0)
    else:
        m, y = base.month, base.year
        if d < base.day - 10:          # e.g. "2nd" in a bulletin of 30 Nov
            m, y = (1, y + 1) if m == 12 else (m + 1, y)
    try:
        return datetime(y, m, d).date().isoformat()
    except ValueError:
        return None


def maldives_wind_days(wind_text: str, issued: str | None) -> list[dict] | None:
    """Per-day strongest wind from IMD's "Along & off Maldives" wind paragraph. A statement is used only if a
    date expression follows the wind figures directly; anything else is left out rather than guessed."""
    if not wind_text or not issued:
        return None
    base = datetime.fromisoformat(issued).astimezone(IST).date()
    t = re.sub(r"\s+", " ", wind_text)
    t = re.sub(r"\b(\d{1,2})\s+(st|nd|rd|th)\b", r"\1\2", t)            # "9 th" from broken pdf text
    hits = list(WIND_TRIPLE.finditer(t))
    days: dict[str, dict] = {}
    for i, m in enumerate(hits):
        lo, hi, gust = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if not (0 < lo < hi <= 300 and hi < gust <= 350):
            continue
        end = hits[i + 1].start() if i + 1 < len(hits) else len(t)
        seg = t[m.end():end]
        seg = re.split(r"\.\s|;|,|\bthereafter\b", seg, maxsplit=1, flags=re.I)[0].strip()
        r = WIND_RANGE.match(seg)
        if r:
            g = r.groups()   # tod_of, day, mon, tod | tod_of, day, mon, tod
            tod = g[7] or g[4]
            if not tod:
                continue      # "till 11th" without a time of day: the span is unclear
            date, when = _resolve_day(g[5], g[6], base), "until " + re.sub(r"\s+", " ", tod.lower())
        else:
            o = WIND_ONE.match(seg)
            if not o:
                continue
            prep, tod_of, day, mon, tod = o.groups()
            tod = (tod or tod_of or "").lower()
            prep = prep.lower()
            if prep in ("till", "until"):
                if not tod:
                    continue
                when = "until " + tod
            elif prep == "by":
                when = ("by " + tod) if tod else None
            else:
                when = tod or None
            date = _resolve_day(day, mon, base)
        if not date:
            continue
        cur = days.get(date)
        if cur is None or (hi, gust) > (cur["kmh"][1], cur["gust"]):
            days[date] = {"date": date, "kmh": [lo, hi], "gust": gust, "when": when}
    return [days[k] for k in sorted(days)] or None


# ---------- Open-Meteo ----------
def end_date(start: str) -> str:
    # always runs FORECAST_DAYS past today, even when the start is an earlier day
    base = max(datetime.fromisoformat(start).date(), datetime.now(MVT).date())
    return (base + timedelta(days=FORECAST_DAYS)).isoformat()


def atoll_daily(start: str) -> dict:
    p = {"latitude": ",".join(str(a[1]) for a in ATOLLS), "longitude": ",".join(str(a[2]) for a in ATOLLS),
         "daily": "wind_speed_10m_max,wind_gusts_10m_max,precipitation_sum", "timezone": "Indian/Maldives",
         "start_date": start, "end_date": end_date(start), "wind_speed_unit": "kmh"}
    js = check_locs(get(OPEN_METEO, params=p).json(), [(a[1], a[2]) for a in ATOLLS])
    out = {"dates": js[0]["daily"]["time"], "wind_max": {}, "gust_max": {}, "rain": {}, "model": "Open-Meteo best match"}
    for (isle, _, _), d in zip(ATOLLS, js):
        out["wind_max"][isle] = d["daily"]["wind_speed_10m_max"]
        out["gust_max"][isle] = d["daily"]["wind_gusts_10m_max"]
        out["rain"][isle] = d["daily"]["precipitation_sum"]
    return out


def wind_grid(start: str) -> dict:
    g = GRID
    pts = [(g["lat0"] + j * g["d"], g["lon0"] + i * g["d"]) for j in range(g["ny"]) for i in range(g["nx"])]
    p = {"latitude": ",".join(f"{a:.1f}" for a, _ in pts), "longitude": ",".join(f"{b:.1f}" for _, b in pts),
         "hourly": "wind_speed_10m,wind_direction_10m", "timezone": "GMT", "wind_speed_unit": "kmh",
         "start_date": start, "end_date": end_date(start)}
    js = check_locs(get(OPEN_METEO, params=p).json(), pts)
    times = js[0]["hourly"]["time"]
    idx = list(range(0, len(times), 3))
    u, v = [], []
    for k in idx:
        uu, vv = [], []
        for d in js:
            s = d["hourly"]["wind_speed_10m"][k] or 0
            th = math.radians(d["hourly"]["wind_direction_10m"][k] or 0)
            uu.append(round(-s * math.sin(th), 1))  # direction is where wind comes FROM
            vv.append(round(-s * math.cos(th), 1))
        u.append(uu)
        v.append(vv)
    return {**g, "times": [times[k] + "Z" for k in idx], "u": u, "v": v}


def tide(start: str) -> dict:
    p = {"latitude": TIDE_AT[0], "longitude": TIDE_AT[1], "hourly": "sea_level_height_msl", "timezone": "GMT",
         "start_date": start, "end_date": end_date(start)}
    js = get(MARINE, params=p).json()
    h = js["hourly"]
    return {"times": [t + "Z" for t in h["time"]], "height": h["sea_level_height_msl"],
            "source": "Open-Meteo marine model (sea level incl. tide)"}


# extra points inside each atoll (north and south ends), so a long atoll is not judged on its capital alone
ATOLL_SAMPLES = {
    "Dhidhdhoo": [(7.05, 72.88)],
    "Kulhudhuffushi": [(6.74, 72.95), (6.3, 72.66)],
    "Funadhoo": [(6.31, 73.21), (6.05, 73.1)],
    "Manadhoo": [(5.93, 73.39), (5.68, 73.33)],
    "Ungoofaaru": [(5.92, 72.94), (5.46, 73.02)],
    "Naifaru": [(5.54, 73.45), (5.28, 73.46)],
    "Eydhafushi": [(5.32, 73.05), (4.88, 72.95)],
    "Malé": [(4.61, 73.5), (3.89, 73.39)],
    "Rasdhoo": [(4.4, 72.96), (4.09, 72.75)],
    "Mahibadhoo": [(3.96, 72.75), (3.55, 72.84)],
    "Felidhoo": [(3.74, 73.41), (3.35, 73.47)],
    "Nilandhoo": [(3.29, 72.91), (2.91, 72.86)],
    "Muli": [(3.13, 73.46), (2.79, 73.43)],
    "Kudahuvadhoo": [(2.81, 72.85), (2.45, 72.9)],
    "Veymandoo": [(2.46, 73.2)],
    "Fonadhoo": [(2.07, 73.56), (1.79, 73.39)],
    "Viligili": [(0.89, 73.33), (0.39, 73.41)],
    "Thinadhoo": [(0.63, 73.06), (0.26, 73.12)],
    "Fuvahmulah": [],
    "Hithadhoo": [(-0.57, 73.2)],
}
GALE_BLOCK_H = 3
GALE_EVERY_S = 3 * 3600   # ensemble runs only update every 6 to 12 hours


REFRESH_S = {"atoll_daily": 3600, "wind_grid": 3600, "tide": 3 * 3600, "waves": 3 * 3600, "gale_chance": GALE_EVERY_S}


def fresh(data: dict, key: str) -> bool:
    """True if this source was fetched recently enough to skip it this run."""
    if key not in REFRESH_S or not data.get(key):
        return False
    if key == "gale_chance" and "times" not in data[key]:
        return False   # old daily format
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(data.get("updated", {})[key])
        return age.total_seconds() < REFRESH_S[key]
    except Exception:
        return False


def check_locs(js, pts) -> list:
    """Multi-location responses must match the request one-to-one, in order."""
    js = js if isinstance(js, list) else [js]
    if len(js) != len(pts):
        raise RuntimeError(f"asked for {len(pts)} locations, got {len(js)}")
    for (la, lo), loc in zip(pts, js):
        if abs(loc.get("latitude", 99) - la) > 0.3 or abs(loc.get("longitude", 999) - lo) > 0.3:
            raise RuntimeError(f"location mismatch at {la},{lo}: got {loc.get('latitude')},{loc.get('longitude')}")
    return js


def gale_chance(start: str) -> dict:
    """Per atoll and 3-hour block: share of ensemble members with sustained wind >= 62 km/h at any sample point."""
    pts = [(isle, lat, lon) for isle, lat, lon in ATOLLS] + [(isle, la, lo) for isle, ex in ATOLL_SAMPLES.items() for la, lo in ex]
    last = None
    for model in ENS_MODELS:
        p = {"latitude": ",".join(str(x[1]) for x in pts), "longitude": ",".join(str(x[2]) for x in pts),
             "hourly": "wind_speed_10m", "models": model, "timezone": "Indian/Maldives", "wind_speed_unit": "kmh",
             "start_date": start, "end_date": end_date(start)}
        try:
            js = check_locs(get(ENSEMBLE, params=p).json(), [(x[1], x[2]) for x in pts])
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 429:
                raise   # over quota: trying another model only adds load
            last = e
            continue
        except Exception as e:
            last = e
            continue
        # per atoll, per member: worst hourly wind across that atoll's points
        worst, times = {}, None
        for (isle, _, _), loc in zip(pts, js):
            h = loc.get("hourly", {})
            keys = sorted(k for k in h if k.startswith("wind_speed_10m"))
            if not keys: continue
            times = times or h["time"]
            w = worst.setdefault(isle, {})
            for k in keys:
                cur = w.setdefault(k, [None] * len(h["time"]))
                for i, v in enumerate(h[k]):
                    if v is not None and (cur[i] is None or v > cur[i]): cur[i] = v
        n_members = max((len(w) for w in worst.values()), default=0)
        if not worst or n_members < 10:
            last = RuntimeError(f"{model}: {n_members} members")
            continue
        blocks = list(range(0, len(times), GALE_BLOCK_H))
        now_local = (datetime.now(timezone.utc) + timedelta(hours=5)).strftime("%Y-%m-%dT%H:00")
        h0 = next((i for i, t in enumerate(times) if t >= now_local), 0)   # "from now" ignores hours already past
        chance, anytime = {}, {}
        for isle, w in worst.items():
            row = []
            for b in blocks:
                hit = tot = 0
                for vals in w.values():
                    seg = [v for v in vals[b:b + GALE_BLOCK_H] if v is not None]
                    if not seg: continue
                    tot += 1
                    hit += max(seg) >= GALE_KMH
                row.append(round(100 * hit / tot) if tot else None)
            chance[isle] = row
            ok = [vals[h0:] for vals in w.values() if any(v is not None for v in vals[h0:])]
            anytime[isle] = round(100 * sum(max(v for v in vals if v is not None) >= GALE_KMH for vals in ok) / len(ok)) if ok else None
        return {"model": model, "members": n_members, "threshold_kmh": GALE_KMH, "block_h": GALE_BLOCK_H,
                "times": [times[b] for b in blocks], "chance": chance, "any": anytime, "any_from": times[h0],
                "updated": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    raise RuntimeError(f"no ensemble model answered: {last!r}")


def waves(start: str) -> dict:
    p = {"latitude": ",".join(str(a[1]) for a in ATOLLS), "longitude": ",".join(str(a[2]) for a in ATOLLS),
         "daily": "wave_height_max", "timezone": "Indian/Maldives", "start_date": start, "end_date": end_date(start)}
    js = check_locs(get(MARINE, params=p).json(), [(a[1], a[2]) for a in ATOLLS])
    out = {isle: loc["daily"]["wave_height_max"] for (isle, _, _), loc in zip(ATOLLS, js)}
    return {"dates": js[0]["daily"]["time"], "max_m": out, "source": "Open-Meteo marine model"}


def iso_utc(v) -> str | None:
    if not v:
        return None
    s = str(v).strip().replace(" ", "T")
    if not s.endswith("Z") and "+" not in s[10:]:
        s += "Z"
    return s


# ---------- METAR ----------
def metar() -> list[dict]:
    js = get(METAR_URL, params={"ids": ",".join(STATIONS), "format": "json"}).json()
    out = []
    for m in js:
        kt = lambda x: round(x * 1.852) if isinstance(x, (int, float)) else None
        out.append({"icao": m.get("icaoId"), "time": iso_utc(m.get("reportTime")), "wspd_kmh": kt(m.get("wspd")),
                    "gust_kmh": kt(m.get("wgst")), "wdir": m.get("wdir"),
                    "pres_hpa": m.get("altim") and round(m["altim"]), "raw": m.get("rawOb")})
    return out


def main() -> int:
    data = json.loads(OUT.read_text()) if OUT.exists() else {}
    errors = {}
    today = datetime.now(MVT).date().isoformat()

    try:
        prev = data.get("system", {})
        iso = lambda v: datetime.fromisoformat(v).astimezone(IST) if v else None
        try:
            since, expect = iso(prev.get("issued")), iso(prev.get("next"))
        except ValueError:
            since = expect = None
        url = latest_bulletin_url(int(prev.get("bulletin") or 0), since, expect)
        pdf = fetch_pdf(url)
        text = pdf_text(pdf)
        b = parse_bulletin(text)
        table = [dict(r) for r in b["track"]]   # this bulletin's table only, before past centres are added
        b["system"]["pdf"] = url
        # keep IMD's PDF next to the site snapshots, once per bulletin, so a failed map read can be checked later
        try:
            sid, no = b["system"].get("id"), b["system"].get("bulletin")
            if sid and no:
                keep = ROOT / "data" / "archive" / sid.replace("/", "-") / f"{int(no):03d}" / "bulletin.pdf"
                if not keep.exists():
                    keep.parent.mkdir(parents=True, exist_ok=True)
                    keep.write_bytes(pdf)
        except Exception as e:
            print("bulletin pdf not archived:", repr(e))
        prev = data.get("system", {})
        cr = b["system"].get("crossing")
        if cr:
            cr["bulletin"] = b["system"]["bulletin"]
        elif not b["system"].get("crossing_text") and prev.get("id") == b["system"]["id"] and (prev.get("crossing") or {}).get("past"):
            # IMD drops the crossing sentence once the storm has crossed; keep the last reported crossing, as Hussain asked
            b["system"]["crossing"] = dict(prev["crossing"], bulletin=prev["crossing"].get("bulletin") or prev.get("bulletin"))
        if not b["system"]["name"] and prev.get("id") == b["system"]["id"]:
            b["system"]["name"] = prev.get("name")
        b["track"] = merge_history(b["track"], b["system"]["id"])
        if any(b["maldives_text"].values()):
            data.pop("warnings", None)  # the live bulletin text replaces the built-in table
        else:
            b.pop("maldives_text")
            errors["imd_maldives_text"] = "Maldives section not found in bulletin text"
        try:
            days = maldives_wind_days(b.get("maldives_text", {}).get("wind", ""), b["system"]["issued"])
        except Exception as e:
            days = None
            print("maldives_wind_days failed:", repr(e))
        if days:
            b["maldives_wind_days"] = days
        else:
            data.pop("maldives_wind_days", None)
            errors["maldives_wind_days"] = "no dated wind statement found in the Maldives wind text"
        # IMD band picture: read only when the bulletin changes
        no = b["system"]["bulletin"]
        old = data.get("imd_bands") or {}
        old_err = (data.get("errors") or {}).get("imd_bands", "")
        if old.get("bulletin") == no and no and "islands" in old:
            pass                                   # already read for this bulletin
        elif old_err.startswith(f"bulletin {no}:") and no and not old:
            errors["imd_bands"] = old_err          # already failed for this bulletin; do not retry every run
        else:
            if old.get("bands") and old.get("bulletin") != no:
                data["imd_bands_prev"] = {**old, "system": (data.get("system") or {}).get("id")}   # last readable picture, map only
            data.pop("imd_bands", None)
            bands = imd_bands(pdf, text, b["system"], table, errors)
            if bands:
                b["imd_bands"] = bands
        data.update(b)
    except Exception as e:  # keep last good bulletin
        errors["imd"] = repr(e)
    # hand-entered IMD update (e.g. from IMD's tweet) used only until a PDF with that number or later is read
    MANUAL = OUT.parent / "manual.json"
    try:
        man = json.loads(MANUAL.read_text()) if MANUAL.exists() else None
    except ValueError:
        man = None
    if man and int(man.get("bulletin") or 0) > int((data.get("system") or {}).get("bulletin") or 0):
        data["manual"] = man
    else:
        data.pop("manual", None)
    cur_no = (data.get("system") or {}).get("bulletin")
    if (data.get("imd_bands") or {}).get("bulletin") != cur_no:
        # the last band picture that could be read is kept apart, for the map only, labelled with its own bulletin
        if (data.get("imd_bands") or {}).get("bands"):
            data["imd_bands_prev"] = {**data["imd_bands"], "system": (data.get("system") or {}).get("id")}
        data.pop("imd_bands", None)                # never show a band picture from another bulletin as current
    else:
        data.pop("imd_bands_prev", None)

    def from_show(fn):
        # earlier days from SHOW_FROM; if the model service refuses past dates, fall back to today
        def run():
            if SHOW_FROM < today:
                try:
                    return fn(SHOW_FROM)
                except Exception as e:
                    print(f"{fn.__name__} from {SHOW_FROM} failed, using today:", repr(e))
            return fn(today)
        return run
    for key, fn in (("atoll_daily", from_show(atoll_daily)), ("wind_grid", lambda: wind_grid(today)), ("metar", metar), ("tide", lambda: tide(today)),
                     ("gale_chance", from_show(gale_chance)), ("waves", from_show(waves))):
        if fresh(data, key):
            continue
        try:
            data[key] = fn()
            data.setdefault("updated", {})[key] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        except Exception as e:
            errors[key] = repr(e)

    data.pop("imd_map", None)  # retired: IMD's picture is no longer shown
    data.pop("notices", None)  # official notices live in data/notices.json, edited by hand
    data["fetched_at"] = datetime.now(timezone.utc).isoformat(timespec="minutes")
    data["errors"] = errors
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    print("errors:", errors or "none")
    return 0 if "track" in data else 1


if __name__ == "__main__":
    sys.exit(main())
