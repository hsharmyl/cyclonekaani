"""Golden tests for the IMD wind band reader and the Maldives wind-by-day parser in scripts/fetch.py.

Run: python3 scripts/tests/test_imd_bands.py
Needs the sample bulletin PDFs (not in the repo). Paths can be set with BULLETIN13_PDF / BULLETIN14_PDF;
a missing PDF skips its tests.
"""
import io
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import fetch  # noqa: E402
import numpy as np  # noqa: E402
import pypdfium2 as pdfium  # noqa: E402
from PIL import Image  # noqa: E402

B13 = os.environ.get("BULLETIN13_PDF", "/mnt/user-data/uploads/12f1487f-47_fcad814fd951ee82a28c.pdf")
B14 = os.environ.get("BULLETIN14_PDF", "/mnt/user-data/uploads/37bce735-14._National_Bulletin_No_14-09Dec2026_0830IST.pdf")

GREEN, BLUE, GREY = 2, 1, 0
B13_ATOLLS = {   # reviewer's table for bulletin 13
    "Malé": {"capital": BLUE, "max": GREEN, "min": BLUE},
    **{k: {"capital": GREEN, "max": GREEN, "min": GREEN} for k in
       ("Mahibadhoo", "Felidhoo", "Nilandhoo", "Muli", "Kudahuvadhoo", "Veymandoo", "Fonadhoo")},
    **{k: {"capital": None, "max": None, "min": None} for k in
       ("Dhidhdhoo", "Kulhudhuffushi", "Funadhoo", "Manadhoo", "Ungoofaaru", "Fuvahmulah", "Hithadhoo")},
    "Eydhafushi": {"capital": GREY, "max": BLUE, "min": GREY},
    "Viligili": {"capital": GREY, "max": GREY, "min": GREY},
    "Thinadhoo": {"capital": GREY, "max": GREY, "min": None},
}
B13_DAYS = [
    {"date": "2026-12-09", "kmh": [60, 70], "gust": 80, "when": "evening"},
    {"date": "2026-12-10", "kmh": [90, 100], "gust": 110, "when": "evening"},
    {"date": "2026-12-11", "kmh": [110, 120], "gust": 130, "when": "until evening"},
    {"date": "2026-12-12", "kmh": [80, 90], "gust": 100, "when": "by evening"},
]


def load(path):
    pdf = open(path, "rb").read()
    text = fetch.pdf_text(pdf)
    return pdf, text, fetch.parse_bulletin(text)


def page_images(pdf, page):   # page is 1-based
    doc = pdfium.PdfDocument(pdf)
    objs = doc[page - 1].get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,))
    return [o.get_bitmap(render=False).to_pil().convert("RGB") for o in objs]


def band_picture(pdf, page, track):
    """The one picture on the page that passes the reader."""
    ok = []
    for im in page_images(pdf, page):
        try:
            ok.append((im, fetch.bands_from_image(im, track)))
        except fetch.BandsError:
            pass
    assert len(ok) == 1, len(ok)
    return ok[0]


def jpeg(im, q):
    bio = io.BytesIO()
    im.save(bio, "JPEG", quality=q)
    return Image.open(io.BytesIO(bio.getvalue())).convert("RGB")


def check_contract(res, b, page):
    assert res["bulletin"] == b["system"]["bulletin"]
    assert res["source"] == f"IMD quadrant wind graphic, national bulletin page {page}"
    ids = [x["id"] for x in res["bands"]]
    assert ids == sorted(ids) and len(ids) >= 2, ids
    for x in res["bands"]:
        assert x["kmh"] == fetch.BANDS[x["id"]][1] and x["kt"] == fetch.BANDS[x["id"]][2]
        assert len(x["rings"]) == 1 and 20 <= len(x["rings"][0]) <= 150, len(x["rings"][0])
        for la, lo in x["rings"][0]:
            assert -10 < la < 20 and 55 < lo < 95 and round(la, 2) == la and round(lo, 2) == lo
    assert set(res["atolls"]) == {a[0] for a in fetch.ATOLLS}
    rank = lambda v: -1 if v is None else v
    for name, v in res["atolls"].items():
        assert set(v) == {"capital", "max", "min"}
        assert rank(v["min"]) <= rank(v["capital"]) <= rank(v["max"]), (name, v)


def run_full(path, page, tag):
    pdf, text, b = load(path)
    err = {}
    with tempfile.TemporaryDirectory() as d:
        chk = Path(d) / "check.png"
        res = fetch.imd_bands(pdf, text, b["system"], b["track"], err, check=chk)
        assert res is not None, err
        assert chk.exists() and chk.stat().st_size > 50_000, "check image not written"
    check_contract(res, b, page)
    fit = band_picture(pdf, page, b["track"])[1][1]["fit"]
    print(f"{tag}: scale {fit['s_lon']:.2f}/{fit['s_lat']:.2f} px/deg, first dot {fit['anchor_km']} km from row 1, "
          f"lines v {[d for _, d in fit['lines_v']]} h {[d for _, d in fit['lines_h']]}")
    return pdf, b, res, fit


def test_b13():
    pdf, b, res, fit = run_full(B13, 6, "bulletin 13")
    assert abs(fit["s_lon"] - 66.4) <= 0.3 and abs(fit["s_lat"] - 66.4) <= 0.3, fit
    assert fit["anchor_km"] < 15
    assert res["based_on"] == "2026-12-09T00:00Z"
    assert [x["id"] for x in res["bands"]] == [0, 1, 2]
    for name, want in B13_ATOLLS.items():
        assert res["atolls"][name] == want, (name, res["atolls"][name], want)
    days = fetch.maldives_wind_days(b["maldives_text"]["wind"], b["system"]["issued"])
    assert days == B13_DAYS, days
    return res


def test_b13_negative():
    pdf, _, b = load(B13)
    for page in (5, 7):   # cone of uncertainty map, fishermen's day panels
        for im in page_images(pdf, page):
            try:
                fetch.bands_from_image(im, b["track"])
            except fetch.BandsError as e:
                print(f"bulletin 13 page {page} {im.size}: rejected ({e})")
                continue
            raise AssertionError(f"page {page} picture {im.size} was accepted")


def test_b13_perturbed(clean):
    """Resized to 0.7x and JPEG q40: the reader must either give the same atoll table or fail closed.
    Separately, the band masks alone (with the clean georeference carried over) must give the same table."""
    pdf, _, b = load(B13)
    im, (_, dbg) = band_picture(pdf, 6, b["track"])
    base_fit = dbg["fit"]
    box0 = fetch._map_crop(np.asarray(im))
    clean_masks = dbg["masks"]
    small = lambda x: x.resize((int(x.width * 0.7), int(x.height * 0.7)), Image.BILINEAR)
    for tag, p, sc in (("0.7x", small(im), 0.7), ("jpeg q40", jpeg(im, 40), 1.0), ("0.7x + jpeg q40", jpeg(small(im), 40), 0.7)):
        try:
            res = fetch.bands_from_image(p, b["track"])[0]
            assert res["atolls"] == clean["atolls"], f"{tag}: different atoll table from a perturbed picture"
            print(f"{tag}: full read passes, same atoll table")
        except fetch.BandsError as e:
            print(f"{tag}: full read fails closed ({e})")
        # masks only, georeference carried over from the clean picture
        a = np.asarray(p)
        box = fetch._map_crop(a)
        crop = a[box[1]:box[3], box[0]:box[2]]
        masks = fetch._band_masks(crop)
        fetch._check_masks(masks, *crop.shape[:2])
        f = dict(base_fit)
        f["s_lon"] *= sc; f["s_lat"] *= sc
        f["x0"] = (base_fit["x0"] + box0[0] + 0.5) * sc - 0.5 - box[0]
        f["y0"] = (base_fit["y0"] + box0[1] + 0.5) * sc - 0.5 - box[1]
        diffs = []
        for name, lat, lon in fetch.ATOLLS:
            for la, lo in [(lat, lon)] + list(fetch.ATOLL_SAMPLES.get(name, [])):
                x, y = fetch._ll2px(f, la, lo)
                hit = [k for k in masks if masks[k][0][int(round(y)), int(round(x))]]
                got = max(hit) if hit else None
                x0, y0 = fetch._ll2px(base_fit, la, lo)
                hit0 = [k for k in clean_masks if clean_masks[k][int(round(y0)), int(round(x0))]]
                want = max(hit0) if hit0 else None
                if got != want:
                    diffs.append((name, la, lo, want, got))
        print(f"{tag}: masks only, points that change band: {diffs or 'none'}")
        assert len(diffs) <= 2, diffs


def test_b14():
    pdf, b, res, fit = run_full(B14, 6, "bulletin 14")
    assert res["based_on"] == "2026-12-09T03:00Z"
    assert 38 < fit["s_lon"] < 41 and fit["anchor_km"] < 15
    a = res["atolls"]
    assert a["Malé"]["capital"] in (BLUE, GREEN)
    for k in ("Mahibadhoo", "Muli", "Veymandoo"):
        assert a[k]["capital"] == GREEN, (k, a[k])
    for k in ("Dhidhdhoo", "Kulhudhuffushi", "Fuvahmulah", "Hithadhoo"):
        assert a[k]["max"] is None, (k, a[k])
    for page in (5, 7):
        for im in page_images(pdf, page):
            try:
                fetch.bands_from_image(im, b["track"])
            except fetch.BandsError as e:
                print(f"bulletin 14 page {page} {im.size}: rejected ({e})")
                continue
            raise AssertionError(f"bulletin 14 page {page} picture was accepted")
    return res


def test_wind_days_extra():
    w = ("Gale wind speed reaching 75-85 gusting to 95 kmph is prevailing. It would increase further becoming 90-100 "
         "gusting to 110 kmph by 09th evening, 110-120 gusting to 130kmph by 10th morning. 50-60 gusting to 70 kmph "
         "by morning of 13th Dec. 40-50 gusting to 60 kmph would prevail till 11th December.")
    d = fetch.maldives_wind_days(w, "2026-12-09T10:00:00+05:30")
    assert d == [{"date": "2026-12-09", "kmh": [90, 100], "gust": 110, "when": "by evening"},
                 {"date": "2026-12-10", "kmh": [110, 120], "gust": 130, "when": "by morning"},
                 {"date": "2026-12-13", "kmh": [50, 60], "gust": 70, "when": "by morning"}], d
    assert fetch.maldives_wind_days("Squally weather 50-60 gusting to 70 kmph is prevailing.", "2026-12-09T10:00:00+05:30") is None


if __name__ == "__main__":
    test_wind_days_extra()
    if Path(B13).exists():
        r13 = test_b13()
        test_b13_negative()
        test_b13_perturbed(r13)
    else:
        print("SKIP bulletin 13: PDF not found")
    if Path(B14).exists():
        r14 = test_b14()
        if Path(B13).exists():
            ch = {k: (r13["atolls"][k], v) for k, v in r14["atolls"].items() if v != r13["atolls"][k]}
            print("atolls that differ, bulletin 13 -> 14:", ch or "none")
    else:
        print("SKIP bulletin 14: PDF not found")
    print("all tests passed")
