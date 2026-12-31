/* The Möbius credit: a coin with the Möbius loop on it, shown beside every
   amount of credits. Its colours are the coin's own, in every theme.

   An image rather than inline SVG: gradients are found by id across the whole
   document, so a copy on a hidden page would blank the ones being looked at. */

const LOOP = 'M50 50C41 35 21 34 21 50S41 66 50 50S79 34 79 50S59 65 50 50'
const SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="2 2 96 96"><defs>'
  + '<linearGradient id="r" x1=".15" y1="0" x2=".85" y2="1"><stop offset="0" stop-color="#d9ccff"/><stop offset=".45" stop-color="#8b6cf7"/><stop offset="1" stop-color="#4a2bb8"/></linearGradient>'
  + '<radialGradient id="f" cx=".35" cy=".25" r=".95"><stop offset="0" stop-color="#a78bff"/><stop offset=".6" stop-color="#6a48e0"/><stop offset="1" stop-color="#43249f"/></radialGradient>'
  + '<linearGradient id="l" gradientUnits="userSpaceOnUse" x1="20" y1="36" x2="80" y2="64"><stop offset="0" stop-color="#fff"/><stop offset=".5" stop-color="#d6c9ff"/><stop offset="1" stop-color="#fff"/></linearGradient></defs>'
  + '<circle cx="50" cy="50" r="48" fill="url(#r)"/><circle cx="50" cy="50" r="40" fill="url(#f)"/><g fill="none" stroke-width="9.5">'
  + `<path d="${LOOP}" stroke="url(#l)" stroke-linecap="round" stroke-linejoin="round"/>`
  // The loop's middle again with a gap around it, so one strand passes over the other.
  + `<path d="${LOOP}" pathLength="100" stroke-dasharray="0 43.5 13 100" stroke="#5a38cf" stroke-width="15.5"/>`
  + `<path d="${LOOP}" pathLength="100" stroke-dasharray="0 38 24 100" stroke="url(#l)"/>`
  + '<path d="M18 33A36 36 0 0 1 43 14.5" stroke="#fff" stroke-opacity=".75" stroke-width="4.5" stroke-linecap="round"/></g></svg>'
const SRC = `data:image/svg+xml,${encodeURIComponent(SVG)}`

/** Decoration beside an amount: whatever it stands for is also said in words. */
export default function CreditCoin({ size = 16, className }) {
  return <img className={className} src={SRC} width={size} height={size} alt="" aria-hidden="true" draggable={false} />
}
