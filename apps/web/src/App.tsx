import { useState, useRef, useEffect, useLayoutEffect, lazy, Suspense, type FormEvent } from 'react'
import './App.css'
import { LocateFixed, ChevronLeft, ChevronRight, Clock, MapPin, Pencil, ArrowLeft, X } from 'lucide-react'
import { ApiRequestError, fetchNight, fetchSuggestions, type NightQuery } from './api'
import { tonightIso, toIsoDate, defaultImperial, availabilityFor } from './format'
import DatePicker from './DatePicker'
import type { NightReport } from './types'
import { readLocalStorage } from './env'
import { FEATURES } from './content/features'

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
  ['Sedona, AZ',         'Sedona, Arizona',                          'Bortle 7 suburb — the dark-sky finder at work'],
  ['Death Valley, CA',   'Death Valley, California',                 'Bortle 1 — pristine desert benchmark'],
  ['Cherry Springs, PA', 'Cherry Springs State Park, Pennsylvania',  'Bortle 2 — the East Coast classic'],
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

function loadHistory(): HistoryEntry[] {
  try { return JSON.parse(readLocalStorage(HISTORY_KEY) ?? '[]') } catch { return [] }
}
function saveHistory(entries: HistoryEntry[]) {
  localStorage.setItem(HISTORY_KEY, JSON.stringify(entries))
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
    localStorage.setItem('redMode', redMode ? '1' : '0')
    const link = document.querySelector<HTMLLinkElement>('link[rel="icon"]')
    if (link) {
      const svg = redMode
        ? `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" fill="#000" rx="4"/><rect x="4" y="5" width="14" height="4" fill="none" stroke="#F00" stroke-width="1.5" rx="1"/><rect x="4" y="11" width="20" height="4" fill="#F00" fill-opacity=".4" rx="1"/><rect x="4" y="17" width="10" height="4" fill="#F00" fill-opacity=".7" rx="1"/><rect x="4" y="23" width="24" height="4" fill="#F00" rx="1"/></svg>`
        : `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" fill="#1e1e1e" rx="4"/><rect x="4" y="5" width="14" height="4" fill="#C85656" rx="1"/><rect x="4" y="11" width="20" height="4" fill="#D99B41" rx="1"/><rect x="4" y="17" width="10" height="4" fill="#3A8772" rx="1"/><rect x="4" y="23" width="24" height="4" fill="#5BC0DE" rx="1"/></svg>`
      link.href = `data:image/svg+xml;base64,${btoa(svg)}`
    }
    // Installed as a PWA, <meta name="theme-color"> paints the OS status/title
    // bar around the app. The manifest's theme_color is static, so red mode
    // would leave a lit strip of #E8EAEE above a blacked-out app — exactly the
    // dark-adaptation leak red mode exists to prevent. Read --bg back off the
    // root (the class toggle above has already switched it) so this tracks the
    // token instead of duplicating the hex.
    const themeColor = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')
    if (themeColor) {
      themeColor.content = getComputedStyle(document.documentElement)
        .getPropertyValue('--bg').trim() || themeColor.content
    }
  }, [redMode])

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
    localStorage.setItem('units', imp ? 'imperial' : 'si')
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
  const [reportWeather, setReportWeather] = useState(false)
  const [reportTargets, setReportTargets] = useState(false)
  const [reportSatellites, setReportSatellites] = useState(false)

  const { wxForecastUnavailable, satUnavailable, isPastDate } = (() => {
    if (!date) return { wxForecastUnavailable: false, satUnavailable: false, isPastDate: false }
    const { wxUnavail, satUnavail, days } = availabilityFor(date)
    return { wxForecastUnavailable: wxUnavail, satUnavailable: satUnavail, isPastDate: days < 0 }
  })()

  async function runQuery(q: NightQuery, opts: { fromPop?: boolean; keepOrigin?: boolean } = {}) {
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
      setReportWeather(!!q.weather)
      setReportTargets(!!q.targets)
      setReportSatellites(!!q.satellites)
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
        // A new place gets its own history entry; a date change rewrites in place.
        if (urlMatchesLocation(q)) {
          history.replaceState(null, '', '?' + p.toString())
        } else {
          history.pushState(null, '', '?' + p.toString())
          window.scrollTo(0, 0)
        }
      }
    } catch (err) {
      if (id !== reqRef.current) return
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
      }
      runQuery(parsed.query, { fromPop })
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

  function useMyLocation() {
    if (!navigator.geolocation) {
      setError('Geolocation is not supported by your browser.')
      return
    }
    setLocating(true)
    setError(null)
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        const la = pos.coords.latitude.toFixed(5)
        const lo = pos.coords.longitude.toFixed(5)
        setLat(la)
        setLon(lo)
        setMode('coords')
        setLocating(false)
        const { wxUnavail, satUnavail } = availabilityFor(date)
        runQuery({ lat: Number(la), lon: Number(lo), date, weather: !wxUnavail, targets: true, satellites: !satUnavail })
      },
      () => {
        setLocating(false)
        setError('Could not get your location. Check browser permissions.')
      },
      { timeout: 10000 },
    )
  }

  // Fetch `newDate` for the place currently on screen. Falls back to the form
  // fields when no report has been shown yet.
  function goToDate(newDate: string) {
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
    runQuery(q)
  }

  function shiftDay(delta: number) {
    const from = lastQueryRef.current?.date || date
    const d = new Date(from + 'T00:00:00')
    d.setDate(d.getDate() + delta)
    goToDate(toIsoDate(d))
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
    runQuery({ lat: la, lon: lo, date, weather: !wxUnavail, targets: true, satellites: !satUnavail }, { keepOrigin: true })
  }

  function backToOrigin() {
    if (!origin) return
    const { query } = origin
    if (query.location) { setMode('place'); setPlace(query.location) }
    else { setMode('coords'); setLat(String(query.lat)); setLon(String(query.lon)) }
    const { wxUnavail, satUnavail } = availabilityFor(date)
    runQuery({ ...query, date, weather: !wxUnavail, targets: true, satellites: !satUnavail })
  }

  // Bubble-up target for ReportCard's "View Details" drill-in (a date-only
  // fetch for the same location). Never touches `loading`, so the report
  // stays mounted and Night Timeline/Satellite Ephemeris update in place.
  function handleDateDetail(next: NightReport, nextDate: string) {
    setReport(next)
    setDate(nextDate)
    if (lastQueryRef.current) lastQueryRef.current = { ...lastQueryRef.current, date: nextDate }
    const p = new URLSearchParams(window.location.search)
    p.set('date', nextDate)
    history.replaceState(null, '', '?' + p.toString())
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
      runQuery({ location: item.label, date, weather: !wxUnavail, targets: true, satellites: !satUnavail })
      return
    }
    const h = item.entry
    setMode(h.mode)
    if (h.mode === 'place') {
      setPlace(h.location!)
      runQuery({ location: h.location!, date, weather: !wxUnavail, targets: true, satellites: !satUnavail })
    } else {
      setLat(h.lat!)
      setLon(h.lon!)
      runQuery({ lat: Number(h.lat), lon: Number(h.lon), date, weather: !wxUnavail, targets: true, satellites: !satUnavail })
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
    runQuery({ location, date, weather: !wxUnavail, targets: true, satellites: !satUnavail })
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

    await runQuery(q)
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
          if (report && lastQueryRef.current) { goToDate(d) } else { setDate(d); setScopeOpen(true) }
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
        <button
          type="button"
          className={`night-vision-toggle${redMode ? ' active' : ''}`}
          onClick={() => setRedMode(v => !v)}
          aria-pressed={redMode}
          title="Red light mode — night vision"
        >
          <span className="nv-switch" aria-hidden="true"><span className="nv-thumb" /></span>
          <span>Night vision</span>
        </button>

        <h1>
          <span className="masthead-logo" aria-hidden="true">
            <span className="masthead-logo-cell" style={{background:'#C85656', width:'14px'}} />
            <span className="masthead-logo-cell" style={{background:'#D99B41', width:'20px'}} />
            <span className="masthead-logo-cell" style={{background:'#3A8772', width:'10px'}} />
            <span className="masthead-logo-cell" style={{background:'#5BC0DE', width:'24px'}} />
          </span>
          DarkHours
        </h1>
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
                  {' — '}
                  {[
                    wxForecastUnavailable ? 'weather out of range' : null,
                    satUnavailable ? (isPastDate ? 'satellites past date' : 'satellites out of range') : null,
                  ].filter(Boolean).join(' · ')}
                </span>
              )}
            </summary>
            <div className="scope-grid">
              <span className="scope-item"><span className="scope-brk">[■]</span>Lunar</span>
              {wxForecastUnavailable
                ? <span className="scope-item scope-dim"><span className="scope-brk">[ ]</span>Weather<span className="scope-diag"> · Out of range</span></span>
                : <span className="scope-item"><span className="scope-brk">[■]</span>Weather</span>
              }
              <span className="scope-item"><span className="scope-brk">[■]</span>Targets &amp; Milky Way</span>
              <span className="scope-item"><span className="scope-brk">[■]</span>Space Weather Events</span>
              <span className="scope-item"><span className="scope-brk">[■]</span>Meteor Showers</span>
              {wxForecastUnavailable
                ? <span className="scope-item scope-dim"><span className="scope-brk">[ ]</span>Clear Dark Hours<span className="scope-diag"> · Out of range</span></span>
                : <span className="scope-item"><span className="scope-brk">[■]</span>Clear Dark Hours</span>
              }
              <span className="scope-item"><span className="scope-brk">[■]</span>Sky &amp; Horizon Glow</span>
              {satUnavailable
                ? <span className="scope-item scope-dim"><span className="scope-brk">[ ]</span>Satellites<span className="scope-diag"> · {isPastDate ? 'Past date' : 'Out of range'}</span></span>
                : <span className="scope-item"><span className="scope-brk">[■]</span>Satellites</span>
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
            <p className="es-headline">Built for landscape astrophotography. Not for subscriptions.</p>
            <p className="es-body">
              Most of us only get a handful of clear, dark hours each month to do what we love.{' '}
              <a href="/blog/my-astrophotography-origin-story-and-a-new-app/" target="_blank" rel="noreferrer">
                I built DarkHours because I needed a highly precise predictive tool for my own landscape astrophotography
              </a>
              . It's open-source, free, and designed to help make the most of every dark hour.
            </p>
          </div>

          <div className="es-score-scale">
            <div className="es-score-bar" />
          </div>

          <h2 className="es-caps-label">Features</h2>

          <div className="es-caps">
            {FEATURES.map(([k, v]) => (
              <div key={k} className="es-cap">
                <h3 className="es-cap-k">{k}</h3>
                <span className="es-cap-v">{v}</span>
              </div>
            ))}
          </div>

          <div className="es-caps-more">
            <span className="es-cap-k es-caps-more-label">Plus the fundamentals:</span>
            <p className="es-caps-more-body">
              Bortle class & SQM analysis, clear weather dark hours calculations, seeing & transparency forecasts, and cloud layers by altitude. Also a one-tap red night-vision mode for checking the forecast at 2 AM without losing your dark adaptation. Every metric sourced and time-stamped. Free, open-source, no account required.
            </p>
          </div>

          <div className="es-divider" />

          <h2 className="es-caps-label">Common questions</h2>

          <div className="es-faq">
            <div className="es-faq-item">
              <h3 className="es-faq-q">What is Bortle class?</h3>
              <p className="es-faq-a">
                The Bortle scale rates night sky darkness from 1 (the darkest skies on Earth) to 9 (inner-city glow).
                DarkHours calculates it from measured light pollution data at your exact coordinates. Read more on{' '}
                <a href="https://en.wikipedia.org/wiki/Bortle_scale" target="_blank" rel="noreferrer">Wikipedia</a>.
              </p>
            </div>
            <div className="es-faq-item">
              <h3 className="es-faq-q">Why a geometric mean instead of an average for the Night Quality Score?</h3>
              <p className="es-faq-a">
                A plain average lets three good numbers hide one dealbreaker: a night with perfect moonlight and
                clear skies could still score well despite crushing light pollution. A geometric mean can't hide it:
                one bad factor drags the whole score down, the same way a cloudy night ruins a shoot regardless of
                how dark it is otherwise.
              </p>
            </div>
            <div className="es-faq-item">
              <h3 className="es-faq-q">How accurate is the moonlight model?</h3>
              <p className="es-faq-a">
                DarkHours uses a published astronomical model instead of just checking whether the moon is above
                the horizon: Krisciunas &amp; Schaefer (1991, PASP) for lunar brightness, combined with a more recent
                single-scatter model (Winkler, 2022) for how that light forward-scatters through haze and smoke.
                A thin crescent barely registers; a bright gibbous moon near your subject gets flagged, and the
                usable imaging window gets cut off exactly when the added sky glow flattens contrast on faint
                targets.
              </p>
            </div>
            <div className="es-faq-item">
              <h3 className="es-faq-q">How does the weather forecast work?</h3>
              <p className="es-faq-a">
                Forecasts come from Open-Meteo, with seeing and transparency layered in from 7Timer's ASTRO model.
                The scoring underneath is tuned for photographers, not general weather: wind is scored on a
                quadratic curve that reaches zero around 38 mph (17 m/s), counting gusts as well as sustained
                speed, since a gust is what shakes a tripod mid-exposure even when the sustained reading looks
                calm. Dew risk is scored from the dew-point spread rather than raw humidity, and it is treated as
                a heads-up rather than a dealbreaker: it can shade an hour's rating by up to 20% and no more,
                because dew is something you can plan around with a heater strap or a dew shield. Watch for the
                dew point turning red in the hourly table, which is the same 5°C spread the score reacts to. Any
                active precipitation, or visibility under 1,000 meters, is a hard stop regardless of what the rest
                of the numbers say.
              </p>
            </div>
            <div className="es-faq-item">
              <h3 className="es-faq-q">How does "find dark sky nearby" pick the best locations?</h3>
              <p className="es-faq-a">
                It samples Bortle class on a grid across your search radius, then ranks results by darkness first,
                distance second. The results are cross-referenced against a public-land index (so private,
                military, or tribal land never gets suggested) and a routable OpenStreetMap points-of-interest
                index, so a dark spot only surfaces if it lines up with an actual parking lot, viewpoint,
                campsite, or rest area. That means every result comes back named, reachable, with drive time, road
                distance, and a warning if the route includes unpaved roads.
              </p>
            </div>
            <div className="es-faq-item">
              <h3 className="es-faq-q">Why these specific targets?</h3>
              <p className="es-faq-a">
                DarkHours is built for landscape astrophotography, a stationary wide-field lens, not a telescope
                on a tracking mount hunting faint deep-sky detail. So the 63-target catalog is filtered by angular
                size and surface brightness: nothing under about 9 arcminutes across, and nothing so diffuse it
                would just read as noise in a still exposure. That's why the list leans toward large, prominent
                objects like the Andromeda Galaxy, the Pleiades, and Milky Way regions, rather than faint targets
                that need a telescope to resolve.
              </p>
            </div>
          </div>

          <div className="es-divider" />

          <div className="es-quickstart">
            <span className="es-quickstart-label">View a sample report</span>
            {sampleLinks}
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
        </div>

        <p className="colophon-tagline">
          DarkHours is built by{' '}
          <a href="/blog/about/" target="_blank" rel="noreferrer">Miguel Beher</a>
          , free and{' '}
          <a href="https://github.com/mbeher2200/DarkHours" target="_blank" rel="noreferrer">open source</a>
          , and will never require your email address. Follow our{' '}
          <a href="/blog/" target="_blank" rel="noreferrer">blog</a>, or browse our{' '}
          <a href="/dark-sky/" target="_blank" rel="noreferrer">dark sky guides</a>!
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
