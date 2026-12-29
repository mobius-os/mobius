import { defineConfig } from 'vite'
import desktopDensity from './scripts/postcss-desktop-density.mjs'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { VitePWA } from 'vite-plugin-pwa'
import { webcrypto, createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { dirname, resolve as pathResolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  buildStamp, stampDocumentRevisions, PRECACHE_EXCLUDED, UNPRECACHED_WORKERS,
} from './scripts/precache-policy.mjs'
import { publicFileRevisions } from './scripts/public-file-revisions.mjs'
import { shellPreload } from './scripts/shell-preload.mjs'

const DOCUMENT_STAMP = buildStamp()

if (!globalThis.crypto) {
  globalThis.crypto = webcrypto
}

const __dirname = dirname(fileURLToPath(import.meta.url))
const cacheDir = process.env.MOBIUS_VITE_CACHE || 'node_modules/.vite'

// Stamp `<meta name="mobius-frame-rev">` into the BUILT index.html so the
// SW-precached shell carries the app-frame content rev.
//
// Why this is needed: installed PWAs load the SW-precached STATIC index.html
// (sw.js NavigationRoute → createHandlerBoundToURL('/index.html')). AppCanvas/
// Shell read the app-frame rev from this meta and fold it into the app-frame
// URL as `?v=<updated_at>-<frameRev>`; with no meta the suffix was empty, the
// cache-first app-frame cache key never rotated when app-frame.html changed,
// and installed PWAs were served a stale frame forever. The build stamps it
// here so BOTH the precached static index.html and the server-rendered shell
// (which serves this same built file) carry it — the server no longer injects
// a runtime meta (theme-as-data removed inject_theme_into_html), and it doesn't
// need to: the build's app-frame.html bytes equal the deployed ones, so the
// build-time stamp already matches `theme.frame_content_rev`.
//
// The rev MUST match backend `theme.frame_content_rev`: sha256 of the
// app-frame.html bytes, first 16 hex chars. The build's source for that file is
// `public/app-frame.html` (Vite copies it verbatim to dist/app-frame.html), the
// same bytes served from /data/platform/frontend/dist — so the build-time stamp
// and the server's runtime hash agree. Done in transformIndexHtml so the emitted
// dist/index.html already carries the meta BEFORE VitePWA computes its precache
// revision, keeping the precached copy and its revision in lockstep.
function stampFrameRev() {
  return {
    name: 'mobius-stamp-frame-rev',
    transformIndexHtml: {
      order: 'pre',
      handler(html) {
        const framePath = pathResolve(__dirname, 'public', 'app-frame.html')
        const bytes = readFileSync(framePath)
        const rev = createHash('sha256').update(bytes).digest('hex').slice(0, 16)
        return {
          html,
          tags: [
            {
              tag: 'meta',
              attrs: { name: 'mobius-frame-rev', content: rev },
              injectTo: 'head',
            },
          ],
        }
      },
    },
  }
}

// Give the shell the content revision of each fixed-name public file it asks
// for (src/lib/publicFile.js), and put the logo's into the document's own icon
// link. Build only: the dev server has no service worker keeping old copies.
function revisionPublicFiles() {
  let revisions
  return {
    name: 'mobius-revision-public-files',
    apply: 'build',
    config() {
      revisions = publicFileRevisions(pathResolve(__dirname, 'public'))
      return { define: { __PUBLIC_FILE_REVISIONS__: JSON.stringify(revisions) } }
    },
    transformIndexHtml: {
      order: 'pre',
      handler: html => html.replace(
        'href="/moebius.png"', `href="/moebius.png?v=${revisions['moebius.png']}"`,
      ),
    },
  }
}

// Service-worker integration uses `injectManifest` rather than the
// `generateSW` shortcut: the SW source at `src/sw.js` has hand-written
// routing and offline behaviour that doesn't fit Workbox's stock
// recipes, so we keep ownership of the SW and let
// the plugin only INJECT the precache manifest (`self.__WB_MANIFEST`)
// into it. That replaces the previous hand-edited `VERSION = 'vN'`
// constant with a content revision per precache entry: a changed
// file is fetched again, and activation removes the entries the new
// build no longer lists, with no manual bumps.
export default defineConfig({
  cacheDir,
  // Desktop density at whole pixels (scripts/postcss-desktop-density.mjs):
  // every px length gets a 0.9-scaled, rounded copy from 1024px, in place of
  // the old document zoom that put the desktop shell on fractional pixels.
  css: { postcss: { plugins: [desktopDensity()] } },
  plugins: [
    // Stamp the app-frame content rev into dist/index.html so the
    // SW-precached shell can rotate the app-frame cache key (see the
    // stampFrameRev definition above).
    stampFrameRev(),
    revisionPublicFiles(),
    // Signed-in shell loads fetch the Shell route's first-paint chunks from the
    // HTML instead of after the entry runs (scripts/shell-preload.mjs). It
    // writes index.html before VitePWA computes the precache revision.
    shellPreload(),
    // Tailwind v4 — required by @openai/apps-sdk-ui so its
    // `@theme static {}` token blocks resolve. Without this plugin
    // SDK design tokens (--radius-full, --color-ring, etc.) parse
    // as unknown at-rules and silently produce empty values. Order
    // matters: tailwindcss before React so token transforms are
    // available to the @import "tailwindcss" + SDK CSS chain in
    // index.css.
    tailwindcss(),
    react(),
    VitePWA({
      srcDir: 'src',
      filename: 'sw.js',
      strategies: 'injectManifest',
      // We keep the manual `navigator.serviceWorker.register('/sw.js')`
      // call in `index.html` — the plugin's auto-register injection
      // would race with it on the cold path. Same SW URL, just
      // dual sources of truth would risk double-register.
      injectRegister: null,
      injectManifest: {
        // Precache the shell entry + the Vite-hashed bundle. Skip
        // the prebuilt mini-app frame HTML (`app-frame.html`), the dynamic
        // web manifest, and anything under `vendor/`. app-frame/vendor are
        // runtime-cached by workbox-routing rules in sw.js. The manifest is
        // served dynamically by the backend with theme_color/background_color
        // rewritten to the active --bg, so precaching it would freeze gesture/
        // system-UI color hints to whatever theme existed at build time.
        globPatterns: ['**/*.{js,css,html,svg,png,ico,webmanifest}'],
        // Worker scripts are never precached, and documents revalidate every
        // build. scripts/precache-policy.mjs owns both rules and why.
        globIgnores: [
          'vendor/**', 'app-frame.html', 'manifest.webmanifest',
          ...UNPRECACHED_WORKERS,
          ...PRECACHE_EXCLUDED,
        ],
        manifestTransforms: [
          (entries) => ({ manifest: stampDocumentRevisions(entries, DOCUMENT_STAMP) }),
        ],
        // ROOT FIX for stale installed PWAs: give EVERY precache
        // entry a real content-hash revision.
        //
        // vite-plugin-pwa defaults `dontCacheBustURLsMatching` to
        // `/^assets\//`. Workbox computes a content hash for every
        // file, then that default nulls the revision for anything
        // under `assets/` on the theory that "the Vite hash in the
        // filename IS the cache key, so a revision is redundant."
        // That theory holds ONLY while a content change always moves
        // the filename. It breaks the moment content changes WITHOUT
        // the filename moving — a rebuild that re-emits the same hash
        // (the change was already baked in earlier, or a chunk got
        // reused). Then the precache entry stays
        // `{revision:null,url:"assets/index-<hash>.js"}`, Workbox
        // sees no change, and the installed PWA serves stale code
        // forever. That is the "light mode still broken after the
        // server was fixed" failure, previously worked around by
        // bumping a SHELL_BUILD constant to force a filename move.
        //
        // Pointing `dontCacheBustURLsMatching` at a regex that can
        // never match a real precache URL disables the null-out, so
        // Workbox keeps the content hash it already computed for
        // every entry. Behavior:
        //   - content changes (any file) → new hash → SW refetches.
        //   - file unchanged → identical hash → no refetch (so a
        //     deploy does not needlessly re-download everything).
        //   - filename-hashed assets get the same hash whether keyed
        //     by name or by revision; the revision is now the
        //     authoritative busting signal regardless of the name.
        // \0 (NUL) cannot appear in a generated asset path, so this
        // matches nothing while staying a valid RegExp.
        dontCacheBustURLsMatching: /\0/,
        // Defensive: keep bundles within the cap so a future
        // big-dep bump fails the build loudly instead of silently
        // skipping precache.
        maximumFileSizeToCacheInBytes: 3 * 1024 * 1024,
      },
      // `registerType` is intentionally omitted. It only affects the plugin's
      // injected registration helper, while `injectRegister: null` leaves
      // registration and the apply-on-idle lifecycle to index.html + Shell.
      // Declaring an auto-update mode here would falsely suggest the plugin owns
      // worker activation and encourage a second, competing handoff path.

      // No manifest config here — `frontend/public/manifest.webmanifest`
      // is the source of truth and the server rewrites theme colors
      // on every request (see backend/app/theme.py). Letting the
      // plugin generate a separate manifest would create a second
      // source that immediately desyncs.
      manifest: false,
      devOptions: { enabled: false },
    }),
  ],
  build: {
    rolldownOptions: {
      // The SDK's icons come from one index that re-exports every icon, and
      // its package.json does not say they are free of side effects. Without
      // this, each icon used anywhere (Settings, Projects) lands in the chunk
      // the first screen downloads; with it, an icon ships with its users.
      treeshake: {
        moduleSideEffects: [
          { test: /[\\/]apps-sdk-ui[\\/]dist[\\/]es[\\/]components[\\/]Icon[\\/]/, sideEffects: false },
        ],
      },
      output: {
        codeSplitting: {
          groups: [
            // The composer's editor library changes only with a dependency
            // bump. Its own chunk keeps that cache entry (and the installed
            // PWA's precache revision) stable across ordinary chat-code
            // deploys. It is reached only through the composer's lazy import
            // (ComposerEditor.jsx); scripts/check-bundle-budget.mjs fails the
            // build if the shell's first download ever pulls it in again.
            {
              name: 'codemirror',
              test: /[\\/]node_modules[\\/](?:@codemirror|@lezer|codemirror|style-mod|w3c-keyname|crelt)[\\/]/,
            },
            // Recents preferences are shared with lazy Settings, but the
            // drawer needs them on first paint. Keep them with their eager
            // consumer rather than fragmenting the first download.
            {
              name: 'drawer',
              test: /[\\/]src[\\/]components[\\/]Drawer[\\/](?:Drawer\.jsx|recentsByDate\.js|drawerInformationArchitecture\.js)$/,
            },
            // Small modules that several first-paint chunks share with lazy
            // ones: how peer notes read (PeerNoteBody and its card model),
            // the model providers, the switch and a few icons. Left alone,
            // each became its own tiny first-paint chunk; grouped, they share
            // one, so the shell's first download stays within its budget
            // (scripts/check-bundle-budget.mjs). List only modules the first
            // paint already loads: anything else here would join it.
            {
              name: 'firstPaintShared',
              test: new RegExp(`[\\\\/](?:${[
                'src/components/ChatView/(?:PeerNoteBody|providerRegistry)\\.jsx',
                'src/components/ChatView/peerMessageCard\\.js',
                'src/components/ui/modelEfforts\\.js',
                'src/lib/modelCatalog\\.js',
                'apps-sdk-ui/dist/es/components/Switch/.*',
                'apps-sdk-ui/dist/es/components/Icon/svg/(?:ArrowRotateCw|ArrowUp|ChatTemporary|CheckCircle|Download|Warning|X)\\.js',
              ].join('|').replaceAll('/', '[\\\\/]')})$`),
            },
          ],
        },
      },
    },
  },
  server: {
    cors: true,
    proxy: {
      '/api': {
        target: 'http://localhost:8000',
        changeOrigin: true,
        // Live rooms and the project change stream are WebSockets under /api.
        ws: true,
      },
    },
  },
})
