import test from 'node:test'
import assert from 'node:assert/strict'

import {
  assembleProjectHtmlPreview,
  projectPreviewSandbox,
  safeProjectHtmlDocument,
} from '../projectPreview.js'

test('project HTML preview injects a deny-by-default CSP into the document head', () => {
  const result = safeProjectHtmlDocument('<html><head><title>Site</title></head><body /></html>')
  assert.match(result, /^<meta http-equiv="Content-Security-Policy"/)
  assert.match(result, /default-src 'none'/)
  assert.match(result, /form-action 'none'/)
  assert.match(result, /base-uri 'none'/)
  assert.match(result, /script-src 'unsafe-inline'/)
  assert.match(result, /data-mobius-project-preview-runtime/)
  assert.match(result, /dataScope: 'personal'/)
  assert.match(result, /mobius:project-preview-storage-connected/)
  assert.doesNotMatch(result, /setInterval\(post, 100\)/)
  assert.match(result, /Personal preview data did not connect/)
})

test('project preview policy precedes resources placed before a malformed head', () => {
  const remoteImage = '<img src="https://tracker.invalid/pixel"><head><title>Late head</title>'
  const result = safeProjectHtmlDocument(remoteImage)

  assert.equal(result.indexOf('Content-Security-Policy') < result.indexOf(remoteImage), true)
  assert.match(result, /^<meta http-equiv="Content-Security-Policy"/)
})

test('project HTML preview runs scripts without granting origin or navigation access', () => {
  assert.equal(projectPreviewSandbox(), 'allow-scripts')
})

test('shared app preview exposes the same storage surface with a truthful scope', () => {
  const result = safeProjectHtmlDocument('<main>Shared</main>', 'shared')
  assert.match(result, /dataScope: 'shared'/)
  assert.doesNotMatch(result, /dataScope: 'personal'/)
  assert.match(result, /Shared app data did not connect/)
  assert.doesNotMatch(result, /Personal preview data did not connect/)
})

test('project HTML preview inlines local CSS and JavaScript into its isolated document', async () => {
  const files = new Map([
    ['site/style.css', 'body { color: rebeccapurple; }'],
    ['site/app.js', 'document.body.dataset.ready = "yes"'],
  ])
  const result = await assembleProjectHtmlPreview(
    '<link rel="stylesheet" href="./style.css"><script src="./app.js"></script>',
    'site/index.html',
    async path => {
      if (!files.has(path)) throw new Error('missing')
      return files.get(path)
    },
  )
  assert.match(result, /data-project-file="site\/style.css"/)
  assert.match(result, /color: rebeccapurple/)
  assert.match(result, /data-project-file="site\/app.js"/)
  assert.match(result, /dataset.ready/)
})

test('project HTML preview keeps JavaScript replacement tokens literal', async () => {
  const result = await assembleProjectHtmlPreview(
    '<script src="app.js"></script>',
    'index.html',
    async path => {
      assert.equal(path, 'app.js')
      return 'const replacementTokens = "$& $` $\'"; window.previewReady = true'
    },
  )

  assert.match(result, /replacementTokens = "\$& \$` \$'"/)
  assert.equal((result.match(/<script src="app\.js"><\/script>/g) || []).length, 0)
  assert.match(result, /window\.previewReady = true/)
})

test('project HTML preview keeps module and defer scripts running after parsing, in order', async () => {
  const files = new Map([
    ['mod.js', 'window.lib = "ready"'],
    ['use.js', 'var used = window.lib'],
    ['app.js', 'document.getElementById("app").textContent = "</script>"'],
    ['now.js', 'window.now = true'],
    ['late.js', 'window.late = true'],
  ])
  const result = await assembleProjectHtmlPreview(
    '<!doctype html><html><head>'
    + '<script type="module" src="mod.js"></script>'
    + '<script defer src="use.js"></script>'
    + '<script src="app.js" defer></script>'
    + '<script type="Text/JavaScript" defer src="late.js"></script>'
    + '<script src="now.js"></script>'
    + '</head><body><div id="app"></div></body></html>',
    'index.html',
    async path => files.get(path),
  )
  const page = result.slice(result.indexOf('<!doctype html>'))
  const deferred = (path, source) => `<script type="module" data-project-file="${path}">`
    + `{const s=document.createElement('script');s.textContent=${source};document.body.append(s)}</script>`

  // An inline module script is deferred by the browser, so keeping its type is
  // enough. An inline classic script ignores defer, so a deferred one becomes
  // an inline module in its place: it runs after parsing, in document order
  // with the real modules, and appends the classic script it carries.
  assert.equal(
    page,
    '<!doctype html><html><head>'
    + '<script type="module" data-project-file="mod.js">window.lib = "ready"</script>'
    + deferred('use.js', '"var used = window.lib"')
    + deferred('app.js', '"document.getElementById(\\"app\\").textContent = \\"<\\/script>\\""')
    + deferred('late.js', '"window.late = true"')
    + '<script data-project-file="now.js">window.now = true</script>'
    + '</head><body><div id="app"></div></body></html>',
  )
  // The carried classic script is the file's exact source.
  const wrapper = /data-project-file="app\.js">([\s\S]*?)<\/script>/.exec(page)[1]
  const appended = []
  new Function('document', wrapper)({
    createElement: () => ({}),
    body: { append: element => appended.push(element) },
  })
  assert.equal(appended[0].textContent, files.get('app.js'))
})

test('project HTML preview runs only one script of a module/nomodule pair', async () => {
  const files = new Map([
    ['app.js', 'window.ran = "module"'],
    ['app-legacy.js', 'window.ran = "legacy"'],
  ])
  const result = await assembleProjectHtmlPreview(
    '<script type="module" src="app.js"></script>'
    + '<script nomodule defer src="app-legacy.js"></script>',
    'index.html',
    async path => files.get(path),
  )

  // A browser that runs modules skips an inline nomodule script, so the legacy
  // bundle keeps that attribute and is never turned into a deferred module.
  assert.match(result, /<script type="module" data-project-file="app\.js">window\.ran = "module"<\/script>/)
  assert.match(result, /<script nomodule data-project-file="app-legacy\.js">window\.ran = "legacy"<\/script>/)
})

test('project HTML preview leaves remote dependencies blocked by CSP', async () => {
  const result = await assembleProjectHtmlPreview(
    '<script src="https://tracker.invalid/x.js"></script>',
    'index.html',
    async () => { throw new Error('must not fetch') },
  )
  assert.match(result, /https:\/\/tracker.invalid\/x.js/)
  assert.match(result, /default-src 'none'/)
})

test('project HTML preview inlines local images and CSS url() as data URIs', async () => {
  const assets = new Map([
    ['site/logo.png', 'data:image/png;base64,AAAA'],
    ['site/bg.jpg', 'data:image/jpeg;base64,BBBB'],
  ])
  const result = await assembleProjectHtmlPreview(
    '<style>.hero{background:url("./bg.jpg")}</style><img src="./logo.png">',
    'site/index.html',
    async () => { throw new Error('no text deps') },
    async path => {
      if (!assets.has(path)) throw new Error('missing')
      return assets.get(path)
    },
  )
  assert.match(result, /<img src="data:image\/png;base64,AAAA">/)
  assert.match(result, /url\(data:image\/jpeg;base64,BBBB\)/)
})

test('project preview resolves each stylesheet URL from its own source directory', async () => {
  const stylesheets = new Map([
    ['site/one/theme.css', '.one{background:url("./badge.png")} .abs{background:url("/badge.png")}'],
    ['site/two/theme.css', '.two{background:url("./badge.png")} .missing{background:url("./missing.png")}'],
  ])
  const assets = new Map([
    ['site/badge.png', 'data:image/png;base64,AAAA'],
    ['site/missing.png', 'data:image/png;base64,BBBB'],
    ['site/one/badge.png', 'data:image/png;base64,CCCC'],
    ['site/two/badge.png', 'data:image/png;base64,DDDD'],
  ])
  const fetched = []
  const result = await assembleProjectHtmlPreview(
    '<style>.inline{background:url("./badge.png")}</style>'
      + '<link rel="stylesheet" href="one/theme.css"><link rel="stylesheet" href="two/theme.css">',
    'site/index.html',
    async path => stylesheets.get(path),
    async path => {
      fetched.push(path)
      if (!assets.has(path)) throw new Error('missing')
      return assets.get(path)
    },
  )
  assert.ok(result.includes('.inline{background:url(data:image/png;base64,AAAA)}'))
  assert.ok(result.includes('.one{background:url(data:image/png;base64,CCCC)}'))
  assert.ok(result.includes('.two{background:url(data:image/png;base64,DDDD)}'))
  assert.ok(result.includes('.missing{background:url("./missing.png")}'))
  assert.ok(result.includes('.abs{background:url("/badge.png")}'))
  assert.deepEqual(fetched.sort(), [
    'site/badge.png', 'site/one/badge.png', 'site/two/badge.png', 'site/two/missing.png',
  ])
})

test('project HTML preview leaves remote images untouched (CSP-blocked)', async () => {
  const result = await assembleProjectHtmlPreview(
    '<img src="https://tracker.invalid/pixel.gif">',
    'index.html',
    async () => { throw new Error('no text deps') },
    async () => { throw new Error('must not fetch remote') },
  )
  assert.match(result, /https:\/\/tracker.invalid\/pixel.gif/)
})

test('project HTML preview without a data loader keeps local images as-is', async () => {
  const result = await assembleProjectHtmlPreview(
    '<img src="./logo.png">',
    'site/index.html',
    async () => { throw new Error('no text deps') },
  )
  assert.match(result, /<img src="\.\/logo.png">/)
})

test('inherited theme updates as text from the parent without widening preview permissions', async () => {
  const { runInNewContext } = await import('node:vm')
  const html = safeProjectHtmlDocument('<meta name="mobius-theme" content="inherit">')
  const script = html.match(/<script data-mobius-project-preview-runtime>([\s\S]*?)<\/script>/)[1]
  const parent = {}
  const listeners = new Map()
  const elements = new Map()
  const document = {
    getElementById: id => elements.get(id),
    createElement: () => ({}),
    head: { prepend: style => elements.set(style.id, style) },
    documentElement: { dataset: {}, style: {} },
  }
  const window = {}
  runInNewContext(script, {
    parent, document, window, Map, Promise, setTimeout, clearTimeout,
    addEventListener: (type, fn) => listeners.set(type, fn),
    dispatchEvent() {}, CustomEvent: class {},
  })
  const css = ':root { --bg: #eee; } /* </style><script>untrusted</script> */'
  const message = { type: 'mobius:project-theme', theme: { css, mode: 'light' } }
  listeners.get('message')({ source: {}, data: message })
  assert.equal(elements.size, 0)
  listeners.get('message')({ source: parent, data: message })
  assert.equal(elements.size, 1)
  assert.ok(elements.get('mobius-inherited-project-theme').textContent.startsWith(css))
  assert.equal(document.documentElement.dataset.theme, 'light')
  listeners.get('message')({ source: parent, data: { ...message, theme: { css: ':root { --bg: #111; }', mode: 'dark' } } })
  assert.equal(elements.size, 1)
  assert.equal(document.documentElement.style.colorScheme, 'dark')
  assert.equal(window.mobius.signal, undefined)
  assert.equal(projectPreviewSandbox(), 'allow-scripts')
  assert.match(html, /default-src 'none'/)
})

test('saved values are embedded for a synchronous first read and cannot break out of the script', () => {
  const result = safeProjectHtmlDocument('<p>game</p>', 'personal', { saves: { level: 2, note: '</script><img src=x>' } })
  assert.match(result, /const cache = \{"saves":\{"level":2,"note":"\\u003c\/script>\\u003cimg src=x>"\}\};/)
  assert.match(result, /peek: path =>/)
  assert.equal(result.split('</script>').length, 2)
})
