"""Planned (upcoming) projects: the agencies' multi-year construction programs, not day-level work zones.

These lists say what is coming in the next one to ten years: route, location text, county, cost and a program
year or award date. They have no map coordinates and no exact start dates, so the page shows them as a list
labelled "planned, dates approximate".

Region config (all optional; a region without "planned" skips this step):
  "planned": [
    {"id": "idot-plan", "type": "idot-xlsx", "label": "IDOT", "state": "Illinois", "district": "8",
     "page": "https://idot.illinois.gov/programs-and-projects/multimodal-transportation/multi-year-program--highway-and-multimodal.html",
     "annualPage": "https://idot.illinois.gov/programs-and-projects/highway/annual-highway-improvement-program.html"},
    {"id": "modot-plan", "type": "modot-pdf", "label": "MoDOT", "state": "Missouri", "section": "SL"}
  ]
type "idot-xlsx": reads the multi-year and annual program Excel files linked from the pages (standard library only).
type "modot-pdf": reads a district section of MoDOT's STIP construction schedule; needs `pdftotext` (poppler-utils).
  "section" is the file code (SL = St. Louis District); "url" overrides discovery of the file name.

Each source is re-read at most once per `everyDays` (default 7), or when forced; a failed source keeps what was stored.
"""
import datetime as dt
import hashlib
import html
import io
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile

from .common import clean, http_get, now_iso, route_family, title_case, today

ENGINEERING = re.compile(r"\b(P\.?E\.?|PRELIMINARY ENGINEERING|ENGINEERING|SURVEYS?|LAND ACQUISITION|RIGHT.OF.WAY|"
                         r"PHASE I|PHASE II|STUDY|INSPECTION)\b", re.I)


# ------------------------------------------------------------------ minimal xlsx reader (no dependencies)
def read_xlsx(data):
    """First worksheet of an .xlsx as a list of rows (lists of str/number/None)."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    z = zipfile.ZipFile(io.BytesIO(data))
    strings = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns):
            strings.append("".join(t.text or "" for t in si.iter("{%s}t" % ns["m"])))
    sheet = sorted(n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))[0]
    rows = []
    for row in ET.fromstring(z.read(sheet)).iter("{%s}row" % ns["m"]):
        cells = {}
        for c in row.findall("m:c", ns):
            col = 0
            for ch in re.match(r"[A-Z]+", c.get("r")).group(0):
                col = col * 26 + ord(ch) - 64
            v = c.find("m:v", ns)
            t = c.get("t")
            if t == "s" and v is not None:
                val = strings[int(v.text)]
            elif t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter("{%s}t" % ns["m"]))
            elif v is None:
                val = None
            elif t in ("str", "b", "e"):
                val = v.text
            else:
                try:
                    f = float(v.text)
                    val = int(f) if f == int(f) else f
                except ValueError:
                    val = v.text
            cells[col - 1] = val
        rows.append([cells.get(i) for i in range(max(cells) + 1)] if cells else [])
    return rows


def _rows(rows):
    head = [clean(h) for h in rows[0]]
    return [dict(zip(head, r)) for r in rows[1:] if r]


# ------------------------------------------------------------------ IDOT
def _links(page_url, pattern):
    page = http_get(page_url, text=True)
    out = []
    for href in re.findall(r'href="([^"]+)"', page):
        href = html.unescape(href)
        if re.search(pattern, href, re.I):
            out.append(re.sub(r"^(?=/)", "https://" + re.match(r"https?://([^/]+)", page_url).group(1), href))
    return list(dict.fromkeys(out))


def idot_fetch(src, region):
    """Download the program workbooks for the district. Returns the district's rows only (small to cache)."""
    district = str(src.get("district", ""))
    rows = []
    for key, pat in (("page", r"\.xlsx$"), ("annualPage", r"annual-all-projects.*\.xlsx$")):
        page = src.get(key)
        if not page:
            continue
        cand = _links(page, pat if key == "annualPage" else r"myp-construction-projects.*\.xlsx$|myp.*\.xlsx$")
        if not cand:
            raise RuntimeError(f"no program workbook linked from {page}")
        for url in cand[:1]:
            for r in _rows(read_xlsx(http_get(url, binary=True))):
                d = clean(r.get("DistrictNumber", r.get("District")))
                if not district or d == district:
                    r["_file"] = url
                    r["_kind"] = "myp" if key == "page" else "annual"
                    rows.append(r)
    return {"rows": rows}


def _num(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _pretty_loc(s):
    s = title_case(s)
    return re.sub(r"\bMi\b", "mi", s)


def idot_build(raw, src, region):
    label, seen, out = src.get("label", "IDOT"), set(), []
    for r in raw["rows"]:
        year = _num(r.get("ProgrammedYear", r.get("Program Year")))
        county = clean(r.get("Counties")).upper().replace("STATE-WIDE", "").strip()
        route, loc = clean(r.get("Routes")), clean(r.get("Location"))
        work = clean(r.get("Improvements"))
        if not year or not route:
            continue
        key = (re.sub(r"\W+", "", route.upper()), re.sub(r"\W+", "", loc.upper()), county, year)
        if key in seen:  # the annual list repeats projects the multi-year list already has
            continue
        seen.add(key)
        eng = bool(ENGINEERING.search(work)) or "VARIOUS" in route.upper() and not loc
        cost = _num(r.get("CurrentAmount", r.get("Estimated Cost")))
        counties = [] if county in ("", "DISTRICT-WIDE") else [title_case(county)]
        out.append({
            "id": "pl-il-" + hashlib.sha1(repr(key).encode()).hexdigest()[:10],
            "source": label, "state": src.get("state", "Illinois"),
            "route": title_case(route) if not re.match(r"^\s*(I|US|ILL|IL)\b", route, re.I) else _route(route),
            "location": _pretty_loc(loc), "counties": counties, "districtWide": county == "DISTRICT-WIDE",
            "workType": title_case(work), "category": title_case(clean(r.get("TampCategoryName"))),
            "year": year, "yearLabel": f"FY{year}", "when": f"Programmed FY{year}", "sortKey": f"{year}-07",
            "cost": cost, "miles": r.get("MILES") or r.get("Miles") or None,
            "engineering": eng, "sourceUrl": src.get("page", ""), "sourceFile": r.get("_file", ""),
        })
    return out


def _route(s):
    s = clean(s).upper()
    s = re.sub(r"^ILL?\s*(\d+)", r"IL \1", s)
    s = re.sub(r"^I\s+(\d+)", r"I-\1", s)
    s = re.sub(r"^US\s*(\d+)", r"US \1", s)
    return re.sub(r",\s*CH\s+\d+", "", s)


# ------------------------------------------------------------------ MoDOT
RIGHT_COLS = ("Engineering:", "R/W:", "Construction:", "FFOS:", "Payback:")
LABELS = re.compile(r"^\s*(County:|Route:|Project No\.:|Length:|MPO:|Tip No\.)")


def pdf_text(data):
    exe = shutil.which("pdftotext")
    if not exe:
        raise RuntimeError("pdftotext (poppler-utils) is not installed")
    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(data)
        f.flush()
        return subprocess.run([exe, "-layout", f.name, "-"], capture_output=True, text=True, check=True).stdout


def modot_candidates(src):
    if src.get("url"):
        return [src["url"]]
    t = today()
    fy = t.year + (1 if t.month >= 7 else 0)  # the STIP for state fiscal years fy..fy+4 is published each June
    base = "https://www.modot.org/sites/default/files/documents/"
    sec = src.get("section", "SL")
    return [f"{base}{y}Sec04{sec}.pdf" for y in (fy, fy + 1, fy - 1)]


def modot_fetch(src, region):
    err = None
    for url in modot_candidates(src):
        try:
            data = http_get(url, binary=True)
        except RuntimeError as e:
            err = e
            continue
        if data[:4] == b"%PDF":
            return {"url": url, "text": pdf_text(data)}
    raise RuntimeError(f"MoDOT program PDF not found ({err})")


def _money(s):
    return int(s.replace(",", "")) * 1000 if s and re.fullmatch(r"[\d,]+", s) else None


def _field(block, pat):
    m = re.search(pat, block)
    return m.group(1).strip() if m else ""


def modot_blocks(text):
    """Split the schedule into one block per project: from after the previous project's MPO line to its own."""
    lines, blocks, cur = text.splitlines(), [], []
    for ln in lines:
        cur.append(ln)
        if re.match(r"^\s*MPO:", ln):
            blocks.append(cur)
            cur = []
    return [b for b in blocks if any("Project No.:" in x for x in b)]


def modot_parse(block):
    joined = "\n".join(block)
    pno = _field(joined, r"Project No\.:\s+([A-Z]{1,3}\d+[A-Z]?)")
    if not pno:
        return None
    county = _field(joined, r"County:\s+([A-Z][A-Z .'-]+?)(?:\s{2,}|$)")
    route = _field(joined, r"Route:\s+([A-Z0-9 ]+?)\s{2,}")
    length = _field(joined, r"Length:\s+([\d.]+)")
    award = _field(joined, r"Award Date\s*:\s*(\S+)")
    total = _money(_field(joined, r"Estimated Total:\s*([\d,]+)"))
    cons = re.search(r"Construction:\s+((?:[\d,]+\s+){1,5}[\d,]+)", joined)
    cons = [_money(x) or 0 for x in cons.group(1).split()] if cons else []
    desc = []
    for ln in block:
        cut = min([ln.find(c) for c in RIGHT_COLS if c in ln] or [len(ln)])
        left = ln[:cut].rstrip()
        m = re.match(r"^\s*County:\s+[A-Z][A-Z .'-]+?\s{2,}(.*)$", left)
        if m:
            left = m.group(1)
        elif LABELS.match(left) or not left.strip():
            continue
        left = re.sub(r"\s+Tip No\.?\s*:.*$", "", left).strip()
        if left and not re.match(r"^(Federal|Adv\.? ?CN|Anticipated|Let With|Prog\b|\d)", left):
            desc.append(left)
    return {"projectNo": pno, "county": county, "route": route, "miles": float(length) if length else None,
            "award": award, "total": total, "construction": cons, "description": clean(" ".join(desc))}


def award_when(award):
    """('Award June 2027', '2027-06', fiscal year) from MoDOT's 'M/YYYY' or 'YYYY'; FY runs July to June."""
    m = re.fullmatch(r"(\d{1,2})/(\d{4})", award or "")
    if m:
        mo, y = int(m.group(1)), int(m.group(2))
        return (f"Award {dt.date(y, mo, 1).strftime('%B %Y')}", f"{y}-{mo:02d}", y + (1 if mo >= 7 else 0))
    if re.fullmatch(r"\d{4}", award or ""):
        return f"Award {award}", f"{award}-07", int(award)
    return "Award date not set", "9999-12", None


def modot_build(raw, src, region):
    label, out = src.get("label", "MoDOT"), []
    for b in modot_blocks(raw["text"]):
        p = modot_parse(b)
        if not p:
            continue
        when, sk, fy = award_when(p["award"])
        if fy is None:  # no award date: first fiscal year with construction money (columns: prior, FY+0..FY+4)
            base = int(re.search(r"(\d{4})Sec", raw.get("url", "")).group(1)) if re.search(r"(\d{4})Sec", raw.get("url", "")) else None
            for i, v in enumerate(p["construction"][1:]):
                if v and base:
                    fy, when, sk = base + i, f"Construction FY{base + i}", f"{base + i}-07"
                    break
        route = re.sub(r"^IS\s*", "I-", p["route"]) if p["route"] else ""
        route = re.sub(r"^(US|MO)\s*(\d+)", r"\1 \2", route)
        if any(o["programNo"] == p["projectNo"] for o in out):  # one project listed under several counties or pages
            o = next(o for o in out if o["programNo"] == p["projectNo"])
            c = title_case(p["county"])
            if c and c not in o["counties"]:
                o["counties"].append(c)
            continue
        out.append({
            "id": "pl-mo-" + p["projectNo"].lower(), "source": label, "state": src.get("state", "Missouri"),
            "route": route or "Various", "location": p["description"][:300], "counties": [title_case(p["county"])] if p["county"] else [],
            "districtWide": False, "workType": "", "category": "", "year": fy, "yearLabel": f"FY{fy}" if fy else "",
            "when": when, "sortKey": sk, "cost": p["total"], "miles": p["miles"], "engineering": False,
            "programNo": p["projectNo"], "sourceUrl": raw.get("url", ""), "sourceFile": raw.get("url", ""),
        })
    return out


ADAPTERS = {"idot-xlsx": (idot_fetch, idot_build), "modot-pdf": (modot_fetch, modot_build)}


# ------------------------------------------------------------------ refresh
def link_current(items, projects):
    """Attach ids of current work on the same route in the same county, so a card can say 'work is underway here'."""
    for it in items:
        fam = route_family(it["route"])
        if not fam:
            continue
        near = [p["id"] for p in projects
                if p.get("status") != "ended" and route_family(p.get("route")) & fam
                and (not it["counties"] or set(it["counties"]) & set(p.get("counties") or []))]
        if near:
            it["currentIds"] = sorted(near)[:3]
    return items


def refresh_planned(cfg, stored, projects, force=False, offline=False, cache=None):
    """stored: the previous planned doc ({"items", "sources", "checked"}) or {}. Returns the new doc, or None if the
    region has no planned sources. A source that is fresh enough, or fails, keeps its stored items."""
    specs = cfg.get("planned") or []
    if not specs:
        return None
    prev_sources = (stored or {}).get("sources") or {}
    items, sources = [], {}
    for src in specs:
        sid, label = src["id"], src.get("label", src["id"])
        old = [i for i in (stored or {}).get("items", []) if i.get("sourceId") == sid]
        prev = prev_sources.get(sid) or {}
        age = None
        if prev.get("ok") and prev.get("fetched"):
            try:
                age = (today() - dt.date.fromisoformat(prev["fetched"][:10])).days
            except ValueError:
                pass
        if not force and age is not None and age < src.get("everyDays", 7) and old:
            items += old
            sources[sid] = dict(prev)
            continue
        try:
            fetch, build = ADAPTERS[src["type"]]
            raw = cache.get(sid) if offline and cache is not None else fetch(src, cfg)
            if raw is None:
                raise RuntimeError("no cached data")
            if cache is not None:
                cache[sid] = raw
            new = build(raw, src, cfg)
            new = [i for i in new if not i.get("engineering")]
            if not new:
                raise RuntimeError("the file parsed but listed no projects (layout changed?)")
            if len(old) >= 20 and len(new) < 0.5 * len(old):
                raise RuntimeError(f"parsed {len(new)} projects against {len(old)} stored; keeping the stored set")
            for i in new:
                i["sourceId"] = sid
            items += new
            sources[sid] = {"ok": True, "label": label, "projects": len(new), "fetched": now_iso(),
                            "file": new[0].get("sourceFile", "")}
        except Exception as e:  # noqa: BLE001
            items += old
            sources[sid] = {"ok": False, "label": label, "error": str(e)[:200], "fetched": prev.get("fetched"),
                            "projects": len(old)}
    first = {i["id"]: i.get("firstSeen") for i in (stored or {}).get("items", [])}
    now = now_iso()
    for i in items:
        i["firstSeen"] = first.get(i["id"]) or now
    link_current(items, projects)
    items.sort(key=lambda i: (i.get("sortKey") or "9999", i["source"], i["route"], i["id"]))
    doc = {"items": items, "sources": sources, "checked": now}
    return doc
