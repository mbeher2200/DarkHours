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

// Outbound-link and file-download events (enabled in the Plausible site
// settings) send the clicked URL as props.url. Map and directions links carry
// coordinates in the query, so keep only origin + path, minus any path segment
// holding a coordinate or an @-position.
function dhLinkUrl(raw) {
  try {
    var url = new URL(raw, location.href)
    var path = url.pathname.split('/').filter(function (seg) {
      var s = seg
      try { s = decodeURIComponent(seg) } catch (e) {}
      return !/@|-?\d+\.\d+/.test(s)
    }).join('/')
    return url.origin + (path.charAt(0) === '/' ? path : '/' + path)
  } catch (e) {
    return null
  }
}

function dhCleanProps(p) {
  if (!p || typeof p !== 'object') return p
  for (var k in p) {
    if (Object.prototype.hasOwnProperty.call(p, k) && typeof p[k] === 'string' && /^(https?:)?\/\//.test(p[k])) {
      p[k] = dhLinkUrl(p[k]) || '(removed)'
    }
  }
  return p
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
    if (typeof payload.p === 'string') {
      try { payload.p = JSON.stringify(dhCleanProps(JSON.parse(payload.p))) } catch (e) { payload.p = undefined }
    } else {
      payload.p = dhCleanProps(payload.p)
    }
    return payload
  },
})
