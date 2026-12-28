import { useContext, useState, useEffect, useRef } from 'react'
import DOMPurify from 'dompurify'
import { getToken, isEphemeralAuth, BASE, apiFetch, apiUrl } from '../../../api/client.js'
import { mediaTokenParam } from '../../../api/mediaToken.js'
import { useMathHtml } from './math.js'
import { imageDimensionsForHref, imageUnreadableForHref, imageVarsFromDims } from './imageDims.js'
import {
  getMediaChatId,
  isPublicChatMedia,
  pictureReferenceForSrc,
  privateChatImageLink,
  previewSrcForChatMedia,
} from './mediaImageSource.js'
import { OpenChatPictureContext } from '../chatPicturesContext.js'
import { pictureKey } from '../toolImageResult.js'
import { sourceForReference } from '../useToolImagePreview.js'
import ImageLightbox from './ImageLightbox.jsx'
import PanePortal from '../../ui/PanePortal.jsx'
import { usePaneViewerTurn } from '../../ui/PaneHost.jsx'
import { projectFileDownloadTarget, fetchProjectFileDownload } from './projectFileDownload.js'
import { useHistoryDismiss } from '../../../hooks/useHistoryDismiss.jsx'
import '../../../lib/softKeyboard.js'
import { saveBlobAs } from '../../../lib/saveFile.js'
import { isPlainLeftClick, openInternalLink } from '../internalLink.js'
import { isOwnerWorkspace } from '../../../lib/workspaceStorage.js'
import {
  looksLikeFile, workspaceFileHref, workspaceFileLine, workspaceFileLink, workspaceFileReference,
} from '../../../lib/workspaceFile.js'
import FileChip from './FileChip.jsx'
import '../lightbox.css'

const SAFE_LINK_PROTOCOLS = new Set(['http:', 'https:', 'mailto:'])
const SAFE_IMAGE_PROTOCOLS = new Set(['http:', 'https:'])

/**
 * Renders inline markdown tokens (text, bold, italic, code, links, math).
 * Takes a marked inline token array and produces React elements.
 */
export default function InlineContent({ tokens, onInternalNav, mediaDimensions, inLink }) {
  if (!tokens) return null
  return tokens.map((token, i) => (
    <InlineToken
      key={i}
      token={token}
      onInternalNav={onInternalNav}
      mediaDimensions={mediaDimensions}
      inLink={inLink}
    />
  ))
}

// `inLink` marks a link's (or a download button's) label: the enclosing
// control owns the click, so an image inside it is part of the label rather
// than a second control that opens its own viewer on the same gesture.
function InlineToken({ token, onInternalNav, mediaDimensions, inLink }) {
  if (token.type === 'text') {
    return token.text
  }

  if (token.type === 'escape') {
    return token.text
  }

  // Math from marked-katex-extension.
  // displayMode:true means block-style math ($$...$$) that happened
  // to be on one line — render as block.  displayMode:false is inline.
  if (token.type === 'inlineKatex') {
    if (token.displayMode) {
      return <BlockMathDiv tex={token.text} />
    }
    return <InlineMathSpan tex={token.text} />
  }

  if (token.type === 'strong') {
    return (
      <strong>
        <InlineContent
          tokens={token.tokens}
          onInternalNav={onInternalNav}
          mediaDimensions={mediaDimensions}
          inLink={inLink}
        />
      </strong>
    )
  }

  if (token.type === 'em') {
    return (
      <em>
        <InlineContent
          tokens={token.tokens}
          onInternalNav={onInternalNav}
          mediaDimensions={mediaDimensions}
          inLink={inLink}
        />
      </em>
    )
  }

  if (token.type === 'codespan') {
    const code = <code className="md-inline-code">{token.text}</code>
    const file = onInternalNav && isOwnerWorkspace() && workspaceFileReference(token.text)
    if (!file) return code
    // A path that may be a folder keeps its full name in view.
    return looksLikeFile(file.path)
      ? <FileChip {...file} onInternalNav={onInternalNav} />
      : <WorkspaceFileLink {...file} onInternalNav={onInternalNav}>{code}</WorkspaceFileLink>
  }

  if (token.type === 'link') {
    const href = safeLinkHref(token.href)
    if (!href) {
      return (
        <InlineContent
          tokens={token.tokens}
          onInternalNav={onInternalNav}
          mediaDimensions={mediaDimensions}
          inLink={inLink}
        />
      )
    }
    const url = new URL(href, location.origin)
    const file = url.origin === location.origin && workspaceFileLink(url)
    if (file) {
      const opens = onInternalNav && isOwnerWorkspace()
      const label = <InlineContent tokens={token.tokens} inLink={opens || inLink} />
      return opens
        ? <WorkspaceFileLink path={file} line={workspaceFileLine(url)} onInternalNav={onInternalNav}>{label}</WorkspaceFileLink>
        : label
    }
    const projectDownload = projectFileDownloadTarget(href, location.origin, BASE)
    if (projectDownload) return <ProjectFileDownloadLink target={projectDownload} token={token} />
    const privateImage = privateChatImageLink(href, location.origin, BASE)
    if (privateImage) {
      return <PrivateChatImageLink target={privateImage} token={token} mediaDimensions={mediaDimensions} />
    }
    return (
      <a
        href={href}
        target="_blank"
        rel="noopener noreferrer"
        title={token.title || undefined}
        onClick={(event) => {
          if (!onInternalNav || !isPlainLeftClick(event)) return
          let url
          try {
            url = new URL(href, window.location.href)
          } catch {
            return
          }
          const chatPath = url.pathname.match(/^\/chat\/([^/]+)\/?$/)
          if (chatPath) {
            url.pathname = '/shell'
            url.searchParams.set('chat', decodeURIComponent(chatPath[1]))
          }
          const hasInternalTarget = (
            (url.searchParams.has('app') && url.searchParams.get('app'))
            || (url.searchParams.has('chat') && url.searchParams.get('chat'))
          )
          if (
            url.origin === location.origin
            && /^\/shell\/?$/.test(url.pathname)
            && hasInternalTarget
          ) {
            event.preventDefault()
            onInternalNav(url)
          }
        }}
      >
        <InlineContent
          tokens={token.tokens}
          mediaDimensions={mediaDimensions}
          inLink
        />
      </a>
    )
  }

  if (token.type === 'image') {
    return (
      <ExpandableImage
        href={token.href}
        alt={token.text || ''}
        mediaDimensions={mediaDimensions}
        asLinkLabel={inLink}
      />
    )
  }

  if (token.type === 'br') {
    return <br />
  }

  if (token.type === 'del') {
    return (
      <del>
        <InlineContent
          tokens={token.tokens}
          onInternalNav={onInternalNav}
          mediaDimensions={mediaDimensions}
          inLink={inLink}
        />
      </del>
    )
  }

  // Suppress any stray HTML tokens to avoid tag leakage.
  if (token.type === 'html') {
    return null
  }

  // Fallback: render raw text.
  return token.raw || token.text || ''
}

function WorkspaceFileLink({ path, line, onInternalNav, children }) {
  const href = workspaceFileHref(path, line)
  return (
    <a className="md-workspace-file" href={href} title={`Open file: ${path}`}
      onClick={event => openInternalLink(event, href, onInternalNav)}>
      {children}
    </a>
  )
}

export function PrivateChatImageLink({ target, token, mediaDimensions }) {
  const mounted = useRef(false)
  const [viewerSrc, setViewerSrc] = useState(null)
  const [error, setError] = useState(false)
  const historyDismiss = useHistoryDismiss(() => setViewerSrc(null))
  const claimViewer = usePaneViewerTurn()

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  async function open(event) {
    if (!isPlainLeftClick(event)) return
    event.preventDefault()
    setError(false)
    // The token request can outlast another open in this pane; only the
    // latest one may present a viewer.
    const isCurrent = claimViewer()
    const param = await mediaTokenParam(target.chatId)
    if (!mounted.current || !isCurrent()) return
    if (!param) {
      setError(true)
      return
    }
    historyDismiss.open()
    // Through apiUrl, like embedded images: a remote project's chat is served
    // under its own API root, which is also where the token was minted.
    setViewerSrc(chatMediaSrc(target.path, param))
  }

  return <>
    <a href={target.path} target="_blank" rel="noopener noreferrer"
      title={token.title || undefined} aria-haspopup="dialog" onClick={open}>
      <InlineContent tokens={token.tokens} mediaDimensions={mediaDimensions} inLink />
    </a>
    {error && <span role="alert"> Image unavailable. Try again.</span>}
    {viewerSrc && <PanePortal>
      <ImageLightbox src={viewerSrc} alt={token.text || 'Image'} onClose={historyDismiss.close} />
    </PanePortal>}
  </>
}

function ProjectFileDownloadLink({ target, token }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(false)

  async function download() {
    if (busy) return
    setBusy(true)
    setError(false)
    try {
      saveBlobAs(await fetchProjectFileDownload(target, apiFetch), target.filename)
    } catch {
      setError(true)
    } finally {
      setBusy(false)
    }
  }

  return <>
    <button type="button" className="md-project-download" aria-busy={busy} onClick={download}>
      <InlineContent tokens={token.tokens} inLink />
    </button>
    {error && <span className="md-project-download-error" role="alert">Couldn’t download this Project file. Try again from Projects.</span>}
  </>
}

function safeUrl(href, protocols) {
  const cleaned = DOMPurify.sanitize(href || '').trim()
  if (!cleaned) return null
  try {
    const url = new URL(cleaned, location.origin)
    if (!protocols.has(url.protocol)) return null
    return cleaned
  } catch {
    return null
  }
}

function safeLinkHref(href) {
  return safeUrl(href, SAFE_LINK_PROTOCOLS)
}

export function safeImageHref(href) {
  return safeUrl(href, SAFE_IMAGE_PROTOCOLS)
}

// Matches /api/chats/<chat_id>/{uploads,media,generated-files}/<file>. These paths require a
// short-lived media token on ?token=;
// the owner JWT must not appear there (it would leak into access logs, history,
// Referer). Other /api/ paths that appear in markdown images (rare) still get the
// owner token in the URL, but the primary media-serve paths are hardened.
export function resolveStaticImageSrc(href) {
  // Returns a URL for non-media API paths (or null for invalid hrefs).
  // Appends the owner token for API paths that aren't upload/generated routes —
  // those use the async ExpandableImage path instead.
  let src = safeImageHref(href)
  if (!src) return null
  if (src.startsWith('/api/') || src.startsWith(BASE + '/api/')) {
    const { pathname } = new URL(src, location.origin)
    if (isPublicChatMedia(pathname)) return apiUrl(pathname)
    // Embedded-chat bearer material is memory-only and must never enter a URL,
    // browser history, proxy log or Referer. Authorized chat media follows the
    // dedicated short-lived media-token path below; other API images stay inert.
    if (isEphemeralAuth()) return null
    const url = new URL(src, location.origin)
    url.searchParams.set('token', getToken())
    src = url.pathname + url.search
  }
  return src
}

function chatMediaSrc(rawSrc, param) {
  const src = `${apiUrl(new URL(rawSrc, location.origin).pathname)}${param}`
  // Generated files have no display derivative (preview only selects
  // inline delivery), so the viewer reuses the transcript's URL rather
  // than downloading the original a second time.
  return src.includes('/generated-files/') ? previewSrcForChatMedia(src) : src
}

// A rendered image keeps the media token it resolved with, which lives 15
// minutes. Showing the original later, or retrying a late (lazy) preview, asks
// the token cache again; it mints a new token once the old one nears expiry.
// Anything that is not chat media keeps `src`.
export async function refreshedImageSrc(href, src) {
  const rawSrc = safeImageHref(href)
  const chatId = rawSrc ? getMediaChatId(rawSrc) : null
  if (!chatId) return src
  const param = await mediaTokenParam(chatId)
  return param ? chatMediaSrc(rawSrc, param) : src
}

export function ExpandableImage({
  href,
  alt,
  imageIndex,
  loading,
  onOpen,
  onResolved,
  mediaDimensions,
  asLinkLabel = false,
}) {
  const [open, setOpen] = useState(false)
  const [resolvedSrc, setResolvedSrc] = useState(null)
  const [viewerSrc, setViewerSrc] = useState(null)
  const [previewResult, setPreviewResult] = useState(null)
  const openChatPicture = useContext(OpenChatPictureContext)
  const historyDismiss = useHistoryDismiss(() => setOpen(false))
  const claimViewer = usePaneViewerTurn()

  const rawSrc = safeImageHref(href)
  const mediaChatId = rawSrc ? getMediaChatId(rawSrc) : null
  const rawSrcRef = useRef(rawSrc)
  rawSrcRef.current = rawSrc
  const previewSrc = resolvedSrc
    ? previewSrcForChatMedia(resolvedSrc)
    : null
  // Key decode state to the URL: an older image finishing after a source
  // change cannot hide the new preview's loading or failure treatment.
  const previewState = previewResult?.src === previewSrc
    ? previewResult.state : 'pending'

  // Local chat images get their intrinsic size from the owning media path,
  // projected into the message response. The URL remains a resource identity,
  // not a layout transport. This value is available on the first render, before
  // token resolution or image bytes, so decode can never resize the frame.
  const dims = imageDimensionsForHref(rawSrc, mediaDimensions)
  const imageVars = dims ? imageVarsFromDims(dims.width, dims.height) : null
  // Only an explicit server verdict is an error. A path the map does not
  // mention keeps the default frame until a fresher response sizes it.
  const dimensionError = !!mediaChatId
    && imageUnreadableForHref(rawSrc, mediaDimensions)

  useEffect(() => {
    setResolvedSrc(null)
    setPreviewResult(null)
    if (!rawSrc || dimensionError) return
    const reference = pictureReferenceForSrc(rawSrc)
    if (reference.kind === 'file') {
      const request = new AbortController()
      sourceForReference(reference, request.signal).then(
        src => { if (!request.signal.aborted) setResolvedSrc(src) },
        // No address was found, so no <img> will report the failure.
        () => { if (!request.signal.aborted) setPreviewResult({ src: null, state: 'failed' }) },
      )
      return () => request.abort()
    }
    let cancelled = false
    if (mediaChatId) {
      // Media path: fetch a short-lived media token, never the owner JWT in URL.
      mediaTokenParam(mediaChatId).then(param => {
        if (cancelled) return
        setResolvedSrc(chatMediaSrc(rawSrc, param))
      })
    } else {
      // Non-media API path or external URL: use owner token (or no token for external).
      const src = resolveStaticImageSrc(rawSrc)
      setResolvedSrc(src)
      // No address may be used here, so no <img> will report the failure.
      if (!src) setPreviewResult({ src: null, state: 'failed' })
    }
    return () => { cancelled = true }
  }, [rawSrc, mediaChatId, dimensionError])

  // Only a failed preview takes the refreshed URL into resolvedSrc: a new
  // preview URL is the point of the retry. The same URL failing is final.
  function retryFailedPreview() {
    const failed = previewSrc
    refreshedImageSrc(href, resolvedSrc).then(src => {
      if (rawSrcRef.current !== rawSrc) return
      if (previewSrcForChatMedia(src) === failed) {
        setPreviewResult({ src: failed, state: 'failed' })
      } else {
        setResolvedSrc(src)
      }
    })
  }

  // Opening shows the original under a fresh token without touching the
  // preview's URL, which would download it again behind the viewer.
  // A token refresh can outlast another open in this pane; a superseded open
  // retires its Back entry instead of presenting a second viewer.
  function openInlineViewer() {
    // A second click while this viewer is already opening is the same open.
    if (open) return
    const isCurrent = claimViewer()
    historyDismiss.open()
    setOpen(true)
    setViewerSrc(null)
    refreshedImageSrc(href, resolvedSrc).then(src => {
      if (!isCurrent()) historyDismiss.close()
      else if (rawSrcRef.current === rawSrc) setViewerSrc(src)
    })
  }

  useEffect(() => {
    if (resolvedSrc && onResolved) {
      onResolved(imageIndex, { href, src: resolvedSrc, alt })
    }
  }, [alt, href, imageIndex, onResolved, resolvedSrc])

  // A blocked/empty href (javascript:, data:, "") renders nothing. But a valid
  // href whose token has not resolved yet still reserves its frame (lever 3):
  // returning null until resolvedSrc let the whole box insert late and shove the
  // surrounding text. The <img> swaps in once resolvedSrc lands.
  if (!rawSrc) return null
  if (dimensionError) {
    return (
      <span className="md-image-error" role="img" aria-label={alt || 'Image unavailable'}>
        Image unavailable
      </span>
    )
  }
  const frame = {
    style: imageVars || undefined,
    'data-preview-state': previewState,
    'aria-busy': previewState === 'pending' || undefined,
  }
  const content = <>
    {previewState !== 'loaded' && (
      <span className="md-image-placeholder" role={previewState === 'pending' ? 'status' : undefined}>
        {previewState === 'failed' ? 'Preview unavailable' : 'Loading image…'}
      </span>
    )}
    {previewSrc && (
      <img
        src={previewSrc}
        alt={alt}
        className="md-image"
        loading={loading || 'lazy'}
        decoding="async"
        onLoad={() => setPreviewResult({ src: previewSrc, state: 'loaded' })}
        onError={retryFailedPreview}
      />
    )}
  </>
  // In a link's label the image is what the reader clicks to follow that
  // link: no control of its own, so one click has one action.
  if (asLinkLabel) return <span className="md-image-frame" {...frame}>{content}</span>
  return (
    <>
      <button
        type="button"
        className="md-image-frame"
        {...frame}
        aria-label={`Open ${alt || 'image'} preview`}
        disabled={!resolvedSrc}
        onClick={() => {
          if (!resolvedSrc) return
          // A gallery refreshes the token of whichever image its viewer shows.
          if (onOpen) onOpen(imageIndex, { href, src: resolvedSrc, alt })
          else if (openChatPicture) {
            const reference = pictureReferenceForSrc(rawSrc)
            openChatPicture({ key: pictureKey(reference), reference, fallback: null, alt, renderedSrc: resolvedSrc })
          } else openInlineViewer()
        }}
      >
        {content}
      </button>
      {!onOpen && open && viewerSrc && <PanePortal>
        <ImageLightbox src={viewerSrc} alt={alt} onClose={historyDismiss.close} />
      </PanePortal>}
    </>
  )
}

// KaTeX produces MathML + SVG markup — DOMPurify supports both namespaces
// out of the box via ADD_TAGS / FORCE_BODY.  The config below is the
// minimal allow-list that lets KaTeX output survive without stripping its
// namespaced elements while blocking all non-math HTML injection paths.
const KATEX_PURIFY_CONFIG = {
  ADD_TAGS: ['math', 'mrow', 'mn', 'mo', 'mi', 'mspace', 'msup', 'msub',
             'msubsup', 'mfrac', 'msqrt', 'mroot', 'mtext', 'mstyle',
             'mover', 'munder', 'munderover', 'mtable', 'mtr', 'mtd',
             'menclose', 'mpadded', 'mphantom', 'semantics', 'annotation',
             'annotation-xml'],
  ADD_ATTR: ['xmlns', 'display', 'encoding', 'columnalign', 'mathvariant',
             'mathsize', 'stretchy', 'symmetric', 'lspace', 'rspace',
             'rowalign', 'columnspacing', 'rowspacing', 'width', 'height',
             'depth', 'voffset'],
  FORCE_BODY: true,
}

function sanitizeKatex(html) {
  return DOMPurify.sanitize(html, KATEX_PURIFY_CONFIG)
}

function BlockMathDiv({ tex }) {
  const html = useMathHtml(tex, true)
  if (html) {
    return <div className="md-math-block" dangerouslySetInnerHTML={{ __html: sanitizeKatex(html) }} />
  }
  return <div className="md-math-block">{tex}</div>
}

function InlineMathSpan({ tex }) {
  const html = useMathHtml(tex, false)
  if (html) {
    return <span className="md-math-inline" dangerouslySetInnerHTML={{ __html: sanitizeKatex(html) }} />
  }
  return <span className="md-math-inline">{tex}</span>
}
