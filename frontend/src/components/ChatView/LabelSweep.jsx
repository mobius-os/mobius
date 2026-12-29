import { useEffect, useRef } from 'react'
import './LabelSweep.css'

// Enough slices that neighbours never differ visibly in brightness.
const COUNT = 12
const SLICES = Array.from({ length: COUNT }, (_, slice) => {
  // The band reaches each slice a moment after the one before it, and is past
  // the last after about a second; the rest of the pass is dark.
  const start = 0.117 + slice * 0.0104
  return {
    style: { clipPath: `inset(0 ${100 - ((slice + 1) * 100) / COUNT}% 0 ${(slice * 100) / COUNT}%)` },
    pass: { opacity: [0, 0, 1, 1, 0, 0], offset: [0, start, start + 0.07, start + 0.12, start + 0.185, 1] },
  }
})

/* Liveness IS the label: a soft bright band crosses it while its work runs.

   The band is the label's own text in a brighter colour, cut into upright
   slices that lie exactly over it and never move; each only fades in and out.
   Opacity is what a browser animates without the page's own thread, for as long
   as an agent works. Sliding a mask over the text instead restyled and repainted
   the chat on every frame, more the longer the chat; sliding a window with the
   text held still inside it painted a doubled "Thinking" on WebKit (owner
   report, 2026-07-17). The fades start here rather than in CSS because a CSS
   animation wakes the page at every slice's every turn. */
export default function LabelSweep({ text }) {
  const ref = useRef(null)
  useEffect(() => {
    if (!ref.current.animate) return undefined // Then the label just stays plain.
    const passes = SLICES.map(({ pass }, slice) =>
      ref.current.children[slice].animate(pass, { duration: 2400, iterations: Infinity }))
    return () => passes.forEach(animation => animation.cancel())
  }, [])
  return (
    <span ref={ref} className="chat__label-sweep" aria-hidden="true">
      {SLICES.map(({ style }, slice) => <span key={slice} style={style} data-text={text} />)}
    </span>
  )
}
