# DarkHours — the web frontend

The DarkHours single-page app ([darkhours.app](https://darkhours.app)): a React 19 +
TypeScript SPA (Vite) that renders the DarkHours engine's night reports.
In production it is built to static assets, served from S3 behind the same
CloudFront distribution as the API, and calls the API with **relative paths**
(same-origin — no CORS, no base URL baked into the bundle). Free, no account,
no cookies.

User-facing feature descriptions: [docs/FEATURES.md](../../docs/FEATURES.md).

## Development

```bash
cd apps/web
npm install
npm run dev        # Vite dev server (CI=true suppresses the interactive shortcuts UI)
npm run build      # tsc -b && vite build → dist/
npm run lint       # eslint
npm run preview    # serve the production build locally
```

In dev there is no CloudFront, so the Vite dev server proxies the API paths
(`/night`, `/suggest`, `/healthz`, `/calendar`, `/trip`, `/jobs`, `/nearby`, `/share`) to a
live API origin read from `VITE_API_ORIGIN` in a gitignored `.env.local` (see
`.env.example`) — the deployed URL stays out of the repo. Without it, API calls
simply fail and the shell still renders.

Deployment is automatic: the deploy workflow builds `dist/` and CDK's `BucketDeployment`
publishes it with the `PyNightSkyLambda` stack.

## Architecture

No router and no state library — one state-driven view.

| Path | Role |
|---|---|
| `src/App.tsx` | Shell: search form (place typeahead + recent history, coordinate mode, geolocation), date picker + day nav (a date pick or day step refetches in place; the report stays mounted, keyed by lat/lon), compact search bar once a report is shown, red-mode toggle, report scope, empty-state panel, loading skeleton, not-found error help, URL-param permalinks (`?q=`/`?lat=&lon=&date=`; a location change is a `pushState`, a date change a `replaceState`, `popstate` re-runs the URL), "Back to origin" after a nearby-site jump |
| `src/api.ts` | All API calls. Sync `GET /night` (+ `date_only=true` partial refetch); async `GET /nearby` / `GET /calendar` → `202` + job id → polled `GET /jobs/{id}` with backoff |
| `src/ReportCard.tsx` | Report orchestrator: score card, factor rows, alert banners (aurora/meteor, sorted by strength), moon phase, sticky section nav with prev/next night, nearby radius control (changeable after a search), units toggle, clear-dark-hours computation, 30-min promise caches for auto-fetched outlook/nearby |
| `src/report/ShareButton.tsx` | Share button: the phone's share sheet, or a menu with the preview picture, copy link, app links and save image; location notes |
| `src/shareRules.ts` | Share link, title and message; rounding of the visitor's own position; location notes; whether a linked night is over. Import-free |
| `public/share-open.js` | Opens the app from the API's `/share` page |
| `src/report/NightTimeline.tsx` | Hour-by-hour weather table clipped to the night, sky-event dividers, live "▶ Now" row (30 s tick) with the WAQI live-haze badge, provenance footer |
| `src/report/Targets.tsx` | Prime-target table with viability blockers (clouded out / moon washout / lost in light dome / low radiant), effective windows with clip markers, meteor-shower card |
| `src/report/MilkyWay.tsx` | Milky Way card: local score, arch window, core altitude/azimuth, arch angle, galactic-plane waypoints accordion |
| `src/report/skydome/` | 360° sky dome: `SkyDome.tsx` (canvas + SVG overlay, drag-pan, time scrubber), `astro.ts` (GMST/alt-az/galactic math), `catalog.ts` (star catalog loader), `figures.ts` (constellation/asterism figure loader), `dso.ts` (deep-sky image sprite loader), `model.ts` (sky-brightness/visibility formulas), `render.ts` + `mwtex.ts` (canvas renderer, Milky Way texture) |
| `src/report/LightDomePanel.tsx` | All-sky fisheye horizon-glow heatmap mirroring the backend light-dome model |
| `src/report/Nearby.tsx` | Nearby dark-site results: drive-time sort, POI badges, Google Maps directions links, light-dome list |
| `src/report/Satellites.tsx` | ISS/Hubble/Tiangong passes + Starlink trains, visibility flags, moon separation |
| `src/report/Aurora.tsx` | Aurora card + banner: Kp, tier, look direction, peak window |
| `src/OutlookTelemetryRibbon.tsx` | 30-day outlook contribution-calendar heatmap with per-night drill-in |
| `src/format.ts`, `src/report/icons.tsx`, `src/shared.tsx` | Formatting/units, weather + moon iconography, shared widgets |
| `src/env.ts` | Browser detection; `readLocalStorage()` / `writeLocalStorage()`, used for every stored setting (kept in memory until reload when the browser blocks storage) |
| `src/theme.ts` | Light/dark override: `useTheme()` (follow the device unless the masthead toggle stored `theme` = `light`/`dark` in `localStorage`) |
| `src/InstallTip.tsx`, `src/installTipRules.ts` | "Add to Home Screen" tip on the empty state (see Installable) |
| `src/rum.ts` | CloudWatch RUM telemetry (performance/errors/http; no cookies) |
| `src/analytics.ts`, `public/analytics-init.js` | Plausible custom events and the properties sent with every event (see Analytics) |
| `src/styles/01…15-*.css` | Layered hand-written CSS (tokens → dark theme (`02a`) → red mode → per-section → responsive) |

### Static assets & generators

| Asset | Generated by |
|---|---|
| `public/stars.v2.bin` | `scripts/build_star_catalog.py` — ~12k-star binary catalog (HYG-derived, mag ≤ 6.7, RA/dec/mag/color quantized; 363 IAU proper names, Bayer/Flamsteed designations to mag 5) |
| `public/constellations.v1.json` | `scripts/build_constellations.py`: 88 IAU constellation figures, 15 asterisms + a Pleiades label, 5 star-hop pointers (Stellarium "modern" sky culture lines, HYG positions) |
| `public/mw.v2.png` | `scripts/build_mw_texture.py` — Milky Way band texture (ESO/S. Brunier panorama-derived, resampled to true galactic coordinates via `scripts/eso_panorama.py`) |
| `public/dso.v1.png`, `public/dso.v1.json` | `scripts/build_dso_sprites.py`: image sprites for the galaxy/nebula/globular targets in `darkhours/targets.json` (ESO/S. Brunier panorama-derived, band-subtracted detail), plus extents for open clusters |
| `public/moon-phases/` | Moon-phase imagery (NASA SVS) |
| `public/icon-192.png`, `public/icon-512.png`, `public/icon-maskable-512.png` | `scripts/build_app_icons.py` — PWA install icons (score-band mark; the maskable one is full-bleed with the bars inside the 80% safe zone) |

### Installable (PWA)

`public/manifest.json` declares `display: standalone`, `scope`/`start_url` `/`,
and 192/512 + maskable icons: Chrome's installability criteria, which no longer
include a service worker. Installed, the app runs without browser chrome. There
is no offline mode and no cached shell, which costs nothing here: every view
needs a live API call anyway.

The manifest is the only installability surface. iOS reads `display` and
`theme_color` from it as of 15.4, so the legacy `apple-mobile-web-app-*` meta
tags are deliberately absent.

`<meta name="theme-color">` in `index.html` colors the OS status/title bar of an
installed window on Android and desktop. The manifest's static `theme_color` is
the light-mode `--bg`; the red-mode effect in `App.tsx` rewrites the meta tag
from the computed `--bg` on every toggle, so the bar follows the theme.

iOS ignores the tag in a home-screen web app and fills the status bar with the
page's own background instead, then picks the glyph color from it. So in red
mode the bar is black (from `--bg`) but the clock/wifi/battery glyphs are white,
and no web API can change that: iOS exposes no status-bar foreground control,
and dark glyphs require a light bar. Users who want the glyphs red too need the
system-wide red tint (Settings → Accessibility → Display & Text Size → Color
Filters → Color Tint), which is outside the app's reach.

The Home Screen tip (`src/InstallTip.tsx`) sits below the sample reports on the empty state:

| Visitor | Tip |
|---|---|
| iPhone, iPad (including iPadOS with a Mac user agent) | Share steps |
| Android, after `beforeinstallprompt` fires | Install button |
| Installed app, desktop, iOS in-app browsers | none |
| Dismissed, or Android install canceled | none; `localStorage` `install-tip-dismissed` = `1` |

### Red night-vision mode

Toggled via a `.red-mode` class on `<html>` (persisted in `localStorage`). Two
mechanisms: (1) `src/styles/02-red-mode.css` remaps every CSS color variable to
pure red channels so no blue/green light spoils dark adaptation; (2) an inline SVG
`feColorMatrix` luminance→red filter handles raster images the variables can't
reach. The favicon swaps to a red variant. **Every new UI element needs a red-mode
check**: build it from the `index.css` tokens (`--line`, `--line-strong`,
`--input-bg`, `--pop-shadow`, `--accent-hover`, `--accent-active` and the color
tokens are all remapped), add explicit red-mode CSS for any literal color, and
check both themes before shipping.

### Dark theme

| Case | Mechanism |
|---|---|
| Follow the device (default) | `@media (prefers-color-scheme: dark)` on `html:not(.light-mode)` in `src/styles/02a-dark-mode.css`; no JS, so the prerendered page paints dark |
| Override | masthead toggle → `localStorage.theme` = `light` / `dark` → `.light-mode` / `.dark-mode` on `<html>` |
| Back to device | toggling to the theme the device already shows clears the override |
| With red mode | red mode wins: `02-red-mode.css` loads after `02a` and redefines every dark token |
| Status bar | one `theme-color` meta per device scheme; `App.tsx` rewrites both from `--bg` on any theme change |

The dark token list appears twice in `02a-dark-mode.css` (class and media query).
`tests/test_web_theme_tokens.py` fails if the two differ or if red mode stops
redefining any dark token.

### Visual language

| Rule | Value |
|---|---|
| Surfaces | `--bg` page, `--card` sheet, `--input-bg` text fields; no bevels, no surface shadows |
| Structure | 1px rules: `--line` (rows, sections), `--line-strong` (control outlines) |
| Corners | `--radius` (2px) |
| Shadow | popovers only (`--pop-shadow`) |
| Color | chrome is ink + `--accent`; score-band colors are reserved for data |
| Band text | `--excellent-ink` / `--good-ink` / `--fair-ink` / `--poor-ink` for text; the plain band tokens are fills (bars, borders, canvas) |
| Contrast | `--text-dim` 7.9:1 and band inks 5.9:1+ on `--card`; no text below 4.5:1 |
| Type | IBM Plex Sans, sentence case, for all text including labels, table headers and section headers; IBM Plex Mono for numeric values only; no text below 11px outside the Sky View chart |
| Moon icons | New/full discs fill from `--moon-new-fill` / `--moon-full-fill`; the dark and red themes swap them so the lit disc is the bright one |

## Analytics

Plausible (`public/analytics-init.js` + `src/analytics.ts`). Event names must match goals in the
Plausible dashboard; custom properties need a plan that includes them. Properties are coarse
buckets only: no place names, coordinates or search text. Page URLs sent to Plausible keep only
`utm_*`, `ref` and `source` query parameters. Outbound-link and file-download `url` props
(site-settings events) are reduced to origin + path, minus segments holding a coordinate or `@`.

| Event | Properties | Fired from |
|---|---|---|
| (every pageview and event) | `red_mode` on/off · `units` imperial/metric · `display` browser/installed | `analytics-init.js` `customProperties` |
| `Forecast` | `source`: search, recent, quick_pick, coords, gps, link, history, nearby_result, back_to_origin, past_link, day_arrows, date_picker, next_good_night, ribbon · `when`: past, tonight, 1-3d, 4-7d, 8d+ | `App.tsx` `runQuery`, `ReportCard.tsx` `handleViewDetails` |
| `Forecast failed` | `reason`: geo_denied, geo_unavailable, geo_unsupported, not_found, polar, bad_request, server, network | `App.tsx`, `ReportCard.tsx` |
| `Find Nearby` | `radius` (miles) | `ReportCard.tsx` `handleFindNearby` |
| `Nearby opened` | `rank`: 1-3, 4-10, 11+, summary | `report/Nearby.tsx` |
| `Sky View` | `action`: play, scrub, layer (once per action per mounted view) | `report/skydome/SkyDome.tsx` |
| `Copy link` | none | `report/ShareButton.tsx` `copyLink` |
| `Share` | `to`: share_sheet, email, whatsapp, facebook, reddit, bluesky, x, image | `report/ShareButton.tsx` |

## What the web app does NOT do

Multi-location **trip planning is CLI-only** (`tripbuilder.py`). The `/trip` entry
in the dev-proxy list is vestigial; no SPA code calls it.

## Attribution surface

The footer credits the data sources the SPA renders: Falchi et al. 2016, NASA
VIIRS, Open-Meteo, 7Timer, WAQI, NOAA SWPC, CelesTrak, JPL DE421, NASA SVS, the
HYG database and Stellarium's modern sky culture (CC BY-SA: Sky View stars and
constellation figures), ESO/S. Brunier (CC BY: Milky Way band and deep-sky
images), and OpenStreetMap (ODbL — attribution must stay visible wherever
OSM-derived data appears). Full list:
[docs/ACKNOWLEDGMENTS.md](../../docs/ACKNOWLEDGMENTS.md).
