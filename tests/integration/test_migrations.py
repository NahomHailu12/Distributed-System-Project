"""Prove a failed one-shot job prevents replicas from starting."""

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PROJECT = os.getenv("FREIGHT_TEST_PROJECT", "")
OVERRIDE = """
services:
  matching-migrate:
    depends_on: !reset {}
    entrypoint: [sh, -c, "exit 17"]
  stub:
    depends_on: !override
      matching-migrate:
        condition: service_completed_successfully
"""


@pytest.mark.req("T03")
@pytest.mark.skipif(not PROJECT.startswith("freight-t03-smoke-"), reason="Needs smoke project")
def test_failed_migration_blocks_replicas():
    cmd = [
        "docker",
        "compose",
        "-p",
        PROJECT + "-gate",
        "-f",
        ROOT / "infra/compose/docker-compose.yml",
        "-f",
        "-",
        "--profile",
        "core",
    ]

    def compose(*args):
        return subprocess.run(
            [*cmd, *args], input=OVERRIDE, text=True, capture_output=True, timeout=180
        )

    try:
        result = compose("up", "-d", "--wait", "--wait-timeout", "30", "stub")
        assert result.returncode != 0, "A failed migration should block startup"
        status = compose("ps", "-a", "--format", "json")
        assert status.returncode == 0, status.stderr
        rows = [json.loads(line) for line in status.stdout.splitlines()]
        job = next(row for row in rows if row["Service"] == "matching-migrate")
        assert job["State"] == "exited" and job["ExitCode"] == 17
        replicas = [row for row in rows if row["Service"] == "stub"]
        assert len(replicas) == 2
        assert all(row["State"] == "created" for row in replicas)
    finally:
        cleanup = compose("down")
        assert cleanup.returncode == 0, cleanup.stderr
