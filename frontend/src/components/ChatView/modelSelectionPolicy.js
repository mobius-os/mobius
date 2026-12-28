/* Owns the model choice the interactive composer presents and sends. */

// Missing identity in an old cached app choice is not a new selection.
export function expectedInstallation(provider, installation) {
  return provider?.startsWith('app-') ? { expected_model_installation: installation ?? null } : {}
}

export function resolvedChatSettings(chatInfo) {
  const explicit = chatInfo?.agent_settings_json
  const effective = chatInfo?.effective
  return {
    ...(explicit && typeof explicit === 'object' ? explicit : {}),
    ...(effective && typeof effective === 'object' ? effective : {}),
    // The explicit per-chat choice is durable truth. A retained browser cache
    // can briefly lack the derived `effective` projection after an upgrade;
    // never make that look like the owner lost their saved model.
    model: effective?.model ?? explicit?.model ?? null,
  }
}

export function selectedChatModel(chatInfo) {
  return resolvedChatSettings(chatInfo).model
}

/**
 * What a New Chat will start with, in chatInfo's shape, before its row exists:
 * the pick made in it so far, else the owner's current agent, which the server
 * gives every new chat. Null while neither is known.
 */
export function newChatInfo(selectedAgent, choice) {
  const provider = (choice ?? selectedAgent)?.provider
  if (!provider) return null
  return {
    provider,
    effective: {
      ...selectedAgent,
      ...(choice && { model_installation: choice.expected_model_installation }),
      ...choice?.agent_settings_json,
    },
  }
}

export function needsModelSelection({ showPicker, chatInfo }) {
  if (!showPicker) return false
  // A cold activation has not loaded the chat's runtime settings yet. Let the
  // send reach the authoritative backend: an already-selected chat proceeds,
  // while a genuinely unselected chat returns MODEL_SELECTION_REQUIRED and
  // opens the same picker through the normal failure path. Treating unknown as
  // missing made a fast first send impossible even when the persisted chat had
  // an explicit model.
  if (chatInfo == null) return false
  return !selectedChatModel(chatInfo)
}
