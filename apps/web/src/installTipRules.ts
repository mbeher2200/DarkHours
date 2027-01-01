// Who sees the "Add to Home Screen" tip, and the on-device record of dismissing it.
// Import-free so tests/test_web_install_tip.py can run it under plain Node.

export type TipPlatform = 'ios' | 'android'

interface Nav {
  userAgent: string
  maxTouchPoints: number
  standalone?: boolean   // iOS only: launched from the Home Screen
}

// iPadOS Safari sends a Mac user agent by default; no Mac has a touch screen.
// An in-app browser (a plain iOS web view) has no "Safari/" in its user agent and
// usually cannot add to the Home Screen.
export function tipPlatform(nav: Nav, standaloneDisplay: boolean): TipPlatform | null {
  if (standaloneDisplay || nav.standalone) return null
  const ua = nav.userAgent
  if (/Android/.test(ua)) return 'android'
  const ios = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && nav.maxTouchPoints > 1)
  return ios && /Safari\//.test(ua) ? 'ios' : null
}

const KEY = 'install-tip-dismissed'

// Storage access itself throws when the browser blocks site data, so it is read
// through a callback inside the try.
export function readDismissed(storage: () => Storage): boolean {
  try { return storage().getItem(KEY) === '1' } catch { return false }
}

export function writeDismissed(storage: () => Storage) {
  try { storage().setItem(KEY, '1') } catch { /* hidden until the page reloads */ }
}
