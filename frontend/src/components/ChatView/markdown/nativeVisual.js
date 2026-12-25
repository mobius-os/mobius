/* Read native chart and diagram data from an explicit assistant reply block. */

import { fencedCodeIsOpen } from './markdownParser.js'

const plainText = (value, max) => typeof value === 'string' && value.trim() !== '' && value.length <= max
const lossValue = value => Number.isFinite(value) && value >= 0
const startAt = (value, count, fallback) => Number.isInteger(value) && value >= 0 && value < count
  ? value
  : fallback

export function parseVisual(text) {
  if (text.length > 20000) return null
  let data
  try { data = JSON.parse(text) } catch { return null }
  if (!plainText(data?.title, 140)) return null
  const { kind, title } = data
  const caption = plainText(data.caption, 240) ? data.caption : null
  if (kind === 'loss-curve') {
    const { samples } = data
    if (!Array.isArray(samples) || samples.length < 2 || samples.length > 500
      || !samples.every(row => Array.isArray(row) && row.length === 2 && row.every(lossValue))) return null
    return { kind, title, caption, samples, initial: startAt(data.initial, samples.length, samples.length - 1) }
  }
  if (kind === 'flow') {
    const { steps } = data
    if (!Array.isArray(steps) || steps.length < 2 || steps.length > 8) return null
    const normalized = []
    for (const step of steps) {
      if (!plainText(step?.label, 45) || !plainText(step.detail, 450)) return null
      const { label, detail, marks = [] } = step
      if (!Array.isArray(marks) || marks.length > 8 || !marks.every(mark =>
        Array.isArray(mark) && mark.length === 2 && plainText(mark[0], 24) && plainText(mark[1], 40)
      )) return null
      normalized.push({ label, detail, marks })
    }
    return { kind, title, caption, steps: normalized, initial: startAt(data.initial, steps.length, 0) }
  }
  return null
}

/** The visual a top-level token of a settled assistant reply draws, or null:
 *  only a closed `mobius-visual` fence whose data parseVisual accepts. The
 *  renderer (blocks.jsx) and Copy of a reply that is not on screen
 *  (messageCopy.js) both decide here, so they agree on every fence. */
export function visualFromToken(token) {
  return token?.type === 'code' && token.lang === 'mobius-visual' && !fencedCodeIsOpen(token)
    ? parseVisual(token.text)
    : null
}

/** What a visual copies as: its data, not its controls. */
export function visualPlainText({ kind, title, caption, samples, steps }) {
  const rows = kind === 'loss-curve'
    ? ['Epoch\tTraining\tValidation', ...samples.map(([train, validation], i) => `${i + 1}\t${train}\t${validation}`)]
    : steps.map(({ label, detail, marks }, i) => `${i + 1}. ${label}: ${detail}`
      + (marks.length ? ` (${marks.map(mark => mark.join(' ')).join(', ')})` : ''))
  return [title, caption, rows.join('\n')].filter(Boolean).join('\n\n')
}
