"""Encrypt the selected environment for the requesting AdminNginx instance."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

from adminnginx_prepare import PreparationError, render_env


def main():
    secrets = json.loads(os.environ["DEPLOY_SECRETS"])
    variables = json.loads(os.environ["DEPLOY_VARS"])
    try:
        keys = json.loads(variables.get("ADMINNGINX_ENV_KEYS", "[]"))
    except json.JSONDecodeError:
        raise PreparationError("ADMINNGINX_ENV_KEYS doit contenir un tableau JSON valide.") from None
    content = render_env(secrets, variables, keys).encode("utf-8")
    with tempfile.TemporaryDirectory() as directory:
        certificate = Path(directory) / "recipient.pem"
        certificate.write_text(os.environ["ADMINNGINX_RECIPIENT"], encoding="ascii")
        result = subprocess.run(
            ["openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER",
             "-out", os.environ["ADMINNGINX_ENCRYPTED_PATH"], str(certificate)],
            input=content, capture_output=True, timeout=30, check=False,
        )
        if result.returncode:
            raise PreparationError("Impossible de chiffrer la configuration avec le certificat fourni.")


if __name__ == "__main__":
    try:
        main()
    except PreparationError as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit("Impossible de lire ou de chiffrer la configuration GitHub.") from None
