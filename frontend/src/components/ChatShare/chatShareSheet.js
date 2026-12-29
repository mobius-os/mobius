/* What a chat's sharing sheet says and keeps, apart from how it draws:
   the sheet's query, the plain wording, and how one invitation's outcome
   reads. The server owns who has access (routes/chat_shares); every owner
   call answers with the whole sheet, so the cache simply takes that answer. */

export { chatShareKey } from './chatShareKey.js'

// Said once, before the first invitation: what sharing with a person gives.
export const PEOPLE_INTRO = 'They can read what is said in this chat and write to your agent in it. '
  + 'They see its replies, not the steps behind them. '
  + 'It works for them as it does for you, on this Möbius and your subscription, '
  + 'and can reach what your agent can reach, like files and connected accounts. '
  + 'Approvals, keys and restarts stay yours.'

// Said beside the public link while it is off: what turning it on does.
export const LINK_OFF_NOTE = 'Everything already in this chat becomes readable by anyone with the link.'
export const LINK_ON_NOTE = 'Anyone with the link can read this chat as it goes. Turning it off stops the link at once; turning it on again makes a new one.'

// What the owner typed, as the handle the server expects: one leading @,
// no spaces. '' when nothing usable was typed.
export function handleFromInput(value) {
  const bare = String(value || '').trim().replace(/^@+/, '')
  return bare ? `@${bare}` : ''
}

// The sheet as drawn: missing parts read as an ordinary empty sheet.
export function sheetView(sheet) {
  const people = Array.isArray(sheet?.people) ? sheet.people : []
  return {
    refusal: typeof sheet?.refusal === 'string' && sheet.refusal ? sheet.refusal : '',
    people,
    // The plain words about what sharing gives stay up until someone is invited.
    showIntro: people.length === 0,
    linkOn: !!sheet?.link?.on,
    linkUrl: sheet?.link?.on && typeof sheet.link.url === 'string' ? sheet.link.url : '',
  }
}

// How one invitation went, from `POST …/people`: `{ tone, text, joinUrl }`.
// A join link is offered only when delivery failed: their Möbius could not
// take it, so the owner sends the one-use link herself.
export function invitationOutcome(result, handle) {
  const who = handle || 'them'
  if (result?.delivery === 'failed') {
    return {
      tone: 'warning',
      text: `${who}’s Möbius couldn’t take the invitation. Send them this link yourself. It works once and opens this chat in their browser.`,
      joinUrl: typeof result.join_url === 'string' ? result.join_url : '',
    }
  }
  if (result?.delivery === 'unconfirmed') {
    return {
      tone: 'note',
      text: `Couldn’t confirm ${who} received it. It may still arrive. If it doesn’t, make them a join link from their row.`,
      joinUrl: '',
    }
  }
  return { tone: 'ok', text: `Invitation sent to ${who}.`, joinUrl: '' }
}

// Whether the owner may make this person a one-use join link: anyone not in
// yet, anyone whose access ended, and someone who joined by link, whose one
// browser tab was their only way in (chat_shares.issue_invitation). An
// accepted invitation needs none.
export function canGetJoinLink(person) {
  return person?.state === 'invited' || person?.state === 'ended'
    || (person?.state === 'joined' && person.kind === 'link')
}

// `ended`: they joined, but a month away or signing out everywhere ended it.
export function personStateLabel(person) {
  if (person?.state === 'left') return 'Left'
  if (person?.state === 'ended') return 'Access ended'
  const state = person?.state === 'joined' ? 'Joined' : 'Invited'
  return person?.kind === 'link' ? `${state} by link` : state
}
