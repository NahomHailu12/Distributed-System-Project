# ADR 0002 — Request-attempt audit semantics

**Status** Accepted (team decision)

## Context

Previously, `AuditMiddleware` recorded only `401`, `403`, `409`, and `5xx` responses on write
endpoints, and idempotent replays returned the stored response without writing a row to
`audit_log`. Validation failures (`400`, `422`), missing `Idempotency-Key` headers, and replays
left gaps when counting write attempts against `audit_log`.

## Decision

Every request reaching a **recognized write endpoint** records exactly one row in `audit_log`:

- **`SUCCESS`**: inserted inside the business transaction alongside domain writes and outbox rows.
  A rollback removes both the business effect and the `SUCCESS` row.
- **`REPLAY`**: inserted on every idempotent replay using the current request's `correlation_id`,
  the original `resource_id`, and the stored `http_status` (with `detail = {}`; no
  `detail.replayed` field). Replays never repeat business writes or publish another outbox event.
  If the replay audit insert or commit fails, the service returns structured `503 AUDIT_UNAVAILABLE`
  without altering the original business record or `idempotency_keys` row so retries can record
  `REPLAY`.
- **`DENIED`**: HTTP `401` and `403`, written via a separate autocommit insert so it survives
  rollback.
- **`FAILED`**: missing `Idempotency-Key`, validation errors (`400`, `422`), `404`, conflicts
  (`409`), `413`, `415`, and `5xx`, written via a separate autocommit insert so it survives
  rollback.

To preserve `resource_id` on `204` / `null` replays (e.g., Auth `A3` logout), forward-only
migration `0003_idempotency_resource` adds nullable `resource_id text` to `idempotency_keys`.

Unmatched `POST` URLs return `404` without writing a business `audit_log` row. During a total
PostgreSQL outage, database-backed audit rows cannot be persisted; failures are logged with the
request `correlation_id` when possible.

## Consequences

- Two identical idempotent requests produce two audit rows (`SUCCESS`, `REPLAY`), one business
  resource, and one outbox event.
- A mixed sample of 100 recognized write requests produces exactly 100 `audit_log` rows.
- Services and tests asserting `count(*) == 1` after replay or expecting no audit rows on
  `400`/`422` must be updated (`libs/platform`, Auth `A3`, Matching `M1`/`M5`, Escrow).
