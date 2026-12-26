/* The app component opened from one chat's message box. It may add text to the
   draft; only the owner sends it. */
import { useCallback, useRef } from 'react'
import { closeExtra, composerSlot, useOpenedExtra } from '../../lib/openedExtras.js'
import ExtraSheet from './ExtraSheet.jsx'

export const composerItem = (chatId, draft) => ({ kind: 'composer', chatId, draft })

export default function ComposerExtras({ chatId, hidden, draft, onDraftChange, onInternalNav }) {
  const slot = composerSlot(chatId)
  const opened = useOpenedExtra(slot, hidden)
  const latest = useRef(null)
  latest.current = { draft, onDraftChange }
  const insert = useCallback(text => {
    const { draft: current, onDraftChange: change } = latest.current
    change(current && !/\s$/.test(current) ? `${current} ${text}` : `${current}${text}`)
  }, [])
  const close = useCallback(() => closeExtra(slot), [slot])
  return opened && <ExtraSheet key={opened.id} extra={opened.extra} item={opened.item} place="composer" onInsert={insert}
    onClose={close} onInternalNav={onInternalNav} />
}
