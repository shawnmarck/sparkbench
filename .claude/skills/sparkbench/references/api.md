# SparkBench HTTP API reference

Base: `http://$SPARK_HOST` (nginx :80). Mutation routes are **LAN-unauthenticated**, except update apply and settings.

## Inference (`/api/inference/*` → :8767)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/inference/status` | Active profile, engine health, readiness. `loading.expect` has `typical_s` / `eta_s` / `pct` (observed ready time in `run/inference-load-times.json`, else tier bucket). Recipes include `load`. SGLang `active.multimodal` is live (`language_only` inverted, plus image caps). |
| GET | `/api/inference/recipes` | Recipe list + lifecycle |
| POST | `/api/inference/switch` | `{"profile":"<id>"}` — evict + load |
| POST | `/api/inference/down` | Stop active inference |
| POST | `/api/inference/bench` | Bench v2 on active profile |
| POST | `/api/inference/recipes/scaffold` | Auto-scaffold from weights |
| POST | `/api/inference/recipes/testing` | Mark recipe testing |
| POST | `/api/inference/recipes/promote` | Promote to production |
| POST | `/api/inference/recipes/discard` | Drop draft |
| GET | `/api/inference/benchmarks/<id>/history` | Bench history for profile |
| GET | `/api/inference/logs` | Engine log tail metadata |

CLI equivalents: `spark inference status|list|up|down|bench`, `spark recipe …`

## GPU & shelf

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/gpu` | GPU metrics JSON (portal widget). Includes `engine_load` (`running`, `waiting`, `max`, `kv_cache_pct`, tok/s sparkline) from vLLM/llama.cpp `/metrics`, or SGLang `/metrics` (`--enable-metrics`) with `/get_load` fallback. Slot cap from recipe `sglang.max_running`. |
| GET | `/api/shelf/status` | NAS mount + model sync state |
| POST | `/api/shelf/pull` | Pull model from shelf |
| POST | `/api/shelf/push` | Push model to shelf |
| POST | `/api/shelf/remove-local` | Queue local removal |

CLI: `spark gpu`, `spark shelf …`

## HuggingFace explore (`/api/hf/*`)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/hf/status` | Worker health |
| GET | `/api/hf/queue` | Explore + download queue |
| POST | `/api/hf/queue` | Add explore/download item |
| POST | `/api/hf/queue/<id>/download` | Start download |
| POST | `/api/hf/queue/<id>/remove` | Remove queue item |
| GET | `/api/hf/search?q=…` | HF search |
| GET | `/api/hf/trending` | Trending models |
| GET | `/api/hf/model/<repo>` | Model metadata + variants |

CLI: `spark hf …` · Portal: **Explore** tab

## Activity & gateway

| Service | URL | Purpose |
|---------|-----|---------|
| Activity API | GET `/api/activity` | Client session rollups (:8769). `summary` includes `active_clients`, `sessions_1h`, `sessions_24h`, `avg_tok_s`, `apps`, and `vision` (`h1`/`h24` image-turn counts plus `last`). Recent rows may include `image_tokens`. `usage` has `windows` (`24h` / `30d` / `all`), per-profile totals (`usd` / `priced` from the ledger), and `days`. |
| Activity ledger | GET `/api/activity/ledger?profile=&grain=day\|month\|qtr\|year` | Per-profile token ledger with effective in/out rates. |
| Activity pricing | PUT `/api/activity/pricing` | Set `default` in/out $/1M and/or a grain `override` / `clear_override`. Stored in `run/inference-pricing.json`. |
| OpenAI gateway | `http://$SPARK_HOST:9000/v1` | Chat completions, model aliases |

## Engine upstream (direct)

| Engine | URL |
|--------|-----|
| eugr vLLM | `http://$SPARK_HOST:8000/v1` |
| llama.cpp | `http://$SPARK_HOST:8081/v1` |
| ds4 | `http://$SPARK_HOST:8000/v1` (mutually exclusive with eugr) |
| sglang | `http://$SPARK_HOST:8000/v1` (mutually exclusive with eugr; `/metrics` + `/get_load`) |
| flashnext | `http://$SPARK_HOST:8000/v1` (mutually exclusive with eugr; Mia Flash-Next vLLM `/metrics`) |

Prefer gateway `:9000` for agents — handles profile aliases and auto-switch.

## Benchmaster (`/api/benchmaster/*` → :8770)

Queue control for **perf sweeps** (Sparky GPU) and **intel evals** (remote Harbor worker). Portal: `#benchmaster` · Log: `/opt/spark/logs/benchmaster.log`

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/benchmaster/status` | Control mode, current job, counts, worker_alive |
| GET | `/api/benchmaster/queue` | Full queue snapshot |
| GET | `/api/benchmaster/runs` | Completed run summaries |
| GET | `/api/benchmaster/runs/<job_id>` | Job + summary + artifacts path |
| GET | `/api/benchmaster/events` | Event log tail |
| GET | `/api/benchmaster/stream?since=N` | SSE status + events |
| GET | `/api/benchmaster/jobs/available` | Claimable `intel_eval` jobs (`gpu_busy` flag) |
| GET | `/api/benchmaster/jobs/<id>/prereq` | Intel model-load status on Sparky |
| POST | `/api/benchmaster/queue/add` | Enqueue job (see body below) |
| POST | `/api/benchmaster/queue/reorder` | `{"job_ids":[…]}` |
| POST | `/api/benchmaster/queue/remove` | `{"job_id":"bm-…"}` |
| POST | `/api/benchmaster/control` | `{"action":"pause\|resume\|stop_after_current\|abort_current_requeue_front"}` |
| POST | `/api/benchmaster/jobs/<id>/claim` | Remote worker: `{"worker_id":"…","lease_secs":7200}` |
| POST | `/api/benchmaster/jobs/<id>/release` | Release claim |
| POST | `/api/benchmaster/jobs/<id>/renew` | Extend lease |
| POST | `/api/benchmaster/jobs/<id>/complete` | Post Harbor results |

**queue/add body:** `type` (`perf_sweep` | `ctx_ladder` | `kv_sweep` | `golden_workflow` | `intel_eval`), `profile_id`, optional `inventory_path`, `quant`, `note`, `front`, `harness`, `agent`, `task_limit`.

CLI: `spark benchmaster status|queue|add|intel-available|control|runs`

## Updates (`/api/update/*` → :8771)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/update/status` | Cached check of HEAD vs origin/main. Refreshes in the background when the last check is older than a day. |
| POST | `/api/update/check` | Fetch origin/main now |
| POST | `/api/update/apply` | Fast-forward pull, restore host-local YAML, restart portal services. Does not stop the running model. Refuses a dirty checkout. Needs `X-Spark-Update-Token`. |
| POST | `/api/update/settings` | `{"auto_update": true}` — nightly check at 03:30 applies a clean update. Needs `X-Spark-Update-Token`. |
| POST | `/api/update/dismiss` | Hide the portal prompt until a newer commit appears |

`apply` and `settings` return 401 without the token, and 503 until `sudo bash install/spark-install module core/update-api.sh` creates `/etc/spark/update-token`. Every POST needs `Content-Type: application/json`. Status also reports `token_configured`.

CLI: `spark update status|check|apply|token|auto on|off`

Agent skill: `.claude/skills/benchmaster/SKILL.md` · Runbook: `docs/runbooks/benchmaster-agent.md`
