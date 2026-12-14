// Run one real component's own hooks without a DOM renderer.
//
// The frontend unit suite has no DOM (no jsdom). For a component whose
// behaviour lives in its effects and handlers (a message listener, a confirm
// before leaving), a test loads it through Vite with `shimHooksFor`: its
// `react` import becomes react-hook-shim.mjs (and `@tanstack/react-query`
// react-query-shim.mjs), and the few modules it names are replaced by stand-ins
// only for that component. `renderHook(() => withRefs(Component(props)))` then
// renders it as React would commit it: refs attached, then effects run, and
// every state update renders again. The returned element tree is read with
// `elementsOf`; child components are not rendered, so their props are what
// the component handed them.
import { fileURLToPath } from 'node:url'

export const HOOK_SHIM = '/src/components/ChatView/hooks/__tests__/react-hook-shim.mjs'
export const QUERY_SHIM = '/src/lib/__tests__/react-query-shim.mjs'

const shimFile = path => fileURLToPath(new URL(`../..${path.slice('/src'.length)}`, import.meta.url))

// `modules`: { '/components/X/X.jsx': { '../Y/Y.jsx': 'export default …' } }.
// A key may carry a query ('/components/X/X.jsx?hooks') so the same file can
// also be loaded plainly, with real React, under its own path.
export function shimHooksFor(modules) {
  const entries = Object.entries(modules)
  return {
    name: 'component-hooks-shim',
    enforce: 'pre',
    // Vite resolves a bare package import for server rendering outside the
    // plugin pipeline, so the two packages are renamed in the source itself.
    transform(code, id) {
      if (!entries.some(([path]) => id.endsWith(path))) return null
      return code
        .replace(/(from\s*)(['"])react\2/g, `$1${JSON.stringify(shimFile(HOOK_SHIM))}`)
        .replace(/(from\s*)(['"])@tanstack\/react-query\2/g, `$1${JSON.stringify(shimFile(QUERY_SHIM))}`)
    },
    resolveId(id, importer) {
      const match = importer && entries.find(([path]) => importer.endsWith(path))
      if (!match || !Object.hasOwn(match[1], id)) return null
      return `\0component-hooks-stub:${match[0]}:${id}`
    },
    load(id) {
      if (!id.startsWith('\0component-hooks-stub:')) return null
      const rest = id.slice('\0component-hooks-stub:'.length)
      const [path] = entries.find(([key]) => rest.startsWith(`${key}:`))
      return modules[path][rest.slice(path.length + 1)]
    },
  }
}

// Every element in a rendered tree, depth first (child components unrendered).
export function elementsOf(node, out = []) {
  if (Array.isArray(node)) {
    for (const child of node) elementsOf(child, out)
  } else if (node && typeof node === 'object' && 'props' in node) {
    out.push(node)
    elementsOf(node.props.children, out)
  }
  return out
}

// Attach each object ref in the tree to a stand-in node, as React's commit
// does before effects run.
export function withRefs(tree, nodeFor = element => ({ element })) {
  for (const element of elementsOf(tree)) {
    const ref = element.props.ref
    if (ref && typeof ref === 'object' && ref.current == null) ref.current = nodeFor(element)
  }
  return tree
}

export const flush = () => new Promise(resolve => setImmediate(resolve))
