const LABEL = 'An automatic update is waiting for you'

/** The amber dot on a Settings control. The control names this `id` in
 *  `aria-describedby`, so a focused button says what the dot shows. */
export default function UpdateWaitingDot({ id }) {
  return <span id={id} className="drawer__update-dot" role="img" aria-label={LABEL} title={LABEL} />
}
