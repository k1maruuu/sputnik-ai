# Instructions for coding agents

Read `README.md` and `docs/JURY_GUIDE.md` before changes. Keep `docs/` limited to `JURY_GUIDE.md`; put necessary technical details in README.

- Make the smallest necessary change. Preserve module boundaries, async IO and existing behavior; avoid speculative abstractions and unrelated refactors.
- Never commit or request real `BOT_TOKEN`, `TEAM_KEY`, demo codes or minor data. Use synthetic fixtures and isolated test services.
- Keep DB writes behind role and ownership checks. Never trust actor IDs, approval decisions or tool results supplied by the LLM. New tools require typed schemas, explicit roles and service-level checks.
- Report external API failures and partial results truthfully. Keep secrets and sensitive payloads out of logs.
- Add regression tests for behavior changes. Use new Alembic migrations for schema changes; do not rewrite deployed migrations. Keep `poetry.lock` in sync with dependency changes.
- Run relevant tests, then strict acceptance in dedicated PostgreSQL/Redis services when available. Do not claim live testing unless executed. Update README and jury guide for changed behavior and disclose blocked checks.
