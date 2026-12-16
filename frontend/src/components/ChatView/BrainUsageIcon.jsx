/** Chat Brain: one filter-free contour and two independent bottom-up usage gauges. */
import { useId } from 'react'

const DEFAULT_SIZE = 38
const STROKE = 1.4
// The outline is drawn inward from the silhouette. Use the same inner
// top and bottom for both gauges, so even small readings start at the foot.
const GAUGE_TOP = 2.3 + STROKE
const GAUGE_BOTTOM = 21.7 - STROKE

// Keep the familiar brain silhouette as the shared geometry for the outline
// and the liquid. The folds are strokes, not bands eroded with an SVG filter:
// the latter can paint a blurred rectangle inside the frosted composer.
const CONTOUR = 'M14.8974 2.29998C15.8303 2.29013 16.802 2.58194 17.5566 3.22577'
  + 'C18.1589 3.73967 18.5845 4.44761 18.7451 5.31073C20.0159 5.68745 21.0027 6.50113 21.4482 7.6037'
  + 'C21.8952 8.70995 21.7263 9.93091 20.9902 10.9914C21.5775 11.9456 21.7666 13.1257 21.6757 14.2189'
  + 'C21.6886 14.283 21.6962 14.3493 21.6962 14.4172C21.6961 16.0908 20.757 17.5402 19.3808 18.2785'
  + 'C18.7896 20.2128 17.1855 21.4914 15.4599 21.6769C14.5141 21.7787 13.5339 21.5479 12.7128 20.9133'
  + 'C12.4502 20.7102 12.2116 20.4715 11.999 20.1994C11.7854 20.4727 11.5463 20.7126 11.2822 20.9162'
  + 'C10.4592 21.5506 9.47721 21.78 8.53022 21.676C6.80047 21.4857 5.19378 20.1976 4.6103 18.2521'
  + 'C3.32727 17.5234 2.6154 16.0905 2.38764 14.7404C2.18065 13.5132 2.32674 12.0996 3.00873 10.9914'
  + 'C2.2728 9.93104 2.10389 8.7098 2.55073 7.6037C2.99615 6.50129 3.98328 5.68752 5.25385 5.31073'
  + 'C5.41438 4.44772 5.84013 3.73967 6.44233 3.22577C7.19688 2.58201 8.16873 2.2902 9.10151 2.29998'
  + 'C10.0348 2.30984 11.0025 2.62141 11.7509 3.2785C11.8376 3.35461 11.9199 3.43566 11.999 3.51971'
  + 'C12.0783 3.43538 12.162 3.35484 12.249 3.2785C12.9972 2.62161 13.9643 2.3099 14.8974 2.29998Z'

const FOLDS = 'M12 3.52V20.2'
  + 'M3.3 11.6C4.1 10.55 5.2 10.02 6.62 10.02'
  + 'M17.9 5.8C17.9 7.07 17.22 8.27 16.15 8.8'
  + 'M19.2 17.1C18.12 17.91 16.99 17.99 15.86 17.47'

function Gauge({ percent, x, fill }) {
  if (!Number.isFinite(percent) || percent <= 0) return null
  const height = (GAUGE_BOTTOM - GAUGE_TOP) * Math.min(100, percent) / 100
  return <rect x={x} y={GAUGE_BOTTOM - height} width="12" height={height} fill={fill} />
}

export default function BrainUsageIcon({
  leftPercent = null,
  rightPercent = null,
  width = DEFAULT_SIZE,
  height = DEFAULT_SIZE,
  color = 'currentColor',
}) {
  // Workspace panes can remain mounted while hidden; every icon needs its
  // own SVG references or a background pane can steal the foreground clip.
  const id = useId()
  const outlineId = `${id}-brain-outline`
  const clipId = `${id}-brain-clip`

  return (
    <svg width={width} height={height} viewBox="0 0 24 24" aria-hidden="true">
      <defs>
        <path id={outlineId} d={CONTOUR} />
        <clipPath id={clipId}><use href={`#${outlineId}`} /></clipPath>
      </defs>
      <g clipPath={`url(#${clipId})`}>
        <Gauge percent={leftPercent} x={0} fill="var(--brain-provider)" />
        <Gauge percent={rightPercent} x={12} fill="var(--brain-context)" />
        <use
          href={`#${outlineId}`}
          fill="none"
          stroke={color}
          strokeWidth={STROKE * 2}
          strokeLinejoin="round"
        />
        <path d={FOLDS} fill="none" stroke={color} strokeWidth={STROKE} strokeLinecap="round" />
      </g>
    </svg>
  )
}
