import { useEffect, useState } from 'react'
import { NavLink } from 'react-router-dom'
import { fmtEtaS, fmtPct, shortName } from '../lib/fmt.js'
import { PopOut } from './PopOut.jsx'
import { ThemePicker } from './ThemePicker.jsx'
import { UpdateBanner } from './UpdateBanner.jsx'

const operate = [
  { to: '/', label: 'Home', end: true },
  { to: '/inference', label: 'Inference', end: true },
  { to: '/inference/log', label: 'Engine log' },
  { to: '/benchmaster', label: 'Benchmaster' },
  { to: '/activity', label: 'Activity' },
  { to: '/hardware', label: 'Hardware' },
  { to: '/settings', label: 'Settings' },
]
const browse = [
  { to: '/explore', label: 'Explore' },
  { to: '/models', label: 'Models' },
]
const external = [
  { href: '/hermes/', label: 'Hermes' },
  { href: 'http://sparky:3000/', label: 'Chat' },
  { href: 'http://sparky:19999/v3/', label: 'Netdata' },
]

function servingTone(active, ready, loading) {
  if (loading && !ready) return 'warn'
  if (!active) return 'down'
  if (ready) return 'ok'
  return 'warn'
}

export function AppShell({ live, children }) {
  const [navOpen, setNavOpen] = useState(false)
  useEffect(() => {
    const bar = document.querySelector('.topbar')
    if (!bar) return undefined
    const sync = () => document.documentElement.style.setProperty('--topbar-h', `${bar.offsetHeight}px`)
    sync()
    const observer = new ResizeObserver(sync)
    observer.observe(bar)
    return () => observer.disconnect()
  }, [])
  const active = live.inference?.active
  const loading = live.inference?.loading
  const ready = Boolean(active?.ready ?? live.inference?.ready)
  const gpu = live.gpu
  const tone = servingTone(active, ready, loading)
  const eta = loading?.expect?.eta_s
  const downloading = Boolean(gpu?.download?.active)
  const rx = gpu?.network?.rx_mbps_sum ?? gpu?.net_rx_mbps_sum
  const tx = gpu?.network?.tx_mbps_sum ?? gpu?.net_tx_mbps_sum
  const netTitle = downloading && gpu?.download?.repo
    ? `Receiving ${gpu.download.repo} on Wi-Fi plus Ethernet`
    : 'Receive and transmit, Wi-Fi plus Ethernet'
  const loadHint = loading && !ready
    ? (loading.expect?.overtime
      ? 'still loading'
      : eta != null
        ? `~${fmtEtaS(eta)} left`
        : (loading.phase_label || 'loading'))
    : null

  return (
    <div className="app">
      <header className="topbar">
        <button type="button" className="btn nav-toggle" onClick={() => setNavOpen((v) => !v)}>Menu</button>
        <a className="brand" href="/">SparkBench</a>
        <div className="pills">
          <span className={`pill ${tone}`} title={active?.id || loading?.profile || 'No profile'}>
            <i className="dot" />
            <b>{active ? shortName(active.name, active.id) : (loading?.name || 'offline')}</b>
            {loadHint ? <span className="pill-eta">{loadHint}</span> : null}
          </span>
          <span className="pill">
            GPU <b>{fmtPct(gpu?.gpu_util_pct)}</b>%
          </span>
          <span className="pill">
            MEM <b>{fmtPct(gpu?.memory_used_pct)}</b>%
          </span>
          <span className="pill" title="GPU and CPU package temps">
            <b>{gpu?.gpu_temp_c ?? '—'}</b>° · <b>{gpu?.cpu_temp_c ?? '—'}</b>°
          </span>
          <span className="pill rx" title={netTitle}>
            ↓ <b className={downloading ? 'hot' : undefined}>{rx ?? '—'}</b>
            {' ↑ '}
            <b>{tx ?? '—'}</b> Mbit/s
          </span>
          {live.error ? <span className="pill down">API {live.error}</span> : null}
        </div>
        <ThemePicker />
        <button type="button" className="kbd-hint" title="Command palette" onClick={() => window.dispatchEvent(new Event('spark-palette'))}>
          Ctrl K
        </button>
        <a className="legacy-link" href="/">Legacy UI</a>
      </header>
      <nav className={`sidenav${navOpen ? ' open' : ''}`} aria-label="Primary" onClick={() => setNavOpen(false)}>
        <div className="nav-group">
          <div className="nav-label">Operate</div>
          {operate.map((item) => (
            <NavLink key={item.to} to={item.to} end={item.end} className={({ isActive }) => `nav-item${isActive ? ' active' : ''}`}>
              {item.label}
            </NavLink>
          ))}
        </div>
        <div className="nav-group">
          <div className="nav-label">Browse</div>
          {browse.map((item) => (
            <NavLink key={item.to} to={item.to} className={({ isActive }) => `nav-item${isActive ? ' active' : ''}`}>
              {item.label}
            </NavLink>
          ))}
        </div>
        <div className="nav-group">
          <div className="nav-label">External</div>
          {external.map((item) => (
            <a
              key={item.href}
              className="nav-item ext"
              href={item.href}
              target="_blank"
              rel="noopener noreferrer"
            >
              {item.label}
              <PopOut />
            </a>
          ))}
        </div>
      </nav>
      <main className="main">
        <UpdateBanner />
        {children}
      </main>
    </div>
  )
}
