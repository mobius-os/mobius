/* One line for a run of image views, with the pictures always in sight.
 *
 * Viewing an image is a notable beat (it stands on its own line, see
 * DISTINCTIVE_ACTIVITIES), and the picture is the point of it: a row of small
 * thumbnails sits under "Viewed 3 images" without a tap, each opening the
 * shared full-size viewer. The header opens what a tile cannot show: each
 * picture's exact path, and which views failed. The strip has a fixed height from
 * its first paint, so pictures arriving never move the reader's place. */
import { useId, useLayoutEffect, useMemo, useRef } from 'react'
import { ImageSquare } from '@openai/apps-sdk-ui/components/Icon'
import ActivityLineHeader from './ActivityLineHeader.jsx'
import ImagePreviewButton from './ImagePreviewButton.jsx'
import { assistantBlockKey } from './streamPromotion.js'
import { preserveTogglePosition } from './preserveTogglePosition.js'
import { useDisclosureState } from './disclosureState.js'
import { imagePathFromInput, servedImageReference, storedImageReference } from './toolImageResult.js'
import { useStableImageReference, useToolImagePreview } from './useToolImagePreview.js'
import { toolBlockFailed } from './toolResultFormat.js'
import { useSeenOnce } from './hooks/useSeenOnce.js'
import { updateIconStripEdges } from '../ui/IconStrip.jsx'

// A view that failed shows no picture, even when its path names a real chat
// image: the agent did not see it. Same predicate as ToolBlock's failed row.
function viewFailed(tool) {
  return tool?.status !== 'running' && (tool?.status === 'failed' || toolBlockFailed(tool))
}

export function viewedImagesLabel(tools, live) {
  const failed = tools.filter(viewFailed).length
  const count = tools.length - failed
  const running = live || tools.some(tool => tool?.status === 'running')
  const images = n => (n === 1 ? 'an image' : `${n} images`)
  if (!count) return `Could not view ${images(failed)}`
  const viewed = `${running ? 'Viewing' : 'Viewed'} ${images(count)}`
  return failed ? `${viewed}, ${failed} failed` : viewed
}

function fileName(tool) {
  return imagePathFromInput(tool?.input).split('/').filter(Boolean).pop() || 'Viewed image'
}

function Thumb({ tool, chatId, generatedFiles, retry }) {
  const name = fileName(tool)
  const failed = viewFailed(tool)
  const resolved = useStableImageReference(useMemo(() => failed ? null : servedImageReference(tool?.input, chatId, {
    files: generatedFiles,
    viewedDigest: tool?.viewed_image_sha256,
    viewedMedia: tool?.viewed_image_media,
    completed: tool?.status === 'done',
  }), [failed, tool?.input, tool?.viewed_image_sha256, tool?.viewed_image_media, tool?.status, chatId, generatedFiles]))
  // Thumbnails load without a tap, so they only ever ask for this chat's own
  // pictures; one from another chat shows only the copy its own step kept.
  const elsewhere = !!resolved && resolved.chatId !== chatId
  const served = elsewhere ? null : resolved
  // The step's own result keeps what the agent saw after the file is replaced
  // or gone.
  const stored = useStableImageReference(useMemo(
    () => failed ? null : storedImageReference(tool, chatId), [failed, tool, chatId],
  ))
  const reference = served || stored
  const tileRef = useRef(null)
  const seen = useSeenOnce(tileRef, { margin: '240px 0px', rootSelector: '.chat__scroll' })
  const preview = useToolImagePreview(reference, {
    enabled: !!reference && seen,
    fallback: served ? stored : null,
    retry,
  })
  if (preview.status === 'ready') {
    return (
      <span className="chat__viewed-thumb" title={name}>
        <ImagePreviewButton
          src={preview.src}
          alt={name}
          buttonClassName="chat__viewed-thumb-button"
          imageClassName="chat__viewed-thumb-image"
          intrinsicWidth={preview.width}
          intrinsicHeight={preview.height}
        />
      </span>
    )
  }
  // Loading, a failed view, or a picture with no source left in this chat: a
  // quiet tile keeps the count honest and the strip's height fixed.
  const unavailable = tool?.status !== 'running' && (!reference || preview.status === 'failed')
  const state = failed ? 'could not be viewed'
    : elsewhere && !stored ? 'from another chat'
      : !unavailable ? 'loading'
        : preview.expired ? 'preview expired' : 'preview unavailable'
  return (
    <span
      ref={tileRef}
      className={`chat__viewed-thumb chat__viewed-thumb--placeholder${unavailable ? '' : ' chat__viewed-thumb--loading'}`}
      title={unavailable ? `${name} (${state})` : name}
      role="img"
      aria-label={`${name}, ${state}`}
    >
      <ImageSquare width={16} height={16} aria-hidden="true" />
      {unavailable && preview.expired && <span aria-hidden="true">Expired</span>}
    </span>
  )
}

export default function ViewedImages({
  entries, chatId, generatedFiles, live = false, surfaceKey,
}) {
  const tools = entries.map(entry => entry.item)
  const firstKey = assistantBlockKey(entries[0]?.item, entries[0]?.idx)
  const [open, setOpen] = useDisclosureState(chatId, `${surfaceKey}:viewed-images:${firstKey}`)
  const headerRef = useRef(null)
  const bodyRef = useRef(null)
  const stripRef = useRef(null)
  const bodyId = useId()
  const text = viewedImagesLabel(tools, live)
  const running = live || tools.some(tool => tool?.status === 'running')

  // The scrollbar is hidden, so a fading edge says there are more pictures.
  // Tiles widen as their pictures arrive, so each is measured, not just the row.
  useLayoutEffect(() => {
    const strip = stripRef.current
    if (typeof ResizeObserver === 'undefined') return undefined
    const observer = new ResizeObserver(() => updateIconStripEdges(strip))
    observer.observe(strip)
    for (const tile of strip.children) observer.observe(tile)
    return () => observer.disconnect()
  }, [entries.length])

  return (
    <div className={`chat__activity chat__activity--${running ? 'running' : 'done'} chat__viewed-images${open ? ' chat__activity--open' : ''}`}>
      <ActivityLineHeader
        ref={headerRef}
        text={text}
        displayState={running ? 'running' : 'done'}
        iconKind="image"
        interactive
        open={open}
        ariaLabel={`${text}${running ? ', in progress' : ''}`}
        controlsId={bodyId}
        onToggle={() => {
          preserveTogglePosition(headerRef.current, bodyRef.current)
          setOpen(value => !value)
        }}
      />
      <div
        ref={stripRef}
        className="chat__viewed-strip"
        role="list"
        aria-label={text}
        onScroll={event => updateIconStripEdges(event.currentTarget)}
      >
        {entries.map(({ item, idx }) => (
          <span key={assistantBlockKey(item, idx)} role="listitem" className="chat__viewed-strip-item">
            <Thumb tool={item} chatId={chatId} generatedFiles={generatedFiles} retry={open} />
          </span>
        ))}
      </div>
      <div ref={bodyRef} id={bodyId} className="chat__activity-timeline" hidden={!open}>
        {open && entries.map(({ item, idx }) => (
          <div key={assistantBlockKey(item, idx)} className="chat__viewed-path">
            {imagePathFromInput(item?.input) || fileName(item)}{viewFailed(item) ? ' (could not be viewed)' : ''}
          </div>
        ))}
      </div>
    </div>
  )
}
