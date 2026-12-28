/* Chat commands (slashCommands.mobiusChatCommand) run here and are never
 * sent. Nothing typed is lost to a failure: /compact leaves the chat box once
 * the server starts compacting and /new once the new chat exists, and /btw
 * moves its question into the side-question card, which offers Try again. */
import { useRef } from 'react'
import { chatCommandRejection, mobiusChatCommand } from '../slashCommands.js'
import { composerDraftRevision } from '../composerDraft.js'
import { resolvedChatSettings } from '../modelSelectionPolicy.js'

/**
 * `dispatchMobiusChatCommand(composed)` runs a typed chat command and returns
 * true, or returns false for anything that should be sent. It is rebuilt each
 * render, so it always reads this render's chat and draft.
 */
export default function useChatCommands({
  chatId, chatInfo, projectId = null, provisionalNewChat, onNewChatCommand, runCompactCommand, sideQuestions,
  setSendFailure, setComposerInput, inputValueRef, openContextPanel,
}) {
  // `/new` keeps this chat untouched: Shell opens a new one in its project,
  // on its provider and model, and sends any text after the command there.
  // The command stays in the box until the chat exists, so a second Enter
  // meanwhile must not start a second chat.
  const newChatCommandInFlightRef = useRef(false)

  function dispatchMobiusChatCommand(composed) {
    const command = mobiusChatCommand(composed)
    if (!command) return false
    const rejection = chatCommandRejection(command, chatInfo?.provider)
    if (rejection) {
      // The command is consumed but nothing runs; the typed text stays.
      setSendFailure(rejection)
    } else if (command.action === 'compact') {
      void runCompactCommand(command.argument, composed)
    } else if (command.action === 'new') {
      void startNewChatFromCommand(command.argument, composed)
    } else if (command.action === 'context') {
      setComposerInput('')
      openContextPanel()
    } else if (command.action === 'btw') {
      askSideQuestionFromCommand(command.argument)
    }
    return true
  }

  async function startNewChatFromCommand(firstMessage, submittedInput) {
    if (!onNewChatCommand) {
      setSendFailure('Open this chat in Möbius to start a new chat from it.')
      return
    }
    if (newChatCommandInFlightRef.current) return
    newChatCommandInFlightRef.current = true
    setSendFailure(null)
    const sourceChatId = chatId
    const revision = composerDraftRevision(sourceChatId)
    const settings = resolvedChatSettings(chatInfo)
    const started = await onNewChatCommand({
      // A chat still being created has no chatInfo to name its project.
      projectId: chatInfo?.project?.id ?? projectId,
      settings: chatInfo?.provider && settings.model
        ? {
          provider: chatInfo.provider,
          installation: settings.model_installation,
          agentSettings: {
            model: settings.model,
            ...(settings.effort ? { effort: settings.effort } : {}),
            ...(settings.effort_by_provider
              ? { effort_by_provider: settings.effort_by_provider }
              : {}),
          },
        }
        : null,
      firstMessage,
    }).finally(() => { newChatCommandInFlightRef.current = false })
    // Typing since the submit is newer than the command and stays.
    if (started && composerDraftRevision(sourceChatId) === revision
        && inputValueRef.current.trim() === submittedInput) {
      setComposerInput('')
    }
  }

  function askSideQuestionFromCommand(question) {
    if (!question) {
      setSendFailure('Type a question after /btw.')
      return
    }
    if (provisionalNewChat) {
      setSendFailure('This chat has nothing to answer from yet. Ask again after its first reply.')
      return
    }
    if (sideQuestions.sideQuestion?.status === 'asking') {
      setSendFailure('A side question is already being answered. Close it to ask another.')
      return
    }
    // Replacing the card mid-add would race the committed row's confirmation.
    if (sideQuestions.sideQuestion?.status === 'adding') {
      setSendFailure('The previous answer is still being added to the chat. One moment.')
      return
    }
    setSendFailure(null)
    setComposerInput('')
    void sideQuestions.ask(question)
  }

  return { dispatchMobiusChatCommand }
}
