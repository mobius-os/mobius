/* Drive the real owner-card components' handlers without a DOM: their hooks
   run on the hook shim and the secure-input API is a recorder. A rendered
   card is its React element tree; child components stay unrendered elements
   whose props a test can call. Shared by the owner-card suites. */
import { after, afterEach, beforeEach } from 'node:test'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const hooksPath = '/src/components/ChatView/hooks/__tests__/react-hook-shim.mjs'
const vite = await createSsrRenderServer({
  plugins: [{
    name: 'owner-card-hooks', enforce: 'pre',
    transform(source, id) {
      if (/\/(QuestionCard\.jsx|useFileUpload\.js|OwnerRequestsPanel\.jsx|SecureInputCard\.jsx|ownerAnswerFiles\.jsx)$/.test(id)) {
        return source
          .replaceAll("from 'react'", "from 'owner-card-hooks'")
          .replaceAll("from '../../api/client.js'", "from 'owner-card-api'")
      }
    },
    resolveId(id) {
      if (id === 'owner-card-hooks') return '\0owner-card-hooks'
      if (id === 'owner-card-api') return '\0owner-card-api'
    },
    load(id) {
      if (id === '\0owner-card-hooks') return `export * from '${hooksPath}'; export const useContext = () => null; export const useId = () => 'qcard';`
      if (id === '\0owner-card-api') {
        return `
          const call = (name, args) => globalThis.__secureApi[name](...args)
          export const api = { secureInputs: {
            submit: (...args) => call('submit', args),
            cancel: (...args) => call('cancel', args),
            savedState: (...args) => call('savedState', args),
          } }
          export const BASE = ''
          export const apiUrl = path => path
          export const getAuthHeaders = () => ({})
          export const getAuthSessionCacheKey = () => 'owner'
          export const chatPath = chatId => '/chats/' + encodeURIComponent(chatId)
          export async function jsonOrThrow(response) {
            if (response.ok) return response.body
            const error = new Error('raw transport detail')
            error.status = response.status
            error.detail = response.detail
            throw error
          }`
      }
    },
  }],
})
// `setRerender` stands in for React's scheduler: a test can hold a panel's
// renders (and their effects) to batch state updates as React does.
export const { renderHook, __setRerender: setRerender } = await vite.ssrLoadModule(hooksPath)
export const { default: QuestionCard, CustomAnswerArea } = await vite.ssrLoadModule('/src/components/ChatView/QuestionCard.jsx')
export const { default: OwnerRequestsPanel, SecretEntry, AnsweredBlock, AsideTrace, PICKER_CLOSED_NOTE } = await vite.ssrLoadModule('/src/components/ChatView/OwnerRequestsPanel.jsx')
export const { default: SecureInputCard } = await vite.ssrLoadModule('/src/components/ChatView/SecureInputCard.jsx')
// The drafts module the panels above use (its own instance under the SSR
// server): a test saving as another panel does must reach their listeners.
export const { saveOwnerRequestDraftChanges } = await vite.ssrLoadModule('/src/components/ChatView/questionDraft.js')
export const {
  default: useOwnerAnswerFiles, deliverAnswerFiles, CLOSED_AT_ONCE_MS,
} = await vite.ssrLoadModule('/src/components/ChatView/ownerAnswerFiles.jsx')
after(() => vite.close())

class MemoryStorage {
  constructor() { this.values = new Map() }
  get length() { return this.values.size }
  getItem(key) { return this.values.get(key) ?? null }
  setItem(key, value) { this.values.set(key, String(value)) }
  removeItem(key) { this.values.delete(key) }
  key(index) { return [...this.values.keys()][index] ?? null }
}

// Each test gets fresh drafts storage and a secure-input API recorder:
// `apiCalls` lists [name, args, copy of the sent body] for every call.
export const apiCalls = []
let storageDescriptor
beforeEach(() => {
  storageDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: new MemoryStorage() })
  apiCalls.length = 0
  globalThis.__secureApi = {
    submit: async (...args) => {
      // Keep the very object the component sent, to prove it is cleared.
      apiCalls.push(['submit', args, structuredClone(args[2])])
      return { ok: true, body: { status: 'consuming' } }
    },
    cancel: async (...args) => { apiCalls.push(['cancel', args]); return { ok: true, body: { status: 'cancelled' } } },
    savedState: async (...args) => { apiCalls.push(['savedState', args]); return { ok: true, body: { status: 'pending' } } },
  }
})
afterEach(() => {
  if (storageDescriptor) Object.defineProperty(globalThis, 'localStorage', storageDescriptor)
  else delete globalThis.localStorage
  delete globalThis.__secureApi
})

export function elements(node) {
  if (!node || typeof node !== 'object') return []
  if (Array.isArray(node)) return node.flatMap(elements)
  const own = [node]
  for (const value of Object.values(node.props || {})) {
    if (value && typeof value === 'object' && (value.$$typeof || Array.isArray(value))) {
      own.push(...elements(value))
    }
  }
  return own
}
export const byClass = (tree, name) => elements(tree)
  .filter(node => node.props?.className?.split?.(' ').includes(name))
// The card's shared Submit; a restart entry's own Continue is not it.
export const submit = tree => byClass(tree, 'qcard__submit')
  .find(node => !node.props.className.split(' ').includes('qcard__submit--entry'))
export const hint = tree => byClass(tree, 'qcard__submit-hint')[0]
// An answer box is named by its question: through the question text it is
// labelled by, or its own label ending with the question.
export const editor = (tree, question) => {
  const all = elements(tree)
  const textId = all.find(node => node.props?.className === 'qcard__text'
    && node.props.children?.props?.text === question)?.props.id
  return all.find(node => node.props && 'onChange' in node.props && 'onSubmitShortcut' in node.props
    && ((textId && node.props.questionTextId === textId) || node.props.label?.endsWith(`: ${question}`)))
}
export const entry = (tree, kind) => elements(tree).find(node => node.props?.entry?.kind === kind)
export const option = (tree, label) => elements(tree).find(node => (
  node.props?.role && ['radio', 'checkbox'].includes(node.props.role)
  && elements(node.props.children).some(child => child.props?.text === label)
))
export const click = node => node.props.onClick({ target: { closest: () => null }, currentTarget: { closest: () => null }, detail: 0 })
export const tick = () => new Promise(resolve => setImmediate(resolve))
export const text = tree => JSON.stringify(tree, (key, value) => (key.startsWith('_') ? undefined : value))

// A sealed form as the secure-input hooks read it: one field holding `value`.
export function fakeForm(value) {
  const input = { dataset: { secureField: 'api_key' }, value, blur() {} }
  return {
    input,
    form: {
      reportValidity: () => true,
      querySelectorAll: () => [input],
      reset() { input.value = '' },
      elements: {},
    },
  }
}
