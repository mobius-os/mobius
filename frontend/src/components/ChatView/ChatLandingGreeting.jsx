/* A new chat's greeting. A chat opened inside a place (a project) shows that
   place's mark and name, its main result one tap away, and its suggested
   first prompts, each of which fills the composer (`onSuggestion`) without
   sending. Suggestions are offered only while the composer is empty
   (`draft`): one never replaces text the owner typed or left there.
   Without a place it is the Möbius greeting. */
import { useContext } from 'react'
import { part } from '../AppExtras/part.jsx'
import { ChatLandingContext } from './chatLandingContext.js'
import { MOBIUS_LOGO_URL } from '../../lib/publicFile.js'

function ChatLandingGreeting({ onSuggestion = null, draft = '' }) {
  const place = useContext(ChatLandingContext)
  const suggestions = onSuggestion && !draft?.trim() ? place?.suggestions || [] : []
  return (
    <>
      {place?.mark || <img className="chat__empty-glyph" src={MOBIUS_LOGO_URL} alt="" width="76" height="76" />}
      {place?.name && <p className="chat__empty-place">{place.name}</p>}
      <p className="chat__empty-title">What's on your mind?</p>
      {place?.primary && (
        <button type="button" className="chat__empty-action" onClick={place.primary.onOpen}>
          {place.primary.label}
        </button>
      )}
      {suggestions.length > 0 && (
        <div className="chat__empty-suggestions" role="group" aria-label="Suggestions">
          {suggestions.map(suggestion => (
            <button
              key={suggestion.id}
              type="button"
              className="chat__quick-action-chip"
              onClick={() => onSuggestion(suggestion.prompt)}
            >
              <span className="chat__empty-suggestion-label">{suggestion.label}</span>
            </button>
          ))}
        </div>
      )}
    </>
  )
}

export default part('new-chat', ChatLandingGreeting)
