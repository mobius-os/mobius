/**
 * The owner's one credit balance, from the two services that each know a part.
 *
 * The credits service keeps what was bought (`summary`, the wallet read by
 * useWallet); the model gateway keeps credit that pays for models only, such
 * as the free trial, and also relays what was bought (`credits`, on the
 * account's model access). Every screen shows this one figure. The gateway's
 * own reading comes first: it holds all three parts at one moment, where a
 * wallet read earlier may still count credits that owed usage has just taken.
 */
import { creditsText } from './creditsMoney.js'
import { creditsSection, showsCreditsRow } from './creditsWallet.js'

/**
 * Whether the wallet is kept by another operator's credits service, whose
 * credits cannot pay for Möbius models: `payouts_url` is present only when
 * the paired service is Möbius's own.
 */
function keptElsewhere(summary) {
  return summary?.mode === 'customer' && !summary.payouts_url
}

/** Whether credits added on the Credits page would pay for Möbius models. */
export function addsModelCredits(summary) {
  return showsCreditsRow(summary) && !keptElsewhere(summary)
}

/**
 * The gateway's `credits`, read at `readAt`, with what the wallet says was
 * bought once that was read later: right after a purchase the gateway's
 * reading still lacks it.
 */
export function currentCredits(credits, readAt, summary) {
  const bought = summary?.mode === 'customer' && !keptElsewhere(summary)
    ? summary.balance?.available_micro ?? null : null
  if (!credits || bought === null || !(summary.read_at > readAt)) return credits
  return { ...credits, bought_micro: bought }
}

/**
 * The gateway's `credits` from the account's model access query: `loading`
 * until its first answer, `unreadable` when that failed or the account service
 * is unavailable, and null only for a gateway that does not count in credits.
 */
export function gatewayCredits({ data, isError, dataUpdatedAt }, summary) {
  if (data ? data.agent_access === 'unavailable' : isError) return { unreadable: true }
  return data ? currentCredits(data.credits, dataUpdatedAt, summary) : { loading: true }
}

/**
 * `{ micro, freeMicro, freeUntil, unusableMicro, freeLoading, freeUnread }`,
 * or null while no part can be read. `micro` is only what was bought while the
 * gateway's part is loading or unread. It leaves out `unusableMicro`: bought
 * credits that cannot be spent now, such as while a payment is disputed.
 * Nothing is added to a wallet kept elsewhere.
 */
export function creditBalance(summary, credits = null) {
  const wallet = summary?.mode === 'customer' ? summary : null
  const models = keptElsewhere(summary) ? null : credits
  const bought = models?.bought_micro ?? wallet?.balance?.available_micro ?? null
  if (bought === null) return null
  const freeMicro = models?.model_only_micro || 0
  const unusableMicro = models?.bought_unusable ? bought : 0
  return {
    micro: Math.max(0, bought - unusableMicro + freeMicro - (models?.owed_micro || 0)),
    unusableMicro,
    freeLoading: Boolean(models?.loading),
    freeUnread: Boolean(models?.unreadable),
    freeMicro,
    freeUntil: freeMicro > 0 ? models.model_only_expires_at : null,
  }
}

/** "5,000 credits you bought can’t be spent right now.", or ''. */
export function unusableCreditsNote(balance) {
  return balance?.unusableMicro > 0 ? `${creditsText(balance.unusableMicro)} you bought can’t be spent right now.` : ''
}

/** "Includes 2,400 free credits for Möbius models, until 12 January.", that they could not be read, or ''. */
export function freeCreditsNote(balance, locale = undefined) {
  if (balance?.freeUnread) return 'Any free credits for Möbius models could not be read just now.'
  if (!(balance?.freeMicro > 0)) return ''
  const until = new Date(balance.freeUntil || '')
  const date = Number.isNaN(until.getTime())
    ? '' : `, until ${until.toLocaleDateString(locale, { day: 'numeric', month: 'long' })}`
  return `Includes ${creditsText(balance.freeMicro).replace(/ credit/, ' free credit')} for Möbius models${date}.`
}

/**
 * What the account page's Credits row shows at a glance: the balance, a debt,
 * or that credits are not connected yet. Null when there is nothing
 * trustworthy to show (a part is still loading or could not be read): the
 * Credits page then says which.
 */
export function balanceGlance(summary, credits = null) {
  const owed = summary?.mode === 'customer' ? summary.balance?.owed_micro : 0
  if (owed > 0) return { kind: 'owed', micro: owed }
  const balance = summary ? creditBalance(summary, credits) : null
  if (creditsSection(summary) === 'connect' && !(balance?.micro > 0)) return { kind: 'unconnected' }
  if (!balance || balance.freeLoading || balance.freeUnread) return null
  return { kind: 'balance', micro: balance.micro }
}

/** A model's US-dollar price per million tokens, in the micro units credits are counted in. */
export function rateMicro(usdPerMillion, usdPerCredit) {
  return (usdPerMillion / usdPerCredit) * 1_000_000
}
