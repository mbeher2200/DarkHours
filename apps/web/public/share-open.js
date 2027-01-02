// Opens the app from the /share page. replace(), so Back skips that page.
var openLink = document.getElementById('open')
if (openLink) location.replace(openLink.getAttribute('href'))
