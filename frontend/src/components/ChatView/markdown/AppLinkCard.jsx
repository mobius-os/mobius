/* A link to one item of an app, as a card with that app's icon and name. It is
   still an ordinary link, and stays one (`fallback`) when the app is gone. */

import { ChevronRight } from '@openai/apps-sdk-ui/components/Icon'
import { appIconUrl } from '../../appIcon.js'
import { appQueries } from '../../../hooks/queries.js'
import AppLinkPreview from './AppLinkPreview.jsx'
import { sharedBrowserShellHref } from '../../../lib/sharedBrowserWorkspace.js'
import { openInternalLink } from '../internalLink.js'

export default function AppLinkCard({ card, onInternalNav, fallback }) {
  const appsQuery = appQueries.list.useQuery()
  const app = (appsQuery.data || []).find((candidate) => candidate.slug === card.app)
  if (!app && appsQuery.data) return fallback
  const name = app?.name || card.app
  const iconSrc = appIconUrl(app, 64) || card.iconSrc
  const href = sharedBrowserShellHref(card.href)
  return (
    <a
      className={`md-app-card${card.picture ? ' md-app-card--pictured' : ''}`}
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      onClick={event => openInternalLink(event, href, onInternalNav)}
    >
      {card.picture && <AppLinkPreview appId={app?.id} card={card} fallbackIcon={iconSrc} />}
      <span className="md-app-card__copy">
        <img className="md-app-card__app-icon" src={iconSrc} alt="" aria-hidden="true" />
        <span className="md-app-card__text">
          <strong>{card.title}</strong>
          <span>Open in {name}</span>
        </span>
        <ChevronRight className="md-app-card__chevron" width={20} height={20} aria-hidden="true" />
      </span>
    </a>
  )
}
