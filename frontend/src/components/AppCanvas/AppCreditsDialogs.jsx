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
  armPay, armingWait, paymentAmount, paymentFunds, pressCounts, restartArming, startArming,
} from '../../lib/creditsPayment.js'
import { creditsMoney } from '../../lib/creditsMoney.js'
import { canBuyCredits } from '../../lib/nativePurchases.js'
import AppIcon from '../AppIcon.jsx'
import Button from '../ui/Button.jsx'
import CreditCoin from '../ui/CreditCoin.jsx'

function now() {
  return typeof performance !== 'undefined' ? performance.now() : Date.now()
}

// Pay's handlers, whether it has armed yet, and `onActivity` for every press
// or key anywhere on the sheet, which restarts the wait while Pay is off.
// Pay also waits again when `blocked` changes: the sheet then shows another
// button (each has its own `key`), so a press begun on the old one never pays.
function useArmedPress(onPress, blocked) {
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
  useEffect(() => { setArming(startArming(now())) }, [blocked])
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

function PayingAppIcon({ appId, name, className }) {
  const { data: apps } = appQueries.list.useQuery()
  const app = (apps || []).find(item => String(item.id) === String(appId))
  return <AppIcon className={className} item={app || { slug: appId }} label={name} size={null} />
}

// The sheet's header: the coin and the price, in credits and in money. The
// question itself is only read out, since the price and the buttons ask it.
function PriceHead({ payment, figure, titleId, question }) {
  return (
    <header className="canvas-credits__price">
      <CreditCoin size={60} className="canvas-credits__coin" />
      <h2 className="canvas-credits__figure" id={titleId}>
        <span className="canvas-credits__sr">{question}: </span>{figure}
      </h2>
      <span className="canvas-credits__unit">{creditsMoney(payment.price, payment.currency)}</span>
    </header>
  )
}

// A payment that is no longer waiting: the app's icon and what became of it.
function NoticeHead({ appId, name, titleId, title }) {
  return (
    <header className="app-consent__head">
      <PayingAppIcon appId={appId} name={name} className="app-consent__icon" />
      <div>
        <p className="app-consent__eyebrow">Credits payment</p>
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

// Every credits charge an app makes waits here for the owner's Pay: nothing
// leaves their credits until they have seen who is paid, for what, and how much.
// With `refusal` ({ title, message, failed }, see answerRefusalSheet), the
// payment is no longer waiting and the sheet says why: it lapsed (`failed`),
// or was answered already, so there is nothing left to pay.
// When the owner's credits can't cover it, the sheet says so before Pay would
// be refused, and `onAddCredits` (absent where Settings can't be opened) takes
// them to buy some; the payment keeps waiting meanwhile. Where credits aren't
// sold (`forSale` is false), it doesn't point to buying them. "Check again" reads
// the balance again, for what changed elsewhere while the sheet was open.
export function AppCreditsPaymentDialog({
  appId, appName, payment, busy, error, refusal = null, onCancel, onPay, onClose, onAddCredits,
  forSale = canBuyCredits(),
}) {
  const dialogRef = useRef(null)
  const cancelRef = useRef(null)
  const titleId = useId()
  useDialogFocus({
    containerRef: dialogRef, initialFocusRef: cancelRef, onClose: refusal ? onClose : onCancel,
  })
  const name = appName || payment.app_name || 'This app'
  const count = paymentAmount(payment)
  const figure = `${count} ${count === '1' ? 'credit' : 'credits'}`
  const notice = closedPaymentNotice(payment, refusal)
  const cannotPay = 'You can’t pay for this yet'
  const { data, isError, isFetching, refetch } = appQueries.creditsBalance.useQuery({ enabled: !refusal })
  // A failed read keeps the last answer, which may be out of date by now.
  const funds = paymentFunds(payment, isError ? undefined : data)
  const pay = useArmedPress(onPay, funds.blocked)
  const offersCredits = funds.canAdd && forSale
  const addsCredits = offersCredits && Boolean(onAddCredits)
  // A button that left with the focus gives it to the sheet itself, where a
  // key still held down presses nothing.
  useEffect(() => {
    if (document.activeElement === document.body) dialogRef.current?.focus({ preventScroll: true })
  }, [funds.blocked, addsCredits])
  return (
    <div className="canvas-credits" role="dialog" aria-modal="true"
      aria-labelledby={titleId} ref={dialogRef} tabIndex={-1}
      onPointerDownCapture={pay.onActivity} onKeyDownCapture={pay.onActivity}>
      <section className="app-consent canvas-credits__sheet">
        {notice ? <NoticeHead appId={appId} name={name} titleId={titleId} title={notice.title} />
          : <PriceHead payment={payment} figure={figure} titleId={titleId} question={funds.blocked ? cannotPay : 'Confirm your purchase'} />}
        <ul className="app-consent__list">
          <li className="app-consent__row canvas-credits__item">
            {!notice && <PayingAppIcon appId={appId} name={name} className="canvas-credits__app" />}
            <div>
              <strong>{payment.description || payment.action}{notice && ` · ${figure}`}</strong>
              {/* A listing-bound payment names the seller's credits wallet,
                  which is not their mobius.you directory handle. */}
              <span>{payment.listing_id ? 'Credits wallet' : 'By'} @{payment.seller} · in {name}</span>
            </div>
          </li>
          {!notice && (
            <li className={funds.blocked ? 'app-consent__row' : 'canvas-credits__have'}>
              <div>
                {funds.blocked && <strong>{cannotPay}</strong>}
                <span role="status">{funds.text}</span>
              </div>
              {funds.blocked && (
                <Button variant="outline" size="sm" className="canvas-credits__recheck" aria-busy={isFetching}
                  onClick={() => refetch()}>{isFetching ? 'Checking…' : 'Check again'}</Button>
              )}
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
              : !funds.blocked ? 'Nothing is paid until you confirm.'
              : offersCredits && !onAddCredits
                ? 'Nothing has been paid. Add credits in Möbius, in Settings under Möbius, then come back.'
              : 'Nothing has been paid.'}</p>
            {error && <p className="app-consent__error" role="alert">{error}</p>}
            <div className="app-consent__actions">
              <Button variant="outline" size="lg" className="app-consent__btn" ref={cancelRef}
                onClick={onCancel} disabled={busy}>Cancel</Button>
              {/* Off while arming without `disabled`, which would swallow the
                  presses that must restart the wait. */}
              {addsCredits ? (
                <Button key="add" size="lg" className="app-consent__btn" onClick={onAddCredits} disabled={busy}>Add credits</Button>
              ) : (
                <Button key={funds.blocked ? 'blocked' : 'pay'} size="lg" className="app-consent__btn"
                  onPointerDown={pay.onPointerDown} onClick={pay.onClick}
                  disabled={busy || funds.blocked} aria-disabled={pay.armed ? undefined : true}>
                  {busy ? 'Paying…' : `Pay ${figure}`}
                </Button>
              )}
            </div>
          </>
        )}
      </section>
    </div>
  )
}
