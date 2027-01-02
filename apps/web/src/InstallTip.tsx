import { useRef, useSyncExternalStore } from 'react'
import { Share, X } from 'lucide-react'
import { isBrowser } from './env'
import { readDismissed, tipPlatform, writeDismissed, type TipPlatform } from './installTipRules'

// Chromium only, so not in TypeScript's DOM types.
interface InstallPromptEvent extends Event {
  prompt: () => Promise<unknown>
  userChoice: Promise<{ outcome: 'accepted' | 'dismissed' }>
}

const storage = () => localStorage
const platform = isBrowser
  ? tipPlatform(navigator, window.matchMedia('(display-mode: standalone)').matches)
  : null
let dismissed = !platform || readDismissed(storage)
let installPrompt: InstallPromptEvent | null = null
const listeners = new Set<() => void>()
const emit = () => listeners.forEach(l => l())

// Android's tip is an install button, so it waits for the browser to offer the
// install. The event fires once, possibly while a report is open and the tip is
// unmounted, so it is caught here instead of in the component.
if (platform === 'android' && !dismissed) {
  window.addEventListener('beforeinstallprompt', (e) => {
    if (dismissed) return
    e.preventDefault()
    installPrompt = e as InstallPromptEvent
    emit()
  })
  window.addEventListener('appinstalled', () => { installPrompt = null; emit() })
}

function dismiss() {
  dismissed = true
  writeDismissed(storage)
  emit()
}

async function install() {
  const event = installPrompt
  if (!event) return
  installPrompt = null   // a prompt can only be used once
  await event.prompt()
  const { outcome } = await event.userChoice
  if (outcome === 'dismissed') dismiss()   // the browser may offer the install again
  else emit()
}

function subscribe(onChange: () => void) {
  listeners.add(onChange)
  return () => { listeners.delete(onChange) }
}
function getSnapshot(): TipPlatform | null {
  if (dismissed) return null
  return platform === 'android' && !installPrompt ? null : platform
}

// The prerendered page never contains the tip; it appears after hydration.
export default function InstallTip() {
  const show = useSyncExternalStore(subscribe, getSnapshot, () => null)
  const root = useRef<HTMLElement>(null)
  if (!show) return null

  function onDismiss() {
    // The button is about to go away: keep keyboard focus at this spot in the page.
    const links = root.current?.previousElementSibling?.querySelectorAll('a')
    links?.[links.length - 1]?.focus({ preventScroll: true })
    dismiss()
  }

  return (
    <section className="install-tip" aria-labelledby="install-tip-title" ref={root}>
      <div className="install-tip-copy">
        <p id="install-tip-title" className="install-tip-title">Keep DarkHours on your Home Screen</p>
        {show === 'ios' && (
          <p className="install-tip-steps">
            Tap Share <Share size={14} strokeWidth={2} aria-hidden="true" /> in your browser's toolbar or
            menu, then look for Add to Home Screen.
          </p>
        )}
      </div>
      {show === 'android' && (
        <button type="button" className="install-tip-install" onClick={install}>Install</button>
      )}
      <button type="button" className="install-tip-close" onClick={onDismiss} aria-label="Dismiss Home Screen tip">
        <X size={16} strokeWidth={2} aria-hidden="true" />
      </button>
    </section>
  )
}
