/* Changes read side by side or inline; the choice is remembered. */
import { useState } from 'react'
import Columns2 from 'lucide-react/dist/esm/icons/columns-2.mjs'
import Rows2 from 'lucide-react/dist/esm/icons/rows-2.mjs'

const DIFF_LAYOUT_KEY = 'mobius:project-diff-layout'

function readDiffLayout() {
  try { return localStorage.getItem(DIFF_LAYOUT_KEY) === 'unified' ? 'unified' : 'split' } catch { return 'split' }
}

// Changes read as chosen here; until then a narrow place (a phone), where two
// columns would cut off the new text, reads them inline, and a wide one as
// last remembered.
export function diffLayoutFor({ chosen, remembered, narrow }) {
  return chosen ?? (narrow ? 'unified' : remembered)
}

export function useDiffLayout(narrow) {
  const [remembered] = useState(readDiffLayout)
  const [chosen, setChosen] = useState(null)
  const choose = layout => {
    setChosen(layout)
    try { localStorage.setItem(DIFF_LAYOUT_KEY, layout) } catch { /* the choice lasts this visit */ }
  }
  return [diffLayoutFor({ chosen, remembered, narrow }), choose]
}

// `iconOnly` where the words have no room.
export default function DiffLayoutSwitch({ layout, onLayout, iconOnly = false }) {
  return (
    <div className="project-finder__diff-layout" role="group" aria-label="Diff layout">
      {[['split', 'Side by side', Columns2], ['unified', 'Inline', Rows2]].map(([id, label, Icon]) => (
        <button key={id} type="button" aria-pressed={layout === id} aria-label={iconOnly ? label : undefined} title={iconOnly ? label : undefined} onClick={() => onLayout(id)}>
          <Icon size={iconOnly ? 15 : 13} aria-hidden="true" />{iconOnly ? null : ` ${label}`}
        </button>
      ))}
    </div>
  )
}
