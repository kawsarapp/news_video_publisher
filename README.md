# News Video Publisher

Security-first, high-throughput automated news video publishing pipeline built for **500–700+ videos/day** using **DDEV (PostgreSQL 16 + Redis 7)**, **Python 3.12 (`asyncio`)**, and **fact-locked AI SEO (Gemini / OpenAI)**.

## Quick Start (After Cloning from GitHub)

### Prerequisites
- [DDEV](https://ddev.com/) (Docker-based local PostgreSQL 16 + Redis 7)
- Python 3.11+

### Setup
```bash
./scripts/setup.sh
ddev start
.venv/bin/nvp init-db
.venv/bin/nvp status
```

### Editor Export Bundle Convention
Drop files with the same base name into `data/inbox/`:
- `news_001.mp4` — Main video (`.mp4`, `.mov`, `.mkv`)
- `news_001.txt` — Editor title & short caption (`.txt`, `.json`)
- `news_001.jpg` — Optional thumbnail (`.jpg`, `.jpeg`, `.png`, `.webp`)

Run a safe validation scan:
```bash
.venv/bin/nvp scan-inbox
```

### Emergency Kill Switch
```bash
.venv/bin/nvp pause    # Immediately pauses all upload workers via Redis
.venv/bin/nvp resume   # Resumes upload workers
```

### Automated Database Backup
```bash
./scripts/backup_db.sh
```

## Architecture Overview
1. **Security Gate (`publisher/security/`)**: Path traversal guard, extension allowlist, magic-byte MIME verification, file-size limits, SHA-256 deduplication, and prompt-injection filtering.
2. **PostgreSQL 16 (`publisher/db/`)**: Concurrent ACID storage for jobs, per-platform upload statuses, JSONB SEO payloads, and append-only audit logs.
3. **Redis 7 + ARQ (`publisher/queue/`)**: Sub-millisecond job dispatching, AOF persistence, and instant kill switch.
4. **AI SEO Engine (`publisher/ai/`)**: Strict Pydantic JSON schema validation with fact-lock prompt and deterministic zero-hallucination fallback.
5. **Uploaders (`publisher/uploaders/`)**: Modular adapter interface (`DryRunUploader` enabled by default when `DRY_RUN=true`).

## Roadmap
- **Phase 1 (Done):** Project scaffold, DDEV PostgreSQL 16 + Redis 7 config, security gates, AI SEO engine, ARQ worker, CLI, backup script, unit tests.
- **Phase 2:** YouTube Data API v3 (with resumable uploads, thumbnails, playlists) & Facebook Graph API uploaders + Telegram alerts/kill switch.
- **Phase 3:** Cloudflare R2 archive/cleanup, encrypted offsite DB backup upload, TikTok & X connectors.

## Security
See [SECURITY.md](SECURITY.md) for the threat model, secret handling rules, and incident response runbook.
