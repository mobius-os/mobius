import { Component, createRef } from 'react'
import { toTextarea } from '../../lib/lineBreaks.js'
import { caretIn } from '../../lib/textMerge.js'

// A controlled textarea whose text can also change by itself while someone
// types in it: a save combined with another person's change, or a refresh.
// The browser then puts the caret at the end, and the next words with it.
// This keeps the caret, any selection and the scroll where the person was.
// A class, since only one is asked before React changes the text.
export default class SteadyTextarea extends Component {
  box = createRef()

  getSnapshotBeforeUpdate() {
    const box = this.box.current
    if (box !== document.activeElement || box.value === toTextarea(this.props.value)) return null
    return { text: box.value, start: box.selectionStart, end: box.selectionEnd, direction: box.selectionDirection, top: box.scrollTop }
  }

  componentDidUpdate(_props, _state, before) {
    if (!before) return
    const box = this.box.current
    const [start, end] = [before.start, before.end].map(at => caretIn(before.text, box.value, at))
    box.setSelectionRange(start, end, before.direction)
    box.scrollTop = before.top
  }

  render() {
    return <textarea ref={this.box} {...this.props} />
  }
}
