// Shared "chosen time" between the Night Timeline table and the Sky View.
//
// The Sky View reports which forecast row its scrubber sits on (the nearest
// weather point, as its conditions use; only when that row changes, so playback
// doesn't re-render the table every frame), and the table asks the Sky View to
// jump to a row's time. ReportCard owns one store per
// report and provides it, with the unit preference, through SkyTimeContext.

import { createContext } from 'react'

export interface SkyTimeStore {
  /** Time (UTC ms) of the weather point the Sky View is showing, or null. */
  getRow(): number | null
  setRow(ms: number | null): void
  /** Whether a Sky View is mounted to receive jumps. */
  hasView(): boolean
  setView(mounted: boolean): void
  subscribe(cb: () => void): () => void
  /** Ask the Sky View to show this instant (and scroll it into view). */
  requestJump(ms: number): void
  onJump(cb: (ms: number) => void): () => void
}

export function createSkyTimeStore(): SkyTimeStore {
  let row: number | null = null
  let view = false
  const subs = new Set<() => void>()
  const jumps = new Set<(ms: number) => void>()
  const emit = () => subs.forEach(cb => cb())
  return {
    getRow: () => row,
    setRow: t => { if (t !== row) { row = t; emit() } },
    hasView: () => view,
    setView: m => { if (m !== view) { view = m; emit() } },
    subscribe: cb => { subs.add(cb); return () => { subs.delete(cb) } },
    requestJump: ms => jumps.forEach(cb => cb(ms)),
    onJump: cb => { jumps.add(cb); return () => { jumps.delete(cb) } },
  }
}

export const SkyTimeContext = createContext<{ store: SkyTimeStore; imperial: boolean } | null>(null)
