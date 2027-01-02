// What a shared night's link and text say, and where they can be sent.
// Import-free so tests/test_web_share.py can run it under plain Node.

export interface PlaceQuery { location?: string; lat?: number; lon?: number }

export interface ShareInput {
  query: PlaceQuery        // the search behind the report on screen
  origin: string
  place: string
  date: string             // the night, YYYY-MM-DD
  score: number | null     // null when weather is not in the score
  label: string            // score band, e.g. "Good"
  weather: number | null   // 0-10
  moon: number             // percent lit
  waning: boolean
  dark: number             // hours, without cloudy ones when there is a forecast
  bortle: number | null
  generated: string        // ISO time the report's numbers are from
  today: string            // YYYY-MM-DD
  approximate: boolean     // the coordinates are the visitor's own position
}

// Two decimals is about 1 km, enough for the forecast and not a street address.
function approx(v: number): number {
  return Number(v.toFixed(2)) + 0   // + 0: no -0
}

// The coordinates that go in the link, rounded when they are the visitor's own.
function sharedCoords(s: ShareInput): [number, number] | null {
  const { location, lat, lon } = s.query
  if (location || lat === undefined || lon === undefined) return null
  return s.approximate ? [approx(lat), approx(lon)] : [lat, lon]
}

// A place without a name is shown by its coordinates, so those are rounded with the link's.
function placeName(s: ShareInput): string {
  const c = sharedCoords(s)
  return s.approximate && c && s.place.includes('°') ? `${c[0].toFixed(2)}°, ${c[1].toFixed(2)}°` : s.place
}

// The report's numbers for the preview: score, weather, moon (negative while waning), dark
// hours, Bortle class, and the UTC time they are from. Read by apps/api/share.py parse_snapshot().
function snapshot(s: ShareInput): string {
  const n = (v: number | null, digits = 1) => v === null ? '' : String(Number(v.toFixed(digits)))
  return [n(s.score), n(s.score === null ? null : s.weather), n(s.waning ? -s.moon : s.moon, 0), n(Math.round(s.dark * 60) / 60, 3),
    n(s.bortle, 0), new Date(s.generated).toISOString().replace(/[-:]/g, '').slice(0, 13)].join('_')
}

function shareQuery(s: ShareInput): URLSearchParams {
  const p = new URLSearchParams()
  const c = sharedCoords(s)
  if (s.query.location) p.set('q', s.query.location)
  else if (c) { p.set('lat', String(c[0])); p.set('lon', String(c[1])) }
  p.set('date', s.date)
  p.set('s', snapshot(s))
  return p
}

// The /share page carries the link preview and then opens the app.
export function shareUrl(s: ShareInput): string {
  return `${s.origin}/share?${shareQuery(s)}`
}

export function shareImageUrl(s: ShareInput): string {
  return `${s.origin}/share-card.jpg?${shareQuery(s)}`
}

function night(s: ShareInput): string {
  const [y, m, d] = s.date.split('-').map(Number)
  const day = new Date(Date.UTC(y, m - 1, d)).toLocaleDateString('en-US', {
    weekday: 'short', month: 'short', day: 'numeric', timeZone: 'UTC',
    ...(s.date.slice(0, 4) === s.today.slice(0, 4) ? {} : { year: 'numeric' }),
  })
  return `${placeName(s)}, ${day}`
}

// One line, for a subject or a post title.
export function shareTitle(s: ShareInput): string {
  const score = s.score === null ? '' : `: ${s.score.toFixed(1)}/10, ${s.label}`
  return `${night(s)}${score} | DarkHours`
}

// The message above the link, for apps that show text.
export function shareText(s: ShareInput): string {
  const minutes = Math.round(s.dark * 60)
  const sky = s.score === null ? 'moonless' : 'moonless and clear'   // no forecast, no "clear"
  const dark = minutes ? `${Math.floor(minutes / 60)}h ${minutes % 60}m ${sky}` : `no ${sky} hours`
  return [
    night(s),
    ...(s.score === null ? [] : [`Night sky score: ${s.score.toFixed(1)}/10, ${s.label}`]),
    `Moon ${Math.round(s.moon)}% lit, ${dark}${s.bortle === null ? '' : `, Bortle ${s.bortle}`}`,
    'From DarkHours, the night sky planner',
  ].join('\n')
}

export interface ShareTarget { id: string; name: string; href: string }

// Plain links: nothing loads from these services until one is clicked.
export function shareTargets(url: string, title: string, text: string): ShareTarget[] {
  const u = encodeURIComponent(url), t = encodeURIComponent(title)
  const both = encodeURIComponent(`${text}\n\n${url}`)
  return [
    { id: 'email', name: 'Email', href: `mailto:?subject=${t}&body=${both}` },
    { id: 'whatsapp', name: 'WhatsApp', href: `https://wa.me/?text=${both}` },
    { id: 'facebook', name: 'Facebook', href: `https://www.facebook.com/sharer/sharer.php?u=${u}` },
    { id: 'reddit', name: 'Reddit', href: `https://www.reddit.com/submit?url=${u}&title=${t}` },
    { id: 'bluesky', name: 'Bluesky', href: `https://bsky.app/intent/compose?text=${both}` },
    { id: 'x', name: 'X', href: `https://x.com/intent/post?text=${t}&url=${u}` },
  ]
}

// A phone or tablet opens its own share sheet; a computer gets the menu.
export function usesShareSheet(hasShare: boolean, coarsePointer: boolean): boolean {
  return hasShare && coarsePointer
}

// What the Share menu says about the location in the link, if anything. `street` is the
// server's answer to whether the search was a street address.
export function locationNote(query: PlaceQuery, approximate: boolean, street: boolean): string | null {
  if (query.location) return street ? 'This looks like a street address. Anyone with the link can see it.' : null
  if (query.lat === undefined) return null
  return approximate ? 'This link uses your approximate location.' : 'This link includes an exact location.'
}

// The same for a phone, shown beside the Share button because its share sheet cannot carry
// a note. An approximate location needs no warning before the tap.
export function pageNote(query: PlaceQuery, approximate: boolean, street: boolean): string | null {
  if (query.location) return street ? 'Sharing includes this street address.' : null
  return query.lat === undefined || approximate ? null : 'Sharing includes this exact location.'
}

// "Use my location" results, kept apart from recent searches so that nothing searched
// later can drop one. [lat, lon] pairs, newest first.
export type OwnSpots = [number, number][]
const OWN_MAX = 50

export function addOwnSpot(spots: OwnSpots, lat: number, lon: number): OwnSpots {
  return isOwnSpot(spots, lat, lon) ? spots : [[lat, lon] as [number, number], ...spots].slice(0, OWN_MAX)
}

// Within about 1 km of one, because each reading differs by a few meters.
export function isOwnSpot(spots: OwnSpots, lat?: number, lon?: number): boolean {
  if (lat === undefined || lon === undefined) return false
  const width = Math.max(Math.cos(lat * Math.PI / 180), 0.01)
  return spots.some(([a, b]) => Math.hypot(a - lat, (b - lon) * width) < 0.01)
}

export function parseOwnSpots(saved: string | null): OwnSpots {
  try {
    const v: unknown = JSON.parse(saved ?? '[]')
    return Array.isArray(v) ? v.filter((p): p is [number, number] =>
      Array.isArray(p) && p.length === 2 && p.every(n => typeof n === 'number')) : []
  } catch { return [] }
}

// Tonight's date at a place. Before 6 AM it is still the night before, as in tonightIso().
export function tonightAt(timeZone: string, now: number): string {
  return new Intl.DateTimeFormat('en-CA', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit' })
    .format(now - 6 * 3_600_000)
}

// The night "See tonight" opens: after sunrise but before 6 AM, tonight is the next date.
export function nightAfter(date: string, timeZone: string, now: number): string {
  const tonight = tonightAt(timeZone, now)
  if (tonight > date) return tonight
  return new Date(Date.parse(date + 'T00:00:00Z') + 86_400_000).toISOString().slice(0, 10)
}

// Whether a night is over where it happens, whatever the viewer's clock says.
export function nightIsOver(night: { date: string; sunrise: string | null; tz_name: string }, now: number): boolean {
  return night.sunrise ? now > Date.parse(night.sunrise) : night.date < tonightAt(night.tz_name, now)
}
