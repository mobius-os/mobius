// What Settings › Devices and Shared Möbius say about their lists, kept apart
// from the components so it can be tested without rendering. The lists come
// from the Connect routes (backend/app/routes/connect.py, connect_offers.py,
// browser_access.py); a "device" is one of the owner's paired machines.

// Lines and characters of live output kept under each running command.
export const TAIL_LINES = 12
export const TAIL_CHARS = 4000

export function platformLabel(platform) {
  if (!platform) return ''
  if (/^(darwin|macos|mac os)/i.test(platform)) return 'macOS'
  if (/^windows/i.test(platform)) return 'Windows'
  if (/^linux/i.test(platform)) return 'Linux'
  return platform
}

export function relativeAge(timestamp, now = Date.now() / 1000) {
  if (!timestamp) return ''
  const seconds = Math.max(0, Math.floor(now - timestamp))
  if (seconds < 60) return 'just now'
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`
  return `${Math.floor(seconds / 86400)}d ago`
}

const ENDINGS = {
  canceled: 'Stopped', timed_out: 'Ran out of time', lost: 'Connection lost', expired: 'Never started',
}

/** How a finished command went and when, in plain words. */
export function finishedLine({ outcome, exit_code: exit, finished_at: at }, now = Date.now() / 1000) {
  const ending = ENDINGS[outcome] || (exit ? `Failed (exit ${exit})` : 'Succeeded')
  return [ending, relativeAge(at, now)].filter(Boolean).join(' · ')
}

export function formatLimit(seconds) {
  if (seconds % 3600 === 0) return `${seconds / 3600}h`
  if (seconds >= 600 && seconds % 60 === 0) return `${seconds / 60}m`
  return `${seconds}s`
}

/** A device's second line: what it is doing, or when it was last seen. */
export function deviceLine(host, now) {
  const running = host.active_commands?.length || 0
  const state = !host.paired ? 'Waiting to pair'
    : running ? `Running ${running === 1 ? '1 command' : `${running} commands`}`
      : host.busy ? 'Working'
        : host.online ? 'Online'
          : host.last_seen ? `Offline · last seen ${relativeAge(host.last_seen, now)}` : 'Offline'
  return [platformLabel(host.platform), state].filter(Boolean).join(' · ')
}

/** Whether a pairing command shown earlier has stopped working since. */
export function pairingExpired(pairing, now = Date.now() / 1000) {
  return Boolean(pairing?.expires_at) && pairing.expires_at <= now
}

/** The host of a Möbius address from the directory, or the text as it came. */
export function addressHost(origin) {
  try { return new URL(origin).host } catch { return String(origin || '') }
}

/** The Devices row on the Settings overview. */
export function devicesSummary(hosts) {
  if (!hosts.length) return 'Let agents work on your other devices'
  const online = hosts.filter(host => host.online).length
  const count = hosts.length === 1 ? '1 device' : `${hosts.length} devices`
  return `${count} · ${online} online`
}

/** Offers someone sent this Möbius that are still waiting for an answer. */
export function offersNeedingYou(offers) {
  return (offers?.received || []).filter(offer => offer.status === 'pending').length
}

/** Invitations to someone else's Möbius that this owner has not seen yet. */
export function unreadInvitations(instances) {
  return (instances || []).filter(instance => instance.status === 'invited' && instance.unread === true).length
}

/** The Shared Möbius row inside Devices: who can use this one, and what is shared with you. */
export function sharedSummary(grants, instances) {
  const people = (grants || []).filter(grant => grant.status !== 'revoked').length
  const shared = (instances || []).length
  const parts = [
    people ? `${people} ${people === 1 ? 'person has' : 'people have'} access` : null,
    shared ? `${shared} shared with you` : null,
  ].filter(Boolean)
  return parts.length ? parts.join(' · ') : 'Let people you trust use this Möbius'
}

// Updating a runner can restart the service that would report the installer's
// exit status. Confirm that update from a fresh, current runner connection;
// never reinterpret a lost ordinary command as successful.
export function runnerUpdateFeedback(host, result, stale = false) {
  if (!result || result.hostId !== host?.id) return null
  const feedback = (tone, message, retry = false) => ({ tone, message, retry })
  if (result.code === 'host_busy') {
    return feedback('waiting', 'Another command is using this device. When it finishes, try again; nothing was changed.', true)
  }
  if (result.code === 'command_expired' || result.outcome === 'expired') {
    return feedback('waiting', 'The device didn’t start the update before it expired. Nothing ran; try again.', true)
  }
  if (result.errorMessage) return feedback('error', result.errorMessage)
  if (result.outcome === 'timed_out') return feedback('error', 'The update timed out. Check the device before trying again.')
  if (result.outcome === 'canceled') return feedback('error', 'The update was canceled.')
  const currentRunner = !stale && host.paired === true && host.online === true && host.runner_update_available === false
  if (result.outcome === 'lost') {
    return currentRunner
      ? feedback('success', 'Runner updated and reconnected. The installer’s final report wasn’t received.')
      : feedback('waiting', 'The update’s result wasn’t reported, and this device doesn’t show an up-to-date runner yet. Check the device before trying again.')
  }
  if (result.exitCode !== 0) return feedback('error', `Update command failed (exit ${result.exitCode}). Try again.`)
  if (currentRunner && (result.outcome === 'completed' || !result.outcome)) return feedback('success', 'Runner updated and reconnected.')
  return feedback('waiting', 'The installer finished; waiting for the updated runner to reconnect.')
}

export function commandPath(host, command, suffix) {
  return `/connect/hosts/${host.id}/commands/${command.id}/${suffix}`
}

export function outputPath(host, command, after) {
  return `${commandPath(host, command, 'output')}?after=${after}`
}

// Keep only the current server-bounded page. A cursor advances by sequence
// number, not by chunk count (gaps can exist in older output).
export function outputPage(view, after) {
  if (!Array.isArray(view?.chunks) || !Number.isSafeInteger(view.next)
      || view.next < after || typeof view.has_more !== 'boolean') {
    throw new Error('Möbius returned an invalid output page.')
  }
  if (view.has_more && view.next <= after) throw new Error('The output page did not advance. Try again later.')
  return {
    text: view.chunks.map(chunk => chunk.text || '').join(''),
    next: view.next,
    hasMore: view.has_more,
    complete: view.output_complete === true,
    preview: [view.result?.stdout, view.result?.stderr].filter(Boolean).join('\n'),
  }
}

/** Fold newly delivered chunks into the last few lines of a command's output. */
export function appendTail(tail, chunks, maxLines = TAIL_LINES, maxChars = TAIL_CHARS) {
  const text = (tail || '') + (chunks || []).map(chunk => chunk.text).join('')
  const lines = text.split('\n')
  const trailingNewline = lines.length > 1 && lines[lines.length - 1] === ''
  const kept = lines.slice(trailingNewline ? -(maxLines + 1) : -maxLines).join('\n')
  return kept.length > maxChars ? kept.slice(-maxChars) : kept
}

/** What removing a device does, by its state: the button and its confirmation. */
export function removalOf(host) {
  const name = host?.name || 'this device'
  if (!host?.paired) {
    return { action: 'Remove', title: `Remove ${name}?`, message: 'Its pairing command stops working.', confirm: 'Remove' }
  }
  if (!host.online) {
    return {
      action: 'Remove', title: `Remove ${name}?`, confirm: 'Remove',
      message: 'It’s offline, so the runner stays installed there. Run the uninstall command on it to remove the runner too.',
    }
  }
  return {
    action: 'Disconnect', title: `Disconnect ${name}?`, confirm: 'Disconnect',
    message: 'Agents can no longer run commands on it, and its saved output is deleted. The runner uninstalls itself if this was its last connection.',
  }
}

// Where accepted access is ended. Notices name the control and its section
// rather than "below": the list may not be loaded when they show.
export const REVOKE_THERE = 'with Revoke under “Who has access to your Möbius”'

// What the platform says happened to a delivered offer, by its saved state.
const SENT_OUTCOME = {
  pending: who => `Offer sent to ${who}. They get access once they accept it in their Settings.`,
  redeeming: who => `${who} is accepting the offer now. Their access shows here once it connects.`,
  connected: who => `${who} already accepted the offer. To end their access, use Revoke under “Who has access to your Möbius”.`,
  withdrawn: who => `The offer reached ${who} but was withdrawn meanwhile. If they accepted it first, withdrawing doesn’t remove their access; end it ${REVOKE_THERE}.`,
}

/** The notice for a sent offer's answer, or null when its outcome is unknown. */
export function sentOfferNotice(sent, who, accepted) {
  const outcome = sent && SENT_OUTCOME[sent.status]
  if (!outcome) return null
  const to = sent.handle ? `@${sent.handle}` : who
  return accepted
    ? `Their Möbius didn’t confirm the offer to ${to} yet. It may still arrive. Until they accept, you can withdraw it; after that, end their access ${REVOKE_THERE}.`
    : outcome(to)
}

export const HANDLE_PATTERN = /^@?[a-z0-9_]{3,30}$/i

/**
 * Whether a grant may go out from `via` ('handle' or 'command'). Each submit
 * button and its handler use this one rule, so a grant is sent only as the
 * form shows it: from the mode on screen, with every list it reads loaded,
 * nothing else in flight, and full access only while it is offered. A full-
 * access choice the platform stops offering blocks the grant rather than being
 * sent hidden or dropped; the owner unticks it to go without.
 */
export function grantReady({
  via, byHandle, connectionsShown, stale, offersPaused, pending = [], handle = '', label = '', command = '', agent, agentSupported,
}) {
  if (via !== (byHandle ? 'handle' : 'command')) return false
  if (!connectionsShown || stale) return false
  if (pending.includes('send-offer') || pending.includes('grant-access')) return false
  if (agent && !agentSupported) return false
  if (via === 'handle') return !offersPaused && HANDLE_PATTERN.test(handle.trim())
  return Boolean(label.trim() && command.trim())
}

/** A connection this Möbius made to another one, by its saved status. */
export function connectionLine(connection) {
  if (connection.online) return connection.target
  const state = {
    connecting: 'Connecting…', active: 'Connecting…', error: 'Stopped unexpectedly',
    ended: 'Connection closed', revoking: 'Revoking…', revoked: 'Revoked',
  }[connection.status] || 'Needs attention'
  return `${connection.target} · ${state}`
}

export function connectionStopped(connection) {
  return !connection.online && (connection.status === 'ended' || connection.status === 'error')
}

/** Only a live account grant proves who the person is. */
export function offersFullAccess(grant) {
  return grant.kind === 'account' && typeof grant.full_access === 'boolean' && grant.status === 'active'
}

export function grantLine(grant) {
  if (grant.kind === 'account') {
    return {
      active: 'mobius.you account · access until revoked',
      pending: 'mobius.you account · registration pending',
      inactive: 'mobius.you account · needs a new invitation',
      revoked: 'mobius.you account · revoked',
    }[grant.status] || 'mobius.you account'
  }
  // One-time link invitations are retired: existing ones show and revoke only.
  return { active: 'One-time link · active', invited: 'One-time link · never accepted' }[grant.status] || 'One-time link · revoked'
}

/** Grants the list shows: current ones, and revoked ones still finishing. */
export function shownGrants(grants) {
  return grants.filter(grant => grant.status !== 'revoked' || grant.stop_pending || grant.directory_cleanup_pending)
}
