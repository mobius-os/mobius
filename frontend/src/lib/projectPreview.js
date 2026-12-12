import { readProjectPreviewStore, validProjectPreviewPath } from './projectPreviewStorage.js'

const SAFE_PROJECT_PREVIEW_CSP = [
  "default-src 'none'",
  "style-src 'unsafe-inline'",
  "script-src 'unsafe-inline'",
  'img-src data: blob:',
  'font-src data:',
  'media-src data: blob:',
  "form-action 'none'",
  "base-uri 'none'",
].join('; ')

// Project previews are intentionally not installed apps, but they still need a
// truthful place for disposable test data. The opaque frame delegates this
// tiny storage surface to its parent; ProjectPreviewFrame owns the browser-
// private namespace and never hands the frame a shell or project credential.
//
// `saved` is what the host already holds for this frame (an artifact tab's
// server-side saves). It is embedded so a page can read it synchronously at
// start with storage.peek(path), before the asynchronous bridge connects.
function projectPreviewRuntime(dataScope = 'personal', saved = null) {
  const scope = dataScope === 'shared' ? 'shared' : 'personal'
  const snapshot = JSON.stringify(saved && typeof saved === 'object' && !Array.isArray(saved) ? saved : {})
    .replace(/</g, '\\u003c').replace(/\u2028/g, '\\u2028').replace(/\u2029/g, '\\u2029')
  return `<script data-mobius-project-preview-runtime>
(() => {
  const cache = ${snapshot};
  const pending = new Map();
  const listeners = new Map();
  let connected = false;
  let sequence = 0;
  const call = (method, path, value) => new Promise((resolve, reject) => {
    const requestId = 'preview-' + (++sequence);
    const message = { type: 'mobius:project-preview-storage', requestId, method, path, value };
    const timeout = setTimeout(() => {
      pending.delete(requestId);
      reject(new Error('${scope === 'shared' ? 'Shared app data' : 'Personal preview data'} did not connect. Reload the preview and try again.'));
    }, 5000);
    pending.set(requestId, { resolve, reject, timeout, message });
    if (connected) parent.postMessage(message, '*');
  });
  // A write shows at once in peek(), and is undone there if it is refused,
  // so the page never reads back a save that was not kept.
  const change = (path, value, apply, request) => {
    const had = Object.hasOwn(cache, path);
    const before = cache[path];
    apply();
    return request.catch(error => {
      if (Object.hasOwn(cache, path) ? cache[path] === value : value == null) {
        if (had) cache[path] = before; else delete cache[path];
      }
      throw error;
    });
  };
  addEventListener('message', event => {
    if (event.source !== parent || !event.data) return;
    const message = event.data;
    if (message.type === 'mobius:project-theme' && typeof message.theme?.css === 'string') {
      let style = document.getElementById('mobius-inherited-project-theme');
      if (!style) {
        style = document.createElement('style');
        style.id = 'mobius-inherited-project-theme';
        document.head.prepend(style);
      }
      // Data, not HTML: even a closing style tag in CSS cannot inject markup.
      style.textContent = message.theme.css + '\\nbody { margin: 0; background: var(--bg); color: var(--text); font-family: var(--font, system-ui); } button, input, textarea, select { font: inherit; }';
      document.documentElement.dataset.theme = message.theme.mode === 'light' ? 'light' : 'dark';
      document.documentElement.style.colorScheme = document.documentElement.dataset.theme;
      return;
    }
    if (message.type === 'mobius:project-preview-storage-connected') {
      connected = true;
      for (const request of pending.values()) parent.postMessage(request.message, '*');
      return;
    }
    if (message.type === 'mobius:project-preview-storage-result') {
      const request = pending.get(message.requestId);
      if (!request) return;
      clearTimeout(request.timeout);
      pending.delete(message.requestId);
      if (message.error) request.reject(new Error(message.error));
      else request.resolve(message.value);
      return;
    }
    if (message.type === 'mobius:project-preview-storage-changed') {
      if (message.value == null) delete cache[message.path]; else cache[message.path] = message.value;
      for (const listener of listeners.get(message.path) || []) listener(message.value);
    }
  });
  const storage = {
    get: path => call('get', path),
    set: (path, value) => change(path, value, () => { cache[path] = value }, call('set', path, value)),
    delete: path => change(path, null, () => { delete cache[path] }, call('delete', path)),
    peek: path => Object.hasOwn(cache, path) ? cache[path] : null,
    list: (prefix = '') => call('list', prefix),
    subscribe(path, listener) {
      if (typeof listener !== 'function') return () => {};
      const group = listeners.get(path) || new Set();
      group.add(listener); listeners.set(path, group);
      return () => { group.delete(listener); if (!group.size) listeners.delete(path); };
    },
  };
  window.mobius = Object.freeze({ ...(window.mobius || {}), storage, preview: Object.freeze({ dataScope: '${scope}' }) });
  dispatchEvent(new CustomEvent('mobius:preview-ready'));
})();
</script>`
}

export function safeProjectHtmlDocument(source, dataScope = 'personal', saved = null) {
  const csp = `<meta http-equiv="Content-Security-Policy" content="${SAFE_PROJECT_PREVIEW_CSP}">`
  // Keep the policy ahead of every untrusted byte. Inserting it after a
  // literal <head> is not sufficient: malformed HTML can place a fetching
  // element before that tag, causing the parser to issue a request (and ignore
  // the now-late head) before it ever encounters the policy.
  return `${csp}${projectPreviewRuntime(dataScope, saved)}${String(source ?? '')}`
}

export function projectPreviewSandbox() {
  // Scripts may run so a built web project can be exercised, but the frame is
  // deliberately kept on an opaque origin. CSP blocks network access and the
  // absent sandbox grants block forms, popups, downloads, and parent access.
  return 'allow-scripts'
}

function localProjectPath(reference, entryPath) {
  const raw = String(reference || '').trim()
  if (!raw || raw.startsWith('#') || raw.startsWith('/') || raw.startsWith('//')) return null
  try {
    const base = new URL(entryPath, 'https://project.invalid/')
    const resolved = new URL(raw, base)
    if (resolved.origin !== base.origin) return null
    return decodeURIComponent(resolved.pathname.replace(/^\/+/, ''))
  } catch {
    return null
  }
}

function escapeInlineScript(source) {
  return String(source).replace(/<\/script/gi, '<\\/script')
}

/**
 * Inline a preview's local stylesheets and scripts before placing it in an
 * opaque srcDoc frame. This gives small multi-file projects a faithful,
 * interactive preview without exposing a project directory as a public URL.
 * Missing or remote dependencies stay in the document and are blocked by CSP.
 */
export async function assembleProjectHtmlPreview(source, entryPath, loadText, loadDataUri = null, dataScope = 'personal', saved = null) {
  let document = String(source ?? '')
  const stylesheet = /<link\b([^>]*\brel=["']?stylesheet["']?[^>]*)>/gi
  const script = /<script\b([^>]*\bsrc=["']([^"']+)["'][^>]*)><\/script\s*>/gi

  // Inline local binary assets (images, fonts, CSS background images) as data:
  // URIs when a binary loader is supplied. The srcDoc frame is an opaque origin
  // whose CSP is default-src 'none' + img-src/font-src data:, so a relative
  // asset URL would otherwise be blocked; a data: URI is the only way a built
  // site's own images and fonts can render. Each local path is fetched once.
  // Remote/absolute refs are left untouched (and stay CSP-blocked, so a missing
  // asset is visible rather than silently wrong).
  const assetCache = new Map()
  const resolveAsset = async (reference, ownerPath) => {
    const path = localProjectPath(reference, ownerPath)
    if (!path) return null
    if (!assetCache.has(path)) {
      try { assetCache.set(path, await loadDataUri(path)) }
      catch { assetCache.set(path, null) }
    }
    return assetCache.get(path)
  }
  const inlineCssAssets = async (content, ownerPath) => {
    const cssUrl = /url\(\s*(["']?)([^)"']+)\1\s*\)/gi
    for (const match of [...content.matchAll(cssUrl)]) {
      const uri = await resolveAsset(match[2], ownerPath)
      if (uri) content = content.split(match[0]).join(`url(${uri})`)
    }
    return content
  }

  if (loadDataUri) document = await inlineCssAssets(document, entryPath)

  const styles = [...document.matchAll(stylesheet)]
  for (const match of styles) {
    const href = /\bhref=["']([^"']+)["']/i.exec(match[1])?.[1]
    const path = localProjectPath(href, entryPath)
    if (!path) continue
    try {
      let content = await loadText(path)
      if (loadDataUri) content = await inlineCssAssets(content, path)
      document = document.replace(
        match[0],
        () => `<style data-project-file="${path}">${content}</style>`,
      )
    } catch { /* the CSP-blocked original makes a missing dependency visible */ }
  }

  // Inlining drops `src`, and with it the attributes that only apply to an
  // external script. Keep `type`, so an inline module still runs as a module
  // after parsing, and `nomodule`, so only one of a module/nomodule pair runs.
  // An inline classic script ignores `defer`, so a deferred one becomes an
  // inline module in its place: it runs after parsing, in document order with
  // the real modules, and appends the classic script, which still runs as a
  // classic script (its top-level declarations stay globals). A JavaScript
  // MIME type (or no type) marks a classic script.
  const classicType = /^(?:text|application)\/(?:x-)?(?:javascript|ecmascript)$/i
  const scripts = [...document.matchAll(script)]
  for (const match of scripts) {
    const path = localProjectPath(match[2], entryPath)
    if (!path) continue
    try {
      let content = await loadText(path)
      if (loadDataUri) content = await inlineCssAssets(content, entryPath)
      const type = /(?:^|\s)type=["']?([^"'\s>]+)/i.exec(match[1])?.[1]
      const nomodule = /(?:^|\s)nomodule(?=[\s=]|$)/i.test(match[1])
      const defer = !nomodule && (!type || classicType.test(type))
        && /(?:^|\s)defer(?=[\s=]|$)/i.test(match[1])
      const inline = defer
        ? `<script type="module" data-project-file="${path}">{const s=document.createElement('script');s.textContent=${escapeInlineScript(JSON.stringify(content))};document.body.append(s)}</script>`
        : `<script${type ? ` type="${type}"` : ''}${nomodule ? ' nomodule' : ''} data-project-file="${path}">${escapeInlineScript(content)}</script>`
      document = document.replace(match[0], () => inline)
    } catch { /* the CSP-blocked original makes a missing dependency visible */ }
  }

  if (loadDataUri) {
    const image = /<img\b[^>]*?\bsrc=(["'])([^"']+)\1[^>]*>/gi
    for (const match of [...document.matchAll(image)]) {
      const uri = await resolveAsset(match[2], entryPath)
      if (!uri) continue
      const replaced = match[0].replace(
        `src=${match[1]}${match[2]}${match[1]}`,
        `src=${match[1]}${uri}${match[1]}`,
      )
      document = document.replace(match[0], () => replaced)
    }
  }

  return safeProjectHtmlDocument(document, dataScope, saved)
}

// One storage request from a result's frame, answered from its shared saves:
// `store` is { save(path, value), remove(path) } and `values` the snapshot the
// page started with, kept current here. Paths follow the browser-private
// store's grammar, so a page saves the same way in either place, and a save
// the server refuses rejects the page's request instead of being acknowledged.
export async function applySharedSavesRequest(store, values, request) {
  const method = String(request?.method || '')
  const path = request?.path == null ? '' : String(request.path)
  if (method === 'list') {
    if (!validProjectPreviewPath(path, { allowEmpty: true })) throw new Error('Invalid preview storage prefix.')
    return Object.keys(values).filter(key => key.startsWith(path)).sort()
  }
  if (!validProjectPreviewPath(path)) throw new Error('Invalid preview storage path.')
  if (method === 'get') return Object.hasOwn(values, path) ? values[path] : null
  if (method === 'set') {
    await store.save(path, request.value)
    values[path] = request.value
    return request.value
  }
  if (method === 'delete') {
    await store.remove(path)
    delete values[path]
    return null
  }
  throw new Error('Unsupported storage operation.')
}

// Saves a page kept in this browser before its tab shared them with the
// project. They are never copied on their own: the tab offers to, once for
// each set of saves (a dismissal or a copy is remembered until they change).
const offerKey = storageKey => `mobius:project-preview-shared-offer:${storageKey}`

function privateSaves(storage, storageKey) {
  const store = readProjectPreviewStore(storage, storageKey)
  return Object.keys(store).filter(path => validProjectPreviewPath(path)).sort()
    .map(path => [path, store[path]])
}

function signatureOf(entries) {
  // FNV-1a over the saves themselves: cheap, stable, and changes with them.
  let hash = 0x811c9dc5
  for (const char of JSON.stringify(entries)) {
    hash ^= char.codePointAt(0)
    hash = Math.imul(hash, 0x01000193) >>> 0
  }
  return hash.toString(16)
}

// { paths, signature } when this browser holds private saves for the preview
// that have been neither copied nor dismissed; otherwise null.
export function privateSavesOffer(storage, storageKey) {
  if (!storage) return null
  try {
    const entries = privateSaves(storage, storageKey)
    if (!entries.length) return null
    const signature = signatureOf(entries)
    if (storage.getItem(offerKey(storageKey)) === signature) return null
    return { paths: entries.map(([path]) => path), signature }
  } catch {
    return null
  }
}

export function dismissPrivateSavesOffer(storage, storageKey, signature) {
  try {
    storage?.setItem(offerKey(storageKey), signature)
  } catch {
    // Storage full or blocked: the offer simply shows again next time.
  }
}

// Copy every private save to the shared store in one request, which keeps all
// of them or none: `copy({ path: value })` rejects when the server refuses the
// set, and then no shared save has changed. The browser's own copies stay
// where they are.
export async function copyPrivateSaves(storage, storageKey, copy) {
  const entries = privateSaves(storage, storageKey)
  if (entries.length) await copy(Object.fromEntries(entries))
  return entries.length
}
