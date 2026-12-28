"""Prepare local Compose credentials and TLS material without rotating existing secrets."""

import base64
import hashlib
import json
import os
import secrets
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / "run/secrets"


def password(name: str) -> str:
    path = DIRECTORY / f"{name}.secret"
    if not path.exists():
        with path.open("x", encoding="ascii") as handle:
            handle.write(secrets.token_hex(32))
    value = path.read_text(encoding="ascii").strip()
    if not value:
        raise SystemExit(f"Empty secret file: {path.name}")
    return value


def protect(path: Path, mode: int) -> None:
    if path.is_symlink() or not (path.is_dir() or path.is_file()):
        raise SystemExit(f"Unexpected secret path: {path.name}")
    if os.name == "posix":
        if path.stat().st_uid != os.getuid() or (path.is_file() and path.stat().st_nlink != 1):
            raise SystemExit(f"Unsafe secret ownership or link count: {path.name}")
        path.chmod(mode)
        if stat.S_IMODE(path.stat().st_mode) != mode:
            raise SystemExit(f"Cannot protect {path.name}")


def mount_copy(source: Path) -> None:
    # File-backed Compose secrets preserve host modes. Non-root container UIDs
    # need a readable copy, confined to an owner-only directory on the host.
    target = DIRECTORY / "mounts" / source.name
    if target.exists() or target.is_symlink():
        protect(target, 0o600)
    target.write_bytes(source.read_bytes())
    protect(target, 0o444)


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
    if DIRECTORY.is_symlink():
        raise SystemExit("Refusing a symlinked secrets directory")
    DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    protect(DIRECTORY, 0o700)
    mounts = DIRECTORY / "mounts"
    if mounts.is_symlink():
        raise SystemExit("Refusing a symlinked mounts directory")
    mounts.mkdir(mode=0o700, exist_ok=True)
    protect(mounts, 0o700)
    for path in DIRECTORY.iterdir():
        if path != mounts:
            protect(path, 0o600)
    for name in ("matching", "events", "ledger", "auth", "grafana"):
        password(name)
    for name in ("matching", "events", "ledger", "auth"):
        password(name + "_monitor")
    prepare_broker()
    prepare_certificate()
    for path in DIRECTORY.iterdir():
        if path != mounts:
            protect(path, 0o600)
    for name in ("matching_monitor", "events_monitor", "ledger_monitor", "auth_monitor", "grafana"):
        mount_copy(DIRECTORY / f"{name}.secret")
    mount_copy(DIRECTORY / "rabbitmq.json")


if __name__ == "__main__":
    previous = os.umask(0o077)
    try:
        main()
    finally:
        os.umask(previous)
