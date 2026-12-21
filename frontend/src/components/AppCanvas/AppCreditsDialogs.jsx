/**
 * The sheet a credits charge raises over the running app (AppCanvas): the
 * charge waits here for the owner's Pay. It reuses the permission panel's
 * sheet styles.
 *
 * The app's service chooses when it appears, so Pay arms only once the sheet
 * has been quiet for a short pause (any press or key on it restarts the wait)
 * and counts only a press that started after that (`useArmedPress`, rules in
 * lib/creditsPayment.js): taps meant for the app never pay by landing on a
 * sheet that slid in under them. Give the sheet a `key` per payment so the
 * next one arms afresh.
 */

import { useEffect, useId, useRef, useState } from 'react'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { appQueries } from '../../hooks/queries.js'
import {
  armPay, armingWait, paymentAmount, pressCounts, restartArming, startArming,
} from '../../lib/creditsPayment.js'
import AppIcon from '../AppIcon.jsx'
import Button from '../ui/Button.jsx'

function now() {
  return typeof performance !== 'undefined' ? performance.now() : Date.now()
}

// Pay's handlers, whether it has armed yet, and `onActivity` for every press
// or key anywhere on the sheet, which restarts the wait while Pay is off.
function useArmedPress(onPress) {
  const [arming, setArming] = useState(() => startArming(now()))
  const pressStartedAt = useRef(null)
  useEffect(() => {
    if (arming.armedAt != null) return undefined
    let timer
    const wait = () => {
      timer = setTimeout(() => {
        const at = now()
        // A timer may fire a little early: wait out the rest.
        if (armingWait(arming, at) > 0) wait()
        else setArming(current => armPay(current, at))
      }, armingWait(arming, now()))
    }
    wait()
    return () => clearTimeout(timer)
  }, [arming])
  const { armedAt } = arming
  return {
    armed: armedAt != null,
    onActivity: () => setArming(current => restartArming(current, now())),
    onPointerDown: () => { pressStartedAt.current = now() },
    onClick: event => {
      // A click without a pointer (detail 0) came from the keyboard.
      const keyboard = event.detail === 0
      if (pressCounts({ armedAt, pressStartedAt: pressStartedAt.current, keyboard })) onPress()
    },
  }
}

// The sheet's header: the app's icon, a label and the question.
function CreditsSheetHead({ appId, name, eyebrow, titleId, title }) {
  const { data: apps } = appQueries.list.useQuery()
  const app = (apps || []).find(item => String(item.id) === String(appId))
  return (
    <header className="app-consent__head">
      <AppIcon className="app-consent__icon" item={app || { slug: appId }} label={name} size={null} />
      <div>
        <p className="app-consent__eyebrow">{eyebrow}</p>
        <h2 className="app-consent__title" id={titleId}>{title}</h2>
      </div>
    </header>
  )
}

// A vanished question may have been superseded by a settled purchase.
// Even an older server's suggestion to try again isn't evidence of failure.
function closedPaymentNotice(payment, refusal) {
  if (!refusal) return null
  if (payment.retrying) return {
    title: 'This retry is no longer waiting',
    message: 'Check your wallet for the earlier payment.',
  }
  if (refusal.failed) return {
    title: 'This request is no longer open',
    message: 'Check your wallet for the payment status.',
  }
  return refusal
}

// The date an earlier payment was made, as the wallet reported it.
function paidOn(value) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })
}

// A payment made before this version could tie a payment to its app. Only the
// owner can say whether it was this app's: "Use this payment" settles the call
// with it and charges nothing; "Not this app's" lets the app ask a normal Pay.
// Escape answers neither, since a reflexive close must never disown a payment.
function EarlierPaymentDialog({ appId, name, payment, busy, error, onCancel, onPay }) {
  const dialogRef = useRef(null)
  const cancelRef = useRef(null)
  const titleId = useId()
  const use = useArmedPress(onPay)
  useDialogFocus({ containerRef: dialogRef, initialFocusRef: cancelRef })
  const earlier = payment.earlier_payment
  return (
    <div className="canvas-credits" role="dialog" aria-modal="true"
      aria-labelledby={titleId} ref={dialogRef} tabIndex={-1}
      onPointerDownCapture={use.onActivity} onKeyDownCapture={use.onActivity}>
      <section className="app-consent canvas-credits__sheet">
        <CreditsSheetHead appId={appId} name={name} titleId={titleId}
          eyebrow="Credits payment" title="Earlier payment found" />
        <div className="canvas-credits__amount">
          <span className="canvas-credits__figure">{paymentAmount(payment)}</span>
          <span className="canvas-credits__unit">already paid</span>
        </div>
        <ul className="app-consent__list">
          <li className="app-consent__row">
            <div>
              <strong>{payment.description || payment.action}</strong>
              <span>Credits wallet @{payment.seller} · paid {paidOn(earlier.paid_at)}</span>
            </div>
          </li>
          <li className="app-consent__row">
            <div>
              <strong>Payment reference</strong>
              <span>{earlier.charge_id}</span>
            </div>
          </li>
        </ul>
        <p className="app-consent__meta">
          {`This payment was made before Möbius recorded which app paid. If it was for ${name}, use it and nothing more is charged.`}
        </p>
        {error && <p className="app-consent__error" role="alert">{error}</p>}
        <div className="app-consent__actions">
          <Button variant="outline" size="lg" className="app-consent__btn" ref={cancelRef}
            onClick={onCancel} disabled={busy}>Not this app's</Button>
          <Button size="lg" className="app-consent__btn"
            onPointerDown={use.onPointerDown} onClick={use.onClick}
            disabled={busy} aria-disabled={use.armed ? undefined : true}>
            {busy ? 'Saving…' : 'Use this payment'}
          </Button>
        </div>
      </section>
    </div>
  )
}

// Every credits charge an app makes waits here for the owner's Pay.
export function AppCreditsPaymentDialog(props) {
  const { appName, payment, refusal = null } = props
  if (payment.earlier_payment && !refusal) {
    return <EarlierPaymentDialog {...props} name={appName || payment.app_name || 'This app'} />
  }
  return <PaymentDialog {...props} />
}

function PaymentDialog({
  appId, appName, payment, busy, error, refusal = null, onCancel, onPay, onClose,
}) {
  const dialogRef = useRef(null)
  const cancelRef = useRef(null)
  const titleId = useId()
  const pay = useArmedPress(onPay)
  useDialogFocus({
    containerRef: dialogRef, initialFocusRef: cancelRef, onClose: refusal ? onClose : onCancel,
  })
  const name = appName || payment.app_name || 'This app'
  const figure = paymentAmount(payment)
  const notice = closedPaymentNotice(payment, refusal)
  return (
    <div className="canvas-credits" role="dialog" aria-modal="true"
      aria-labelledby={titleId} ref={dialogRef} tabIndex={-1}
      onPointerDownCapture={pay.onActivity} onKeyDownCapture={pay.onActivity}>
      <section className="app-consent canvas-credits__sheet">
        <CreditsSheetHead appId={appId} name={name} titleId={titleId}
          eyebrow="Credits payment"
          title={notice?.title || 'Confirm your purchase'} />
        <div className="canvas-credits__amount">
          <span className="canvas-credits__figure">{figure}</span>
          <span className="canvas-credits__unit">in credits</span>
        </div>
        <ul className="app-consent__list">
          <li className="app-consent__row">
            <div>
              <strong>{payment.description || payment.action}</strong>
              {/* A listing-bound payment names the seller's credits wallet,
                  which is not their mobius.you directory handle. */}
              <span>{payment.listing_id ? 'Credits wallet' : 'By'} @{payment.seller} · in {name}</span>
            </div>
          </li>
          {!notice && (
            <li className="app-consent__row">
              <div>
                <strong>Möbius credits</strong>
                <span>Taken from your Möbius credits balance.</span>
              </div>
            </li>
          )}
        </ul>
        {notice ? (
          <>
            <p className="app-consent__meta" role="alert">{notice.message}</p>
            <div className="app-consent__actions">
              <Button variant="outline" size="lg" className="app-consent__btn" ref={cancelRef} onClick={onClose}>Close</Button>
            </div>
          </>
        ) : (
          <>
            <p className="app-consent__meta">{payment.retrying
              ? 'An earlier payment may still go through. Cancel stops this retry, not the earlier payment.'
              : 'Nothing is paid until you confirm.'}</p>
            {error && <p className="app-consent__error" role="alert">{error}</p>}
            <div className="app-consent__actions">
              <Button variant="outline" size="lg" className="app-consent__btn" ref={cancelRef}
                onClick={onCancel} disabled={busy}>Cancel</Button>
              {/* Off while arming without `disabled`, which would swallow the
                  presses that must restart the wait. */}
              <Button size="lg" className="app-consent__btn"
                onPointerDown={pay.onPointerDown} onClick={pay.onClick}
                disabled={busy} aria-disabled={pay.armed ? undefined : true}>
                {busy ? 'Paying…' : `Pay ${figure} in credits`}
              </Button>
            </div>
          </>
        )}
      </section>
    </div>
  )
}
