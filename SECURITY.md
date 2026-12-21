# Security Policy & Incident Response Runbook

## Core Security Principles
1. **Zero Inbound Exposure:** All services run locally with outbound-only HTTPS requests. DDEV Redis is bound strictly to `127.0.0.1:6379`.
2. **Least Privilege:** Use dedicated non-admin OS users, bucket-scoped Cloudflare R2 tokens, and minimum OAuth scopes for YouTube/Meta/TikTok/X.
3. **No Secrets in Git:** `.env`, `client_secret*.json`, `token*.json`, and `*.key` are blocked by `.gitignore`. Never paste real tokens into source code or logs.
4. **Untrusted Input Defense:** Every file entering `data/inbox/` passes:
   - Path traversal / symlink escape checks
   - Extension allowlist (`.mp4`, `.mov`, `.mkv`, `.jpg`, `.jpeg`, `.png`, `.webp`, `.txt`, `.json`)
   - Magic-byte header verification (blocks spoofed executables)
   - Maximum file-size limits
   - Streaming SHA-256 hashing (duplicate prevention + audit trail)
5. **AI Guardrails:** Editor text is sanitized and checked for prompt-injection phrases before AI calls. AI responses are validated against a strict Pydantic schema with URL stripping and fixed playlist keys. If anything fails, the engine falls back to deterministic metadata derived strictly from the editor note.

## Incident Response Runbook
1. **Pause immediately:** Run `.venv/bin/nvp pause` to halt all upload workers via Redis.
2. **Inspect audit trail:** Check `data/logs/publisher.jsonl` and the `audit_logs` table in PostgreSQL.
3. **Quarantine suspicious inputs:** Rejected files are automatically moved to `data/quarantine/` with timestamps.
4. **Rotate compromised credentials:** Revoke affected API keys/OAuth tokens at the provider (Google Cloud, Meta, Cloudflare, AI provider), generate replacements, update `.env`, and restart workers.
5. **Restore database if needed:** Restore the latest clean `data/backups/nvp_db_*.sql.gz` snapshot into PostgreSQL.
6. **Resume operations:** Run `.venv/bin/nvp resume` only after verifying `DRY_RUN=true` tests pass.
