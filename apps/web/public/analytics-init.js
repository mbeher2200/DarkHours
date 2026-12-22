// Plausible bootstrap, pulled out of index.html so it's a same-origin script
// file — that keeps the CloudFront CSP's script-src free of 'unsafe-inline'.
window.plausible=window.plausible||function(){(plausible.q=plausible.q||[]).push(arguments)},plausible.init=plausible.init||function(i){plausible.o=i||{}};

// Report URLs carry the searched place or coordinates (?q=, ?lat=, ?lon=,
// ?date=). Only campaign parameters are kept in what is sent to Plausible.
function dhAnalyticsUrl(raw) {
  try {
    var url = new URL(raw)
    var keep = new URLSearchParams()
    url.searchParams.forEach(function (v, k) {
      if (/^(utm_[a-z]+|ref|source)$/.test(k)) keep.append(k, v)
    })
    var qs = keep.toString()
    return url.origin + url.pathname + (qs ? '?' + qs : '')
  } catch (e) {
    return null
  }
}

plausible.init({
  // Attached to every pageview and event. Mirrors the app's own defaults
  // (format.ts defaultImperial, App.tsx redMode).
  customProperties: function () {
    var red = null, units = null, installed = false
    try { red = localStorage.getItem('redMode'); units = localStorage.getItem('units') } catch (e) {}
    if (!units) units = /^en-US/.test(navigator.language || '') ? 'imperial' : 'si'
    try { installed = window.matchMedia('(display-mode: standalone)').matches || navigator.standalone === true } catch (e) {}
    return {
      red_mode: red === '1' ? 'on' : 'off',
      units: units === 'imperial' ? 'imperial' : 'metric',
      display: installed ? 'installed' : 'browser',
    }
  },
  transformRequest: function (payload) {
    if (payload.u) payload.u = dhAnalyticsUrl(payload.u) || location.origin + '/'
    if (payload.r && payload.r.indexOf(location.origin) === 0) payload.r = dhAnalyticsUrl(payload.r)
    return payload
  },
})
