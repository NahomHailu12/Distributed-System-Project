# T03 core lab

Run from the repository root with Docker Compose v2, Python 3.12+ and OpenSSL
(or Git for Windows). The setup script creates local credentials and a
self-signed localhost certificate under the ignored `run/secrets/` directory.
Keep the passwords with the database volumes. Use `make up PROFILE=core`
or the following commands in PowerShell.

```powershell
python scripts/prepare_core.py
$env:FREIGHT_LAB_STUBS = '1'
docker compose -f infra/compose/docker-compose.yml --profile core up -d --wait
curl.exe --cacert run/secrets/gateway.pem https://127.0.0.1/_lab/api/v1/loads
docker compose -f infra/compose/docker-compose.yml --profile core down
```

Set `FREIGHT_HTTP_PORT` and `FREIGHT_HTTPS_PORT` before startup to override the
loopback ports 80 and 443. The `obs` and `full` profiles add monitoring to
`core`. Prometheus runs on loopback port 9090 and Grafana on 3000. Grafana
uses the `admin` account and the password in `run/secrets/grafana.secret`.
The lab configuration loads after `base.env`. Both rate-limit templates
are available in Traefik and are inactive until T12 attaches them to routes.

Each database has a one-shot job that creates or updates its `freight_monitor`
login and grants `pg_monitor`. The four passwords are independent. Exporters
receive only their own monitoring password. The role can read operational
statistics, including query information. It has no superuser or role creation
privileges. Add domain migrations after this bootstrap and retain the
`service_completed_successfully` dependency.

## T26 handoff

Consul is available inside the Compose network at `http://consul:8500`.
Register a unique ID per replica for each of the two listeners. The public
service `stub` uses port 8000 and the Traefik tags in `stub.py`. The
`stub-internal` service uses port 9000 and has no tags. Both checks request
`/ready` every 2 seconds, time out after 500 ms and deregister after 30 seconds
of critical status. Deregister on SIGTERM. Query
`/v1/health/service/stub?passing=true` for the healthy public instances.

The lab stubs require both `FREIGHT_ENV=lab` and explicit opt-in with
`FREIGHT_LAB_STUBS=1`. Only the `/_lab/api/v1/` routes bypass ForwardAuth.
Traefik accepts only services tagged `freight.lab-stub`. The internal
edge-auth `/verify` endpoint validates bearer tokens even in the lab.
T12 must configure real routers with actual authentication and separate tags.
The broker uses vhost `/` and user `freight`, with the local
password in `run/secrets/rabbitmq.secret`.

## T26 stub image, roles, and lifecycle checks

`infra/compose/Dockerfile.stub` builds the `freight-stub` image from the
repository root with `freight_platform[django,auth]` and `psycopg2-binary`.
`infra/compose/stub.py` supports all four process roles via
`build_role_lifecycle()`:

- `web` (default): binds separate public (`8000`, `freight-api`) and internal
  (`9000`, `freight-internal`) listeners with `ListenerGuard` and real RS256
  `TokenVerifier` / `JwksCache`, registers both listeners with Consul
  asynchronously, checks its local PostgreSQL database (`matching_db`) on
  `/ready`, returns `VERSION`, `CONFIG_VERSION`, and `instance`, and drains
  gracefully on `SIGTERM` (`stop_grace_period: 40s`, private shutdown flag).
- `outbox`, `consumer`, `timers` (under Compose profile `roles`): stubbed
  worker lifecycle shells without HTTP listeners or Consul web registrations
  (domain processing loops are wired by each service).

The `stub` service runs with `scale: 3`. All six live T26 lifecycle checks and
the three-replica `/ready` verification live in
`tests/integration/test_lifecycle_compose.py` and run automatically during
`bash scripts/smoke-test.sh` (writing `results/<project>/replicas-ready.txt` as
an uploaded CI artifact).

```bash
docker compose -f infra/compose/docker-compose.yml --profile core build stub edge-auth
FREIGHT_LAB_STUBS=1 FREIGHT_CONFIG_VERSION="$(git rev-parse --short HEAD)" \
  docker compose -f infra/compose/docker-compose.yml --profile core up -d --wait
```

## Tests

Install the combined suite from the repository root with
`python -m pip install -r services/auth/requirements-test.txt -r services/edge-auth/requirements-test.txt`.
Run `python -m pytest -q tests/integration` for the
configuration and listener tests. These use Compose's local config parser
and Python loopback servers. To exercise the live stack, use a fresh,
isolated project. The tests restart RabbitMQ and publish a retry message.
Run these commands with the default project stopped or alternate ports set.

```powershell
python scripts/prepare_core.py
$env:FREIGHT_HTTPS_PORT = '18443'
$env:FREIGHT_HTTP_PORT = '18080'
$env:FREIGHT_LAB_STUBS = '1'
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
the affected replica. Startup and testing must finish within 600 seconds. The
timing file reports image pulls separately and includes an end-to-end
measurement from setup through evidence collection and teardown. The
script stops the project, retains its named volumes and writes evidence
to `results/<project>/`.
Pass `--browser "C:/Program Files/Google/Chrome/Application/chrome.exe"`
on Windows to capture the Consul instances page in the same directory.

Prometheus discovers three public stubs, two edge-auth replicas and seven
infrastructure targets through Consul. The checks require PostgreSQL, Redis, RabbitMQ and
cAdvisor samples, plus a Grafana query through the provisioned datasource.
## Trusted lab boundary

Run monitoring only on a dedicated, trusted lab host or disposable CI runner.
cAdvisor reads cgroups and Docker image metadata and uses the Docker and
containerd sockets. The host root and the full Docker data directory are
excluded. Read-only socket mounts still allow API requests that can control
the host and expose other workloads. Dropping capabilities and restricting
disk collection reduce access but leave that socket risk in place.

For `obs` and `full`, cAdvisor defaults to the host sockets
`/var/run/docker.sock` and `/run/containerd/containerd.sock`. If Docker
manages its own containerd, check the daemon's `--containerd` setting or
startup log for the address it uses. A common alternative is
`/var/run/docker/containerd/containerd.sock`. Use the socket for the same
Docker engine that runs the lab, even if another containerd socket exists.

Set the paths that differ in the ignored `infra/compose/.env` file or export
them in your shell. For example, on a Linux host with Docker-managed containerd:

```dotenv
FREIGHT_DOCKER_SOCKET=/var/run/docker.sock
FREIGHT_CONTAINERD_SOCKET=/var/run/docker/containerd/containerd.sock
```

Use absolute paths on the Docker host. Check each with `test -S <path>`.
Compose fails if a socket path is missing instead of creating a directory.
Run `bash scripts/smoke-test.sh` and check `tests.txt` for positive cAdvisor
memory samples from all three stubs. A healthy scrape alone can contain only host
metrics.

On POSIX, setup enforces owner-only directories (0700) and private source
files (0600). Non-root consumers need readable bind mounts under restrictive
umasks. Only their mount copies use 0444 inside the private `mounts` directory.
Windows relies on the user directory's access controls. Keep the entire
secrets tree private and out of source control.

## Recovery and remaining isolation work

Long-running services use `unless-stopped` for process exits. Docker does
not restart a process solely because a health check fails. Migration jobs
run once. The smoke test checks an automatic edge-auth restart after a
process exit. It separately disables stub restarts in the smoke override
to measure routing convergence before the operator starts or unpauses the
replica. The exporter registrar checks for missing entries every three
seconds. The Consul restart test verifies that all twelve targets recover.
Prometheus evaluates a missing-target alert after one minute. Notification
delivery requires a separate Alertmanager configuration.

Consul runs in lab dev mode with a shared registration API. Before shared
deployment, enable default-deny ACLs, issue separate scoped registration
tokens per service and read-only tokens for discovery, and restrict agent
access to the registration network. Verify that one service cannot modify
another service's registration. A catalog tag is a routing filter, not an
authorization boundary.

On a memory-constrained laptop, use `core` for development and stop it
before the smoke run. The smoke runner limits concurrent Compose operations
to two. This reduces startup pressure while keeping the required services
running together for the full-profile measurements.
