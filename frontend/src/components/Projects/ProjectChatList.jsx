/* A project's Chats list, drawn like the Möbius sidebar's Recents: the same
   rows and status markers. Every row opens its chat and offers the sidebar's
   chat actions menu through the same right-click, hold, and keyboard gestures. */

import { useEffect, useRef, useState } from 'react'
import DrawerItemActionMenu from '../Drawer/DrawerItemActionMenu.jsx'
import DrawerStatusMarker from '../Drawer/DrawerStatusMarker.jsx'
import InlineRenameInput from '../Drawer/InlineRenameInput.jsx'
import useItemMenuGestures, { itemMenuPlacement } from '../Drawer/useItemMenuGestures.js'
import { drawerNameMaxLength } from '../Drawer/drawerRename.js'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import { projectChatStatus } from '../../lib/projectChats.js'
import { writeClipboardText } from '../../runtime/clipboard.js'

const EMPTY_SET = new Set()

function chatLabel(chat) {
  return chat?.title || 'New chat'
}

function ProjectChatRow({ chat, active, ownerRequired, onOpen, onOpenMenu }) {
  const { triggerProps, consumeHeldClick } = useItemMenuGestures(
    (point, trigger, options) => onOpenMenu(chat, point, trigger, options),
  )
  // A running chat shows the sidebar's streaming dot; Archived, Empty and
  // Shared stay a quiet word at the row's end.
  const status = chat.running ? null : projectChatStatus(chat) || (chat.shared ? 'Shared' : null)
  return (
    <button
      type="button"
      className={`drawer__item project-chat-row${active ? ' drawer__item--active' : ''}`}
      aria-current={active ? 'page' : undefined}
      onClick={() => {
        if (consumeHeldClick()) return
        onOpen(chat)
      }}
      {...triggerProps}
    >
      <span className="drawer__item-text">{chatLabel(chat)}</span>
      {status && <small className="project-chat-row__status">{status}</small>}
      {/* The Möbius sidebar's trailing status column. */}
      <span className="drawer__status-slot">
        <DrawerStatusMarker streaming={!!chat.running} ownerRequired={ownerRequired} />
      </span>
    </button>
  )
}

function ProjectChatRename({ chat, onSubmit, onCancel }) {
  return (
    <div className="drawer__item drawer__item--editing">
      <InlineRenameInput
        className="drawer__rename-input"
        initialValue={chat.title || ''}
        maxLength={drawerNameMaxLength('chat')}
        ariaLabel="Rename chat"
        onSubmit={onSubmit}
        onCancel={onCancel}
      />
    </div>
  )
}

export default function ProjectChatList({
  chats,
  pinnedChatIds,
  chatActions,
  ownerInputChatIds = EMPTY_SET,
  // The chat whose tab is in front, highlighted like the sidebar's current chat.
  activeChatId = '',
  onOpenChat,
  // (chat, shared) => shares the chat with the project's members, or stops:
  // the menu offers it in Archive's place.
  onShare,
  onError,
}) {
  const [menu, setMenu] = useState(null)
  const [renamingId, setRenamingId] = useState(null)
  const restoreFocusRef = useRef(null)
  const { open: openMenuHistory, close: closeMenu } = useHistoryDismiss(() => setMenu(null))
  const menuChat = menu
    ? chats.find(chat => String(chat.id) === menu.chatId) || null
    : null

  // A deleted row cannot keep owning the menu.
  useEffect(() => {
    if (menu && !menuChat) closeMenu()
  }, [menu, menuChat, closeMenu])

  function openMenu(chat, point, trigger, { focusFirstAction = false } = {}) {
    openMenuHistory()
    restoreFocusRef.current = trigger
    setMenu({
      chatId: String(chat.id),
      placement: itemMenuPlacement(point, trigger),
      focusFirstAction,
    })
  }

  const menuChatId = menuChat?.id
  const pinned = menuChat ? pinnedChatIds.has(String(menuChatId)) : false
  const archived = !!menuChat?.archived_at
  const label = chatLabel(menuChat)

  return (
    <>
      <div className="project-chats__list">
        {chats.map(chat => (String(chat.id) === renamingId ? (
          <ProjectChatRename
            key={chat.id}
            chat={chat}
            onSubmit={title => {
              setRenamingId(null)
              void chatActions.onRename(chat.id, title)
            }}
            onCancel={() => setRenamingId(null)}
          />
        ) : (
          <ProjectChatRow
            key={chat.id}
            chat={chat}
            active={String(chat.id) === activeChatId}
            ownerRequired={(ownerInputChatIds || EMPTY_SET).has(String(chat.id))}
            onOpen={onOpenChat}
            onOpenMenu={openMenu}
          />
        )))}
      </div>
      <DrawerItemActionMenu
        open={Boolean(menuChat)}
        itemKind="chat"
        itemName={label}
        pinned={pinned}
        archived={archived}
        placement={menu?.placement}
        focusFirstAction={menu?.focusFirstAction === true}
        restoreFocusRef={restoreFocusRef}
        onClose={closeMenu}
        onPin={() => void chatActions.onPin(menuChatId, !pinned)}
        onArchive={onShare ? undefined : () => void chatActions.onSetArchived(menuChatId, !archived)}
        shareAction={onShare && menuChat ? {
          label: menuChat.shared ? 'Stop sharing' : 'Share with project',
          onClick: () => void onShare(menuChat, !menuChat.shared),
        } : undefined}
        onCopy={() => void writeClipboardText(label).then(copied => {
          if (!copied) onError?.("Couldn't copy the name.")
        })}
        onRename={() => setRenamingId(String(menuChatId))}
        projectActionLabel={chatActions.onRemoveFromProject ? 'Remove from project' : undefined}
        onProjectAction={chatActions.onRemoveFromProject
          ? () => void chatActions.onRemoveFromProject(menuChatId).catch(cause => {
            onError?.(cause?.message || 'Could not remove that chat from the project.')
          })
          : undefined}
        onDelete={() => void chatActions.onDelete(menuChatId)}
      />
    </>
  )
}
