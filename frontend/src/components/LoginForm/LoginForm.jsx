import { useState, useEffect } from 'react'
import { api, setToken } from '../../api/client.js'
import { detailToMessage } from '../../lib/errorDetail.js'
import { rememberSignInReturn } from '../../lib/mobiusSignIn.js'
import { MOBIUS_LOGO_URL } from '../../lib/publicFile.js'
import './LoginForm.css'

export default function LoginForm({ onLogin, authMode = 'local' }) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [expired, setExpired] = useState(false)

  useEffect(() => {
    try {
      if (sessionStorage.getItem('auth_expired')) {
        sessionStorage.removeItem('auth_expired')
        setExpired(true)
      }
    } catch {}
  }, [])

  async function handleSubmit(e) {
    e.preventDefault()
    setError('')
    setLoading(true)
    try {
      const res = await api.auth.login({ username, password })
      if (!res.ok) {
        let detail = ''
        try { detail = detailToMessage((await res.json())?.detail) } catch {}
        setError(res.status === 401
          ? 'Incorrect username or password.'
          : (detail || 'Sign-in is unavailable. Please try again.'))
        return
      }
      const data = await res.json()
      if (!data?.access_token) {
        setError('Sign-in response was incomplete. Please try again.')
        return
      }
      setToken(data.access_token)
      onLogin()
    } catch {
      setError('Network error. Is the backend running?')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="login" data-auth-surface="login">
      <div className="login__card">
        <img src={MOBIUS_LOGO_URL} alt="Möbius" className="login__logo" />
        <h1 className="login__title">Möbius</h1>
        <p className="login__tagline">Your AI. Your apps. Your server.</p>
        {expired && (
          <p className="login__expired" role="alert">Your session expired — please log in again.</p>
        )}
        {authMode === 'mobius' ? (
          // Either/or: in mobius mode the password form is never shown. The
          // start endpoint is a plain GET that 303-redirects into the PKCE
          // flow, so a normal link is all that is needed.
          <a
            className="login__btn"
            href={api.auth.mobius.startUrl()}
            onClick={() => rememberSignInReturn(window.location)}
          >
            Sign in with mobius.you
          </a>
        ) : (
        <form className="login__form" onSubmit={handleSubmit}>
          <label className="login__label">
            Username
            <input
              className="login__input"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              name="username"
              maxLength={64}
              required
              autoFocus
              autoComplete="username"
            />
          </label>
          <label className="login__label">
            Password
            <input
              className="login__input"
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              name="password"
              required
              autoComplete="current-password"
            />
          </label>
          {error && <p className="login__error" role="alert">{error}</p>}
          <button
            className="login__btn"
            type="submit"
            disabled={loading}
          >
            {loading ? 'Signing in…' : 'Sign in'}
          </button>
        </form>
        )}
        {authMode === 'local' && (
          <p className="login__hint">
            If you've forgotten your password, ask the server operator for help.
          </p>
        )}
      </div>
    </div>
  )
}
