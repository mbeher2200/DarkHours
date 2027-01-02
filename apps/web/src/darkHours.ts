// Hours of a night that are dark, and dark and clear.
// Import-free so tests/test_web_dark_hours.py can run it under plain Node.

export type Interval = [string, string]   // ISO start, end

export const CLEAR_CLOUD_PCT = 50
const HOUR_MS = 3_600_000

export function intervalHours(intervals: Interval[]): number {
  return intervals.reduce((sum, [s, e]) => sum + (Date.parse(e) - Date.parse(s)) / HOUR_MS, 0)
}

// The parts of `dark` with cloud at or under CLEAR_CLOUD_PCT. Each forecast point covers
// the hour after it. Null when no point has a cloud figure.
export function clearIntervals(
  dark: Interval[], points: { time: string; cloud_cover_pct: number | null }[],
): Interval[] | null {
  const known = points.filter(p => p.cloud_cover_pct != null)
  if (!known.length) return null
  const clear = known.filter(p => p.cloud_cover_pct! <= CLEAR_CLOUD_PCT).map(p => Date.parse(p.time))
  const parts = dark
    .flatMap(([s, e]) => clear.map((t): [number, number] => [Math.max(Date.parse(s), t), Math.min(Date.parse(e), t + HOUR_MS)]))
    .filter(([s, e]) => s < e)
    .sort((a, b) => a[0] - b[0])
  const merged: [number, number][] = []
  for (const [s, e] of parts) {
    const last = merged.at(-1)
    if (last && s <= last[1]) last[1] = Math.max(last[1], e)
    else merged.push([s, e])
  }
  return merged.map(([s, e]) => [new Date(s).toISOString(), new Date(e).toISOString()])
}
