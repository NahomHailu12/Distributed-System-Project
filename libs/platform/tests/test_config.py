"""Unit tests for freight_platform.config using isolated environment mappings."""

from dataclasses import FrozenInstanceError
from datetime import timedelta
from pathlib import Path

import pytest

from freight_platform.config import ConfigurationError, PlatformSettings, Secret, load_secret


def _base_env(**overrides: str) -> dict[str, str]:
    env = {
        "INFRA_CONSUL_URL": "http://consul:8500",
        "INFRA_RABBITMQ_HOST": "rabbitmq",
        "INFRA_REDIS_HOST": "redis",
    }
    env.update(overrides)
    return env


class TestValidConfiguration:
    def test_defaults_with_required_infra_settings(self):
        settings = PlatformSettings.load(_base_env())

        assert settings.freight_env == "development"
        assert settings.consul_url == "http://consul:8500"
        assert settings.rabbitmq_host == "rabbitmq"
        assert settings.redis_host == "redis"
        assert settings.stub_port == 8000
        assert settings.stub_internal_port == 9000
        assert settings.check_interval == timedelta(seconds=2)
        assert settings.check_timeout == timedelta(milliseconds=500)
        assert settings.deregister_after == timedelta(seconds=30)
        assert settings.cache_enabled is True

    def test_explicit_overrides(self):
        env = _base_env(
            FREIGHT_ENV="production",
            INFRA_CONSUL_URL="https://consul.internal:8501/",
            INFRA_RABBITMQ_HOST="broker-1.internal",
            INFRA_REDIS_HOST="cache-1.internal",
            INFRA_STUB_PORT="8080",
            INFRA_STUB_INTERNAL_PORT="9090",
            POLICY_CHECK_INTERVAL="10s",
            POLICY_CHECK_TIMEOUT="1500ms",
            POLICY_DEREGISTER_AFTER="2m",
            POLICY_CACHE_ENABLED="false",
        )
        settings = PlatformSettings.load(env)

        assert settings.freight_env == "production"
        assert settings.consul_url == "https://consul.internal:8501"
        assert settings.rabbitmq_host == "broker-1.internal"
        assert settings.redis_host == "cache-1.internal"
        assert settings.stub_port == 8080
        assert settings.stub_internal_port == 9090
        assert settings.check_interval == timedelta(seconds=10)
        assert settings.check_timeout == timedelta(milliseconds=1500)
        assert settings.deregister_after == timedelta(minutes=2)
        assert settings.cache_enabled is False

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("250ms", timedelta(milliseconds=250)),
            ("1s", timedelta(seconds=1)),
            ("5m", timedelta(minutes=5)),
            ("2h", timedelta(hours=2)),
        ],
    )
    def test_duration_units(self, raw: str, expected: timedelta):
        settings = PlatformSettings.load(
            _base_env(
                POLICY_CHECK_INTERVAL="3h",
                POLICY_CHECK_TIMEOUT=raw,
                POLICY_DEREGISTER_AFTER="4h",
            )
        )
        assert settings.check_timeout == expected
        assert settings.check_interval == timedelta(hours=3)
        assert settings.deregister_after == timedelta(hours=4)

    @pytest.mark.parametrize("port", ["1", "80", "65535"])
    def test_valid_port_boundaries(self, port: str):
        internal = "2" if port == "1" else "1"
        settings = PlatformSettings.load(
            _base_env(INFRA_STUB_PORT=port, INFRA_STUB_INTERNAL_PORT=internal)
        )
        assert settings.stub_port == int(port)

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("http://consul:8500", "http://consul:8500"),
            ("https://consul.service.local:8501", "https://consul.service.local:8501"),
            ("http://consul/", "http://consul"),
            ("http://consul:8500/", "http://consul:8500"),
            ("http://127.0.0.1:8500", "http://127.0.0.1:8500"),
        ],
    )
    def test_valid_consul_urls(self, url: str, expected: str):
        settings = PlatformSettings.load(_base_env(INFRA_CONSUL_URL=url))
        assert settings.consul_url == expected

    @pytest.mark.parametrize(
        "host",
        ["rabbitmq", "broker-1.internal", "rabbit_mq", "127.0.0.1"],
    )
    def test_valid_hosts(self, host: str):
        settings = PlatformSettings.load(_base_env(INFRA_RABBITMQ_HOST=host))
        assert settings.rabbitmq_host == host

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("true", True),
            ("TRUE", True),
            ("True", True),
            ("false", False),
            ("FALSE", False),
            ("False", False),
        ],
    )
    def test_boolean_parsing(self, raw: str, expected: bool):
        settings = PlatformSettings.load(_base_env(POLICY_CACHE_ENABLED=raw))
        assert settings.cache_enabled is expected

    def test_settings_are_immutable(self):
        settings = PlatformSettings.load(_base_env())
        with pytest.raises(FrozenInstanceError):
            settings.stub_port = 9999  # type: ignore[misc]


class TestInvalidConfiguration:
    def test_missing_required_settings_reported_together(self):
        with pytest.raises(ConfigurationError) as exc_info:
            PlatformSettings.load({})
        message = str(exc_info.value)
        assert "INFRA_CONSUL_URL is required" in message
        assert "INFRA_RABBITMQ_HOST is required" in message
        assert "INFRA_REDIS_HOST is required" in message

    def test_invalid_environment_name(self):
        with pytest.raises(ConfigurationError, match="FREIGHT_ENV must be one of"):
            PlatformSettings.load(_base_env(FREIGHT_ENV="staging"))

    @pytest.mark.parametrize(
        "value",
        ["", " 8000", "8000 ", "0", "-1", "65536", "8000.0", "abc", "100000"],
    )
    def test_invalid_ports(self, value: str):
        with pytest.raises(ConfigurationError) as exc_info:
            PlatformSettings.load(_base_env(INFRA_STUB_PORT=value))
        message = str(exc_info.value)
        assert "INFRA_STUB_PORT" in message
        # Ensure we do not emit duplicate cascading errors for the same key.
        assert message.count("INFRA_STUB_PORT") == 1

    @pytest.mark.parametrize(
        "value",
        [
            "",
            " 2s ",
            "0ms",
            "0s",
            "-5s",
            "1.5s",
            "5d",
            "5",
            "5S",
            "500 ms",
            "9999999999h",
        ],
    )
    def test_invalid_durations(self, value: str):
        with pytest.raises(ConfigurationError) as exc_info:
            PlatformSettings.load(_base_env(POLICY_CHECK_INTERVAL=value))
        message = str(exc_info.value)
        assert "POLICY_CHECK_INTERVAL" in message
        assert message.count("POLICY_CHECK_INTERVAL") == 1

    @pytest.mark.parametrize("value", ["", " true ", "yes", "no", "1", "0", "on", "off"])
    def test_invalid_booleans(self, value: str):
        with pytest.raises(ConfigurationError) as exc_info:
            PlatformSettings.load(_base_env(POLICY_CACHE_ENABLED=value))
        message = str(exc_info.value)
        assert "POLICY_CACHE_ENABLED" in message
        assert message.count("POLICY_CACHE_ENABLED") == 1

    @pytest.mark.parametrize(
        "value",
        [
            "",
            " http://consul:8500 ",
            "ftp://consul:8500",
            "consul:8500",
            "http://",
            "http://user:pass@consul:8500",
            "http://consul:8500/v1",
            "http://consul:8500?x=1",
            "http://consul:8500#frag",
            "http://consul:0",
            "http://consul:65536",
            "http://consul:abc",
            "http://consul:",
            "http://consul:8500?",
            "http://consul:8500#",
            "http://con sul:8500",
        ],
    )
    def test_malformed_consul_urls(self, value: str):
        with pytest.raises(ConfigurationError) as exc_info:
            PlatformSettings.load(_base_env(INFRA_CONSUL_URL=value))
        message = str(exc_info.value)
        assert "INFRA_CONSUL_URL" in message
        assert message.count("INFRA_CONSUL_URL") == 1

    @pytest.mark.parametrize(
        "value",
        [
            "",
            " rabbitmq",
            "http://rabbitmq",
            "rabbitmq:5672",
            "rabbit mq",
            "-rabbitmq",
            "rabbitmq-",
            "rabbit..mq",
            "rabbitmq.",
        ],
    )
    def test_invalid_hosts(self, value: str):
        with pytest.raises(ConfigurationError, match="INFRA_RABBITMQ_HOST"):
            PlatformSettings.load(_base_env(INFRA_RABBITMQ_HOST=value))

    def test_identical_public_and_internal_ports_rejected(self):
        with pytest.raises(
            ConfigurationError,
            match="INFRA_STUB_PORT and INFRA_STUB_INTERNAL_PORT must differ",
        ):
            PlatformSettings.load(
                _base_env(INFRA_STUB_PORT="8000", INFRA_STUB_INTERNAL_PORT="8000")
            )

    @pytest.mark.parametrize("timeout", ["2s", "3s"])
    def test_timeout_not_shorter_than_interval_rejected(self, timeout: str):
        with pytest.raises(
            ConfigurationError,
            match="POLICY_CHECK_TIMEOUT must be shorter than POLICY_CHECK_INTERVAL",
        ):
            PlatformSettings.load(
                _base_env(POLICY_CHECK_INTERVAL="2s", POLICY_CHECK_TIMEOUT=timeout)
            )

    @pytest.mark.parametrize("deregister", ["2s", "1s"])
    def test_deregister_not_exceeding_interval_rejected(self, deregister: str):
        with pytest.raises(
            ConfigurationError,
            match="POLICY_DEREGISTER_AFTER must exceed POLICY_CHECK_INTERVAL",
        ):
            PlatformSettings.load(
                _base_env(POLICY_CHECK_INTERVAL="2s", POLICY_DEREGISTER_AFTER=deregister)
            )


class TestSecrets:
    def test_load_secret_strips_one_trailing_newline(self, tmp_path: Path):
        secret_file = tmp_path / "db_password"
        secret_file.write_bytes(b"super-secret-value\n")

        secret = load_secret("DB_PASSWORD", {"DB_PASSWORD_FILE": str(secret_file)})

        assert isinstance(secret, Secret)
        assert secret.reveal() == "super-secret-value"
        assert "super-secret-value" not in repr(secret)
        assert "super-secret-value" not in str(secret)
        assert repr(secret) == "Secret(<redacted>)"

    def test_load_secret_strips_single_crlf(self, tmp_path: Path):
        secret_file = tmp_path / "api_key"
        secret_file.write_bytes(b"line1\nline2\r\n")

        secret = load_secret("API_KEY", {"API_KEY_FILE": str(secret_file)})
        assert secret.reveal() == "line1\nline2"

    def test_load_secret_preserves_extra_newline(self, tmp_path: Path):
        secret_file = tmp_path / "pem_key"
        secret_file.write_bytes(b"line1\nline2\n\n")

        secret = load_secret("PEM_KEY", {"PEM_KEY_FILE": str(secret_file)})
        assert secret.reveal() == "line1\nline2\n"

    @pytest.mark.parametrize("bad_name", ["", "db_password", "DB_PASSWORD_FILE", "1BAD"])
    def test_invalid_secret_name(self, bad_name: str):
        with pytest.raises(ConfigurationError, match="uppercase environment key"):
            load_secret(bad_name, {})

    @pytest.mark.parametrize("ref", ["", " /tmp/secret", "relative/secret"])
    def test_invalid_secret_file_reference(self, ref: str):
        with pytest.raises(ConfigurationError, match="DB_PASSWORD_FILE must reference an absolute"):
            load_secret("DB_PASSWORD", {"DB_PASSWORD_FILE": ref})

    def test_missing_secret_file(self, tmp_path: Path):
        missing = tmp_path / "does_not_exist"
        with pytest.raises(ConfigurationError, match="DB_PASSWORD_FILE must reference a readable"):
            load_secret("DB_PASSWORD", {"DB_PASSWORD_FILE": str(missing)})

    def test_directory_instead_of_secret_file(self, tmp_path: Path):
        with pytest.raises(ConfigurationError, match="DB_PASSWORD_FILE must reference a readable"):
            load_secret("DB_PASSWORD", {"DB_PASSWORD_FILE": str(tmp_path)})

    def test_unreadable_secret_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        secret_file = tmp_path / "locked"
        secret_file.write_text("top-secret", encoding="utf-8")

        def fail_open(self, *args, **kwargs):
            raise PermissionError("permission denied: top-secret")

        monkeypatch.setattr(Path, "open", fail_open)
        with pytest.raises(ConfigurationError) as exc_info:
            load_secret("DB_PASSWORD", {"DB_PASSWORD_FILE": str(secret_file)})
        message = str(exc_info.value)
        assert "DB_PASSWORD_FILE must reference a readable" in message
        assert "top-secret" not in message

    @pytest.mark.parametrize("payload", [b"", b"   \n", b"good\x00bad"])
    def test_empty_or_nul_secret_file(self, tmp_path: Path, payload: bytes):
        secret_file = tmp_path / "bad_secret"
        secret_file.write_bytes(payload)
        with pytest.raises(ConfigurationError) as exc_info:
            load_secret("DB_PASSWORD", {"DB_PASSWORD_FILE": str(secret_file)})
        message = str(exc_info.value)
        assert "DB_PASSWORD_FILE must contain a nonempty secret" in message
        assert "good" not in message

    def test_invalid_utf8_secret_file(self, tmp_path: Path):
        secret_file = tmp_path / "binary_secret"
        secret_file.write_bytes(b"\xff\xfe\xfdleak-sentinel")
        with pytest.raises(ConfigurationError) as exc_info:
            load_secret("DB_PASSWORD", {"DB_PASSWORD_FILE": str(secret_file)})
        exc = exc_info.value
        assert exc.__cause__ is None
        assert exc.__suppress_context__ is True
        message = str(exc)
        assert "DB_PASSWORD_FILE must reference a readable UTF-8" in message
        assert "leak-sentinel" not in message

    def test_non_string_secret_reference_rejected(self):
        with pytest.raises(ConfigurationError, match="DB_PASSWORD_FILE must reference an absolute"):
            load_secret("DB_PASSWORD", {"DB_PASSWORD_FILE": None})  # type: ignore[dict-item]

    def test_oversized_secret_file(self, tmp_path: Path):
        secret_file = tmp_path / "huge_secret"
        secret_file.write_bytes(b"a" * 65_537)
        with pytest.raises(ConfigurationError, match="exceeds the secret file size limit"):
            load_secret("DB_PASSWORD", {"DB_PASSWORD_FILE": str(secret_file)})


class TestPrecedenceAndIsolation:
    def test_environment_overrides_defaults(self):
        env = _base_env(FREIGHT_ENV="lab", INFRA_STUB_PORT="8100")
        settings = PlatformSettings.load(env)
        assert settings.freight_env == "lab"
        assert settings.stub_port == 8100
        assert settings.stub_internal_port == 9000

    def test_secret_file_takes_precedence_over_plain_env_var(self, tmp_path: Path):
        secret_file = tmp_path / "jwt_key"
        secret_file.write_text("from-file\n", encoding="utf-8")
        env = {
            "JWT_KEY": "from-plain-env",
            "JWT_KEY_FILE": str(secret_file),
        }
        secret = load_secret("JWT_KEY", env)
        assert secret.reveal() == "from-file"

    def test_plain_env_var_not_used_as_secret_fallback(self):
        with pytest.raises(ConfigurationError) as exc_info:
            load_secret("JWT_KEY", {"JWT_KEY": "should-not-be-used"})
        message = str(exc_info.value)
        assert "JWT_KEY_FILE must reference an absolute secret file" in message
        assert "should-not-be-used" not in message

    def test_isolated_mappings_do_not_leak_or_mutate(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("FREIGHT_ENV", "production")
        monkeypatch.setenv("INFRA_CONSUL_URL", "http://real-consul:8500")
        monkeypatch.setenv("INFRA_RABBITMQ_HOST", "real-rabbit")
        monkeypatch.setenv("INFRA_REDIS_HOST", "real-redis")

        custom = _base_env(FREIGHT_ENV="test", INFRA_STUB_PORT="8200")
        snapshot = dict(custom)

        first = PlatformSettings.load(custom)
        second = PlatformSettings.load(_base_env())

        assert custom == snapshot
        assert first.freight_env == "test"
        assert first.stub_port == 8200
        assert second.freight_env == "development"
        assert second.stub_port == 8000

    def test_non_string_setting_value_rejected(self):
        env = _base_env()
        env["INFRA_STUB_PORT"] = None  # type: ignore[assignment]
        with pytest.raises(ConfigurationError) as exc_info:
            PlatformSettings.load(env)
        message = str(exc_info.value)
        assert "INFRA_STUB_PORT must be a nonempty value without surrounding whitespace" in message
        assert message.count("INFRA_STUB_PORT") == 1

    def test_load_uses_os_environ_when_environ_is_none(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("FREIGHT_ENV", "lab")
        monkeypatch.setenv("INFRA_CONSUL_URL", "http://consul-env:8500/")
        monkeypatch.setenv("INFRA_RABBITMQ_HOST", "rabbit-env")
        monkeypatch.setenv("INFRA_REDIS_HOST", "redis-env")
        monkeypatch.setenv("INFRA_STUB_PORT", "8081")

        settings = PlatformSettings.load()

        assert settings.freight_env == "lab"
        assert settings.consul_url == "http://consul-env:8500"
        assert settings.rabbitmq_host == "rabbit-env"
        assert settings.redis_host == "redis-env"
        assert settings.stub_port == 8081

    def test_load_secret_uses_os_environ_when_environ_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        secret_file = tmp_path / "env_secret"
        secret_file.write_text("from-os-environ\n", encoding="utf-8")
        monkeypatch.setenv("API_TOKEN_FILE", str(secret_file))

        secret = load_secret("API_TOKEN")

        assert secret.reveal() == "from-os-environ"
