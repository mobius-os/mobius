/* The unchanged lines a diff folds away, and opening them in place. */
import { useEffect, useMemo, useState } from 'react'
import ArrowDown from 'lucide-react/dist/esm/icons/arrow-down.mjs'
import ArrowUp from 'lucide-react/dist/esm/icons/arrow-up.mjs'
import UnfoldVertical from 'lucide-react/dist/esm/icons/unfold-vertical.mjs'
import { GAP_STEP, foldedHunks, gapLabel } from '../../lib/foldDiff.js'
import './DiffGaps.css'

/** `onFoldable` hears whether the diff holds lines it folds away. */
export function useFoldedFile(file, { whole, showAll, onFoldable }) {
  const [opened, setOpened] = useState([])
  const folded = useMemo(
    () => file && ({ ...file, hunks: foldedHunks(file, { whole, opened, showAll }) }),
    [file, whole, opened, showAll],
  )
  const foldable = useMemo(() => whole && !!file && foldedHunks(file, { whole }).some(hunk => hunk.gap), [file, whole])
  useEffect(() => { onFoldable?.(foldable) }, [foldable]) // eslint-disable-line react-hooks/exhaustive-deps
  return { file: folded, open: (from, to) => setOpened(current => [...current, [from, to]]) }
}

/** What stands before a hunk instead of Git's "@@" line. */
export function gapHeader({ gap }, open) {
  if (!gap) return null
  const label = gapLabel(gap.count)
  if (gap.from == null) return <div className="diff-gap"><span className="diff-gap__label">{label}</span></div>
  const long = gap.count > GAP_STEP * 2
  return (
    <div className="diff-gap">
      <button type="button" className="diff-gap__label" title="Show these lines" aria-label={`Show ${label}`} onClick={() => open(gap.from, gap.to)}>
        <UnfoldVertical size={13} aria-hidden="true" />{label}
      </button>
      {long && !gap.first && <button type="button" className="diff-gap__step" title={`${GAP_STEP} more lines below the change above`} aria-label={`Show ${GAP_STEP} more lines down`} onClick={() => open(gap.from, gap.from + GAP_STEP - 1)}><ArrowDown size={13} aria-hidden="true" />{GAP_STEP}</button>}
      {long && !gap.last && <button type="button" className="diff-gap__step" title={`${GAP_STEP} more lines above the change below`} aria-label={`Show ${GAP_STEP} more lines up`} onClick={() => open(gap.to - GAP_STEP + 1, gap.to)}><ArrowUp size={13} aria-hidden="true" />{GAP_STEP}</button>}
    </div>
  )
}
