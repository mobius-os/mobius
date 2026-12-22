/* The beach ball's six longitudinal panels and white pole caps. */

// The cap edge sits on a mesh latitude ring (12 of 96 rows) so it stays smooth.
export const BALL = Object.freeze({ radius: 1.6, panels: 6, capHeight: Math.cos(Math.PI / 8) })
export const PANEL_COLORS = Object.freeze([0xe63946, 0xf7f2e6, 0x2f7de1, 0xf7f2e6, 0xffbf2e, 0xf7f2e6])
export const CAP_COLOR = 0xf7f2e6

/* Colour of the surface at a direction from the centre (z is the pole axis). */
export function ballColorAt(x, y, z) {
  const length = Math.hypot(x, y, z) || 1
  if (Math.abs(z / length) >= BALL.capHeight) return CAP_COLOR
  const turn = (Math.atan2(y, x) / (2 * Math.PI) + 1) % 1
  return PANEL_COLORS[Math.floor(turn * BALL.panels) % BALL.panels]
}
