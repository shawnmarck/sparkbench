# Portal UI

The Sparky portal is a static nginx site on :80. The React app (`portal-v2/`, built to `portal/`) is the default at `/`. Legacy single-page UI is archived at `/archive/v1/` (`portal/archive/v1/index.html`); inventory grid at `/archive/v1/models.html`.

LAN-trusted. Do not expose :80 to the WAN.

## Pages

| Page | URL | What it does |
|------|-----|----------------|
| Home | `/` | Live serve, recipe, lifetime tokens, activity calendar |
| Inference | `/inference` | Active profile, recipe picker, switch, stop |
| Engine log | `/inference/log` | Engine log for the loaded profile |
| Benchmaster | `/benchmaster` | Overnight perf / intel queue |
| Activity | `/activity` | Client activity and usage |
| Hardware | `/hardware` | GPU, memory, storage, host health |
| Settings | `/settings` | Update check, one-click update, nightly auto-update |
| Explore | `/explore` | Hugging Face search, trending, download queue |
| Models | `/models` | Inventory grid, Model Lab, verify, fetch |

Optional nav buttons (if those services are installed):

| Button | Port | Notes |
|--------|------|-------|
| Hermes | `/hermes/` | Agent UI |
| Chat | :3000 | Open WebUI |
| Netdata | :19999 | Host metrics |

Shared grid widgets live in `portal/assets/spark-inventory-grid.js` (`window.SparkInventoryGrid`).

## Data the UI reads

| File / API | Role |
|------------|------|
| `portal/models.json` | Built by `spark models inventory` (gitignored) |
| `GET /api/inference/status` | Active profile (`?lite=1` for nav) |
| `GET /api/gpu` | GPU widget |
| `GET /api/activity` | Client activity (1h / 24h) |
| `GET /api/hf/*` | Explore queue |
| `GET /api/benchmaster/*` | Queue + control |
| `GET /api/shelf/status` | NAS mount / job |
| `GET /api/update/status` | Installed commit, latest origin/main, auto-update setting, whether the update token exists |

Rebuild inventory after catalog or verify edits: `spark models inventory`.

## Public site vs this portal

[sparkbench.dev](https://sparkbench.dev) is a static build from the same YAML (`model-catalog`, `model-verification`, `golden-recipes`, `perfbench-metrics`, `published-evals`). It does not talk to your box.

Portal shows host-local state: what is downloaded, what is serving, what Benchmaster is doing.

## Themes

`?theme=b` or `localStorage.sparky-theme`. Stylesheets: `portal/themes/`.
