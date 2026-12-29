// Runtime files that app bundles intentionally keep as URLs rather than
// embedding in their compiled module. Keep the versions in lockstep with the
// Dockerfile copies. Stable aliases carry an explicit revision so a pin bump
// replaces their precached bytes; versioned URLs are immutable cache keys.

export const PDFJS_ASSET_VERSION = '6.5.438'
export const KATEX_ASSET_VERSION = '0.19.1'

export const KATEX_WOFF2_FILES = [
  'KaTeX_AMS-Regular.woff2',
  'KaTeX_Caligraphic-Bold.woff2',
  'KaTeX_Caligraphic-Regular.woff2',
  'KaTeX_Fraktur-Bold.woff2',
  'KaTeX_Fraktur-Regular.woff2',
  'KaTeX_Main-Bold.woff2',
  'KaTeX_Main-BoldItalic.woff2',
  'KaTeX_Main-Italic.woff2',
  'KaTeX_Main-Regular.woff2',
  'KaTeX_Math-BoldItalic.woff2',
  'KaTeX_Math-Italic.woff2',
  'KaTeX_SansSerif-Bold.woff2',
  'KaTeX_SansSerif-Italic.woff2',
  'KaTeX_SansSerif-Regular.woff2',
  'KaTeX_Script-Regular.woff2',
  'KaTeX_Size1-Regular.woff2',
  'KaTeX_Size2-Regular.woff2',
  'KaTeX_Size3-Regular.woff2',
  'KaTeX_Size4-Regular.woff2',
  'KaTeX_Typewriter-Regular.woff2',
]

const katexAssets = (base, revision) => [
  { url: `${base}/katex.min.css`, revision },
  ...KATEX_WOFF2_FILES.map(file => ({
    url: `${base}/fonts/${file}`,
    revision,
  })),
]

export const RETAINED_RUNTIME_ASSETS = [
  // pdfjs-dist itself is part of each compiled app module. Its worker remains
  // a real URL because Worker construction cannot consume that embedded graph.
  {
    url: '/vendor/pdfjs/pdf.worker.mjs',
    revision: `pdfjs-${PDFJS_ASSET_VERSION}`,
  },
  // Notes/Markdown use the immutable versioned path; existing apps use the
  // documented stable alias. The image makes the alias a symlink to the
  // versioned folder (Dockerfile), so one precached copy serves both URL
  // contracts: retainedAssetPrecacheUrl maps alias requests onto it instead of
  // installing the same ~284 KiB twice.
  ...katexAssets(`/vendor/katex@${KATEX_ASSET_VERSION}`, null),
]

const KATEX_ALIAS_PREFIX = '/vendor/katex/'

/**
 * The precache URL holding a retained asset requested under its stable alias,
 * or null when `pathname` is not an alias. Used as the precache route's
 * `urlManipulation`, so both URL contracts read the same entry offline.
 */
export function retainedAssetPrecacheUrl(pathname) {
  return pathname.startsWith(KATEX_ALIAS_PREFIX)
    ? `/vendor/katex@${KATEX_ASSET_VERSION}/${pathname.slice(KATEX_ALIAS_PREFIX.length)}`
    : null
}

/**
 * Find the precached file behind a request that names a content revision
 * (`/moebius.png?v=<revision>`, src/lib/publicFile.js). Answers only when this
 * worker holds exactly that revision; a page built after it gets null and its
 * request goes to the network instead of receiving an older file.
 */
export function revisionedPrecacheLookup(manifest) {
  const revisions = new Map(manifest.map(({ url, revision }) => [`/${url}`, revision]))
  return url => {
    const wanted = url.searchParams.get('v')
    return wanted && revisions.get(url.pathname) === wanted ? url.pathname : null
  }
}
