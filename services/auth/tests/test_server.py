import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from freight_auth import server


@pytest.mark.req("T04")
def test_public_registration_is_scoped():
    record = server.registration("replica", "172.18.0.2")
    assert record["ID"] == "auth-service-replica" and record["Port"] == 8000
    assert record["Check"] == {
        "HTTP": "http://172.18.0.2:8000/ready",
        "Interval": "2s",
        "Timeout": "500ms",
        "DeregisterCriticalServiceAfter": "30s",
    }
    tags = record["Tags"]
    assert "freight.auth" in tags and "freight.lab-stub" not in tags
    assert not any("PathPrefix" in tag or "forwardAuth" in tag for tag in tags)
    assert sum("sensitive-default@file" in tag for tag in tags) == 1


@pytest.mark.req("T04")
def test_consul_recovery_and_shutdown(monkeypatch):
    record = server.registration("replica", "172.18.0.2")
    calls = []
    responses = iter([OSError(), {}, {record["ID"]: record}, {}])

    def fake_open(request, timeout):
        assert timeout == 2
        response = MagicMock()
        if isinstance(request, str):
            data = next(responses)
            if isinstance(data, OSError):
                raise data
            response.__enter__.return_value.read.return_value = json.dumps(data)
        else:
            calls.append(request.full_url)
        return response

    monkeypatch.setattr(server, "urlopen", fake_open)
    waits = []
    stop = SimpleNamespace(is_set=lambda: len(waits) == 4, wait=waits.append)
    process = MagicMock()
    process.poll.return_value = None
    process.wait.return_value = 0
    agent = "http://consul/v1/agent"
    assert server.supervise(agent, record, process, stop) == 0
    assert waits == [2, 1, 1, 1]
    assert calls == [agent + "/service/register"] * 2 + [
        agent + "/service/deregister/auth-service-replica"
    ]
    process.terminate.assert_called_once()
