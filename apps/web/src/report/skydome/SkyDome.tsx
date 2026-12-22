import React, { useState, useRef, useEffect, useMemo, useCallback, useContext, useSyncExternalStore } from 'react'
import { Pause, Play } from 'lucide-react'
import type { NightReport, MilkyWaySummary, VisibleTarget, WeatherPoint } from '../../types'
import { SkyTimeContext } from '../skyTime'
import { formatTime, cardinal, fmtTempValue, fmtWindSpeed, tempUnitLabel, windUnitLabel } from '../../format'
import { seeingTier, TRANSP_ABBR } from '../icons'
import { bestWindow, wxAtTime } from '../Targets'
import { eqToAltAz, refractionDeg } from './astro'
import { loadCatalog } from './catalog'
import { track } from '../../analytics'
import { loadDsoImages, type DsoEntry, type DsoImages } from './dso'
import { loadFigures } from './figures'
import { cloudLayersOf, sqmFromBortle, twinkleAmp } from './model'
import { buildGrainPoints, loadMwTexture } from './mwtex'
import { SkyRenderer, FOV_HALF_DEG, F_SVG, type DsoSprite, type PickedStar, type SkyLayers, type TickInput, type TickResult } from './render'

// ── Realistic 360° sky dome ───────────────────────────────────────────────────
// Canvas underlay (star field, Milky Way, moon disc + phase, light domes, haze,
// clouds — see render.ts) with an SVG overlay on top for target markers, rings,
// cardinal labels, and tooltips. The SVG keeps the original gnomonic projection
// and heading/tilt drag behavior; the canvas mirrors it exactly.

const F = F_SVG   // stereographic focal length, shared with the canvas renderer
const toRad = (deg: number) => (deg * Math.PI) / 180

// Static compass ribbon pinned to the bottom of the frame (viewBox y 110.5–119.5).
const RIBBON_TOP = 110.5

// Pure fallback for the scrubbed time when the report has no sunset/sunrise and
// no summary times (unreachable behind the card's mw_summary gating).
const LOAD_MS = Date.now()

const CARDINALS = [
  { deg: 0, label: 'N' }, { deg: 45, label: 'NE' }, { deg: 90, label: 'E' },
  { deg: 135, label: 'SE' }, { deg: 180, label: 'S' }, { deg: 225, label: 'SW' },
  { deg: 270, label: 'W' }, { deg: 315, label: 'NW' },
]
// Altitude reference rings every 15°; 90° is the zenith — a point, not a ring —
// rendered as a small cross marker when it's in view (tilt ≳ 25°).
const ALT_RINGS = [15, 30, 45, 60, 75] as const

// `raw` lines keep their case (Greek-letter designations), the rest are caps.
type Hover = { key: string; lines: string[]; raw?: number[]; x: number; y: number } | null

// Overlay toggles, persisted per browser ("1"/"0" per layer). Star names are
// stored as a third character only once the user has toggled them, so the
// device default (off on phones) isn't frozen in by a first visit.
const LAYERS_KEY = 'skyLayers'
const LAYER_DEFS: { key: keyof SkyLayers; label: string }[] = [
  { key: 'starNames', label: 'Star names' },
  { key: 'constellations', label: 'Constellations' },
  { key: 'asterisms', label: 'Asterisms' },
]
const PHONE_MQ = '(max-width: 640px)'   // the report CSS phone breakpoint
function readLayers(): SkyLayers {
  const on: SkyLayers = {
    constellations: true,
    asterisms: true,
    starNames: typeof window === 'undefined' || !window.matchMedia(PHONE_MQ).matches,
  }
  try {
    const v = typeof window !== 'undefined' ? window.localStorage.getItem(LAYERS_KEY) : null
    if (v && /^[01]{2,3}$/.test(v)) {
      on.constellations = v[0] === '1'
      on.asterisms = v[1] === '1'
      if (v.length === 3) on.starNames = v[2] === '1'
    }
  } catch { /* storage blocked: defaults */ }
  return on
}
function starNamesChosen(): boolean {
  try {
    return typeof window !== 'undefined' && window.localStorage.getItem(LAYERS_KEY)?.length === 3
  } catch { return false }
}

/**
 * Blockers that every target of the night shares (≥ 3 targets). Those describe
 * the site, not any one target: the dome states them once instead of
 * repeating them in every tooltip.
 */
function sharedBlockers(targets: VisibleTarget[]): string[] {
  if (targets.length < 3) return []
  let shared: string[] | null = null
  for (const t of targets) {
    const b = bestWindow(t).blockers ?? []
    shared = shared === null ? [...b] : shared.filter(x => b.includes(x))
    if (shared.length === 0) return []
  }
  return shared ?? []
}

const blockerText = (bs: string[]) => bs.join(', ').replace(/_/g, ' ')

// ── Deep-sky outlines (SVG): the object's catalog extent on screen ────────────
/** Center and on-screen radius (viewBox units) of a deep-sky object's extent. */
interface DsoGeom { x: number; y: number; r: number }

/** Corner brackets framing an imaged object (the image itself is canvas-drawn). */
function DsoBrackets({ g, cls }: { g: DsoGeom; cls: string }) {
  const r = Math.max(g.r, 1.6) + 0.6, L = Math.max(0.9, r * 0.32)
  const { x, y } = g
  const d = `M${x - r},${y - r + L}V${y - r}H${x - r + L}M${x + r - L},${y - r}H${x + r}V${y - r + L}`
    + `M${x + r},${y + r - L}V${y + r}H${x + r - L}M${x - r + L},${y + r}H${x - r}V${y + r - L}`
  return <path className={`sky-sym ${cls}`} d={d} />
}

/** Dotted circle at an open cluster's extent (its stars are catalog stars). */
function DsoCircle({ g, cls }: { g: DsoGeom; cls: string }) {
  return <circle className={`sky-sym sky-sym-open ${cls}`} cx={g.x} cy={g.y} r={Math.max(g.r, 1.6)} />
}

/** Approximate naked-eye hues for the planets drawn as points of light. */
const PLANET_COLORS: Record<string, readonly [number, number, number]> = {
  Mercury: [232, 214, 190], Venus: [255, 250, 232], Mars: [255, 172, 122],
  Jupiter: [255, 240, 215], Saturn: [250, 228, 172], Uranus: [204, 236, 240],
  Neptune: [176, 198, 255],
}
/** Marker radius (viewBox units) by marker kind; labels sit just past it. */
const MARK_R = { planet: 1.9, shower: 2.6, dot: 1.1 } as const

/** Meteor-shower radiant: eight short rays around the point meteors trace back to. */
function Radiant({ x, y, cls }: { x: number; y: number; cls: string }) {
  const d = Array.from({ length: 8 }, (_, i) => {
    const a = (i * Math.PI) / 4, c = Math.cos(a), s = Math.sin(a)
    return `M${(x + 1.0 * c).toFixed(2)},${(y + 1.0 * s).toFixed(2)}L${(x + MARK_R.shower * c).toFixed(2)},${(y + MARK_R.shower * s).toFixed(2)}`
  }).join('')
  return <path className={`sky-sym ${cls}`} d={d} />
}

/** Time-scrubber playback: night minutes per real second. */
const PLAY_MIN_PER_SEC = 30

function targetMarkerClass(v: VisibleTarget['viability']): string {
  return v === 'ok' ? 'sky-tgt-ok' : v === 'degraded' ? 'sky-tgt-degraded' : 'sky-tgt-blocked'
}

// ── Tick results outside SkyDome state ────────────────────────────────────────
// A tick lands on every scrub step and playback frame. Its readers (conditions
// panel, moon hit target) subscribe here, and SkyDome itself only to the
// limiting magnitude at 0.1 mag, so a tick doesn't re-render the whole dome.
interface TickStore {
  get(): TickResult | null
  set(r: TickResult): void
  subscribe(cb: () => void): () => void
}
function createTickStore(): TickStore {
  let value: TickResult | null = null
  const subs = new Set<() => void>()
  return {
    get: () => value,
    set: r => { value = r; subs.forEach(cb => cb()) },
    subscribe: cb => { subs.add(cb); return () => { subs.delete(cb) } },
  }
}

type Q = 'excellent' | 'good' | 'fair' | 'poor'
const TIER_Q: Record<string, Q> = { Excellent: 'excellent', Good: 'good', Fair: 'fair', Poor: 'poor' }

/**
 * Conditions panel above the dome: the forecast row the dome uses, plus the
 * dome's own sky state. q grades a value for color (vars flip in red mode).
 * Memoized: a drag (view-only) render leaves it alone.
 */
const SkyHud = React.memo(function SkyHud({ store, timeMs, report, wxPt, tMax, imperial, catState }: {
  store: TickStore
  timeMs: number
  report: NightReport
  wxPt: WeatherPoint | null
  tMax: number | null
  imperial: boolean
  catState: 'loading' | 'ready' | 'error'
}) {
  const tick = useSyncExternalStore(store.subscribe, store.get)
  const items: { k: string; v: string; sub?: string; q?: Q }[] = []
  items.push({ k: 'Time', v: formatTime(new Date(timeMs).toISOString(), report.tz_name) })
  if (tick) {
    const sun = tick.sunAlt
    const [v, q]: [string, Q] = sun <= -18 ? ['Dark', 'excellent'] : sun <= -12 ? ['Astro', 'good']
      : sun <= -6 ? ['Nautical', 'fair'] : sun <= 0 ? ['Civil', 'poor'] : ['Daylight', 'poor']
    items.push({ k: 'Sky', v, sub: sun > -18 && sun <= 0 ? 'twilight' : undefined, q })
    const m = tick.moon, illum = Math.round(report.illumination_pct)
    items.push(m && m.alt > 0
      ? { k: 'Moon', v: `${illum}% lit`, sub: `alt ${Math.round(m.alt)}°`,
          q: illum < 25 ? 'good' : illum < 60 ? 'fair' : 'poor' }
      : { k: 'Moon', v: 'Down', sub: `${illum}% lit`, q: 'excellent' })
  }
  if (wxPt) {
    const c = Math.round(wxPt.cloud_cover_pct)
    const layers = [wxPt.cloud_cover_low_pct, wxPt.cloud_cover_mid_pct, wxPt.cloud_cover_high_pct]
    items.push({
      k: 'Clouds', v: c < 5 ? 'Clear' : `${c}%`,
      sub: c >= 5 && layers.some(x => x != null)
        ? `L${Math.round(layers[0] ?? 0)} M${Math.round(layers[1] ?? 0)} H${Math.round(layers[2] ?? 0)}` : undefined,
      q: c <= 10 ? 'excellent' : c <= 30 ? 'good' : c <= 60 ? 'fair' : 'poor',
    })
    if (wxPt.seeing_arcsec != null) {
      const t = seeingTier(wxPt.seeing_arcsec)
      items.push({ k: 'Seeing', v: `${wxPt.seeing_arcsec.toFixed(1)}″`, sub: t, q: TIER_Q[t] })
    }
    if (wxPt.transparency != null) {
      const t = TRANSP_ABBR[wxPt.transparency] ?? wxPt.transparency
      items.push({ k: 'Transp.', v: t, q: TIER_Q[t] })
    }
    if (wxPt.visibility_m != null && wxPt.visibility_m < 5000) {
      const v = imperial ? `${(wxPt.visibility_m / 1609.34).toFixed(1)} mi` : `${(wxPt.visibility_m / 1000).toFixed(1)} km`
      items.push({ k: wxPt.visibility_m < 1000 ? 'Fog' : 'Mist', v, sub: 'visibility',
        q: wxPt.visibility_m < 1000 ? 'poor' : 'fair' })
    }
    // Dew: air within 2.5 °C of its dew point now, else the first such hour tonight.
    const dewy = (p: WeatherPoint) => p.temperature_c != null && p.dew_point_c != null
      && p.temperature_c - p.dew_point_c <= 2.5
    if (dewy(wxPt)) items.push({ k: 'Dew', v: 'Likely', q: 'poor' })
    else if (tMax != null) {
      const t0 = Date.parse(wxPt.time)
      const next = (report.weather_points || []).find(p => {
        const t = Date.parse(p.time)
        return t > t0 && t <= tMax && dewy(p)
      })
      if (next) {
        const h = Math.max(1, Math.round((Date.parse(next.time) - timeMs) / 3_600_000))
        items.push({ k: 'Dew', v: `in ~${h} h`, q: 'fair' })
      }
    }
    if (wxPt.wind_speed_ms != null) {
      const top = Math.max(wxPt.wind_speed_ms, wxPt.wind_gust_ms ?? 0)
      const gust = wxPt.wind_gust_ms != null && wxPt.wind_gust_ms > wxPt.wind_speed_ms + 2
        ? `–${fmtWindSpeed(wxPt.wind_gust_ms, imperial)}` : ''
      items.push({
        k: 'Wind', v: `${fmtWindSpeed(wxPt.wind_speed_ms, imperial)}${gust} ${windUnitLabel(imperial)}`,
        sub: wxPt.wind_direction_deg != null ? `from ${cardinal(wxPt.wind_direction_deg)}` : undefined,
        q: top >= 6.3 ? 'poor' : top >= 4 ? 'fair' : 'good',
      })
    }
    if (wxPt.temperature_c != null) {
      items.push({ k: 'Temp', v: `${fmtTempValue(wxPt.temperature_c, imperial)}${tempUnitLabel(imperial)}`,
        sub: wxPt.dew_point_c != null ? `dew pt ${fmtTempValue(wxPt.dew_point_c, imperial)}°` : undefined })
    }
  }
  if (catState === 'loading') items.push({ k: 'Stars', v: '…' })
  else if (catState === 'ready' && tick) {
    items.push({ k: 'Stars', v: `~${tick.visibleCount.toLocaleString()}`,
      sub: `lim mag ${tick.limitingMag.toFixed(1)}` })
  }
  return (
    <div className="sky-hud" role="group" aria-label="Conditions at the chosen time">
      {items.map(c => (
        <div key={c.k} className="sky-hud-item">
          <span className="sky-hud-k">{c.k}</span>
          <span className={`sky-hud-v${c.q ? ` sky-hud-${c.q}` : ''}${c.v.length > 8 ? ' sky-hud-v-long' : ''}`}>{c.v}</span>
          {c.sub && <span className="sky-hud-sub">{c.sub}</span>}
        </div>
      ))}
    </div>
  )
})

/** Moon hover/tap region (the disc itself is canvas-drawn); follows the tick store. */
function MoonHit({ store, project, phaseName, illumPct, setHover, tapToggle }: {
  store: TickStore
  project: (alt: number, az: number) => { x: number; y: number; isFront: boolean }
  phaseName: string
  illumPct: number
  setHover: (h: Hover) => void
  tapToggle: (e: React.PointerEvent, h: NonNullable<Hover>) => void
}) {
  const moon = useSyncExternalStore(store.subscribe, () => store.get()?.moon ?? null)
  if (!moon || moon.alt <= 0) return null
  const pos = project(moon.alt, moon.az)
  if (!pos.isFront) return null
  const moonHover: NonNullable<Hover> = {
    key: 'moon',
    lines: [
      'MOON',
      `${phaseName.toUpperCase()} · ${Math.round(illumPct)}% LIT`,
      `ALT ${Math.round(moon.alt)}° · AZ ${Math.round(moon.az)}° ${cardinal(moon.az)}`,
    ],
    x: pos.x, y: pos.y,
  }
  return (
    <circle cx={pos.x} cy={pos.y} r="10" fill="transparent" pointerEvents="all" data-hit=""
      style={{ cursor: 'pointer' }}
      onPointerDown={e => e.stopPropagation()}
      onPointerUp={e => tapToggle(e, moonHover)}
      onMouseEnter={() => setHover(moonHover)}
      onMouseLeave={() => setHover(null)} />
  )
}

export function SkyDome({ summary, report }: {
  summary: MilkyWaySummary | null
  report: NightReport
}) {
  const [heading, setHeading] = useState<number>(
    summary?.core_peak_az_deg != null ? Math.round(summary.core_peak_az_deg) : 180,
  )
  const [tilt, setTilt] = useState<number>(0)
  const [hover, setHover] = useState<Hover>(null)
  const [catState, setCatState] = useState<'loading' | 'ready' | 'error'>('loading')
  const [mwReady, setMwReady] = useState(false)
  const [figReady, setFigReady] = useState(false)
  // One 'Sky View' event per action per mounted view (the scrubber fires continuously).
  const skyTrackedRef = useRef(new Set<string>())
  const trackSky = (action: 'play' | 'scrub' | 'layer') => {
    if (skyTrackedRef.current.has(action)) return
    skyTrackedRef.current.add(action)
    track('Sky View', { action })
  }
  const [layers, setLayers] = useState<SkyLayers>(readLayers)
  const starNamesSetRef = useRef(starNamesChosen())
  const [dso, setDso] = useState<DsoImages | null>(null)
  const [playing, setPlaying] = useState(false)
  const [stackW, setStackW] = useState(0)
  const [tickStore] = useState(createTickStore)

  const pointerRef = useRef<{ x: number; y: number; sx: number; sy: number; moved: boolean } | null>(null)
  const svgRef = useRef<SVGSVGElement>(null)
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const stackRef = useRef<HTMLDivElement>(null)
  const rendererRef = useRef<SkyRenderer | null>(null)
  const rafRef = useRef(0)

  // ── Time scrubber domain: sunset → sunrise ──────────────────────────────────
  const tMin = useMemo(() => {
    const t = report.sunset ?? report.night_start
    return t ? new Date(t).getTime() : null
  }, [report.sunset, report.night_start])
  const tMax = useMemo(() => {
    const t = report.sunrise ?? report.night_end
    return t ? new Date(t).getTime() : null
  }, [report.sunrise, report.night_end])
  const defaultTime = useMemo(() => {
    const best = summary?.best_viewing_time ?? summary?.core_peak_time
    let t = best ? new Date(best).getTime() : NaN
    if (!Number.isFinite(t) && tMin != null && tMax != null) t = (tMin + tMax) / 2
    if (!Number.isFinite(t)) t = LOAD_MS
    if (tMin != null) t = Math.max(tMin, t)
    if (tMax != null) t = Math.min(tMax, t)
    return t
  }, [summary, tMin, tMax])
  const [timeMs, setTimeMs] = useState<number>(defaultTime)

  // A new report (different night/site) can arrive without remounting — snap the
  // scrubber back to that night's best viewing time (render-time state reset).
  const [prevDefault, setPrevDefault] = useState(defaultTime)
  if (prevDefault !== defaultTime) {
    setPrevDefault(defaultTime)
    setTimeMs(defaultTime)
    setPlaying(false)
  }

  const requestDraw = useCallback(() => {
    if (rafRef.current) return
    rafRef.current = requestAnimationFrame(() => {
      rafRef.current = 0
      rendererRef.current?.render()
    })
  }, [])

  // ── Renderer lifecycle: create, size via ResizeObserver, load the catalog ───
  useEffect(() => {
    const canvas = canvasRef.current
    const stack = stackRef.current
    if (!canvas || !stack) return
    const renderer = new SkyRenderer(canvas)
    rendererRef.current = renderer

    // Canvas resolution tracks the rendered size (ResizeObserver: window/card
    // width changes) AND the device pixel ratio (matchMedia: moving the window
    // to a different-density display, browser zoom).
    const resize = () => {
      const rect = stack.getBoundingClientRect()
      if (rect.width < 4) return
      renderer.setSize(rect.width, rect.height, window.devicePixelRatio || 1)
      setStackW(rect.width)
      requestDraw()
    }
    const ro = new ResizeObserver(resize)
    ro.observe(stack)
    let mq: MediaQueryList | null = null
    const onDprChange = () => { resize(); watchDpr() }
    const watchDpr = () => {
      mq?.removeEventListener('change', onDprChange)
      mq = window.matchMedia(`(resolution: ${window.devicePixelRatio || 1}dppx)`)
      mq.addEventListener('change', onDprChange)
    }
    watchDpr()

    let alive = true
    loadCatalog()
      .then(cat => {
        if (!alive) return
        renderer.setCatalog(cat)
        setCatState('ready')
      })
      .catch(err => {
        console.warn('sky dome: star catalog failed to load', err)
        if (alive) setCatState('error')
      })
    loadMwTexture()
      .then(tex => {
        if (!alive) return
        renderer.setMwTexture(tex, buildGrainPoints(tex))
        setMwReady(true)   // re-tick so band/grain get this tick's dimming
      })
      .catch(err => console.warn('sky dome: milky way texture failed to load', err))
    loadDsoImages()
      .then(d => { if (alive) setDso(d) })
      .catch(err => console.warn('sky dome: deep-sky images failed to load', err))
    loadFigures()
      .then(fig => {
        if (!alive) return
        renderer.setFigures(fig)
        setFigReady(true)   // re-tick so the figure vertices get positions
      })
      .catch(err => console.warn('sky dome: constellation figures failed to load', err))

    return () => {
      alive = false
      ro.disconnect()
      mq?.removeEventListener('change', onDprChange)
      if (rafRef.current) cancelAnimationFrame(rafRef.current)
      rafRef.current = 0
      rendererRef.current = null
    }
  }, [requestDraw])

  // ── Conditions at the scrubbed time ─────────────────────────────────────────
  const wxPt = useMemo(() => {
    if (report.wx_no_data || report.wx_pending) return null
    return wxAtTime(report.weather_points || [], new Date(timeMs).toISOString())
  }, [report, timeMs])
  const cloudFrac = Math.min(1, Math.max(0, (wxPt?.cloud_cover_pct ?? 0) / 100))
  const aod = wxPt?.aerosol_optical_depth ?? null
  const clouds = useMemo(() => wxPt
    ? cloudLayersOf(wxPt.cloud_cover_pct, wxPt.cloud_cover_low_pct, wxPt.cloud_cover_mid_pct, wxPt.cloud_cover_high_pct)
    : { low: 0, mid: 0, high: 0 }, [wxPt])
  const visibilityM = wxPt?.visibility_m ?? null

  // ── Night Timeline link: report our forecast row, take jumps from its rows ──
  const skyCtx = useContext(SkyTimeContext)
  const imperial = skyCtx?.imperial ?? false
  useEffect(() => {
    const store = skyCtx?.store
    if (!store) return
    store.setView(true)
    return () => { store.setView(false); store.setRow(null) }
  }, [skyCtx?.store])
  useEffect(() => {
    skyCtx?.store.setRow(wxPt ? Date.parse(wxPt.time) : null)
  }, [skyCtx?.store, wxPt])
  useEffect(() => {
    const store = skyCtx?.store
    if (!store) return
    return store.onJump(ms => {
      setPlaying(false)
      setTimeMs(tMin != null && tMax != null ? Math.min(tMax, Math.max(tMin, ms)) : ms)
      const smooth = !window.matchMedia('(prefers-reduced-motion: reduce)').matches
      stackRef.current?.scrollIntoView({ behavior: smooth ? 'smooth' : 'auto', block: 'center' })
    })
  }, [skyCtx?.store, tMin, tMax])

  // ── Per-tick recompute: statics + time + conditions → positions/visibility ──
  // The 12k-star recompute is coalesced to one run per animation frame: a fast
  // scrub emits many input events per frame, and running the tick synchronously
  // in each commit saturates a phone's main thread and makes the slider stick.
  // The draw itself always goes through requestDraw — the one scheduling path
  // that ends in renderer.render() — so a frame can never be drawn before
  // SkyRenderer has a measured size.
  const tickParamsRef = useRef<TickInput | null>(null)
  const tickRafRef = useRef(0)
  useEffect(() => {
    const renderer = rendererRef.current
    if (!renderer) return
    const sqm = report.light_pollution?.sqm
      ?? sqmFromBortle(report.light_pollution?.bortle_class ?? 4)
    renderer.setStatics({
      lat: report.lat,
      lon: report.lon,
      sqm,
      lightDome: report.light_dome,
      illumPct: report.illumination_pct,
    })
    tickParamsRef.current = { utcMs: timeMs, cloudFrac, clouds, aod, visibilityM }
    if (tickRafRef.current) return   // a tick is already scheduled this frame
    tickRafRef.current = requestAnimationFrame(() => {
      tickRafRef.current = 0
      const params = tickParamsRef.current
      const ren = rendererRef.current
      if (!params || !ren) return
      tickStore.set(ren.tick(params))
      requestDraw()
    })
    return () => {
      if (tickRafRef.current) cancelAnimationFrame(tickRafRef.current)
      tickRafRef.current = 0
    }
  }, [report, timeMs, cloudFrac, clouds, aod, visibilityM, catState, mwReady, figReady, requestDraw, tickStore])

  // ── View changes redraw only (no recompute) ─────────────────────────────────
  useEffect(() => {
    rendererRef.current?.setView(heading, tilt)
    requestDraw()
  }, [heading, tilt, requestDraw])

  // ── Deep-sky images: this night's imaged targets only, like the markers ─────
  useEffect(() => {
    const ren = rendererRef.current
    if (!ren || !dso) return
    const sprites: DsoSprite[] = []
    for (const t of report.visible_targets || []) {
      const e = dso.byName.get(t.name)
      if (e?.sprite && e.field) {
        sprites.push({ raDeg: e.ra, decDeg: e.dec, fieldDeg: e.field, sx: e.sprite[0], sy: e.sprite[1] })
      }
    }
    ren.setDsoSprites(dso.sheet, dso.size, sprites)
    // Position the new sprites now (tick is otherwise driven by time/conditions).
    if (tickParamsRef.current) ren.tick(tickParamsRef.current)
    requestDraw()
  }, [dso, report.visible_targets, requestDraw])

  // ── Overlay toggles: redraw only, persisted ─────────────────────────────────
  useEffect(() => {
    rendererRef.current?.setLayers(layers)
    requestDraw()
    try {
      const names = starNamesSetRef.current ? `${+layers.starNames}` : ''
      window.localStorage.setItem(LAYERS_KEY, `${+layers.constellations}${+layers.asterisms}${names}`)
    } catch { /* storage blocked: session-only */ }
  }, [layers, requestDraw])

  // ── Stereographic projection in SVG viewBox units (identical to the canvas) ─
  const project = useCallback((alt: number, az: number) => {
    const altR = toRad(alt)
    const azR = toRad(az - heading)
    const tiltR = toRad(tilt)
    const cosAlt = Math.cos(altR), sinAlt = Math.sin(altR)
    const dx = cosAlt * Math.sin(azR)
    const dy = sinAlt * Math.cos(tiltR) - cosAlt * Math.cos(azR) * Math.sin(tiltR)
    const dz = cosAlt * Math.cos(azR) * Math.cos(tiltR) + sinAlt * Math.sin(tiltR)
    if (dz <= 0) return { x: 100, y: 100, isFront: false }
    const k = (2 * F) / (1 + dz)
    return { x: 100 + k * dx, y: 100 - k * dy, isFront: true }
  }, [heading, tilt])

  // A deep-sky object's on-screen center and extent radius (viewBox units); the
  // local scale comes from a projected 0.25° offset.
  const dsoGeom = (e: DsoEntry): DsoGeom | null => {
    const at = (ra: number, dec: number) => {
      const q = eqToAltAz(ra, dec, report.lat, report.lon, timeMs)
      return project(q.alt + refractionDeg(q.alt), q.az)
    }
    const c = at(e.ra, e.dec)
    const n = at(e.ra, Math.min(89.9, e.dec + 0.25))
    if (!c.isFront || !n.isFront) return null
    const perDeg = Math.hypot(n.x - c.x, n.y - c.y) / 0.25
    return { x: c.x, y: c.y, r: (e.extent / 120) * perDeg }
  }

  // Horizon at the frame center. Stereographic maps the horizon great circle
  // to an ARC that bows up toward the frame edges when tilted, so the ground,
  // clip region, and horizon line are drawn from sampled points instead of a
  // straight rect (the center value still anchors soft checks).
  const horizonY = Math.min(120, 100 + 2 * F * Math.tan(toRad(tilt) / 2))
  const horizonArc = useMemo(() => {
    const pts: { x: number; y: number }[] = []
    for (let dAz = -80; dAz <= 80; dAz += 4) {
      const p = project(0, heading + dAz)
      if (p.isFront) pts.push({ x: p.x, y: p.y })
    }
    const str = pts.map(p => `${p.x.toFixed(1)},${p.y.toFixed(1)}`)
    return {
      line: str.join(' '),
      ground: `${str.join(' ')} 250,140 -50,140`,
      sky: `-50,-50 250,-50 ${[...str].reverse().join(' ')}`,
      visible: pts.some(p => p.y < 121),
    }
  }, [project, heading])

  // ── Drag interaction (pointer + native iOS touch) ───────────────────────────
  useEffect(() => {
    const svg = svgRef.current
    if (!svg) return
    let lastX = 0, lastY = 0
    const onTouchStart = (e: TouchEvent) => {
      e.preventDefault()
      e.stopPropagation()
      lastX = e.touches[0].clientX
      lastY = e.touches[0].clientY
    }
    const onTouchMove = (e: TouchEvent) => {
      e.preventDefault()
      e.stopPropagation()
      if (!e.touches[0]) return
      const dx = e.touches[0].clientX - lastX
      const dy = e.touches[0].clientY - lastY
      lastX = e.touches[0].clientX
      lastY = e.touches[0].clientY
      const rect = svg.getBoundingClientRect()
      const sens = (180 / Math.PI) / F
      setHeading(h => ((h + dx * (180 / rect.width) * sens) % 360 + 360) % 360)
      setTilt(t => Math.max(0, Math.min(45, t - dy * (120 / rect.height) * sens)))
    }
    svg.addEventListener('touchstart', onTouchStart, { passive: false })
    svg.addEventListener('touchmove', onTouchMove, { passive: false })
    return () => {
      svg.removeEventListener('touchstart', onTouchStart)
      svg.removeEventListener('touchmove', onTouchMove)
    }
  }, [])

  const handlePointerDown = (e: React.PointerEvent<SVGSVGElement>) => {
    // Block native text selection from starting here — without this, dragging
    // the view highlights the direction/alt/target labels and nearby card text.
    e.preventDefault()
    pointerRef.current = { x: e.clientX, y: e.clientY, sx: e.clientX, sy: e.clientY, moved: false }
    ;(e.currentTarget as SVGSVGElement).setPointerCapture(e.pointerId)
  }
  // Client px → viewBox units (viewBox "10 0 180 120").
  const toSvg = (clientX: number, clientY: number) => {
    const r = svgRef.current!.getBoundingClientRect()
    return { x: 10 + ((clientX - r.left) / r.width) * 180, y: ((clientY - r.top) / r.height) * 120 }
  }
  const starHover = (st: PickedStar): NonNullable<Hover> => {
    // Title: proper name, else designation, else "Star"; a named star also
    // gets its designation on its own (case-preserving) line.
    const title = st.name?.toUpperCase() ?? st.designation ?? 'STAR'
    const lines = [title]
    const raw = st.name ? [] : st.designation ? [0] : []
    if (st.name && st.designation) { lines.push(st.designation); raw.push(1) }
    lines.push(
      `MAG ${st.mag.toFixed(1)}${st.constellation ? ` · ${st.constellation.toUpperCase()}` : ''}`,
      `ALT ${Math.round(st.alt)}° · AZ ${Math.round(st.az)}° ${cardinal(st.az)}`,
    )
    return { key: `star-${st.index}`, lines, raw, x: st.x, y: st.y }
  }
  // Stars under the pointer: mouse hover shows them; a star tooltip clears when
  // the pointer leaves it (target/moon tooltips are left alone).
  const hoverStar = (e: React.PointerEvent<SVGSVGElement>) => {
    if ((e.target as Element).closest?.('[data-hit]')) return
    const q = toSvg(e.clientX, e.clientY)
    const st = rendererRef.current?.pickStar(q.x, q.y, 2.2) ?? null
    setHover(prev => st ? (prev?.key === `star-${st.index}` ? prev : starHover(st))
      : (prev && prev.key.startsWith('star-') ? null : prev))
  }

  const handlePointerMove = (e: React.PointerEvent<SVGSVGElement>) => {
    const p = pointerRef.current
    if (!p) {
      if (e.pointerType === 'mouse') hoverStar(e)
      return
    }
    const dx = e.clientX - p.x
    const dy = e.clientY - p.y
    p.x = e.clientX
    p.y = e.clientY
    if (!p.moved && Math.hypot(e.clientX - p.sx, e.clientY - p.sy) > 8) {
      p.moved = true
      setHover(null)   // don't leave a tooltip floating once the view rotates
    }
    const rect = (e.currentTarget as SVGSVGElement).getBoundingClientRect()
    const sens = (180 / Math.PI) / F
    setHeading(h => ((h + dx * (180 / rect.width) * sens) % 360 + 360) % 360)
    setTilt(t => Math.max(0, Math.min(45, t - dy * (120 / rect.height) * sens)))
  }
  const handlePointerUp = (e: React.PointerEvent<SVGSVGElement>) => {
    // A tap (no meaningful movement) shows the star under it, or on empty sky
    // dismisses an open tooltip. Touch gets a fingertip-sized radius.
    if (pointerRef.current && !pointerRef.current.moved && e.pointerType !== 'mouse') {
      const q = toSvg(e.clientX, e.clientY)
      const st = rendererRef.current?.pickStar(q.x, q.y, 4) ?? null
      setHover(st ? starHover(st) : null)
    } else if (pointerRef.current && !pointerRef.current.moved) {
      setHover(null)
    }
    pointerRef.current = null
  }

  // Keyboard look-around: arrows pan 5° / tilt 3° (Shift: ×3).
  const handleKeyDown = (e: React.KeyboardEvent<SVGSVGElement>) => {
    const m = e.shiftKey ? 3 : 1
    if (e.key === 'ArrowLeft') setHeading(h => ((h - 5 * m) % 360 + 360) % 360)
    else if (e.key === 'ArrowRight') setHeading(h => (h + 5 * m) % 360)
    else if (e.key === 'ArrowUp') setTilt(t => Math.min(45, t + 3 * m))
    else if (e.key === 'ArrowDown') setTilt(t => Math.max(0, t - 3 * m))
    else return
    e.preventDefault()
    setHover(null)
  }

  // Touch has no hover: tapping a marker toggles its tooltip. Mouse pointers
  // keep the pure hover behavior (a click must not clear the hovered tooltip).
  const tapToggle = useCallback((e: React.PointerEvent, h: NonNullable<Hover>) => {
    if (e.pointerType === 'mouse') return
    e.stopPropagation()
    setHover(prev => (prev?.key === h.key ? null : h))
  }, [])

  // ── Target markers at the scrubbed time ─────────────────────────────────────
  // Limiting magnitude at 0.1 mag: the only tick value the markers read.
  const limMag = useSyncExternalStore(tickStore.subscribe, () => {
    const r = tickStore.get()
    return r && catState === 'ready' ? Math.round(r.limitingMag * 10) / 10 : null
  })
  // Per-night, so the site note doesn't flicker while the time scrubs.
  const siteBlockers = useMemo(
    () => sharedBlockers(report.visible_targets || []),
    [report.visible_targets],
  )
  const targetDots = useMemo(() =>
    (report.visible_targets || []).flatMap(t => {
      let alt: number, az: number
      if (t.ra_deg != null && t.dec_deg != null) {
        const pos = eqToAltAz(t.ra_deg, t.dec_deg, report.lat, report.lon, timeMs)
        alt = pos.alt + refractionDeg(pos.alt); az = pos.az   // apparent, like the canvas
      } else {
        // Older cached payloads: fall back to the static window-peak position.
        const w = bestWindow(t)
        if (w.peak_alt_deg == null) return []
        alt = w.peak_alt_deg; az = w.peak_az_deg
      }
      if (alt <= 0) return []
      const w = bestWindow(t)
      const type = t.type.replace('_', ' ')
      // Degraded: name only this target's own blockers (site-wide ones are in
      // the note under the dome). Blocked keeps its full reason.
      const own = t.viability === 'blocked'
        ? (w.blockers ?? [])
        : (w.blockers ?? []).filter(b => !siteBlockers.includes(b))
      const meta = t.viability === 'ok' || (t.viability === 'degraded' && own.length === 0 && siteBlockers.length > 0)
        ? type
        : `${type} · ${t.viability}${own.length ? `: ${blockerText(own)}` : ''}`
      const kind = t.type === 'planet' ? 'planet' as const
        : t.type === 'meteor_shower' ? 'shower' as const : 'dot' as const
      // A planet fainter than tonight's limiting magnitude needs binoculars.
      const faint = kind === 'planet' && t.magnitude != null && limMag != null && t.magnitude > limMag
      const rate = kind === 'shower' ? (w.local_rate_at_peak ?? t.zhr_effective ?? null) : null
      const label = kind === 'planet' ? (faint ? `${t.name} · binoculars` : t.name)
        : kind === 'shower' ? (rate != null && rate >= 1 ? `${t.name} ~${Math.round(rate)}/hr` : null)
        : t.name === 'Galactic Core' ? t.name : null
      const extra = faint
        ? [`MAG ${t.magnitude!.toFixed(1)} · LIMIT ${limMag!.toFixed(1)} · BINOCULARS`]
        : rate != null ? [`~${Math.round(rate)}/HR AT PEAK`] : []
      return [{
        name: t.name,
        cls: targetMarkerClass(t.viability),
        kind, label, faint,
        alt, az,
        lines: [
          t.name.toUpperCase(),
          meta.toUpperCase(),
          ...extra,
          `ALT ${Math.round(alt)}° · AZ ${Math.round(az)}° ${cardinal(az)}`,
        ],
      }]
    }),
    [report.visible_targets, report.lat, report.lon, timeMs, siteBlockers, limMag],
  )

  // Overlay text is sized like the canvas star names: the same css px with the
  // same sqrt-of-width scale (render.ts rScale), in viewBox units (180 across).
  const labelUnits = useCallback((cssPx: number) => {
    const w = stackW || 420
    return (cssPx * Math.min(1.7, Math.max(0.75, Math.sqrt(w / 420))) * 180) / w
  }, [stackW])
  const fsLabel = labelUnits(10)
  const fsRing = labelUnits(8)

  // Canvas labels steer clear of the SVG target markers drawn above them.
  useEffect(() => {
    rendererRef.current?.setMarkers(targetDots.map(t => ({
      name: t.name, alt: t.alt, az: t.az, label: t.label,
      r: MARK_R[t.kind], labelUnits: fsLabel, labelDx: MARK_R[t.kind] + 0.5 * fsLabel,
    })))
    requestDraw()
  }, [targetDots, fsLabel, requestDraw])

  // Planets render on the canvas as points of light; the overlay only rings them.
  useEffect(() => {
    const ren = rendererRef.current
    if (!ren) return
    ren.setPlanets((report.visible_targets || []).flatMap(t =>
      t.type === 'planet' && t.ra_deg != null && t.dec_deg != null && t.magnitude != null
        ? [{ name: t.name, raDeg: t.ra_deg, decDeg: t.dec_deg, mag: t.magnitude,
            color: PLANET_COLORS[t.name] ?? [255, 248, 235] as const }]
        : []))
    if (tickParamsRef.current) ren.tick(tickParamsRef.current)
    requestDraw()
  }, [report.visible_targets, requestDraw])

  // ── Playback: advance the scrubber at PLAY_MIN_PER_SEC, stop at sunrise ─────
  const timeRef = useRef(timeMs)
  useEffect(() => { timeRef.current = timeMs }, [timeMs])
  useEffect(() => {
    if (!playing || tMin == null || tMax == null) return
    let raf = 0, last = performance.now()
    const step = (now: number) => {
      const dt = Math.min(100, now - last)   // a backgrounded tab doesn't jump hours
      last = now
      const next = Math.min(tMax, timeRef.current + dt * PLAY_MIN_PER_SEC * 60)
      timeRef.current = next
      setTimeMs(next)
      if (next >= tMax) setPlaying(false)
      else raf = requestAnimationFrame(step)
    }
    raf = requestAnimationFrame(step)
    return () => cancelAnimationFrame(raf)
  }, [playing, tMin, tMax])
  // Stars scintillate only while the night plays, scaled by forecast seeing.
  const seeing = wxPt?.seeing_arcsec ?? null
  useEffect(() => {
    rendererRef.current?.setTwinkle(playing ? twinkleAmp(seeing) : 0)
    requestDraw()
  }, [playing, seeing, requestDraw])

  const togglePlay = () => {
    if (!playing) trackSky('play')
    if (!playing && tMin != null && tMax != null && timeMs >= tMax - 60_000) setTimeMs(tMin)
    setPlaying(p => !p)
  }

  // ── Ring + cardinal furniture: view-only, so time steps reuse it ────────────
  const ringPolylines = useMemo(() => ALT_RINGS.map(alt => {
    const pts: string[] = []
    for (let dAz = -FOV_HALF_DEG; dAz <= FOV_HALF_DEG; dAz += 1) {
      const p = project(alt, heading + dAz)
      if (p.isFront) pts.push(`${p.x.toFixed(1)},${p.y.toFixed(1)}`)
    }
    return { alt, points: pts.join(' ') }
  }), [project, heading])
  const ringLabels = useMemo(() => ALT_RINGS.map(alt => {
    const p = project(alt, heading - 60)
    if (!p.isFront || p.x < 11 || p.x > 100 || p.y < 4) return null
    return { alt, x: p.x, y: p.y }
  }), [project, heading])
  const zenith = useMemo(() => {
    const p = project(90, heading)
    return p.isFront && p.y > 2 && p.y < horizonY ? p : null
  }, [project, heading, horizonY])

  // Compass ribbon marks: cardinal letters (every 45°) + azimuth degrees every
  // 20° (numbers skipped where a N/E/S/W letter already sits). Positions use the
  // pure azimuth projection — the ribbon is a fixed indicator, not sky-anchored.
  const ribbonMarks = useMemo(() => {
    const marks: { x: number; kind: 'cardinal' | 'deg'; label: string }[] = []
    const push = (az: number, kind: 'cardinal' | 'deg', label: string) => {
      let rel = az - heading
      while (rel <= -180) rel += 360
      while (rel > 180) rel -= 360
      if (Math.abs(rel) >= 80) return
      const x = 100 + 2 * F * Math.tan(toRad(rel) / 2)
      if (x < 14 || x > 186) return
      marks.push({ x, kind, label })
    }
    CARDINALS.forEach(c => push(c.deg, 'cardinal', c.label))
    for (let d = 0; d < 360; d += 20) {
      if (d % 90 !== 0) push(d, 'deg', String(d))
    }
    return marks
  }, [heading])

  // ── Scrubber track decoration: dark intervals + moon rise/set ticks ─────────
  const pct = useCallback((iso: string | null) => {
    if (iso == null || tMin == null || tMax == null || tMax <= tMin) return null
    const p = (new Date(iso).getTime() - tMin) / (tMax - tMin)
    return p >= 0 && p <= 1 ? p * 100 : null
  }, [tMin, tMax])
  const darkGradient = useMemo(() => {
    if (tMin == null || tMax == null) return undefined
    const stops: string[] = []
    for (const [a, b] of report.dark_intervals || []) {
      const pa = pct(a), pb = pct(b)
      if (pa == null && pb == null) continue
      const lo = Math.max(0, pa ?? 0), hi = Math.min(100, pb ?? 100)
      if (hi <= lo) continue
      stops.push(`transparent ${lo}%, currentColor ${lo}%, currentColor ${hi}%, transparent ${hi}%`)
    }
    return stops.length
      ? `linear-gradient(90deg, ${stops.join(', ')})`
      : undefined
  }, [report.dark_intervals, pct, tMin, tMax])
  const moonTicks = [
    { iso: report.moonrise, label: 'moonrise' },
    { iso: report.moonset, label: 'moonset' },
  ].flatMap(t => {
    const p = pct(t.iso)
    return p == null ? [] : [{ ...t, p }]
  })

  // Hour labels along the track: whole local hours, thinned to ~5-7 labels.
  const hourMarks = useMemo(() => {
    if (tMin == null || tMax == null || tMax <= tMin) return []
    const spanH = (tMax - tMin) / 3_600_000
    const stepH = spanH > 11 ? 3 : spanH > 5.5 ? 2 : 1
    const labelFmt = new Intl.DateTimeFormat('en-US', { hour: 'numeric', timeZone: report.tz_name })
    const hourFmt = new Intl.DateTimeFormat('en-US', { hour: 'numeric', hourCycle: 'h23', timeZone: report.tz_name })
    const marks: { p: number; label: string }[] = []
    for (let t = Math.ceil(tMin / 3_600_000) * 3_600_000; t <= tMax; t += 3_600_000) {
      if (Number(hourFmt.format(t)) % stepH !== 0) continue
      const p = ((t - tMin) / (tMax - tMin)) * 100
      if (p < 3 || p > 97) continue
      marks.push({ p, label: labelFmt.format(t).replace(/[\s\u202f]/g, '') })
    }
    return marks
  }, [tMin, tMax, report.tz_name])

  // Cloud cover by forecast row along the scrubber: each point covers ±30 min.
  const cloudSegs = useMemo(() => {
    if (tMin == null || tMax == null || tMax <= tMin || report.wx_no_data || report.wx_pending) return []
    const span = tMax - tMin
    return (report.weather_points || []).flatMap(p => {
      const t = Date.parse(p.time)
      const a = Math.max(tMin, t - 1_800_000), b = Math.min(tMax, t + 1_800_000)
      if (b <= a) return []
      const c = Math.round(p.cloud_cover_pct)
      return [{
        key: p.time,
        left: ((a - tMin) / span) * 100,
        width: ((b - a) / span) * 100,
        op: 0.08 + 0.87 * Math.min(1, c / 100),
        title: `${formatTime(p.time, report.tz_name)} · clouds ${c}%`,
      }]
    })
  }, [tMin, tMax, report.weather_points, report.wx_no_data, report.wx_pending, report.tz_name])

  const timeIso = new Date(timeMs).toISOString()
  const hasScrub = tMin != null && tMax != null && tMax > tMin
  // Star names need the star catalog; figure toggles need the figure data.
  const shownLayers = LAYER_DEFS.filter(d => d.key === 'starNames' ? catState === 'ready' : figReady)

  return (
    <div className="mw-dome-wrap">
      <div className="mw-dome-title">360° Sky Dome</div>
      {/* Conditions at the chosen time, on the dome's own dark ground */}
      <SkyHud store={tickStore} timeMs={timeMs} report={report} wxPt={wxPt} tMax={tMax}
        imperial={imperial} catState={catState} />
      <div className="sky-stack" ref={stackRef}>
        <canvas className="sky-canvas" ref={canvasRef} />
        <svg
          ref={svgRef}
          viewBox="10 0 180 120"
          xmlns="http://www.w3.org/2000/svg"
          className="mw-dome-svg sky-svg"
          tabIndex={0}
          role="application"
          aria-label={`Sky view facing ${cardinal(heading)}, ${Math.round(tilt)}° up. Arrow keys look around.`}
          onKeyDown={handleKeyDown}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerLeave={() => { pointerRef.current = null; setHover(h => (h?.key.startsWith('star-') ? null : h)) }}
        >
          {/* Ground: faintly lit by skyglow at the horizon, falling to black */}
          <defs>
            <linearGradient id="sky-ground-grad" gradientUnits="userSpaceOnUse"
              x1="0" y1={Math.min(118, horizonY)} x2="0" y2="120">
              <stop offset="0" className="sky-ground-stop-near" />
              <stop offset="1" className="sky-ground-stop-far" />
            </linearGradient>
          </defs>
          {horizonArc.visible && (
            <polygon className="mw-dome-ground sky-ground" points={horizonArc.ground} />
          )}

          <g clipPath="url(#sky-half-dome-clip)">
            <defs>
              <clipPath id="sky-half-dome-clip">
                <polygon points={horizonArc.sky} />
              </clipPath>
            </defs>
            {ringPolylines.map(ring => ring.points && (
              <polyline key={ring.alt} className="mw-dome-ring" points={ring.points} fill="none" />
            ))}
            {ringLabels.map(lbl => lbl && (
              <text key={`rl-${lbl.alt}`} className="mw-dome-ring-label sky-ring-label"
                x={lbl.x + 0.3 * fsRing} y={lbl.y - 0.3 * fsRing} textAnchor="start"
                style={{ fontSize: fsRing }}>{lbl.alt}°</text>
            ))}
            {zenith && (
              <g>
                <line className="mw-dome-ring" x1={zenith.x - 2} y1={zenith.y} x2={zenith.x + 2} y2={zenith.y} />
                <line className="mw-dome-ring" x1={zenith.x} y1={zenith.y - 2} x2={zenith.x} y2={zenith.y + 2} />
                <text className="mw-dome-ring-label sky-ring-label" x={zenith.x + 3} y={zenith.y - 0.4 * fsRing}
                  textAnchor="start" style={{ fontSize: fsRing }}>90°</text>
              </g>
            )}
          </g>

          {/* Target markers, styled by viability */}
          {targetDots.map(t => {
            const p = project(t.alt, t.az)
            if (!p.isFront || p.y > horizonY + 2) return null
            const entry = dso?.byName.get(t.name)
            const geom = entry ? dsoGeom(entry) : null
            const symCls = t.cls.replace('sky-tgt-', 'sky-sym-')
            return (
              <g key={t.name}>
                {t.kind === 'planet' ? (
                  <circle className={`sky-sym ${symCls}${t.faint ? ' sky-sym-faint' : ''}`}
                    cx={p.x} cy={p.y} r={MARK_R.planet} />
                ) : t.kind === 'shower' ? (
                  <Radiant x={p.x} y={p.y} cls={symCls} />
                ) : geom && entry ? (entry.sprite
                  ? <DsoBrackets g={geom} cls={symCls} />
                  : <DsoCircle g={geom} cls={symCls} />
                ) : (
                  <circle cx={p.x} cy={p.y} r={t.cls === 'sky-tgt-ok' ? 1.1 : 0.9}
                    className={`sky-tgt ${t.cls}`} pointerEvents="none" />
                )}
                {t.label && (
                  <text className={`sky-tgt-label${t.faint ? ' sky-tgt-label-faint' : ''}`}
                    x={p.x + MARK_R[t.kind] + 0.5 * fsLabel} y={p.y + 0.35 * fsLabel}
                    style={{ fontSize: fsLabel }}>{t.label}</text>
                )}
                <circle cx={p.x} cy={p.y} r="9" fill="transparent" pointerEvents="all" data-hit=""
                  style={{ cursor: 'pointer' }}
                  onPointerDown={e => e.stopPropagation()}
                  onPointerUp={e => tapToggle(e, { key: t.name, lines: t.lines, x: p.x, y: p.y })}
                  onMouseEnter={() => setHover({ key: t.name, lines: t.lines, x: p.x, y: p.y })}
                  onMouseLeave={() => setHover(null)} />
              </g>
            )
          })}

          {/* Moon hover region (disc itself is canvas-drawn) */}
          <MoonHit store={tickStore} project={project} phaseName={report.phase_name}
            illumPct={report.illumination_pct} setHover={setHover} tapToggle={tapToggle} />

          {horizonArc.visible && (
            <polyline className="mw-dome-horizon" points={horizonArc.line} fill="none" />
          )}
          <rect className="mw-dome-frame" x="10.5" y="0.5" width="179" height="119" fill="none" />

          {/* Static compass ribbon — pinned to the frame bottom, unaffected by tilt */}
          <g className="sky-ribbon">
            <rect className="sky-ribbon-band" x="10.5" y={RIBBON_TOP} width="179" height={119.5 - RIBBON_TOP} />
            {ribbonMarks.map(m => m.kind === 'cardinal' ? (
              <g key={`rc-${m.label}`}>
                <line className="sky-ribbon-tick sky-ribbon-tick-major"
                  x1={m.x} y1={RIBBON_TOP} x2={m.x} y2={RIBBON_TOP + 2.5} />
                <text className="sky-ribbon-cardinal" x={m.x} y={118.2} textAnchor="middle">{m.label}</text>
              </g>
            ) : (
              <g key={`rd-${m.label}`}>
                <line className="sky-ribbon-tick"
                  x1={m.x} y1={RIBBON_TOP} x2={m.x} y2={RIBBON_TOP + 1.8} />
                <text className="sky-ribbon-deg" x={m.x} y={117.4} textAnchor="middle">{m.label}</text>
              </g>
            ))}
          </g>

          {hover && (() => {
            // The tooltip lives in SVG user units, so its CSS font scales with
            // the rendered card width (units × width/180). Counter-scale above
            // the mobile cap (420px, where 5.5px units ≈ 13px on screen) so
            // the on-screen size stays constant on desktop-width cards. The
            // scaling is pure layout (font/padding/border via --tip-scale in
            // the stylesheet) — a CSS transform inside foreignObject renders
            // blank in Safari.
            const tipScale = stackW > 420 ? 420 / stackW : 1
            return (
              <foreignObject x={Math.min(115, Math.max(15, hover.x - 37.5))}
                y={Math.max(1, hover.y - (12 + hover.lines.length * 8) * tipScale)}
                width="105" height={6 + hover.lines.length * 9} pointerEvents="none">
                <div className="sky-tooltip"
                  style={{ '--tip-scale': tipScale } as React.CSSProperties}>
                  {hover.lines.map((l, i) => (
                    <div key={i} className={hover.raw?.includes(i) ? 'sky-tooltip-raw' : undefined}>{l}</div>
                  ))}
                </div>
              </foreignObject>
            )
          })()}
        </svg>
      </div>

      {/* Time scrubber */}
      {hasScrub && (
        <div className="sky-scrub">
          <button type="button" className="sky-play" onClick={togglePlay}
            aria-pressed={playing}
            aria-label={playing ? 'Pause the night' : 'Play the night'}>
            {playing ? <Pause size={12} strokeWidth={2.4} aria-hidden="true" />
              : <Play size={12} strokeWidth={2.4} aria-hidden="true" />}
          </button>
          <div className="sky-scrub-rail">
            {cloudSegs.length > 0 && (
              <div className="sky-scrub-clouds" role="img" aria-label="Cloud cover by hour">
                {cloudSegs.map(c => (
                  <div key={c.key} className="sky-scrub-cloud" title={c.title}
                    style={{ left: `${c.left}%`, width: `${c.width}%`, opacity: c.op }} />
                ))}
              </div>
            )}
            <div className="sky-scrub-track">
              <div className="sky-scrub-dark" style={{ backgroundImage: darkGradient }} />
              {moonTicks.map(t => (
                <div key={t.label} className="sky-scrub-moontick" style={{ left: `${t.p}%` }}
                  title={t.label} />
              ))}
              <input
                type="range"
                min={tMin!} max={tMax!} step={300000}
                value={Math.min(tMax!, Math.max(tMin!, timeMs))}
                onChange={e => { trackSky('scrub'); setPlaying(false); setTimeMs(Number(e.target.value)) }}
                aria-label="Time of night"
              />
            </div>
            <div className="sky-scrub-hours">
              {hourMarks.map(m => (
                <span key={m.p} className="sky-scrub-hour" style={{ left: `${m.p}%` }}>{m.label}</span>
              ))}
            </div>
          </div>
          <div className="sky-scrub-readout">{formatTime(timeIso, report.tz_name)}</div>
        </div>
      )}


      {/* Site-wide condition shared by every target, stated once */}
      {siteBlockers.length > 0 && (
        <div className="sky-site-note">
          <span className="sky-site-note-dot" aria-hidden="true" />
          {blockerText(siteBlockers)} degrades every target tonight
        </div>
      )}

      {/* Overlay toggles; each figure swatch doubles as the line legend */}
      {shownLayers.length > 0 && (
        <div className="sky-layers" role="group" aria-label="Sky overlays">
          {shownLayers.map(d => (
            <button key={d.key} type="button"
              className={`sky-layer-btn${layers[d.key] ? ' active' : ''}`}
              aria-pressed={layers[d.key]}
              onClick={() => {
                trackSky('layer')
                if (d.key === 'starNames') starNamesSetRef.current = true
                setLayers(l => ({ ...l, [d.key]: !l[d.key] }))
              }}>
              <span className={`sky-layer-swatch sky-layer-swatch-${d.key}`} aria-hidden="true" />
              {d.label}
            </button>
          ))}
        </div>
      )}
      <div className="mw-dome-subtitle">Simulated sky · drag to pan · scrub time</div>
    </div>
  )
}
