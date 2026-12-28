// The shown owner block is one server versioned fact, never four independently
// replaceable cache fields. An equal version may only repeat identical data.
export function ownerEnvelope(data) {
  if (!data || !Number.isSafeInteger(data.owner_requests_version ?? data.requests_version)) return null
  const requests = data.owner_requests ?? data.requests
  if (!Array.isArray(requests)) return null
  const blockRunId = Object.hasOwn(data, 'owner_block_run_id')
    ? data.owner_block_run_id : data.block_run_id ?? null
  const hidden = Boolean(data.owner_requests_hidden ?? data.hidden ?? data.pending_question_id)
  return { requests, hidden, block_run_id: blockRunId,
    version: data.owner_requests_version ?? data.requests_version }
}

export function chooseOwnerEnvelope(current, incoming) {
  if (!incoming) return current
  if (!current) return incoming
  if (incoming.version > current.version) return incoming
  if (incoming.version < current.version) return current
  // Equal-version data is a replay only; disagreement is not a newer fact.
  return current
}

/** The envelope a view applies on receiving `incoming` while it holds
 * `current`: `incoming` when it is newer or a replay of the same data, null
 * when it is older or disagrees at the same version. Every server path is
 * versioned, so a request missing from an applied envelope is closed. */
export function acceptedOwnerEnvelope(current, incoming) {
  if (!incoming) return null
  if (!current || chooseOwnerEnvelope(current, incoming) === incoming) return incoming
  return JSON.stringify(incoming) === JSON.stringify(current) ? incoming : null
}

export function cacheOwnerEnvelope(base, envelope) {
  if (!envelope) return base
  return { ...base, owner_requests: envelope.requests,
    owner_requests_hidden: envelope.hidden,
    owner_block_run_id: envelope.block_run_id,
    owner_requests_version: envelope.version }
}

/** `incoming` cached over `existing`, keeping whichever owner projection is
 * newer. The open card's id (`pending_question_id`) goes with it: every change
 * of the id is a new version, and an open card is what hides the requests. The
 * pushed projection names no card, so the id may follow at the same version;
 * only an older one leaves the held id in place. A projection that hides
 * nothing has no open card. */
export function retainNewerOwnerEnvelope(existing, incoming) {
  const previous = ownerEnvelope(existing)
  const next = ownerEnvelope(incoming)
  const chosen = chooseOwnerEnvelope(previous, next)
  const result = cacheOwnerEnvelope(incoming, chosen)
  if (previous && next && next.version < previous.version
      && Object.hasOwn(existing, 'pending_question_id')) {
    result.pending_question_id = existing.pending_question_id
  }
  if (chosen && !chosen.hidden && result.pending_question_id) result.pending_question_id = null
  return result
}
