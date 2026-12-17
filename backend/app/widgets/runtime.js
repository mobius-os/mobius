/*
 * Möbius widget runtime, spec v1.
 *
 * The one implementation of the widget contract (spec-v1.schema.json beside
 * this file): it checks a spec, runs its script and expands layouts into a
 * render tree. The server's test run and the chat preview run this file, and
 * phone apps are meant to copy it with the schema and only draw the tree
 * `step` returns, so bindings, `each`, `grid`, limits and script semantics
 * cannot drift. (The first Android renderer still reads the format natively.)
 *
 * Isolation is the host's job: run this file in a context with no host
 * objects (a QuickJS or JavaScriptCore context, a JavaScriptEngine isolate, a
 * sandboxed frame, node:vm) and bound each call's time and memory (LIMITS).
 * Inside, a script sees only ECMAScript built-ins, with Date fixed to ctx.now
 * and Math.random seeded by ctx.seed, so a step is reproducible.
 *
 * Dependency-free ES2020 so every engine above can load it as a script; it
 * defines the global MobiusWidgetRuntime (and module.exports under CommonJS).
 *
 *   MobiusWidgetRuntime.check(spec)                    -> { ok, errors }
 *   MobiusWidgetRuntime.step(spec, state, action, ctx) -> { ok, state, tree, size, errors, warnings }
 *
 * Live data: a spec may name a server data source (spec.data). The host
 * fetches that source's latest value for the saved widget whenever it
 * refreshes (the chat preview: GET /api/widgets/<id>/data; a phone, with the
 * widget's data key: GET /api/widget-data/<id>), and passes it in as
 * ctx.data with ctx.dataAt (epoch ms it was computed). Both are null before
 * the first fetch and stay at the last value while offline, so a view must
 * read well without data. The script itself never reaches the network.
 *
 * step: state null runs init(ctx); an action runs reduce(state, action, ctx);
 * then view(state, ctx) feeds the layout for ctx.size. A failing init/reduce
 * keeps the previous state and reports the error; a failing view or an
 * expansion over a limit returns tree null, and the host keeps showing the
 * last good tree.
 */
(function (root) {
  'use strict'

  var VERSION = 1
  var SPEC = 'mobius-widget/1'
  var SIZE_ORDER = ['small', 'medium', 'large']

  var LIMITS = Object.freeze({
    specBytes: 65536,
    scriptChars: 32768,
    stateBytes: 16384,
    dataBytes: 16384,
    childrenPerContainer: 10,
    depth: 8,
    nodes: 200,
    textChars: 200,
    // Per size class: tappable elements and grid rows x columns.
    sizes: Object.freeze({
      small: Object.freeze({ taps: 16, gridRows: 4, gridCols: 4 }),
      medium: Object.freeze({ taps: 32, gridRows: 4, gridCols: 8 }),
      // An 8x8 board plus a few controls.
      large: Object.freeze({ taps: 72, gridRows: 8, gridCols: 8 }),
    }),
    // Enforced by the host around each call; listed here so every host uses the
    // same numbers. The server's test run allows a fifth of this (cli.js), so a
    // widget that passes there has room on a slow phone's interpreter.
    callMillis: 1000,
    callMemoryBytes: 16 * 1024 * 1024,
  })

  var COLORS = ['text', 'muted', 'accent', 'onAccent', 'surface', 'surfaceVariant', 'outline',
    'danger', 'success', 'warning', 'transparent']
  // What every renderer draws for each token, so a widget looks the same in
  // the chat preview and on any phone. spec.theme.accent replaces accent.
  var PALETTE = Object.freeze({
    light: Object.freeze({ text: '#1B1B1F', muted: '#5E6168', accent: '#3B5BDB', onAccent: '#FFFFFF',
      surface: '#F7F7FA', surfaceVariant: '#E3E5EC', outline: '#C4C7CF', danger: '#C62828',
      success: '#2E7D32', warning: '#B26A00', transparent: '#00000000' }),
    dark: Object.freeze({ text: '#E6E6EA', muted: '#A0A4AB', accent: '#8EA6FF', onAccent: '#0B1640',
      surface: '#1E1F23', surfaceVariant: '#2F3137', outline: '#4A4D55', danger: '#FF8A80',
      success: '#81C784', warning: '#FFB74D', transparent: '#00000000' }),
  })
  // Spacing tokens in dp, and text styles as [size sp, weight, monospace].
  var SPACING = Object.freeze({ none: 0, xs: 2, sm: 4, md: 8, lg: 12 })
  var TEXT = Object.freeze({ display: [34, 700, false], title: [18, 600, false], body: [14, 400, false],
    label: [13, 500, false], caption: [12, 400, false], mono: [14, 400, true] })
  var SPACES = ['none', 'xs', 'sm', 'md', 'lg']
  var TEXT_STYLES = ['display', 'title', 'body', 'label', 'caption', 'mono']
  var LINE_ALIGN = ['start', 'center', 'end']
  var BOX_ALIGN = ['topStart', 'top', 'topEnd', 'start', 'center', 'end', 'bottomStart', 'bottom', 'bottomEnd']
  var BUTTON_STYLES = ['filled', 'tonal', 'outline', 'plain', 'cell']
  var SHAPES = ['square', 'rounded', 'circle']

  var COMMON = ['type', 'if', 'padding', 'background', 'shape', 'fill']
  var TYPES = {
    column: ['children', 'each', 'template', 'gap', 'align', 'justify'],
    row: ['children', 'each', 'template', 'gap', 'align', 'justify'],
    box: ['children', 'align'],
    text: ['text', 'style', 'color', 'align', 'maxLines'],
    button: ['label', 'action', 'style', 'color', 'textColor', 'enabled'],
    progress: ['value', 'kind', 'color'],
    timer: ['target', 'direction', 'style', 'color', 'align'],
    spacer: ['size'],
    grid: ['cells', 'cell', 'gap'],
  }

  var BINDING_ONLY = /^\{\{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*)\s*\}\}$/
  var BINDING_ANY = /\{\{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*)\s*\}\}/g
  var ID = /^[a-z][a-z0-9-]{0,47}$/
  var ACTION_NAME = /^[A-Za-z][A-Za-z0-9_]{0,31}$/
  var ARG_NAME = /^[A-Za-z_][A-Za-z0-9_]{0,31}$/
  // A workspace path: one leading slash, then no spaces or backslashes, so it can't name another site (//host, /\host).
  var PATH = /^\/(?!\/)[^\s\\]{0,199}$/
  var HEX = /^#[0-9A-Fa-f]{6}$/
  var SOURCE = /^[a-z][a-z0-9-]{0,47}$/

  function isObject(v) { return v !== null && typeof v === 'object' && !Array.isArray(v) }
  function has(o, k) { return Object.prototype.hasOwnProperty.call(o, k) }
  function isBinding(v) { return typeof v === 'string' && BINDING_ONLY.test(v) }
  function utf8Length(text) {
    var n = 0
    for (var i = 0; i < text.length; i++) {
      var c = text.charCodeAt(i)
      if (c < 0x80) n += 1
      else if (c < 0x800) n += 2
      else if (c >= 0xd800 && c <= 0xdbff) { n += 4; i++ }
      else n += 3
    }
    return n
  }

  // ---------------------------------------------------------------- check

  function check(spec) {
    var errors = []
    var err = function (path, message) { errors.push({ path: path, message: message }) }
    if (!isObject(spec)) { err('', 'A spec is a JSON object.'); return { ok: false, errors: errors } }
    var json
    try { json = JSON.stringify(spec) } catch (e) { json = null }
    if (json == null) err('', 'The spec must be plain JSON.')
    else if (utf8Length(json) > LIMITS.specBytes) err('', 'The spec is over ' + LIMITS.specBytes + ' bytes.')
    var known = ['spec', 'id', 'title', 'description', 'layouts', 'script', 'refresh', 'open', 'theme', 'data']
    Object.keys(spec).forEach(function (k) { if (known.indexOf(k) < 0) err(k, 'Unknown field.') })
    if (spec.spec !== SPEC) err('spec', 'Must be "' + SPEC + '".')
    if (typeof spec.id !== 'string' || !ID.test(spec.id)) err('id', 'Lowercase letters, digits and dashes, starting with a letter, at most 48.')
    if (typeof spec.title !== 'string' || !spec.title.length || spec.title.length > 60) err('title', '1 to 60 characters.')
    if (has(spec, 'description') && (typeof spec.description !== 'string' || spec.description.length > 200)) err('description', 'At most 200 characters.')
    if (has(spec, 'script') && (typeof spec.script !== 'string' || spec.script.length > LIMITS.scriptChars)) err('script', 'Text of at most ' + LIMITS.scriptChars + ' characters.')
    if (has(spec, 'refresh') && ['none', 'hourly', 'daily'].indexOf(spec.refresh) < 0) err('refresh', 'none, hourly or daily.')
    if (has(spec, 'open') && (typeof spec.open !== 'string' || !PATH.test(spec.open))) err('open', 'A workspace path starting with /.')
    if (has(spec, 'theme')) {
      if (!isObject(spec.theme)) err('theme', 'An object.')
      else Object.keys(spec.theme).forEach(function (k) {
        if (k !== 'accent') err('theme.' + k, 'Unknown field.')
        else if (typeof spec.theme.accent !== 'string' || !HEX.test(spec.theme.accent)) err('theme.accent', 'A colour like #3366FF.')
      })
    }
    if (has(spec, 'data')) checkData(spec, err)
    if (!isObject(spec.layouts) || !Object.keys(spec.layouts).length) err('layouts', 'At least one of small, medium, large.')
    else Object.keys(spec.layouts).forEach(function (size) {
      if (SIZE_ORDER.indexOf(size) < 0) err('layouts.' + size, 'Unknown size; use small, medium or large.')
      else checkNode(spec.layouts[size], 'layouts.' + size, 1, err)
    })
    return { ok: errors.length === 0, errors: errors }
  }

  function checkData(spec, err) {
    var data = spec.data
    if (!isObject(data)) { err('data', 'An object: {source, params}.'); return }
    Object.keys(data).forEach(function (k) { if (k !== 'source' && k !== 'params') err('data.' + k, 'Unknown field.') })
    if (typeof data.source !== 'string' || !SOURCE.test(data.source)) err('data.source', 'The name of a data source, like agent-usage.')
    if (has(data, 'params')) {
      if (!isObject(data.params)) err('data.params', 'An object.')
      else {
        var keys = Object.keys(data.params)
        if (keys.length > 8) err('data.params', 'At most 8 parameters.')
        keys.forEach(function (k) {
          var v = data.params[k]
          if (!ARG_NAME.test(k)) err('data.params.' + k, 'Not a valid parameter name.')
          if (['string', 'number', 'boolean'].indexOf(typeof v) < 0 || (typeof v === 'string' && v.length > 100)) err('data.params.' + k, 'Text (at most 100 characters), a number or true/false.')
        })
      }
    }
    // Hosts fetch data when they refresh, so a widget that never refreshes would never update.
    if (spec.refresh !== 'hourly' && spec.refresh !== 'daily') err('refresh', 'A widget with data refreshes hourly or daily, which is when its data is fetched again.')
  }

  function checkEnum(node, key, values, path, err) {
    if (has(node, key) && values.indexOf(node[key]) < 0) err(path + '.' + key, 'One of ' + values.join(', ') + '.')
  }
  function checkColor(node, key, path, err) {
    if (has(node, key) && COLORS.indexOf(node[key]) < 0 && !isBinding(node[key])) err(path + '.' + key, 'A colour token (' + COLORS.join(', ') + ') or a {{binding}}.')
  }
  function checkFlag(node, key, path, err) {
    if (has(node, key) && typeof node[key] !== 'boolean' && !isBinding(node[key])) err(path + '.' + key, 'true, false or a {{binding}}.')
  }
  function checkText(node, key, path, err, required) {
    if (!has(node, key)) { if (required) err(path + '.' + key, 'Required.'); return }
    if (typeof node[key] !== 'string' || node[key].length > 400) err(path + '.' + key, 'Text of at most 400 characters.')
  }

  function checkNode(node, path, depth, err) {
    if (!isObject(node)) { err(path, 'A layout node is an object with a type.'); return }
    if (depth > LIMITS.depth) { err(path, 'Layouts nest at most ' + LIMITS.depth + ' deep.'); return }
    var allowed = TYPES[node.type]
    if (!allowed) { err(path + '.type', 'One of ' + Object.keys(TYPES).join(', ') + '.'); return }
    Object.keys(node).forEach(function (k) {
      if (COMMON.indexOf(k) < 0 && allowed.indexOf(k) < 0) err(path + '.' + k, 'Not a field of ' + node.type + '.')
    })
    checkFlag(node, 'if', path, err)
    checkEnum(node, 'padding', SPACES, path, err)
    checkColor(node, 'background', path, err)
    checkEnum(node, 'shape', SHAPES, path, err)
    if (has(node, 'fill') && typeof node.fill !== 'boolean') err(path + '.fill', 'true or false.')
    var t = node.type
    if (t === 'column' || t === 'row' || t === 'box') {
      var repeats = t !== 'box' && (has(node, 'each') || has(node, 'template'))
      if (repeats) {
        if (has(node, 'children')) err(path, 'Use children or each with template, not both.')
        if (!isBinding(node.each)) err(path + '.each', 'A {{binding}} to an array.')
        checkNode(node.template, path + '.template', depth + 1, err)
      } else if (!Array.isArray(node.children)) err(path + '.children', 'An array of nodes.')
      else {
        if (node.children.length > LIMITS.childrenPerContainer) err(path + '.children', 'At most ' + LIMITS.childrenPerContainer + ' children.')
        node.children.forEach(function (c, i) { checkNode(c, path + '.children.' + i, depth + 1, err) })
      }
      if (t === 'box') checkEnum(node, 'align', BOX_ALIGN, path, err)
      else {
        checkEnum(node, 'gap', SPACES, path, err)
        checkEnum(node, 'align', LINE_ALIGN, path, err)
        checkEnum(node, 'justify', LINE_ALIGN, path, err)
      }
    } else if (t === 'text') {
      checkText(node, 'text', path, err, true)
      checkEnum(node, 'style', TEXT_STYLES, path, err)
      checkColor(node, 'color', path, err)
      checkEnum(node, 'align', LINE_ALIGN, path, err)
      if (has(node, 'maxLines') && !(Number.isInteger(node.maxLines) && node.maxLines >= 1 && node.maxLines <= 6)) err(path + '.maxLines', 'A whole number from 1 to 6.')
    } else if (t === 'button') {
      checkText(node, 'label', path, err, true)
      checkAction(node.action, path + '.action', err)
      checkEnum(node, 'style', BUTTON_STYLES, path, err)
      checkColor(node, 'color', path, err)
      checkColor(node, 'textColor', path, err)
      checkFlag(node, 'enabled', path, err)
    } else if (t === 'progress') {
      var v = node.value
      if (!(typeof v === 'number' && v >= 0 && v <= 1) && !isBinding(v)) err(path + '.value', 'A number from 0 to 1 or a {{binding}}.')
      checkEnum(node, 'kind', ['linear', 'circular'], path, err)
      checkColor(node, 'color', path, err)
    } else if (t === 'timer') {
      if (!(typeof node.target === 'number' && isFinite(node.target)) && !isBinding(node.target)) err(path + '.target', 'Epoch milliseconds or a {{binding}}.')
      checkEnum(node, 'direction', ['down', 'up'], path, err)
      checkEnum(node, 'style', TEXT_STYLES, path, err)
      checkColor(node, 'color', path, err)
      checkEnum(node, 'align', LINE_ALIGN, path, err)
    } else if (t === 'spacer') {
      checkEnum(node, 'size', SPACES, path, err)
    } else if (t === 'grid') {
      if (!isBinding(node.cells)) err(path + '.cells', 'A {{binding}} to an array of rows.')
      checkNode(node.cell, path + '.cell', depth + 2, err)
      checkEnum(node, 'gap', SPACES, path, err)
    }
  }

  function checkAction(action, path, err) {
    if (!isObject(action)) { err(path, 'Required: {name, args} or {open}.'); return }
    if (has(action, 'open')) {
      if (Object.keys(action).length !== 1) err(path, 'An open action has only open.')
      if (!(typeof action.open === 'string' && PATH.test(action.open)) && !isBinding(action.open)) err(path + '.open', 'A workspace path starting with / or a {{binding}}.')
      return
    }
    Object.keys(action).forEach(function (k) { if (k !== 'name' && k !== 'args') err(path + '.' + k, 'Unknown field.') })
    if (typeof action.name !== 'string' || !ACTION_NAME.test(action.name)) err(path + '.name', 'A name like reveal or tap_cell.')
    if (has(action, 'args')) {
      if (!isObject(action.args)) err(path + '.args', 'An object.')
      else {
        var keys = Object.keys(action.args)
        if (keys.length > 8) err(path + '.args', 'At most 8 arguments.')
        keys.forEach(function (k) {
          var v = action.args[k]
          if (!ARG_NAME.test(k)) err(path + '.args.' + k, 'Not a valid argument name.')
          if (v !== null && ['string', 'number', 'boolean'].indexOf(typeof v) < 0) err(path + '.args.' + k, 'Text, a number, true/false, null or a {{binding}}.')
        })
      }
    }
  }

  // ------------------------------------------------------------- script

  function mulberry32(seed) {
    var a = seed >>> 0
    return function () {
      a = (a + 0x6d2b79f5) >>> 0
      var t = a
      t = Math.imul(t ^ (t >>> 15), t | 1)
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296
    }
  }

  // Date with "now" fixed to ctx.now. Explicit dates (new Date(y, m, d),
  // Date.UTC, parsing) behave as usual.
  function fixedDate(now) {
    var RealDate = Date
    function FixedDate() {
      var args = Array.prototype.slice.call(arguments)
      if (!(this instanceof FixedDate)) return new RealDate(now).toString()
      return args.length ? new (Function.prototype.bind.apply(RealDate, [null].concat(args)))() : new RealDate(now)
    }
    FixedDate.prototype = RealDate.prototype
    FixedDate.now = function () { return now }
    FixedDate.UTC = RealDate.UTC
    FixedDate.parse = RealDate.parse
    return FixedDate
  }

  function seededMath(seed) {
    var m = Object.create(Math)
    m.random = mulberry32(seed)
    return Object.freeze(m)
  }

  function loadScript(source, ctx) {
    var empty = { init: null, reduce: null, view: null }
    if (!source) return empty
    // Shadow the names a host might expose; a host still provides the real isolation.
    var shadow = ['globalThis', 'window', 'self', 'global', 'process', 'require', 'module', 'exports',
      'fetch', 'XMLHttpRequest', 'WebSocket', 'importScripts', 'postMessage', 'setTimeout', 'setInterval',
      'queueMicrotask', 'MobiusWidgetRuntime']
    var factory = new Function('Date', 'Math', shadow.join(','),
      '"use strict";\n' + source + '\n;return {' +
      'init: typeof init === "function" ? init : null,' +
      'reduce: typeof reduce === "function" ? reduce : null,' +
      'view: typeof view === "function" ? view : null};')
    return factory(fixedDate(ctx.now), seededMath(ctx.seed))
  }

  function asJsonState(value, label) {
    if (value === undefined) throw new Error(label + ' returned nothing.')
    var json = JSON.stringify(value)
    if (json === undefined) throw new Error(label + ' returned a value that is not JSON.')
    if (utf8Length(json) > LIMITS.stateBytes) throw new Error('State is over ' + LIMITS.stateBytes + ' bytes.')
    return JSON.parse(json)
  }

  function describe(e) { return e && e.message ? String(e.message) : String(e) }

  // --------------------------------------------------------------- step

  function deepFreeze(value) {
    if (value !== null && typeof value === 'object') {
      Object.keys(value).forEach(function (k) { deepFreeze(value[k]) })
      Object.freeze(value)
    }
    return value
  }

  // ctx.data as a private frozen JSON copy, so a script can't change what the
  // next call sees. Throws when it is not JSON or too large.
  function dataOf(value) {
    if (value === undefined || value === null) return null
    var json = JSON.stringify(value)
    if (json === undefined) throw new Error('ctx.data is not JSON.')
    if (utf8Length(json) > LIMITS.dataBytes) throw new Error('ctx.data is over ' + LIMITS.dataBytes + ' bytes.')
    return deepFreeze(JSON.parse(json))
  }

  function normalizeCtx(ctx) {
    ctx = isObject(ctx) ? ctx : {}
    var now = typeof ctx.now === 'number' && isFinite(ctx.now) ? ctx.now : 0
    var tzOffset = typeof ctx.tzOffset === 'number' && isFinite(ctx.tzOffset) ? ctx.tzOffset : 0
    var local = new Date(now + tzOffset * 60000)
    var today = typeof ctx.today === 'string' ? ctx.today : local.toISOString().slice(0, 10)
    return Object.freeze({
      now: now,
      tzOffset: tzOffset,
      today: today,
      size: SIZE_ORDER.indexOf(ctx.size) >= 0 ? ctx.size : 'medium',
      seed: typeof ctx.seed === 'number' && isFinite(ctx.seed) ? ctx.seed >>> 0 : 1,
      platform: typeof ctx.platform === 'string' ? ctx.platform : 'unknown',
      data: dataOf(ctx.data),
      dataAt: typeof ctx.dataAt === 'number' && isFinite(ctx.dataAt) && ctx.data != null ? ctx.dataAt : null,
    })
  }

  function layoutSize(spec, size) {
    var i = SIZE_ORDER.indexOf(size)
    for (var down = i; down >= 0; down--) if (spec.layouts[SIZE_ORDER[down]]) return SIZE_ORDER[down]
    for (var up = i + 1; up < SIZE_ORDER.length; up++) if (spec.layouts[SIZE_ORDER[up]]) return SIZE_ORDER[up]
    return null
  }

  function step(spec, state, action, ctx) {
    var result = { ok: false, state: state === undefined ? null : state, tree: null, size: null, errors: [], warnings: [] }
    var checked = check(spec)
    if (!checked.ok) { result.errors = checked.errors; return result }
    try { ctx = normalizeCtx(ctx) } catch (e) {
      result.errors.push({ path: 'data', message: describe(e) })
      return result
    }
    var script
    try { script = loadScript(spec.script, ctx) } catch (e) {
      result.errors.push({ path: 'script', message: 'The script does not load: ' + describe(e) })
      return result
    }
    if (state === null || state === undefined) {
      try { result.state = script.init ? asJsonState(script.init(ctx), 'init') : {} } catch (e) {
        result.errors.push({ path: 'script.init', message: describe(e) })
        return result
      }
    }
    if (action != null) {
      var act = normalizeAction(action)
      if (!act) result.errors.push({ path: 'action', message: 'An action is {name, args}.' })
      else if (script.reduce) {
        try {
          var next = script.reduce(result.state, act, ctx)
          if (next !== undefined) result.state = asJsonState(next, 'reduce')
        } catch (e) {
          result.errors.push({ path: 'script.reduce', message: describe(e) })
        }
      }
    }
    var values
    try {
      values = script.view ? script.view(result.state, ctx) : result.state
      values = values === undefined ? {} : JSON.parse(JSON.stringify(values))
    } catch (e) {
      result.errors.push({ path: 'script.view', message: describe(e) })
      return result
    }
    var size = layoutSize(spec, ctx.size)
    result.size = size
    var limits = LIMITS.sizes[ctx.size]
    var counter = { nodes: 0, taps: 0 }
    var root
    try {
      root = expand(spec.layouts[size], isObject(values) ? values : {}, 'layouts.' + size, limits, counter, result.warnings)
    } catch (e) {
      result.errors.push({ path: e.path || 'layouts.' + size, message: describe(e) })
      return result
    }
    result.tree = root || { type: 'column', children: [] }
    result.ok = result.errors.length === 0
    return result
  }

  function normalizeAction(action) {
    if (!isObject(action) || typeof action.name !== 'string' || !ACTION_NAME.test(action.name)) return null
    var args = isObject(action.args) ? JSON.parse(JSON.stringify(action.args)) : {}
    return Object.freeze({ name: action.name, args: Object.freeze(args) })
  }

  // ------------------------------------------------------------- expand

  function LimitError(path, message) { var e = new Error(message); e.path = path; return e }

  function lookup(scope, dotted) {
    var parts = dotted.split('.')
    var v = scope
    for (var i = 0; i < parts.length; i++) {
      if (v === null || v === undefined) return undefined
      if (typeof v !== 'object') return undefined
      v = has(v, parts[i]) ? v[parts[i]] : undefined
    }
    return v
  }

  function resolveValue(value, scope) {
    if (typeof value !== 'string') return value
    var whole = BINDING_ONLY.exec(value)
    if (whole) return lookup(scope, whole[1])
    return value
  }

  function textOf(value) {
    if (value === null || value === undefined) return ''
    if (typeof value === 'object') return JSON.stringify(value)
    return String(value)
  }

  function interpolate(template, scope, warnings, path) {
    var text = String(template).replace(BINDING_ANY, function (_, p) { return textOf(lookup(scope, p)) })
    if (text.length > LIMITS.textChars) {
      warnings.push({ path: path, message: 'Text cut to ' + LIMITS.textChars + ' characters.' })
      text = text.slice(0, LIMITS.textChars)
    }
    return text
  }

  function truthy(value) { return !(value === false || value === null || value === undefined || value === 0 || value === '' || (typeof value === 'number' && isNaN(value))) }

  function token(value, scope, allowed, fallback) {
    var v = resolveValue(value, scope)
    return allowed.indexOf(v) >= 0 ? v : fallback
  }

  function expand(node, scope, path, limits, counter, warnings) {
    if (has(node, 'if') && !truthy(resolveValue(node['if'], scope))) return null
    if (++counter.nodes > LIMITS.nodes) throw LimitError(path, 'More than ' + LIMITS.nodes + ' nodes after expansion.')
    var out = { type: node.type }
    if (has(node, 'padding')) out.padding = node.padding
    if (has(node, 'background')) { var bg = token(node.background, scope, COLORS, null); if (bg) out.background = bg }
    if (has(node, 'shape')) out.shape = node.shape
    if (node.fill === true) out.fill = true
    var t = node.type
    if (t === 'column' || t === 'row' || t === 'box') {
      var kids = []
      if (has(node, 'each')) {
        var list = resolveValue(node.each, scope)
        if (!Array.isArray(list)) list = []
        if (list.length > LIMITS.childrenPerContainer) throw LimitError(path + '.each', 'each repeats ' + list.length + ' times; at most ' + LIMITS.childrenPerContainer + '.')
        list.forEach(function (item, index) {
          var child = expand(node.template, extend(scope, { item: item, index: index }), path + '.template', limits, counter, warnings)
          if (child) kids.push(child)
        })
      } else {
        node.children.forEach(function (c, i) {
          var child = expand(c, scope, path + '.children.' + i, limits, counter, warnings)
          if (child) kids.push(child)
        })
      }
      out.children = kids
      ;['gap', 'align', 'justify'].forEach(function (k) { if (has(node, k)) out[k] = node[k] })
    } else if (t === 'text') {
      out.text = interpolate(node.text, scope, warnings, path + '.text')
      out.style = node.style || 'body'
      out.color = token(node.color, scope, COLORS, 'text')
      out.align = node.align || 'start'
      if (has(node, 'maxLines')) out.maxLines = node.maxLines
    } else if (t === 'button') {
      out.label = interpolate(node.label, scope, warnings, path + '.label')
      out.style = node.style || 'filled'
      var enabled = has(node, 'enabled') ? truthy(resolveValue(node.enabled, scope)) : true
      out.enabled = enabled
      var defaults = out.style === 'filled' ? ['accent', 'onAccent'] : out.style === 'cell' ? ['surfaceVariant', 'text'] : out.style === 'tonal' ? ['surfaceVariant', 'accent'] : ['transparent', 'accent']
      out.color = token(node.color, scope, COLORS, defaults[0])
      out.textColor = token(node.textColor, scope, COLORS, defaults[1])
      if (enabled) {
        if (++counter.taps > limits.taps) throw LimitError(path, 'More than ' + limits.taps + ' tappable elements for this widget size.')
        out.action = expandAction(node.action, scope, path + '.action')
      }
    } else if (t === 'progress') {
      var pv = Number(resolveValue(node.value, scope))
      out.value = isFinite(pv) ? Math.max(0, Math.min(1, pv)) : 0
      out.kind = node.kind || 'linear'
      out.color = token(node.color, scope, COLORS, 'accent')
    } else if (t === 'timer') {
      var target = Number(resolveValue(node.target, scope))
      out.target = isFinite(target) ? target : 0
      out.direction = node.direction || 'down'
      out.style = node.style || 'display'
      out.color = token(node.color, scope, COLORS, 'text')
      out.align = node.align || 'start'
    } else if (t === 'spacer') {
      if (has(node, 'size')) out.size = node.size
      else if (!out.fill) out.size = 'sm'
    } else if (t === 'grid') {
      var rows = resolveValue(node.cells, scope)
      if (!Array.isArray(rows)) rows = []
      if (rows.length > limits.gridRows) throw LimitError(path + '.cells', rows.length + ' rows; at most ' + limits.gridRows + ' for this widget size.')
      // A grid is drawn as a column of equal rows of equal cells, so renderers
      // need no grid primitive. `grid: true` on the column and its rows means
      // their children also stretch across the cross axis.
      out.type = 'column'
      out.grid = true
      out.children = []
      if (has(node, 'gap')) out.gap = node.gap
      rows.forEach(function (cols, r) {
        if (!Array.isArray(cols)) cols = []
        if (cols.length > limits.gridCols) throw LimitError(path + '.cells', cols.length + ' columns; at most ' + limits.gridCols + ' for this widget size.')
        if (++counter.nodes > LIMITS.nodes) throw LimitError(path, 'More than ' + LIMITS.nodes + ' nodes after expansion.')
        var rowNode = { type: 'row', fill: true, grid: true, children: [] }
        if (has(node, 'gap')) rowNode.gap = node.gap
        cols.forEach(function (cell, c) {
          var drawn = expand(node.cell, extend(scope, { cell: cell, row: r, col: c }), path + '.cell', limits, counter, warnings)
          if (drawn) { drawn.fill = true; rowNode.children.push(drawn) }
        })
        out.children.push(rowNode)
      })
    }
    return out
  }

  function expandAction(action, scope, path) {
    if (has(action, 'open')) {
      var target = resolveValue(action.open, scope)
      if (typeof target !== 'string' || !PATH.test(target)) throw LimitError(path + '.open', 'The bound path is not a workspace path.')
      return { open: target }
    }
    var args = {}
    if (isObject(action.args)) Object.keys(action.args).forEach(function (k) {
      var v = resolveValue(action.args[k], scope)
      if (typeof v === 'string' && !BINDING_ONLY.test(action.args[k])) v = interpolate(v, scope, [], path)
      args[k] = v === undefined ? null : JSON.parse(JSON.stringify(v))
    })
    return { name: action.name, args: args }
  }

  function extend(scope, extra) {
    var s = {}
    Object.keys(scope).forEach(function (k) { s[k] = scope[k] })
    Object.keys(extra).forEach(function (k) { s[k] = extra[k] })
    return s
  }

  var api = Object.freeze({ VERSION: VERSION, SPEC: SPEC, LIMITS: LIMITS, COLORS: COLORS, PALETTE: PALETTE,
    SPACING: SPACING, TEXT: TEXT, check: check, step: step })
  if (typeof module === 'object' && module && module.exports) module.exports = api
  root.MobiusWidgetRuntime = api
})(typeof globalThis !== 'undefined' ? globalThis : this)
