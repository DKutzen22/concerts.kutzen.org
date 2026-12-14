#!/usr/bin/env python3
"""Fetch artists from a Spotify playlist, find upcoming JamBase concerts nearby,
and render a static site to dist/index.html + dist/concerts.json.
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
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = ROOT / "dist"
PUBLIC_DIR = ROOT / "public"

DEFAULT_PLAYLIST_ID = "3BwLmZMirOFUDspUjp6u8L"  # An Unexpected Journey
DEFAULT_STATE_ISO = "US-UT"
DEFAULT_LAT = 40.45  # Centered between Provo & Salt Lake City, UT
DEFAULT_LON = -111.88
DEFAULT_RADIUS_MILES = 75
DAYS_AHEAD = 365
MT_TZ = ZoneInfo("America/Denver")


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        os.environ.setdefault(k, v)


def norm_artist(name: str) -> str:
    s = name.lower().strip()
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9\s]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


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


def fetch_playlist_artists(playlist_id: str, token: str) -> tuple[str, dict[str, dict], dict[str, str]]:
    headers = {"Authorization": f"Bearer {token}"}
    pl = http_json(f"https://api.spotify.com/v1/playlists/{playlist_id}", headers=headers)
    playlist_name = pl.get("name") or "An Unexpected Journey"

    tracks_obj = pl.get("tracks") or pl.get("items") or {}
    items = list(tracks_obj.get("items") or [])
    next_url = tracks_obj.get("next")
    while next_url:
        page = http_json(next_url, headers=headers)
        items.extend(page.get("items") or [])
        next_url = page.get("next")

    artists: dict[str, dict] = {}
    id_to_key: dict[str, str] = {}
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
                artists[key] = {"name": raw_name, "track_count": 0}
            artists[key]["track_count"] += 1
            if aid:
                id_to_key[aid] = key

    return playlist_name, artists, id_to_key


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
        location = ev.get("location") or {}
        addr = location.get("address") or {}
        geo = addr.get("geo") or location.get("geo") or {}
        ev_lat = geo.get("latitude")
        ev_lon = geo.get("longitude")
        if ev_lat is not None and ev_lon is not None:
            try:
                dist = haversine_miles(center_lat, center_lon, float(ev_lat), float(ev_lon))
                if dist > radius_miles:
                    continue
            except (TypeError, ValueError):
                pass

        performers = ev.get("performer") or []
        if isinstance(performers, dict):
            performers = [performers]

        matched_artists: list[dict] = []
        seen_keys: set[str] = set()
        for perf in performers:
            matched_key: str | None = None
            for sa in perf.get("sameAs") or []:
                ident = str(sa.get("identifier") or "")
                if ident.startswith("spotify:"):
                    sp_id = ident.split(":", 1)[1].strip()
                    if sp_id in id_to_key:
                        matched_key = id_to_key[sp_id]
                        break

            if not matched_key:
                pname = (perf.get("name") or "").strip()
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
        local_time = start_raw[11:16] if len(start_raw) >= 16 and start_raw[10] == "T" else ""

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

        matches.append(
            {
                "id": str(ev.get("identifier") or ev.get("uri") or ""),
                "event_name": ev.get("name") or "",
                "matched_artists": matched_names,
                "max_track_count": max_tracks,
                "local_date": local_date,
                "local_time": local_time,
                "sort_key": start_raw or f"{local_date}T23:59:59",
                "venue": venue_name,
                "location": loc_str,
                "url": ticket_url,
                "ga_price": ga_price,
            }
        )

    matches.sort(key=lambda m: (m["sort_key"], -m["max_track_count"], m["event_name"]))
    return matches


def format_price_value(value: float, currency: str) -> str:
    amount = f"{int(value)}" if value == int(value) else f"{value:.2f}"
    if currency == "USD":
        return f"${amount}"
    return f"{amount} {currency}"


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


def format_display_date(local_date: str, local_time: str) -> str:
    if not local_date:
        return "TBA"
    try:
        dt = datetime.strptime(local_date, "%Y-%m-%d")
        date_part = dt.strftime("%a, %b %-d, %Y")
    except ValueError:
        date_part = local_date
    if local_time:
        try:
            t = datetime.strptime(local_time, "%H:%M")
            return f"{date_part} · {t.strftime('%-I:%M %p')}"
        except ValueError:
            pass
    return date_part


def render_html(
    playlist_name: str,
    total_artists: int,
    total_events_scanned: int,
    matches: list[dict],
    radius_miles: int,
    updated_mt: datetime,
) -> str:
    unique_touring = len({a for m in matches for a in m["matched_artists"]})
    updated_str = updated_mt.strftime("%b %-d, %Y · %-I:%M %p %Z")

    cards_html = []
    for m in matches:
        artists_label = html.escape(", ".join(m["matched_artists"]))
        event_title = html.escape(m["event_name"])
        date_label = html.escape(format_display_date(m["local_date"], m["local_time"]))
        venue_label = html.escape(m["venue"])
        loc_label = html.escape(m["location"])
        tracks_n = m["max_track_count"]
        tracks_label = f"{tracks_n} {'track' if tracks_n == 1 else 'tracks'}"
        search_blob = html.escape(
            f"{' '.join(m['matched_artists'])} {m['event_name']} {m['venue']} {m['location']}".lower()
        )
        ga_badge = (
            f'<span class="ga-price">GA {html.escape(m["ga_price"])}</span>'
            if m.get("ga_price")
            else ""
        )
        ticket_btn = (
            f'<a href="{html.escape(m["url"])}" class="btn-ticket" target="_blank" rel="noopener noreferrer">Tickets →</a>'
            if m["url"]
            else ""
        )

        cards_html.append(
            f"""      <article class="show-card" data-search="{search_blob}" data-date="{html.escape(m['sort_key'])}" data-tracks="{tracks_n}">
        <div class="show-main">
          <div class="show-top">
            <span class="show-date">{date_label}</span>
            <span class="pill pill-accent">{tracks_label}</span>
          </div>
          <h2 class="show-artist">{artists_label}</h2>
          <p class="show-title">{event_title}</p>
          <p class="show-venue">{venue_label}{f' · {loc_label}' if loc_label else ''}</p>
        </div>
        <div class="show-action">{ga_badge}{ticket_btn}</div>
      </article>"""
        )

    list_content = (
        "\n".join(cards_html)
        if cards_html
        else '<p class="empty">No matching upcoming concerts found in this window.</p>'
    )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="robots" content="noindex, nofollow" />
  <title>Upcoming Concerts</title>
  <link rel="icon" type="image/svg+xml" href="/favicon.svg" />
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=Nunito:wght@400;600;700&family=Raleway:wght@500;600;700&display=swap" />
  <style>
    :root {{
      --bg-page: #1b1b1b;
      --bg-card: #222222;
      --bg-surface: #2b2b2b;
      --border-subtle: rgba(255, 255, 255, 0.1);
      --border-accent: rgba(0, 188, 140, 0.35);
      --text-primary: #f1f3f5;
      --text-secondary: #ced4da;
      --text-muted: #adb5bd;
      --accent-primary: #375a7f;
      --accent-primary-hover: #4672a0;
      --accent-teal: #00bc8c;
      --font-heading: 'Raleway', system-ui, sans-serif;
      --font-sans: 'Nunito', system-ui, sans-serif;
      --font-mono: 'IBM Plex Mono', ui-monospace, monospace;
    }}
    *, *::before, *::after {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background-color: var(--bg-page);
      color: var(--text-primary);
      font-family: var(--font-sans);
      line-height: 1.55;
    }}
    .container {{
      max-width: 860px;
      margin: 0 auto;
      padding: 2.25rem 1.25rem 3.5rem;
    }}
    .hero {{
      padding-bottom: 1.5rem;
      margin-bottom: 1.5rem;
      border-bottom: 1px solid var(--border-subtle);
    }}
    h1 {{
      font-family: var(--font-heading);
      font-size: 2rem;
      font-weight: 600;
      margin: 0 0 0.4rem;
      letter-spacing: -0.02em;
    }}
    .subtitle {{
      color: var(--text-secondary);
      margin: 0 0 1.25rem;
      font-size: 1rem;
    }}
    .stats {{
      display: flex;
      flex-wrap: wrap;
      gap: 1rem 2rem;
      margin: 0;
    }}
    .stat dt {{
      font-family: var(--font-mono);
      font-size: 0.72rem;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--text-muted);
    }}
    .stat dd {{
      margin: 0.15rem 0 0;
      font-size: 1.1rem;
      font-weight: 700;
    }}
    .controls {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.75rem;
      margin-bottom: 1.25rem;
    }}
    .search-input {{
      flex: 1 1 240px;
      padding: 0.6rem 0.85rem;
      border-radius: 0.5rem;
      border: 1px solid var(--border-subtle);
      background-color: var(--bg-card);
      color: var(--text-primary);
      font-family: var(--font-sans);
      font-size: 0.95rem;
    }}
    .sort-select {{
      padding: 0.6rem 0.85rem;
      border-radius: 0.5rem;
      border: 1px solid var(--border-subtle);
      background-color: var(--bg-card);
      color: var(--text-primary);
      font-family: var(--font-sans);
      font-size: 0.9rem;
    }}
    .shows {{
      display: flex;
      flex-direction: column;
      gap: 0.75rem;
    }}
    .show-card {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 1rem;
      padding: 1rem 1.15rem;
      background-color: var(--bg-card);
      border: 1px solid var(--border-subtle);
      border-radius: 0.75rem;
    }}
    .show-card:hover {{
      border-color: var(--border-accent);
    }}
    .show-top {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 0.5rem;
      margin-bottom: 0.35rem;
    }}
    .show-date {{
      font-family: var(--font-mono);
      font-size: 0.8rem;
      color: var(--accent-teal);
    }}
    .pill {{
      font-family: var(--font-mono);
      font-size: 0.72rem;
      padding: 0.12rem 0.5rem;
      border-radius: 999px;
    }}
    .pill-accent {{
      background-color: rgba(0, 188, 140, 0.14);
      color: var(--accent-teal);
    }}
    .show-artist {{
      font-family: var(--font-heading);
      font-size: 1.15rem;
      font-weight: 600;
      margin: 0;
    }}
    .show-title {{
      margin: 0.15rem 0 0;
      font-size: 0.92rem;
      color: var(--text-secondary);
    }}
    .show-venue {{
      margin: 0.25rem 0 0;
      font-size: 0.85rem;
      color: var(--text-muted);
    }}
    .show-action {{
      display: flex;
      align-items: center;
      gap: 0.65rem;
      flex-shrink: 0;
    }}
    .ga-price {{
      font-family: var(--font-mono);
      font-size: 0.82rem;
      font-weight: 500;
      color: var(--accent-teal);
      background-color: rgba(0, 188, 140, 0.12);
      border: 1px solid var(--border-accent);
      padding: 0.35rem 0.6rem;
      border-radius: 0.45rem;
      white-space: nowrap;
    }}
    .btn-ticket {{
      display: inline-block;
      white-space: nowrap;
      padding: 0.55rem 0.9rem;
      border-radius: 0.5rem;
      background-color: var(--accent-primary);
      color: #ffffff;
      text-decoration: none;
      font-weight: 700;
      font-size: 0.88rem;
    }}
    .btn-ticket:hover {{
      background-color: var(--accent-primary-hover);
    }}
    .site-footer {{
      margin-top: 2.5rem;
      padding-top: 1.25rem;
      border-top: 1px solid var(--border-subtle);
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      gap: 0.5rem 1rem;
      font-size: 0.85rem;
      color: var(--text-muted);
    }}
    .site-footer a {{
      color: var(--accent-teal);
      text-decoration: none;
    }}
    .site-footer a:hover {{
      text-decoration: underline;
    }}
    .empty {{
      color: var(--text-muted);
      padding: 2rem 0;
      text-align: center;
    }}
    @media (max-width: 600px) {{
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
      <h1>Concerts</h1>
      <p class="subtitle">
        Upcoming shows within {radius_miles} miles over the next year for artists in <strong>{html.escape(playlist_name)}</strong>.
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
      <input id="search" class="search-input" type="search" placeholder="Filter by artist, venue, or city..." aria-label="Filter concerts" />
      <select id="sort" class="sort-select" aria-label="Sort concerts">
        <option value="date">Sort: Soonest</option>
        <option value="tracks">Sort: Most Playlist Tracks</option>
      </select>
    </div>

    <section id="shows" class="shows" aria-label="Upcoming concerts">
{list_content}
    </section>

    <footer class="site-footer">
      <span>Event data via JamBase &amp; Spotify</span>
      <a href="https://www.kutzen.org/license.html">Licensing</a>
    </footer>
  </main>

  <script>
    const searchEl = document.getElementById('search');
    const sortEl = document.getElementById('sort');
    const listEl = document.getElementById('shows');
    const cards = Array.from(listEl.querySelectorAll('.show-card'));

    function update() {{
      const q = searchEl.value.trim().toLowerCase();
      const mode = sortEl.value;
      cards.sort((a, b) => {{
        if (mode === 'tracks') {{
          const diff = Number(b.dataset.tracks) - Number(a.dataset.tracks);
          if (diff !== 0) return diff;
        }}
        return (a.dataset.date || '').localeCompare(b.dataset.date || '');
      }});
      for (const card of cards) {{
        const visible = !q || (card.dataset.search || '').includes(q);
        card.style.display = visible ? '' : 'none';
        listEl.appendChild(card);
      }}
    }}

    searchEl.addEventListener('input', update);
    sortEl.addEventListener('change', update);
  </script>
</body>
</html>
"""


def main() -> None:
    load_dotenv(ROOT / ".env")

    spotify_id = os.environ["SPOTIFY_CLIENT_ID"].strip()
    spotify_secret = os.environ["SPOTIFY_CLIENT_SECRET"].strip()
    jb_key = os.environ["JAMBASE_API_KEY"].strip()

    playlist_id = os.environ.get("SPOTIFY_PLAYLIST_ID", "").strip() or DEFAULT_PLAYLIST_ID
    state_iso = os.environ.get("CONCERTS_STATE", "").strip() or DEFAULT_STATE_ISO
    latlong_raw = os.environ.get("CONCERTS_LATLONG", "").strip() or f"{DEFAULT_LAT},{DEFAULT_LON}"
    lat_str, lon_str = latlong_raw.split(",", 1)
    center_lat, center_lon = float(lat_str), float(lon_str)
    radius_raw = os.environ.get("CONCERTS_RADIUS_MILES", "").strip()
    radius = int(radius_raw) if radius_raw else DEFAULT_RADIUS_MILES

    now_utc = datetime.now(timezone.utc)
    end_utc = now_utc + timedelta(days=DAYS_AHEAD)

    token = get_spotify_token(spotify_id, spotify_secret)
    playlist_name, artists_map, id_to_key = fetch_playlist_artists(playlist_id, token)
    print(f"Loaded {len(artists_map)} unique artists from '{playlist_name}'")

    events = fetch_jambase_events(jb_key, state_iso, now_utc, end_utc)
    print(f"Fetched {len(events)} JamBase events in {state_iso}")

    matches = match_events(events, artists_map, id_to_key, center_lat, center_lon, radius)
    print(f"Found {len(matches)} matching upcoming concerts within {radius} mi")

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    for asset in ("favicon.svg", "_headers", "robots.txt"):
        src_asset = PUBLIC_DIR / asset
        if src_asset.exists():
            shutil.copy2(src_asset, DIST_DIR / asset)

    (DIST_DIR / "concerts.json").write_text(
        json.dumps(
            {
                "updated_at": now_utc.isoformat(),
                "playlist_name": playlist_name,
                "playlist_artist_count": len(artists_map),
                "events_scanned": len(events),
                "matches": matches,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    html_out = render_html(
        playlist_name=playlist_name,
        total_artists=len(artists_map),
        total_events_scanned=len(events),
        matches=matches,
        radius_miles=radius,
        updated_mt=now_utc.astimezone(MT_TZ),
    )
    (DIST_DIR / "index.html").write_text(html_out, encoding="utf-8")
    print(f"Wrote {DIST_DIR / 'index.html'} and {DIST_DIR / 'concerts.json'}")


if __name__ == "__main__":
    main()
