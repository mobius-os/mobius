import { useCallback } from 'react'
import { requestChatQuestionReveal } from '../../lib/chatQuestionReveal.js'
import { isShellLinkId } from '../../lib/notificationTarget.js'
import { requestedSettingsSection } from '../../lib/settingsSections.js'
import { shellLinkTarget } from '../ChatView/internalLink.js'
import { supportsDesktopPaneComposerFocus } from './paneChatFocus.js'

export function findAppForOpenTarget(list, target) {
  if (target == null) return null
  return (list || []).find(app =>
    String(app.id) === String(target) || app.slug === target) || null
}

export default function useAppIntentNavigation({
  appsRef,
  refreshApps,
  notifyShell,
  setAppIntents,
  navToRef,
  requestComposer,
  openSettingsSection,
  openProjectTarget,
  openSharedChatsRef,
  openFileTarget,
}) {
  const openAppWithIntent = useCallback(async (
    target,
    rawIntent,
    shouldContinue = () => true,
    { paneId } = {},
  ) => {
    let app = findAppForOpenTarget(appsRef.current, target)
    if (!app) {
      const updatedApps = await refreshApps()
      app = findAppForOpenTarget(updatedApps, target)
    }
    if (!shouldContinue()) return
    if (!app) {
      notifyShell('App is not installed yet.', {
        variant: 'info',
      })
      return
    }
    const intent = typeof rawIntent === 'string' ? rawIntent.trim() : ''
    if (intent) {
      setAppIntents((prev) => ({
        ...prev,
        [String(app.id)]: { intent, nonce: Date.now() },
      }))
    }
    navToRef.current('canvas', {
      appId: app.id,
      ...(typeof paneId === 'string' && paneId ? { paneId } : {}),
    })
  }, [refreshApps, notifyShell])

  const openShellTarget = useCallback((target) => {
    openProjectTarget(target?.view === 'project' ? target.projectId : null)
    if (target?.view === 'settings') {
      openSettingsSection(target.section)
    } else if (target?.view === 'canvas') {
      void openAppWithIntent(target.app, target.intent)
    } else if (target?.view === 'shared-chats' || target?.drawer === 'shared') {
      openSharedChatsRef.current()
    } else if (target?.view === 'chat') {
      if (target.focusQuestion === true) requestChatQuestionReveal(target.chatId, target.questionId)
      navToRef.current('chat', { chatId: target.chatId })
      if (target.focusComposer === true && supportsDesktopPaneComposerFocus()) {
        requestComposer(target.chatId, { focus: true })
      }
    } else if (target?.view === 'projects') {
      navToRef.current('projects')
    } else if (target?.view === 'artifact') {
      navToRef.current('artifact', { projectId: target.projectId, artifactId: target.artifactId })
    } else if (target?.view === 'file') {
      openFileTarget(target)
    }
  }, [openAppWithIntent, openFileTarget, openProjectTarget, openSettingsSection, requestComposer])

  const handleChatInternalNav = useCallback((url, composer) => {
    const app = url.searchParams.get('app')
    const chat = url.searchParams.get('chat')
    const intent = url.searchParams.get('intent')
    if (app) {
      void openAppWithIntent(app, intent)
    } else if (chat) {
      // Chat content is untrusted: never navigate a non-id chat.
      if (!isShellLinkId(chat)) return
      if (url.searchParams.get('focus') === 'question') {
        requestChatQuestionReveal(chat, url.searchParams.get('question'))
      }
      navToRef.current('chat', { chatId: chat })
      if (typeof composer?.draft === 'string') requestComposer(chat, { draft: composer.draft })
    } else if (url.searchParams.has('settings')) {
      openSettingsSection(requestedSettingsSection(url.searchParams.get('settings')))
    } else {
      const target = shellLinkTarget(url)
      if (target) openShellTarget(target)
    }
  }, [openAppWithIntent, openSettingsSection, openShellTarget, requestComposer])

  return { openAppWithIntent, openShellTarget, handleChatInternalNav }
}
