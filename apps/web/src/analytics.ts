// Plausible custom events. Properties are coarse buckets only: never a place
// name, coordinate, or search text. Event names must match the goals set up in
// the Plausible dashboard. red_mode / units / display are added to every event
// by public/analytics-init.js.
import { ApiRequestError } from './api'
import { availabilityFor, tonightIso } from './format'

type Props = Record<string, string | number | boolean>

declare global {
  interface Window {
    plausible?: (event: string, options?: { props?: Props }) => void
  }
}

export function track(event: string, props?: Props): void {
  if (typeof window === 'undefined') return
  try {
    window.plausible?.(event, props ? { props } : undefined)
  } catch {
    // Analytics must never break the app.
  }
}

export type ForecastSource =
  | 'search' | 'recent' | 'quick_pick' | 'coords' | 'gps'
  | 'link' | 'history' | 'nearby_result' | 'back_to_origin'
  | 'past_link' | 'day_arrows' | 'date_picker' | 'next_good_night' | 'ribbon'

export function whenBucket(days: number): string {
  if (days < 0) return 'past'
  if (days === 0) return 'tonight'
  if (days <= 3) return '1-3d'
  if (days <= 7) return '4-7d'
  return '8d+'
}

export function trackForecast(source: ForecastSource, date: string | undefined): void {
  track('Forecast', { source, when: whenBucket(availabilityFor(date || tonightIso()).days) })
}

export type FailReason =
  | 'geo_denied' | 'geo_unavailable' | 'geo_unsupported'
  | 'not_found' | 'polar' | 'bad_request' | 'server' | 'network'

export function failReason(err: unknown): FailReason {
  if (!(err instanceof ApiRequestError)) return 'network'
  if (err.status === 404 || err.message.startsWith('Location not found')) return 'not_found'
  if (err.status === 400 && /^No sun(set|rise) found/.test(err.message)) return 'polar'
  if (err.status >= 400 && err.status < 500) return 'bad_request'
  return 'server'
}

export function trackFailure(reason: FailReason): void {
  track('Forecast failed', { reason })
}

export function rankBucket(rank: number): string {
  if (rank <= 3) return '1-3'
  if (rank <= 10) return '4-10'
  return '11+'
}
