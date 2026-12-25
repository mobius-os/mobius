import { useEffect, useMemo } from 'react'
import { appQueries } from '../../hooks/queries.js'
import { buildExtras, NO_EXTRAS, safeMode } from '../../lib/appExtras.js'
import { loadPageCode } from '../../lib/pageCode.js'
import { AppExtrasContext } from './appExtrasContext.js'

export default function AppExtrasProvider({ children }) {
  const apps = appQueries.list.useCached()
  const extras = useMemo(() => (safeMode() ? NO_EXTRAS : buildExtras(apps)), [apps])
  // At once, so it is in before most of what it draws.
  useEffect(() => { extras.partApps.forEach(loadPageCode) }, [extras])
  return <AppExtrasContext.Provider value={extras}>{children}</AppExtrasContext.Provider>
}
