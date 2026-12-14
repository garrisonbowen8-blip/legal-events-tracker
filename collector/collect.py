# /// script
# requires-python = ">=3.11"
# dependencies = ["requests", "beautifulsoup4"]
# ///
"""Legal Events Tracker collector.

Reads public event listings from Bay Area lawyer organizations, keeps the next
90 days, and writes:
  data/events.json        everything currently listed
  data/state.json         what was seen before (to spot new and changed events)
  data/runs/<date>.json   what this run found: new, changed, no longer listed

Run:  uv run collector/collect.py
"""
import hashlib
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import warnings

import requests
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
PT = ZoneInfo("America/Los_Angeles")
NOW = datetime.now(PT)
TODAY = NOW.date()
HORIZON = TODAY + timedelta(days=90)
UA = {"User-Agent": "events-tracker/0.1"}
TIMEOUT = 60

# Sources that could not be read automatically. Shown on the page so nobody
# assumes they are covered.
NOT_COVERED = [
    ("sccba", "Santa Clara County Bar Association", "bar", "https://members.sccba.com/event-calendar",
     "Site blocks automated checks. Open it by hand."),
    ("aaba", "Asian American Bar Association (Bay Area)", "affinity", "https://www.aaba-bay.com/events",
     "Calendar only loads in a full browser. Not read yet."),
    ("balif", "BALIF", "affinity", "https://balif.org/events/",
     "Calendar only loads in a full browser. Not read yet."),
    ("fbandca", "Federal Bar Association, N.D. Cal. chapter", "bar", "https://fbandca.org/events/upcoming/",
     "No dated listing on the site. Open it by hand."),
    ("usflaw", "USF School of Law", "school", "https://www.usfca.edu/law/alumni/events",
     "No calendar feed; the page lists events by hand. Open it by hand."),
]


def clean(s):
    return re.sub(r"\s+", " ", html.unescape(s or "")).strip()


def strip_tags(s):
    return clean(re.sub(r"<[^>]+>", " ", s or ""))


def get(url, **kw):
    r = requests.get(url, headers=UA, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


WEB_WORDS = re.compile(r"\b(webinar|webcast|zoom|virtual|online|livestream|live stream|remote)\b", re.I)
INP_WORDS = re.compile(r"\b(in[-\s]*person|luncheon|reception|gala|dinner|mixer|happy hour|party|picnic|banquet)\b", re.I)
HYB_WORDS = re.compile(r"\bhybrid\b", re.I)


CITIES = ["San Francisco", "Oakland", "Berkeley", "San Jose", "Palo Alto", "Redwood City", "San Mateo",
          "Burlingame", "Walnut Creek", "Concord", "Martinez", "San Rafael", "Sausalito", "Mill Valley",
          "Emeryville", "Alameda", "Hayward", "Fremont", "Pleasanton", "Santa Clara", "Mountain View",
          "Menlo Park", "Stanford", "Sacramento", "Los Angeles", "San Diego", "Napa", "Santa Rosa",
          "South San Francisco", "Daly City", "Foster City", "San Carlos", "Half Moon Bay", "Lafayette"]


def find_city(text):
    hits = [c for c in CITIES if re.search(rf"\b{re.escape(c)}\b", text or "")]
    return max(hits, key=len) if hits else ""


def guess_format(text, explicit=None):
    """explicit wins. Otherwise use plain keywords; never guess past them."""
    if explicit:
        return explicit
    text = text or ""
    web, inp = bool(WEB_WORDS.search(text)), bool(INP_WORDS.search(text))
    if HYB_WORDS.search(text) or (web and inp):
        return "hybrid"
    if web:
        return "webinar"
    if inp:
        return "in_person"
    return "unknown"


def make(source, native_id, title, start, end=None, all_day=False, fmt="unknown",
         city="", venue="", price="", url="", category="", note=""):
    return {
        "id": re.sub(r"[^A-Za-z0-9_-]+", "-", f"{source}-{native_id}")[:90],
        "source": source,
        "title": clean(title),
        "start": start.strftime("%Y-%m-%dT%H:%M"),
        "end": end.strftime("%Y-%m-%dT%H:%M") if end else "",
        "all_day": bool(all_day),
        "format": fmt,
        "city": clean(city),
        "venue": clean(venue),
        "price": clean(price),
        "url": url,
        "category": clean(category),
        "note": clean(note),
    }


def in_window(dt):
    return TODAY <= dt.date() <= HORIZON


# ---------- The Events Calendar (WordPress) JSON ----------
def tribe(source, base, skip_title=None, skip_cats=(), home_city=""):
    """home_city: for a school, a room named with no city (e.g. "198 Auditorium") is on its own campus."""
    out, page = [], 1
    while page <= 8:
        r = get(f"{base}/wp-json/tribe/events/v1/events", params={
            "per_page": 50, "page": page,
            "start_date": TODAY.isoformat(), "end_date": HORIZON.isoformat() + " 23:59:59"})
        d = r.json()
        for e in d.get("events", []):
            title = clean(e.get("title"))
            cats = [clean(c.get("name")) for c in e.get("categories") or []]
            if skip_title and skip_title.search(title):
                continue
            if any(sc.lower() in c.lower() for sc in skip_cats for c in cats):
                continue
            start = datetime.strptime(e["start_date"], "%Y-%m-%d %H:%M:%S")
            end = datetime.strptime(e["end_date"], "%Y-%m-%d %H:%M:%S") if e.get("end_date") else None
            if not in_window(start):
                continue
            v = e.get("venue") if isinstance(e.get("venue"), dict) else {}
            vname, city = clean(v.get("venue")), clean(v.get("city"))
            text = f"{title} {vname}"
            if home_city and vname and not city and not e.get("is_virtual") and not WEB_WORDS.search(text):
                city = home_city
            explicit = None
            if e.get("is_virtual"):
                explicit = "hybrid" if city else "webinar"
            elif WEB_WORDS.search(text):
                explicit = "hybrid" if (city and INP_WORDS.search(text)) else "webinar"
            elif city:
                explicit = "in_person"
            out.append(make(source, e["id"], title, start, end, e.get("all_day"),
                            guess_format(text, explicit), city, vname, strip_tags(e.get("cost")),
                            e.get("url", ""), ", ".join(cats)))
        if page >= int(d.get("total_pages") or 1):
            break
        page += 1
        time.sleep(0.5)
    return out


# ---------- MemberCentral list view ----------
MC_DATE = re.compile(
    r"(\d{1,2}/\d{1,2}/\d{4})\s*(\d{1,2}:\d{2}\s*[AP]M)?"
    r"(?:\s*-\s*(?:\w{3}\s+)?(\d{1,2}/\d{1,2}/\d{4})?\s*(\d{1,2}:\d{2}\s*[AP]M)?)?", re.I)


def mc_dt(d, t):
    if t:
        return datetime.strptime(f"{d} {t.upper().replace(' ', '')}", "%m/%d/%Y %I:%M%p")
    return datetime.strptime(d, "%m/%d/%Y")


def membercentral(source, base):
    soup = BeautifulSoup(get(f"{base}/?pg=events&evAction=listAll").text, "html.parser")
    out = []
    for div in soup.select("div.catev[id^=ev]"):
        a = div.find("a", href=re.compile(r"gotoEvent\((\d+),\s*(\d)\)"))
        strong = div.find("strong", string=True) if not a else None
        m = re.search(r"gotoEvent\((\d+),\s*(\d)\)", str(div))
        if not m:
            continue
        eid, is_live_web = m.group(1), m.group(2) == "1"
        title_a = [x for x in div.find_all("a") if x.find("strong") and not x.find("span")]
        title = clean(title_a[0].get_text(" ")) if title_a else ""
        if not title:
            continue
        cat = clean(div.find("em").get_text(" ")) if div.find("em") else ""
        sub = clean(div.find("b").get_text(" ")) if div.find("b") else ""
        dm = None
        for d in div.find_all("div"):
            dm = MC_DATE.search(d.get_text(" "))
            if dm and "event-date" not in (d.get("class") or []):
                break
            dm = None
        if not dm:
            continue
        start = mc_dt(dm.group(1), dm.group(2))
        end = mc_dt(dm.group(3) or dm.group(1), dm.group(4)) if (dm.group(3) or dm.group(4)) else None
        if not in_window(start):
            continue
        if is_live_web:
            url = f"{base}/?pg=semwebCatalog&panel=showLive&seminarid={eid}"
            fmt = "webinar"
        else:
            url = f"{base}/?pg=events&evAction=showDetail&eid={eid}"
            fmt = guess_format(f"{title} {sub} {cat}")
        out.append(make(source, eid, title, start, end, not dm.group(2), fmt,
                        city=find_city(f"{sub} {title}"), url=url, category=cat, note=sub))
    return out


# ---------- Bar Association of San Francisco (iMIS table) ----------
BASF_BASE = "https://portal.sfbar.org"
BASF_LIST = BASF_BASE + "/SFBAR/Events/Event_List/Shared_Content/Events/Events_Home_Page.aspx"


def basf_rows(soup):
    rows = []
    for tr in soup.select("tr.rgRow, tr.rgAltRow"):
        td = tr.find_all("td")
        if len(td) < 5 or not td[2].find("a"):
            continue
        try:
            day = datetime.strptime(clean(td[0].get_text()), "%A, %B %d, %Y")
        except ValueError:
            continue
        times = re.findall(r"(\d{1,2}:\d{2}\s*[AP]M)", td[1].get_text(), re.I)
        to_dt = lambda t: datetime.strptime(f"{day:%Y-%m-%d} {t.upper().replace(' ', '')}", "%Y-%m-%d %I:%M%p")
        start = to_dt(times[0]) if times else day
        end = to_dt(times[1]) if len(times) > 1 else None
        a = td[2].find("a")
        title = clean(a.get_text())
        sections = clean(td[2].get_text(" ").replace(a.get_text(), "", 1))
        key = re.search(r"EventKey=([\w-]+)", a["href"])
        raw = clean(td[4].get_text()).lower()
        fmt = {"in-person": "in_person", "in person": "in_person", "webcast": "webinar",
               "webinar": "webinar", "hybrid": "hybrid", "virtual": "webinar"}.get(raw) \
            or guess_format(f"{title} {raw}")
        rows.append(make("basf", key.group(1) if key else title, title, start, end, not times, fmt,
                         city="", url=BASF_BASE + a["href"] if a["href"].startswith("/") else a["href"],
                         category=sections))
    return rows


def basf(state):
    s = requests.Session()
    s.headers.update(UA)
    r = s.get(BASF_LIST, timeout=TIMEOUT)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    seen, out, note = set(), [], ""
    for page in range(1, 9):
        rows = basf_rows(soup)
        fresh = [e for e in rows if e["id"] not in seen]
        if not fresh:
            break
        for e in fresh:
            seen.add(e["id"])
            out.append(e)
        if rows and datetime.fromisoformat(rows[-1]["start"]).date() > HORIZON:
            break
        # ask the site for the next page of the table
        nxt = None
        for a in soup.select(".rgNumPart a"):
            if clean(a.get_text()) == str(page + 1):
                m = re.search(r"__doPostBack\('([^']+)'", a.get("href", ""))
                nxt = m.group(1) if m else None
        if not nxt:
            break
        form = {i["name"]: i.get("value", "") for i in soup.select("input[type=hidden][name]")}
        form["__EVENTTARGET"], form["__EVENTARGUMENT"] = nxt, ""
        time.sleep(1)
        try:
            r = s.post(BASF_LIST, data=form, timeout=TIMEOUT)
            r.raise_for_status()
        except requests.RequestException as ex:
            note = f"Only the first {page} page(s) of the list could be read ({type(ex).__name__})."
            break
        soup = BeautifulSoup(r.text, "html.parser")
    out = [e for e in out if in_window(datetime.fromisoformat(e["start"]))]
    # location lives on each event's own page; look it up once and remember it
    cache = state.setdefault("basf_location", {})
    lookups = 0
    for e in out:
        if e["format"] == "webinar":
            continue
        if e["id"] not in cache and lookups < 60:
            lookups += 1
            time.sleep(0.6)
            try:
                txt = clean(BeautifulSoup(s.get(e["url"], timeout=TIMEOUT).text, "html.parser").get_text(" "))
                m = re.search(r"\bLocation\s+(.{3,160}?,\s*CA)\b", txt)
                cache[e["id"]] = m.group(1) if m else ""
            except requests.RequestException:
                continue
        loc = cache.get(e["id"], "")
        if loc:
            e["venue"] = re.sub(r",?\s*CA$", "", loc)
            e["city"] = find_city(loc)
    return out, note


# ---------- Marin County Bar ----------
def marin():
    base = "https://marinbar.org"
    soup = BeautifulSoup(get(base + "/events/calendar/").text, "html.parser")
    out = []
    for box in soup.select(".addeventatc"):
        f = lambda c: clean(box.select_one(f".{c}").get_text()) if box.select_one(f".{c}") else ""
        try:
            start = datetime.strptime(f("start"), "%m/%d/%Y %I:%M %p")
        except ValueError:
            continue
        try:
            end = datetime.strptime(f("end"), "%m/%d/%Y %I:%M %p")
        except ValueError:
            end = None
        if not in_window(start):
            continue
        row = box.find_parent(class_="table-cell")
        link = row.select_one(".event-title a") if row else None
        href = link["href"] if link else "/events/calendar/"
        eid = re.search(r"id=(\d+)", href)
        section = clean(row.select_one(".event-section").get_text()) if row and row.select_one(".event-section") else ""
        title, loc = f("title"), f("location")
        out.append(make("marin", eid.group(1) if eid else title, title, start, end,
                        fmt=guess_format(f"{title} {loc}", "in_person" if loc and not WEB_WORDS.search(title + loc) else None),
                        venue=loc, url=base + href if href.startswith("/") else href,
                        category=section, note=f("description") if f("description") != title else ""))
    return out


# ---------- Alameda County Bar ----------
MONTHS = {m: i for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}


def acba():
    soup = BeautifulSoup(get("https://www.acbanet.org/calendar/").text, "html.parser")
    out, seen = [], set()
    for item in soup.select(".jet-listing-grid__item[data-post-id]"):
        pid = item["data-post-id"]
        if pid in seen:
            continue
        for junk in item(["style", "script"]):
            junk.decompose()
        parts = [clean(x) for x in item.get_text("|").split("|") if clean(x)]
        if len(parts) < 4 or parts[0][:3] not in MONTHS or not parts[1].isdigit():
            continue
        mon, day = MONTHS[parts[0][:3]], int(parts[1])
        year = TODAY.year + (1 if mon < TODAY.month - 1 else 0)
        rest = parts[2:]
        if rest and rest[0][:3] in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"):
            rest = rest[1:]
        if not rest:
            continue
        title, tail = rest[0], " ".join(rest[1:])
        times = re.findall(r"(\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?)", tail, re.I)

        def to_dt(t):
            t = t.lower().replace(".", "").replace(" ", "")
            return datetime.strptime(f"{year}-{mon}-{day} {t}", "%Y-%m-%d %I:%M%p" if ":" in t else "%Y-%m-%d %I%p")
        try:
            start = to_dt(times[0]) if times else datetime(year, mon, day)
            end = to_dt(times[1]) if len(times) > 1 else None
        except ValueError:
            start, end = datetime(year, mon, day), None
        if not in_window(start):
            continue
        link = item.find("a", href=re.compile(r"^https?://"))
        seen.add(pid)
        out.append(make("acba", pid, title, start, end, not times, guess_format(f"{title} {tail}"),
                        city=find_city(tail), url=link["href"] if link else "https://www.acbanet.org/calendar/",
                        note=re.sub(r"Details and register", "", tail, flags=re.I)[:160]))
    return out


# ---------- Queen's Bench (RSS) ----------
def queensbench():
    from email.utils import parsedate_to_datetime
    soup = BeautifulSoup(get("https://www.queensbench.org/events/RSS").text, "html.parser")
    out = []
    for it in soup.find_all("item"):
        raw_title = clean(it.title.get_text())
        title = re.sub(r"\s*\(\d{1,2} \w{3} \d{4}\)\s*$", "", raw_title)
        try:
            start = parsedate_to_datetime(clean(it.pubdate.get_text())).astimezone(PT).replace(tzinfo=None)
        except (TypeError, ValueError, AttributeError):
            continue
        if not in_window(start):
            continue
        link = clean(it.find("guid").get_text()) if it.find("guid") else ""
        if not link.startswith("http"):
            m = re.search(r"<link\s*/?>\s*(https?://\S+)", str(it))
            link = m.group(1) if m else "https://www.queensbench.org/events"
        eid = re.search(r"(\d{5,})", link)
        desc = strip_tags(html.unescape(it.description.get_text())) if it.description else ""
        out.append(make("queensbench", eid.group(1) if eid else title, title, start,
                        fmt=guess_format(f"{title} {desc[:400]}"), url=link, note=desc[:160]))
    return out


# ---------- State Bar of California public meetings ----------
def calbar():
    d = get("https://calbar.primegov.com/api/v2/PublicPortal/ListUpcomingMeetings").json()
    out = []
    for m in d:
        start = datetime.fromisoformat(m["dateTime"][:19])
        if not in_window(start):
            continue
        title = re.sub(r"^\w+ \d{1,2}, \d{4},\s*", "", clean(m.get("title")))
        online = m.get("meetingOnline") or m.get("isZoomMeeting") or m.get("zoomMeetingLink")
        out.append(make("calbar", m["id"], title, start, fmt="webinar" if online else "unknown",
                        url="https://calbar.primegov.com/public/portal", category="Public meeting"))
    return out


# ---------- ABTL Northern California ----------
def abtl(source, chapter):
    base = f"https://abtl.org/{chapter}/events/"
    soup = BeautifulSoup(get(base).text, "html.parser")
    out = []
    for box in soup.select(".bne-events-list-wrapper"):
        d, t = box.select_one(".event-date"), box.select_one(".event-title")
        if not d or not t:
            continue
        try:
            start = datetime.strptime(clean(d.get_text()), "%A, %B %d, %Y")
        except ValueError:
            continue
        if not in_window(start):
            continue
        link = box.find("a", href=re.compile(r"^https://abtl\.org/"))
        title = clean(t.get_text())
        out.append(make(source, f"{start:%Y%m%d}-{title[:40]}", title, start, all_day=True,
                        fmt=guess_format(title), url=link["href"] if link else base))
    return out


# ---------- ABOTA (national list and San Francisco chapter) ----------
def abota():
    base = "https://www.abota.org/events/"
    soup = BeautifulSoup(get(base).text, "html.parser")
    out = []
    for c in soup.select(".abota-ms-event-card[data-date]"):
        try:
            start = datetime.strptime(c["data-date"], "%Y-%m-%d")
        except ValueError:
            continue
        if not in_window(start):
            continue
        when_el, loc_el = c.select_one(".abota-ms-meta-date"), c.select_one(".abota-ms-meta-location")
        span = clean(when_el.get_text()) if when_el else ""
        end = None
        if " - " in span:
            try:
                end = datetime.strptime(span.split(" - ")[1].strip(), "%B %d, %Y")
            except ValueError:
                pass
        loc = clean(loc_el.get_text()) if loc_el else ""
        link = c.select_one("a.abota-ms-event-title-link")
        out.append(make("abota", c["data-date"] + "-" + c.get("data-title", "")[:40], c.get("data-title", ""),
                        start, end, True, "in_person" if loc else "unknown", find_city(loc), loc,
                        url=link["href"] if link else base, category=c.get("data-category", "")))
    return out


def sfabota():
    base = "https://www.sfabota.org/events"
    soup = BeautifulSoup(get(base).text, "html.parser")
    out = []
    for li in soup.select('[data-hook="event-list-item"]'):
        f = lambda h: clean(li.select_one(f'[data-hook="{h}"]').get_text()) if li.select_one(f'[data-hook="{h}"]') else ""
        m = re.match(r"(\w{3} \d{1,2}, \d{4}), (\d{1,2}:\d{2} [AP]M)(?: . (\d{1,2}:\d{2} [AP]M))?", f("date"))
        if not m:
            continue
        start = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%b %d, %Y %I:%M %p")
        end = datetime.strptime(f"{m.group(1)} {m.group(3)}", "%b %d, %Y %I:%M %p") if m.group(3) else None
        if not in_window(start):
            continue
        title, loc = f("ev-list-item-title"), f("location")
        share = li.find("a", href=re.compile(r"sfabota\.org/event-details/[^&]+"))
        url = re.search(r"https://www\.sfabota\.org/event-details/[^&]+", share["href"]).group(0) if share else base
        out.append(make("sfabota", url.rsplit("/", 1)[-1] if share else title, title, start, end,
                        fmt=guess_format(f"{title} {loc}", "in_person" if loc and not WEB_WORDS.search(title + loc) else None),
                        city=find_city(loc), venue=re.sub(r",?\s*(CA\s*\d{5})?,?\s*USA$", "", loc), url=url))
    return out


# ---------- Defense counsel associations (ASCDC, ADC Northern California) ----------
ASCDC_WHEN = re.compile(r"\w+, (\w+ \d{1,2}, \d{4})\s+(\d{1,2}:\d{2} [AP]M)(?:\s*-\s*(\d{1,2}:\d{2} [AP]M))?")


def jevents(source, base, itemid, note):
    out, seen = [], set()
    for i, year in enumerate(sorted({TODAY.year, HORIZON.year})):
        if i:
            time.sleep(10)  # the site asks for 10 seconds between requests
        soup = BeautifulSoup(get(f"{base}/index.php", params={
            "option": "com_jevents", "Itemid": itemid, "task": "year.listevents", "year": year}).text, "html.parser")
        for row in soup.select(".event-list-item"):
            a, m = row.select_one("a.ev_link_row"), ASCDC_WHEN.search(clean(row.get_text(" ")))
            if not a or not m:
                continue
            start = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%B %d, %Y %I:%M %p")
            end = datetime.strptime(f"{m.group(1)} {m.group(3)}", "%B %d, %Y %I:%M %p") if m.group(3) else None
            evid = re.search(r"evid=(\d+)", a["href"])
            key = (evid.group(1) if evid else a["href"], start)
            if not in_window(start) or key in seen:
                continue
            seen.add(key)
            cat = clean(row.select_one("a.ev_link_cat").get_text()) if row.select_one("a.ev_link_cat") else ""
            title = clean(a.get_text())
            out.append(make(source, f"{key[0]}-{start:%Y%m%d}", title, start, end,
                            fmt=guess_format(title, "webinar" if "webinar" in cat.lower() else None),
                            url=base + a["href"] if a["href"].startswith("/") else a["href"], category=cat,
                            note=note))
    return out


# ---------- LiveWhale calendar iCal feed (Santa Clara Law) ----------
def unfold_ics(text):
    return re.sub(r"\r?\n[ \t]", "", text).splitlines()


def ics_time(prop, value):
    """DTSTART;TZID=America/Detroit:20270106T183000 -> Pacific datetime (naive), all_day flag."""
    if "VALUE=DATE" in prop and "T" not in value:
        return datetime.strptime(value[:8], "%Y%m%d"), True
    tz = re.search(r"TZID=([^;:]+)", prop)
    if value.endswith("Z"):
        dt = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC"))
    else:
        dt = datetime.strptime(value[:15], "%Y%m%dT%H%M%S").replace(tzinfo=ZoneInfo(tz.group(1)) if tz else PT)
    return dt.astimezone(PT).replace(tzinfo=None), False


def ics_text(v):
    return clean(v.replace("\\n", " ").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\"))


def livewhale(source, feed, skip_title=None):
    out = []
    for block in get(feed).text.split("BEGIN:VEVENT")[1:]:
        props = {}
        for line in unfold_ics(block.split("END:VEVENT")[0]):
            if ":" in line:
                k, v = line.split(":", 1)
                props.setdefault(k.split(";")[0].upper(), (k, v))
        if "DTSTART" not in props or "SUMMARY" not in props:
            continue
        title = ics_text(props["SUMMARY"][1])
        if skip_title and skip_title.search(title):
            continue
        start, all_day = ics_time(*props["DTSTART"])
        end = ics_time(*props["DTEND"])[0] if "DTEND" in props else None
        if all_day and end:
            end -= timedelta(days=1)  # iCal all-day ends the next morning
        if not in_window(start):
            continue
        loc = ics_text(props.get("LOCATION", ("", ""))[1])
        url = props.get("URL", ("", ""))[1].strip()
        uid = re.search(r"-(\d+)@", props.get("UID", ("", ""))[1])
        city = find_city(loc)
        explicit = "webinar" if WEB_WORDS.search(f"{title} {loc}") and not city else ("in_person" if loc else None)
        e = make(source, uid.group(1) if uid else f"{start:%Y%m%d}-{title[:40]}", title, start, end, all_day,
                 guess_format(f"{title} {loc}", explicit), city,
                 re.sub(r",?\s*(CA)?,?\s*\d{5}(-\d{4})?$", "", loc), url=url if url.startswith("https://") else "",
                 category=ics_text(props.get("CATEGORIES", ("", ""))[1]))
        if loc and not city and e["format"] != "webinar" and not re.search(r",\s*CA\b", loc):
            e["region_hint"] = "wide"  # a listed place outside California
        out.append(e)
    return out


STUDENT_NOISE = re.compile(
    r"exam|study break|no classes|holiday|reading period|classes (begin|end)|recess|office hours|"
    r"info(rmation)? session|deadline|applications? open|MPRE|"
    r"commencement|orientation|registration|1L|2L|3L|admitted students|for students|student org|"
    r"yoga|meditation|wellness|rosh|yom kippur|diwali|eid |ramadan|hanukkah|christmas|kwanzaa|"
    r"passover|easter|juneteenth|thanksgiving|new year|alumni", re.I)

SOURCES = [
    # key, name, group, listing url, reader
    ("basf", "Bar Association of San Francisco", "bar", BASF_LIST, None),
    ("smcba", "San Mateo County Bar Association", "bar", "https://www.smcba.org/?pg=events&evAction=listAll",
     lambda: membercentral("smcba", "https://www.smcba.org")),
    ("acba", "Alameda County Bar Association", "bar", "https://www.acbanet.org/calendar/", acba),
    ("cccba", "Contra Costa County Bar Association", "bar", "https://www.cccba.org/?pg=events&evAction=listAll",
     lambda: membercentral("cccba", "https://www.cccba.org")),
    ("marin", "Marin County Bar Association", "bar", "https://marinbar.org/events/calendar/", marin),
    ("sftla", "San Francisco Trial Lawyers Association", "trial", "https://www.sftla.org/?pg=events&evAction=listAll",
     lambda: membercentral("sftla", "https://www.sftla.org")),
    ("caoc", "Consumer Attorneys of California", "trial", "https://www.caoc.org/?pg=events&evAction=listAll",
     lambda: membercentral("caoc", "https://www.caoc.org")),
    ("acctla", "Alameda-Contra Costa Trial Lawyers Association", "trial", "https://acctla.org/events-mcle/",
     lambda: tribe("acctla", "https://acctla.org")),
    ("queensbench", "Queen's Bench Bar Association", "affinity", "https://www.queensbench.org/Events", queensbench),
    ("calbar", "State Bar of California", "statebar", "https://calbar.primegov.com/public/portal", calbar),
    ("berkeley", "Berkeley Law", "school", "https://www.law.berkeley.edu/events/",
     lambda: tribe("berkeley", "https://www.law.berkeley.edu", STUDENT_NOISE, home_city="Berkeley")),
    ("stanford", "Stanford Law School", "school", "https://law.stanford.edu/events/",
     lambda: tribe("stanford", "https://law.stanford.edu", STUDENT_NOISE,
                   ("Social", "Academic Calendar", "Deadlines", "Religious Observances",
                    "Student Organizations", "Faculty Workshops", "Alumni", "Classes"), "Stanford")),
    ("uclawsf", "UC Law San Francisco", "school", "https://www.uclawsf.edu/events/",
     lambda: tribe("uclawsf", "https://www.uclawsf.edu", STUDENT_NOISE, home_city="San Francisco")),
    ("scu", "Santa Clara Law", "school", "https://events.scu.edu/school-of-law",
     lambda: livewhale("scu", "https://events.scu.edu/live/ical/events/group/School%20of%20Law/", STUDENT_NOISE)),
    ("cla", "California Lawyers Association", "bar", "https://calawyers.org/events/",
     lambda: tribe("cla", "https://calawyers.org")),
    ("abtl", "ABTL Northern California (business trial lawyers)", "trial",
     "https://abtl.org/northerncalifornia/events/", lambda: abtl("abtl", "northerncalifornia")),
    ("abtlla", "ABTL Los Angeles", "trial", "https://abtl.org/losangeles/events/",
     lambda: abtl("abtlla", "losangeles")),
    ("abtloc", "ABTL Orange County", "trial", "https://abtl.org/orangecounty/events/",
     lambda: abtl("abtloc", "orangecounty")),
    ("abtlsd", "ABTL San Diego", "trial", "https://abtl.org/sandiego/events/",
     lambda: abtl("abtlsd", "sandiego")),
    ("abtlsjv", "ABTL San Joaquin Valley", "trial", "https://abtl.org/sanjoaquinvalley/events/",
     lambda: abtl("abtlsjv", "sanjoaquinvalley")),
    ("sfabota", "ABOTA San Francisco chapter", "trial", "https://www.sfabota.org/events", sfabota),
    ("abota", "ABOTA national (American Board of Trial Advocates)", "trial", "https://www.abota.org/events/", abota),
    ("ascdc", "Association of Southern California Defense Counsel", "trial", "https://www.ascdc.org/calendar",
     lambda: jevents("ascdc", "https://www.ascdc.org", 133, "Southern California group. Location on the event page.")),
    ("adcnc", "Association of Defense Counsel of Northern California and Nevada", "trial",
     "https://www.adcnc.org/calendar",
     lambda: jevents("adcnc", "https://www.adcnc.org", 132, "Location on the event page.")),
]

# Where each source's events usually are. Anything not listed is Bay Area.
# An event with a Bay Area city always counts as Bay Area.
REGION = {"abtlla": "socal", "abtloc": "socal", "abtlsd": "socal", "ascdc": "socal",
          "abtlsjv": "wide", "caoc": "wide", "cla": "wide", "abota": "wide", "calbar": "wide", "adcnc": "wide"}
NOT_BAY = {"Sacramento", "Los Angeles", "San Diego", "Fresno", "Washington", "New York", "Boston", "Chicago",
           "Seattle", "Portland", "Las Vegas", "Denver", "Austin", "Phoenix", "La Jolla", "Honolulu"}

WATCHED = ("title", "start", "end", "format", "city", "venue", "price")
LABEL = {"title": "Title", "start": "Start time", "end": "End time", "format": "Format",
         "city": "City", "venue": "Location", "price": "Price"}


def fingerprint(e):
    return hashlib.sha1("|".join(str(e[k]) for k in WATCHED).encode()).hexdigest()[:12]


def when(start):
    d = datetime.fromisoformat(start)
    t = d.strftime("%-I:%M %p").replace(":00", "")
    return d.strftime("%a %b %-d") + ("" if d.hour == 0 and d.minute == 0 else f", {t}")


def write_digest(run, current, sources_read):
    """Plain-text daily update. First line is the email subject. No file on days with nothing to report."""
    path = DATA / "digest.txt"
    n_new, n_chg, n_gone = len(run["new"]), len(run["changed"]), len(run["gone"])
    if run["first_run"] or not (n_new or n_chg or n_gone):
        path.unlink(missing_ok=True)
        return
    bits = [f"{n} {w}" for n, w in ((n_new, "new"), (n_chg, "changed"), (n_gone, "removed")) if n]
    lines = [f"Legal events: {', '.join(bits)} ({TODAY.strftime('%b %-d')})", "",
             ("Good morning " + os.environ.get("DIGEST_NAME", "")).strip() + ",", "",
             f"Today's check read {sources_read} Bay Area sources. {run['total']} events are on the list for the next 90 days.", ""]

    def row(e):
        place = e["city"] or ("online" if e["format"] == "webinar" else "location on the event page")
        return f"- {when(e['start'])}: {e['title']} ({e['host']}, {place})"

    fresh = [current[i] for i in run["new"] if i in current]
    live = [e for e in fresh if e["format"] in ("in_person", "hybrid")]
    rest = [e for e in fresh if e["format"] not in ("in_person", "hybrid")]
    for label, group in (("New, in person", live), ("New, online or format not listed", rest)):
        if group:
            lines += [f"{label} ({len(group)}):"] + [row(e) for e in group[:12]]
            if len(group) > 12:
                lines.append(f"- and {len(group) - 12} more on the tracker")
            lines.append("")
    chg = [current[i] for i in run["changed"] if i in current]
    if chg:
        lines += [f"Changed ({len(chg)}):"] + [f"- {e['title']} ({e['host']}). {e['change']}" for e in chg[:12]] + [""]
    if run["gone"]:
        lines += [f"No longer listed ({n_gone}):"] + [f"- {when(g['start'])}: {g['title']}" for g in run["gone"][:12]] + [""]
    if run["sources_failed"]:
        lines += ["Could not be read today: " + ", ".join(run["sources_failed"]), ""]
    lines.append("Open the tracker to like events or add them to your calendar:")
    path.write_text("\n".join(lines) + "\n")


def main():
    DATA.mkdir(exist_ok=True)
    (DATA / "runs").mkdir(exist_ok=True)
    state_path = DATA / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    known = state.setdefault("events", {})
    first_run = not known
    seen_sources = set(state.get("sources_seen") or {i.split("-")[0] for i in known})
    stamp = NOW.strftime("%Y-%m-%dT%H:%M")
    today = TODAY.isoformat()

    prev_path = DATA / "events.json"
    try:
        previous = json.loads(prev_path.read_text()) if prev_path.exists() else []
        previous = previous.get("events", []) if isinstance(previous, dict) else previous
    except ValueError:
        previous = []
    events, sources = [], []
    for key, name, group, url, reader in SOURCES:
        note = ""
        for attempt in range(3):  # a slow site gets two more tries
            try:
                if key == "basf":
                    found, note = basf(state)
                else:
                    found = reader()
                ok = True
                break
            except Exception as ex:  # one broken site must not stop the others
                found, ok, note = [], False, f"Could not be read this run ({type(ex).__name__}: {str(ex)[:120]})"
                if attempt < 2:
                    time.sleep(20)
        if not ok:
            # keep the last list we had for this source, so its events do not vanish from the page
            kept = [e for e in previous if e.get("source") == key and e["start"][:10] >= today]
            if kept:
                found = kept
                note = f"Could not be read this run. Showing its last good list ({len(kept)} events)."
        for e in found:
            e["host"], e["group"] = name, group
            hint = e.pop("region_hint", None)
            if e["city"] in NOT_BAY:  # a listed city outside the Bay Area wins over the source's usual area
                e["region"] = "socal" if e["city"] in ("Los Angeles", "San Diego", "La Jolla") else "wide"
            elif e["city"]:
                e["region"] = "bay"
            else:
                e["region"] = hint or REGION.get(key, "bay")
        events += found
        sources.append({"key": key, "name": name, "group": group, "url": url, "ok": ok,
                        "count": len(found), "note": note, "checked": stamp})
        print(f"{'ok ' if ok else 'ERR'} {key:12} {len(found):4}  {note}", file=sys.stderr)
        time.sleep(0.5)
    for key, name, group, url, why in NOT_COVERED:
        sources.append({"key": key, "name": name, "group": group, "url": url, "ok": False,
                        "count": 0, "note": why, "checked": "", "covered": False})

    ok_sources = {s["key"] for s in sources if s["ok"]}
    new, changed, gone = [], [], []
    current = {}
    by_key = {}
    for e in events:
        if e["id"] in current:
            continue
        key = (re.sub(r"[^a-z0-9]", "", e["title"].lower()), e["start"])
        first = by_key.get(key)
        if first and first["host"] != e["host"]:
            if e["host"] not in first["also"]:
                first["also"].append(e["host"])
            continue
        e["also"] = []
        by_key[key] = e
        current[e["id"]] = e
        fp, k = fingerprint(e), known.get(e["id"])
        if k is None:
            base = first_run or e["source"] not in seen_sources
            known[e["id"]] = k = {"first_seen": today, "baseline": base, "fp": fp,
                                  "snap": {f: e[f] for f in WATCHED}}
            if not base:
                new.append(e["id"])
        elif k["fp"] != fp:
            diffs = [LABEL[f] for f in WATCHED if k.get("snap", {}).get(f) != e[f]]
            k.update(fp=fp, snap={f: e[f] for f in WATCHED}, changed_on=today,
                     change="Changed: " + ", ".join(diffs).lower() if diffs else "Details changed")
            changed.append(e["id"])
        k["last_seen"] = today
        k.pop("gone_on", None)
        e["first_seen"], e["baseline"] = k["first_seen"], k.get("baseline", False)
        e["changed_on"], e["change"] = k.get("changed_on", ""), k.get("change", "")

    for eid, k in known.items():
        src = eid.split("-", 1)[0]
        still_ahead = k.get("snap", {}).get("start", "")[:10] >= today
        if eid not in current and src in ok_sources and still_ahead and not k.get("gone_on"):
            k["gone_on"] = today
            gone.append({"id": eid, "title": k["snap"].get("title", ""), "start": k["snap"].get("start", "")})

    ordered = sorted(current.values(), key=lambda e: (e["start"], e["title"]))
    out = {"generated": stamp, "generated_utc": datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "window_days": 90, "events": ordered, "sources": sources}
    (DATA / "events.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
    run = {"date": today, "generated": stamp, "first_run": first_run, "total": len(ordered),
           "new": new, "changed": changed, "gone": gone,
           "sources_failed": [s["name"] for s in sources if not s["ok"] and s.get("covered", True)]}
    # a second run on the same day adds to that day's result instead of wiping it
    run_path = DATA / "runs" / f"{today}.json"
    if run_path.exists():
        old = json.loads(run_path.read_text())
        run["first_run"] = run["first_run"] or old.get("first_run", False)
        run["new"] = list(dict.fromkeys(old.get("new", []) + new))
        run["changed"] = list(dict.fromkeys(old.get("changed", []) + changed))
        seen_gone = {g["id"] for g in gone}
        run["gone"] = [g for g in old.get("gone", []) if g["id"] not in seen_gone and g["id"] not in current] + gone
    run_path.write_text(json.dumps(run, indent=1, ensure_ascii=False))
    write_digest(run, current, sum(1 for s in sources if s["ok"]))
    state["sources_seen"] = sorted(seen_sources | ok_sources)
    state_path.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    # one file for the page: current events plus the last 90 daily check results
    runs = [json.loads(f.read_text()) for f in sorted((DATA / "runs").glob("*.json"))[-90:]]
    out["runs"] = runs
    (ROOT / "page" / "data.json").write_text(json.dumps(out, ensure_ascii=False))
    print(f"\n{len(ordered)} events in the next 90 days. new={len(new)} changed={len(changed)} "
          f"gone={len(gone)} first_run={first_run}", file=sys.stderr)


if __name__ == "__main__":
    main()
