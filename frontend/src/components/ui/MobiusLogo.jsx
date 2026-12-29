/* The Möbius logo as an image that never shows as a broken picture.

   Its address names the version this page was built with, so the page can run
   under an older service worker whose saved copy is another version: with the
   server away (a restart) that request fails. The plain name is what every
   worker saved, so it is asked for next; with no copy at all the space stays
   empty. */
import { useState } from 'react'
import { MOBIUS_LOGO_URL, savedPublicFileUrl } from '../../lib/publicFile.js'

const SOURCES = [...new Set([MOBIUS_LOGO_URL, savedPublicFileUrl(MOBIUS_LOGO_URL)])]

export default function MobiusLogo({ className, alt = '', style, ...rest }) {
  const [failed, setFailed] = useState(0)
  const missing = failed >= SOURCES.length
  return (
    <img
      className={className}
      src={SOURCES[Math.min(failed, SOURCES.length - 1)]}
      alt={alt}
      style={missing ? { ...style, visibility: 'hidden' } : style}
      onError={() => setFailed(count => Math.min(count + 1, SOURCES.length))}
      {...rest}
    />
  )
}
