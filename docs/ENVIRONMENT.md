# Environment Findings

Captured on this Windows workstation on 2026-12-21 before writing the scaffold.
Nothing below is assumed: every row comes from a command run on this machine.
Values marked "at inspection" can drift (especially free RAM and disk space).

## Measured hardware and OS

| Item | Finding | How it was checked |
|---|---|---|
| OS | Windows 11, build 10.0.26200 (`MINGW64_NT-10.0-26200` in Git Bash) | `uname -a`, PowerShell `Win32_OperatingSystem` |
| CPU | 13th Gen Intel Core i7-13700H, 14 cores, 20 logical processors | `Win32_Processor`, `nproc` (20) |
| RAM | 15.64 GiB visible total (`16017 MB` in psutil); 0.52 GiB free physical at first check; psutil reported 1421 MB, then 1072 MB available in later/live health probes | PowerShell `Win32_OperatingSystem`, psutil via the health probe |
| GPU | Intel(R) Iris(R) Xe Graphics, `AdapterRAM` 2,147,479,552 bytes (~2.0 GiB reported); two DisplayLink USB devices; no NVIDIA GPU | `Win32_VideoController`, no `nvidia-smi` |
| Disk (C:) | 953 GB total, 674 GB free at inspection | `df -h /c` |
| Working directory | `dev\youtube-ai` under the user profile (now a Git repository tracking `main`) | `pwd`, `git status` |

The GPU is integrated and shared-memory based. Whisper therefore runs on CPU
with CTranslate2; CUDA is not an option. The FFmpeg build also exposes
`h264_qsv` (Intel Quick Sync), but hardware encoding has not been validated yet,
so the project default stays `libx264`.

## Measured Faster-Whisper run (2026-12-21)

The first real pipeline run transcribed a Creative Commons episode on this
machine. Model choice was verified by measurement rather than assumption:
Faster-Whisper `base.en`, CTranslate2 **CPU `int8`**, 8 CPU threads, beam size
5, English, word timestamps enabled, `vad_filter=false`.

| Metric | Measured value |
|---|---|
| Source / licence | The Ridge Podcast, CC BY 4.0 (`https://theridgepodcast.com/about`) |
| Episode audio | 17,910,835 bytes, 1410.335 s (23.5 min), SHA-256 `06ad2999aad293038b5088b11913278b88050eb68a492015a37f26d0d98db93f` |
| Transcript | 231 segments, 4068 words, language `en` with probability 1.0 |
| Model files | `data/models/faster-whisper-base.en/` (official Systran files: `model.bin` 145 MB, `tokenizer.json` 2.1 MB, `vocabulary.txt`, `config.json`) |
| Model load | 0.8 s |
| Transcription | 156.12 s (elapsed 156.92 s including model load) |
| Real-time factor | 0.111 (about 9x faster than real time) |
| Memory | RSS 58.9 MB before, 199.1 MB after model load, **1418.2 MB peak**, 241.5 MB after; system RAM 16017 MB total |

`base.en` was chosen as the default because it produced a complete word-level
transcript at ~1.42 GB peak RSS, leaving substantial headroom on the 16 GB
target. Model signals were downloaded directly from the official Hugging Face
repository with the project's `httpx` client because `huggingface_hub`'s HTTP
transport fails with an OpenSSL access violation on this host. PyAV is pinned
to `av==18.1.1` so `faster-whisper==1.2.1` can open media files.

## Measured clip detection, render and quality gate (2026-12-21)

The same CC BY 4.0 episode was then processed by the real durable chain
Clip Detector -> Editor -> Quality Gate from its stored transcript (podcast #1,
transcript #1).

| Metric | Measured value |
|---|---|
| Clip candidates | 1,598 sentence-aligned 20-60 s windows scored deterministically in 0.48 s |
| Selected clips | 3 distinct non-overlapping clips: 208.92-251.58 s (42.66 s, score 82.60), 832.02-871.10 s (39.08 s, score 82.45), 95.68-135.00 s (39.32 s, score 81.23) |
| Rubric provenance | `viral-rubric-v1` / `deterministic-rubric-v1`; no LLM call; `qualitative_pass = not_used_deterministic_only` |
| Render runtime | FFmpeg 38.02 s elapsed (editor task 38.45 s), **1078.4 MB peak RSS** vs 1200 MB configured budget, 6 threads, `libx264` preset `veryfast`, CRF 20 |
| Output | `data/renders/clip-1-v1.mp4`: 9,070,134 bytes, 1080x1920, 30/1 fps, H.264 yuv420p, AAC 48 kHz stereo, duration 42.666667 s, bitrate 1,700,650 bps |
| Captions | `data/renders/clip-1-v1.ass`: 138 events, 50 groups, 33 important words, 63 events with yellow important words, bold Arial Black 88 px |
| Visual source | Episode cover artwork 3000x3000 PNG (1,064,701 bytes) cached under `data/thumbnails/artwork-5c9a063ce2233f38d81812bd.png`, scaled/cropped to 9:16; two zoom pulses at 5.29-6.88 s and 40.93-42.70 s |
| Audio loudness | Measured encoded file: -16.53 LUFS integrated, -4.47 dBTP true peak, LRA 2.3 LU (single-pass `loudnorm` target I=-14, TP=-1.5, LRA=11; QC window -17..-12 LUFS, peak <= -0.5 dBTP) |
| Quality Gate | 9/9 checks passed: file integrity, ffprobe parse, resolution, video codec, fps, duration, audio stream, loudness, subtitle alignment (138/138 words, 100% coverage, max error 0 ms, tolerance 70 ms) |
| Extracted frames | `data/reports/frames/frame-1s.jpg`, `frame-10s.jpg`, `frame-22s.jpg`, `frame-40s.jpg` plus `contact-sheet.jpg`; all 1080x1920, artwork non-black, white caption pixels in the caption band, yellow highlight pixels present in 3 of 4 sampled frames |
| Idempotent re-run | Same key returned `ok=true`, `created=false`, no new tasks; SQLite counts unchanged (3 clips, 3 current scores, 1 render, 8 tasks) |

The source episode is audio-only, so the real rendered video uses the episode's
own cover artwork for the vertical frame rather than claiming video footage
that does not exist. The measured encoded integrated loudness is -16.53 LUFS
(inside the configured QC range but below the -14 LUFS single-pass target);
a two-pass loudnorm refinement is noted as future work rather than hidden.

## Measured SEO, publication preflight, analytics and scheduler (2026-12-21)

The real clip #1 and rendered Short from the section above were then passed
through the deterministic SEO Agent, the guarded YouTube Publisher, the
Analytics Agent and the persisted APScheduler automation. Every number below
comes from the live SQLite database, the running API at `127.0.0.1:8000`, or
the CLI on this machine.

| Check | Measured result |
|---|---|
| SEO Agent (`seo:clip:1`, task #10) | Succeeded; `seo_metadata` #1 for clip #1 / render #1; model `deterministic-seo-v1`, prompt version `seo-deterministic-v1`; title `Do you rely on donations?`; 15 tags from spoken words totalling 98/500 chars; 5 hashtags (`#Shorts`, `#Plate`, `#People`, `#One`, `#Care`); description quotes the transcript and includes The Ridge Podcast credit, CC BY 4.0 link, original episode URL and rights evidence URL |
| Publisher (`publish:clip:1`, task #11) | Failed closed as designed; publication #1 status `failed`, `youtube_video_id = NULL`, `upload_bytes_sent = 0`; error records both missing files `secrets/youtube_client_secret.json` and `secrets/youtube_token.json`; no upload request was made |
| Analytics (`analytics:cli:...`, task #14) | Succeeded with honest no-data result: `status = no_published_videos`, `published_video_count = 0`, `snapshots_created = 0`, `real_data_available = false`; calibration `created = false`, `reason = no_published_videos`, `sample_size = 0`; database holds 0 snapshots, 0 insights and 0 weight adjustments |
| Scheduler state and jobs | 3 persisted jobs: `durable_task_worker` interval 1 s, `pipeline_tick` 21600 s, `analytics_sync` 43200 s; API lifespan left scheduler `running = true`; durable task counts 10 succeeded / 2 failed (both intentional Publisher blocker attempts) |
| Scheduler tick (live API) | `POST /api/scheduler/tick?include_research=false&drain=true` at `2026-12-21T14:16:04.826Z` returned `ok = true`; pipeline `idle`, skipped research `disabled_for_this_tick`, publisher retry skipped with `reason = youtube_oauth_not_ready` for candidate clip #1; analytics `no_published_videos`; `executed_tasks = []`, `failed_tasks = []` |
| Ollama model pull attempt | Ollama 0.32.6 daemon reachable at `127.0.0.1:11434`; `ollama list` is empty and `ollama pull qwen2.5:7b-instruct` exits 1 with `pull model manifest: ... tls: failed to verify certificate: Le fichier spécifié est introuvable.` No model was downloaded |
| Code quality | `ruff check shorts_factory tests` passed; `pytest` 88 passed |

## Installed toolchain

| Tool | Finding | Notes |
|---|---|---|
| Python (launcher) | Python Install Manager 26.5 with CPython 3.14.6 (default) and 3.9.13 | `py -0p`; bare `python`/`python3` are not usable from Git Bash |
| Python (project) | CPython 3.12.16 at `%APPDATA%\uv\python\cpython-3.12-windows-x86_64-none\python.exe` | Existing uv-managed runtime; used to create `.venv` so no system Python was changed |
| pip | 26.3 in `.venv`; 26.1.2 in Python 3.14; 22.0.4 in Python 3.9 | pip TLS issue documented below |
| FFmpeg / FFprobe | `9.0-full_build-www.gyan.dev` | On `PATH`; filters confirmed: `ass`, `subtitles`, `zoompan`, `drawtext`, `loudnorm`, `dynaudnorm`, `compand`; encoders confirmed: `libx264`, `h264_qsv`, `aac` (also `h264_nvenc` in the build, unusable without NVIDIA) |
| Node.js / npm | Node `v24.22.1`, npm `11.19.1` | Installed via winget (`OpenJS.NodeJS.22`) |
| Git | `2.55.0.windows.5` | Present |
| Ollama | Installed 0.32.6 at `%LOCALAPPDATA%\Programs\Ollama\ollama.exe`; daemon listening on `127.0.0.1:11434`; **zero models** | Installed via winget during this pass; `ollama --version`; `ollama list` (empty); `netstat -ano` shows `127.0.0.1:11434` LISTENING; model pull fails with `tls: failed to verify certificate: Le fichier spécifié est introuvable.` |
| yt-dlp (system) | Not on `PATH` | Installed as Python package in the project venv instead |
| Network | PyPI simple index and npm registry returned HTTP 200 | `curl` reachability check |

## Why Python 3.12

The target stack needs wheels for `faster-whisper` (CTranslate2, onnxruntime,
av, tokenizers) and OpenCV. The dry-run resolution succeeded for CPython 3.12
on Windows; Python 3.14 was not adopted because it is not the verified target
and its pip failed during index access. `pyproject.toml` pins
`requires-python = ">=3.12,<3.13"`.

The project virtual environment is `.venv` (gitignored), created with:

```powershell
& "$env:APPDATA\uv\python\cpython-3.12-windows-x86_64-none\python.exe" -m venv .venv
```

`py install 3.12` was attempted first but timed out after 180 seconds without
installing anything; it was not retried.

## pip TLS issue on this host

Pip failed to fetch the PyPI index in this environment:

```text
OSError('exception: access violation writing 0x0000000000000048')
```

This occurred with pip 26.3 (in the new `.venv`), pip 25.3 after a downgrade
attempt, and pip 26.1.2 in Python 3.14. `urllib`, `curl` and Python 3.9's pip
22.0.4 could reach PyPI normally. Installing with:

```text
--trusted-host pypi.org --trusted-host files.pythonhosted.org
```

worked. Those flags were used only for the dependency installation; all
resolved versions are frozen in [requirements.lock](../requirements.lock).
This workaround reduces TLS host verification during installation and should
be removed once pip's default HTTPS path works on this machine.

## Locked dependency versions (installed and import-checked)

Key runtime versions from `requirements.lock`:

- FastAPI 0.168.3, Uvicorn 0.58.0, Pydantic Settings 2.16.4, HTTPX 0.29.0
- APScheduler 3.11.4
- Faster-Whisper 1.2.1, CTranslate2 4.9.4, ONNX Runtime 1.32.0, PyAV 18.1.1
- OpenCV headless 5.1.0.95, NumPy 2.5.5
- yt-dlp 2026.12.12
- google-api-python-client 2.204.1, google-auth-oauthlib 1.6.0
- psutil 7.2.2
- Dev tools: pytest 9.2.0, pytest-asyncio 1.3.0, Ruff 0.15.7

Verified with `python -m shorts_factory check`: FFmpeg, FFprobe, Faster-Whisper,
OpenCV, yt-dlp and the Google API client import successfully.

## Current blockers reported by the live probe

As of the final verification on 2026-12-21, `capabilities.ready` is `false` with
these three real blockers:

1. `Ollama model 'qwen2.5:7b-instruct' is not installed.` Ollama 0.32.6 is now
   installed and listening on `http://127.0.0.1:11434`, but `ollama list` is
   empty and `ollama pull qwen2.5:7b-instruct` fails with
   `tls: failed to verify certificate: Le fichier spécifié est introuvable.`
   (a host TLS certificate-store error). No other model is stored locally.
2. YouTube OAuth client secrets file is missing:
   `secrets/youtube_client_secret.json`.
3. YouTube OAuth token is missing: `secrets/youtube_token.json`.

All ten agents are implemented and registered at runtime: Researcher, Rights
Gate, Ingestor, Transcriber, Clip Detector, Editor, Quality Gate, SEO,
Publisher and Analytics. One real episode has been researched, rights-checked,
ingested, transcribed, turned into a QC-passed vertical Short on disk
(`data/renders/clip-1-v1.mp4`), given real deterministic SEO metadata, refused
by the Publisher with the exact missing-OAuth blockers, and checked by the
Analytics Agent's honest `no_published_videos` path. The persisted APScheduler
jobs run with the API and a live tick completed with no fabricated work. The
Faster-Whisper `base.en` weights are provisioned in
`data/models/faster-whisper-base.en/`.

The optional qualitative LLM pass was not used (clip scoring and SEO are
deterministic). No Ollama inference speed or memory was measured; downloading a
model that fits 16 GB RAM and benchmarking inference remains an environment
blocker alongside the two missing YouTube OAuth files. Live YouTube upload and
live YouTube Analytics collection/calibration cannot run until those OAuth
files exist; those network paths are covered by mocked-transport tests only.
The three blockers keep `capabilities.ready` false.
