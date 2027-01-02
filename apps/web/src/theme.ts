// Light/dark theme: follows the device (prefers-color-scheme) unless the user
// overrides it with the masthead toggle. The CSS applies the device setting on
// its own (styles/02a-dark-mode.css); this module only tracks the override,
// stored in localStorage under 'theme' as 'light' | 'dark' (absent = follow the
// device). Red night-vision mode is separate and wins over both.
//
// useSyncExternalStore keeps hydration clean: the server snapshot is always
// "follow device, light", and React re-renders with the real value after
// hydrating instead of reporting a mismatch.
import { useSyncExternalStore } from 'react'
import { readLocalStorage, writeLocalStorage } from './env'

export type ThemePref = 'light' | 'dark' | null

const KEY = 'theme'
const DARK_QUERY = '(prefers-color-scheme: dark)'
const listeners = new Set<() => void>()

function readPref(): ThemePref {
  const v = readLocalStorage(KEY)
  return v === 'light' || v === 'dark' ? v : null
}

function writePref(pref: ThemePref) {
  writeLocalStorage(KEY, pref)
  listeners.forEach(l => l())
}

function subscribe(onChange: () => void) {
  const mq = window.matchMedia(DARK_QUERY)
  listeners.add(onChange)
  mq.addEventListener('change', onChange)
  window.addEventListener('storage', onChange)   // other tabs
  return () => {
    listeners.delete(onChange)
    mq.removeEventListener('change', onChange)
    window.removeEventListener('storage', onChange)
  }
}

// A string snapshot so React compares by value.
const getSnapshot = () =>
  `${readPref() ?? 'device'}|${window.matchMedia(DARK_QUERY).matches ? 'dark' : 'light'}`
const getServerSnapshot = () => 'device|light'

export function useTheme() {
  const [p, device] = useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot).split('|')
  const pref: ThemePref = p === 'light' || p === 'dark' ? p : null
  const deviceDark = device === 'dark'
  const dark = pref ? pref === 'dark' : deviceDark
  // Toggling back to what the device already shows clears the override, so the
  // app follows the device again from then on.
  const toggle = () => {
    const next = !dark
    writePref(next === deviceDark ? null : next ? 'dark' : 'light')
  }
  return { pref, dark, toggle }
}
