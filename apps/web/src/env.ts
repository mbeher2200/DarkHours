// SSR-safe browser-environment detection. Node (used for build-time prerendering
// via entry-server.tsx) has no `window` — unlike `navigator`, which Node 21+
// partially stubs with a bare `.userAgent`, `window` is never defined outside a
// real browser/DOM environment, so it's the reliable sentinel.
export const isBrowser = typeof window !== 'undefined'

// Settings storage. When the browser blocks site data, reading the localStorage
// property itself throws, so every access goes through these two. A write that
// fails is kept in memory: the setting still works until the page reloads.
const unsaved = new Map<string, string | null>()

export function readLocalStorage(key: string): string | null {
  if (!isBrowser) return null
  const kept = unsaved.get(key)
  if (kept !== undefined) return kept
  try { return window.localStorage.getItem(key) } catch { return null }
}

// null removes the key.
export function writeLocalStorage(key: string, value: string | null) {
  try {
    if (value === null) window.localStorage.removeItem(key)
    else window.localStorage.setItem(key, value)
    unsaved.delete(key)
  } catch {
    unsaved.set(key, value)
  }
}
