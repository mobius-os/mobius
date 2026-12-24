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

// [the layout, the choice of it as actions for a ToolbarButton or ToolbarActions].
export function useDiffLayout(narrow) {
  const [remembered] = useState(readDiffLayout)
  const [chosen, setChosen] = useState(null)
  const choose = layout => {
    setChosen(layout)
    try { localStorage.setItem(DIFF_LAYOUT_KEY, layout) } catch { /* the choice lasts this visit */ }
  }
  const layout = diffLayoutFor({ chosen, remembered, narrow })
  return [layout, [['split', 'Side by side', Columns2], ['unified', 'Inline', Rows2]]
    .map(([id, label, Icon]) => ({ id, label, Icon, checked: layout === id, onClick: () => choose(id) }))]
}
