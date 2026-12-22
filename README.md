# Shorts Factory

[![CI](https://github.com/zuiehz90-design/shorts-factory/actions/workflows/ci.yml/badge.svg)](https://github.com/zuiehz90-design/shorts-factory/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Node.js 20+](https://img.shields.io/badge/Node.js-20%2B-5FA04E?logo=nodedotjs&logoColor=white)](dashboard/package.json)

A local, free and open-source YouTube Shorts factory for licensed English
podcast clips: research, transcription, viral clip selection, vertical editing
with dynamic captions, SEO, publishing and analytics.

> **Status: the full ten-agent pipeline is implemented — research to QC-passed
> Short, SEO, guarded YouTube publishing, analytics calibration and persisted
> APScheduler automation.** On this machine the real CC BY 4.0 episode produced
> a QC-passed 1080x1920 30 fps Short; the deterministic SEO Agent stored real
> English metadata for clip #1, the Publisher refused with exact missing-OAuth
> blockers and recorded a failed publication without inventing a video ID, the
> Analytics Agent honestly returned `no_published_videos` without inventing
> metrics or changing rubric weights, and the scheduler persisted and ticked
> real jobs. No live YouTube upload or real YouTube Analytics data exists yet
> because OAuth credentials are absent. Ollama is installed (0.32.6) but its
> model pull fails TLS certificate verification, so the optional LLM pass is
> still unused. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design
> and roadmap, and [docs/ENVIRONMENT.md](docs/ENVIRONMENT.md) for measured
> machine findings.

## What works right now

- **Runnable FastAPI backend** with live database and capability health,
  discovered sources, rights-check audit log, episodes, stored transcripts,
  detected clips and scores, rendered Shorts with QC reports, durable tasks and
  the agent registry.
- **SQLite schema v4** (`001_initial.sql` through
  `004_seo_publishing_analytics_automation.sql`) covering licenses, sources,
  podcasts, transcripts and word timestamps, clips, rubric scores, renders,
  `seo_metadata`, publications with resumable upload state, OAuth PKCE states,
  analytics snapshots and insights, `scoring_weight_adjustments`,
  `scheduler_jobs`/`scheduler_state`, pipeline runs, tasks and the append-only
  `rights_checks` audit log. Migrations run at startup.
- **Durable orchestrator and `BaseAgent` contract**: idempotent task
  submission, atomic claim, bounded exponential retries,
  permanent-vs-retryable errors, atomic follow-up task creation, and startup
  recovery of interrupted tasks.
- **Researcher** (`researcher`): discovers real English show pages, RSS feeds
  and iTunes search results, fetches the official show/about/license pages,
  matches explicit Creative Commons terms and stores each source with its
  licence, evidence URL, quoted excerpt and discovery metadata. It never uses a
  hardcoded podcast catalog.
- **Deterministic Rights Gate** (`rights_gate`): re-reads the license record
  and recorded evidence from SQLite on every evaluation and fails closed when
  licence, evidence URL, terms, active state or episode ownership is missing.
  Every allowed or refused check is written to `rights_checks` with structured
  refusal reasons. The gate also runs inside ingestion, transcription, editing
  and quality control so no stage can bypass it.
- **Episode Ingestor** (`ingestor`): downloads approved audio with resumable
  HTTP Range/If-Range support, normalizes URLs and refuses duplicate episodes
  by normalized media URL or SHA-256 content identity.
- **Transcriber** (`transcriber`): runs real Faster-Whisper (`base.en`, CPU
  `int8`, 8 threads) with word-level timestamps and stores segments and words
  in SQLite. Runtime metrics (model load time, elapsed time, real-time factor,
  peak RSS) are stored in `transcripts.metrics_json` and exposed by the API.
- **Clip Detector** (`clip_detector`): scores sentence-aligned 20-60 s
  passages with the explicit deterministic `viral-rubric-v1` rubric (hook
  strength 25%, self-containedness 20%, emotional/payoff arc 20%, quotable
  density 20%, length fit 15%). It snaps boundaries to word/sentence
  timestamps, stores the 0-100 Viral Score, subscores, extracted features and
  per-clip rationale in SQLite, selects distinct non-overlapping clips by
  content hash, and is idempotent. There is no LLM call and no fabricated
  qualitative pass; Ollama is optional and not used.
- **Editor** (`editor`): re-runs the rights gate, then renders a real
  1080x1920 30 fps H.264 MP4 with FFmpeg from the licensed episode audio and
  cover artwork: vertical center crop, breathing zoom with deterministic zoom
  pulses on key spoken words, burned-in word-synced ASS captions in bold Arial
  Black "Hormozi" style with important words coloured yellow, and AAC audio
  normalised with `loudnorm`. FFmpeg elapsed time and peak RSS are measured and
  stored in `renders.metrics_json`.
- **Quality Gate** (`quality_gate`): measures the produced file with FFprobe
  and FFmpeg loudnorm analysis: file integrity, 1080x1920 9:16, H.264 yuv420p,
  30 fps, expected duration, present AAC audio stream, integrated loudness and
  true peak in range, and ASS subtitle events aligned to word timestamps within
  tolerance. A failed render is marked `rejected` with `qc_status = failed` and
  the measured reasons in SQLite.
- **SEO Agent** (`seo`): deterministic `deterministic-seo-v1` metadata derived
  from the actual clip transcript and recorded licence/attribution. Title is
  cleaned from the opening hook sentence (<= 100 chars); description quotes the
  clip and includes the required source credit, licence link, evidence URL and
  hashtags; up to 15 tags and 5 hashtags come only from spoken content words and
  are bounded to YouTube limits (tags <= 450 chars configured, YouTube max 500).
  One idempotent `seo_metadata` row per clip; re-runs with unchanged inputs do
  not duplicate or alter it. No LLM is called and no metadata is invented.
- **YouTube OAuth + Publisher** (`publisher`): installed-app OAuth 2.0 with PKCE,
  single-use persisted state (10-minute expiry), loopback callback, offline
  access and token refresh; official YouTube Data API v3 resumable uploads with
  session URI and bytes-sent persisted per clip so an interrupted upload
  resumes. Publishing fails closed unless the clip has a QC-passed render,
  stored SEO metadata and ready OAuth credentials/scopes. Missing credentials
  are recorded on the per-clip publication row as a non-retryable failure with
  the exact blocker text; no upload is attempted and no video ID is fabricated.
- **Analytics Agent** (`analytics`): calls the real YouTube Analytics API v2
  (`youtubeanalytics.reports.query`) for published video IDs and stores dated
  view, watch-time, retention, engagement and subscriber snapshots. When nothing
  is published it returns an explicit `no_published_videos` result without
  calling Google or touching weights. Calibration uses only real snapshots with
  `average_view_percentage` for at least two published clips, ranks clips into
  high/low performers, and applies a bounded deterministic weight shift
  (`rank-half-weight-shift-v1`, max +/-15% factor per dimension, normalised);
  each change is logged as an insight plus one active
  `scoring_weight_adjustments` row that the Clip Detector loads for future
  scoring. No synthetic metrics are ever generated.
- **APScheduler automation** (`shorts_factory/scheduler.py`): three persisted
  jobs — `durable_task_worker` (default every 1 s, one task at a time),
  `pipeline_tick` (default every 6 h) and `analytics_sync` (default every
  12 h). Job definitions, intervals, next/last run times, status and errors are
  stored in SQLite and rebuilt on process start. A pipeline sweep enqueues
  Researcher for active verified RSS feeds, Clip Detector for transcribed
  episodes without clips, SEO for QC-passed clips without metadata, Publisher
  retries only when OAuth is ready, and Analytics only when published videos
  exist. The API lifespan starts APScheduler when `SF_WORKER_ENABLED` and
  `SF_SCHEDULER_JOBS_ENABLED` are true; all work is ordinary idempotent durable
  tasks, executed sequentially to respect the 16 GB RAM target.
- **CLI** with `serve`, `init-db`, `check`, `research`, `produce`, `auth`, `seo`,
  `publish`, `analytics` and `scheduler` (`status` / `tick` / `run`) commands.
  `research` runs Researcher -> Transcriber; `produce` runs Clip Detector ->
  Editor -> Quality Gate; the remaining commands submit the same durable tasks
  used by the scheduler.
- **React + TypeScript dashboard** that displays live API data for health,
  blockers, system memory and the pipeline catalog. The new SEO, publication,
  analytics and scheduler surfaces are exposed through the REST API and CLI;
  dedicated dashboard views for them are not built yet.

## Tech stack

- **Backend:** Python 3.12, FastAPI, Uvicorn, Pydantic Settings, SQLite (WAL,
  versioned SQL migrations), APScheduler and `httpx`.
- **AI and media:** Faster-Whisper (CTranslate2 CPU `int8`), FFmpeg/FFprobe,
  PyAV, OpenCV (headless) and optional Ollama.
- **YouTube:** Google API Python Client, `google-auth-oauthlib` (installed-app
  OAuth 2.0 with PKCE), YouTube Data API v3 and YouTube Analytics API v2.
- **Frontend:** React 19, TypeScript and Vite.
- **Testing and tooling:** pytest, pytest-asyncio, ruff and GitHub Actions CI.

## Proven on a real episode

Run on 2026-12-21 against The Ridge Podcast episode #101, verified as
CC BY 4.0 from `https://theridgepodcast.com/about`.

| Field | Result |
|---|---|
| Source | The Ridge Podcast — `https://theridgepodcast.com/` |
| Licence evidence | `https://theridgepodcast.com/about` (CC BY 4.0; "Unless otherwise noted, all recordings are published under a Creative Commons Attribution 4.0 (CC-BY 4.0) license") |
| Episode | #101 — Dr. Carolyn Ward: Blue Ridge Parkway Foundation, Forestry, Appalachia, Fundraising, Culture, Tourism |
| Audio | 17,910,835 bytes, 1410.335 s (23.5 min), SHA-256 `06ad2999aad293038b5088b11913278b88050eb68a492015a37f26d0d98db93f` |
| Transcription | Faster-Whisper `base.en`, CPU `int8`, 8 threads, beam 5; 231 segments, 4068 words; 156.92 s elapsed, RTF 0.111, peak RSS 1418.2 MB |
| Clip detection | 1,598 candidate passages scored; 3 distinct non-overlapping clips stored with scores 82.60, 82.45 and 81.23 / 100; deterministic rubric only |
| Rendered Short | Clip #1, 208.92-251.58 s (42.66 s), score 82.60; `data/renders/clip-1-v1.mp4` |
| Render file | 9,070,134 bytes; FFprobe: 1080x1920, 30/1 fps, H.264 yuv420p, AAC 48 kHz stereo, duration 42.666667 s |
| Render resources | FFmpeg 38.02 s elapsed, **1078.4 MB peak RSS** (budget 1200 MB, i7-13700H CPU, 6 threads, `veryfast`, CRF 20) |
| Captions | 138 ASS events / 50 groups / 138 clip words; 63 events with yellow important words; 33 important words recorded; bold Arial Black style |
| Quality Gate | **9/9 measured checks passed**: file integrity, ffprobe, 1080x1920, H.264 yuv420p, 30 fps, duration, AAC audio, loudness (-16.53 LUFS integrated, -4.47 dBTP), subtitle alignment (138/138 words, 100% coverage, max error 0 ms) |
| Idempotent re-run | Same CLI key returned `ok=true`, `created=false`, no new tasks/clips/renders; counts stayed 3 clips, 3 current scores, 1 render, 8 tasks |

The episode is audio-only, so the real visual source is the episode's own cover
artwork (downloaded from its `thumbnail_url` and cached under
`data/thumbnails/`), cropped/reframed to 9:16; two deterministic zoom pulses
are applied around the strongest spoken words. Extracted frames at 1, 10, 22
and 40 s are in `data/reports/frames/` (contact sheet and individual JPEGs).

Artifacts and live endpoints:

- `GET /api/clips`, `GET /api/clips/{id}`, `GET /api/podcasts/1/clips` — clips,
  rubric scores, reasoning and render status
- `GET /api/renders`, `GET /api/renders/{id}`, `GET /api/clips/{id}/renders` —
  renders, edit plans, measured metrics and QC reports
- `GET /api/renders/1/file` — download `clip-1-v1.mp4`
- `GET /api/renders/1/thumbnail` — extracted thumbnail JPEG
- `GET /api/podcasts/1/transcript` — full transcript, segments and words
- `GET /api/sources/1`, `GET /api/tasks?limit=10` — licence evidence, durable
  task timeline and metrics
- `GET /api/clips/1/seo`, `POST /api/clips/1/seo` — stored SEO metadata and
  durable SEO Agent submission
- `GET /api/publications`, `GET /api/clips/1/publication`,
  `POST /api/clips/1/publish` — publication records, OAuth readiness and
  guarded publish submission
- `GET /api/youtube/status`, `POST /api/youtube/oauth/start`,
  `GET /api/youtube/oauth/callback` — OAuth preflight and installed-app PKCE flow
- `GET /api/analytics/summary`, `GET /api/analytics/snapshots`,
  `GET /api/analytics/insights`, `POST /api/analytics/sync` — analytics
  coverage, real snapshots, logged calibration and guarded sync trigger
- `GET /api/scheduler/status`, `POST /api/scheduler/start`,
  `POST /api/scheduler/stop`, `POST /api/scheduler/tick` — persisted APScheduler
  control and deterministic pipeline sweep

### SEO, publisher blocker, analytics and scheduler on the same Short

Verified against the live SQLite database and running API on 2026-12-21:

| Stage | Result |
|---|---|
| SEO Agent (`seo:clip:1`, task #10) | Succeeded; stored `seo_metadata` #1 for clip #1 / render #1 with model `deterministic-seo-v1` / `seo-deterministic-v1`; title `Do you rely on donations?`; 15 tags from spoken words (98/500 chars); 5 hashtags; description quotes the transcript and carries The Ridge Podcast credit, CC BY 4.0 link, original episode URL and rights evidence URL |
| Publisher (`publish:clip:1`, task #11) | Failed closed as designed; publication #1 status `failed`, `youtube_video_id = NULL`, `upload_bytes_sent = 0`, error lists both missing files: `secrets/youtube_client_secret.json` and `secrets/youtube_token.json`; no network upload attempted |
| Analytics (`analytics:cli:...`, task #14) | Succeeded honestly with `status = no_published_videos`, `published_video_count = 0`, `snapshots_created = 0`, `real_data_available = false`; calibration returned `created = false, reason = no_published_videos, sample_size = 0`; tables hold 0 snapshots, 0 insights, 0 weight adjustments |
| Scheduler | 3 persisted jobs (`durable_task_worker` 1 s, `pipeline_tick` 21600 s, `analytics_sync` 43200 s); API lifespan left scheduler `running = true`; live `POST /api/scheduler/tick?include_research=false&drain=true` returned `ok = true`, pipeline `idle` with `publisher_retry.reason = youtube_oauth_not_ready` for clip #1, analytics `no_published_videos`, 0 tasks executed/failed; durable task counts 10 succeeded / 2 failed (the two intentional Publisher blocker attempts) |
| Automated suite | `ruff check shorts_factory tests` clean; `pytest` 88 passed |

## Current blockers and not yet verified live

- **YouTube OAuth client secrets and token are absent**
  (`secrets/youtube_client_secret.json`, `secrets/youtube_token.json`). Live
  upload, YouTube processing/scheduling checks, live Analytics API snapshots and
  real-data calibration have not run; those network paths are covered only by
  mocked-transport tests. The publication row truthfully shows `failed` with the
  blockers and no video ID.
- **Ollama model is not installed.** Ollama 0.32.6 is installed and listening on
  `127.0.0.1:11434`, but `ollama pull qwen2.5:7b-instruct` fails with
  `tls: failed to verify certificate: Le fichier spécifié est introuvable.` on
  this host. The optional qualitative LLM pass remains unused and no Ollama
  inference speed or memory is claimed.
- **No publication or performance data exists yet.** Analytics snapshots and
  scoring calibration are empty until a real YouTube upload succeeds and
  accumulates retention data. Nothing is fabricated.
- **Dashboard views** for SEO, publications, analytics and scheduler are not
  built; use the REST API or CLI.
- **Hardening roadmap:** two-pass loudnorm tuning, QSV-vs-x264 benchmarking, a
  longer unattended run, backup/restore and Windows service/task scripts remain
  future work.

## Quick start (Windows, PowerShell)

Requirements: CPython 3.12 (3.12.x), Node.js 20+ (tested on 24.22.1), FFmpeg and
FFprobe on `PATH`.

```powershell
# 1. Create the virtual environment with CPython 3.12
py -3.12 -m venv .venv

# On the audited machine CPython 3.12 is not registered with `py`; it is the
# existing uv-managed runtime, so this equivalent command was used instead:
# & "$env:APPDATA\uv\python\cpython-3.12-windows-x86_64-none\python.exe" -m venv .venv

# 2. Install the exact tested dependency set
.\.venv\Scripts\python.exe -m pip install -r requirements.lock

# On the audited machine pip's default HTTPS index access fails; this worked:
# .\.venv\Scripts\python.exe -m pip install -r requirements.lock `
#   --trusted-host pypi.org --trusted-host files.pythonhosted.org

# 3. Install and build the dashboard
Push-Location dashboard
npm install
npm run build
Pop-Location

# 4. Start the API (creates data directories and applies migrations)
.\.venv\Scripts\python.exe -m shorts_factory serve
```

Run the research-to-transcript pipeline from another terminal:

```powershell
.\.venv\Scripts\python.exe -m shorts_factory research `
  --show-url https://theridgepodcast.com/ `
  --max-episodes 1 --min-episode-seconds 120 --max-episode-seconds 1500 `
  --key research:licensed-podcast-slice:v1
```

Produce a quality-checked vertical Short from the stored transcript:

```powershell
.\.venv\Scripts\python.exe -m shorts_factory produce --podcast-id 1
```

Run SEO, the guarded Publisher, Analytics and the scheduler:

```powershell
# Deterministic English metadata from the clip transcript + licence record
.\.venv\Scripts\python.exe -m shorts_factory seo --clip-id 1

# Refuses with exact blockers until YouTube OAuth files exist
.\.venv\Scripts\python.exe -m shorts_factory publish --clip-id 1

# Fetches real YouTube Analytics snapshots once videos are published
.\.venv\Scripts\python.exe -m shorts_factory analytics

# Inspect persisted jobs; run one sweep; or block running APScheduler
.\.venv\Scripts\python.exe -m shorts_factory scheduler status
.\.venv\Scripts\python.exe -m shorts_factory scheduler tick --skip-research
.\.venv\Scripts\python.exe -m shorts_factory scheduler run
```

To enable live publishing, create a Google Cloud OAuth client of type
**Desktop app**, enable **YouTube Data API v3** and **YouTube Analytics API**,
save the downloaded JSON as `secrets/youtube_client_secret.json`, then run
`.\.venv\Scripts\python.exe -m shorts_factory auth` (or
`GET /api/youtube/oauth/start` with the API callback). The token is stored at
`secrets/youtube_token.json` with a refresh token. Both files are gitignored.
Publishing defaults to `private` (`SF_YOUTUBE_PRIVACY_STATUS`). The API server
starts the persisted APScheduler jobs on startup when `SF_WORKER_ENABLED` and
`SF_SCHEDULER_JOBS_ENABLED` are true; they can also be controlled with the
`/api/scheduler/*` routes.

On first transcription the official Faster-Whisper model files are downloaded
from Hugging Face into `data/models/faster-whisper-base.en/` (using `httpx`
because `huggingface_hub`'s HTTP transport fails on this host). Episode artwork
is downloaded from the episode's `thumbnail_url` and cached under
`data/thumbnails/`. No model weights or render outputs are fabricated.

Open:

- Dashboard: <http://127.0.0.1:8000/app/>
- API docs: <http://127.0.0.1:8000/docs>
- Health: <http://127.0.0.1:8000/api/health>
- Transcript: <http://127.0.0.1:8000/api/podcasts/1/transcript>
- Clips: <http://127.0.0.1:8000/api/clips>
- Renders: <http://127.0.0.1:8000/api/renders>
- Rendered MP4: <http://127.0.0.1:8000/api/renders/1/file>
- SEO metadata: <http://127.0.0.1:8000/api/clips/1/seo>
- Publications: <http://127.0.0.1:8000/api/publications>
- YouTube OAuth status: <http://127.0.0.1:8000/api/youtube/status>
- Analytics summary: <http://127.0.0.1:8000/api/analytics/summary>
- Scheduler status: <http://127.0.0.1:8000/api/scheduler/status>

If the dashboard has not been built, `/` returns service metadata and the API
works on its own. For dashboard hot-reload development, keep the API running
and start Vite in a second terminal:

```powershell
.\scripts\run-dashboard.ps1   # http://localhost:5173/app/
```

You can also use `.\scripts\run-api.ps1` instead of invoking Python directly.
Copy `.env.example` to `.env` to change settings; every variable uses the
`SF_` prefix.

## Verify

```powershell
.\.venv\Scripts\python.exe -m ruff check shorts_factory tests
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m shorts_factory check   # live capability report (JSON)
```

`check` exits `1` while required pieces are missing. On the audited machine
Ollama 0.32.6 is reachable but `qwen2.5:7b-instruct` is not installed (the
model pull fails TLS certificate verification), and the YouTube client secrets
and token files are absent.

## Project layout

```text
shorts_factory/
  agents/base.py             BaseAgent contract, TaskSpec/AgentTask/AgentResult
  agents/                    researcher, rights_gate, ingestor, transcriber,
                             clip_detector, editor, quality_gate, seo, publisher,
                             analytics
  orchestrator/              Durable task store, registry, retry and recovery
  pipeline/stages.py         Ten-stage catalog and dependencies
  research.py                Feed/show-page discovery and license evidence capture
  licenses.py                Creative Commons / public-domain recognition
  rights.py                  Deterministic rights gate and audit log
  ingestion.py               Resumable downloads and content-identity dedupe
  transcription.py           Faster-Whisper transcription and SQLite persistence
  model_store.py             Official Faster-Whisper model provisioning via httpx
  clipping.py                Deterministic viral rubric, candidate windows, dedupe;
                             loads the active analytics-calibrated weights
  rendering.py               ASS captions, vertical FFmpeg render, loudnorm, metrics
  quality.py                 Measured FFprobe/loudnorm/ASS quality gate
  seo.py                     Deterministic title/description/tags/attribution
  youtube_auth.py            Installed-app PKCE OAuth, token storage/refresh, preflight
  youtube_api.py             Shared YouTube API error/response parsing
  publishing.py              Guarded resumable YouTube Data API v3 uploads
  analytics.py               YouTube Analytics snapshots and bounded calibration
  scheduler.py               Persisted APScheduler jobs over the durable queue
  api/                       FastAPI app, routes and response schemas
  capabilities.py            Live probes for tools, packages, Ollama, OAuth files
  config.py                  SF_* settings
  database.py                SQLite connections, migrations and health
  migrations/                SQL schema migrations v1, v2, v3 and v4
  __main__.py                CLI: serve | init-db | check | research | produce |
                             auth | seo | publish | analytics | scheduler
dashboard/                   React + TypeScript + Vite status dashboard
docs/                        Architecture and measured environment findings
scripts/                     PowerShell helpers for API and dashboard dev servers
tests/                       Pytest suite
```

## Configuration

Defaults target the audited laptop and local-only operation (API binds
`127.0.0.1`):

- Ollama: `http://127.0.0.1:11434`, model `qwen2.5:7b-instruct` (Ollama 0.32.6
  is installed and reachable, but the model is not installed; it is not needed
  for the deterministic clip detector or SEO agent).
- Faster-Whisper: `base.en`, CPU, `int8`, 8 threads, beam size 5, English.
  Measured on the 16 GB / Intel Iris Xe target: RTF 0.111 and peak RSS
  ~1.42 GB for a 23.5-minute episode.
- Clips: max 3 candidates, render top 1, 20-60 s bounds.
- Video: 1080x1920, 30 fps, `libx264` default (`h264_qsv` selectable but
  unverified), `veryfast` preset, CRF 20, 6 threads, render peak RAM budget
  1200 MB.
- Audio/QC: `loudnorm` target I=-14 LUFS, TP=-1.5 dBTP, LRA=11; QC accepts
  -17..-12 LUFS integrated, true peak <= -0.5 dBTP, duration tolerance
  400 ms, subtitle alignment tolerance 70 ms, minimum file size 100,000 bytes.
- Task orchestration: default 3 attempts; retry delay
  `min(SF_TASK_RETRY_MAX_SECONDS, SF_TASK_RETRY_BASE_SECONDS * 2^(attempt-1))`
  (defaults 5 s base, 300 s cap).
- Automation: worker poll 1 s, batch limit 1, pipeline sweep every 21600 s
  (6 h), analytics sync every 43200 s (12 h), `SF_AUTOMATION_MAX_EPISODES=1`,
  research sweep enabled, scheduler jobs enabled on API startup.
- YouTube OAuth files: `secrets/youtube_client_secret.json` and
  `secrets/youtube_token.json` (both gitignored and currently absent), default
  redirect `http://127.0.0.1:8000/api/youtube/oauth/callback`, scopes
  `youtube.upload`, `youtube.readonly` and `yt-analytics.readonly`, category
  `22`, privacy `private`, 8 MiB resumable chunks, 120 s upload timeout and
  365-day analytics lookback.
- SEO limits: title <= 100 chars, description <= 5000 chars, <= 15 tags within
  450 chars, <= 5 hashtags.

## Current environment blockers

The live health probe reports `capabilities.ready = false` because of three
honest blockers:

1. `Ollama model 'qwen2.5:7b-instruct' is not installed.` The Ollama 0.32.6
   daemon is installed and listening on `127.0.0.1:11434`, but pulling the model
   fails with `tls: failed to verify certificate: Le fichier spécifié est
   introuvable.` on this host. The optional qualitative LLM pass is unused and
   no inference benchmark is claimed.
2. `secrets/youtube_client_secret.json` is missing.
3. `secrets/youtube_token.json` is missing.

These block LLM-backed stages and live YouTube operations, not research,
ingestion, transcription, clip detection, rendering, the deterministic quality
gate, deterministic SEO, analytics' honest no-data path or the local
automation scheduler. Details and the pip installation workaround are
documented in [docs/ENVIRONMENT.md](docs/ENVIRONMENT.md).

## Roadmap

- [x] **M0–M6:** foundation, researcher, rights gate, ingestion, transcription,
      clip detection, editor, quality gate, deterministic SEO, guarded
      publisher, analytics and persisted automation.
- [ ] Dashboard views for SEO metadata, publications, analytics and scheduler.
- [ ] Live YouTube publish, scheduling and Analytics validation once OAuth
      credentials are configured.
- [ ] Two-pass `loudnorm` tuning and QSV vs `libx264` benchmarking.
- [ ] Backup/restore and Windows service/task scripts.
- [ ] Optional LLM-assisted qualitative pass (blocked by Ollama model download).

## Contributing

Contributions are welcome. Open an issue to discuss a change, fork the
repository, create a feature branch, and make sure the checks pass before
opening a pull request:

```powershell
.\.venv\Scripts\python.exe -m ruff check shorts_factory tests
.\.venv\Scripts\python.exe -m pytest
```

Keep commits in Conventional Commits format (for example `feat: add ...`,
`fix: ...`, `docs: ...`). Never commit anything under `secrets/`, `.env`,
`data/` or generated media.

## Author

Created by [@zuiehz90-design](https://github.com/zuiehz90-design).

## License

MIT — see [LICENSE](LICENSE).
