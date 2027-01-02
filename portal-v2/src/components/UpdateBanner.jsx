import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { applyUpdate, dismissUpdate, getSavedUpdateToken, getUpdateStatus } from '../lib/api.js'

export function UpdateBanner() {
  const [status, setStatus] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [confirm, setConfirm] = useState(false)
  const [hasToken, setHasToken] = useState(() => Boolean(getSavedUpdateToken()))

  useEffect(() => {
    let stop = false
    let id = 0
    async function load() {
      try {
        const next = await getUpdateStatus()
        if (stop) return
        setStatus(next)
        const wait = next?.checked_at ? 60_000 : 2_000
        id = window.setTimeout(load, wait)
      } catch {
        if (stop) return
        setStatus(null)
        id = window.setTimeout(load, 15_000)
      }
    }
    function syncToken() {
      setHasToken(Boolean(getSavedUpdateToken()))
    }
    load()
    window.addEventListener('spark-update-token', syncToken)
    return () => {
      stop = true
      window.clearTimeout(id)
      window.removeEventListener('spark-update-token', syncToken)
    }
  }, [])

  if (!status?.prompt) return null

  const latest = status.latest || {}
  const current = status.current || {}
  const needsSetup = status.token_configured === false
  const canUpdate = Boolean(status.can_apply) && !needsSetup && hasToken

  async function onUpdate() {
    setBusy(true)
    setError('')
    try {
      await applyUpdate()
      window.location.reload()
    } catch (err) {
      setError(err.message || 'Update failed. Save the token in Settings.')
      setHasToken(Boolean(getSavedUpdateToken()))
      setBusy(false)
      setConfirm(false)
    }
  }

  async function onLater() {
    try {
      const next = await dismissUpdate()
      setStatus(next)
    } catch (err) {
      setError(err.message || 'Could not dismiss')
    }
  }

  return (
    <div className="update-banner" role="status">
      <div>
        <b>SparkBench update available</b>
        <span>
          {current.sha || 'current'} → {latest.sha || 'latest'}
          {latest.subject ? ` · ${latest.subject}` : ''}
        </span>
        {status.blocked ? <span className="update-blocked">{status.blocked}</span> : null}
        {needsSetup ? (
          <span className="update-blocked">
            This box has no update token yet. On the Spark, run sudo bash /opt/spark/install/spark-install module core/update-api.sh
          </span>
        ) : null}
        {!needsSetup && !hasToken ? (
          <span className="update-blocked">
            Save the update token in <Link to="/settings">Settings</Link> before updating.
          </span>
        ) : null}
        {error ? <span className="update-blocked">{error}</span> : null}
      </div>
      <div className="update-actions">
        {confirm ? (
          <>
            <button type="button" className="btn primary" disabled={busy || !canUpdate} onClick={onUpdate}>
              {busy ? 'Updating…' : 'Update and restart'}
            </button>
            <button type="button" className="btn" disabled={busy} onClick={() => setConfirm(false)}>Cancel</button>
          </>
        ) : (
          <>
            {needsSetup || !hasToken ? (
              <Link className="btn primary" to="/settings">Open Settings</Link>
            ) : (
              <button type="button" className="btn primary" disabled={!canUpdate} onClick={() => setConfirm(true)}>
                Update
              </button>
            )}
            <button type="button" className="btn" onClick={onLater}>Later</button>
          </>
        )}
      </div>
    </div>
  )
}
