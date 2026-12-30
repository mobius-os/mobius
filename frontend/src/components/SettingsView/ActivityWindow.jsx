/**
 * Credits → Recent activity: the wallet's whole history in a fixed-height
 * window on the Credits page, newest first under day headings. History can
 * run to thousands of lines, so it is read 200 at a time and the next page
 * loads as the owner scrolls near the bottom of the window.
 *
 * Pages follow the service's `next_cursor`; a service that does not page yet
 * sends none, and the window simply ends after its first answer. The query is
 * keyed by pairing, so another service's history never shows under this one.
 *
 * TanStack reads an infinite query again by re-reading every page it holds,
 * so the pages scrolled in are not kept: they are dropped when the Credits
 * page closes and trimmed to the newest page before a new wallet read refreshes
 * the history again. Reopening or a purchase then costs one request, however
 * far the owner had scrolled.
 */
import { useEffect, useRef } from 'react'
import { useInfiniteQuery } from '@tanstack/react-query'
import { activityHistory, loadOlderActivity } from '../../lib/creditsActivity.js'
import { activityDays, activityTime, gatherModelUse, showsActivity } from '../../lib/creditsWallet.js'
import { ActivityRow } from './WalletSection.jsx'
import './WalletSection.css'

/** The Recent activity group around the window, last on the Credits page. */
export function RecentActivity({ children }) {
  return (
    <section className="settings-group" aria-labelledby="settings-credits-activity-title">
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 className="settings-group__title" id="settings-credits-activity-title">Recent activity</h2>
        </div>
      </div>
      {children}
    </section>
  )
}

export default function ActivityWindow({ pairing, currency = null }) {
  const history = useInfiniteQuery(activityHistory(pairing))
  const frame = useRef(null)
  const sentinel = useRef(null)
  const { hasNextPage, isFetching, isFetchingNextPage, isFetchNextPageError, fetchNextPage } = history

  // Load the next page a little before the window is scrolled to its end.
  // After a failed page the window waits for Try again: a fresh observer would
  // report the still-visible end at once and retry in a loop.
  useEffect(() => {
    const node = sentinel.current
    if (!node || !hasNextPage || isFetching || isFetchNextPageError || typeof IntersectionObserver === 'undefined') return undefined
    const watcher = new IntersectionObserver(([seen]) => {
      if (seen.isIntersecting) void loadOlderActivity(fetchNextPage)
    }, { root: frame.current, rootMargin: '0px 0px 240px 0px' })
    watcher.observe(node)
    return () => watcher.disconnect()
  }, [hasNextPage, isFetching, isFetchNextPageError, fetchNextPage])

  let body
  if (history.isPending) {
    body = <p className="settings-item wallet-activity__status" role="status">Loading your activity…</p>
  } else if (history.isError && !isFetchNextPageError) {
    body = (
      <div className="settings-item wallet-activity__status" role="alert">
        <span>Your activity could not be read just now.</span>
        <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={() => history.refetch()}>Try again</button>
      </div>
    )
  } else {
    const entries = history.data.pages.flatMap(page => page?.transactions || []).filter(showsActivity)
    body = entries.length ? (
      <>
        {activityDays(entries).map(day => (
          <div className="wallet-day" key={day.key} role="group" aria-label={day.label}>
            <h3 className="wallet-day__title">{day.label}</h3>
            <ul className="wallet-activity">
              {gatherModelUse(day.entries).map(entry => (
                <ActivityRow key={entry.id} entry={entry} when={activityTime(entry.at)} currency={currency} />
              ))}
            </ul>
          </div>
        ))}
        {!isFetchNextPageError && <div ref={sentinel} className="wallet-activity__sentinel" aria-hidden="true" />}
        {isFetchingNextPage && <p className="settings-item wallet-activity__status" role="status">Loading more…</p>}
        {isFetchNextPageError && (
          <div className="settings-item wallet-activity__status" role="alert">
            <span>More activity could not be loaded.</span>
            <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" disabled={isFetching} onClick={() => loadOlderActivity(fetchNextPage)}>Try again</button>
          </div>
        )}
      </>
    ) : (
      <p className="settings-item wallet-activity__status">No activity yet. Credits you buy and use show up here.</p>
    )
  }

  return (
    <div ref={frame} className="settings-list wallet-window" role="region" tabIndex={0} aria-label="Recent activity, newest first">
      {body}
    </div>
  )
}
