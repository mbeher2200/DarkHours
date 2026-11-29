// Imperative canvas renderer for the realistic sky dome.
//
// Two-stage pipeline:
//   tick(time+conditions)  — per scrub step: horizontal ENU unit vectors for
//     every star/grain point (typed arrays, 2 trig calls each), per-star
//     dimming (extinction, light dome, moon, twilight, clouds), the visible
//     count, and the ENU→galactic/ecliptic frame matrices for the band pass.
//   render()               — per view frame: camera basis from heading/tilt,
//     3 dot products + gnomonic projection per point, draws batched by color
//     bin. Diffuse light (sky gradient, dome glows, moon halo, haze, cloud
//     veil) renders on a 1/3-resolution offscreen canvas scaled up; the Milky
//     Way band + zodiacal light render per-pixel from the real-sky texture
//     (mwtex.ts) on a 1/6-resolution layer composited into the diffuse canvas.
//     Constellation/asterism figures (figures.ts) stroke between the grain
//     and the stars; every canvas label (bright stars, asterisms,
//     constellations) goes through one greedy collision pass on top.
//
// The projection is IDENTICAL to the SVG overlay's project() in SkyDome.tsx:
// stereographic (R = 2f·tan(θ/2)) in the 180×120 viewBox space, center
// (100, 100). Stereographic is conformal — constellation shapes stay true
// across the whole 130° frame (gnomonic stretched them 2:1 at the edges) —
// at the cost of great circles (horizon, band) rendering as gentle arcs.

import type { LightDomeSummary } from '../../types'
import { ldTent, LD_DIR_AZ, LD_DIRS } from '../glow'
import {
  enuToEclMatrix, enuToGalMatrix, lstRad, refractionDeg, sunState, moonState, type MoonState,
} from './astro'
import type { StarCatalog } from './catalog'
import { COLOR_BINS } from './catalog'
import type { FigureLabel, FigureLayer, SkyFigures } from './figures'
import {
  airmass, cloudTransmission, fogTau, moonCloudTransmission, veilCover, type CloudLayers, domeDeltaMag, domeGlowColor, domeScores8, domeSkyRatio, extinctionCoeff, grainDarknessFactor,
  moonPenaltyMag, MW_GAIN, mwLpFactor, nelmFromSqm, rgb, skyBackground,
  starAlpha, starRadius, twilightPenaltyMag, zodiacalBrightness, zodiacalGate,
  STAR_COLORS, STAR_COLORS_FAINT, FAINT_COLOR_MARGIN,
} from './model'
import { MW_B_MAX, type GrainPoints, type MwTexture } from './mwtex'

const DEG = Math.PI / 180
const LN10_04 = 0.4 * Math.LN10          // 10^(−0.4·dm) = e^(−LN10_04·dm)
/** The band/zodiacal layer renders at 1/this of full canvas resolution. */
const MW_RES_DIV = 8
/** Zodiacal cone gain: canvas luma at zodiacalBrightness = 1 and zero dimming.
 *  Tuned so the cone reads as the "false dawn" wedge at a dark site — clearly
 *  present near the horizon, fading out by ~60° elongation. */
const ZL_GAIN = 150
/** Band texture edge feather (deg before |b| = MW_B_MAX); must match
 *  BAND_EDGE_DEG in scripts/build_dso_sprites.py. */
const BAND_EDGE_DEG = 2
/** Peak grain-point alpha (texture luma 1, dark site, zenith). */
const GRAIN_ALPHA = 0.45
/** Directional dome-glow index cap for magnitude math. The raw Walker index is
 *  unbounded (downtown cores reach thousands) but the Δm mapping is calibrated
 *  for the badge scale (LD_MAJOR = 3 ⇒ ~2.6 mag near the horizon); site-wide
 *  brightness beyond that is already carried by the SQM-driven NELM. */
const LD_GLOW_CAP = 3
/** Light-dome Δm table (see buildLdLut): azimuth bins × sin(alt) steps. */
const LD_AZ_N = 256
const LD_U_N = 256
const LD_AZ_SCALE = LD_AZ_N / (2 * Math.PI)
/** Half of the field of view at the frame's side edges — single source of
 *  truth shared with the SVG overlay (SkyDome.tsx) so canvas and markers
 *  project identically. */
export const FOV_HALF_DEG = 65
/** Stereographic focal length in SVG units: the visible half-width (90 of the
 *  180×120 viewBox) maps to FOV_HALF_DEG via R = 2f·tan(θ/2). */
export const F_SVG = 90 / (2 * Math.tan((FOV_HALF_DEG / 2) * DEG))
/** Mean lunar angular radius (rad) × display boost. 1× would be a ~2px dot;
 *  3× keeps the disc findable while staying near-true to the sky. */
const MOON_ANG_RADIUS = 0.00454
const MOON_SIZE_BOOST = 3
/** Named stars brighter than this get an on-dome label (75 in the catalog). */
const LABEL_MAG = 2.3
/** Stars brighter than this get a soft colored glow (photographic PSF wing). */
const HALO_MAG = 2.0
/** Figure-line styles: [r, g, b, alpha, width (css px)]. */
const CON_LINE = [118, 146, 206, 0.4, 0.85] as const
const AST_LINE = [226, 196, 132, 0.46, 1.05] as const
const PTR_LINE = [226, 196, 132, 0.4, 0.9] as const
/** Line alpha by altitude bucket: the figures thin out into the horizon haze. */
const LINE_FADE = [0.3, 0.62, 1] as const

// ── Horizon reddening ──────────────────────────────────────────────────────────
// Air scatters blue more than red: color excess E(B−V) ≈ 0.12 mag per extra
// airmass (Rayleigh, k_B − k_V), i.e. ~0.8 of a 0.15-wide B−V color bin.
function reddenBins(U: number): number {
  return Math.min(8, Math.round(0.8 * (airmass(U) - 1)))
}
/** Hue a planet tends to at the horizon (deep reddening). */
const LOW_SUN_TINT = [255, 168, 108] as const

// ── Refraction on horizontal unit vectors ─────────────────────────────────────
// refractU lifts a direction with sin(true alt) = U to its apparent altitude and
// leaves the horizontal scale factor in RF_SCALE (multiply E and N by it). Above
// 30° (U ≥ 0.5) the lift is < 2′ and skipped; below −1.15° there is none.
let RF_SCALE = 1
function refractU(U: number): number {
  if (U >= 0.5 || U < -0.02) { RF_SCALE = 1; return U }
  const alt = Math.asin(U) / DEG
  const a2 = (alt + refractionDeg(alt)) * DEG
  RF_SCALE = Math.cos(a2) / Math.sqrt(1 - U * U)
  return Math.sin(a2)
}

/** cos/sin of each right ascension, so a tick rotates by hour angle with
 *  cos(lst − ra) = cos lst·cos ra + sin lst·sin ra instead of two trig calls. */
function raTrig(raRad: ArrayLike<number>): { cos: Float32Array; sin: Float32Array } {
  const cos = new Float32Array(raRad.length), sin = new Float32Array(raRad.length)
  for (let i = 0; i < raRad.length; i++) { cos[i] = Math.cos(raRad[i]); sin[i] = Math.sin(raRad[i]) }
  return { cos, sin }
}

/** A catalog star under the pointer (pickStar), positioned in viewBox units. */
export interface PickedStar {
  index: number
  name: string | null
  designation: string | null
  mag: number
  constellation: string | null
  alt: number
  az: number
  x: number
  y: number
}

export interface SkyLayers {
  constellations: boolean
  asterisms: boolean
  starNames: boolean
}

/** An SVG-overlay marker (target dot + optional persistent name) that canvas
 *  labels must not land under. */
export interface ReservedMarker {
  name: string
  alt: number
  az: number
  /** Persistent on-dome name, or null for hover-only. */
  label: string | null
  /** Marker radius and label font size / x offset, in viewBox units. */
  r: number
  labelUnits: number
  labelDx: number
}

/** A planet drawn as a point of light (its SVG marker is only a ring). */
export interface PlanetLight {
  name: string
  raDeg: number
  decDeg: number
  mag: number
  color: readonly [number, number, number]
}

type Cam = ReturnType<SkyRenderer['camera']>

/** One deep-sky image cutout on the sprite sheet (dso.ts): gnomonic, north up /
 *  east left, `fieldDeg` edge to edge, holding the detail the band lacks. */
export interface DsoSprite {
  raDeg: number
  decDeg: number
  fieldDeg: number
  sx: number
  sy: number
}

export interface SkyStatics {
  lat: number
  lon: number
  sqm: number
  lightDome: LightDomeSummary | null
  illumPct: number
}

export interface TickInput {
  utcMs: number
  cloudFrac: number     // 0..1 total cloud cover at this time
  clouds: CloudLayers   // cover by layer (model.ts cloudLayersOf)
  aod: number | null    // aerosol optical depth, null → default haze
  visibilityM: number | null   // forecast visibility; < 5 km → fog
}

export interface TickResult {
  visibleCount: number
  limitingMag: number
  moon: MoonState
  sunAlt: number
}

export class SkyRenderer {
  private canvas: HTMLCanvasElement
  private ctx: CanvasRenderingContext2D
  private diffuse: HTMLCanvasElement
  private dctx: CanvasRenderingContext2D
  private haloSprites: HTMLCanvasElement[]
  private mwCanvas: HTMLCanvasElement
  private mwCtx: CanvasRenderingContext2D
  private mwImage: ImageData | null = null
  private noiseCanvas: HTMLCanvasElement
  private noisePattern: CanvasPattern | null = null

  private W = 0
  private H = 0
  private dpr = 1

  private statics: SkyStatics | null = null
  private catalog: StarCatalog | null = null
  private mwTex: MwTexture | null = null
  private grain: GrainPoints | null = null
  private figures: SkyFigures | null = null
  private layers: SkyLayers = { constellations: true, asterisms: true, starNames: true }
  private markers: ReservedMarker[] = []

  // Per-tick state
  private sE!: Float32Array; private sN!: Float32Array; private sU!: Float32Array
  private sAlpha!: Float32Array
  private sCosRa!: Float32Array; private sSinRa!: Float32Array
  private gCosRa!: Float32Array; private gSinRa!: Float32Array
  private fCosRa!: Float32Array; private fSinRa!: Float32Array
  private gE!: Float32Array; private gN!: Float32Array; private gU!: Float32Array
  private gAlpha!: Float32Array
  private grainOn = false
  // Figure vertices + label anchors, ENU (kept below the horizon too: the
  // line pass clips each segment exactly where it crosses U = 0).
  private fE!: Float32Array; private fN!: Float32Array; private fU!: Float32Array
  private figTicked = false
  private conLabelEnu: Float32Array = new Float32Array(0)
  private astLabelEnu: Float32Array = new Float32Array(0)
  // Scratch polyline for one segment's chords (≤ 60 steps + 1).
  private px = new Float32Array(64)
  private py = new Float32Array(64)
  private moon: MoonState | null = null
  private sunAltDeg = -90
  private sunAzDeg = 0
  private cloudFrac = 0
  private clouds: CloudLayers = { low: 0, mid: 0, high: 0 }
  private visibilityM: number | null = null
  // Per-tick lookup by sin(alt) (257 steps over 0..1): cloud transmission and
  // fog Δm, used by every per-star / per-pixel visibility computation.
  private transLut = new Float32Array(257).fill(1)
  private fogLut = new Float32Array(257)
  private twinkle = 0
  private aod: number | null = null
  private magStopBound = 7
  // Cached per-tick inputs for the per-pixel band/zodiacal pass (drawMwLayer)
  private mGal: number[] = [1, 0, 0, 0, 1, 0, 0, 0, 1]
  private mEcl: number[] = [1, 0, 0, 0, 1, 0, 0, 0, 1]
  // Light-dome Δm by (azimuth, sin alt). It depends on the site alone (dome
  // scores, sky ratio), so it's built once per site, not per star or pixel.
  private ldLut = new Float32Array(LD_AZ_N * (LD_U_N + 1))
  private ldKey = ''
  private ldNone = true
  // Per-tick star draw order: visible stars grouped by drawn color (B−V bin
  // after horizon reddening) × faint fill, so a frame never sorts.
  private drawIdx = new Int32Array(0)
  private groupStart = new Int32Array(2 * COLOR_BINS + 1)
  private groupCursor = new Int32Array(2 * COLOR_BINS + 1)
  private starGroup = new Uint8Array(0)
  // Label text widths by font class + text (cleared on resize).
  private textW = new Map<string, number>()
  private scores8: number[] = new Array(8).fill(0)
  private extK = 0.27
  private domeRatio = 1
  private bandScale = 0
  private zodScale = 0
  private sunEclCos = 1
  private sunEclSin = 0

  // View
  private headingDeg = 180
  private tiltDeg = 0

  constructor(canvas: HTMLCanvasElement) {
    this.canvas = canvas
    this.ctx = canvas.getContext('2d')!
    this.diffuse = document.createElement('canvas')
    this.dctx = this.diffuse.getContext('2d')!
    this.mwCanvas = document.createElement('canvas')
    this.mwCtx = this.mwCanvas.getContext('2d')!
    this.haloSprites = STAR_COLORS.map(c => makeHaloSprite(48, c))
    this.noiseCanvas = makeNoiseCanvas(128)
  }

  setSize(cssW: number, cssH: number, dpr: number) {
    this.dpr = Math.min(2, dpr)
    this.W = Math.max(1, Math.round(cssW * this.dpr))
    this.H = Math.max(1, Math.round(cssH * this.dpr))
    if (this.canvas.width !== this.W) this.canvas.width = this.W
    if (this.canvas.height !== this.H) this.canvas.height = this.H
    this.diffuse.width = Math.max(1, Math.round(this.W / 3))
    this.diffuse.height = Math.max(1, Math.round(this.H / 3))
    this.mwCanvas.width = Math.max(1, Math.round(this.W / MW_RES_DIV))
    this.mwCanvas.height = Math.max(1, Math.round(this.H / MW_RES_DIV))
    this.mwImage = null   // re-allocated lazily at the new size
    this.textW.clear()    // font sizes follow the width
  }

  /** (Re)build the light-dome Δm table when the site's domes or sky ratio change. */
  private buildLdLut() {
    const key = `${this.scores8.join(',')}|${this.domeRatio}`
    if (key === this.ldKey) return
    this.ldKey = key
    this.ldNone = this.scores8.every(v => !(v > 0))
    if (this.ldNone) return
    const lut = this.ldLut, ratio = this.domeRatio
    const altDeg = Array.from({ length: LD_U_N + 1 }, (_, j) => Math.asin(j / LD_U_N) / DEG)
    for (let a = 0; a < LD_AZ_N; a++) {
      const tent = Math.min(LD_GLOW_CAP, ldTent(this.scores8, (a * 360) / LD_AZ_N))
      for (let j = 0; j <= LD_U_N; j++) lut[a * (LD_U_N + 1) + j] = domeDeltaMag(tent, altDeg[j], ratio)
    }
  }

  /** Light-dome Δm toward a horizontal unit vector (U ≥ 0), from the table. */
  private ldDm(E: number, N: number, U: number): number {
    if (this.ldNone) return 0
    let a = Math.atan2(E, N) * LD_AZ_SCALE + 0.5
    if (a < 0) a += LD_AZ_N
    const j = U >= 1 ? LD_U_N : (U * LD_U_N + 0.5) | 0
    return this.ldLut[((a | 0) % LD_AZ_N) * (LD_U_N + 1) + j]
  }

  /** Width of `text` in the current font; `font` names the font + spacing in use. */
  private textWidth(font: string, text: string): number {
    const key = `${font}|${text}`
    let w = this.textW.get(key)
    if (w === undefined) {
      w = this.ctx.measureText(text).width
      this.textW.set(key, w)
    }
    return w
  }

  /**
   * Group this tick's visible stars by drawn color bin (B−V bin shifted redder
   * below 30°, reddenBins) and faint fill, each group in catalog bin + mag
   * order (counting sort over the mag-sorted bins).
   */
  private groupStars(cat: StarCatalog, faintAt: number) {
    const { order, binStart, mag, n } = cat
    if (this.drawIdx.length !== n) {
      this.drawIdx = new Int32Array(n)
      this.starGroup = new Uint8Array(n)
    }
    const G = 2 * COLOR_BINS
    const gs = this.groupStart, cur = this.groupCursor
    gs.fill(0)
    for (let b = 0; b < COLOR_BINS; b++) {
      for (let j = binStart[b]; j < binStart[b + 1]; j++) {
        const i = order[j]
        if (mag[i] > this.magStopBound) break   // bin is mag-sorted
        if (this.sAlpha[i] <= 0) continue
        const U = this.sU[i]
        const eb = U < 0.5 ? Math.min(COLOR_BINS - 1, b + reddenBins(U)) : b
        this.starGroup[i] = 2 * eb + (mag[i] > faintAt ? 1 : 0)
        gs[this.starGroup[i] + 1]++
      }
    }
    for (let g = 0; g < G; g++) gs[g + 1] += gs[g]
    cur.set(gs)
    for (let b = 0; b < COLOR_BINS; b++) {
      for (let j = binStart[b]; j < binStart[b + 1]; j++) {
        const i = order[j]
        if (mag[i] > this.magStopBound) break
        if (this.sAlpha[i] <= 0) continue
        this.drawIdx[cur[this.starGroup[i]]++] = i
      }
    }
  }

  setStatics(s: SkyStatics) { this.statics = s }

  setMwTexture(tex: MwTexture, grain: GrainPoints) {
    this.mwTex = tex
    this.grain = grain
    this.gE = new Float32Array(grain.n)
    this.gN = new Float32Array(grain.n)
    this.gU = new Float32Array(grain.n)
    this.gAlpha = new Float32Array(grain.n)
    const t = raTrig(grain.raRad)
    this.gCosRa = t.cos; this.gSinRa = t.sin
    this.grainOn = false
  }

  private labelIdx = new Set<number>()

  setCatalog(cat: StarCatalog) {
    this.catalog = cat
    this.sE = new Float32Array(cat.n)
    this.sN = new Float32Array(cat.n)
    this.sU = new Float32Array(cat.n)
    this.sAlpha = new Float32Array(cat.n)
    const t = raTrig(cat.raRad)
    this.sCosRa = t.cos; this.sSinRa = t.sin
    // Label every named star brighter than LABEL_MAG: the bright stars of the
    // major figures (~75 sky-wide; visibility and de-overlap thin them further).
    this.labelIdx.clear()
    for (const i of cat.names.keys()) {
      if (cat.mag[i] <= LABEL_MAG) this.labelIdx.add(i)
    }
  }

  setFigures(fig: SkyFigures) {
    this.figures = fig
    this.fE = new Float32Array(fig.n)
    this.fN = new Float32Array(fig.n)
    this.fU = new Float32Array(fig.n)
    const t = raTrig(fig.raRad)
    this.fCosRa = t.cos; this.fSinRa = t.sin
    this.conLabelEnu = new Float32Array(fig.constellationLabels.length * 3)
    this.astLabelEnu = new Float32Array(fig.asterismLabels.length * 3)
    this.figTicked = false
  }

  setLayers(layers: SkyLayers) { this.layers = layers }

  /** Scintillation amplitude (0 = steady; set only while the night plays). */
  setTwinkle(amp: number) { this.twinkle = amp }

  setMarkers(markers: ReservedMarker[]) { this.markers = markers }

  /**
   * The visible catalog star nearest a viewBox point, within `rUnits`, among
   * stars brighter than mag 4.6 (the catalog is mag-sorted, so a short scan).
   * Constellation comes from the figure that uses the star as a vertex.
   */
  pickStar(xSvg: number, ySvg: number, rUnits: number): PickedStar | null {
    const cat = this.catalog
    if (!cat || this.W < 1) return null
    const cam = this.camera()
    const u = this.W / 180
    const px = (xSvg - 10) * u, py = ySvg * u
    let best = -1, bestD = (rUnits * u) ** 2, bx = 0, by = 0
    for (let i = 0; i < cat.n && cat.mag[i] < 4.6; i++) {
      if (this.sAlpha[i] <= 0.05) continue
      const E = this.sE[i], N = this.sN[i], U = this.sU[i]
      const dz = E * cam.fx + N * cam.fy + U * cam.fz
      if (dz <= 0.001) continue
      const k = (2 * cam.F) / (1 + dz)
      const x = cam.cx + k * (E * cam.rx + N * cam.ry)
      const y = cam.cy - k * (E * cam.ux + N * cam.uy + U * cam.uz)
      const d = (x - px) ** 2 + (y - py) ** 2
      if (d < bestD) { bestD = d; best = i; bx = x; by = y }
    }
    if (best < 0) return null
    let constellation: string | null = null
    const fig = this.figures
    if (fig) {
      const ra = cat.raRad[best], sd = cat.sinDec[best], cd = cat.cosDec[best]
      const COS_TOL = Math.cos(0.1 * DEG)      // catalog vs figure position: same HYG star
      for (let v = 0; v < fig.n; v++) {
        if (sd * fig.sinDec[v] + cd * fig.cosDec[v] * Math.cos(ra - fig.raRad[v]) > COS_TOL) {
          constellation = fig.vertexCon[v]
          break
        }
      }
    }
    const E = this.sE[best], N = this.sN[best], U = this.sU[best]
    return {
      index: best,
      name: cat.names.get(best) ?? null,
      designation: cat.desig.get(best) ?? null,
      mag: cat.mag[best],
      constellation,
      alt: Math.asin(Math.min(1, U)) / DEG,
      az: (Math.atan2(E, N) / DEG + 360) % 360,
      x: 10 + bx / u,
      y: by / u,
    }
  }

  // ── Planets as points of light ──────────────────────────────────────────────
  private planets: PlanetLight[] = []
  private planetHalos: HTMLCanvasElement[] = []
  private plE = new Float32Array(0); private plN = new Float32Array(0); private plU = new Float32Array(0)
  private plAlpha = new Float32Array(0)

  setPlanets(list: PlanetLight[]) {
    this.planets = list
    this.planetHalos = list.map(p => makeHaloSprite(48, p.color))
    this.plE = new Float32Array(list.length); this.plN = new Float32Array(list.length)
    this.plU = new Float32Array(list.length); this.plAlpha = new Float32Array(list.length)
  }

  // ── Deep-sky image sprites ───────────────────────────────────────────────────
  private dsoSheet: CanvasImageSource | null = null
  private dsoSize = 96
  private dsoList: DsoSprite[] = []
  private dsoEnu = new Float32Array(0)   // per sprite: center, +north, +east (ENU ×3)
  private static readonly DSO_STEP = 0.1 * DEG

  setDsoSprites(sheet: CanvasImageSource | null, size: number, list: DsoSprite[]) {
    this.dsoSheet = sheet
    this.dsoSize = size
    this.dsoList = list
    this.dsoEnu = new Float32Array(list.length * 9)
  }

  setView(headingDeg: number, tiltDeg: number) {
    this.headingDeg = headingDeg
    this.tiltDeg = tiltDeg
  }

  /** Recompute positions + visibility for a moment in time. */
  tick(input: TickInput): TickResult {
    const s = this.statics
    if (!s) return { visibleCount: 0, limitingMag: 0, moon: null as never, sunAlt: -90 }
    const { utcMs, cloudFrac, aod, clouds, visibilityM } = input
    this.cloudFrac = cloudFrac
    this.aod = aod
    this.clouds = clouds
    this.visibilityM = visibilityM
    for (let j = 0; j <= 256; j++) {
      const U = j / 256
      this.transLut[j] = cloudTransmission(clouds, U)
      this.fogLut[j] = 1.086 * fogTau(visibilityM, U)
    }
    const tl = this.transLut, fl = this.fogLut
    const lutIx = (U: number) => (U <= 0 ? 0 : U >= 1 ? 256 : (U * 256) | 0)

    const lst = lstRad(utcMs, s.lon)
    const cosLst = Math.cos(lst), sinLst = Math.sin(lst)
    const sinLat = Math.sin(s.lat * DEG)
    const cosLat = Math.cos(s.lat * DEG)

    const sun = sunState(s.lat, s.lon, utcMs)
    this.sunAltDeg = sun.alt
    this.sunAzDeg = sun.az
    const moon = moonState(s.lat, s.lon, utcMs)
    moon.alt += refractionDeg(moon.alt)   // apparent altitude: rises a little early
    this.moon = moon

    const nelm = nelmFromSqm(s.sqm)
    const moonPen = moonPenaltyMag(s.illumPct, moon.alt)
    const twPen = twilightPenaltyMag(sun.alt)
    const k = extinctionCoeff(aod)
    const globalLim = nelm - moonPen - twPen
    this.magStopBound = globalLim   // Δm_ext, Δm_ld ≥ 0 ⇒ nothing fainter can show
    this.scores8 = domeScores8(s.lightDome)
    this.extK = k
    this.domeRatio = domeSkyRatio(s.sqm)
    this.buildLdLut()
    // Clouds by layer and altitude (transLut) dim each star; a full opaque deck
    // passes nothing. Fog (fogLut) adds extinction along the slant path.

    let visible = 0
    const cat = this.catalog
    if (cat) {
      const { sinDec, cosDec, mag, n } = cat
      const cRa = this.sCosRa, sRa = this.sSinRa
      for (let i = 0; i < n; i++) {
        // Records are mag-sorted: nothing past the limiting magnitude can show.
        if (mag[i] > globalLim) { this.sAlpha.fill(0, i); break }
        const cosHa = cosLst * cRa[i] + sinLst * sRa[i]
        const U0 = sinDec[i] * sinLat + cosDec[i] * cosLat * cosHa
        if (U0 <= -0.02) { this.sAlpha[i] = 0; continue }
        const U = refractU(U0)
        if (U <= 0) { this.sAlpha[i] = 0; continue }
        const sinHa = sinLst * cRa[i] - cosLst * sRa[i]
        const E = -cosDec[i] * sinHa * RF_SCALE
        const N = (sinDec[i] * cosLat - cosDec[i] * sinLat * cosHa) * RF_SCALE
        this.sE[i] = E; this.sN[i] = N; this.sU[i] = U
        const dmLd = this.ldDm(E, N, U)
        const ix = lutIx(U)
        const dmExt = k * (airmass(U) - 1) + fl[ix]
        const margin = globalLim - dmLd - dmExt - mag[i]
        if (margin <= 0) { this.sAlpha[i] = 0; continue }
        visible += tl[ix]        // a star behind cloud counts as partly seen
        this.sAlpha[i] = starAlpha(margin) * tl[ix]
      }
      this.groupStars(cat, globalLim - FAINT_COLOR_MARGIN)
    }

    // Planets: the same visibility model as catalog stars.
    this.planets.forEach((pl, i) => {
      const ra = pl.raDeg * DEG, dec = pl.decDeg * DEG
      const ha = lst - ra, cosHa = Math.cos(ha)
      const sd = Math.sin(dec), cd = Math.cos(dec)
      const U = refractU(sd * sinLat + cd * cosLat * cosHa)
      const E = -cd * Math.sin(ha) * RF_SCALE, N = (sd * cosLat - cd * sinLat * cosHa) * RF_SCALE
      this.plE[i] = E; this.plN[i] = N; this.plU[i] = U
      if (U <= 0) { this.plAlpha[i] = 0; return }
      const margin = globalLim - this.ldDm(E, N, U)
        - k * (airmass(U) - 1) - fl[lutIx(U)] - pl.mag
      this.plAlpha[i] = margin > 0 ? starAlpha(margin) * tl[lutIx(U)] : 0
    })

    // Band + zodiacal layer inputs: frame matrices and global brightness scales.
    // Per-direction dimming (light dome, extinction) happens per pixel in
    // drawMwLayer; everything global — moon, twilight, LP washout, cloud —
    // folds into one scale here (same 10^(−0.4·Δm) mapping as washoutFactor).
    this.mGal = enuToGalMatrix(s.lat, lst)
    this.mEcl = enuToEclMatrix(s.lat, lst, utcMs)
    this.bandScale = (MW_GAIN / 255) * mwLpFactor(s.sqm)
      * Math.exp(-LN10_04 * (moonPen + twPen))
    this.zodScale = ZL_GAIN * zodiacalGate(s.sqm, sun.alt, moonPen)
    if (this.dsoList.length) {
      const enu = (ra: number, dec: number, out: Float32Array, o: number) => {
        const ha = lst - ra, cosHa = Math.cos(ha)
        const sd = Math.sin(dec), cd = Math.cos(dec)
        out[o + 2] = refractU(sd * sinLat + cd * cosLat * cosHa)
        out[o] = -cd * Math.sin(ha) * RF_SCALE
        out[o + 1] = (sd * cosLat - cd * sinLat * cosHa) * RF_SCALE
      }
      const st = SkyRenderer.DSO_STEP
      this.dsoList.forEach((d, i) => {
        const ra = d.raDeg * DEG, dec = d.decDeg * DEG
        enu(ra, dec, this.dsoEnu, 9 * i)
        enu(ra, dec + st, this.dsoEnu, 9 * i + 3)
        enu(ra + st / Math.cos(dec), dec, this.dsoEnu, 9 * i + 6)
      })
    }
    const sunLamRad = sun.eclipticLonDeg * DEG
    this.sunEclCos = Math.cos(sunLamRad)
    this.sunEclSin = Math.sin(sunLamRad)

    // Grain points: unresolved starlight along the band. Same per-point math as
    // catalog stars, but alpha-scaled by texture luma and gated on darkness.
    const grain = this.grain
    const gFac = grainDarknessFactor(globalLim)
    this.grainOn = !!grain && gFac > 0.02
    if (grain && this.grainOn) {
      const cRa = this.gCosRa, sRa = this.gSinRa
      for (let i = 0; i < grain.n; i++) {
        const cosHa = cosLst * cRa[i] + sinLst * sRa[i]
        const U0 = grain.sinDec[i] * sinLat + grain.cosDec[i] * cosLat * cosHa
        if (U0 <= -0.02) { this.gAlpha[i] = 0; continue }
        const U = refractU(U0)
        if (U <= 0) { this.gAlpha[i] = 0; continue }
        const sinHa = sinLst * cRa[i] - cosLst * sRa[i]
        const E = -grain.cosDec[i] * sinHa * RF_SCALE
        const N = (grain.sinDec[i] * cosLat - grain.cosDec[i] * sinLat * cosHa) * RF_SCALE
        this.gE[i] = E; this.gN[i] = N; this.gU[i] = U
        const gix = lutIx(U)
        const dm = this.ldDm(E, N, U) + k * (airmass(U) - 1) + fl[gix]
        this.gAlpha[i] = GRAIN_ALPHA * grain.w[i] * Math.exp(-LN10_04 * dm) * gFac * tl[gix]
      }
    }

    // Figure vertices and label anchors: same rotation, no visibility gating.
    const fig = this.figures
    if (fig) {
      const cRa = this.fCosRa, sRa = this.fSinRa
      for (let i = 0; i < fig.n; i++) {
        const cosHa = cosLst * cRa[i] + sinLst * sRa[i]
        const sinHa = sinLst * cRa[i] - cosLst * sRa[i]
        this.fU[i] = refractU(fig.sinDec[i] * sinLat + fig.cosDec[i] * cosLat * cosHa)
        this.fE[i] = -fig.cosDec[i] * sinHa * RF_SCALE
        this.fN[i] = (fig.sinDec[i] * cosLat - fig.cosDec[i] * sinLat * cosHa) * RF_SCALE
      }
      const labelEnu = (labels: FigureLabel[], out: Float32Array) => {
        labels.forEach((l, j) => {
          const ha = lst - l.raRad
          const cosHa = Math.cos(ha)
          out[3 * j + 2] = refractU(l.sinDec * sinLat + l.cosDec * cosLat * cosHa)
          out[3 * j] = -l.cosDec * Math.sin(ha) * RF_SCALE
          out[3 * j + 1] = (l.sinDec * cosLat - l.cosDec * sinLat * cosHa) * RF_SCALE
        })
      }
      labelEnu(fig.constellationLabels, this.conLabelEnu)
      labelEnu(fig.asterismLabels, this.astLabelEnu)
      this.figTicked = true
    }

    return {
      visibleCount: Math.round(visible),
      limitingMag: Math.max(0, globalLim),
      moon,
      sunAlt: sun.alt,
    }
  }

  /** Stereographic projection in device pixels; matches the SVG overlay exactly. */
  private camera() {
    const h = this.headingDeg * DEG
    const t = this.tiltDeg * DEG
    const sinH = Math.sin(h), cosH = Math.cos(h)
    const sinT = Math.sin(t), cosT = Math.cos(t)
    return {
      // ENU basis vectors
      fx: sinH * cosT, fy: cosH * cosT, fz: sinT,          // forward
      rx: cosH, ry: -sinH, rz: 0,                          // right
      ux: -sinH * sinT, uy: -cosH * sinT, uz: cosT,        // up
      F: F_SVG * (this.W / 180),
      cx: this.W / 2,
      cy: this.H * (100 / 120),
    }
  }

  private projectAltAz(cam: ReturnType<SkyRenderer['camera']>, altDeg: number, azDeg: number, scale = 1) {
    const alt = altDeg * DEG, az = azDeg * DEG
    const E = Math.cos(alt) * Math.sin(az)
    const N = Math.cos(alt) * Math.cos(az)
    const U = Math.sin(alt)
    const dz = E * cam.fx + N * cam.fy + U * cam.fz
    if (dz <= 0.001) return null
    const k = (2 * cam.F) / (1 + dz)
    const dx = E * cam.rx + N * cam.ry + U * cam.rz
    const dy = E * cam.ux + N * cam.uy + U * cam.uz
    return {
      x: (cam.cx + k * dx) * scale,
      y: (cam.cy - k * dy) * scale,
    }
  }

  render() {
    // Guards the pre-measurement window: W/H start at 0 until the first
    // ResizeObserver delivery calls setSize, and a draw before that turns
    // the diffuse-canvas scale factor into Infinity (NaN gradient stops).
    if (!this.statics || this.W < 1 || this.H < 1) return
    const cam = this.camera()
    this.drawDiffuse(cam)
    const ctx = this.ctx
    ctx.globalCompositeOperation = 'source-over'
    ctx.globalAlpha = 1
    ctx.clearRect(0, 0, this.W, this.H)
    ctx.drawImage(this.diffuse, 0, 0, this.W, this.H)
    // Full-res noise at ~2% alpha: dithers away Mach banding in the smooth
    // upscaled gradients and reads as faint sensor grain, not a pattern.
    if (!this.noisePattern) this.noisePattern = ctx.createPattern(this.noiseCanvas, 'repeat')
    if (this.noisePattern) {
      ctx.globalAlpha = 0.02
      ctx.fillStyle = this.noisePattern
      ctx.fillRect(0, 0, this.W, this.H)
      ctx.globalAlpha = 1
    }
    this.drawDsoSprites(cam)
    this.drawGrain(cam)
    this.drawFigures(cam)
    this.drawStars(cam)
    this.drawPlanets(cam)
    this.drawMoon(cam)
    this.drawLabels(cam)
    ctx.globalAlpha = 1
  }

  /** Star/label size scale in device px: grows gently (sqrt, capped) with the
   *  card width so points stay near-point and text stays readable. */
  private rScale() {
    const cssW = this.W / this.dpr
    return this.dpr * Math.min(1.7, Math.max(0.75, Math.sqrt(cssW / 420)))
  }

  // ── Diffuse light: sky gradient, dome glows, MW band, moon halo, haze, clouds ──
  private drawDiffuse(cam: ReturnType<SkyRenderer['camera']>) {
    const d = this.dctx
    const s = this.statics!
    const w = this.diffuse.width, h = this.diffuse.height
    const scale = w / this.W
    // Center-of-frame horizon (stereographic R = 2F·tan(θ/2)); the soft
    // gradients anchored here don't need the horizon's edge curvature.
    const horizonY = (cam.cy + 2 * cam.F * Math.tan(this.tiltDeg * DEG / 2)) * scale

    d.globalCompositeOperation = 'source-over'
    d.globalAlpha = 1

    // 1. Sky background gradient (zenith → horizon), horizon color below.
    const bg = skyBackground(s.sqm, this.sunAltDeg, this.cloudFrac)
    const grad = d.createLinearGradient(0, Math.min(0, horizonY - h), 0, Math.max(1, horizonY))
    grad.addColorStop(0, rgb(bg.zenith))
    grad.addColorStop(1, rgb(bg.horizon))
    d.fillStyle = grad
    d.fillRect(0, 0, w, h)

    // 2. Light-dome glows: warm radial gradients anchored just above the horizon.
    // Scores are the raw (unbounded) Walker-kernel index — downtown cores reach
    // the thousands — so both radius and opacity must saturate: the sky
    // background gradient carries overall urban brightness, and the glows keep
    // a horizon-weighted falloff instead of flooding the frame to one color.
    if (s.lightDome) {
      // Low/mid decks reflect city light back down most; thin cirrus a little.
      const cloudBoost = 1 + 0.8 * Math.max(this.clouds.low, this.clouds.mid) + 0.3 * this.clouds.high
      const tint = domeGlowColor(s.sqm)
      for (const dir of LD_DIRS) {
        const score = s.lightDome.scores[dir] ?? 0
        if (score < 0.03) continue
        const pos = this.projectAltAz(cam, 3, LD_DIR_AZ[dir], scale)
        if (!pos) continue
        const r = Math.min(0.7 * w, (30 + 18 * Math.log1p(score)) / 200 * w * 1.9)
        const op = Math.min(0.34, (0.12 + 0.15 * Math.log1p(score)) * cloudBoost)
        const g = d.createRadialGradient(pos.x, pos.y, 0, pos.x, pos.y, r)
        g.addColorStop(0, rgb(tint.inner, op))
        g.addColorStop(0.4, rgb(tint.outer, op * 0.45))
        g.addColorStop(1, rgb(tint.outer, 0))
        d.fillStyle = g
        d.fillRect(pos.x - r, pos.y - r, 2 * r, 2 * r)
      }
    }

    // 3. Milky Way band + zodiacal light: per-pixel sky-texture layer rendered
    // at 1/MW_RES_DIV resolution, composited additively with a slight blur so
    // the upscale stays soft (the grain pass supplies high-frequency detail).
    if ((this.mwTex && this.bandScale > 0.001) || this.zodScale > 0.01) {
      this.drawMwLayer(cam)
      // The 1/8→1/3 smoothed upscale is blur enough; ctx.filter would cost
      // several ms of software convolution per frame.
      d.globalCompositeOperation = 'lighter'
      d.drawImage(this.mwCanvas, 0, 0, w, h)
      d.globalCompositeOperation = 'source-over'
    }

    // 4. Moon halo (drawn before haze/clouds so they sit in front of it).
    // Fades with cloud cover — fully hidden behind a 100% overcast deck.
    const moon = this.moon
    const moonT = moon && moon.alt > 0
      ? moonCloudTransmission(this.clouds, Math.sin(moon.alt * DEG)) : 0
    if (moon && moon.alt > 0 && s.illumPct >= 1 && moonT > 0.03) {
      const pos = this.projectAltAz(cam, moon.alt, moon.az, scale)
      if (pos) {
        const illum = s.illumPct / 100
        const aod = this.aod ?? 0.10
        const { mid, high } = this.clouds
        // Aureole radius in angular terms: ~2.5° crescent → ~8° full moon,
        // swelling with aerosols and with thin cloud, which scatters moonlight
        // into a wider, brighter glow (cam.F ≈ px per radian at frame center).
        const r = cam.F * (0.04 + 0.10 * illum) * (1 + 2 * aod) * (1 + 1.2 * high + 0.6 * mid) * scale
        const op = Math.min(0.6, (0.10 + 0.45 * illum) * moonT * (1 + 0.6 * (high + mid)))
        const g = d.createRadialGradient(pos.x, pos.y, 0, pos.x, pos.y, r)
        g.addColorStop(0, `rgba(210,222,250,${op})`)
        g.addColorStop(0.35, `rgba(200,214,246,${op * 0.35})`)
        g.addColorStop(1, 'rgba(200,214,246,0)')
        d.globalCompositeOperation = 'lighter'
        d.fillStyle = g
        d.fillRect(pos.x - r, pos.y - r, 2 * r, 2 * r)
      }
    }
    d.globalCompositeOperation = 'source-over'

    // 5. Haze: aerosol scattering brightens the sky just above the horizon.
    const aodHaze = this.aod ?? 0.10
    const hazeAlpha = Math.min(0.5, 0.08 + 1.2 * aodHaze)
    const hazeTop = horizonY - h * 0.22
    if (horizonY > 0) {
      const hg = d.createLinearGradient(0, hazeTop, 0, horizonY)
      const hc: [number, number, number] = [
        Math.min(255, bg.horizon[0] + 26),
        Math.min(255, bg.horizon[1] + 26),
        Math.min(255, bg.horizon[2] + 30),
      ]
      hg.addColorStop(0, rgb(hc, 0))
      hg.addColorStop(1, rgb(hc, hazeAlpha))
      d.fillStyle = hg
      d.fillRect(0, Math.max(0, hazeTop), w, Math.min(h, horizonY) - Math.max(0, hazeTop))
    }

    // 6. Cloud veils and fog: even layers (the forecast gives cover, not cloud
    // positions), denser toward the horizon. Opaque low/mid decks are dark,
    // lit from below by city light; thin cirrus is a pale sheen that only
    // shows where city light or the moon catches it; fog hugs the horizon.
    const lpFrac = Math.min(1, Math.max(0, (22.0 - s.sqm) / 4.5))
    const moonLight = moon && moon.alt > 0 ? (s.illumPct / 100) * Math.sqrt(Math.sin(moon.alt * DEG)) : 0
    const lit = Math.max(lpFrac, moonLight)
    const mix = (a: readonly number[], b: readonly number[], t: number) =>
      [0, 1, 2].map(j => a[j] + (b[j] - a[j]) * t) as [number, number, number]
    const { low, mid, high } = this.clouds
    if (low + mid > 0.01) {
      const c = mix(mix([28, 31, 38], [74, 66, 62], lpFrac), [70, 74, 84], 0.6 * moonLight)
      this.fillVeil(cam, scale, U => 0.92 * veilCover(this.clouds, U).opaque, c)
    }
    if (high > 0.01) {
      const c = mix([60, 66, 80], [130, 128, 135], lit)
      this.fillVeil(cam, scale, U => 0.32 * veilCover(this.clouds, U).thin * (0.35 + 0.65 * lit), c)
    }
    if (this.visibilityM != null && this.visibilityM < 5000) {
      const c = mix([46, 48, 54], [140, 136, 132], lit)
      this.fillVeil(cam, scale, U => 0.9 * (1 - Math.exp(-fogTau(this.visibilityM, U))), c)
    }
  }

  /**
   * Fill the diffuse canvas with a color whose alpha varies with altitude
   * (alphaAt(sin alt)), sampled at altitudes along the view's center column.
   */
  private fillVeil(cam: Cam, scale: number, alphaAt: (U: number) => number, c: [number, number, number]) {
    const d = this.dctx
    const stops: { y: number; a: number }[] = []
    for (const alt of [0, 2, 5, 10, 18, 30, 45, 65, 89]) {
      const p = this.projectAltAz(cam, alt, this.headingDeg, scale)
      if (p) stops.push({ y: p.y, a: Math.min(1, Math.max(0, alphaAt(Math.sin(alt * DEG)))) })
    }
    if (stops.length < 2 || stops.every(st => st.a < 0.005)) return
    const y1 = stops[0].y, y0 = stops[stops.length - 1].y
    if (Math.abs(y1 - y0) < 1) return
    const g = d.createLinearGradient(0, y0, 0, y1)
    for (const st of stops) g.addColorStop(Math.min(1, Math.max(0, (st.y - y0) / (y1 - y0))), rgb(c, st.a))
    d.fillStyle = g
    d.fillRect(0, 0, this.diffuse.width, this.diffuse.height)
  }

  // ── Milky Way band + zodiacal light: per-pixel ray pass at 1/6 resolution ────
  // For every pixel of the small layer: unproject to an ENU unit ray, rotate it
  // into galactic coordinates for a bilinear band-texture sample and into
  // ecliptic coordinates for the zodiacal cone, then apply the per-direction
  // dimming (light-dome tent + airmass extinction — global terms were already
  // folded into bandScale/zodScale at tick time).
  private drawMwLayer(cam: ReturnType<SkyRenderer['camera']>) {
    const mc = this.mwCanvas
    const w = mc.width, h = mc.height
    if (!this.mwImage) this.mwImage = this.mwCtx.createImageData(w, h)
    const px = this.mwImage.data
    px.fill(0)

    const tex = this.mwTex
    const bandOn = !!tex && this.bandScale > 0.001
    const zodOn = this.zodScale > 0.01
    const scale = w / this.W
    const cx = cam.cx * scale, cy = cam.cy * scale, F = cam.F * scale
    const m = this.mGal, me = this.mEcl
    const k = this.extK
    const bandScale = this.bandScale, zodScale = this.zodScale
    const transLut = this.transLut, fogLut = this.fogLut
    const sunC = this.sunEclCos, sunS = this.sunEclSin
    const SIN_BMAX = Math.sin(MW_B_MAX * DEG)
    const COS_ELONG_MIN = -0.26     // ε ≳ 105°: zodiacal contribution < 1 luma

    for (let py = 0; py < h; py++) {
      // Inverse stereographic: with X,Y in units of 2F, the unit camera-space
      // ray is (2X, 2Y, 1−r²)/(1+r²) — exact and sqrt-free.
      const Y = (cy - (py + 0.5)) / (2 * F)
      for (let ix = 0; ix < w; ix++) {
        const X = (ix + 0.5 - cx) / (2 * F)
        const r2 = X * X + Y * Y
        const inv = 1 / (1 + r2)
        const lx = 2 * X * inv, ly = 2 * Y * inv, lz = (1 - r2) * inv
        const E = lx * cam.rx + ly * cam.ux + lz * cam.fx
        const N = lx * cam.ry + ly * cam.uy + lz * cam.fy
        const U = ly * cam.uz + lz * cam.fz            // cam.rz === 0
        if (U < 0) continue                            // below the horizon

        const dmLd = this.ldDm(E, N, U)
        const lix = U >= 1 ? 256 : (U * 256) | 0
        const att = Math.exp(-LN10_04 * (dmLd + k * (airmass(U) - 1) + fogLut[lix])) * transLut[lix]
        if (att < 0.02) continue

        let r = 0, g = 0, b = 0
        if (bandOn && tex) {
          const gz = m[6] * E + m[7] * N + m[8] * U
          if (gz > -SIN_BMAX && gz < SIN_BMAX) {
            const bDeg = Math.asin(gz) / DEG
            // Feather to 0 over the last BAND_EDGE_DEG (dso sprites are built to match).
            const edge = Math.min(1, (MW_B_MAX - Math.abs(bDeg)) / BAND_EDGE_DEG)
            const gx = m[0] * E + m[1] * N + m[2] * U
            const gy = m[3] * E + m[4] * N + m[5] * U
            const lDeg = (Math.atan2(gy, gx) / DEG + 360) % 360
            const { w: tw, h: th, data: td } = tex
            // Bilinear sample: wrap in longitude, clamp in latitude.
            const xf = (lDeg / 360) * tw - 0.5
            let x0 = Math.floor(xf)
            const fx = xf - x0
            x0 = ((x0 % tw) + tw) % tw
            const x1 = x0 + 1 === tw ? 0 : x0 + 1
            const yf = Math.min(th - 1, Math.max(0, ((MW_B_MAX - bDeg) / (2 * MW_B_MAX)) * th - 0.5))
            const y0 = Math.floor(yf)
            const fy = yf - y0
            const y1 = Math.min(th - 1, y0 + 1)
            const i00 = (y0 * tw + x0) << 2, i10 = (y0 * tw + x1) << 2
            const i01 = (y1 * tw + x0) << 2, i11 = (y1 * tw + x1) << 2
            const w00 = (1 - fx) * (1 - fy), w10 = fx * (1 - fy)
            const w01 = (1 - fx) * fy, w11 = fx * fy
            const s = bandScale * att * edge
            r += (td[i00] * w00 + td[i10] * w10 + td[i01] * w01 + td[i11] * w11) * s
            g += (td[i00 + 1] * w00 + td[i10 + 1] * w10 + td[i01 + 1] * w01 + td[i11 + 1] * w11) * s
            b += (td[i00 + 2] * w00 + td[i10 + 2] * w10 + td[i01 + 2] * w01 + td[i11 + 2] * w11) * s
          }
        }
        if (zodOn) {
          const ex = me[0] * E + me[1] * N + me[2] * U
          const ey = me[3] * E + me[4] * N + me[5] * U
          const cosElong = ex * sunC + ey * sunS
          if (cosElong > COS_ELONG_MIN) {
            const ez = me[6] * E + me[7] * N + me[8] * U
            const betaDeg = Math.asin(Math.max(-1, Math.min(1, ez))) / DEG
            const elongDeg = Math.acos(Math.min(1, cosElong)) / DEG
            const zb = zodiacalBrightness(elongDeg, betaDeg) * zodScale * att
            if (zb > 0.4) { r += zb; g += zb * 0.97; b += zb * 0.88 }   // warm white
          }
        }

        if (r + g + b < 1.2) continue
        // ±1-LSB ordered-ish dither so the smooth glow doesn't band at 8 bits.
        let hsh = (ix * 374761393 + py * 668265263) | 0
        hsh = Math.imul(hsh ^ (hsh >>> 13), 1274126177)
        const dith = (((hsh >>> 16) & 255) / 255 - 0.5) * 2.4
        const idx = (py * w + ix) << 2
        px[idx] = r + dith
        px[idx + 1] = g + dith
        px[idx + 2] = b + dith
        px[idx + 3] = 255
      }
    }
    this.mwCtx.putImageData(this.mwImage, 0, 0)
  }

  // ── Unresolved-starlight grain: dim 1px points at full resolution ────────────
  /**
   * Draw each deep-sky cutout at true size and orientation. North/east
   * offsets are projected, so the affine map from sprite pixels to the screen
   * carries the local scale, rotation, and the sky's east-left handedness.
   */
  private drawDsoSprites(cam: Cam) {
    const sheet = this.dsoSheet
    // Same scale and per-direction dimming as the band: the sprites are the
    // band's missing detail, so band + sprite stays the full photo at any site.
    if (!sheet || this.bandScale < 0.001) return
    const ctx = this.ctx
    const st = SkyRenderer.DSO_STEP
    const e = this.dsoEnu
    const proj = (o: number) => {
      const E = e[o], N = e[o + 1], U = e[o + 2]
      const dz = E * cam.fx + N * cam.fy + U * cam.fz
      if (dz <= 0.05) return null
      const k = (2 * cam.F) / (1 + dz)
      return { x: cam.cx + k * (E * cam.rx + N * cam.ry), y: cam.cy - k * (E * cam.ux + N * cam.uy + U * cam.uz) }
    }
    const size = this.dsoSize, c0 = size / 2
    ctx.save()
    ctx.globalCompositeOperation = 'lighter'
    for (let i = 0; i < this.dsoList.length; i++) {
      const U = e[9 * i + 2]
      if (U <= 0) continue
      const pc = proj(9 * i), pn = proj(9 * i + 3), pe = proj(9 * i + 6)
      if (!pc || !pn || !pe) continue
      const nx = (pn.x - pc.x) / st, ny = (pn.y - pc.y) / st       // px per radian north
      const ex = (pe.x - pc.x) / st, ey = (pe.y - pc.y) / st       // px per radian east
      const d = this.dsoList[i]
      const s = (2 * Math.tan((d.fieldDeg * DEG) / 2)) / size      // rad per sprite px
      const half = c0 * s * Math.hypot(nx, ny)
      if (pc.x + half < 0 || pc.x - half > this.W || pc.y + half < 0 || pc.y - half > this.H) continue
      const dmLd = this.ldDm(e[9 * i], e[9 * i + 1], U)
      const lix = U >= 1 ? 256 : (U * 256) | 0
      const att = Math.exp(-LN10_04 * (dmLd + this.extK * (airmass(U) - 1) + this.fogLut[lix])) * this.transLut[lix]
      ctx.globalAlpha = Math.min(1, this.bandScale * att)
      // sprite (col, row) → ξ = (c0 − col)s east, η = (c0 − row)s north
      ctx.setTransform(-s * ex, -s * ey, -s * nx, -s * ny,
        pc.x + c0 * s * (ex + nx), pc.y + c0 * s * (ey + ny))
      ctx.drawImage(sheet, d.sx, d.sy, size, size, 0, 0, size, size)
    }
    ctx.setTransform(1, 0, 0, 1, 0, 0)
    ctx.restore()
  }

  private drawGrain(cam: ReturnType<SkyRenderer['camera']>) {
    const grain = this.grain
    if (!grain || !this.grainOn) return
    const ctx = this.ctx
    const cssW = this.W / this.dpr
    const rScale = this.dpr * Math.min(1.7, Math.max(0.75, Math.sqrt(cssW / 420)))
    const s = Math.max(1, Math.round(0.8 * rScale))
    const half = s / 2
    const wLim = this.W + 2, hLim = this.H + 2
    ctx.fillStyle = 'rgb(206,211,224)'
    for (let i = 0; i < grain.n; i++) {
      const a = this.gAlpha[i]
      if (a <= 0.01) continue
      const E = this.gE[i], N = this.gN[i], U = this.gU[i]
      const dz = E * cam.fx + N * cam.fy + U * cam.fz
      if (dz <= 0.001) continue
      const k = (2 * cam.F) / (1 + dz)
      const x = cam.cx + k * (E * cam.rx + N * cam.ry)
      if (x < -2 || x > wLim) continue
      const y = cam.cy - k * (E * cam.ux + N * cam.uy + U * cam.uz)
      if (y < -2 || y > hLim) continue
      ctx.globalAlpha = a
      ctx.fillRect(x - half, y - half, s, s)
    }
    ctx.globalAlpha = 1
  }

  // ── Point stars, batched by drawn color (mag-ascending within each bin) ──────
  private drawStars(cam: ReturnType<SkyRenderer['camera']>) {
    const cat = this.catalog
    if (!cat) return
    const ctx = this.ctx
    const { mag } = cat
    const rScale = this.rScale()
    const wLim = this.W + 4, hLim = this.H + 4
    const TWO_PI = 2 * Math.PI

    const tw = this.twinkle, tSec = performance.now() / 1000
    const plot = (x: number, y: number, m: number, a: number, b: number, i: number) => {
      const r = starRadius(m) * rScale
      if (tw > 0 && m < 3.5) {
        // Scintillation: per-star frequency (3–8 Hz) and phase from the index,
        // stronger through more air (low stars) and for the brightest.
        const ph = ((i * 0.6180339887) % 1) * 2 * Math.PI
        const w = 2 * Math.PI * (3 + 5 * ((i * 0.7548776662) % 1))
        const n = 0.6 * Math.sin(w * tSec + ph) + 0.4 * Math.sin(1.7 * w * tSec + 2 * ph)
        const amp = tw * Math.min(2.5, Math.pow(airmass(this.sU[i]), 0.6)) * (m < 1.5 ? 1 : 0.6)
        a = Math.min(1, Math.max(0, a * (1 + amp * n)))
      }
      ctx.globalAlpha = a
      if (r <= 1.4) {
        // Sub-1.5px points: a rect is indistinguishable from a disc and cheaper.
        ctx.fillRect(x - r, y - r, 2 * r, 2 * r)
      } else {
        ctx.beginPath()
        ctx.arc(x, y, r, 0, TWO_PI)
        ctx.fill()
      }
      if (m < HALO_MAG) {
        // Additive glow in the star's own hue: the core saturates toward
        // white and the wing scales with brightness, like a photographic PSF.
        const strength = Math.min(1, (HALO_MAG - m) / 3)
        const hr = r * (3.2 + 2.6 * strength)
        ctx.globalAlpha = a * (0.16 + 0.42 * strength)
        ctx.globalCompositeOperation = 'lighter'
        ctx.drawImage(this.haloSprites[b], x - hr, y - hr, 2 * hr, 2 * hr)
        ctx.globalCompositeOperation = 'source-over'
      }
    }
    // This tick's visible stars, grouped by drawn color (groupStars): one
    // fillStyle per group, the faint (desaturated) half of each bin second.
    const gs = this.groupStart, idx = this.drawIdx
    for (let g = 0; g < 2 * COLOR_BINS; g++) {
      if (gs[g] === gs[g + 1]) continue
      const b = g >> 1
      const c = (g & 1 ? STAR_COLORS_FAINT : STAR_COLORS)[b]
      ctx.fillStyle = `rgb(${c[0]},${c[1]},${c[2]})`
      for (let j = gs[g]; j < gs[g + 1]; j++) {
        const i = idx[j]
        const E = this.sE[i], N = this.sN[i], U = this.sU[i]
        const dz = E * cam.fx + N * cam.fy + U * cam.fz
        if (dz <= 0.001) continue
        const k = (2 * cam.F) / (1 + dz)
        const x = cam.cx + k * (E * cam.rx + N * cam.ry)
        if (x < -4 || x > wLim) continue
        const y = cam.cy - k * (E * cam.ux + N * cam.uy + U * cam.uz)
        if (y < -4 || y > hLim) continue
        plot(x, y, mag[i], this.sAlpha[i], b, i)
      }
    }
    ctx.globalAlpha = 1
  }

  // ── Planets: steady discs in their own hue with a brightness-scaled glow ─────
  private drawPlanets(cam: Cam) {
    if (!this.planets.length) return
    const ctx = this.ctx
    const rScale = this.rScale()
    for (let i = 0; i < this.planets.length; i++) {
      const a = this.plAlpha[i]
      if (a <= 0) continue
      const E = this.plE[i], N = this.plN[i], U = this.plU[i]
      const dz = E * cam.fx + N * cam.fy + U * cam.fz
      if (dz <= 0.001) continue
      const k = (2 * cam.F) / (1 + dz)
      const x = cam.cx + k * (E * cam.rx + N * cam.ry)
      const y = cam.cy - k * (E * cam.ux + N * cam.uy + U * cam.uz)
      if (x < -20 || x > this.W + 20 || y < -20 || y > this.H + 20) continue
      const { mag, color } = this.planets[i]
      const r = starRadius(mag) * rScale * 1.1
      const t = U < 0.5 ? Math.min(1, reddenBins(U) / 8) : 0          // horizon reddening
      const c = color.map((v, j) => Math.round(v + (LOW_SUN_TINT[j] - v) * t))
      ctx.globalAlpha = a
      ctx.fillStyle = `rgb(${c[0]},${c[1]},${c[2]})`
      ctx.beginPath()
      ctx.arc(x, y, r, 0, 2 * Math.PI)
      ctx.fill()
      if (mag < HALO_MAG + 1) {
        const strength = Math.min(1, (HALO_MAG + 1 - mag) / 4)
        const hr = r * (3.4 + 3 * strength)
        ctx.globalAlpha = a * (0.2 + 0.45 * strength)
        ctx.globalCompositeOperation = 'lighter'
        ctx.drawImage(this.planetHalos[i], x - hr, y - hr, 2 * hr, 2 * hr)
        ctx.globalCompositeOperation = 'source-over'
      }
    }
    ctx.globalAlpha = 1
  }

  // ── Constellation + asterism figures ─────────────────────────────────────────
  private drawFigures(cam: Cam) {
    const fig = this.figures
    const { constellations, asterisms } = this.layers
    if (!fig || !this.figTicked || (!constellations && !asterisms)) return
    const ctx = this.ctx
    const rScale = this.rScale()
    // An annotation, not sky light: it stays legible under cloud, only softened.
    const dim = 1 - 0.35 * this.cloudFrac
    ctx.save()
    ctx.lineCap = 'round'
    ctx.lineJoin = 'round'
    if (constellations) this.strokeLayer(cam, fig.constellations, CON_LINE, dim, rScale, false)
    if (asterisms) {
      this.strokeLayer(cam, fig.pointers, PTR_LINE, dim, rScale, true)
      this.strokeLayer(cam, fig.asterisms, AST_LINE, dim, rScale, false)
    }
    ctx.restore()
  }

  /**
   * Stroke one figure layer. Each segment is sampled as ≤3° chords along its
   * great circle (stereographic bends it into an arc), clipped exactly at the
   * horizon crossing, and trimmed back from each star so the line stops short
   * of the star's disc. Segments bucket by altitude into three alpha levels.
   */
  private strokeLayer(
    cam: Cam, layer: FigureLayer, style: readonly [number, number, number, number, number],
    dim: number, rScale: number, dashed: boolean,
  ) {
    const fig = this.figures!
    const { segs, steps } = layer
    const fE = this.fE, fN = this.fN, fU = this.fU, mag = fig.mag
    const xs = this.px, ys = this.py
    const W = this.W, H = this.H
    const paths = [new Path2D(), new Path2D(), new Path2D()]
    const used = [false, false, false]
    const gapPad = 2.2 * this.dpr

    for (let s = 0; s < steps.length; s++) {
      const a = segs[2 * s], b = segs[2 * s + 1]
      const Ua = fU[a], Ub = fU[b]
      if (Ua <= 0 && Ub <= 0) continue
      // Along the chord a→b, U is linear in t and normalizing never flips its
      // sign, so U = 0 at t* = Ua/(Ua−Ub) is the exact horizon crossing.
      let t0 = 0, t1 = 1, gapA = true, gapB = true
      if (Ua < 0) { t0 = Ua / (Ua - Ub); gapA = false }
      else if (Ub < 0) { t1 = Ua / (Ua - Ub); gapB = false }
      const Ea = fE[a], Na = fN[a], Eb = fE[b], Nb = fN[b]
      const n = steps[s]
      let cnt = 0, behind = false
      let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity
      for (let k = 0; k <= n; k++) {
        const t = t0 + ((t1 - t0) * k) / n
        let E = Ea + (Eb - Ea) * t, N = Na + (Nb - Na) * t, U = Ua + (Ub - Ua) * t
        const inv = 1 / Math.sqrt(E * E + N * N + U * U)
        E *= inv; N *= inv; U *= inv
        const dz = E * cam.fx + N * cam.fy + U * cam.fz
        if (dz < -0.8) { behind = true; break }   // near the antipode: off-frame
        const kk = (2 * cam.F) / (1 + dz)
        const x = cam.cx + kk * (E * cam.rx + N * cam.ry)
        const y = cam.cy - kk * (E * cam.ux + N * cam.uy + U * cam.uz)
        xs[cnt] = x; ys[cnt] = y; cnt++
        if (x < minX) minX = x
        if (x > maxX) maxX = x
        if (y < minY) minY = y
        if (y > maxY) maxY = y
      }
      if (behind || maxX < 0 || minX > W || maxY < 0 || minY > H) continue

      // Trim the star ends back along the polyline.
      let i0 = 0, rem = gapA ? starRadius(mag[a]) * rScale + gapPad : 0
      while (rem > 0 && i0 < cnt - 1) {
        const dx = xs[i0 + 1] - xs[i0], dy = ys[i0 + 1] - ys[i0]
        const L = Math.hypot(dx, dy)
        if (L > rem) { xs[i0] += (dx * rem) / L; ys[i0] += (dy * rem) / L; rem = 0 }
        else { rem -= L; i0++ }
      }
      if (rem > 0) continue
      let i1 = cnt - 1
      rem = gapB ? starRadius(mag[b]) * rScale + gapPad : 0
      while (rem > 0 && i1 > i0) {
        const dx = xs[i1 - 1] - xs[i1], dy = ys[i1 - 1] - ys[i1]
        const L = Math.hypot(dx, dy)
        if (L > rem) { xs[i1] += (dx * rem) / L; ys[i1] += (dy * rem) / L; rem = 0 }
        else { rem -= L; i1-- }
      }
      if (rem > 0 || i1 <= i0) continue

      // Altitude of the visible part's midpoint (≈ asin U, degrees).
      const altMid = Math.asin(Math.max(0, Math.min(1, Ua + (Ub - Ua) * ((t0 + t1) / 2)))) / DEG
      const bucket = altMid < 4 ? 0 : altMid < 9 ? 1 : 2
      const p = paths[bucket]
      p.moveTo(xs[i0], ys[i0])
      for (let j = i0 + 1; j <= i1; j++) p.lineTo(xs[j], ys[j])
      used[bucket] = true
    }

    const ctx = this.ctx
    const [r, g, bl, alpha, width] = style
    ctx.lineWidth = width * rScale
    ctx.setLineDash(dashed ? [3 * rScale, 4 * rScale] : [])
    for (let k = 0; k < 3; k++) {
      if (!used[k]) continue
      ctx.strokeStyle = `rgba(${r},${g},${bl},${(alpha * LINE_FADE[k] * dim).toFixed(3)})`
      ctx.stroke(paths[k])
    }
  }

  // ── Labels: bright stars → asterisms → constellations, greedy de-overlap ─────
  private drawLabels(cam: Cam) {
    const ctx = this.ctx
    const rScale = this.rScale()
    const W = this.W, H = this.H
    const boxes: number[] = []   // packed x0, y0, x1, y1
    // Per box: the target it marks (lowercase), so a label naming that same
    // object (the Pleiades label beside the Pleiades marker) isn't blocked by it.
    const owners: (string | null)[] = []
    const reserve = (x0: number, y0: number, x1: number, y1: number, owner: string | null = null) => {
      boxes.push(x0, y0, x1, y1)
      owners.push(owner)
    }
    const pad = 2 * this.dpr
    // The SVG compass ribbon covers viewBox y 110.5–119.5: keep text above it.
    const yMax = H * (110 / 120)
    const free = (x0: number, y0: number, x1: number, y1: number, self: string | null = null) => {
      if (x0 < 0 || y0 < 0 || x1 > W || y1 > yMax) return false
      for (let i = 0; i < boxes.length; i += 4) {
        if (self !== null && owners[i >> 2] === self) continue
        if (x0 < boxes[i + 2] + pad && x1 > boxes[i] - pad && y0 < boxes[i + 3] + pad && y1 > boxes[i + 1] - pad) {
          return false
        }
      }
      return true
    }
    const proj = (E: number, N: number, U: number) => {
      const dz = E * cam.fx + N * cam.fy + U * cam.fz
      if (dz <= 0.001) return null
      const k = (2 * cam.F) / (1 + dz)
      return { x: cam.cx + k * (E * cam.rx + N * cam.ry), y: cam.cy - k * (E * cam.ux + N * cam.uy + U * cam.uz) }
    }

    // The moon disc is reserved so no name lands on it.
    const moon = this.moon
    if (moon && moon.alt > 0) {
      const pos = this.projectAltAz(cam, moon.alt, moon.az)
      if (pos) {
        const mr = Math.max(4, cam.F * MOON_ANG_RADIUS * MOON_SIZE_BOOST) + 2 * this.dpr
        reserve(pos.x - mr, pos.y - mr, pos.x + mr, pos.y + mr)
      }
    }
    // SVG target markers sit on top of the canvas: reserve each marker and its
    // persistent name.
    const u = W / 180   // device px per SVG viewBox unit
    for (const mk of this.markers) {
      const pos = this.projectAltAz(cam, mk.alt, mk.az)
      if (!pos) continue
      const owner = mk.name.toLowerCase()
      const r = Math.max(1.6, mk.r) * u
      reserve(pos.x - r, pos.y - r, pos.x + r, pos.y + r, owner)
      if (mk.label) {
        // SkyDome draws it at +labelDx, baseline +0.35em, mono ~0.66em/char.
        const fs = mk.labelUnits * u, x0 = pos.x + mk.labelDx * u
        reserve(x0, pos.y - 0.45 * fs, x0 + mk.label.length * 0.66 * fs, pos.y + 0.6 * fs, owner)
      }
    }

    ctx.save()
    ctx.textBaseline = 'alphabetic'
    // 1. Brightest named stars: right of the star, else left of it.
    const cat = this.catalog
    if (cat && this.layers.starNames) {
      const fs = Math.round(10 * rScale)
      ctx.font = `${fs}px "IBM Plex Mono", monospace`
      ctx.fillStyle = 'rgba(200,212,238,0.72)'
      ctx.textAlign = 'left'
      for (const [i, name] of cat.names) {
        if (!this.labelIdx.has(i) || this.sAlpha[i] <= 0) continue
        const p = proj(this.sE[i], this.sN[i], this.sU[i])
        if (!p) continue
        const text = name.toUpperCase()
        const w = this.textWidth(`star${fs}`, text)
        const y = p.y + 1.8 * rScale
        for (const x of [p.x + 3 * rScale, p.x - 3 * rScale - w]) {
          if (!free(x, y - fs * 0.75, x + w, y + fs * 0.2)) continue
          reserve(x, y - fs * 0.75, x + w, y + fs * 0.2)
          ctx.fillText(text, x, y)
          break
        }
      }
    }

    // Then reserve the bright star discs (records are mag-sorted, so this is a
    // short prefix) so no figure name lands on one.
    if (cat) {
      for (let i = 0; i < cat.n && cat.mag[i] < 2.5; i++) {
        if (this.sAlpha[i] <= 0) continue
        const p = proj(this.sE[i], this.sN[i], this.sU[i])
        if (!p) continue
        const r = starRadius(cat.mag[i]) * rScale
        reserve(p.x - r, p.y - r, p.x + r, p.y + r)
      }
    }

    const fig = this.figures
    if (fig && this.figTicked) {
      const dim = 1 - 0.35 * this.cloudFrac
      const centered = (
        labels: FigureLabel[], enu: Float32Array, text: (l: FigureLabel) => string,
        font: string, fs: number, rgbStr: string, alpha: number, offsets: readonly (readonly [number, number])[],
      ) => {
        for (let j = 0; j < labels.length; j++) {
          const U = enu[3 * j + 2]
          if (U < 0.035) continue                      // anchor ≥ 2° above the horizon
          const p = proj(enu[3 * j], enu[3 * j + 1], U)
          if (!p) continue
          const t = text(labels[j])
          const w = this.textWidth(font, t)
          const altFade = Math.min(1, (Math.asin(U) / DEG - 2) / 8)
          const self = labels[j].name.toLowerCase()
          // Offsets: [dx in half-label-widths + gap, dy in font sizes].
          const sideGap = w / 2 + 0.8 * fs
          for (const [ox, oy] of labels[j].compact ? COMPACT_OFFSETS : offsets) {
            const x = p.x + ox * sideGap, y = p.y + oy * fs
            const box = [x - w / 2, y - fs * 0.5, x + w / 2, y + fs * 0.5] as const
            if (!free(box[0], box[1], box[2], box[3], self)) continue
            reserve(box[0], box[1], box[2], box[3])
            ctx.fillStyle = `rgba(${rgbStr},${(alpha * (0.4 + 0.6 * altFade) * dim).toFixed(3)})`
            ctx.fillText(t, x, y)
            break
          }
        }
      }
      // Label-only groups: below, above, right, left — never on the stars.
      const COMPACT_OFFSETS = [[0, 1.1], [0, -1.1], [1, 0], [-1, 0]] as const
      ctx.textAlign = 'center'
      ctx.textBaseline = 'middle'
      // 2. Asterisms: warm, title case, matching their line color.
      if (this.layers.asterisms) {
        const fs = Math.round(9.5 * rScale)
        ctx.font = `500 ${fs}px "IBM Plex Sans", system-ui, sans-serif`
        setLetterSpacing(ctx, 0.02 * fs)
        centered(fig.asterismLabels, this.astLabelEnu, l => l.name, `ast${fs}`, fs, '232,204,148', 0.82, [[0, 0], [0, 1.4], [0, -1.4]])
      }
      // 3. Constellations: spaced small caps, the quietest layer.
      if (this.layers.constellations) {
        const fs = Math.round(8.5 * rScale)
        ctx.font = `500 ${fs}px "IBM Plex Sans", system-ui, sans-serif`
        setLetterSpacing(ctx, 0.22 * fs)
        centered(fig.constellationLabels, this.conLabelEnu, l => l.name.toUpperCase(), `con${fs}`, fs, '138,162,214', 0.62, [[0, 0], [0, 1.3], [0, -1.3]])
      }
      setLetterSpacing(ctx, 0)
    }
    ctx.restore()
  }

  // ── Moon disc with phase (terminator ellipse) ────────────────────────────────
  private drawMoon(cam: ReturnType<SkyRenderer['camera']>) {
    const moon = this.moon
    const s = this.statics!
    if (!moon || moon.alt <= 0) return
    // The disc dims behind cloud and disappears entirely at full overcast.
    const cloudDim = moonCloudTransmission(this.clouds, Math.sin(moon.alt * DEG))
    if (cloudDim < 0.03) return
    const pos = this.projectAltAz(cam, moon.alt, moon.az)
    if (!pos) return
    const ctx = this.ctx
    // True-to-sky scale ×MOON_SIZE_BOOST (center-of-frame scale is cam.F px/rad).
    const r = Math.max(4, cam.F * MOON_ANG_RADIUS * MOON_SIZE_BOOST)

    // Screen-space "toward zenith" at the moon's position.
    const upPos = this.projectAltAz(cam, Math.min(89.9, moon.alt + 2), moon.az)
    let upX = 0, upY = -1
    if (upPos) {
      const dx = upPos.x - pos.x, dy = upPos.y - pos.y
      const len = Math.hypot(dx, dy)
      if (len > 1e-6) { upX = dx / len; upY = dy / len }
    }
    // Position angle of the bright limb: bearing from moon toward the sun,
    // measured from zenith direction, positive toward increasing azimuth.
    const dAz = (this.sunAzDeg - moon.az) * DEG
    const sAlt = this.sunAltDeg * DEG, mAlt = moon.alt * DEG
    const chi = Math.atan2(
      Math.cos(sAlt) * Math.sin(dAz),
      Math.sin(sAlt) * Math.cos(mAlt) - Math.cos(sAlt) * Math.sin(mAlt) * Math.cos(dAz),
    )
    // Rotate screen-up by chi (screen y is down, so "toward +azimuth" is clockwise).
    const limbAngle = Math.atan2(upY, upX) + chi

    const k = Math.min(1, Math.max(0, s.illumPct / 100))
    const lowAlt = Math.min(1, Math.max(0, (15 - moon.alt) / 15))
    const bright = `rgb(${Math.round(238 - 6 * lowAlt)},${Math.round(236 - 30 * lowAlt)},${Math.round(226 - 60 * lowAlt)})`

    ctx.save()
    ctx.translate(pos.x, pos.y)
    ctx.rotate(limbAngle)
    ctx.globalAlpha = cloudDim
    // Shadowed disc (earthshine hint)
    ctx.beginPath()
    ctx.arc(0, 0, r, 0, 2 * Math.PI)
    ctx.fillStyle = 'rgba(58,62,74,0.85)'
    ctx.fill()
    // Lit region: bright-limb semicircle (+x) closed by the terminator ellipse.
    const rx = r * Math.abs(2 * k - 1)
    ctx.beginPath()
    ctx.arc(0, 0, r, -Math.PI / 2, Math.PI / 2)
    if (k >= 0.5) {
      ctx.ellipse(0, 0, rx, r, 0, Math.PI / 2, 3 * Math.PI / 2, false)  // bulge past center
    } else {
      ctx.ellipse(0, 0, rx, r, 0, Math.PI / 2, -Math.PI / 2, true)      // crescent
    }
    ctx.closePath()
    ctx.fillStyle = bright
    ctx.fill()
    ctx.restore()
  }
}

/** Tiling grey-noise canvas for the anti-banding overlay (deterministic hash). */
function makeNoiseCanvas(size: number): HTMLCanvasElement {
  const c = document.createElement('canvas')
  c.width = c.height = size
  const ctx = c.getContext('2d')!
  const img = ctx.createImageData(size, size)
  const px = img.data
  for (let i = 0; i < size * size; i++) {
    let h = (i * 2654435761) | 0
    h = Math.imul(h ^ (h >>> 15), 2246822519)
    h = Math.imul(h ^ (h >>> 13), 3266489917)
    const v = ((h ^ (h >>> 16)) >>> 24) & 255
    const idx = i << 2
    px[idx] = px[idx + 1] = px[idx + 2] = v
    px[idx + 3] = 255
  }
  ctx.putImageData(img, 0, 0)
  return c
}

/** Soft glow sprite in a star's hue: a steep core plus a long faint wing,
 *  roughly a seeing-blurred PSF rather than a flat disc. */
function makeHaloSprite(size: number, c: readonly [number, number, number]): HTMLCanvasElement {
  const cv = document.createElement('canvas')
  cv.width = cv.height = size
  const ctx = cv.getContext('2d')!
  const h = size / 2
  const g = ctx.createRadialGradient(h, h, 0, h, h, h)
  const [r, gr, b] = c
  g.addColorStop(0, `rgba(${r},${gr},${b},0.9)`)
  g.addColorStop(0.12, `rgba(${r},${gr},${b},0.45)`)
  g.addColorStop(0.35, `rgba(${r},${gr},${b},0.12)`)
  g.addColorStop(0.65, `rgba(${r},${gr},${b},0.03)`)
  g.addColorStop(1, `rgba(${r},${gr},${b},0)`)
  ctx.fillStyle = g
  ctx.fillRect(0, 0, size, size)
  return cv
}

/** Canvas letter-spacing where supported (Chrome/Firefox, Safari 18.4+); a
 *  no-op elsewhere, so labels just render unspaced. */
function setLetterSpacing(ctx: CanvasRenderingContext2D, px: number) {
  if ('letterSpacing' in ctx) {
    (ctx as CanvasRenderingContext2D & { letterSpacing: string }).letterSpacing = `${px.toFixed(1)}px`
  }
}
