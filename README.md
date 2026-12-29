# News Video Publisher

Security-first, high-throughput **automated newsroom video publishing platform** designed for **500–700+ videos/day** across multiple YouTube channels and Facebook Pages — powered by **PostgreSQL 16**, **Redis 7 + ARQ**, **Fact-Locked AI SEO (OpenAI / Gemini)**, and a **7-Tab Live Production Dashboard**.

## Key Features
- **Multi-Channel & Multi-Page Publishing:** 1-click **Sign in with Google** (permanent offline refresh tokens, never re-login) + automatic multi-page Facebook Graph API import.
- **Network-Drop-Proof Chunked Uploads:** 32 MB resumable YouTube streaming + 3-phase resumable Facebook uploads + 8 MB disk-streaming dashboard uploads (handles 10–15 GB videos with ~16–32 MB RAM).
- **Rich Fact-Locked Newsroom AI SEO:** Generates 15–22 bilingual tags, 8–12 hashtags, structured 3-part YouTube description, playlist routing, and platform captions without hallucinating facts.
- **Media Automation Suite:** Local `$0` Whisper Speech-to-Text + `.srt` subtitles, Auto Sharp-Frame Thumbnailer, 16:9 → 9:16 Head-Safe Shorts/Reels Converter, and GPU Smart Optimizer (NVIDIA NVENC / Intel VAAPI).
- **Newsroom Controls & Security:** Breaking News priority queue (`breaking_` prefix), smart subfolder routing (`inbox/sports/`), `ffprobe` quality gate, sensitive-news 2-step approval queue, RBAC roles (`editor` / `chief` / `admin`), Redis Kill Switch, and optional Cloudflare R2 staging + automated PostgreSQL backups.

---

## 1-Command Quick Start (After Cloning from GitHub)

### Prerequisites
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) + [DDEV](https://ddev.com/)
- Python 3.11+ (optional: [uv](https://docs.astral.sh/uv/) for 2-second installs)
- `ffmpeg` (for quality probe, auto-thumbnail, Shorts, and GPU optimization)

### Option A — Linux / macOS / Windows WSL2 (Recommended)
```bash
git clone <your-github-repo-url>
cd news_video_publisher
./scripts/start.sh
```
Then open **http://127.0.0.1:8787** in your browser!

### Option B — Native Windows (PowerShell)
```powershell
git clone <your-github-repo-url>
cd news_video_publisher
.\scripts\start_windows.ps1
```
The script automatically creates `.venv`, installs dependencies, starts DDEV (PostgreSQL 16 + Redis 7), syncs the database port into `.env`, runs migrations, launches all background workers, and opens **http://127.0.0.1:8787**!

---

## First-Time Configuration (Inside the Dashboard)
1. Open **http://127.0.0.1:8787** → **Tab 4 (`API Keys & Settings`)**:
   - Add your **OpenAI** (`gpt-4o-mini`) or **Gemini** (`gemini-2.0-flash`) API key.
   - Optionally enable **Cloudflare R2 Staging** (`ON`/`OFF`) and **GPU Fast Optimizer** (`ON`/`OFF`).
2. Open **Tab 2 (`Channels & Pages`)**:
   - Place your Google OAuth Desktop Client JSON in `secrets/youtube_client_secret.json` (or run `.venv/bin/python scripts/save_youtube_secret.py`).
   - Click **`+ Sign in with Google`** to permanently connect one or more YouTube channels.
   - Connect one or multiple **Facebook Pages**.
3. Open **Tab 7 (`Help & Guide`)** inside the dashboard for a full Bangla + English walkthrough of every button and workflow.

## Editor Export Convention
Drop files with the same base name into `data/inbox/` (or upload directly in **Tab 1**):
- `news_001.mp4` — Video (`.mp4`, `.mov`, `.mkv`)
- `news_001.txt` — Editor title/note *(optional — auto-transcribed via Whisper if omitted)*
- `news_001.jpg` — Thumbnail *(optional — auto-generated from sharpest frame if omitted)*
- Prefix with `breaking_` (or place in `data/inbox/breaking/`) for **Breaking News Priority**.
- Place in `data/inbox/sports/` (or any subfolder) for **Smart Channel Routing**.

## Running Tests
```bash
.venv/bin/pytest -v
.venv/bin/ruff check src tests
```

## Security
All `.env`, `secrets/`, videos, logs, and database backups are strictly ignored by `.gitignore` and never committed to Git. See [SECURITY.md](SECURITY.md) for the full threat model and incident response runbook.
