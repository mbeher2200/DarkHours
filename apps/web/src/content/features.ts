// Single source of truth for the empty-state feature grid, shared with
// entry-server.tsx so the WebApplication JSON-LD's featureList (synced by
// scripts/prerender.mjs) can't silently drift from what's actually on the page.
//
// Ordered by differentiation, not data category: exclusive differentiators
// first, then distinctive modeling, then commodity metrics; the rest is
// swept into the "fundamentals" line in App.tsx rather than given tiles.
export const FEATURES: [string, string][] = [
  ['Target Windows',    'What you can photograph tonight and when each target peaks. It\'ll also tell you when something is blocked by clouds, the moon, or a light dome.'],
  ['Milky Way Planner', 'Tells you when the core is up, how high it gets, and which way to look.'],
  ['Sky & Horizon Glow', 'A map of light domes around you, showing which parts of the horizon are darkest.'],
  ['Nearby Dark Sky',   'Find darker spots you can drive to, at parking lots, campgrounds, and viewpoints, with drive time estimates.'],
  ['Moonlight Modeling', 'Shows how much the moon brightens the sky around each target. For example, a thin crescent on the other side of the sky probably won\'t matter, but a bright moon close to your target might wash it out.'],
  ['360° Sky Simulation', "Tonight's sky in a view you can drag around, with the stars, the Milky Way, the moon, and nearby light domes. It accounts for moonlight, weather, and light pollution."],
  ['Aurora Forecast', 'Uses NOAA\'s forecast to estimate whether the aurora will be overhead where you are, visible to the eye, or only visible on camera, and which direction to face.'],
  ['Satellite Passes', "When the ISS, Hubble, and Tiangong pass over, and where to find newly launched Starlink trains while they're still bright."],
  ['30-Night Outlook', 'Scores for the next 30 nights, so you can pick a good one ahead of time.'],
  ['Smoke & Haze', 'Smoke and haze often get left out of weather forecasts, but they matter for astrophotography. DarkHours includes both.'],
  ['Meteor Showers', 'When the next shower peaks and roughly how many meteors per hour to expect from your location.'],
  ['Hourly Weather', 'Clouds at each altitude, wind, and dew point, hour by hour for 16 days. Seeing and transparency from 7Timer for the next 3 days.'],
]
