/* Settings › Google: on the owner's click, learn a private email writing style from sent Gmail and show the skill it saved. */
import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { GOOGLE_EMAIL_STYLE_KEY, fetchEmailStyle, learnEmailStyle } from '../../lib/googleConnection.js'

export default function GoogleEmailStyle({ active = true }) {
  const queryClient = useQueryClient()
  const query = useQuery({ queryKey: GOOGLE_EMAIL_STYLE_KEY, queryFn: fetchEmailStyle, enabled: active, staleTime: 30_000 })
  const style = query.data
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')

  const learn = async event => {
    event.preventDefault()
    const sampleSize = Number(new FormData(event.currentTarget).get('sample_size'))
    setBusy(true)
    setMessage('')
    try {
      queryClient.setQueryData(GOOGLE_EMAIL_STYLE_KEY, await learnEmailStyle(sampleSize))
    } catch (error) {
      setMessage(error.message)
    } finally {
      setBusy(false)
    }
  }

  let body
  if (query.isError) {
    body = <p className="settings-message settings-message--error" role="status">{query.error?.message}</p>
  } else if (!style) {
    body = <p className="settings-google__step-text" role="status">Checking for a writing style…</p>
  } else if (style.status === 'ready') {
    body = (
      <>
        <p className="settings-google__step-text">Saved as the <strong>email-writing-style</strong> skill, which agents read when they draft email for you. A style skill you wrote yourself comes first.</p>
        <pre className="settings-google__style">{style.content}</pre>
      </>
    )
  } else if (style.status === 'blocked') {
    body = <p className="settings-google__step-text" role="status">{style.message}</p>
  } else {
    const { sample } = style
    body = (
      <form className="settings-google__style-form" onSubmit={learn}>
        <p className="settings-google__step-text">Möbius reads your recent sent Gmail on this server and saves only a few general habits, such as greetings, sign-offs and length. No AI model sees your mail, and no text from it is kept.</p>
        <label className="settings-field" htmlFor="settings-google-style-sample">
          <span className="settings-field__label">Sent emails to read (up to)</span>
          <input id="settings-google-style-sample" name="sample_size" className="settings-input" type="number"
            min={sample.min} max={sample.max} step={1} defaultValue={sample.default} required disabled={busy} />
        </label>
        <button type="submit" className="settings__btn settings__btn--sm settings-google__link-btn" disabled={busy}>{busy ? 'Reading sent mail…' : 'Learn my writing style'}</button>
      </form>
    )
  }

  return (
    <section className="settings-google__email-style" aria-label="Email writing style">
      <h3 className="settings-google__step-title">Email writing style</h3>
      {body}
      {message ? <p className="settings-message settings-message--error" role="status">{message}</p> : null}
    </section>
  )
}
