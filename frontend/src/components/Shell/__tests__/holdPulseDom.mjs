/* The few DOM pieces holdPulse.js touches, for hook tests that have no DOM. */
function element() {
  const attributes = new Set()
  return {
    host: null,
    setAttribute(name) { attributes.add(name) },
    removeAttribute(name) { attributes.delete(name) },
    hasAttribute: name => attributes.has(name),
    addEventListener() {},
    remove() { if (this.host) this.host.held.splice(this.host.held.indexOf(this), 1) },
  }
}

export const holdDocument = () => ({ createElement: element, documentElement: element() })

// Mixed into a fake item: `held` lists the targets a hold has put in it.
export const holdHost = () => ({
  held: [],
  append(target) { target.host = this; this.held.push(target) },
})
