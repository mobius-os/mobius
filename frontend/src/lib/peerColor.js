// One steady colour per person working in a file (their cursor in the
// editor and their name beside it), from their actor key.
const HUES = [212, 152, 28, 280, 340, 188, 96, 248]

export function peerColor(actor) {
  let hash = 0
  for (const char of String(actor || '')) hash = (hash * 31 + char.codePointAt(0)) >>> 0
  return `hsl(${HUES[hash % HUES.length]} 70% 45%)`
}
