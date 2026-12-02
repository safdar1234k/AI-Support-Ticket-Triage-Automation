# AI Support Ticket Triage Automation

Customers submit support tickets. An AI model recommends a category, priority and summary; **the backend validates that output and applies its own rules to decide** the final category, priority and department. Tickets are checked for possible duplicates, assigned to an eligible agent with the lowest workload, and worked by humans with a full audit trail. Supervisors get queues, workload and metrics.

**Principle: AI recommends, deterministic backend rules decide, and a ticket is never lost when the AI is down.**

## Setup (Windows PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env        # then set SECRET_KEY (python -c "import secrets; print(secrets.token_hex(32))")
python seed.py --with-tickets      # demo users + 12 realistic sample tickets; prints the demo password ONCE
python run.py                      # http://127.0.0.1:5000
```

MongoDB must be running locally (or set `MONGODB_URI`). Leave `GEMINI_API_KEY` empty to see the safe fallback path (tickets go to General Support, flagged for manual review). Never commit `.env`.

Sample tickets cover every state: assigned, in progress, waiting for customer, resolved, closed, escalated, a possible duplicate pair, an AI-failure fallback, a low-confidence fallback, and two unassigned. They are inserted directly (no AI call), so they work without a Gemini key. Run `python seed.py --with-tickets` again safely: it skips if they exist.

Demo accounts (password printed by `seed.py`): `cathy@example.test` and `carl@example.test` (customers), `bella@`, `omar@`, `rita@`, `tariq@`, `aisha@`, `gina@example.test` (agents), `supervisor@example.test`, `admin@example.test`.

## Tests

```powershell
pytest -q
```

Tests use a separate database (`ai_ticket_triage_test`) and never call the real AI. Last verified run: **95 passed** against MongoDB 8.

## Architecture

routes (HTTP only) -> `services/workflow.py` (orchestration) -> services (`ticket_service`, `ai_service`, `policy`, `routing`, `notification_service`, `analytics_service`) -> foundation (`config`, `db`, `schemas`, `security`).

Triage pipeline: save ticket -> claim (atomic) -> AI classify -> validate -> `policy.decide_final` -> new->open -> duplicate check -> assign -> notify. The ticket's `classification_status` field is the durable queue; a sweeper retries abandoned work.

## Security notes

Hashed passwords, CSRF token on every state-changing request, role checks on every route (a test iterates the URL map), allowlist serializer for customers, non-disclosing 404, strict request schemas (`extra='forbid'`), rate limiting, AI output validation, no secrets in responses, audit log for admin actions.

## Known limitations

- In-memory rate limiter: per process, resets on restart.
- Background work uses a thread pool plus a database-backed sweeper, not a distributed queue.
- Email is console-only by default (SMTP supported, untested against a real server).
- Duplicate detection is a text-similarity baseline; thresholds are untuned.
- Two simultaneous assignments can exceed an agent's capacity by one.
- No attachments, no ticket merging (link / keep separate only).
- The agent UI uses browser prompts for short inputs.
- AI quality is only measured by the agent correction rate; no labelled accuracy benchmark exists yet.
- The Gemini call itself has not been exercised against the live API (mocked in tests).
