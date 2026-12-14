/* One line for a run of image views, with the pictures always in sight.
 *
 * Viewing an image is a notable beat (it stands on its own line, see
 * DISTINCTIVE_ACTIVITIES), and the picture is the point of it: a row of small
 * thumbnails sits under "Viewed 3 images" without a tap, each opening the
 * shared full-size viewer. The header still opens the exact steps (paths,
 * failures) like any other activity line. The strip has a fixed height from
 * its first paint, so pictures arriving never move the reader's place. */
import { useId, useMemo, useRef } from 'react'
import { ImageSquare } from '@openai/apps-sdk-ui/components/Icon'
import ActivityLineHeader from './ActivityLineHeader.jsx'
import ImagePreviewButton from './ImagePreviewButton.jsx'
import ToolBlock from './ToolBlock.jsx'
import { assistantBlockKey } from './streamPromotion.js'
import { preserveTogglePosition } from './preserveTogglePosition.js'
import { useDisclosureState } from './disclosureState.js'
import { imagePathFromInput, servedImageReference } from './toolImageResult.js'
import { useStableImageReference, useToolImagePreview } from './useToolImagePreview.js'
import { toolBlockFailed } from './toolResultFormat.js'

export function viewedImagesLabel(tools, live) {
  const count = tools.length
  const running = live || tools.some(tool => tool?.status === 'running')
  const verb = running ? 'Viewing' : 'Viewed'
  return count === 1 ? `${verb} an image` : `${verb} ${count} images`
}

function fileName(tool) {
  return imagePathFromInput(tool?.input).split('/').filter(Boolean).pop() || 'Viewed image'
}

function Thumb({ tool, chatId, generatedFiles }) {
  const name = fileName(tool)
  const reference = useStableImageReference(useMemo(() => servedImageReference(tool?.input, chatId, {
    files: generatedFiles,
    viewedDigest: tool?.viewed_image_sha256,
    viewedMedia: tool?.viewed_image_media,
    completed: tool?.status === 'done',
  }), [tool?.input, tool?.viewed_image_sha256, tool?.viewed_image_media, tool?.status, chatId, generatedFiles]))
  const preview = useToolImagePreview(reference, { enabled: !!reference })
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
  // Loading, or a picture this chat cannot serve (a shared path outside its
  // files): a quiet tile keeps the count honest and the strip's height fixed.
  const unavailable = !reference || preview.status === 'failed' || toolBlockFailed(tool)
  return (
    <span
      className={`chat__viewed-thumb chat__viewed-thumb--placeholder${unavailable ? '' : ' chat__viewed-thumb--loading'}`}
      title={unavailable ? `${name} (preview unavailable)` : name}
      role="img"
      aria-label={unavailable ? `${name}, preview unavailable` : `${name}, loading`}
    >
      <ImageSquare width={16} height={16} aria-hidden="true" />
    </span>
  )
}

export default function ViewedImages({
  entries, chatId, generatedFiles, generatedCapturePending, live = false, surfaceKey, onInternalNav,
}) {
  const tools = entries.map(entry => entry.item)
  const firstKey = assistantBlockKey(entries[0]?.item, entries[0]?.idx)
  const [open, setOpen] = useDisclosureState(chatId, `${surfaceKey}:viewed-images:${firstKey}`)
  const headerRef = useRef(null)
  const bodyRef = useRef(null)
  const bodyId = useId()
  const text = viewedImagesLabel(tools, live)
  const running = live || tools.some(tool => tool?.status === 'running')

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
      <div className="chat__viewed-strip" role="list" aria-label={text}>
        {entries.map(({ item, idx }) => (
          <span key={assistantBlockKey(item, idx)} role="listitem" className="chat__viewed-strip-item">
            <Thumb tool={item} chatId={chatId} generatedFiles={generatedFiles} />
          </span>
        ))}
      </div>
      <div ref={bodyRef} id={bodyId} className="chat__activity-timeline" hidden={!open}>
        {open && entries.map(({ item, idx }) => (
          <ToolBlock
            key={assistantBlockKey(item, idx)}
            t={item}
            chatId={chatId}
            generatedFiles={generatedFiles}
            generatedCapturePending={generatedCapturePending}
            disclosureKey={`${surfaceKey}:tool:${assistantBlockKey(item, idx)}`}
            onInternalNav={onInternalNav}
          />
        ))}
      </div>
    </div>
  )
}
