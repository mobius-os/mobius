/* Explore loss samples or diagram stages directly in a reply. */

import { useEffect, useId, useRef, useState } from 'react'
import './NativeVisual.css'

const plotHeight = 166
const right = 18
const top = 10
const bottom = 23
const formatLoss = new Intl.NumberFormat(undefined, { maximumSignificantDigits: 3 })

function lossLabel(value) {
  if (value === 0) return '0'
  if (value < .001 || value >= 1e5) return value.toExponential(1)
  return formatLoss.format(value)
}

function LossCurve({ samples, initial }) {
  const plot = useRef(null)
  const [width, setWidth] = useState(340)
  const [index, setIndex] = useState(initial)
  const plotLabel = useId()
  useEffect(() => {
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(([entry]) => setWidth(entry.contentRect.width))
    observer.observe(plot.current)
    return () => observer.disconnect()
  }, [])

  const last = samples.length - 1
  const [train, validation] = samples[index]
  const peak = Math.max(...samples.flat()) || 1
  const order = 10 ** Math.floor(Math.log10(peak))
  const ceiling = Math.ceil(peak / order) * order
  const max = Number.isFinite(ceiling) ? ceiling : peak
  const left = max >= 10000 || max < .1 ? 70 : 42
  const usableWidth = Math.max(1, width - left - right)
  const x = step => left + step / last * usableWidth
  const y = loss => plotHeight - bottom - (loss / max) * (plotHeight - top - bottom)
  const ticks = [...new Set([0, ...[1, 2, 3, 4].map(tick => Math.round(last * tick / 4))])]
  const valueTicks = [...new Set([0, .25, .5, .75, 1].map(fraction => max * fraction))]
  const best = samples.reduce((bestIndex, values, i) => values[1] < samples[bestIndex][1] ? i : bestIndex, 0)
  const detail = validation === samples[best][1] ? 'Lowest validation loss in this run.'
    : `Best validation is at epoch ${best + 1}.`
  const locate = event => {
    const bounds = event.currentTarget.getBoundingClientRect()
    if (!bounds.width) return
    const plotX = (event.clientX - bounds.left) * width / bounds.width
    const offset = (plotX - left) / usableWidth
    setIndex(Math.round(Math.min(1, Math.max(0, offset)) * last))
  }

  return <>
    <div className="md-loss-values">
      <strong>Epoch {index + 1}</strong>
      <span className="md-loss-training">Training <strong>{lossLabel(train)}</strong></span>
      <span className="md-loss-validation">Validation <strong>{lossLabel(validation)}</strong></span>
    </div>
    <svg
      ref={plot}
      className="md-loss-plot"
      role="img"
      aria-labelledby={plotLabel}
      viewBox={`0 0 ${Math.max(1, width)} ${plotHeight}`}
      onPointerDown={event => {
        if (event.button !== 0 || !event.isPrimary) return
        event.currentTarget.setPointerCapture(event.pointerId)
        locate(event)
      }}
      onPointerMove={event => {
        if (event.currentTarget.hasPointerCapture(event.pointerId)) locate(event)
      }}
    >
      <title id={plotLabel}>Training and validation loss by epoch</title>
      {valueTicks.map(value => (
        <g key={value}>
          <line className="md-loss-grid" x1={x(0)} x2={x(last)} y1={y(value)} y2={y(value)} />
          <text x={left - 6} y={y(value) + 4} textAnchor="end">{lossLabel(value)}</text>
        </g>
      ))}
      {ticks.map(tick => <text key={tick} x={x(tick)} y={plotHeight - 4} textAnchor="middle">{tick + 1}</text>)}
      <line className="md-loss-cursor" x1={x(index)} x2={x(index)} y1={top} y2={y(0)} />
      {['training', 'validation'].map((series, column) => (
        <g key={series} className={`md-loss-series md-loss-${series}`}>
          <polyline points={samples.map((sample, i) => `${x(i)},${y(sample[column])}`).join(' ')} />
          <circle cx={x(index)} cy={y(samples[index][column])} r={4} />
        </g>
      ))}
    </svg>
    <input
      className="md-loss-range"
      style={{ paddingLeft: left - 8, paddingRight: right - 8 }}
      type="range"
      min={1}
      max={samples.length}
      value={index + 1}
      aria-label="Select epoch"
      aria-valuetext={`Epoch ${index + 1}: training ${lossLabel(train)}, validation ${lossLabel(validation)}`}
      onChange={event => setIndex(Number(event.target.value) - 1)}
    />
    <p className="md-visual-detail">{detail}</p>
  </>
}

function Flow({ steps, initial, title }) {
  const [current, setCurrent] = useState(initial)
  const { detail, marks } = steps[current]
  return <>
    <ol className="md-flow-stages" aria-label={`${title} stages`}>
      {steps.map(({ label }, i) => (
        <li key={i}>
          <button type="button" aria-pressed={i === current} onClick={() => setCurrent(i)}>
            <span className="md-flow-order" aria-hidden="true">{i + 1}</span> {label}
          </button>
        </li>
      ))}
    </ol>
    <div aria-live="polite">
      {marks.length > 0 && (
        <div className="md-flow-marks">
          {marks.map(([text, value], i) => <span key={i}>{text} <small>{value}</small></span>)}
        </div>
      )}
      <p className="md-visual-detail">{detail}</p>
    </div>
  </>
}

// Reply Copy reads the rendered block (markdownClipboard.js), so the visual
// names the readable text it stands for: its data, not its controls.
function visualPlainText({ kind, title, caption, samples, steps }) {
  const rows = kind === 'loss-curve'
    ? ['Epoch\tTraining\tValidation', ...samples.map(([train, validation], i) => `${i + 1}\t${train}\t${validation}`)]
    : steps.map(({ label, detail, marks }, i) => `${i + 1}. ${label}: ${detail}`
      + (marks.length ? ` (${marks.map(mark => mark.join(' ')).join(', ')})` : ''))
  return [title, caption, rows.join('\n')].filter(Boolean).join('\n\n')
}

/** `visual` is the fence's data as parseVisual validated it. */
export default function NativeVisual({ token, visual }) {
  const titleId = useId()
  return (
    <section
      key={token.text}
      className="md-native-visual"
      aria-labelledby={titleId}
      data-plain-text={visualPlainText(visual)}
    >
      <h3 id={titleId}>{visual.title}</h3>
      {visual.caption && <p className="md-visual-caption">{visual.caption}</p>}
      {visual.kind === 'loss-curve'
        ? <LossCurve samples={visual.samples} initial={visual.initial} />
        : <Flow steps={visual.steps} initial={visual.initial} title={visual.title} />}
    </section>
  )
}
