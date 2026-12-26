# T03 core lab

Run from the repository root with Docker Compose v2, Python 3.12+ and OpenSSL
(or Git for Windows). The setup script creates local credentials and a
self-signed localhost certificate under the ignored `run/secrets/` directory.
Keep the passwords with the database volumes. Use `make up PROFILE=core`
or the following commands in PowerShell.

```powershell
python scripts/prepare_core.py
docker compose -f infra/compose/docker-compose.yml --profile core up -d --wait
curl.exe --cacert run/secrets/gateway.pem https://127.0.0.1/api/v1/loads
docker compose -f infra/compose/docker-compose.yml --profile core down
```

Set `FREIGHT_HTTP_PORT` and `FREIGHT_HTTPS_PORT` before startup to override the
loopback ports 80 and 443. The three profiles currently select the core
services. Monitoring is the second T03 subtask.

## T26 handoff

Consul is available inside the Compose network at `http://consul:8500`.
Register a unique ID per replica for each of the two listeners. The public
service `stub` uses port 8000 and the Traefik tags in `stub.py`. The
`stub-internal` service uses port 9000 and has no tags. Both checks request
`/ready` every 2 seconds, time out after 500 ms and deregister after 30 seconds
of critical status. Deregister on SIGTERM. Query
`/v1/health/service/stub?passing=true` for the healthy public instances.

The matching, shipment and escrow prefixes return a stub instance ID.
The temporary edge-auth endpoint `/verify` returns fixed development headers.
ForwardAuth is disabled on the public routes until T12. Only the gateway
publishes ports. The broker uses vhost `/` and user `freight`, with the local
password in `run/secrets/rabbitmq.secret`.

## Tests

Install pytest and run `python -m pytest -q tests/integration` for the
configuration and listener tests. To exercise the live stack, use a fresh,
isolated project. The tests restart RabbitMQ and publish a retry message.
Run these commands with the default project stopped or alternate ports set.

```powershell
python scripts/prepare_core.py
$env:FREIGHT_HTTPS_PORT = '18443'
$env:FREIGHT_HTTP_PORT = '18080'
docker compose -p freight-t03 -f infra/compose/docker-compose.yml --profile core up -d --wait
$env:FREIGHT_TEST_PROJECT = 'freight-t03'
python -m pytest -q -s tests/integration
docker compose -p freight-t03 -f infra/compose/docker-compose.yml --profile core down
```

The live tests require an empty matching queue and retain named volumes on shutdown.
