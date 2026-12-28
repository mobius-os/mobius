/* What a live block's frame holds and what it may tell Möbius. It loads with the
   first block drawn (LiveFrame.jsx), not with the app. */
import { LIVE_HEIGHT } from './liveBlock.js'

/** Möbius's colours and type, so a block looks at home without any styling. */
export const THEME_TOKENS = ['--bg', '--surface', '--surface-2', '--border', '--text', '--muted', '--accent',
  '--green', '--danger', '--warning', '--font', '--mono']

const STYLE = `
*{box-sizing:border-box;scrollbar-width:none}
*::-webkit-scrollbar{display:none}
html{color-scheme:var(--scheme);background:transparent}
body{margin:0;padding:2px;background:transparent;color:var(--text);font:15px/1.5 var(--font),system-ui,sans-serif;overflow-wrap:anywhere}
button,input,select,textarea{font:inherit;color:inherit;accent-color:var(--accent)}
button{min-height:36px;padding:0 12px;border:1px solid var(--border);border-radius:9px;background:var(--surface-2);cursor:pointer}
input:not([type=range],[type=checkbox],[type=radio],[type=color]),select,textarea{padding:7px 10px;border:1px solid var(--border);border-radius:9px;background:var(--surface)}
input[type=range]{width:100%}
table{border-collapse:collapse}td,th{padding:6px 10px;border-bottom:1px solid var(--border);text-align:left}
svg,canvas,img{display:block;max-width:100%}
@media (pointer:coarse){button{min-height:44px}}`

// Runs first in the frame, then leaves the page. `mobius.draft` offers text for
// the message box, once per real tap or key press on something in the block. The
// key signs what it says: the block's own code cannot read it or fake the tap.
// Some browsers let a frame take the keyboard while the reader types elsewhere
// (Chrome 151; 159 does not). So keys reach the block only once the reader is
// `inside`, and offer text only once they `came` with a tap or Tab. Möbius lets in
// the keys of a reader who came another way, such as with a screen reader. Möbius
// hears nothing of a tap inside a frame, so its first use is told (`touched`): a
// finished tap, a key or a changed control, not a swipe that scrolls the chat, Tab
// passing through or a frame that took the keyboard by itself.
// Each height says whether the block is still `opening`, as it will be when drawn
// again: until the reader's first move, or half a second after the first height
// was told. A frame out of view may tell that long after it loaded.
// A wheel, scroll key or finger over the frame scrolls the chat, which hears none
// of them, so they are told too (`input`), unless something in the block takes them:
// a part of it that can still scroll that way (`takes`), or its code, such as a 3D
// view that zooms (`defaultPrevented`, known once every listener has run). The frame
// itself scrolls only when it is taller than a block may be; otherwise one still
// being sized would catch the wheel. Fingers are counted by the browser's own
// getters: a block that replaced them could hold the chat as if still touched.
const script = key => `(key=>{
document.currentScript.remove()
let tapped=-Infinity,inside=false,came=false,touched=false,opening=true,told=false
const now=performance.now.bind(performance)
const focused=document.hasFocus.bind(document)
const send=parent.postMessage.bind(parent)
const post=message=>send({mobiusLive:message},'*')
const enter=yes=>{inside=came=yes}
const ask=()=>{if(!inside)post({entered:true,key})}
const on=(type,run)=>addEventListener(type,event=>{if(event.isTrusted)run(event)},true)
on('pointerdown',()=>enter(true))
for(const type of['pointerup','keydown','input'])on(type,event=>{if(!touched&&inside&&event.key!=='Tab'&&event.key!=='Shift'){touched=true;post({touched,key})}})
const opened=()=>{if(told)opening=false}
for(const type of['pointermove','pointerdown','keydown','input'])on(type,opened)
const input=what=>post({input:what,key})
const later=setTimeout.bind(globalThis),look=getComputedStyle.bind(globalThis)
const takes=(node,down)=>{for(;node;node=node.parentElement)if((down?node.scrollHeight-node.clientHeight-node.scrollTop:node.scrollTop)>=1&&/auto|scroll/.test(look(node).overflowY))return true
return false}
const scrolls=(event,down,what)=>{if(!takes(event.target,down))later(()=>{if(!event.defaultPrevented)input(what)})}
on('wheel',event=>scrolls(event,event.deltaY>0,{type:'wheel',deltaY:event.deltaY,ctrlKey:event.ctrlKey}))
if(globalThis.TouchEvent){
const own=(type,name)=>Function.prototype.call.bind(Object.getOwnPropertyDescriptor(type.prototype,name).get)
const touches=own(TouchEvent,'touches'),count=own(TouchList,'length')
for(const type of['touchstart','touchend','touchcancel'])on(type,event=>input({type:'touch',touches:count(touches(event))}))}
on('keydown',event=>{if(inside&&/^(Arrow(Up|Down)|Page(Up|Down)|Home|End| )$/.test(event.key)&&!event.target.closest?.('input,select,textarea,button,a,[contenteditable]'))scrolls(event,/Down|End/.test(event.key)||event.key===' '&&!event.shiftKey,{type:'keydown',key:event.key,shiftKey:event.shiftKey})})
on('pointercancel',()=>{if(!focused())enter(false)})
on('focus',event=>{if(event.target===globalThis)ask()})
on('blur',event=>{if(event.target===globalThis)enter(false)})
for(const type of['keydown','keypress','keyup','beforeinput','input','compositionstart','compositionupdate'])on(type,event=>{
if(event.key==='Tab')enter(true)
if(!inside){event.preventDefault();event.stopImmediatePropagation();ask()}})
on('click',event=>{if(came||event.detail)tapped=now()})
globalThis.mobius={draft:text=>{if(now()-tapped<1000){tapped=-Infinity;post({draft:String(text),key})}}}
addEventListener('error',event=>post({error:event.message||'It stopped.'}))
addEventListener('unhandledrejection',event=>post({error:String(event.reason?.message||event.reason)}))
on('message',event=>{if(event.source!==parent)return
if(event.data?.inside)inside=focused()
for(const[name,value]of Object.entries(event.data?.theme||{}))document.documentElement.style.setProperty(name,value)})
addEventListener('DOMContentLoaded',()=>new ResizeObserver(()=>{const height=document.body.offsetHeight
document.documentElement.style.overflowY=height>${LIVE_HEIGHT.max}?'auto':'hidden'
post({height,opening})
if(!told){told=true;setTimeout(opened,500)}}).observe(document.body))})(${JSON.stringify(key)})`

const attribute = text => text.replace(/&/g, '&amp;').replace(/"/g, '&quot;')

export const usesThree = html => /\bTHREE\b/.test(html)

/** The frame's whole document. `threeUrl` is the 3D library's address, used
 *  only by a block that names `THREE`. */
export function liveDocument(html, { theme = {}, origin = '', threeUrl = '', key = '' } = {}) {
  const library = threeUrl && usesThree(html) ? new URL(threeUrl, origin).href : ''
  // The block may load nothing except that library.
  const policy = `default-src 'none'; script-src 'unsafe-inline'${library ? ` ${library}` : ''}; `
    + "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; form-action 'none'; base-uri 'none'"
  const tokens = Object.entries(theme).map(([name, value]) => `${name}:${value}`).join(';')
  return `<!doctype html><html style="${attribute(tokens)}"><head><meta charset="utf-8">`
    + `<meta http-equiv="Content-Security-Policy" content="${attribute(policy)}">`
    + `<meta name="viewport" content="width=device-width,initial-scale=1"><style>${STYLE}</style><script>${script(key)}</script>`
    + `${library ? `<script src="${attribute(library)}"></script>` : ''}</head><body>${html}</body></html>`
}

/** The reader's own input over the frame, as the chat's scroll owner takes it. */
function liveInput({ type, deltaY = 0, ctrlKey = false, key = '', shiftKey = false, touches = 0 }) {
  if (type === 'wheel') return { input: { type, deltaY: Number(deltaY) || 0, ctrlKey: ctrlKey === true } }
  if (type === 'touch') return { input: { type, touches: Number(touches) || 0 } }
  return type === 'keydown' ? { input: { type, key: String(key), shiftKey: shiftKey === true } } : null
}

/** What one message from the block's frame says, or null. Text, its first use, and
 *  that the keyboard came to it count only with the frame's `key`. */
export function liveReport(data, key) {
  const raw = data?.mobiusLive
  if (!raw || typeof raw !== 'object') return null
  if (typeof raw.error === 'string') return { error: raw.error }
  if (typeof raw.draft === 'string') return raw.key === key && raw.draft.trim() ? { draft: raw.draft } : null
  if (raw.touched === true) return raw.key === key ? { touched: true } : null
  if (raw.input) return raw.key === key ? liveInput(raw.input) : null
  if (raw.entered === true) return raw.key === key ? { entered: true } : null
  if (!Number.isFinite(raw.height)) return null
  return { height: Math.min(LIVE_HEIGHT.max, Math.max(LIVE_HEIGHT.min, Math.ceil(raw.height))), opening: raw.opening === true }
}

/** The text box that just lost the keyboard, unless Tab moved it on: a frame
 *  that has it now took it from the reader's typing. */
export function watchTextBoxLeft(target, signal) {
  let left = null
  let tab = -Infinity
  target.addEventListener('keydown', event => { if (event.key === 'Tab') tab = event.timeStamp }, { capture: true, signal })
  target.addEventListener('focusout', event => {
    const box = event.target.closest?.('input, textarea, [contenteditable="true"]')
    left = box && event.timeStamp - tab > 500 ? { box, at: event.timeStamp } : null
  }, { capture: true, signal })
  return at => (left && at - left.at < 500 ? left.box : null)
}
