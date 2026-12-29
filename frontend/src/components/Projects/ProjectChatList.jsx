/* A project's Chats list, drawn like the Möbius sidebar's Recents: the same
   rows (ui/ListRow) and status markers. Every row opens its chat and offers the
   sidebar's chat actions menu through the same right-click, hold, and keyboard
   gestures. A member's lists (GuestChats.jsx) draw through the same rows, menu
   state and rename field exported here. */

import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import DrawerItemActionMenu from '../Drawer/DrawerItemActionMenu.jsx'
import DrawerStatusMarker from '../Drawer/DrawerStatusMarker.jsx'
import InlineRenameInput from '../Drawer/InlineRenameInput.jsx'
import useItemMenuGestures, { itemMenuPlacement } from '../Drawer/useItemMenuGestures.js'
import { drawerNameMaxLength } from '../Drawer/drawerRename.js'
import RecentsDateHeading from '../Drawer/RecentsDateHeading.jsx'
import { newestRecentFirst, recentAt } from '../Drawer/drawerInformationArchitecture.js'
import { recentsDateGroup, useRecentsByDate } from '../Drawer/recentsByDate.js'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import { projectChatStatus } from '../../lib/projectChats.js'
import { writeClipboardText } from '../../runtime/clipboard.js'
import ListRow from '../ui/ListRow.jsx'

const EMPTY_SET = new Set()
// Projects remember their own collapsed groups, so collapsing Earlier in the
// Möbius sidebar never hides a project's chats.
const COLLAPSED_GROUPS_KEY = 'mobius:project:chats-collapsed-groups:v1'

// Pinned chats oldest pin first, as the Möbius sidebar lists them. The shell's
// row knows when; a pin still being saved has no time yet and goes last. Stamps
// compare as text: dragging a pin moves it by microseconds, which Date drops.
export function pinnedInOrder(chats, liveChatById) {
  const pinnedAt = chat => liveChatById?.get(String(chat.id))?.pinned_at || '~'
  return [...chats].sort((a, b) => (pinnedAt(a) < pinnedAt(b) ? -1 : pinnedAt(a) > pinnedAt(b) ? 1 : 0))
}

export function chatLabel(chat) {
  return chat?.title || 'New chat'
}

export function copyChatName(label, onError) {
  void writeClipboardText(label).then(copied => {
    if (!copied) onError?.("Couldn't copy the name.")
  })
}

/* Puts focus on a chat's row wherever the sidebar now draws it: a pin moves the
   row between Pinned and the list below, as a new element. When its date group
   is collapsed there, that group's heading takes it. */
function focusChatRow(nav, chat, options) {
  const row = nav?.querySelector(`[data-chat-id="${CSS.escape(String(chat.id))}"]`)
    || nav?.querySelector(`.drawer__date-toggle[aria-expanded="false"][data-group="${recentsDateGroup(recentAt({ kind: 'chat', item: chat }))}"]`)
  row?.focus(options)
}

/* Which row's actions menu is open, where it sits and where focus returns
   when it closes. Back closes it like any sheet, and a row that leaves the
   list (deleted, or filtered away) takes its menu with it. `menuProps`
   spreads onto DrawerItemActionMenu. */
export function useChatRowMenu(chats) {
  const [menu, setMenu] = useState(null)
  const restoreFocusRef = useRef(null)
  const { open: openMenuHistory, close: closeMenu } = useHistoryDismiss(() => setMenu(null))
  const menuChat = menu
    ? chats.find(chat => String(chat.id) === menu.chatId) || null
    : null

  useEffect(() => {
    if (menu && !menuChat) closeMenu()
  }, [menu, menuChat, closeMenu])

  function openMenu(chat, point, trigger, { focusFirstAction = false } = {}) {
    openMenuHistory()
    const nav = trigger?.closest?.('.project-nav')
    restoreFocusRef.current = {
      // A pointer's own pin never scrolls the sidebar to where the row went.
      focus: () => (trigger?.isConnected ? trigger.focus() : focusChatRow(nav, chat, { preventScroll: !focusFirstAction })),
    }
    setMenu({
      chatId: String(chat.id),
      placement: itemMenuPlacement(point, trigger),
      focusFirstAction,
    })
  }

  return {
    menuChat,
    openMenu,
    // For a press that scrolled on past the menu it opened: focus stays put.
    dismissMenu() {
      restoreFocusRef.current = null
      closeMenu()
    },
    menuProps: {
      open: Boolean(menuChat),
      placement: menu?.placement,
      focusFirstAction: menu?.focusFirstAction === true,
      restoreFocusRef,
      onClose: closeMenu,
    },
  }
}

function ChatRow({ chat, active, status, marker, onOpen, onOpenMenu, onDismissMenu }) {
  const { triggerProps, consumeHeldClick } = useItemMenuGestures(
    (point, trigger, options) => onOpenMenu(chat, point, trigger, options),
    onDismissMenu,
  )
  const rowRef = useRef(null)
  const chatRef = useRef(chat)
  chatRef.current = chat
  // A pin can also move the row once its menu is closed and focus is back on it.
  useLayoutEffect(() => {
    const row = rowRef.current
    const nav = row?.closest?.('.project-nav')
    return () => {
      if (!nav || document.activeElement !== row) return
      const preventScroll = !row.matches(':focus-visible')
      queueMicrotask(() => {
        if (document.activeElement === document.body) focusChatRow(nav, chatRef.current, { preventScroll })
      })
    }
  }, [])
  return (
    <ListRow
      ref={rowRef}
      data-chat-id={chat.id}
      className="project-chat-row"
      active={active}
      label={chatLabel(chat)}
      trailing={status && <small className="project-chat-row__status">{status}</small>}
      status={marker}
      onClick={() => {
        if (consumeHeldClick()) return
        onOpen(chat)
      }}
      {...triggerProps}
    />
  )
}

function ChatRename({ chat, onSubmit, onCancel }) {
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

/* A project's chat rows, drawn like the sidebar's: the owner's own chats and
   a member's (GuestChatList) differ only in what each row says. `status`
   gives a row's quiet word at its end; `marker`, when passed, gives each row
   the sidebar's status column (a list without it draws none). The row being
   renamed (`renamingId`) turns into the inline rename field. */
export function ChatRows({
  chats,
  activeChatId = '',
  renamingId = null,
  status,
  marker,
  onOpenChat,
  onOpenMenu,
  onDismissMenu,
  onRename,
  onCancelRename,
}) {
  return (
    <div className="project-chats__list">
      {chats.map(chat => (String(chat.id) === renamingId ? (
        <ChatRename
          key={chat.id}
          chat={chat}
          onSubmit={title => onRename(chat, title)}
          onCancel={onCancelRename}
        />
      ) : (
        <ChatRow
          key={chat.id}
          chat={chat}
          active={String(chat.id) === activeChatId}
          status={status(chat)}
          marker={marker?.(chat)}
          onOpen={onOpenChat}
          onOpenMenu={onOpenMenu}
          onDismissMenu={onDismissMenu}
        />
      )))}
    </div>
  )
}

/* The same rows newest first under the sidebar's Today, Yesterday, This week and
   Earlier headings, when Recents is grouped by date (a Settings choice). */
function DatedChatRows({ chats, ...rows }) {
  const recents = useMemo(() => (
    chats.map(item => ({ kind: 'chat', item })).sort(newestRecentFirst)
  ), [chats])
  const { items, toggle } = useRecentsByDate(recents, rows.activeChatId || null, COLLAPSED_GROUPS_KEY)
  const groups = [{ heading: null, chats: [] }]
  for (const { kind, item } of items) {
    if (kind === 'heading') groups.push({ heading: item, chats: [] })
    else groups.at(-1).chats.push(item)
  }
  return groups.map(({ heading, chats: listed }) => (heading || listed.length > 0) && (
    <Fragment key={heading?.id || 'all'}>
      {heading && <RecentsDateHeading group={heading.id} label={heading.label} collapsed={heading.collapsed} onToggle={() => toggle(heading)} />}
      {listed.length > 0 && <ChatRows {...rows} chats={listed} />}
    </Fragment>
  ))
}

export default function ProjectChatList({
  chats,
  // Under date headings, as the sidebar's Recents.
  byDate = false,
  pinnedChatIds,
  chatActions,
  ownerInputChatIds = EMPTY_SET,
  // The chat whose tab is in front, highlighted like the sidebar's current chat.
  activeChatId = '',
  onOpenChat,
  // (chat, shared) => shares the chat with the project's members, or stops:
  // the menu offers it in Archive's place, but an archived chat can always
  // be taken back out.
  onShare,
  onError,
}) {
  const [renamingId, setRenamingId] = useState(null)
  const { menuChat, openMenu, dismissMenu, menuProps } = useChatRowMenu(chats)

  const menuChatId = menuChat?.id
  const pinned = menuChat ? pinnedChatIds.has(String(menuChatId)) : false
  const archived = !!menuChat?.archived_at
  const label = chatLabel(menuChat)
  const Rows = byDate ? DatedChatRows : ChatRows

  return (
    <>
      <Rows
        chats={chats}
        activeChatId={activeChatId}
        renamingId={renamingId}
        // A running chat shows the sidebar's streaming dot; Archived, Empty
        // and Shared stay a quiet word at the row's end.
        status={chat => (chat.running ? null : projectChatStatus(chat) || (chat.shared ? 'Shared' : null))}
        marker={chat => (
          <DrawerStatusMarker
            streaming={!!chat.running}
            ownerRequired={(ownerInputChatIds || EMPTY_SET).has(String(chat.id))}
          />
        )}
        onOpenChat={onOpenChat}
        onOpenMenu={(chat, ...press) => { if (!chat.creating) openMenu(chat, ...press) }}
        onDismissMenu={dismissMenu}
        onRename={(chat, title) => {
          setRenamingId(null)
          void chatActions.onRename(chat.id, title)
        }}
        onCancelRename={() => setRenamingId(null)}
      />
      <DrawerItemActionMenu
        {...menuProps}
        itemKind="chat"
        itemName={label}
        pinned={pinned}
        archived={archived}
        onPin={() => void chatActions.onPin(menuChatId, !pinned)}
        onArchive={onShare && !archived ? undefined : () => void chatActions.onSetArchived(menuChatId, !archived)}
        shareAction={onShare && menuChat ? {
          label: menuChat.shared ? 'Stop sharing' : 'Share with project',
          onClick: () => void onShare(menuChat, !menuChat.shared),
        } : undefined}
        onCopy={() => copyChatName(label, onError)}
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
