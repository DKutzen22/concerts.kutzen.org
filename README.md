# concerts.kutzen.org

Daily static concert tracker that cross-references every artist in the **An Unexpected Journey** Spotify playlist against upcoming JamBase music events within 110 miles over the next 365 days.

## How It Works

1. `scripts/build.py` authenticates with Spotify Client Credentials and fetches all artists (IDs, names, and track counts) from playlist `3BwLmZMirOFUDspUjp6u8L`.
2. It queries the JamBase Data API v3 (`api.data.jambase.com/v3/events`) for upcoming events in `US-UT` over the next 365 days and filters to within 110 miles of `40.45,-111.88` (Provo through Salt Lake City / Ogden).
3. Performers are matched by Spotify Artist ID (`sameAs`) or normalized name, optionally enriched with SeatGeek pricing (`SEATGEEK_CLIENT_ID`), and rendered into `dist/index.html`, `dist/concerts.json`, `dist/concerts.ics`, and `dist/rss.xml`, with search, distance filtering, and sorting by soonest date, playlist track count, or distance.
4. `.github/workflows/deploy.yml` runs once daily (`13:15 UTC`), on pushes to `main`, or manually via `workflow_dispatch`, and deploys `dist/` to Cloudflare Pages (`concerts-kutzen-org`).

## Local Usage

Create a `.env` file in the repo root:

```env
SPOTIFY_CLIENT_ID=...
SPOTIFY_CLIENT_SECRET=...
JAMBASE_API_KEY=...
SEATGEEK_CLIENT_ID=... # optional
```

Then run:

```bash
python3 scripts/build.py
```

## GitHub Actions Setup

### Secrets (**Settings → Secrets and variables → Actions → Secrets**)
- `SPOTIFY_CLIENT_ID`
- `SPOTIFY_CLIENT_SECRET`
- `JAMBASE_API_KEY`
- `SEATGEEK_CLIENT_ID` *(optional — fallback GA pricing when JamBase omits `priceSpecification`)*
- `CLOUDFLARE_API_TOKEN` *(needs **Account → Cloudflare Pages → Edit**)*
- `CLOUDFLARE_ACCOUNT_ID`

### Optional Variables (**Actions → Variables**)
- `CONCERTS_STATE` (defaults to `US-UT`)
- `CONCERTS_LATLONG` (defaults to `40.45,-111.88`)
- `CONCERTS_RADIUS_MILES` (defaults to `110`)
- `SPOTIFY_PLAYLIST_ID` (defaults to `3BwLmZMirOFUDspUjp6u8L`)
- `SPOTIFY_PLAYLIST_IDS` *(comma-separated playlist IDs; overrides `SPOTIFY_PLAYLIST_ID`)*

### Cloudflare Pages Project
```bash
npx wrangler pages project create concerts-kutzen-org --production-branch=main
```
Then add `concerts.kutzen.org` under **concerts-kutzen-org → Custom domains**.
