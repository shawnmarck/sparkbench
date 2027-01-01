import { useEffect, useState } from 'react'
import { fmtTokens, fmtTokS, sessionModelLabel } from '../lib/fmt.js'
import { getSessions } from '../lib/api.js'

function when(ts) {
  if (!ts) return '—'
  try {
    return new Date(ts).toLocaleString()
  } catch (_e) {
    return String(ts)
  }
}

function dayKey(ts) {
  const d = new Date(ts)
  if (Number.isNaN(d.getTime())) return ''
  return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`
}

function dayLabel(ts) {
  const d = new Date(ts)
  if (Number.isNaN(d.getTime())) return 'Unknown day'
  const start = (value) => new Date(value.getFullYear(), value.getMonth(), value.getDate()).getTime()
  const diff = Math.round((start(new Date()) - start(d)) / 86400000)
  if (diff === 0) return 'Today'
  if (diff === 1) return 'Yesterday'
  return d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' })
}

function clock(ts) {
  const d = new Date(ts)
  if (Number.isNaN(d.getTime())) return '—'
  return d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })
}

function spanLabel(start, end) {
  const a = new Date(start).getTime()
  const b = new Date(end).getTime()
  if (!Number.isFinite(a) || !Number.isFinite(b) || b <= a) return ''
  const mins = Math.round((b - a) / 60000)
  if (mins < 1) return ''
  if (mins < 60) return `${mins} min`
  const hours = Math.floor(mins / 60)
  const rest = mins % 60
  return rest ? `${hours}h ${rest}m` : `${hours}h`
}

function sessionGroups(rows) {
  const groups = []
  for (const row of rows) {
    const key = dayKey(row.started_at)
    const last = groups[groups.length - 1]
    if (!last || last.key !== key) groups.push({ key, label: dayLabel(row.started_at), rows: [row] })
    else last.rows.push(row)
  }
  return groups
}

function hasMessage(row) {
  return row.purpose_source === 'message' && Boolean(row.purpose)
}

function sessionTitle(row, names) {
  if (hasMessage(row)) return row.purpose
  return sessionModelLabel(row, names)
}

function sessionMeta(row, names) {
  const bits = []
  if (row.app && row.app !== 'unknown') bits.push(row.app)
  if (hasMessage(row)) bits.push(sessionModelLabel(row, names))
  const count = Number(row.requests) || 0
  bits.push(count === 1 ? '1 request' : `${count} requests`)
  bits.push(`${fmtTokens(row.completion_tokens || 0)} tokens`)
  const span = spanLabel(row.started_at, row.ended_at)
  if (span) bits.push(span)
  return bits.join(' · ')
}

export function ActivityPage({ live }) {
  const activity = live.activity || {}
  const summary = activity.summary || {}
  const recent = activity.recent || activity.events || []
  const apps = summary.apps || {}
  const appRows = Object.entries(apps)
  const names = new Map((live.recipes || []).map((r) => [r.id, r.name || r.id]))
  const [sessions, setSessions] = useState([])
  const [sessionNote, setSessionNote] = useState('')

  useEffect(() => {
    let stop = false
    const load = () => {
      getSessions()
        .then((data) => {
          if (stop) return
          setSessions(Array.isArray(data.sessions) ? data.sessions : [])
          setSessionNote('')
        })
        .catch((err) => {
          if (!stop) setSessionNote(err.message || 'Sessions unavailable')
        })
    }
    load()
    const timer = setInterval(load, 20000)
    return () => {
      stop = true
      clearInterval(timer)
    }
  }, [])

  return (
    <div>
      <div className="page-head">
        <h1>Activity</h1>
        <p>Gateway :900x traffic. {summary.active_clients ?? 0} clients now · {summary.sessions_1h ?? 0} requests / 1h.</p>
      </div>

      <div className="stat-strip">
        <div><b>{summary.sessions_1h ?? '—'}</b><span>Requests / 1h</span></div>
        <div><b>{summary.sessions_24h ?? '—'}</b><span>Requests / 24h</span></div>
        <div><b>{summary.active_clients ?? '—'}</b><span>Clients</span></div>
        <div><b>{fmtTokS(summary.avg_tok_s)}</b><span>Avg tok/s</span></div>
        <div><b>{appRows.length || '—'}</b><span>Apps</span></div>
      </div>

      {appRows.length ? (
        <section className="card" style={{ marginBottom: '1rem' }}>
          <h2>Apps</h2>
          <div className="stack-list">
            {appRows.map(([name, n]) => (
              <div key={name} className="stack-row">
                <div className="pid">{name}</div>
                <div className="pname">{n}</div>
              </div>
            ))}
          </div>
        </section>
      ) : null}

      <section className="card" style={{ marginBottom: '1rem' }}>
        <h2>Sessions</h2>
        <p className="session-note">
          Same app and model, split after 20 minutes idle. The line is the first message. Older rows show the model.
        </p>
        {sessionNote ? <p className="session-note">{sessionNote}</p> : null}
        <div className="session-timeline">
          {sessions.length ? sessionGroups(sessions).map((group) => (
            <section key={group.key || group.label}>
              <h3 className="session-day">{group.label}</h3>
              {group.rows.map((row) => (
                <article key={row.id || row.started_at} className={`session-item${hasMessage(row) ? ' has-message' : ''}`}>
                  <time className="session-when" dateTime={row.started_at}>{clock(row.started_at)}</time>
                  <span className="session-rail" aria-hidden="true" />
                  <div className="session-body">
                    <div className={`session-purpose${hasMessage(row) ? '' : ' fallback'}`}>{sessionTitle(row, names)}</div>
                    <div className="session-meta">{sessionMeta(row, names)}</div>
                  </div>
                </article>
              ))}
            </section>
          )) : (
            <p className="session-note">No gateway sessions in the log yet.</p>
          )}
        </div>
      </section>

      <section className="card">
        <h2>Recent requests</h2>
        <div className="table-wrap" style={{ maxHeight: '62vh' }}>
          <table>
            <thead>
              <tr>
                <th>When</th>
                <th>App</th>
                <th>Profile</th>
                <th>In</th>
                <th>Out</th>
                <th>Tok/s</th>
              </tr>
            </thead>
            <tbody>
              {recent.slice(0, 80).map((row, i) => (
                <tr key={row.id || row.ts || i}>
                  <td>{when(row.at || row.ts)}</td>
                  <td>{row.app || row.client_ip || '—'}</td>
                  <td title={row.requested_model ? `${row.profile || ''} · asked ${row.requested_model}` : row.profile}>
                    {sessionModelLabel(row, names)}
                  </td>
                  <td>{fmtTokens(row.prompt_tokens || row.prompt || 0)}</td>
                  <td>{fmtTokens(row.completion_tokens || row.completion || 0)}</td>
                  <td>{fmtTokS(row.tok_s || row.avg_tok_s)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  )
}
