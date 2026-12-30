"""Issue a lab token using curl and print only verified, non-secret evidence."""

import argparse
import json
import ssl
import subprocess
from pathlib import Path
from urllib.request import urlopen

from freight_platform.jwt import JwksCache, TokenVerifier

ROOT = Path(__file__).resolve().parents[1]
CERT = ROOT / "run/secrets/gateway.pem"
SEEDS = ROOT / "run/auth-seed"


def grant(name, service=False):
    secret = (SEEDS / f"{name}.secret").read_text().rstrip("\r\n")
    if service:
        return {"grant_type": "client_credentials", "client_id": name, "secret": secret}
    return {"grant_type": "password", "username": name, "password": secret}


def verifiers(origin):
    context = ssl.create_default_context(cafile=str(CERT))

    def fetch(url):
        with urlopen(url, context=context, timeout=5) as response:
            return json.load(response)

    cache = JwksCache(origin + "/.well-known/jwks.json", fetch=fetch)
    return {aud: TokenVerifier(cache, audience=aud) for aud in ("freight-api", "freight-internal")}


def demo(origin, name, service, verifier):
    result = subprocess.run(
        [
            "curl",
            "--silent",
            "--fail",
            "--noproxy",
            "*",
            "--max-time",
            "10",
            "--cacert",
            str(CERT),
            "-H",
            "Content-Type: application/json",
            "--data-binary",
            "@-",
            origin + "/api/v1/auth/token",
        ],
        input=json.dumps(grant(name, service)).encode(),
        capture_output=True,
        check=True,
    )
    response = json.loads(result.stdout)
    claims = verifier.verify(response["accessToken"])
    print(
        json.dumps(
            {
                "verified": True,
                "grant": "client_credentials" if service else "password",
                "audience": claims["aud"],
                "claimNames": sorted(claims),
                "ttlSeconds": claims["exp"] - claims["iat"],
            }
        )
    )
    return response


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18443)
    parser.add_argument("--service", action="store_true")
    args = parser.parse_args()
    origin = f"https://localhost:{args.port}"
    audience = "freight-internal" if args.service else "freight-api"
    name = "matching-service" if args.service else "shipper"
    demo(origin, name, args.service, verifiers(origin)[audience])


if __name__ == "__main__":
    main()
