# Architecture

## Purpose and constraints

Shorts Factory is a local, open-source pipeline that turns **licensed English
podcast episodes** into 9:16 YouTube Shorts (1080x1920, 20-60 s) while keeping
the speakers' original voices. It targets one YouTube channel and one Windows
laptop (i7-13700H, 16 GB RAM, Intel Iris Xe, no CUDA), with no paid APIs.

Resource rules that follow from those constraints:

- **Serialize heavy work.** Only one heavy stage (transcription, LLM call or
  FFmpeg render) runs at a time, so Whisper and a 7B Ollama model never compete
  for the same RAM. The measured idle memory available at inspection was only
  about 1.4 GB, so peak memory is a first-class check before each stage.
- **CPU-first defaults.** Faster-Whisper `base.en` with `int8` on CPU
  (8 threads, beam 5), OpenCV headless, FFmpeg `libx264` (the binary also has
  `h264_qsv`; it stays opt-in until measured on this Iris Xe machine).
  `base.en` is the measured default: on a 23.5-minute episode it ran at
  RTF 0.111 with 1418 MB peak RSS on this 16 GB machine. Larger models can be
  selected with `SF_WHISPER_MODEL` when memory and latency allow.
- **Local LLM.** Ollama is configured as `qwen2.5:7b-instruct` with a short
  timeout. Ollama 0.32.6 is installed and reachable on this host, but the model
  is not downloaded because `ollama pull` fails TLS certificate verification
  here, so LLM-backed agents cannot run until that prerequisite is resolved. A
  3B fallback is a future option if 7B latency or memory is unacceptable.
- **Free and auditable.** No paid APIs, no hidden cloud services. YouTube
  uploads use the official Data API with the owner's own OAuth credentials.

## System overview

```text
                 +---------------------------+
   Browser  ---> | React dashboard (Vite/TS) | ---> /api/*
                 +-------------+-------------+
                               |
                 +-------------v-------------+
                 | FastAPI API (127.0.0.1)   |
                 | /api/health  /api/agents  |
                 +-------------+-------------+
                               |
          +--------------------+---------------------+
          |                                          |
+---------v----------+                    +----------v---------+
| Orchestrator       |  tasks/retries     | Capability probes  |
| - agent registry   |<-------------------| FFmpeg, packages,  |
| - durable queue    |                    | Ollama, OAuth files|
+---------+----------+                    +--------------------+
          | claims tasks, stores results + follow-ups
+---------v---------------------------------------------------+
| SQLite (WAL, foreign keys, STRICT tables, SQL migrations)   |
| sources/licenses -> podcasts -> transcripts -> clips ->     |
| scores -> renders -> publications -> analytics + tasks      |
+---------+---------------------------------------------------+
          |
+---------v---------------------------------------------------+
| Agents (BaseAgent contract)                                 |
| Researcher -> Transcriber -> Clip Detector -> Editor -> SEO |
| -> Publisher -> Analytics                                  |
| Deterministic gates: rights gate, quality-control gate     |
+---------+---------------------------------------------------+
          |
+---------v---------------------------------------------------+
| Local tools: FFmpeg/FFprobe, Faster-Whisper, OpenCV,        |
| Ollama, yt-dlp, YouTube Data API v3 (owner credentials)     |
+-------------------------------------------------------------+
```

## Pipeline and agents

The mission pipeline is:

```text
research -> rights check -> transcription -> selection -> editing
         -> quality control -> SEO -> publication -> analytics -> improvement
```

The catalog defines ten ordered stages: eight agent stages plus the
deterministic rights and quality-control gates. The gates are enforced by
ordinary code, not by an LLM's judgement. The quality-control stage runs as
`quality_gate`, a deterministic agent registered in the orchestrator.

| # | Stage key | Agent name | Responsibility | Status |
|---|---|---|---|---|
| 1 | `research` | `researcher` | Discover real English candidate shows via RSS feeds, official show pages and iTunes search; fetch official pages and record licence evidence URL, quoted excerpt and discovery metadata. | Implemented |
| gate | `rights_check` | `rights_gate` | Deterministic gate: fail closed unless an active source has reusable licence evidence and recorded terms; record every refusal reason in `rights_checks`. Runs before download/transcription. | Implemented |
| 2 | `ingestion` | `ingestor` | Re-run the gate, download cleared audio with resumable HTTP ranges, verify SHA-256 content identity and refuse duplicate episodes. | Implemented |
| 3 | `transcription` | `transcriber` | Re-run the gate, transcribe approved audio with Faster-Whisper word-level timestamps and persist segments, words and measured resources. Original voices are kept. | Implemented |
| 4 | `clip_detection` | `clip_detector` | Deterministically score sentence-aligned 20-60 s passages with the explicit `viral-rubric-v1` rubric (hook 25%, self-containedness 20%, emotional/payoff arc 20%, quotable density 20%, length fit 15%); store 0-100 Viral Score, subscores, features and rationale; select distinct non-overlapping clips by content hash. | Implemented (deterministic, no LLM) |
| 5 | `editing` | `editor` | Re-run the rights gate, then render a real 1080x1920 30 fps MP4 with FFmpeg: vertical reframing of episode artwork, zoom pulses on key words, word-synced ASS Hormozi captions with coloured important words, and `loudnorm` audio; measure elapsed time and peak RSS. | Implemented |
| gate | `quality_control` | `quality_gate` | Measure the produced file with FFprobe, loudnorm analysis and ASS parsing: integrity, 1080x1920 9:16, H.264 yuv420p, 30 fps, duration, AAC audio stream, loudness/true-peak range, subtitle alignment; persist pass/fail with measured reasons. | Implemented (deterministic gate agent) |
| 6 | `seo` | `seo` | Deterministically generate English title, description, tags, hashtags and licence attribution from the actual transcript and source record; validate against YouTube limits and store one idempotent `seo_metadata` row per clip. | Implemented (deterministic, no LLM) |
| 7 | `publishing` | `publisher` | Upload QC-passed renders via the official YouTube Data API v3 with installed-app PKCE OAuth, guarded preflight, resumable sessions and persisted publication state. | Implemented; live upload pending OAuth files |
| 8 | `analytics` | `analytics` | Capture real YouTube Analytics snapshots, compare predicted vs actual retention and log bounded scoring-weight calibration; report honestly when nothing is published. | Implemented; live data pending a published video |

The **rights gate** is deterministic and re-reads SQLite on every evaluation.
It requires all of: active source; linked license with
`commercial_use_allowed = 1` and `derivatives_allowed = 1`; valid HTTP(S)
evidence URL; recorded licence terms or quoted evidence excerpt; and, when an
episode is evaluated, that it belongs to the source. Stored status flags are
never trusted as a shortcut. Every evaluation appends an immutable
`rights_checks` row with structured reasons and an evidence snapshot; the gate
runs again inside Ingestor and Transcriber before any download or
transcription. Unknown or unverifiable rights fail closed. Attribution and
share-alike obligations are recorded on the license for later publication
stages.

## Agent contract

Defined in `shorts_factory/agents/base.py`:

- Every agent subclasses `BaseAgent`, declares `name` (matching a pipeline
  stage's `agent_name`), `title` and `description`, and implements
  `async def execute(task: AgentTask) -> AgentResult`.
- `AgentTask` is a frozen view of a claimed task: id, stage, agent name,
  idempotency key, attempt counters and JSON payload.
- `AgentResult` contains `output`, `artifacts` (kind/path/media type),
  `metrics`, optional `notes`, and `next_tasks`.
- Agents never update task rows or invoke other agents directly. They request
  follow-up work via `NextTask(agent_name, idempotency_key, payload, priority,
  max_attempts, delay_seconds)`; the orchestrator enqueues it atomically with
  task completion.
- Retry semantics: any exception (including `AgentError`) retries while
  attempts remain. `PermanentAgentError` and contract violations
  (`AgentContractError`) fail immediately. An unregistered agent fails
  permanently and honestly.
- Agents must be idempotent: an attempt can be retried after partial work and
  duplicate follow-up keys are ignored (`idempotency_key` is UNIQUE).

## Orchestrator and persistence

Implemented in `shorts_factory/orchestrator/core.py` and `store.py`:

- **Task lifecycle:** `queued -> running -> succeeded | failed`, with
  `running -> retrying -> running` for retryable failures. Each claim is an
  atomic conditional update that increments `attempt`.
- **Retry policy:** default 3 attempts; delay is
  `min(task_retry_max_seconds, task_retry_base_seconds * 2^(attempt-1))`
  (defaults: 5 s base, 300 s cap).
- **Deduplication:** task `idempotency_key`s, episode `(source_id, external_id)`,
  audio `content_sha256`, clip `dedupe_hash`, clip `(podcast_id, start_ms,
  end_ms)`, one current score per clip, and one publication per render are all
  enforced by unique constraints in SQLite.
- **Crash recovery:** on API startup, tasks left `running` by a stopped process
  are moved back to `retrying` (or `failed` if attempts are exhausted) with
  error type `TaskInterrupted`. Automatic execution of recovered tasks needs
  the scheduler milestone.
- **Background automation:** APScheduler 3.11.4 runs persisted interval jobs
  over the same durable queue (`shorts_factory/scheduler.py`). See the
  automation section below; the API lifespan starts and stops it with the
  application.

## Clip detection, rendering and quality gate

**Clip Detector (`shorts_factory/clipping.py`, `agents/clip_detector.py`).**
The stored word-level transcript is split into sentences snapped to word
timestamps. Every contiguous sentence run between 20 and 60 seconds is a
candidate (1,598 candidates on the proven 23.5-minute episode). Each candidate
receives five 0-100 subscores with an explicit documented formula:

- **Hook (25%)**: question/interrogative opening, early hook phrases,
  superlatives or numbers in the first sentence / first 12 seconds, with a
  penalty for filler openings.
- **Self-containedness (20%)**: clean sentence opening and closing, workable
  sentence count, no dangling pronouns/conjunctions, at least one concrete
  entity.
- **Emotional/payoff (20%)**: emotion vocabulary, payoff/contrast markers,
  question-then-payoff structure and concrete amounts.
- **Quotable density (20%)**: content-word ratio, lexical diversity, numbers,
  ASR confidence and filler penalties.
- **Length fit (15%)**: 100 inside 30-45 s, tapering to 70 at the 20 s and 60 s
  schema bounds.

The weighted total is the 0-100 Viral Score. Features, subscores, weights,
model (`deterministic-rubric-v1`) and a human-readable rationale are persisted
in `clip_scores` (the API exposes `features` and `rationale`). Selection is
greedy by score with overlap rejection and content-hash dedupe
(`clip_dedupe_hash` over normalized alphanumeric tokens). Re-running the
detector with the same or a new task key reuses existing clip and current-score
rows instead of duplicating them. No LLM is called; `qualitative_pass` is
reported honestly as `not_used_deterministic_only`.

**Editor (`shorts_factory/rendering.py`, `agents/editor.py`).** The Editor
re-runs the deterministic rights gate, then builds word-synced ASS captions
from `transcript_words` (one progressive event per word, max 4 words / 18 chars
per group, important words coloured yellow, bold Arial Black 88 px with outline
and shadow). Because the proven episode is audio-only, the visual source is the
episode's own artwork downloaded from `podcasts.thumbnail_url` and cached under
`data/thumbnails/`; it is scaled and centre-cropped to 9:16 and animated with a
breathing zoom plus deterministic zoom pulses around the two highest-importance
words. A plain colour fallback is used and recorded if an episode has no
artwork. Audio is trimmed to the clip and normalised with FFmpeg `loudnorm`
(I=-14, TP=-1.5, LRA=11), encoded as AAC 48 kHz stereo. Output is H.264
yuv420p, 1080x1920, 30 fps, `+faststart`. FFmpeg wall time and peak RSS are
sampled with psutil and stored in `renders.metrics_json`. A completed existing
render is reused instead of re-encoded.

**Quality Gate (`shorts_factory/quality.py`, `agents/quality_gate.py`).**
Every check measures the produced file or generated ASS file: file exists and
meets a minimum size, FFprobe parses a video stream, 1080x1920 (9:16), H.264
yuv420p, 30 fps, container/video/audio duration within 400 ms of the clip
duration, valid AAC audio stream, integrated loudness within -17..-12 LUFS and
true peak <= -0.5 dBTP via FFmpeg `loudnorm` analysis, and ASS events aligned
to transcript word start times within 70 ms with at least 95% word coverage,
monotonic order and coloured important words. All checks and measurements are
stored in `renders.qc_report_json`; failures set `renders.status = rejected`,
`qc_status = failed`, `clips.status = failed` and record the reasons in
`renders.error`.

## SEO, publishing, analytics and automation

**SEO Agent (`shorts_factory/seo.py`, `agents/seo.py`).** Generation is local
and reproducible (`deterministic-seo-v1` / `seo-deterministic-v1`). It loads the
clip's stored transcript words and source/licence record and:

- derives the title from the opening hook sentence, strips filler openings,
  normalises whitespace and bounds it to `SF_SEO_TITLE_MAX_LENGTH` (100);
- writes a description containing the clip quote, source credit (episode title,
  podcast, original episode URL), licence name/link and rights evidence URL,
  attribution requirement, a disclosure that captions/vertical framing/loudness
  processing were added, and hashtags; bounded to 5000 characters;
- extracts tags and hashtags only from content words actually spoken in the
  clip (stopwords and fillers removed, importance-ranked), bounded to 15 tags
  within 450 characters and 5 hashtags;
- rejects `<`/`>` and enforces YouTube limits before persisting; the SQL table
  also has CHECK constraints.

One row per clip lives in `seo_metadata` with the model, prompt version,
SHA-256 of the source text, rationale and category/privacy defaults. Re-running
with unchanged inputs returns the stored row without modification; a changed
transcript/licence updates it. No LLM call is made and no metadata is invented.
On the real clip #1 it produced title `Do you rely on donations?`, 15 tags
(98/500 chars), 5 hashtags and the CC BY 4.0 attribution block.

**YouTube OAuth and Publisher (`shorts_factory/youtube_auth.py`,
`publishing.py`, `agents/publisher.py`).** OAuth is the installed-app flow for
a Desktop-app Google Cloud client: authorization-code + PKCE (S256), random
single-use state persisted in `oauth_states` with a 10-minute expiry and
consumed atomically, loopback redirect, `access_type=offline` and the scopes
`youtube.upload`, `youtube.readonly`, `yt-analytics.readonly`. Tokens are stored
only in `secrets/youtube_token.json` (gitignored, chmod-best-effort) with
refresh support; credentials are never written to SQLite or logs. The preflight
reports exact blockers (missing client secrets, missing token, wrong client
type, missing scopes, missing refresh token).

Publishing refuses before any network call unless preflight is ready and the
clip has a QC-passed render plus stored SEO metadata. Otherwise it upserts a
per-clip YouTube publication row (`failed`, or `ready`/`uploading` as
appropriate) with the exact blockers and a non-retryable `PermanentAgentError`.
When ready it follows Google's real resumable upload protocol: initiate
`POST /upload/youtube/v3/videos?uploadType=resumable&part=snippet,status`, send
8 MiB `PUT` chunks with `Content-Range`, treat `308 Resume Incomplete` by
querying the persisted session offset, and complete on `200/201` with the real
video ID. The session URI, bytes sent and final response are persisted in
`publications`, so retries resume instead of restarting. It records
`youtube_video_id`, `youtube_url`, `published_at`, privacy status, category,
tags and the SEO model provenance. It never fabricates a video ID or claims an
upload that did not happen.

**Analytics Agent (`shorts_factory/analytics.py`, `agents/analytics.py`).**
With no published video IDs it returns `status = no_published_videos` without
calling Google, leaving snapshots, insights and weights untouched. For each
published video it queries `youtubeanalytics.reports.query` for views, estimated
minutes watched, average view duration/percentage, likes, comments, shares and
subscribers gained over the lookback window, then inserts a dated
`analytics_snapshots` row (`source = youtube_analytics_api`). Missing data is
reported as `videos_without_data`; errors are classified and honest.

Calibration (`analytics-calibration-v1` / `rank-half-weight-shift-v1`) uses
only the latest real snapshot per published clip that has
`average_view_percentage`. It needs at least two usable clips; it ranks them
into high and low performers, measures each rubric dimension's mean difference,
factor = `1 + 0.5 * signal` clamped to `[0.85, 1.15]`, multiplies the base
weights and renormalises to sum to 1. A change writes one `analytics_insights`
row plus one active `scoring_weight_adjustments` row (deactivating the previous
one in the same transaction) with full rationale and metrics. The Clip Detector
loads the active adjusted weights via `load_active_rubric_weights` and records
`analytics_calibration` provenance; re-running calibration on unchanged data
returns `already_applied` instead of duplicating rows. No synthetic metrics are
used.

**Automation scheduler (`shorts_factory/scheduler.py`).** APScheduler
`BackgroundScheduler` runs in the API process (one thread-pool worker, coalesced
jobs, max one instance) and is started/stopped by the FastAPI lifespan when
`SF_WORKER_ENABLED` and `SF_SCHEDULER_JOBS_ENABLED` are true. Three default jobs
are persisted in `scheduler_jobs` and rebuilt on every start with saved
`next_run_at` when still in the future:

| Job | Handler | Default interval | Purpose |
|---|---|---|---|
| `durable_task_worker` | `task_worker` | 1 s | Claim and execute at most `SF_WORKER_TASK_BATCH_LIMIT` due durable tasks, one heavy task at a time. |
| `pipeline_tick` | `pipeline_tick` | 6 h | Enqueue Researcher for active verified RSS feeds, Clip Detector for transcribed episodes without clips, SEO for QC-passed clips without metadata, Publisher retries only when OAuth preflight is ready; record skipped reasons otherwise. |
| `analytics_sync` | `analytics_sync` | 12 h | Enqueue Analytics only when published videos exist and OAuth is ready; otherwise return `no_published_videos` or `blocked`. |

All enqueued work is ordinary idempotent `TaskSpec` rows, so duplicate sweeps
collapse and retries/backoff are unchanged. Sweep slots use idempotency keys
bucketed by interval. `scheduler_state` persists enabled/started/stopped/last
tick state; `scheduler_jobs` persists last run/status/error. Deterministic
manual sweeps are available with `POST /api/scheduler/tick` or
`python -m shorts_factory scheduler tick`, and the CLI `scheduler run` blocks
with APScheduler running in the foreground.

## Data model

Defined in `shorts_factory/migrations/001_initial.sql`,
`002_research_rights_ingestion.sql`, `003_clips_renders_quality.sql` and
`004_seo_publishing_analytics_automation.sql` (schema v4, SQLite `STRICT`
tables, WAL, foreign keys ON):

- **Rights and sources:** `licenses`, `sources` (platform, feed URL,
  `site_url`, license link, rights status/evidence/notes,
  `discovery_evidence_json`), `podcasts` (episodes, media metadata, download
  path, checksum, lifecycle status) and append-only `rights_checks` (allowed,
  structured refusal reasons, evidence snapshot, policy version, checker).
- **Transcripts:** `transcripts` (one per episode, model/status/language,
  `metrics_json` with measured runtime resources), `transcript_segments`,
  `transcript_words` (word-level timestamps and probabilities for dynamic
  captions).
- **Clips and scores:** `clips` (time window constrained to 20-60 s, quote,
  hook, status, dedupe hash), `clip_scores` (five subscores, total 0-100,
  rationale, model, prompt version and `features_json` evidence; historical
  rows allowed, one current row).
- **Renders:** `renders` (version, paths, dimensions, codecs, edit plan JSON,
  `metrics_json` for measured FFmpeg runtime/RSS and output size, QC
  status/report and honest error reasons).
- **SEO:** `seo_metadata` (one row per clip: title, description, tags JSON,
  hashtags JSON, category, privacy, SEO model/prompt version, rationale,
  source text SHA-256).
- **Publications:** `publications` (one YouTube row per clip: render link,
  metadata, tags, hashtags, privacy/schedule, video ID/URL, SEO model
  provenance, `upload_session_uri`, `upload_bytes_sent`, upload response JSON,
  `analytics_synced_at`, exact error).
- **OAuth:** `oauth_states` (single-use PKCE state, verifier, redirect URI,
  scopes, expiry, consumed timestamp).
- **Analytics and calibration:** `analytics_snapshots` (dated real YouTube
  views, watch time, retention, engagement, subscribers per publication),
  `analytics_insights` (durable logged rationale/recommendations) and
  `scoring_weight_adjustments` (base/adjusted weights, sample size, method,
  rationale, metrics; partial unique index allows only one active row).
- **Automation:** `scheduler_jobs` (job definition, interval/cron, payload,
  enabled, next/last run, status/error) and singleton `scheduler_state`
  (enabled, started/stopped/last tick timestamps).
- **Orchestration:** `pipeline_runs`, `tasks` (payload/result/artifacts/metrics
  JSON, attempts, availability, error details, unique idempotency key).

Migrations are versioned SQL files applied atomically by `Database.migrate()`
and tracked in `schema_migrations`.

## API and dashboard

Current API surface:

- `GET /api/health` — 200 when API and database (including schema version) are
  healthy; returns system snapshot and live capability checks. `capabilities.ready`
  is true only when every blocker is absent. Missing optional/infrastructure
  pieces (Ollama, OAuth files) are reported as blockers, never hidden.
- `GET /api/agents` — registered agents and the ten-stage catalog; all ten
  agents register at runtime (Researcher, Rights Gate, Ingestor, Transcriber,
  Clip Detector, Editor, Quality Gate, SEO, Publisher, Analytics).
- `GET /api/sources`, `GET /api/sources/{id}`, `GET /api/rights/checks` —
  discovered sources, licence evidence and the rights-check audit log.
- `GET /api/podcasts`, `GET /api/podcasts/{id}`,
  `GET /api/podcasts/{id}/transcript` — episodes, processing metadata, stored
  transcript segments and word-level timestamps.
- `GET /api/clips`, `GET /api/clips/{id}`, `GET /api/podcasts/{id}/clips` —
  detected clips, current rubric score/features/rationale and render status.
- `GET /api/renders`, `GET /api/renders/{id}`, `GET /api/clips/{id}/renders` —
  rendered Shorts, edit plans, measured metrics and QC reports.
- `GET /api/renders/{id}/file`, `GET /api/renders/{id}/thumbnail` — download
  the MP4 (supports HTTP Range) and extracted JPEG thumbnail from storage.
- `GET /api/tasks`, `GET /api/tasks/{id}` — durable task history, results,
  metrics and errors.
- `GET /api/clips/{id}/seo`, `POST /api/clips/{id}/seo` — stored SEO metadata
  and durable SEO Agent submission (idempotent; returns stored metadata on
  repeated calls).
- `GET /api/publications`, `GET /api/clips/{id}/publication`,
  `POST /api/clips/{id}/publish` — per-clip YouTube records with OAuth
  readiness/blockers and guarded publish submission.
- `GET /api/youtube/status`, `POST /api/youtube/oauth/start`,
  `GET /api/youtube/oauth/callback` — OAuth preflight, PKCE authorization URL
  and callback token exchange.
- `GET /api/analytics/summary`, `GET /api/analytics/snapshots`,
  `GET /api/analytics/insights`, `POST /api/analytics/sync` — real-data
  coverage, snapshots, logged calibration and guarded sync trigger (honest
  no-data response when nothing is published).
- `GET /api/scheduler/status`, `POST /api/scheduler/start`,
  `POST /api/scheduler/stop`, `POST /api/scheduler/tick` — persisted APScheduler
  control and deterministic pipeline sweep.
- `/docs`, `/openapi.json` — interactive OpenAPI documentation.
- `/app/` — built React dashboard when `dashboard/dist/index.html` exists;
  otherwise `/` returns service metadata.

The dashboard calls only the core live endpoints. It shows runtime readiness,
blockers, system memory and the pipeline catalog; it does not display invented
clips, metrics or publications. The newer SEO, publication, analytics and
scheduler surfaces are REST/CLI only for now (dedicated dashboard views are a
future milestone).

## Local storage

```text
data/                    SQLite database, downloads, transcripts, renders, thumbnails
secrets/                 YouTube OAuth client secrets and token (gitignored)
shorts_factory/          Python backend package
dashboard/               React + TypeScript + Vite dashboard
docs/                    Architecture and measured environment notes
tests/                   Pytest suite
```

Default paths are resolved against the project root; absolute paths via
`SF_*` settings are also supported. The API binds `127.0.0.1` by default.

## Milestone status and roadmap

- **Milestone 0 — foundation (complete):** environment audit, architecture,
  config, SQLite schema/migrations, agent contract, durable orchestrator,
  health/capability API, CLI and status dashboard. Verified by unit/API tests
  and a live server check.
- **M1 — Researcher + rights gate + ingestion (implemented):** real feed,
  show-page and iTunes discovery, licence evidence capture, append-only
  rights-gate audit, resumable content-deduplicated episode downloads. The
  persisted APScheduler polling/sweep loop is implemented in M8 below.
- **M2 — Transcriber (implemented and measured):** Faster-Whisper `base.en`
  CPU `int8` transcription with word timestamps persisted to SQLite; proven
  on a real CC BY 4.0 episode (231 segments, 4068 words, RTF 0.111, peak RSS
  1418 MB).
- **M3 — Clip Detector (implemented and proven):** sentence-aligned windowing,
  explicit deterministic five-dimension viral rubric, persisted rationale and
  features, distinct non-overlapping selection, content-hash dedupe and
  idempotent re-runs. Proven on 1,598 candidates from the real transcript with
  3 clips stored (top score 82.60). The optional Ollama qualitative pass is
  not wired; Ollama remains an environment blocker.
- **M4 — Editor + Quality Gate (implemented and proven):** artwork-based
  vertical reframing, deterministic zoom motion, word-synced ASS captions with
  coloured important words, single-pass `loudnorm`, measured FFmpeg runtime/RSS
  and a nine-check measured QC gate. Produced and QC-passed
  `data/renders/clip-1-v1.mp4` (1080x1920, 30 fps, 42.66 s, 9.07 MB, 38.02 s
  FFmpeg, 1078.4 MB peak RSS, -16.53 LUFS integrated, 138/138 subtitle words
  aligned). Two-pass loudnorm tuning and QSV-vs-x264 benchmarking remain future
  optimisation work.
- **M5 — SEO (implemented and proven):** deterministic transcript-derived
  title/description/tags/hashtags with licence attribution, validation against
  YouTube limits and idempotent storage. Verified on real clip #1 (`Do you rely
  on donations?`, 15 tags, 5 hashtags, CC BY 4.0 credit).
- **M6 — Publisher (implemented; live upload blocked):** installed-app PKCE
  OAuth with single-use persisted state, token refresh, guarded preflight,
  resumable upload with persisted session offsets, publication tracking and
  exact blocker reporting. Mocked-transport tests cover upload/resume; the real
  clip #1 publication is recorded `failed` with missing OAuth files and no
  fabricated video ID.
- **M7 — Analytics + improvement (implemented; live data pending):** YouTube
  Analytics API snapshot ingestion, honest no-data reporting, and bounded
  logged rubric calibration using at least two real published videos with
  retention data, consumed by the Clip Detector through the active adjustment.
  Verified unit/API tests and the live `no_published_videos` path; live
  snapshots remain blocked until a video is published.
- **M8 — Automation and hardening:** persisted APScheduler jobs (task worker,
  pipeline sweep, analytics sync) start with the API and survive restarts;
  start/stop/tick verified live. Remaining hardening: longer unattended soak,
  Windows service/task scripts, backup/restore and full failure-injection run.
