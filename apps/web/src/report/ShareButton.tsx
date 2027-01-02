import { useEffect, useRef, useState } from 'react'
import { Share } from 'lucide-react'
import { track } from '../analytics'
import { locationNote, pageNote, shareImageUrl, shareTargets, shareText, shareTitle, shareUrl, usesShareSheet, type ShareInput } from '../shareRules'

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    // Async Clipboard needs a secure context + user activation — fall back to
    // the legacy selection path (old Safari, embedded webviews).
    const ta = document.createElement('textarea')
    ta.value = text
    ta.style.position = 'fixed'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.select()
    try { return document.execCommand('copy') } catch { return false } finally { ta.remove() }
  }
}

export default function ShareButton({ night, street, today }: {
  night: Omit<ShareInput, 'origin' | 'today'>
  street: boolean   // the search was a street address
  today: () => string
}) {
  const [open, setOpen] = useState(false)
  const hasSheet = usesShareSheet(!!navigator.share, window.matchMedia('(pointer: coarse)').matches)
  const [copied, setCopied] = useState(false)
  const box = useRef<HTMLDivElement>(null)
  const button = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    if (!open) return
    const onClick = (e: MouseEvent) => {
      if (!box.current?.contains(e.target as Node)) setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      setOpen(false)
      button.current?.focus()
    }
    document.addEventListener('click', onClick)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('click', onClick)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  function current() {
    const input = { ...night, origin: window.location.origin, today: today() }
    return { url: shareUrl(input), image: shareImageUrl(input), title: shareTitle(input), text: shareText(input) }
  }

  async function shareSheet() {
    const { url, title, text } = current()
    try {
      await navigator.share({ title, text, url })
      track('Share', { to: 'share_sheet' })
      setOpen(false)
    } catch (err) {
      // AbortError: the visitor closed the sheet. InvalidStateError: it is already open.
      if (!['AbortError', 'InvalidStateError'].includes((err as Error).name)) setOpen(true)
    }
  }

  function onButton() {
    setCopied(false)
    if (hasSheet) shareSheet()
    else setOpen(o => !o)
  }

  async function copyLink() {
    if (!await copyText(current().url)) return
    track('Copy link')
    setCopied(true)
    setTimeout(() => setCopied(false), 1600)
  }

  const link = open ? current() : null
  const note = open ? locationNote(night.query, night.approximate, street) : null

  const beside = hasSheet && !open ? pageNote(night.query, night.approximate, street) : null

  return (
    <>
    <div className="share" ref={box}>
      <button type="button" className="share-btn" ref={button} onClick={onButton}
              aria-expanded={hasSheet && !open ? undefined : open}>
        <Share size={16} strokeWidth={2.2} aria-hidden="true" />
        Share
      </button>
      {link && (
        <div className="share-menu" role="group" aria-label="Share this night">
          {/* Night vision shows the text: the picture is not red. */}
          <img className="share-card" src={link.image} alt={link.title} width={1200} height={630} />
          <p className="share-text">{link.text}</p>
          <button type="button" className={`share-copy${copied ? ' copied' : ''}`} onClick={copyLink}>
            <span aria-live="polite">{copied ? 'Link copied ✓' : 'Copy link'}</span>
          </button>
          <ul>
            {shareTargets(link.url, link.title, link.text).map(({ id, name, href }) => (
              <li key={id}>
                <a href={href} target="_blank" rel="noopener noreferrer"
                   onClick={() => { track('Share', { to: id }); setOpen(false) }}>{name}</a>
              </li>
            ))}
            <li>
              <a href={link.image} download="darkhours.jpg" onClick={() => track('Share', { to: 'image' })}>Save image</a>
            </li>
            {!!navigator.share && (
              <li><button type="button" onClick={shareSheet}>More options</button></li>
            )}
          </ul>
          {note && <p className="share-note">{note}</p>}
        </div>
      )}
    </div>
    {beside && <p className="share-page-note">{beside}</p>}
    </>
  )
}
