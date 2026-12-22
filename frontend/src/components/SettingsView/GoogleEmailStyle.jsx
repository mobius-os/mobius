/* Settings › Google: show the email writing guide agents read, and open a chat that learns or updates it from sent Gmail. */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ChevronDown } from '@openai/apps-sdk-ui/components/Icon'
import {
  EMAIL_STYLE_LEARN_REQUEST,
  EMAIL_STYLE_UPDATE_REQUEST,
  GOOGLE_EMAIL_STYLE_KEY,
  emailStyleGuideText,
  fetchEmailStyle,
} from '../../lib/googleConnection.js'
import { StandardMarkdown } from '../ChatView/markdown/BlockRenderer.jsx'

function SavedGuide({ content }) {
  const [open, setOpen] = useState(false)
  return (
    <div className="settings-google__guide">
      <button type="button" className="settings-google__guide-toggle" aria-expanded={open} aria-controls="settings-google-guide" onClick={() => setOpen(value => !value)}>
        <span>{open ? 'Hide guide' : 'View guide'}</span>
        <ChevronDown className="settings-item__chevron" width={18} height={18} aria-hidden="true" />
      </button>
      {open ? (
        <div className="settings-google__guide-body" id="settings-google-guide" role="region" aria-label="Your email writing guide" tabIndex={0}>
          <StandardMarkdown text={emailStyleGuideText(content)} math={false} />
        </div>
      ) : null}
    </div>
  )
}

export default function GoogleEmailStyle({ active = true, onStartChat }) {
  // A chat may have saved the guide since Settings was last open, so always check again.
  const query = useQuery({ queryKey: GOOGLE_EMAIL_STYLE_KEY, queryFn: fetchEmailStyle, enabled: active, staleTime: 0 })
  const style = query.data

  let body
  if (style) {
    const saved = style.status === 'ready'
    body = (
      <>
        <p className="settings-google__step-text">{saved
          ? 'Agents read this guide before they write an email for you.'
          : 'Learn your writing style from your last sent emails into a skill.'}</p>
        {saved ? <SavedGuide content={style.content} /> : null}
        <div className="settings-actions">
          <button type="button" className={`settings__btn settings__btn--sm${saved ? ' settings__btn--outline' : ''}`}
            onClick={() => onStartChat(saved ? EMAIL_STYLE_UPDATE_REQUEST : EMAIL_STYLE_LEARN_REQUEST)}>
            {saved ? 'Update from sent emails' : 'Learn my writing style'}
          </button>
        </div>
      </>
    )
  } else if (query.isError) {
    body = <p className="settings-message settings-message--error" role="status">{query.error?.message}</p>
  } else {
    body = <p className="settings-google__step-text" role="status">Checking for a writing style…</p>
  }

  return (
    <section className="settings-google__email-style" aria-label="Email writing style">
      <h3 className="settings-google__step-title">Email writing style</h3>
      {body}
    </section>
  )
}
