/* Other people's cursors and selections in the Projects editor while a
   file is co-edited (lib/liveDocument.js `onPeers`). Each moves with the
   text as anyone types, until the next list arrives. */
import { StateEffect, StateField } from '@codemirror/state'
import { Decoration, EditorView, WidgetType } from '@codemirror/view'
import { peerColor } from '../../lib/peerColor.js'

const setPeers = StateEffect.define()

class PeerCaret extends WidgetType {
  constructor(name, color) { super(); this.name = name; this.color = color }
  eq(other) { return other.name === this.name && other.color === this.color }
  toDOM() {
    const caret = document.createElement('span')
    caret.className = 'cm-peer-caret'
    caret.style.borderLeftColor = this.color
    const label = document.createElement('span')
    label.className = 'cm-peer-label'
    label.style.backgroundColor = this.color
    label.textContent = this.name
    caret.append(label)
    return caret
  }
  ignoreEvent() { return true }
}

function decorations(peers, length) {
  const ranges = []
  for (const peer of peers) {
    if (!Number.isInteger(peer.head)) continue
    const color = peerColor(peer.actor)
    const head = Math.min(peer.head, length)
    const anchor = Math.min(peer.anchor, length)
    if (anchor !== head) {
      ranges.push(Decoration.mark({
        attributes: { style: `background-color: color-mix(in srgb, ${color} 22%, transparent)` },
      }).range(Math.min(anchor, head), Math.max(anchor, head)))
    }
    ranges.push(Decoration.widget({ widget: new PeerCaret(peer.name, color), side: 1 }).range(head))
  }
  return Decoration.set(ranges, true)
}

const peersField = StateField.define({
  create: () => Decoration.none,
  update(value, tr) {
    for (const effect of tr.effects) {
      if (effect.is(setPeers)) return decorations(effect.value, tr.state.doc.length)
    }
    return tr.docChanged ? value.map(tr.changes) : value
  },
  provide: field => EditorView.decorations.from(field),
})

// Names are white on the person's colour; peerColor keeps that at AA contrast.
const peersTheme = EditorView.baseTheme({
  '.cm-peer-caret': { position: 'relative', borderLeft: '2px solid', marginLeft: '-1px', marginRight: '-1px' },
  '.cm-peer-label': {
    position: 'absolute', left: '-2px', bottom: '100%', padding: '0 4px', borderRadius: '3px 3px 3px 0',
    color: 'white', fontSize: '10px', lineHeight: '14px', whiteSpace: 'nowrap', pointerEvents: 'none',
    fontFamily: 'system-ui, sans-serif',
  },
})

export const peerCursors = [peersField, peersTheme]

export function showPeers(view, peers) {
  view.dispatch({ effects: setPeers.of(peers) })
}
