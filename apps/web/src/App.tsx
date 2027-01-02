import { useState, useRef, useEffect, useLayoutEffect, lazy, Suspense, type FormEvent } from 'react'
import './App.css'
import { LocateFixed, ChevronLeft, ChevronRight, Clock, MapPin, Pencil, ArrowLeft, X, Moon, Sun } from 'lucide-react'
import { ApiRequestError, fetchNight, fetchSuggestions, type NightQuery } from './api'
import { tonightIso, toIsoDate, defaultImperial, availabilityFor } from './format'
import { trackForecast, trackFailure, failReason, type ForecastSource } from './analytics'
import DatePicker from './DatePicker'
import ToolsMenu from './ToolsMenu'
import InstallTip from './InstallTip'
import type { NightReport } from './types'
import { readLocalStorage, writeLocalStorage } from './env'
import { useTheme } from './theme'
import { addOwnSpot, isOwnSpot, nightIsOver, nightAfter, parseOwnSpots, type OwnSpots, type PlaceQuery } from './shareRules'
import { FEATURE_GROUPS } from './content/features'

// ReportCard (and everything it pulls in — report/*, CalendarRangePicker,
// OutlookTelemetryRibbon) only ever renders after a successful /night fetch,
// so it's split into its own chunk to keep it out of the initial bundle that
// gates first paint. `warmReportCard` shares the same module-cache entry as
// the lazy() import below (same specifier), so calling it while the /night
// request is in flight (see runQuery) makes the chunk fetch overlap with the
// API round trip instead of adding visible latency once the report is ready.
const warmReportCard = () => import('./ReportCard')
const ReportCard = lazy(warmReportCard)

type Mode = 'place' | 'coords'

interface HistoryEntry {
  label: string
  mode: Mode
  location?: string
  lat?: string
  lon?: string
}

// Sample locations offered on the empty state and on a not-found error.
// Tuple: [button label, geocoder query, one-line hook].
const SAMPLE_REPORTS: [string, string, string][] = [
  ['Sedona, AZ',         'Sedona, Arizona',                          'Bortle 7. Try the nearby dark sky search from here.'],
  ['Death Valley, CA',   'Death Valley, California',                 'One of the darkest places in the US.'],
  ['Cherry Springs, PA', 'Cherry Springs State Park, Pennsylvania',  'Bortle 2, the best-known dark site in the East.'],
]

// The 0-10 score bands (format.ts scoreBand), shown as a labeled scale on the empty state.
const SCORE_BANDS: [string, string, string][] = [
  ['poor',      'Poor',      '0–4'],
  ['fair',      'Fair',      '4–6'],
  ['good',      'Good',      '6–8'],
  ['excellent', 'Excellent', '8–10'],
]

type PlaceItem =
  | { kind: 'suggestion'; label: string }
  | { kind: 'history'; label: string; entry: HistoryEntry }

interface Origin {
  label: string
  query: NightQuery
}

function sameLocation(a: NightQuery | null, b: NightQuery | null): boolean {
  if (!a || !b) return false
  if (a.location || b.location) return a.location === b.location
  return a.lat === b.lat && a.lon === b.lon
}

// True when the page URL already addresses the same place as `q` (date ignored).
function urlMatchesLocation(q: NightQuery): boolean {
  const p = new URLSearchParams(window.location.search)
  if (q.location) return p.get('q') === q.location
  return !p.get('q') && p.get('lat') !== null && p.get('lon') !== null
    && Number(p.get('lat')) === q.lat && Number(p.get('lon')) === q.lon
}

function hasUrlQuery(): boolean {
  if (typeof window === 'undefined') return false
  const p = new URLSearchParams(window.location.search)
  return !!p.get('q') || !!(p.get('lat') && p.get('lon'))
}

function ReportSkeleton() {
  return (
    <div className="card report-skeleton" role="status">
      <span className="report-skeleton-text">Scoring the night…</span>
      <span className="skel skel-score" aria-hidden="true" />
      <span className="skel skel-line" aria-hidden="true" />
      <span className="skel skel-line skel-short" aria-hidden="true" />
      <span className="skel skel-block" aria-hidden="true" />
    </div>
  )
}

function firstPart(displayName: string): string {
  return displayName.split(',')[0].trim() || displayName
}

const HISTORY_KEY = 'search-history'
const HISTORY_MAX = 12
const OWN_SPOTS_KEY = 'own-locations'

function loadHistory(): HistoryEntry[] {
  try { return JSON.parse(readLocalStorage(HISTORY_KEY) ?? '[]') } catch { return [] }
}
function saveHistory(entries: HistoryEntry[]) {
  writeLocalStorage(HISTORY_KEY, JSON.stringify(entries))
}


export default function App() {
  const [mode, setMode] = useState<Mode>('place')
  const [place, setPlace] = useState('')
  const [lat, setLat] = useState('')
  const [lon, setLon] = useState('')
  // Empty, not tonightIso(): the prerender can't know the visitor's local date,
  // so seeding it here caused a hydration mismatch and full form-section reflow.
  // DatePicker/availability already treat falsy as "not chosen"; the layout
  // effect below fills the real date in synchronously before first paint.
  const [date, setDate] = useState('')
  useLayoutEffect(() => { setDate(d => d || tonightIso()) }, [])
  const [scopeOpen, setScopeOpen] = useState(true)
  // True while the user has the full search form open on top of a shown report.
  const [editing, setEditing] = useState(false)
  // Set by the "expand" controls so the place field is focused only on a user tap.
  const focusOnExpandRef = useRef(false)
  const [imperial, setImperial] = useState<boolean>(defaultImperial)
  const [locating, setLocating] = useState(false)
  const [redMode, setRedMode] = useState<boolean>(() => readLocalStorage('redMode') === '1')
  const { pref: themePref, dark, toggle: toggleTheme } = useTheme()
  const [searchHistory, setSearchHistory] = useState<HistoryEntry[]>(loadHistory)
  const [placeDropdown, setPlaceDropdown] = useState(false)
  const [activeIndex, setActiveIndex] = useState(-1)
  const [suggestions, setSuggestions] = useState<string[]>([])
  const placeInputRef = useRef<HTMLInputElement>(null)
  const latInputRef = useRef<HTMLInputElement>(null)
  const dropdownItemRefs = useRef<(HTMLButtonElement | null)[]>([])
  // The label most recently picked from the dropdown — used to suppress the
  // suggestion fetch that the resulting setPlace() would otherwise trigger.
  const lastPickedRef = useRef<string | null>(null)

  // Red Light (night-vision) mode: toggle a root class that filters the whole
  // app to red so blue/green light doesn't spoil dark adaptation. Persisted.
  useEffect(() => {
    document.documentElement.classList.toggle('red-mode', redMode)
    writeLocalStorage('redMode', redMode ? '1' : '0')
    const link = document.querySelector<HTMLLinkElement>('link[rel="icon"]')
    if (link) {
      const svg = redMode
        ? `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" fill="#000" rx="4"/><rect x="4" y="5" width="14" height="4" fill="none" stroke="#F00" stroke-width="1.5" rx="1"/><rect x="4" y="11" width="20" height="4" fill="#F00" fill-opacity=".4" rx="1"/><rect x="4" y="17" width="10" height="4" fill="#F00" fill-opacity=".7" rx="1"/><rect x="4" y="23" width="24" height="4" fill="#F00" rx="1"/></svg>`
        : `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" fill="#1e1e1e" rx="4"/><rect x="4" y="5" width="14" height="4" fill="#C85656" rx="1"/><rect x="4" y="11" width="20" height="4" fill="#D99B41" rx="1"/><rect x="4" y="17" width="10" height="4" fill="#3A8772" rx="1"/><rect x="4" y="23" width="24" height="4" fill="#5BC0DE" rx="1"/></svg>`
      link.href = `data:image/svg+xml;base64,${btoa(svg)}`
    }
  }, [redMode])

  // Light/dark override (see theme.ts). With no override the CSS follows the
  // device on its own, so neither class is set.
  useEffect(() => {
    const root = document.documentElement
    root.classList.toggle('dark-mode', themePref === 'dark')
    root.classList.toggle('light-mode', themePref === 'light')
  }, [themePref])

  // Installed as a PWA, <meta name="theme-color"> paints the OS status/title
  // bar around the app. The manifest's theme_color is static, so red mode
  // would leave a lit strip of #FAFAF8 above a blacked-out app — exactly the
  // dark-adaptation leak red mode exists to prevent — and a dark theme would
  // sit under a light bar. Read --bg back off the root (the class toggles above
  // have already switched it) so this tracks the token instead of duplicating
  // the hex. index.html ships one tag per color scheme; both get the live value.
  useEffect(() => {
    const bg = getComputedStyle(document.documentElement).getPropertyValue('--bg').trim()
    if (!bg) return
    document.querySelectorAll<HTMLMetaElement>('meta[name="theme-color"]')
      .forEach(m => { m.content = bg })
  }, [redMode, dark])

  // Debounced autocomplete: fetch suggestions as the user types a place name.
  // A 300ms debounce + 3-char minimum keeps the per-keystroke request count (and
  // the AWS Location bill) low; each in-flight request is aborted when superseded.
  useEffect(() => {
    const q = place.trim()
    const ctrl = new AbortController()
    const timer = setTimeout(() => {
      if (mode !== 'place' || q.length < 3 || q === lastPickedRef.current) {
        setSuggestions([])
        return
      }
      fetchSuggestions(q, ctrl.signal)
        .then(setSuggestions)
        .catch(() => { /* aborted or failed — leave existing suggestions */ })
    }, 300)
    return () => { clearTimeout(timer); ctrl.abort() }
  }, [place, mode])

  function toggleUnits(imp: boolean) {
    setImperial(imp)
    writeLocalStorage('units', imp ? 'imperial' : 'si')
  }

  // Lazy-init from the URL so a deep-linked report (?q= or ?lat=&lon=) skips
  // briefly painting the ~2000px marketing empty-state first (was the largest
  // source of real-user CLS). window is undefined during SSR prerender
  // (entry-server.tsx), which must always produce the empty-state, hence the guard.
  const [loading, setLoading] = useState(hasUrlQuery)
  // True until the first deep-link request settles; lets the search card render
  // compact from the first paint so it doesn't collapse (and shift) when the report lands.
  const [booting, setBooting] = useState(hasUrlQuery)
  const [errorState, setErrorState] = useState<{ message: string; notFound: boolean } | null>(null)
  const error = errorState?.message ?? null
  function setError(message: string | null, notFound = false) {
    setErrorState(message ? { message, notFound } : null)
  }
  const [report, setReport] = useState<NightReport | null>(null)
  const [origin, setOrigin] = useState<Origin | null>(null)
  // Query behind the report currently on screen; day shifts and calendar picks
  // derive from this rather than from the (possibly edited) form fields.
  const lastQueryRef = useRef<NightQuery | null>(null)
  // Monotonic request counter: only the most recent runQuery may apply its result.
  const reqRef = useRef(0)
  const [pastLink, setPastLink] = useState(false)
  // The search behind `report`, which the URL can run ahead of while the next one loads.
  const [shown, setShown] = useState<PlaceQuery>({})
  const [ownSpots, setOwnSpots] = useState<OwnSpots>(() => parseOwnSpots(readLocalStorage(OWN_SPOTS_KEY)))
  const ownSpotsRef = useRef(ownSpots)
  const [reportWeather, setReportWeather] = useState(false)
  const [reportTargets, setReportTargets] = useState(false)
  const [reportSatellites, setReportSatellites] = useState(false)

  const { wxForecastUnavailable, satUnavailable, isPastDate } = (() => {
    if (!date) return { wxForecastUnavailable: false, satUnavailable: false, isPastDate: false }
    const { wxUnavail, satUnavail, days } = availabilityFor(date)
    return { wxForecastUnavailable: wxUnavail, satUnavailable: satUnavail, isPastDate: days < 0 }
  })()

  async function runQuery(q: NightQuery, opts: { fromPop?: boolean; keepOrigin?: boolean; source?: ForecastSource } = {}) {
    const id = ++reqRef.current
    const prev = lastQueryRef.current
    const locationChanged = !sameLocation(q, prev)
    setScopeOpen(false)
    setEditing(false)
    setLoading(true)
    setError(null)
    if (!opts.keepOrigin && locationChanged) setOrigin(null)
    warmReportCard() // overlap the ReportCard chunk fetch with the /night request below
    try {
      const r = await fetchNight(q)
      if (id !== reqRef.current) return
      setReport(r)
      lastQueryRef.current = q
      if (opts.source) trackForecast(opts.source, q.date)
      setReportWeather(!!q.weather)
      setReportTargets(!!q.targets)
      setReportSatellites(!!q.satellites)
      setPastLink(opts.source === 'link' && nightIsOver(r, Date.now()))
      setShown({ location: q.location, lat: q.lat, lon: q.lon })
      const entry: HistoryEntry = q.location
        ? { label: r.display_name, mode: 'place', location: q.location }
        : { label: r.display_name, mode: 'coords', lat: String(q.lat), lon: String(q.lon) }
      setSearchHistory(h => {
        const next = [entry, ...h.filter(x => x.label !== entry.label)].slice(0, HISTORY_MAX)
        saveHistory(next)
        return next
      })
      if (!opts.fromPop) {
        const p = new URLSearchParams()
        if (q.location) p.set('q', q.location)
        else { p.set('lat', String(q.lat)); p.set('lon', String(q.lon)) }
        if (q.date) p.set('date', q.date)
        // Kept with the entry too, so a reload knows it when the browser blocks storage.
        const state = isOwnSpot(ownSpotsRef.current, q.lat, q.lon) ? { own: true } : null
        // A new place gets its own history entry; a date change rewrites in place.
        if (urlMatchesLocation(q)) {
          history.replaceState(state, '', '?' + p.toString())
        } else {
          history.pushState(state, '', '?' + p.toString())
          window.scrollTo(0, 0)
        }
      }
    } catch (err) {
      if (id !== reqRef.current) return
      trackFailure(failReason(err))
      if (sameLocation(q, prev)) {
        // Same place, failed refresh: keep the report and snap the date back to it.
        if (prev?.date) setDate(prev.date)
      } else {
        setReport(null)
        lastQueryRef.current = null
      }
      if (err instanceof ApiRequestError) {
        setError(err.message, err.status === 404 || err.message.startsWith('Location not found'))
      } else {
        setError('Could not reach the server. Check your connection and try again.')
      }
    } finally {
      if (id === reqRef.current) {
        setLoading(false)
        setBooting(false)
      }
    }
  }

  // Build the default query for a URL's params (date falls back to tonight).
  function queryFromUrl(): { query: NightQuery; place?: string; lat?: string; lon?: string; date?: string } | null {
    const p = new URLSearchParams(window.location.search)
    const q = p.get('q')
    const la = p.get('lat')
    const lo = p.get('lon')
    const d = p.get('date')
    if (!q && !(la && lo)) return null
    const targetDate = d || tonightIso()
    const { wxUnavail, satUnavail } = availabilityFor(targetDate)
    const query: NightQuery = { date: targetDate, weather: !wxUnavail, targets: true, satellites: !satUnavail }
    if (q) {
      query.location = q
      return { query, place: q, date: d ?? undefined }
    }
    query.lat = Number(la)
    query.lon = Number(lo)
    return { query, lat: la!, lon: lo!, date: d ?? undefined }
  }

  const applyUrlRef = useRef<(fromPop: boolean) => void>(() => {})
  useEffect(() => {
    applyUrlRef.current = (fromPop: boolean) => {
      const parsed = queryFromUrl()
      if (!parsed) {
        // URL has no query: back to the empty state.
        reqRef.current++
        lastQueryRef.current = null
        setReport(null)
        setError(null)
        setOrigin(null)
        setEditing(false)
        setLoading(false)
        setBooting(false)
        return
      }
      if (parsed.date) setDate(parsed.date)
      else setDate(tonightIso())
      if (parsed.place !== undefined) {
        setPlace(parsed.place)
        setMode('place')
      } else {
        setLat(parsed.lat!)
        setLon(parsed.lon!)
        setMode('coords')
        if (history.state?.own) rememberOwnSpot(Number(parsed.lat), Number(parsed.lon))
      }
      runQuery(parsed.query, { fromPop, source: fromPop ? 'history' : 'link' })
    }
  })

  // Initial deep link: reuse the URL's own history entry (no push).
  useEffect(() => { applyUrlRef.current(false) }, [])

  // Browser Back/Forward: re-run whatever the URL now says, without touching history.
  useEffect(() => {
    const onPop = () => applyUrlRef.current(true)
    window.addEventListener('popstate', onPop)
    return () => window.removeEventListener('popstate', onPop)
  }, [])

  // Called as soon as a position arrives, so it holds even if the report then fails. Starts
  // from what is stored now, which another tab may have added to.
  function rememberOwnSpot(la: number, lo: number) {
    const stored = parseOwnSpots(readLocalStorage(OWN_SPOTS_KEY))
    const all = ownSpotsRef.current.reduceRight((list, [a, b]) => addOwnSpot(list, a, b), stored)
    const spots = addOwnSpot(all, la, lo)
    ownSpotsRef.current = spots
    setOwnSpots(spots)
    writeLocalStorage(OWN_SPOTS_KEY, JSON.stringify(spots))
  }

  function useMyLocation() {
    if (!navigator.geolocation) {
      trackFailure('geo_unsupported')
      setError('Geolocation is not supported by your browser.')
      return
    }
    setLocating(true)
    setError(null)
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        const la = pos.coords.latitude.toFixed(5)
        const lo = pos.coords.longitude.toFixed(5)
        rememberOwnSpot(Number(la), Number(lo))
        setLat(la)
        setLon(lo)
        setMode('coords')
        setLocating(false)
        const { wxUnavail, satUnavail } = availabilityFor(date)
        runQuery({ lat: Number(la), lon: Number(lo), date, weather: !wxUnavail, targets: true, satellites: !satUnavail }, { source: 'gps' })
      },
      (geoErr) => {
        trackFailure(geoErr.code === geoErr.PERMISSION_DENIED ? 'geo_denied' : 'geo_unavailable')
        setLocating(false)
        setError('Could not get your location. Check browser permissions.')
      },
      { timeout: 10000 },
    )
  }

  // Fetch `newDate` for the place currently on screen. Falls back to the form
  // fields when no report has been shown yet.
  function goToDate(newDate: string, source: ForecastSource) {
    const base = lastQueryRef.current
    const { wxUnavail, satUnavail } = availabilityFor(newDate)
    const q: NightQuery = { date: newDate, weather: !wxUnavail, targets: true, satellites: !satUnavail }
    if (base) {
      if (base.location) q.location = base.location
      else { q.lat = base.lat; q.lon = base.lon }
    } else if (mode === 'place') {
      if (!place.trim()) return
      q.location = place.trim()
    } else {
      const la = Number(lat), lo = Number(lon)
      if (!lat || !lon || Number.isNaN(la) || Number.isNaN(lo)) return
      q.lat = la
      q.lon = lo
    }
    setDate(newDate)
    runQuery(q, { source })
  }

  function shiftDay(delta: number) {
    const from = lastQueryRef.current?.date || date
    const d = new Date(from + 'T00:00:00')
    d.setDate(d.getDate() + delta)
    goToDate(toIsoDate(d), 'day_arrows')
  }

  // Jump to an alternate location (e.g. a "Find Sky Nearby" result) without losing
  // the currently-viewed date or doing a full page reload. Remembers the place
  // being left so the user can return to it.
  function selectNearbyLocation(la: number, lo: number) {
    const from = lastQueryRef.current
    if (report && from) setOrigin({ label: firstPart(report.display_name), query: from })
    setMode('coords')
    setLat(String(la))
    setLon(String(lo))
    const { wxUnavail, satUnavail } = availabilityFor(date)
    runQuery({ lat: la, lon: lo, date, weather: !wxUnavail, targets: true, satellites: !satUnavail }, { keepOrigin: true, source: 'nearby_result' })
  }

  function backToOrigin() {
    if (!origin) return
    const { query } = origin
    if (query.location) { setMode('place'); setPlace(query.location) }
    else { setMode('coords'); setLat(String(query.lat)); setLon(String(query.lon)) }
    const { wxUnavail, satUnavail } = availabilityFor(date)
    runQuery({ ...query, date, weather: !wxUnavail, targets: true, satellites: !satUnavail }, { source: 'back_to_origin' })
  }

  // Bubble-up target for ReportCard's "View Details" drill-in (a date-only
  // fetch for the same location). Never touches `loading`, so the report
  // stays mounted and Night Timeline/Satellite Ephemeris update in place.
  function handleDateDetail(next: NightReport, nextDate: string) {
    setReport(next)
    setDate(nextDate)
    setPastLink(false)
    if (lastQueryRef.current) lastQueryRef.current = { ...lastQueryRef.current, date: nextDate }
    const p = new URLSearchParams(window.location.search)
    p.set('date', nextDate)
    history.replaceState(history.state, '', '?' + p.toString())
  }

  function selectItem(item: PlaceItem) {
    setPlaceDropdown(false)
    setActiveIndex(-1)
    const { wxUnavail, satUnavail } = availabilityFor(date)
    if (item.kind === 'suggestion') {
      lastPickedRef.current = item.label   // suppress the refetch from setPlace
      setSuggestions([])
      setMode('place')
      setPlace(item.label)
      runQuery({ location: item.label, date, weather: !wxUnavail, targets: true, satellites: !satUnavail }, { source: 'search' })
      return
    }
    const h = item.entry
    setMode(h.mode)
    if (h.mode === 'place') {
      setPlace(h.location!)
      runQuery({ location: h.location!, date, weather: !wxUnavail, targets: true, satellites: !satUnavail }, { source: 'recent' })
    } else {
      setLat(h.lat!)
      setLon(h.lon!)
      runQuery({ lat: Number(h.lat), lon: Number(h.lon), date, weather: !wxUnavail, targets: true, satellites: !satUnavail }, { source: 'recent' })
    }
  }

  function expandSearch() {
    focusOnExpandRef.current = true
    // Editing always opens on place search. A coordinate report keeps its
    // lat/lon in the other tab; the place box starts empty instead of showing
    // an older search.
    if (mode !== 'place') {
      setMode('place')
      setPlace('')
    }
    setEditing(true)
  }

  // Focus the first field after the user expands the compact card (never on load).
  useEffect(() => {
    if (!editing || !focusOnExpandRef.current) return
    focusOnExpandRef.current = false
    ;(placeInputRef.current ?? latInputRef.current)?.focus()
  }, [editing])

  // Initial autofocus for the empty search page; skipped on deep links so a
  // shared report link doesn't pop the mobile keyboard.
  useEffect(() => {
    if (!hasUrlQuery()) placeInputRef.current?.focus()
  }, [])

  function quickSearch(location: string) {
    setMode('place')
    setPlace(location)
    const { wxUnavail, satUnavail } = availabilityFor(date)
    runQuery({ location, date, weather: !wxUnavail, targets: true, satellites: !satUnavail }, { source: 'quick_pick' })
  }

  async function onSubmit(e: FormEvent) {
    e.preventDefault()
    setError(null)

    const q: NightQuery = { date, weather: !wxForecastUnavailable, targets: true, satellites: !satUnavailable }
    if (mode === 'place') {
      if (!place.trim()) {
        setError('Enter a place to search for.')
        return
      }
      q.location = place.trim()
    } else {
      const la = Number(lat)
      const lo = Number(lon)
      if (!lat || !lon || Number.isNaN(la) || Number.isNaN(lo)) {
        setError('Enter both latitude and longitude.')
        return
      }
      if (la < -90 || la > 90 || lo < -180 || lo > 180) {
        setError('Latitude must be −90..90 and longitude −180..180.')
        return
      }
      q.lat = la
      q.lon = lo
    }

    await runQuery(q, { source: mode === 'place' ? 'search' : 'coords' })
  }

  // Compact search card: the report (or a deep-link load) is the focus, the
  // form collapses to one row plus the date controls until the user edits.
  const compact = !editing && (!!report || booting)
  const compactLabel = report?.display_name
    || (mode === 'place' ? place.trim() : (lat && lon ? `${lat}, ${lon}` : ''))
    || 'Loading…'

  // One-shot action (geolocate, then search), so it sits beside the location
  // fields rather than in the mode toggle. The text label shows until a report
  // exists; after that the icon alone is enough.
  const locateBtn = (
    <button
      type="button"
      className={`locate-btn${report ? ' locate-btn--icon' : ''}`}
      onClick={useMyLocation}
      disabled={locating || loading}
      aria-label="Use my location"
      title="Use my location"
    >
      <LocateFixed size={22} strokeWidth={2.25} className="locate-btn-icon" aria-hidden="true" />
      {!report && <span className="locate-btn-label">{locating ? 'Locating…' : 'Use my location'}</span>}
    </button>
  )

  // Day arrows show only before a report exists: after that the report's sticky nav carries them.
  const dateNav = (
    <div className="date-nav-row">
      {!report && !compact && (
        <button type="button" className="day-nav" onClick={() => shiftDay(-1)} disabled={loading || locating} aria-label="Previous day">
          <ChevronLeft size={18} strokeWidth={2.5} />
        </button>
      )}
      <DatePicker
        value={date}
        min="1900-01-01"
        max="2050-12-31"
        onChange={(d) => {
          if (report && lastQueryRef.current) { goToDate(d, 'date_picker') } else { setDate(d); setScopeOpen(true) }
        }}
      />
      {!report && !compact && (
        <button type="button" className="day-nav" onClick={() => shiftDay(1)} disabled={loading || locating} aria-label="Next day">
          <ChevronRight size={18} strokeWidth={2.5} />
        </button>
      )}
    </div>
  )

  const sampleLinks = (
    <div className="es-quickstart-btns">
      {SAMPLE_REPORTS.map(([label, query, hook]) => (
        <a
          key={query}
          className="es-qs-btn"
          href={`/?q=${encodeURIComponent(query)}`}
          onClick={(e) => {
            if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
            e.preventDefault()
            quickSearch(query)
          }}
        >
          <span className="es-qs-name">{label}</span>
          <span className="es-qs-hook">{hook}</span>
        </a>
      ))}
    </div>
  )

  return (
    <div className="app">
      {/* Luminance→red color matrix for Red Light (night-vision) mode. Hidden;
          referenced by `filter: url(#red-night)` on .app when .red-mode is set.
          Maps every pixel to (luma, 0, 0) so no blue/green light is emitted. */}
      <svg className="redmode-svg" aria-hidden="true" focusable="false">
        <filter id="red-night" colorInterpolationFilters="sRGB">
          <feColorMatrix
            type="matrix"
            values="0.2126 0.7152 0.0722 0 0
                    0      0      0      0 0
                    0      0      0      0 0
                    0      0      0      1 0"
          />
        </filter>
      </svg>

      <header className="masthead">
        <h1>
          <span className="masthead-logo" aria-hidden="true">
            <span className="masthead-logo-cell" style={{background:'#C85656', width:'58%'}} />
            <span className="masthead-logo-cell" style={{background:'#D99B41', width:'83%'}} />
            <span className="masthead-logo-cell" style={{background:'#3A8772', width:'42%'}} />
            <span className="masthead-logo-cell" style={{background:'#5BC0DE', width:'100%'}} />
          </span>
          DarkHours
        </h1>
        <nav className="masthead-nav" aria-label="DarkHours sites">
          <ToolsMenu />
          <a href="/dark-sky/">Dark Sky Guides</a>
          <a href="/blog/">Blog</a>
        </nav>
        <div className="masthead-actions">
          <button
            type="button"
            className="theme-toggle"
            onClick={toggleTheme}
            aria-pressed={dark}
            aria-label="Dark theme"
            title={dark ? 'Switch to light theme' : 'Switch to dark theme'}
          >
            {dark
              ? <Sun size={15} strokeWidth={1.8} aria-hidden="true" />
              : <Moon size={15} strokeWidth={1.8} aria-hidden="true" />}
          </button>
          <button
            type="button"
            className={`night-vision-toggle${redMode ? ' active' : ''}`}
            onClick={() => setRedMode(v => !v)}
            aria-pressed={redMode}
            title="Red light to protect your night vision"
          >
            <span className="nv-switch" aria-hidden="true"><span className="nv-thumb" /></span>
            <span>Night vision</span>
          </button>
        </div>
      </header>

      <main>
      <form className={`card query${compact ? ' query-compact' : ''}`} onSubmit={onSubmit}>
        {compact && (
          <>
            <div className="qc-row">
              <button
                type="button"
                className="qc-place"
                onClick={expandSearch}
                aria-expanded={false}
                aria-controls="query-fields"
                title={compactLabel}
              >
                <MapPin size={14} strokeWidth={2} className="qc-place-icon" aria-hidden="true" />
                <span className="qc-place-label">{compactLabel}</span>
              </button>
              <button
                type="button"
                className="qc-edit"
                onClick={expandSearch}
                aria-expanded={false}
                aria-controls="query-fields"
              >
                <Pencil size={12} strokeWidth={2.2} aria-hidden="true" />
                Edit search
              </button>
            </div>
            {dateNav}
          </>
        )}
        {!compact && (
        <div id="query-fields" className="query-fields">
        <div className="location-header">
          <div className="mode-toggle" role="group" aria-label="Location input mode">
            <button
              type="button"
              aria-pressed={mode === 'place'}
              className={mode === 'place' ? 'active' : ''}
              onClick={() => setMode('place')}
            >
              Search a place
            </button>
            <button
              type="button"
              aria-pressed={mode === 'coords'}
              className={mode === 'coords' ? 'active' : ''}
              onClick={() => setMode('coords')}
            >
              Enter coordinates
            </button>
          </div>
        </div>

        {mode === 'place' ? (() => {
          const q = place.trim()
          // While actively typing (≥3 chars) show live geocoder suggestions;
          // otherwise fall back to filtered recent searches.
          const useSuggest = q.length >= 3 && suggestions.length > 0
          const items: PlaceItem[] = useSuggest
            ? suggestions.map(s => ({ kind: 'suggestion' as const, label: s }))
            : searchHistory
                .filter(h => !q || h.label.toLowerCase().includes(q.toLowerCase()))
                .map(h => ({ kind: 'history' as const, label: h.label, entry: h }))
          const showDropdown = placeDropdown && items.length > 0

          return (
          <div
            className="field place-field-wrap"
            onBlur={(e) => {
              if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                setPlaceDropdown(false)
                setActiveIndex(-1)
              }
            }}
          >
            <label htmlFor="place-input" className="field-label">Place</label>
            <div className="place-locate-row">
              {locateBtn}
              <div className="place-input-row">
              <input
                id="place-input"
                ref={placeInputRef}
                type="text"
                placeholder="e.g. Cherry Springs State Park"
                value={place}
                onChange={(e) => { setPlace(e.target.value); setActiveIndex(-1); setPlaceDropdown(true); setScopeOpen(true) }}
                onFocus={() => setPlaceDropdown(true)}
                onKeyDown={(e) => {
                  if (e.key === 'ArrowDown' && showDropdown) {
                    e.preventDefault()
                    setActiveIndex(0)
                    dropdownItemRefs.current[0]?.focus()
                  } else if (e.key === 'Escape') {
                    setPlaceDropdown(false)
                  }
                }}
                maxLength={200}
                autoComplete="off"
                role="combobox"
                aria-expanded={showDropdown}
                aria-haspopup="listbox"
                aria-controls="place-listbox"
                aria-autocomplete="list"
                aria-activedescendant={activeIndex >= 0 ? `place-item-${activeIndex}` : undefined}
                className={place ? 'has-clear' : ''}
              />
              {place && (
                <button
                  type="button"
                  className="place-clear-btn"
                  aria-label="Clear search"
                  tabIndex={-1}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => {
                    setPlace('')
                    setActiveIndex(-1)
                    placeInputRef.current?.focus()
                  }}
                >
                  <X size={13} strokeWidth={2.5} />
                </button>
              )}
              </div>
            </div>
            {showDropdown && (
              <div
                id="place-listbox"
                className="place-dropdown"
                role="listbox"
                aria-label={useSuggest ? 'Place suggestions' : 'Recent searches'}
              >
                {items.map((item, i) => (
                  <button
                    key={`${item.kind}-${i}`}
                    id={`place-item-${i}`}
                    ref={(el) => { dropdownItemRefs.current[i] = el }}
                    type="button"
                    className="place-dropdown-item"
                    role="option"
                    aria-selected={activeIndex === i}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => selectItem(item)}
                    onKeyDown={(e) => {
                      if (e.key === 'ArrowDown') {
                        e.preventDefault()
                        const next = i + 1
                        if (next < items.length) {
                          setActiveIndex(next)
                          dropdownItemRefs.current[next]?.focus()
                        }
                      } else if (e.key === 'ArrowUp') {
                        e.preventDefault()
                        if (i === 0) {
                          setActiveIndex(-1)
                          placeInputRef.current?.focus()
                        } else {
                          setActiveIndex(i - 1)
                          dropdownItemRefs.current[i - 1]?.focus()
                        }
                      } else if (e.key === 'Escape') {
                        setPlaceDropdown(false)
                        setActiveIndex(-1)
                        placeInputRef.current?.focus()
                      } else if (e.key === 'Enter') {
                        e.preventDefault()
                        selectItem(item)
                      }
                    }}
                  >
                    {item.kind === 'suggestion'
                      ? <MapPin size={12} strokeWidth={2} className="place-dropdown-icon" />
                      : <Clock size={12} strokeWidth={2} className="place-dropdown-icon" />}
                    <span className="place-dropdown-label">{item.label}</span>
                  </button>
                ))}
              </div>
            )}
          </div>
          )
        })() : (
          <div className="coords">
            {locateBtn}
            <label className="field">
              <span>Latitude</span>
              <input
                ref={latInputRef}
                type="number"
                step="any"
                placeholder="40.7"
                value={lat}
                onChange={(e) => { setLat(e.target.value); setScopeOpen(true) }}
              />
            </label>
            <label className="field">
              <span>Longitude</span>
              <input
                type="number"
                step="any"
                placeholder="-74.0"
                value={lon}
                onChange={(e) => { setLon(e.target.value); setScopeOpen(true) }}
              />
            </label>
          </div>
        )}

        <div className="field">
          <label htmlFor="dp-trigger" className="field-label">Date</label>
          {dateNav}
        </div>

        <div className="scope-row">
          {/* Expanded by default so the system's assumptions are visible before the
              user commits to a search; collapses once a query actually fires
              (see runQuery) and re-expands when the query target — date or
              place/coords — changes, keeping the availability diagnostic reachable
              without permanently cluttering the form. */}
          <details className="scope-details" open={scopeOpen} onToggle={(e) => setScopeOpen(e.currentTarget.open)}>
            <summary className="scope-summary">
              Report scope
              {(wxForecastUnavailable || satUnavailable) && (
                <span className="scope-diag">
                  {': '}
                  {[
                    wxForecastUnavailable ? 'weather out of range' : null,
                    satUnavailable ? (isPastDate ? 'satellites past date' : 'satellites out of range') : null,
                  ].filter(Boolean).join(' · ')}
                </span>
              )}
            </summary>
            <div className="scope-grid">
              <span className="scope-item">Lunar</span>
              {wxForecastUnavailable
                ? <span className="scope-item scope-dim">Weather<span className="scope-diag"> · Out of range</span></span>
                : <span className="scope-item">Weather</span>
              }
              <span className="scope-item">Targets &amp; Milky Way</span>
              <span className="scope-item">Aurora</span>
              <span className="scope-item">Meteor Showers</span>
              {wxForecastUnavailable
                ? <span className="scope-item scope-dim">Clear Dark Hours<span className="scope-diag"> · Out of range</span></span>
                : <span className="scope-item">Clear Dark Hours</span>
              }
              <span className="scope-item">Sky &amp; Horizon Glow</span>
              {satUnavailable
                ? <span className="scope-item scope-dim">Satellites<span className="scope-diag"> · {isPastDate ? 'Past date' : 'Out of range'}</span></span>
                : <span className="scope-item">Satellites</span>
              }
            </div>
          </details>
        </div>

        <button type="submit" className="submit" disabled={loading}>
          {loading ? 'Scoring…' : 'Score the night'}
        </button>
        {report && (
          <button
            type="button"
            className="qc-collapse"
            onClick={() => setEditing(false)}
            aria-expanded={true}
            aria-controls="query-fields"
          >
            Hide search
          </button>
        )}
        </div>
        )}
      </form>

      {error && (
        <div className="card error" role="alert">
          <p className="error-msg">{error}</p>
          {errorState?.notFound && (
            <div className="error-help">
              <p>
                Check the spelling, add a state or country, or{' '}
                <button
                  type="button"
                  className="error-link"
                  onClick={() => { setMode('coords'); setError(null); setEditing(true) }}
                >
                  switch to coordinates
                </button>
                . Or try a sample report:
              </p>
              {sampleLinks}
            </div>
          )}
        </div>
      )}
      {!report && !loading && !error && (
        <div className="card empty-state">
          <div className="es-copy">
            <p className="es-headline">A night sky planner for landscape astrophotography.</p>
            <p className="es-body">
              See how good the night will be, and what's up in the sky.
              DarkHours is free, open source, and will never require an email address.
            </p>
          </div>

          <div className="es-quickstart">
            <span className="es-quickstart-label">Try a sample report</span>
            {sampleLinks}
          </div>

          <InstallTip />

          <div className="es-scale">
            <p className="es-scale-caption">Every report starts with a score for the night, from 0 to 10.</p>
            <div className="es-scale-bands">
              {SCORE_BANDS.map(([band, label, range]) => (
                <div key={band} className={`es-scale-band es-scale-${band}`}>
                  <span className="es-scale-label">{label}</span>
                  <span className="es-scale-range">{range}</span>
                </div>
              ))}
            </div>
          </div>

          <div className="es-divider" />

          <h2 className="es-caps-label">What's in a report</h2>

          <div className="es-groups">
            {FEATURE_GROUPS.map((g, i) => {
              const group = (
                <section key={g.title} className="es-group">
                  <h3 className="es-group-title">{g.title}</h3>
                  {g.items.map(([k, v]) => (
                    <div key={k} className="es-cap">
                      <h4 className="es-cap-k">{k}</h4>
                      <p className="es-cap-v">{v}</p>
                    </div>
                  ))}
                </section>
              )
              // The last (shortest) column also carries the "Also included" list.
              if (i < FEATURE_GROUPS.length - 1) return group
              return (
                <div key={g.title} className="es-group-stack">
                  {group}
                  <section className="es-group">
                    <h3 className="es-group-title">Also included</h3>
                    <p className="es-cap-v">
                      Bortle class, SQM, seeing and transparency forecasts, and a red night-vision mode to help keep your dark adaptation when using it at night.
                    </p>
                  </section>
                </div>
              )
            })}
          </div>

          <div className="es-divider" />

          <h2 className="es-caps-label">Common questions</h2>

          <div className="es-faq">
            <div className="es-faq-item">
              <h3 className="es-faq-q">What is Bortle class?</h3>
              <p className="es-faq-a">
                It's a 1 to 9 scale for how dark the sky is. 1 is about as dark as it gets on Earth, and 9 is a
                city center. DarkHours estimates it for your exact spot from satellite light pollution data.{' '}
                <a href="https://en.wikipedia.org/wiki/Bortle_scale" target="_blank" rel="noreferrer">Wikipedia</a> has more.
              </p>
            </div>
            <div className="es-faq-item">
              <h3 className="es-faq-q">How is the night score calculated?</h3>
              <p className="es-faq-a">
                Weather counts for 40%, moonlight and dark hours 25% each, and light pollution 10%. They're
                combined with a geometric mean instead of an average, so one bad factor pulls the whole score
                down. And if the weather scores under 4, the night can't score higher than the weather does.
              </p>
            </div>
            <div className="es-faq-item">
              <h3 className="es-faq-q">Where does the weather come from?</h3>
              <p className="es-faq-a">
                Open-Meteo for the forecast, 7Timer for seeing and transparency. Strong gusts, rain, and low
                visibility count against an hour. Dew only a little.
              </p>
            </div>
            <div className="es-faq-item">
              <h3 className="es-faq-q">How does it find dark spots nearby?</h3>
              <p className="es-faq-a">
                It looks for the darkest spots within your search radius, then keeps the ones on public land next
                to a parking lot, viewpoint, campsite, or rest area. Each result shows drive time and road
                distance, and warns you about unpaved roads.
              </p>
            </div>
            <div className="es-faq-item">
              <h3 className="es-faq-q">Why only these targets?</h3>
              <p className="es-faq-a">
                DarkHours is meant for wide-angle landscape shots, so it skips anything too small or faint to show
                up with a camera lens. The 63 targets are things like Andromeda, the Pleiades, and the Milky Way.
              </p>
            </div>
          </div>

        </div>
      )}
      {!report && loading && <ReportSkeleton />}
      {origin && report && (
        <button type="button" className="origin-back" onClick={backToOrigin} disabled={loading}>
          <ArrowLeft size={14} strokeWidth={2.2} aria-hidden="true" />
          Back to {origin.label}
        </button>
      )}
      {pastLink && report && (
        <p className="past-link" role="status">
          This night has passed.
          <button type="button" onClick={() => goToDate(nightAfter(report.date, report.tz_name, Date.now()), 'past_link')} disabled={loading}>See tonight</button>
        </p>
      )}
      {report && (
        <div className={`report-wrap${loading ? ' is-refreshing' : ''}`} aria-busy={loading}>
          <Suspense fallback={<ReportSkeleton />}>
            <ReportCard
              key={`${report.lat},${report.lon}`}
              report={report}
              showWeather={reportWeather}
              showTargets={reportTargets}
              showSatellites={reportSatellites}
              imperial={imperial}
              onToggleUnits={toggleUnits}
              onDateDetail={handleDateDetail}
              onSelectLocation={selectNearbyLocation}
              onShiftDay={shiftDay}
              busy={loading}
              redMode={redMode}
              query={shown}
              ownLocation={isOwnSpot(ownSpots, shown.lat, shown.lon)}
            />
          </Suspense>
        </div>
      )}
      </main>

      {/* Hidden only while the first report is loading: it is the last element on
          the page, so it would otherwise sit at its short "waiting" position and
          jump once the report renders. Stays put during refetches. */}
      {!(loading && !report) && (
      <footer className="colophon">
        <div className="colophon-label">Data</div>
        <div className="colophon-sources">
          Light pollution:{' '}
          <a href="https://doi.org/10.5880/GFZ.1.4.2016.001" target="_blank" rel="noreferrer">Falchi et al. 2016</a>
          {' / '}
          <a href="https://www2.lightpollutionmap.info" target="_blank" rel="noreferrer">VIIRS Black Marble 2025</a>
          {' · '}Weather:{' '}
          <a href="https://open-meteo.com" target="_blank" rel="noreferrer">Open-Meteo</a>
          {' / '}
          <a href="https://github.com/Yeqzids/7timer-issues/wiki" target="_blank" rel="noreferrer">7Timer</a>
          {' · '}Live haze:{' '}
          <a href="https://waqi.info" target="_blank" rel="noreferrer">World Air Quality Index Project</a>
          {' · '}Aurora:{' '}
          <a href="https://www.swpc.noaa.gov/" target="_blank" rel="noreferrer">NOAA SWPC</a>
          <br />
          Satellites:{' '}
          <a href="https://celestrak.org" target="_blank" rel="noreferrer">CelesTrak</a>
          {' · '}Ephemeris:{' '}
          <a href="https://ssd.jpl.nasa.gov/" target="_blank" rel="noreferrer">NASA/JPL DE421</a>
          {' · '}Moon imagery:{' '}
          <a href="https://svs.gsfc.nasa.gov/4874" target="_blank" rel="noreferrer">NASA SVS</a>
          <br />
          Sky View stars &amp; constellations:{' '}
          <a href="https://github.com/astronexus/HYG-Database" target="_blank" rel="noreferrer">HYG Database</a>
          {' / '}
          <a href="https://github.com/Stellarium/stellarium/tree/master/skycultures/modern" target="_blank" rel="noreferrer">Stellarium</a>
          {' (CC BY-SA)'}
          {' · '}Milky Way &amp; deep-sky images:{' '}
          <a href="https://www.eso.org/public/images/eso0932a/" target="_blank" rel="noreferrer">ESO/S. Brunier</a>
          {' (CC BY)'}
          <br />
          Nearby places:{' '}
          <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noreferrer">© OpenStreetMap contributors</a>
          {' (ODbL)'}
          {' · '}Lakes:{' '}
          <a href="https://www.hydrosheds.org/products/hydrolakes" target="_blank" rel="noreferrer">HydroLAKES</a>
          {' (CC BY)'}
        </div>

        <p className="colophon-tagline">
          DarkHours is made by{' '}
          <a href="/blog/about/" target="_blank" rel="noreferrer">Miguel Beher</a>
          {' '}and is{' '}
          <a href="https://github.com/mbeher2200/DarkHours" target="_blank" rel="noreferrer">open source</a>.
        </p>

        <p className="colophon-legal">
          © 2026 DarkHours contributors. Released under the{' '}
          <a href="https://github.com/mbeher2200/DarkHours/blob/main/LICENSE" target="_blank" rel="noreferrer">MIT License</a>.
          {' '}<a href="/privacy.html">Privacy</a>.
        </p>
      </footer>
      )}
    </div>
  )
}
