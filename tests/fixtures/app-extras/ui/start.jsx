// A replaced start screen, for tests/app-extras.spec.mjs.
export default function Start({ onSuggestion }) {
  return <button onClick={() => onSuggestion?.('Plan my day')}>My own start screen</button>
}
