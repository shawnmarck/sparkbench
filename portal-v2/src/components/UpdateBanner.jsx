import { useEffect, useState } from 'react'
import { applyUpdate, dismissUpdate, getUpdateStatus } from '../lib/api.js'

export function UpdateBanner() {
  const [status, setStatus] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [confirm, setConfirm] = useState(false)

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
    load()
    return () => {
      stop = true
      window.clearTimeout(id)
    }
  }, [])

  if (!status?.prompt) return null

  const latest = status.latest || {}
  const current = status.current || {}

  async function onUpdate() {
    setBusy(true)
    setError('')
    try {
      await applyUpdate()
      window.location.reload()
    } catch (err) {
      setError(err.message || 'Update failed')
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
        {error ? <span className="update-blocked">{error}</span> : null}
      </div>
      <div className="update-actions">
        {confirm ? (
          <>
            <button type="button" className="btn primary" disabled={busy || !status.can_apply} onClick={onUpdate}>
              {busy ? 'Updating…' : 'Update and restart'}
            </button>
            <button type="button" className="btn" disabled={busy} onClick={() => setConfirm(false)}>Cancel</button>
          </>
        ) : (
          <>
            <button type="button" className="btn primary" disabled={!status.can_apply} onClick={() => setConfirm(true)}>
              Update
            </button>
            <button type="button" className="btn" onClick={onLater}>Later</button>
          </>
        )}
      </div>
    </div>
  )
}
