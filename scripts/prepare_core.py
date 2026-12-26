"""Prepare local Compose credentials and TLS material without rotating existing secrets."""

import base64
import hashlib
import json
import os
import secrets
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / "run/secrets"


def password(name: str) -> str:
    path = DIRECTORY / f"{name}.secret"
    if not path.exists():
        path.write_text(secrets.token_hex(32), encoding="ascii")
    return path.read_text(encoding="ascii").strip()


def prepare_broker() -> None:
    topology = json.loads((ROOT / "infra/compose/definitions.json").read_text(encoding="utf-8"))
    salt = secrets.token_bytes(4)
    digest = hashlib.sha256(salt + password("rabbitmq").encode()).digest()
    topology["users"] = [
        {
            "name": "freight",
            "password_hash": base64.b64encode(salt + digest).decode(),
            "hashing_algorithm": "rabbit_password_hashing_sha256",
            "tags": ["management"],
        }
    ]
    topology["permissions"] = [
        {
            "user": "freight",
            "vhost": "/",
            "configure": ".*",
            "write": ".*",
            "read": ".*",
        }
    ]
    (DIRECTORY / "rabbitmq.json").write_text(json.dumps(topology), encoding="utf-8")


def prepare_certificate() -> None:
    key = DIRECTORY / "gateway.key"
    cert = DIRECTORY / "gateway.pem"
    if key.exists() and cert.exists():
        return
    if key.exists() or cert.exists():
        raise SystemExit("Incomplete gateway certificate pair. Restore the missing file.")
    openssl = shutil.which("openssl") or Path("C:/Program Files/Git/mingw64/bin/openssl.exe")
    if not Path(openssl).is_file():
        raise SystemExit("Install OpenSSL or Git for Windows to generate local TLS files.")
    subprocess.run(
        [
            openssl,
            "req",
            "-config",
            os.devnull,
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "365",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-keyout",
            key,
            "-out",
            cert,
        ],
        check=True,
        cwd=DIRECTORY,
        stderr=subprocess.PIPE,
    )


def main() -> None:
    DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("matching", "events", "ledger", "auth", "grafana"):
        password(name)
    prepare_broker()
    prepare_certificate()


if __name__ == "__main__":
    main()
