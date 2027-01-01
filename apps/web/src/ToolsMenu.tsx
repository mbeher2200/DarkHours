import { useEffect, useRef } from 'react'
import { ChevronDown } from 'lucide-react'

// The header's Tools menu: the standalone pages under /dark-sky/. The blog and the Dark Sky
// Guides have the same menu, so keep the three lists alike. A <details>, so its links are
// in the prerendered page and it opens without a script.
const TOOLS = [
  { slug: 'near-me', name: 'Stargazing Near Me', short: 'Dark places within driving distance' },
  { slug: 'bortle-scale', name: 'Bortle Scale', short: 'Light pollution by location' },
  { slug: 'milky-way-tonight', name: 'Milky Way Tonight', short: 'Viewing times by location' },
  { slug: 'astronomy-calendar', name: 'Astronomy Calendar', short: 'Eclipses, meteor showers, full moons' },
]

export default function ToolsMenu() {
  const menu = useRef<HTMLDetailsElement>(null)

  // Close on a click elsewhere or on Escape, which hands focus back to the button.
  useEffect(() => {
    const onClick = (e: MouseEvent) => {
      if (menu.current?.open && !menu.current.contains(e.target as Node)) menu.current.open = false
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || !menu.current?.open) return
      menu.current.open = false
      menu.current.querySelector('summary')?.focus()
    }
    document.addEventListener('click', onClick)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('click', onClick)
      document.removeEventListener('keydown', onKey)
    }
  }, [])

  return (
    <details className="tools-menu" ref={menu}>
      <summary>Tools <ChevronDown size={13} strokeWidth={2.2} aria-hidden="true" /></summary>
      <ul>
        {TOOLS.map(({ slug, name, short }) => (
          <li key={slug}>
            <a href={`/dark-sky/${slug}/`}>
              <b>{name}</b>{short}
            </a>
          </li>
        ))}
      </ul>
    </details>
  )
}
