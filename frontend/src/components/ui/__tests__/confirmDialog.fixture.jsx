// The confirmation as Möbius opens it (lib/confirmDialog.js), for
// confirmDialogLayout.test.js. `window.ask(question)` opens one; its answer
// lands in `window.answers`. `detailLines` adds that many lines of details.
import { createElement } from 'react'
import { confirmDialog } from '../../../lib/confirmDialog.js'
import '../../../index.css'

window.answers = []
window.ask = ({ detailLines, ...question }) => {
  const details = detailLines
    ? createElement('pre', null, Array.from({ length: detailLines }, (_, line) => createElement('div', { key: line }, `+ changed line ${line}`)))
    : undefined
  confirmDialog({ confirmLabel: 'Create and move', ...question, details }).then(answer => window.answers.push(answer))
}
