/* GithubStandingGrant behind a dynamic import, so the Settings code it needs stays out of the shell's first-paint bundle (scripts/check-bundle-budget.mjs). */
import { lazy, Suspense } from 'react'

const GithubStandingGrant = lazy(() => import('./GithubStandingGrant.jsx'))

export default function LazyGithubStandingGrant(props) {
  return <Suspense fallback={null}><GithubStandingGrant {...props} /></Suspense>
}
