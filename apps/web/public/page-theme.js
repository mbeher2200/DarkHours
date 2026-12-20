// Theme for the static pages outside the SPA (privacy.html). Applies the same
// <html> classes App.tsx sets from the same localStorage keys, so a page opened
// from the app keeps its light/dark override and night-vision mode. Loaded
// without defer/async, after the theme-color metas, so it runs before first
// paint. A same-origin file because the CSP's script-src has no 'unsafe-inline'.
(function () {
  var root = document.documentElement
  var theme = null
  var red = false
  try {
    theme = localStorage.getItem('theme')
    red = localStorage.getItem('redMode') === '1'
  } catch (e) { /* storage blocked: follow the device */ }
  if (theme === 'dark') root.classList.add('dark-mode')
  if (theme === 'light') root.classList.add('light-mode')
  if (red) root.classList.add('red-mode')

  var bg = red ? '#000000' : theme === 'dark' ? '#181818' : theme === 'light' ? '#FAFAF8' : null
  if (bg) {
    var metas = document.querySelectorAll('meta[name="theme-color"]')
    for (var i = 0; i < metas.length; i++) metas[i].content = bg
  }
})()
