// The wrapped message box of tests/app-extras.spec.mjs: Möbius's own with a row
// above it, which breaks when asked to.
import { useState } from 'react'
import { Button } from 'mobius/page'

export default function Composer({ Original, app, ...props }) {
  const [broken, setBroken] = useState(false)
  if (broken) throw new Error('The part broke')
  return <>
    <div className="fixture-row" style={{ pointerEvents: 'auto' }}>
      <Button size="sm" onClick={() => props.onInputChange(`From ${app.name}`)}>Fill in</Button>
      <Button size="sm" onClick={() => setBroken(true)}>Break</Button>
    </div>
    <Original {...props} />
  </>
}
