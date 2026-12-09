"""Hourly fetch for the Maldives cyclone tracker.

Writes data/data.json for index.html. Every source is optional: if one fails,
the previous value in data.json is kept and the error is recorded.

Sources
- IMD cyclone page -> latest National Bulletin PDF -> track table, issue time,
  Maldives wind/sea text
- Open-Meteo -> daily max wind and gusts per atoll, hourly wind grid for the map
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
    ("Mahibadhoo", 3.78, 72.97), ("Felidhoo", 3.47, 73.55), ("Nilandhoo", 3.06, 72.89),
    ("Muli", 2.92, 73.58), ("Kudahuvadhoo", 2.67, 72.89), ("Veymandoo", 2.19, 73.10),
    ("Fonadhoo", 1.83, 73.50), ("Viligili", 0.76, 73.44), ("Thinadhoo", 0.53, 73.00),
    ("Fuvahmulah", -0.30, 73.42), ("Hithadhoo", -0.61, 73.09),
]
# Wind grid over the map area, 1 degree, every 3 hours
GRID = {"lat0": -2.0, "lon0": 71.0, "d": 1.0, "nx": 14, "ny": 11}
FORECAST_DAYS = 6  # model data runs this many days past today
MARINE = "https://marine-api.open-meteo.com/v1/marine"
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
TIMES = ["2330", "2030", "1730", "1430", "1130", "0830", "0530", "0230"]


def guess_bulletin_url(last_no: int) -> str | None:
    """IMD file names follow two patterns; try the next few numbers over today and yesterday."""
    now = datetime.now(IST)
    days = [now - timedelta(days=k) for k in (0, 1)]
    fails = 0
    for no in range(last_no + 4, last_no, -1):
        for d in days:
            ds = d.strftime("%d%b%Y")
            for hhmm in TIMES:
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


def latest_bulletin_url(last_no: int = 0) -> str:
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
    guess = guess_bulletin_url(max(last_no, best_key[1] if best_key else 0))
    if guess and (not best or int(re.search(r"No[ _.%20]*(\d+)", requests.utils.unquote(guess)).group(1)) > best_key[1]):
        return guess
    if not best:
        raise RuntimeError("no National Bulletin PDF found on the IMD page or by file name")
    return best


def pdf_text(url: str) -> str:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(get(url).content)) as pdf:
        return "\n".join((p.extract_text() or "") for p in pdf.pages)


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
             "Comorin", "Southeast Arabian", "Next Message", "Next bulletin"]
    wind_part = text.split("Sea condition")[0] if "Sea condition" in text else text
    sea_part = text.split("Sea condition", 1)[1] if "Sea condition" in text else ""
    # drop a following section's numbering and heading that pdf text runs into, e.g. "(iv) Fisherman warning: •"
    tidy = lambda x: re.sub(r"\s*\((?:i{1,3}|iv|vi{0,3}|ix|x)\)(?:\s.*)?$", "", x).strip(" •")
    sea_stops = [x for x in stops if x != "Sea condition"]
    mtext = {
        "wind": tidy(section(wind_part, "along & off Maldives", stops)),
        "sea": tidy(section(sea_part, "along & off Maldives", sea_stops)),
        "fishermen": tidy("Fishermen " + section(text, "Fishermen", ["Next Message", "Next bulletin"], 500)) if "fishermen" in text.lower() else "",
    }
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
    return {"system": {"id": sysid, "name": nm.group(1) if nm else None, "bulletin": no, "issued": issued, "next": nxt},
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


# ---------- Open-Meteo ----------
def end_date(start: str) -> str:
    return (datetime.fromisoformat(start) + timedelta(days=FORECAST_DAYS)).date().isoformat()


def atoll_daily(start: str) -> dict:
    p = {"latitude": ",".join(str(a[1]) for a in ATOLLS), "longitude": ",".join(str(a[2]) for a in ATOLLS),
         "daily": "wind_speed_10m_max,wind_gusts_10m_max,precipitation_sum", "timezone": "Indian/Maldives",
         "start_date": start, "end_date": end_date(start), "wind_speed_unit": "kmh"}
    js = get(OPEN_METEO, params=p).json()
    js = js if isinstance(js, list) else [js]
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
    js = get(OPEN_METEO, params=p).json()
    js = js if isinstance(js, list) else [js]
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
        url = latest_bulletin_url(int(data.get("system", {}).get("bulletin") or 0))
        b = parse_bulletin(pdf_text(url))
        b["system"]["pdf"] = url
        prev = data.get("system", {})
        if not b["system"]["name"] and prev.get("id") == b["system"]["id"]:
            b["system"]["name"] = prev.get("name")
        b["track"] = merge_history(b["track"], b["system"]["id"])
        if any(b["maldives_text"].values()):
            data.pop("warnings", None)  # the live bulletin text replaces the built-in table
        else:
            b.pop("maldives_text")
            errors["imd_maldives_text"] = "Maldives section not found in bulletin text"
        data.update(b)
    except Exception as e:  # keep last good bulletin
        errors["imd"] = repr(e)

    for key, fn in (("atoll_daily", lambda: atoll_daily(today)), ("wind_grid", lambda: wind_grid(today)), ("metar", metar), ("tide", lambda: tide(today))):
        try:
            data[key] = fn()
        except Exception as e:
            errors[key] = repr(e)

    data.pop("notices", None)  # official notices live in data/notices.json, edited by hand
    data["fetched_at"] = datetime.now(timezone.utc).isoformat(timespec="minutes")
    data["errors"] = errors
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    print("errors:", errors or "none")
    return 0 if "track" in data else 1


if __name__ == "__main__":
    sys.exit(main())
