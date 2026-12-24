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
// `entryPath` is the page's own file, so a link that names it is told from a
// link to another page.
function projectPreviewRuntime(dataScope, entryPath) {
  const scope = dataScope === 'shared' ? 'shared' : 'personal'
  const pageUrl = new URL(entryPath.split('/').map(encodeURIComponent).join('/'), 'https://project.invalid/').href
  return `<script data-mobius-project-preview-runtime>
(() => {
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
      for (const listener of listeners.get(message.path) || []) listener(message.value);
    }
  });
  const storage = {
    get: path => call('get', path),
    set: (path, value) => call('set', path, value),
    delete: path => call('delete', path),
    list: (prefix = '') => call('list', prefix),
    subscribe(path, listener) {
      if (typeof listener !== 'function') return () => {};
      const group = listeners.get(path) || new Set();
      group.add(listener); listeners.set(path, group);
      return () => { group.delete(listener); if (!group.size) listeners.delete(path); };
    },
  };
  // A srcDoc page resolves links against the Möbius address around it, so an
  // ordinary "#menu" or "about.html" link would load Möbius inside the preview.
  // "#menu" scrolls instead, by replacing so the shell's Back is untouched;
  // "about.html" does nothing, since the frame holds only this page. Links with
  // their own scheme or host, and clicks the page handles, are left alone.
  const pageUrl = ${JSON.stringify(pageUrl)};
  // Compared decoded, since a link may spell "&" or "é" either way.
  const isThisPage = href => {
    try {
      const url = new URL(href, pageUrl);
      return !url.search && decodeURIComponent(url.pathname) === decodeURIComponent(new URL(pageUrl).pathname);
    } catch { return false; }
  };
  const isLink = node => node.matches?.('a[*|href], area[href]');
  // Controls the browser runs instead of following the link around them. It
  // does follow the link for plain buttons and text fields, so they stay out.
  const hasOwnAction = node => (node.form && ['submit', 'reset', 'image'].includes(node.type))
    || node.matches?.('input:is([type=checkbox], [type=radio], [type=file], [type=color]), details > summary:first-of-type')
    || (node.localName === 'label' && node.control && hasOwnAction(node.control));
  const keepLinkInside = event => {
    if (event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.composedPath().find(node => isLink(node) || hasOwnAction(node));
    if (!link || !isLink(link)) return;
    const href = (link.getAttribute('href') ?? link.getAttribute('xlink:href'))?.trim();
    if (href == null || /^([a-z][a-z0-9+.-]*:|[\\\\/]{2})/i.test(href)) return;
    event.preventDefault();
    const hash = href.indexOf('#');
    if (hash >= 0 && isThisPage(href.slice(0, hash))) location.replace('about:srcdoc' + href.slice(hash));
  };
  addEventListener('click', keepLinkInside);
  // Menus and dialogs often stop a click on its way up, so it never gets here.
  // A listener added now to each element on the way runs after the page's own
  // there, so the page can still cancel the click in any of them.
  addEventListener('click', event => {
    const done = new AbortController();
    const ifStopped = current => { if (current === event && event.cancelBubble) keepLinkInside(event); };
    for (const node of event.composedPath()) {
      for (const capture of [true, false]) node.addEventListener('click', ifStopped, { capture, signal: done.signal });
    }
    setTimeout(() => done.abort());
    // No later listener runs after stopImmediatePropagation(), and none can be
    // added to the window while it handles the click. A microtask still runs
    // before the browser follows the link.
    for (const stop of ['stopPropagation', 'stopImmediatePropagation']) {
      event[stop] = () => {
        Event.prototype[stop].call(event);
        if (stop === 'stopImmediatePropagation' || event.currentTarget === window) queueMicrotask(() => keepLinkInside(event));
      };
    }
  }, true);
  window.mobius = Object.freeze({ ...(window.mobius || {}), storage, preview: Object.freeze({ dataScope: '${scope}' }) });
  dispatchEvent(new CustomEvent('mobius:preview-ready'));
})();
</script>`
}

export function safeProjectHtmlDocument(source, dataScope = 'personal', entryPath = 'index.html') {
  const csp = `<meta http-equiv="Content-Security-Policy" content="${SAFE_PROJECT_PREVIEW_CSP}">`
  // Keep the policy ahead of every untrusted byte. Inserting it after a
  // literal <head> is not sufficient: malformed HTML can place a fetching
  // element before that tag, causing the parser to issue a request (and ignore
  // the now-late head) before it ever encounters the policy.
  return `${csp}${projectPreviewRuntime(dataScope, entryPath)}${String(source ?? '')}`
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
export async function assembleProjectHtmlPreview(source, entryPath, loadText, loadDataUri = null, dataScope = 'personal') {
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

  return safeProjectHtmlDocument(document, dataScope, entryPath)
}
