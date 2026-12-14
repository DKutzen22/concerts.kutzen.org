#!/usr/bin/env python3
"""Fetch artists from Spotify playlists, find upcoming JamBase concerts nearby,
optionally enrich missing ticket prices via SeatGeek, and render a static site
to dist/index.html, dist/concerts.json, dist/concerts.ics, and dist/rss.xml.
"""

from __future__ import annotations

import base64
import html
import json
import math
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = ROOT / "dist"
PUBLIC_DIR = ROOT / "public"

DEFAULT_PLAYLIST_ID = "3BwLmZMirOFUDspUjp6u8L"  # An Unexpected Journey
DEFAULT_STATE_ISO = "US-UT"
DEFAULT_LAT = 40.45  # Centered between Provo & Salt Lake City, UT
DEFAULT_LON = -111.88
DEFAULT_RADIUS_MILES = 110
DAYS_AHEAD = 365
MT_TZ = ZoneInfo("America/Denver")
SITE_URL = "https://concerts.kutzen.org"


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def norm_artist(name: str) -> str:
    s = name.lower().strip().replace("&", " and ")
    s = re.sub(r"[^a-z0-9\s]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 3958.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def http_json(url: str, headers: dict[str, str] | None = None, data: bytes | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {e.code} for {url}: {body[:300]}") from e
    raise RuntimeError(f"Failed to fetch {url}")


def get_spotify_token(client_id: str, client_secret: str) -> str:
    creds = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    payload = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode("utf-8")
    resp = http_json(
        "https://accounts.spotify.com/api/token",
        headers={
            "Authorization": f"Basic {creds}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data=payload,
    )
    return resp["access_token"]


def fetch_playlists_artists(
    playlist_ids: list[str],
    token: str,
) -> tuple[list[str], dict[str, dict], dict[str, str]]:
    """Fetch and merge artists across one or more Spotify playlists."""
    headers = {"Authorization": f"Bearer {token}"}
    playlist_names: list[str] = []
    artists: dict[str, dict] = {}
    id_to_key: dict[str, str] = {}

    for pid in playlist_ids:
        pl = http_json(f"https://api.spotify.com/v1/playlists/{pid}", headers=headers)
        pl_name = pl.get("name") or pid
        playlist_names.append(pl_name)

        tracks_obj = pl.get("tracks") or pl.get("items") or {}
        items = list(tracks_obj.get("items") or [])
        next_url = tracks_obj.get("next")
        while next_url:
            page = http_json(next_url, headers=headers)
            items.extend(page.get("items") or [])
            next_url = page.get("next")

        for item in items:
            track = item.get("track") or item.get("item")
            if not track:
                continue
            seen_in_track: set[str] = set()
            for art in track.get("artists") or []:
                raw_name = (art.get("name") or "").strip()
                aid = (art.get("id") or "").strip()
                key = norm_artist(raw_name)
                if not key or key in seen_in_track:
                    continue
                seen_in_track.add(key)
                if key not in artists:
                    artists[key] = {"name": raw_name, "track_count": 0, "playlists": []}
                artists[key]["track_count"] += 1
                if pl_name not in artists[key]["playlists"]:
                    artists[key]["playlists"].append(pl_name)
                if aid:
                    id_to_key[aid] = key

    return playlist_names, artists, id_to_key


def fetch_jambase_events(
    api_key: str,
    state_iso: str,
    start_dt: datetime,
    end_dt: datetime,
) -> list[dict]:
    """Query JamBase Data API v3 for upcoming events in the target state."""
    events_by_id: dict[str, dict] = {}
    page = 1
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }

    while True:
        params = urllib.parse.urlencode(
            {
                "geoStateIso": state_iso,
                "eventDateFrom": start_dt.strftime("%Y-%m-%d"),
                "eventDateTo": end_dt.strftime("%Y-%m-%d"),
                "perPage": "100",
                "page": str(page),
            }
        )
        url = f"https://api.data.jambase.com/v3/events?{params}"
        data = http_json(url, headers=headers)
        batch = data.get("events") or []
        for idx, ev in enumerate(batch):
            eid = str(ev.get("identifier") or ev.get("uri") or ev.get("url") or f"{page}-{idx}")
            events_by_id[eid] = ev

        pagination = data.get("pagination") or {}
        total_pages = int(pagination.get("totalPages") or 1)
        if page >= total_pages or not batch:
            break
        page += 1
        time.sleep(0.25)

    return list(events_by_id.values())


def format_price_value(value: float, currency: str) -> str:
    amount = f"{int(value)}" if value == int(value) else f"{value:.2f}"
    return f"${amount}" if currency == "USD" else f"{amount} {currency}"


def extract_ga_price(offers: list[dict]) -> str | None:
    """Extract general-admission / base ticket price from JamBase offers."""
    if not offers:
        return None

    def offer_rank(off: dict) -> tuple[int, int]:
        name = str(off.get("name") or off.get("description") or "").lower()
        cat = str(off.get("category") or "").lower()
        is_ga = 0 if ("general admission" in name or re.search(r"\bga\b", name)) else 1
        is_primary = 0 if cat == "ticketinglinkprimary" else 1
        return (is_ga, is_primary)

    for off in sorted(offers, key=offer_rank):
        specs = off.get("priceSpecification")
        if not specs:
            continue
        if isinstance(specs, dict):
            specs = [specs]
        for spec in specs:
            if not isinstance(spec, dict):
                continue
            currency = str(spec.get("priceCurrency") or "USD").upper()
            raw = spec.get("price")
            if raw is None:
                raw = spec.get("minPrice") if spec.get("minPrice") is not None else spec.get("lowPrice")
            if raw is None:
                continue
            try:
                val = float(raw)
            except (TypeError, ValueError):
                continue
            if val < 0:
                continue
            prefix = "From " if spec.get("price") is None else ""
            return f"{prefix}{format_price_value(val, currency)}"
    return None


def parse_event_status(raw_status: str | None) -> str:
    s = (raw_status or "").lower()
    if "cancel" in s:
        return "cancelled"
    if "postpone" in s:
        return "postponed"
    if "reschedul" in s:
        return "rescheduled"
    return "scheduled"


def extract_hhmm(raw_dt: str | None) -> str:
    s = (raw_dt or "").strip()
    return s[11:16] if len(s) >= 16 and s[10] == "T" else ""


def match_events(
    events: list[dict],
    artists_map: dict[str, dict],
    id_to_key: dict[str, str],
    center_lat: float,
    center_lon: float,
    radius_miles: int,
) -> list[dict]:
    matches: list[dict] = []

    for ev in events:
        status = parse_event_status(ev.get("eventStatus"))
        if status == "cancelled":
            continue

        location = ev.get("location") or {}
        addr = location.get("address") or {}
        geo = addr.get("geo") or location.get("geo") or {}
        ev_lat, ev_lon = geo.get("latitude"), geo.get("longitude")
        distance_miles: float | None = None
        if ev_lat is not None and ev_lon is not None:
            try:
                dist = haversine_miles(center_lat, center_lon, float(ev_lat), float(ev_lon))
                if dist > radius_miles:
                    continue
                distance_miles = round(dist, 1)
            except (TypeError, ValueError):
                pass

        performers = ev.get("performer") or []
        if isinstance(performers, dict):
            performers = [performers]

        matched_artists: list[dict] = []
        seen_keys: set[str] = set()
        all_performer_names: list[str] = []

        for perf in performers:
            pname = (perf.get("name") or "").strip()
            if pname and pname not in all_performer_names:
                all_performer_names.append(pname)

            matched_key: str | None = None
            for sa in perf.get("sameAs") or []:
                ident = str(sa.get("identifier") or "")
                if ident.startswith("spotify:"):
                    sp_id = ident.split(":", 1)[1].strip()
                    if sp_id in id_to_key:
                        matched_key = id_to_key[sp_id]
                        break

            if not matched_key and pname:
                k = norm_artist(pname)
                if k in artists_map:
                    matched_key = k

            if matched_key and matched_key not in seen_keys:
                seen_keys.add(matched_key)
                matched_artists.append(artists_map[matched_key])

        if not matched_artists:
            ev_key = norm_artist(ev.get("name") or "")
            if ev_key in artists_map:
                matched_artists.append(artists_map[ev_key])

        if not matched_artists:
            continue

        start_raw = (ev.get("startDate") or "").strip()
        local_date = start_raw[:10] if len(start_raw) >= 10 else ""
        local_time = extract_hhmm(start_raw)
        door_time = extract_hhmm(ev.get("doorTime"))

        venue_name = location.get("name") or "TBA"
        city = addr.get("addressLocality") or ""
        state = addr.get("addressRegion") or ""
        if isinstance(state, dict):
            state = state.get("alternateName") or state.get("name") or ""
        loc_str = ", ".join(p for p in (city, state) if p)

        offers = ev.get("offers") or []
        if isinstance(offers, dict):
            offers = [offers]
        ticket_url = ""
        for off in offers:
            if off.get("url"):
                ticket_url = off["url"]
                break
        if not ticket_url:
            ticket_url = ev.get("uri") or ev.get("url") or ""

        if ticket_url:
            parsed = urllib.parse.urlparse(ticket_url.strip())
            ticket_url = ticket_url.strip() if parsed.scheme in ("http", "https") and parsed.netloc else ""

        ga_price = extract_ga_price(offers)
        max_tracks = max(a["track_count"] for a in matched_artists)
        matched_names = [a["name"] for a in sorted(matched_artists, key=lambda x: -x["track_count"])]
        matched_norm = {norm_artist(n) for n in matched_names}
        other_performers = [p for p in all_performer_names if norm_artist(p) not in matched_norm]
        matched_playlists = sorted({pl for a in matched_artists for pl in a["playlists"]})

        matches.append(
            {
                "id": str(ev.get("identifier") or ev.get("uri") or ""),
                "event_name": ev.get("name") or "",
                "matched_artists": matched_names,
                "other_performers": other_performers,
                "playlists": matched_playlists,
                "max_track_count": max_tracks,
                "local_date": local_date,
                "local_time": local_time,
                "door_time": door_time,
                "status": status,
                "sort_key": start_raw or f"{local_date}T23:59:59",
                "venue": venue_name,
                "location": loc_str,
                "distance_miles": distance_miles,
                "url": ticket_url,
                "ga_price": ga_price,
                "price_source": "JamBase" if ga_price else None,
                "date_modified": (ev.get("dateModified") or "").strip(),
            }
        )

    matches.sort(key=lambda m: (m["sort_key"], -m["max_track_count"], m["event_name"]))
    return matches


def enrich_with_seatgeek(
    matches: list[dict],
    client_id: str,
    center_lat: float,
    center_lon: float,
    radius_miles: int,
) -> int:
    """Fill missing GA prices using SeatGeek's public /2/events API."""
    enriched = 0
    for m in matches:
        if m.get("ga_price") or not m.get("local_date") or not m.get("matched_artists"):
            continue
        artist = m["matched_artists"][0]
        params = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "q": artist,
                "lat": f"{center_lat:.4f}",
                "lon": f"{center_lon:.4f}",
                "range": f"{radius_miles}mi",
                "datetime_local.gte": f"{m['local_date']}T00:00:00",
                "datetime_local.lte": f"{m['local_date']}T23:59:59",
                "per_page": "5",
            }
        )
        try:
            data = http_json(f"https://api.seatgeek.com/2/events?{params}")
        except Exception:
            continue

        for sg_ev in data.get("events") or []:
            stats = sg_ev.get("stats") or {}
            lowest = stats.get("lowest_price")
            if lowest is not None:
                try:
                    val = float(lowest)
                    if val > 0:
                        m["ga_price"] = f"From {format_price_value(val, 'USD')}"
                        m["price_source"] = "SeatGeek"
                        if not m.get("url") and sg_ev.get("url"):
                            m["url"] = sg_ev["url"]
                        enriched += 1
                        break
                except (TypeError, ValueError):
                    pass
        time.sleep(0.15)
    return enriched


def format_time_12h(hhmm: str) -> str:
    if not hhmm:
        return ""
    try:
        return datetime.strptime(hhmm, "%H:%M").strftime("%-I:%M %p")
    except ValueError:
        return hhmm


def format_display_date(local_date: str, local_time: str, door_time: str = "") -> str:
    if not local_date:
        return "TBA"
    try:
        date_part = datetime.strptime(local_date, "%Y-%m-%d").strftime("%a, %b %-d, %Y")
    except ValueError:
        date_part = local_date
    parts = [date_part]
    if local_time:
        parts.append(format_time_12h(local_time))
    if door_time and door_time != local_time:
        parts.append(f"Doors {format_time_12h(door_time)}")
    return " · ".join(parts)


def ics_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )


def render_ics(matches: list[dict], now_utc: datetime) -> str:
    """Build an iCalendar (.ics) feed for all dated upcoming concerts."""
    dtstamp = now_utc.strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//concerts.kutzen.org//Concerts//EN",
        "CALSCALE:GREGORIAN",
        "X-WR-CALNAME:Concerts (kutzen.org)",
        "X-WR-TIMEZONE:America/Denver",
    ]
    for m in matches:
        if not m.get("local_date"):
            continue
        date_compact = m["local_date"].replace("-", "")
        if m.get("local_time"):
            t_compact = m["local_time"].replace(":", "") + "00"
            start_dt = datetime.strptime(f"{m['local_date']}T{m['local_time']}", "%Y-%m-%dT%H:%M")
            end_dt = start_dt + timedelta(hours=3)
            dtstart = f"DTSTART;TZID=America/Denver:{date_compact}T{t_compact}"
            dtend = f"DTEND;TZID=America/Denver:{end_dt.strftime('%Y%m%dT%H%M%S')}"
        else:
            next_day = (datetime.strptime(m["local_date"], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y%m%d")
            dtstart = f"DTSTART;VALUE=DATE:{date_compact}"
            dtend = f"DTEND;VALUE=DATE:{next_day}"

        summary = ", ".join(m["matched_artists"])
        if m.get("event_name") and m["event_name"] != summary:
            summary = f"{summary} — {m['event_name']}"
        loc = f"{m['venue']} ({m['location']})" if m.get("location") else m["venue"]
        desc_parts = []
        if m.get("other_performers"):
            desc_parts.append(f"With: {', '.join(m['other_performers'])}")
        if m.get("ga_price"):
            desc_parts.append(f"Tickets: {m['ga_price']}")
        if m.get("url"):
            desc_parts.append(f"Link: {m['url']}")

        uid_seed = m.get("id") or f"{date_compact}-{norm_artist(summary)}"
        uid = re.sub(r"[^a-zA-Z0-9._@-]", "-", uid_seed) + "@concerts.kutzen.org"

        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"DTSTAMP:{dtstamp}",
                dtstart,
                dtend,
                f"SUMMARY:{ics_escape(summary)}",
                f"LOCATION:{ics_escape(loc)}",
            ]
        )
        if desc_parts:
            lines.append(f"DESCRIPTION:{ics_escape(' | '.join(desc_parts))}")
        if m.get("url"):
            lines.append(f"URL:{m['url']}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def render_rss(matches: list[dict], now_utc: datetime) -> str:
    """Build an RSS 2.0 feed of matching upcoming concerts."""
    items_xml = []
    for m in matches[:50]:
        title = html.escape(f"{', '.join(m['matched_artists'])} @ {m['venue']} ({m['local_date'] or 'TBA'})")
        link = html.escape(m.get("url") or SITE_URL)
        guid = html.escape(m.get("id") or f"{m['local_date']}-{norm_artist(m['event_name'])}")
        desc_bits = [format_display_date(m["local_date"], m["local_time"], m.get("door_time", ""))]
        if m.get("location"):
            desc_bits.append(m["location"])
        if m.get("ga_price"):
            desc_bits.append(f"GA {m['ga_price']}")
        desc = html.escape(" · ".join(desc_bits))
        pub_dt = now_utc
        if m.get("date_modified"):
            try:
                pub_dt = datetime.fromisoformat(m["date_modified"].replace("Z", "+00:00"))
                if pub_dt.tzinfo is None:
                    pub_dt = pub_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        items_xml.append(
            f"""    <item>
      <title>{title}</title>
      <link>{link}</link>
      <guid isPermaLink="false">{guid}</guid>
      <pubDate>{format_datetime(pub_dt)}</pubDate>
      <description>{desc}</description>
    </item>"""
        )

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>concerts.kutzen.org — Upcoming Concerts</title>
    <link>{SITE_URL}/</link>
    <atom:link href="{SITE_URL}/rss.xml" rel="self" type="application/rss+xml" />
    <description>Upcoming local concerts for artists in Dalton Kutzen's Spotify playlists.</description>
    <language>en-us</language>
    <lastBuildDate>{format_datetime(now_utc)}</lastBuildDate>
{chr(10).join(items_xml)}
  </channel>
</rss>
"""


def gcal_url(m: dict) -> str:
    if not m.get("local_date"):
        return ""
    date_compact = m["local_date"].replace("-", "")
    if m.get("local_time"):
        start_dt = datetime.strptime(f"{m['local_date']}T{m['local_time']}", "%Y-%m-%dT%H:%M")
        end_dt = start_dt + timedelta(hours=3)
        dates = f"{start_dt.strftime('%Y%m%dT%H%M%S')}/{end_dt.strftime('%Y%m%dT%H%M%S')}"
    else:
        next_day = (datetime.strptime(m["local_date"], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y%m%d")
        dates = f"{date_compact}/{next_day}"
    title = ", ".join(m["matched_artists"])
    loc = f"{m['venue']} ({m['location']})" if m.get("location") else m["venue"]
    params = urllib.parse.urlencode(
        {
            "action": "TEMPLATE",
            "text": title,
            "dates": dates,
            "location": loc,
            "ctz": "America/Denver",
            "details": m.get("url") or SITE_URL,
        }
    )
    return f"https://calendar.google.com/calendar/render?{params}"


def render_html(
    playlist_names: list[str],
    total_artists: int,
    total_events_scanned: int,
    matches: list[dict],
    radius_miles: int,
    updated_mt: datetime,
) -> str:
    unique_touring = len({a for m in matches for a in m["matched_artists"]})
    updated_str = updated_mt.strftime("%b %-d, %Y · %-I:%M %p %Z")
    playlists_str = ", ".join(playlist_names)
    today_date = updated_mt.date()

    cards_html = []
    for m in matches:
        artists_label = html.escape(", ".join(m["matched_artists"]))
        event_title = html.escape(m["event_name"])
        date_label = html.escape(
            format_display_date(m["local_date"], m["local_time"], m.get("door_time", ""))
        )
        venue_label = html.escape(m["venue"])
        loc_label = html.escape(m["location"])
        tracks_n = m["max_track_count"]
        tracks_label = f"{tracks_n} {'track' if tracks_n == 1 else 'tracks'}"
        dist_val = m.get("distance_miles")
        dist_attr = "" if dist_val is None else str(dist_val)
        dist_pill = f'<span class="pill">{dist_val:.0f} mi</span>' if dist_val is not None else ""

        status = m.get("status", "scheduled")
        status_pill = (
            f'<span class="pill pill-warn">{html.escape(status.title())}</span>'
            if status != "scheduled"
            else ""
        )

        soon_pill = ""
        if m.get("local_date"):
            try:
                ev_day = datetime.strptime(m["local_date"], "%Y-%m-%d").date()
                if 0 <= (ev_day - today_date).days <= 7:
                    soon_pill = '<span class="pill pill-soon">This Week</span>'
            except ValueError:
                pass

        month_key = m["local_date"][:7] if len(m.get("local_date") or "") >= 7 else "tba"
        try:
            month_label = (
                datetime.strptime(month_key, "%Y-%m").strftime("%B %Y")
                if month_key != "tba"
                else "Date TBA"
            )
        except ValueError:
            month_label = month_key

        others = m.get("other_performers") or []
        lineup_html = (
            f'<p class="show-lineup">With {html.escape(", ".join(others[:4]))}{"…" if len(others) > 4 else ""}</p>'
            if others
            else ""
        )

        search_blob = html.escape(
            " ".join(
                [
                    *m["matched_artists"],
                    *others,
                    m["event_name"],
                    m["venue"],
                    m["location"],
                ]
            ).lower()
        )

        ga_badge = (
            f'<span class="ga-price" title="{html.escape(m.get("price_source") or "JamBase")}">GA {html.escape(m["ga_price"])}</span>'
            if m.get("ga_price")
            else ""
        )
        cal_link = gcal_url(m)
        cal_btn = (
            f'<a href="{html.escape(cal_link)}" class="btn-cal" target="_blank" rel="noopener noreferrer" title="Add to Google Calendar" aria-label="Add to Google Calendar">+ Cal</a>'
            if cal_link
            else ""
        )
        ticket_btn = (
            f'<a href="{html.escape(m["url"])}" class="btn-ticket" target="_blank" rel="noopener noreferrer">Tickets →</a>'
            if m["url"]
            else ""
        )

        cards_html.append(
            f"""      <article class="show-card" data-search="{search_blob}" data-date="{html.escape(m['sort_key'])}" data-tracks="{tracks_n}" data-distance="{html.escape(dist_attr)}" data-month="{html.escape(month_key)}" data-month-label="{html.escape(month_label)}">
        <div class="show-main">
          <div class="show-top">
            <span class="show-date">{date_label}</span>
            {soon_pill}{status_pill}{dist_pill}<span class="pill pill-accent">{tracks_label}</span>
          </div>
          <h2 class="show-artist">{artists_label}</h2>
          <p class="show-title">{event_title}</p>
          {lineup_html}
          <p class="show-venue">{venue_label}{f' · {loc_label}' if loc_label else ''}</p>
        </div>
        <div class="show-action">{ga_badge}{cal_btn}{ticket_btn}</div>
      </article>"""
        )

    list_content = (
        "\n".join(cards_html)
        if cards_html
        else '<p class="empty">No matching upcoming concerts found in this window.</p>'
    )

    return f"""<!doctype html>
<html lang="en" data-theme="light">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="robots" content="noindex, nofollow" />
  <title>Concerts — concerts.kutzen.org</title>
  <link rel="icon" type="image/svg+xml" href="/favicon.svg" />
  <link rel="alternate" type="application/rss+xml" title="concerts.kutzen.org RSS" href="/rss.xml" />
  <script>
    (() => {{
      try {{
        const match = document.cookie.match(/(?:^|; )kutzen-theme=([^;]*)/);
        const cookieTheme = match ? decodeURIComponent(match[1]) : null;
        const saved = localStorage.getItem('theme');
        const prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
        const theme =
          cookieTheme === 'dark' || cookieTheme === 'light'
            ? cookieTheme
            : saved === 'dark' || saved === 'light'
              ? saved
              : prefersDark ? 'dark' : 'light';
        document.documentElement.setAttribute('data-theme', theme);
      }} catch {{}}
    }})();
  </script>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=Lato:wght@400;700&family=Nunito:wght@400;600;700&family=Raleway:wght@500;600;700&display=swap" />
  <link rel="stylesheet" href="https://www.kutzen.org/assets/kutzen-brand.css?v=20261211-2" />
  <style>
    *, *::before, *::after {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background-color: var(--bg-page, #ffffff);
      color: var(--text-primary, #212529);
      font-family: var(--font-body, system-ui, sans-serif);
      line-height: 1.55;
    }}
    .container {{
      width: 100%;
      max-width: 980px;
      margin-inline: auto;
      padding: 2rem clamp(1rem, 3.5vw, 2rem) 3.5rem;
    }}
    .hero {{
      padding-bottom: 1.5rem;
      border-bottom: 1px solid var(--border-subtle, #dee2e6);
      margin-bottom: 1.5rem;
    }}
    .hero-top {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 1rem;
    }}
    h1 {{
      font-family: var(--font-heading, system-ui, sans-serif);
      font-size: clamp(1.85rem, 3.5vw, 2.35rem);
      font-weight: 500;
      margin: 0 0 0.4rem;
      letter-spacing: -0.02em;
    }}
    .theme-btn {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      padding: 0.35rem 0.45rem;
      background: transparent;
      color: var(--text-secondary, #495057);
      border: 1px solid var(--border-subtle, #dee2e6);
      border-radius: var(--radius-md, 0.25rem);
      cursor: pointer;
      line-height: 1;
      transition: color 0.15s ease-in-out, border-color 0.15s ease-in-out;
    }}
    .theme-btn:hover {{
      color: var(--accent-text, #087c65);
      border-color: var(--accent, #18bc9c);
    }}
    .subtitle {{
      color: var(--text-secondary, #495057);
      margin: 0 0 0.85rem;
      max-width: 66ch;
    }}
    .feed-links {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.75rem;
      margin-bottom: 1.15rem;
      font-family: var(--font-mono, monospace);
      font-size: 0.8rem;
    }}
    .feed-links a {{
      color: var(--accent-text, #087c65);
      text-decoration: none;
    }}
    .feed-links a:hover {{
      text-decoration: underline;
    }}
    .stats {{
      display: flex;
      flex-wrap: wrap;
      gap: 1rem 2rem;
      margin: 0;
    }}
    .stat {{
      display: flex;
      flex-direction: column-reverse;
    }}
    .stat dt {{
      font-size: 0.75rem;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--text-muted, #596068);
    }}
    .stat dd {{
      margin: 0;
      font-family: var(--font-heading, system-ui, sans-serif);
      font-size: 1.25rem;
      font-weight: 600;
    }}
    .controls {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.75rem;
      margin-bottom: 1.25rem;
    }}
    .search-input, .sort-select {{
      background-color: var(--bg-card, #ffffff);
      color: var(--text-primary, #212529);
      border: 1px solid var(--border-subtle, #dee2e6);
      border-radius: 0.5rem;
      padding: 0.55rem 0.8rem;
      font-family: inherit;
      font-size: 0.95rem;
    }}
    .search-input {{ flex: 1 1 220px; }}
    .month-heading {{
      font-family: var(--font-heading, system-ui, sans-serif);
      font-size: 1.05rem;
      font-weight: 600;
      color: var(--text-secondary, #495057);
      margin: 1.5rem 0 0.5rem;
      padding-bottom: 0.3rem;
      border-bottom: 1px solid var(--border-subtle, #dee2e6);
    }}
    .month-heading:first-child {{
      margin-top: 0.25rem;
    }}
    .shows {{
      display: flex;
      flex-direction: column;
      gap: 0.85rem;
    }}
    .show-card {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 1rem;
      padding: 1.05rem 1.2rem;
      background-color: var(--bg-card, #ffffff);
      border: 1px solid var(--border-subtle, #dee2e6);
      border-radius: 0.65rem;
      box-shadow: var(--shadow-card, none);
    }}
    .show-card:hover {{
      border-color: var(--accent, #18bc9c);
    }}
    .show-top {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 0.45rem;
      margin-bottom: 0.25rem;
    }}
    .show-date {{
      font-family: var(--font-mono, monospace);
      font-size: 0.8rem;
      color: var(--text-muted, #596068);
    }}
    .pill {{
      font-family: var(--font-mono, monospace);
      font-size: 0.72rem;
      padding: 0.1rem 0.5rem;
      border-radius: 999px;
      background-color: var(--bg-surface, #f8f9fa);
      color: var(--text-secondary, #495057);
      border: 1px solid var(--border-subtle, #dee2e6);
    }}
    .pill-accent {{
      background-color: var(--accent-soft, rgba(24, 188, 156, 0.12));
      color: var(--accent-text, #087c65);
      border-color: transparent;
    }}
    .pill-soon {{
      background-color: var(--accent-ochre-soft, rgba(217, 184, 108, 0.2));
      color: var(--accent-ochre-text, #856404);
      border-color: transparent;
    }}
    .pill-warn {{
      background-color: rgba(231, 76, 60, 0.14);
      color: #e74c3c;
      border-color: transparent;
    }}
    .show-artist {{
      font-family: var(--font-heading, system-ui, sans-serif);
      font-size: 1.15rem;
      font-weight: 600;
      margin: 0;
    }}
    .show-title {{
      margin: 0.15rem 0 0;
      font-size: 0.92rem;
      color: var(--text-secondary, #495057);
    }}
    .show-lineup {{
      margin: 0.15rem 0 0;
      font-size: 0.84rem;
      color: var(--text-muted, #596068);
    }}
    .show-venue {{
      margin: 0.25rem 0 0;
      font-size: 0.85rem;
      color: var(--text-muted, #596068);
    }}
    .show-action {{
      display: flex;
      align-items: center;
      gap: 0.55rem;
      flex-shrink: 0;
    }}
    .ga-price {{
      font-family: var(--font-mono, monospace);
      font-size: 0.82rem;
      font-weight: 500;
      color: var(--accent-text, #087c65);
      background-color: var(--accent-soft, rgba(24, 188, 156, 0.12));
      padding: 0.35rem 0.6rem;
      border-radius: 0.45rem;
      white-space: nowrap;
    }}
    .btn-cal {{
      display: inline-block;
      white-space: nowrap;
      padding: 0.5rem 0.7rem;
      border-radius: 0.5rem;
      border: 1px solid var(--border-subtle, #dee2e6);
      color: var(--text-secondary, #495057);
      text-decoration: none;
      font-size: 0.82rem;
      font-weight: 600;
    }}
    .btn-cal:hover {{
      border-color: var(--accent, #18bc9c);
      color: var(--accent-text, #087c65);
    }}
    .btn-ticket {{
      display: inline-block;
      white-space: nowrap;
      padding: 0.55rem 0.9rem;
      border-radius: 0.5rem;
      background-color: var(--navbar-bg, #2c3e50);
      color: #ffffff;
      text-decoration: none;
      font-weight: 700;
      font-size: 0.88rem;
    }}
    .btn-ticket:hover {{
      background-color: var(--accent-hover, #087c65);
    }}
    .site-footer {{
      margin-top: 2.5rem;
      padding: 1.25rem 0 0;
      background-color: transparent;
      border-top: 1px solid var(--border-subtle, #dee2e6);
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 0.75rem 1rem;
      font-size: 0.85rem;
      color: var(--text-muted, #596068);
    }}
    .footer-links {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 0.9rem;
    }}
    .site-footer a {{
      color: var(--accent-text, #087c65);
      text-decoration: none;
    }}
    .site-footer a:hover {{
      text-decoration: underline;
    }}
    .empty {{
      color: var(--text-muted, #596068);
      padding: 2rem 0;
      text-align: center;
    }}
    @media (max-width: 640px) {{
      .show-card {{
        flex-direction: column;
        align-items: flex-start;
      }}
    }}
  </style>
</head>
<body>
  <main class="container">
    <header class="hero">
      <div class="hero-top">
        <h1>Concerts</h1>
        <button
          type="button"
          id="theme-toggle"
          class="theme-btn"
          role="switch"
          aria-checked="false"
          title="Toggle dark mode"
          aria-label="Toggle dark mode"
        >
          <svg class="icon-moon" width="17" height="17" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
            <path d="M11 4a4 4 0 0 1 0 8H8a5 5 0 0 0 2-4 5 5 0 0 0-2-4zm-6 8a4 4 0 1 1 0-8 4 4 0 0 1 0 8M0 8a5 5 0 0 0 5 5h6a5 5 0 0 0 0-10H5a5 5 0 0 0-5 5" />
          </svg>
          <svg class="icon-sun" width="17" height="17" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
            <path d="M5 3a5 5 0 0 0 0 10h6a5 5 0 0 0 0-10zm6 9a4 4 0 1 1 0-8 4 4 0 0 1 0 8" />
          </svg>
        </button>
      </div>
      <p class="subtitle">
        Upcoming shows within {radius_miles} miles over the next year for artists in <strong>{html.escape(playlists_str)}</strong>.
      </p>
      <dl class="stats">
        <div class="stat"><dt>Matching Shows</dt><dd>{len(matches)}</dd></div>
        <div class="stat"><dt>Artists Touring</dt><dd>{unique_touring}</dd></div>
        <div class="stat"><dt>Playlist Artists</dt><dd>{total_artists}</dd></div>
        <div class="stat"><dt>Events Scanned</dt><dd>{total_events_scanned}</dd></div>
        <div class="stat"><dt>Updated</dt><dd>{html.escape(updated_str)}</dd></div>
      </dl>
    </header>

    <div class="controls">
      <input id="search" class="search-input" type="search" placeholder="Filter by artist, opener, venue, or city..." aria-label="Filter concerts" />
      <select id="distance" class="sort-select" aria-label="Filter by distance">
        <option value="all">Distance: All (≤ {radius_miles} mi)</option>
        <option value="15">Within 15 mi</option>
        <option value="45">Within 45 mi</option>
        <option value="74">Within 74 mi</option>
      </select>
      <select id="sort" class="sort-select" aria-label="Sort concerts">
        <option value="date">Sort: Soonest</option>
        <option value="tracks">Sort: Most Playlist Tracks</option>
        <option value="distance">Sort: Closest</option>
      </select>
    </div>

    <section id="shows" class="shows" aria-label="Upcoming concerts">
{list_content}
    </section>

    <footer class="site-footer">
      <span>Event data via JamBase &amp; Spotify</span>
      <div class="footer-links">
        <a href="/concerts.ics">Calendar (.ics)</a>
        <a href="/rss.xml">RSS</a>
        <a href="/concerts.json">JSON</a>
        <a href="https://www.kutzen.org/license.html">Licensing</a>
      </div>
    </footer>
  </main>

  <script>
    const root = document.documentElement;
    const themeBtn = document.getElementById('theme-toggle');
    function syncThemeState(t) {{
      themeBtn.setAttribute('aria-checked', String(t === 'dark'));
    }}
    syncThemeState(root.getAttribute('data-theme') || 'light');
    themeBtn.addEventListener('click', () => {{
      const next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      root.setAttribute('data-theme', next);
      syncThemeState(next);
      try {{
        localStorage.setItem('theme', next);
        const domain = location.hostname.endsWith('kutzen.org') ? '; domain=.kutzen.org' : '';
        document.cookie = `kutzen-theme=${{next}}; path=/; max-age=31536000; SameSite=Lax${{domain}}`;
      }} catch {{}}
    }});

    const searchEl = document.getElementById('search');
    const distEl = document.getElementById('distance');
    const sortEl = document.getElementById('sort');
    const listEl = document.getElementById('shows');
    const cards = Array.from(listEl.querySelectorAll('.show-card'));

    function update() {{
      const q = searchEl.value.trim().toLowerCase();
      const maxDist = distEl.value === 'all' ? Infinity : Number(distEl.value);
      const mode = sortEl.value;

      cards.sort((a, b) => {{
        if (mode === 'tracks') {{
          const diff = Number(b.dataset.tracks) - Number(a.dataset.tracks);
          if (diff !== 0) return diff;
        }} else if (mode === 'distance') {{
          const da = a.dataset.distance === '' ? Infinity : Number(a.dataset.distance);
          const db = b.dataset.distance === '' ? Infinity : Number(b.dataset.distance);
          if (da !== db) return da - db;
        }}
        return (a.dataset.date || '').localeCompare(b.dataset.date || '');
      }});

      listEl.querySelectorAll('.month-heading').forEach((h) => h.remove());
      let lastMonth = '';
      for (const card of cards) {{
        const distVal = card.dataset.distance === '' ? null : Number(card.dataset.distance);
        const matchesQuery = !q || (card.dataset.search || '').includes(q);
        const matchesDist = distVal === null || distVal <= maxDist;
        const visible = matchesQuery && matchesDist;
        card.style.display = visible ? '' : 'none';
        if (visible && mode === 'date') {{
          const mKey = card.dataset.month || 'tba';
          if (mKey !== lastMonth) {{
            const h = document.createElement('h3');
            h.className = 'month-heading';
            h.textContent = card.dataset.monthLabel || mKey;
            listEl.appendChild(h);
            lastMonth = mKey;
          }}
        }}
        listEl.appendChild(card);
      }}
    }}

    searchEl.addEventListener('input', update);
    distEl.addEventListener('change', update);
    sortEl.addEventListener('change', update);
    update();
  </script>
</body>
</html>
"""


def main() -> None:
    load_dotenv(ROOT / ".env")

    spotify_id = os.environ["SPOTIFY_CLIENT_ID"].strip()
    spotify_secret = os.environ["SPOTIFY_CLIENT_SECRET"].strip()
    jb_key = os.environ["JAMBASE_API_KEY"].strip()
    sg_client_id = os.environ.get("SEATGEEK_CLIENT_ID", "").strip()

    raw_playlists = (
        os.environ.get("SPOTIFY_PLAYLIST_IDS", "").strip()
        or os.environ.get("SPOTIFY_PLAYLIST_ID", "").strip()
        or DEFAULT_PLAYLIST_ID
    )
    playlist_ids = [p.strip() for p in raw_playlists.split(",") if p.strip()]

    state_iso = os.environ.get("CONCERTS_STATE", "").strip() or DEFAULT_STATE_ISO
    latlong_raw = os.environ.get("CONCERTS_LATLONG", "").strip() or f"{DEFAULT_LAT},{DEFAULT_LON}"
    lat_str, lon_str = latlong_raw.split(",", 1)
    center_lat, center_lon = float(lat_str), float(lon_str)
    radius_raw = os.environ.get("CONCERTS_RADIUS_MILES", "").strip()
    radius = int(radius_raw) if radius_raw else DEFAULT_RADIUS_MILES

    now_utc = datetime.now(timezone.utc)
    end_utc = now_utc + timedelta(days=DAYS_AHEAD)

    token = get_spotify_token(spotify_id, spotify_secret)
    playlist_names, artists_map, id_to_key = fetch_playlists_artists(playlist_ids, token)
    print(f"Loaded {len(artists_map)} unique artists from {playlist_names}")

    events = fetch_jambase_events(jb_key, state_iso, now_utc, end_utc)
    print(f"Fetched {len(events)} JamBase events in {state_iso}")

    matches = match_events(events, artists_map, id_to_key, center_lat, center_lon, radius)
    print(f"Found {len(matches)} matching upcoming concerts within {radius} mi")

    if sg_client_id:
        sg_count = enrich_with_seatgeek(matches, sg_client_id, center_lat, center_lon, radius)
        print(f"Enriched {sg_count} concerts with SeatGeek pricing")

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    for asset in ("favicon.svg", "_headers", "robots.txt"):
        src_asset = PUBLIC_DIR / asset
        if src_asset.exists():
            shutil.copy2(src_asset, DIST_DIR / asset)

    (DIST_DIR / "concerts.json").write_text(
        json.dumps(
            {
                "updated_at": now_utc.isoformat(),
                "playlists": playlist_names,
                "playlist_artist_count": len(artists_map),
                "events_scanned": len(events),
                "matches": matches,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    (DIST_DIR / "concerts.ics").write_text(render_ics(matches, now_utc), encoding="utf-8")
    (DIST_DIR / "rss.xml").write_text(render_rss(matches, now_utc), encoding="utf-8")

    html_out = render_html(
        playlist_names=playlist_names,
        total_artists=len(artists_map),
        total_events_scanned=len(events),
        matches=matches,
        radius_miles=radius,
        updated_mt=now_utc.astimezone(MT_TZ),
    )
    (DIST_DIR / "index.html").write_text(html_out, encoding="utf-8")
    print(f"Wrote {DIST_DIR / 'index.html'}, concerts.json, concerts.ics, and rss.xml")


if __name__ == "__main__":
    main()
