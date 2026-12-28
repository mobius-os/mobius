/* A small live picture of a result: its real built output (website, PDF or
   image) laid out at a laptop's size and scaled down, so a result is
   recognised by what it shows. It loads only once near the screen and takes
   no input. */
import { useEffect, useRef, useState } from 'react'
import { artifactPreviewKind } from '../../lib/projectArtifacts.js'
import { ResultPreview, usePinnedPreviewRevision } from './ArtifactWorkspace.jsx'
import ArtifactIdentityIcon from './ArtifactIdentityIcon.jsx'
import './ResultThumbnail.css'

const STAGE_WIDTH = 1280
const STAGE_HEIGHT = 800

function canShowThumbnail(artifact) {
  return !!artifact?.has_output && ['html', 'pdf', 'image'].includes(artifactPreviewKind(artifact))
}

export default function ResultThumbnail({ projectId, artifact, template }) {
  const boxRef = useRef(null)
  const [scale, setScale] = useState(0)
  const [seen, setSeen] = useState(false)
  const version = usePinnedPreviewRevision(artifact)
  useEffect(() => {
    const box = boxRef.current
    if (!box) return undefined
    const measure = () => setScale(box.clientWidth / STAGE_WIDTH)
    measure()
    const resize = typeof ResizeObserver === 'function' ? new ResizeObserver(measure) : null
    resize?.observe(box)
    const visible = typeof IntersectionObserver === 'function'
      ? new IntersectionObserver(entries => {
        if (entries.some(entry => entry.isIntersecting)) setSeen(true)
      }, { rootMargin: '200px' })
      : null
    if (visible) visible.observe(box)
    else setSeen(true)
    return () => { resize?.disconnect(); visible?.disconnect() }
  }, [])
  return (
    <div ref={boxRef} className="result-thumbnail" aria-hidden="true" inert>
      {canShowThumbnail(artifact) && seen && scale > 0 ? (
        <div className="result-thumbnail__stage" style={{ width: STAGE_WIDTH, height: STAGE_HEIGHT, transform: `scale(${scale})` }}>
          <ResultPreview projectId={projectId} artifact={artifact} version={version} thumbnail />
        </div>
      ) : (
        <div className="result-thumbnail__empty"><ArtifactIdentityIcon artifact={artifact} template={template} /></div>
      )}
    </div>
  )
}
