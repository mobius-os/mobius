import { useMemo } from 'react'
import { appQueries } from '../../hooks/queries.js'
import { buildExtras } from '../../lib/appExtras.js'
import { AppExtrasContext } from './appExtrasContext.js'

export default function AppExtrasProvider({ children }) {
  const apps = appQueries.list.useCached()
  const extras = useMemo(() => buildExtras(apps), [apps])
  return <AppExtrasContext.Provider value={extras}>{children}</AppExtrasContext.Provider>
}
