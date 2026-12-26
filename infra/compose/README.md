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
loopback ports 80 and 443. The `obs` and `full` profiles add monitoring to
`core`. Prometheus runs on loopback port 9090 and Grafana on 3000. Grafana
uses the `admin` account and the password in `run/secrets/grafana.secret`.
The lab configuration loads after `base.env`. Both rate-limit templates
are available in Traefik and are inactive until T12 attaches them to routes.

Each database has a one-shot job that authenticates and executes a SQL
preflight. The temporary replicas wait for successful completion. The
service owners should replace the preflight with their migration command
when schemas land, keeping the `service_completed_successfully` dependency.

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

Install pytest and PyYAML and run `python -m pytest -q tests/integration` for the
configuration and listener tests. These use Compose's local config parser
and Python loopback servers. To exercise the live stack, use a fresh,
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

## Full smoke run

Run `python scripts/smoke.py` on Windows or `bash scripts/smoke-test.sh` on
Linux. Use `--cached` to skip pulling the pinned images. The run creates a
fresh project, binds the gateway to 18080 and 18443, and uses loopback ports
18500 for Consul, 19090 for Prometheus and 13000 for Grafana. It tests a
failed migration, restarts RabbitMQ, kills and pauses a stub, then restores
both replicas. Startup and testing must finish within 600 seconds. The
script stops the project, retains its named volumes and writes evidence
to `results/<project>/`.
Pass `--browser "C:/Program Files/Google/Chrome/Application/chrome.exe"`
on Windows to capture the Consul instances page in the same directory.

Prometheus discovers the two public stubs and seven infrastructure targets
through Consul. The checks require actual PostgreSQL, Redis, RabbitMQ and
cAdvisor samples, plus a Grafana query through the provisioned datasource.
cAdvisor needs access to the Docker host's container metadata and cgroups.
For an overlayfs host, set `FREIGHT_CONTAINERD_SOCKET` to the Docker engine's
containerd socket if it differs from `/run/containerd/containerd.sock`.
Use the full profile only in the local lab.

On a memory-constrained laptop, use `core` for development and stop it
before the smoke run. The smoke runner limits concurrent Compose operations
to two. This reduces startup pressure while keeping the required services
running together for the full-profile measurements.
