// One steady colour per person working in a file (their cursor in the
// editor and their name beside it), from their actor key. Names are white
// 10–11px text on these colours, so each hue has its own lightness: as light
// as it can be while white text on it still reaches WCAG AA (4.5:1).
export const PEER_COLORS = [
  [212, 45], [152, 30], [28, 38], [280, 45], [340, 45], [188, 32], [96, 29], [248, 45],
].map(([hue, lightness]) => `hsl(${hue} 70% ${lightness}%)`)

export function peerColor(actor) {
  let hash = 0
  for (const char of String(actor || '')) hash = (hash * 31 + char.codePointAt(0)) >>> 0
  return PEER_COLORS[hash % PEER_COLORS.length]
}
