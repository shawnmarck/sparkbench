import { useEffect, useState } from 'react'
import {
  applyUpdate,
  checkUpdate,
  getSavedUpdateToken,
  getUpdateStatus,
  saveUpdateToken,
  setUpdateAuto,
} from '../lib/api.js'

function when(value) {
  if (!value) return 'not checked yet'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString()
}

export function SettingsPage() {
  const [status, setStatus] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')
  const [token, setToken] = useState(() => getSavedUpdateToken())
  const [tokenSaved, setTokenSaved] = useState(() => Boolean(getSavedUpdateToken()))

  useEffect(() => {
    let stop = false
    let id = 0
    async function load() {
      try {
        const next = await getUpdateStatus()
        if (stop) return
        setStatus(next)
        setError((current) => (current === 'Update status unavailable' ? '' : current))
        if (!next?.checked_at) id = window.setTimeout(load, 2_000)
      } catch (err) {
        if (stop) return
        setError(err.message || 'Update status unavailable')
        id = window.setTimeout(load, 15_000)
      }
    }
    load()
    return () => {
      stop = true
      window.clearTimeout(id)
    }
  }, [])

  async function run(label, fn) {
    setBusy(label)
    setError('')
    try {
      const next = await fn()
      setStatus(next.status || next)
      if (label === 'apply') window.location.reload()
    } catch (err) {
      setError(err.message || 'Update request failed')
      if (err.status === 401 || (err.message || '').includes('rejected')) {
        setToken('')
        setTokenSaved(false)
      }
    } finally {
      setBusy('')
    }
  }

  function onSaveToken(event) {
    event.preventDefault()
    const saved = saveUpdateToken(token)
    setToken(saved)
    setTokenSaved(Boolean(saved))
    setError(saved ? '' : 'Paste the update token first')
  }

  const current = status?.current || {}
  const latest = status?.latest || {}
  const needsSetup = status?.token_configured === false
  const tokenReady = tokenSaved && !needsSetup

  return (
    <div>
      <div className="page-head">
        <h1>Settings</h1>
        <p>Updates check origin/main once a day. The running model stays up.</p>
      </div>

      <section className="card">
        <h2>Updates</h2>
        <div className="meters">
          <div className="meter-row"><span>Installed</span><b>{current.sha || '—'}{current.subject ? ` · ${current.subject}` : ''}</b></div>
          <div className="meter-row"><span>Latest</span><b>{latest.sha || '—'}{latest.subject ? ` · ${latest.subject}` : ''}</b></div>
          <div className="meter-row"><span>Last check</span><b>{when(status?.checked_at)}</b></div>
          <div className="meter-row"><span>Status</span><b>{!status?.checked_at ? 'checking' : status.available ? `${status.behind} commit${status.behind === 1 ? '' : 's'} behind` : 'up to date'}</b></div>
        </div>
        {status?.blocked ? <p className="muted">{status.blocked}</p> : null}
        {status?.error ? <p className="muted">{status.error}</p> : null}
        {error ? <p className="muted">{error}</p> : null}

        {needsSetup ? (
          <p className="muted">
            This box has no update token yet. On the Spark, run
            {' '}
            <code>sudo bash /opt/spark/install/spark-install module core/update-api.sh</code>
            , then save the token from <code>spark update token</code>.
          </p>
        ) : (
          <form className="update-token" onSubmit={onSaveToken}>
            <label>
              Update token
              <input
                type="password"
                autoComplete="off"
                value={token}
                onChange={(event) => {
                  setToken(event.target.value)
                  setTokenSaved(false)
                }}
                placeholder="spark update token"
              />
            </label>
            <button type="submit" className="btn" disabled={Boolean(busy)}>
              {tokenSaved ? 'Token saved' : 'Save token'}
            </button>
            <p className="muted">Apply and auto-update need this token. On the Spark, run <code>spark update token</code>.</p>
          </form>
        )}

        <label className="update-toggle">
          <input
            type="checkbox"
            checked={Boolean(status?.auto_update)}
            disabled={!status || Boolean(busy) || !tokenReady}
            onChange={(event) => run('auto', () => setUpdateAuto(event.target.checked))}
          />
          Auto-update every night
        </label>
        <p className="muted">At 03:30 the box checks for a new version. With auto-update on, a clean checkout downloads it and restarts the portal services.</p>

        <div className="update-actions">
          <button type="button" className="btn" disabled={Boolean(busy)} onClick={() => run('check', checkUpdate)}>
            {busy === 'check' ? 'Checking…' : 'Check now'}
          </button>
          <button
            type="button"
            className="btn primary"
            disabled={!status?.can_apply || Boolean(busy) || !tokenReady}
            onClick={() => run('apply', applyUpdate)}
          >
            {busy === 'apply' ? 'Updating…' : 'Update and restart'}
          </button>
        </div>
      </section>
    </div>
  )
}
