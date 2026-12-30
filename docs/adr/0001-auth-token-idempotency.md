# ADR 0001 — Credential issuance and idempotency

**Status** Proposed for T04 review

## Context

LLD v0.2 §§2.2, 2.5 and 4.3 require actor-scoped idempotency for writes
and exempt A1 and A2. The shared implementation stores a JSON response for
replay. A successful password grant or refresh contains two credentials.
The refresh token is a bearer secret and its database representation must
be a SHA-256 digest.

## Decision

A1 and A2 use the platform's transactional audit wrapper. They ignore
`Idempotency-Key`, return `Cache-Control: no-store` and leave
`idempotency_keys` untouched. A2 locks the presented row and commits its
revocation and replacement together. A3 uses the shared idempotency helper
with an ownership check before execution and replay. It stores the canonical
body digest, status 204 and JSON null. The caller supplies an independent
key of 8–64 printable characters.

## Consequences

A lost response requires a new login if the client no longer has a valid
refresh token. Repeating a successful refresh with the old token returns
401. A repeated logout with the same actor, key and body returns 204
without another success audit. Reusing that key for a different owned
session returns 422. The deployment needs the shared 24-hour purge job.

We rejected storing the issued JSON for replay because it would retain
usable credentials. Reconstructing a response from the digest would require
recovering the opaque token or minting a different credential.
