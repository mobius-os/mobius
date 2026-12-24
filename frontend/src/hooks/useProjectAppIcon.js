import { linkedProjectApp } from '../lib/appSourceProject.js'
import { appQueries } from './queries.js'

/** The installed app whose own icon stands in for a project's, or null when
 *  the project shows its drawing, in the color picked for it. */
export default function useProjectAppIcon(project) {
  const app = linkedProjectApp(project, appQueries.list.useCached())
  return app?.icon_url ? app : null
}
