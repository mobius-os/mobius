/* The project sidebar's artifacts as the Möbius sidebar's Apps carousel: an
   "Artifacts" heading (opening the Artifacts page: delete, edit source, build
   log) with its count, one sideways row of icons, and Show all to see them all
   as a grid. Built from the same icon strip (ui/IconStrip) as Apps. */
import { useLayoutEffect, useRef, useState } from 'react'
import { Grid } from '@openai/apps-sdk-ui/components/Icon'
import ArtifactIdentityIcon from './ArtifactIdentityIcon.jsx'
import AppIcon from '../AppIcon.jsx'
import {
  ICON_STRIP_GAP, ICON_STRIP_TILE, IconStripToggle, updateIconStripEdges, useIconStripTooltip,
} from '../ui/IconStrip.jsx'
import useIconStripScroll from '../ui/useIconStripScroll.js'
import { dpx } from '../../lib/desktopDensity.js'
import { artifactRowStatus } from '../../lib/projectArtifacts.js'

// A tile's one status mark, in the Apps tiles' vocabulary.
function marker(status) {
  if (status?.tone === 'building') return 'building'
  if (status?.tone === 'failed') return 'needs'
  return null
}

function ArtifactTile({ artifact, template, active, onOpen, showTip, hideTip }) {
  const status = artifactRowStatus(artifact)
  const name = artifact.name || 'Artifact'
  const mark = marker(status)
  return (
    <button
      type="button"
      className={`icon-strip__tile${active ? ' icon-strip__tile--active' : ''}`}
      aria-current={active ? 'page' : undefined}
      aria-label={status ? `${name}, ${status.text}` : name}
      onMouseEnter={event => showTip(event.currentTarget, name)}
      onMouseLeave={hideTip}
      onFocus={event => { if (event.currentTarget.matches(':focus-visible')) showTip(event.currentTarget, name) }}
      onBlur={hideTip}
      onClick={() => { hideTip(); onOpen(String(artifact.id)) }}
    >
      {artifact.app
        ? <AppIcon item={artifact.app} label={name} className="icon-strip__icon" />
        : <ArtifactIdentityIcon artifact={artifact} template={template} />}
      {mark && <span className={`drawer__apps-card-dot drawer__apps-card-dot--${mark}`} aria-hidden="true" />}
    </button>
  )
}

// `template` is the project's type; `activeId` the artifact whose tab is in
// front; `pageOpen` the Artifacts page.
export default function ProjectArtifactRows({ artifacts, template, activeId = '', onOpen, pageOpen, onOpenAll }) {
  const sectionRef = useRef(null)
  const rowRef = useRef(null)
  const [expanded, setExpanded] = useState(false)
  const [perRow, setPerRow] = useState(Infinity)
  const { showTip, hideTip, tooltip } = useIconStripTooltip(sectionRef, rowRef)
  const { rowProps, rollToStart } = useIconStripScroll(rowRef, { expanded })

  useLayoutEffect(() => {
    const row = rowRef.current
    const section = sectionRef.current
    if (!row || !section) return undefined
    const measure = () => {
      const tile = dpx(ICON_STRIP_TILE)
      const gap = dpx(ICON_STRIP_GAP)
      setPerRow(Math.max(1, Math.floor((section.clientWidth - dpx(8) + gap) / (tile + gap))))
      if (!expanded) updateIconStripEdges(row)
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(section)
    return () => observer.disconnect()
  }, [artifacts.length, expanded])

  return (
    <section ref={sectionRef} className="drawer__apps-card project-nav__artifacts" aria-labelledby="project-artifacts-label">
      <div className="icon-strip__header">
        <h2 id="project-artifacts-label" className="icon-strip__title">
          <button
            type="button"
            className="drawer__apps-card-open"
            aria-current={pageOpen ? 'page' : undefined}
            aria-label={`Artifacts, ${artifacts.length}. Open all artifacts`}
            onClick={onOpenAll}
          >
            <Grid className="drawer__section-icon" width={16} height={16} aria-hidden="true" />
            <span className="drawer__apps-card-name">Artifacts<span className="icon-strip__count">{artifacts.length}</span></span>
          </button>
        </h2>
        {artifacts.length > perRow && (
          <IconStripToggle
            expanded={expanded}
            controls="project-artifacts-strip"
            itemsLabel="artifacts"
            onToggle={() => {
              hideTip()
              if (expanded) setExpanded(false)
              else rollToStart(() => setExpanded(true))
            }}
          />
        )}
      </div>
      <ul
        id="project-artifacts-strip"
        ref={rowRef}
        className={`icon-strip__grid icon-strip__grid--${expanded ? 'expanded' : 'row'}`}
        onScroll={expanded ? undefined : () => { hideTip(); updateIconStripEdges(rowRef.current) }}
        {...rowProps}
      >
        {artifacts.map(artifact => (
          <li key={artifact.id}>
            <ArtifactTile
              artifact={artifact}
              template={template}
              active={String(artifact.id) === activeId}
              onOpen={onOpen}
              showTip={showTip}
              hideTip={hideTip}
            />
          </li>
        ))}
      </ul>
      {tooltip}
    </section>
  )
}
