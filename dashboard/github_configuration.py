"""Receive an encrypted configuration from a specific GitHub Actions run."""
import io
import os
from pathlib import Path
import subprocess
import tempfile
import zipfile

import requests


MAX_ARCHIVE_BYTES = 2 * 1024 * 1024
ARTIFACT_FILE = "configuration.cms"


def generate_recipient(directory):
    certificate = directory / "recipient.pem"
    result = subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-days", "1",
         "-subj", "/CN=AdminNginx provisioning", "-keyout", str(directory / "key.pem"),
         "-out", str(certificate)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False,
    )
    if result.returncode:
        raise RuntimeError("Impossible de générer la clé temporaire de provisionnement.")
    return certificate.read_text(encoding="ascii")


def install_configuration(base, headers, run_id, request_id, directory, project_dir, api):
    artifacts = api("GET", f"/actions/runs/{run_id}/artifacts?name=adminnginx-env-{request_id}",
                    "Recherche de la configuration chiffrée")
    matches = [
        item for item in artifacts.get("artifacts", [])
        if item.get("name") == f"adminnginx-env-{request_id}" and not item.get("expired")
    ]
    if len(matches) != 1 or not isinstance(matches[0].get("id"), int):
        raise RuntimeError("Le workflow n’a pas publié exactement une configuration chiffrée pour cette demande.")

    try:
        with requests.get(f"{base}/actions/artifacts/{matches[0]['id']}/zip",
                          headers=headers, stream=True, timeout=30) as response:
            if not response.ok:
                raise RuntimeError(f"Téléchargement de la configuration chiffrée refusé (HTTP {response.status_code}).")
            archive = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                archive.extend(chunk)
                if len(archive) > MAX_ARCHIVE_BYTES:
                    raise RuntimeError("Archive de configuration chiffrée trop volumineuse.")
    except requests.RequestException:
        raise RuntimeError("Téléchargement de la configuration chiffrée interrompu.") from None

    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            entries = bundle.infolist()
            if len(entries) != 1 or entries[0].filename != ARTIFACT_FILE or entries[0].file_size > MAX_ARCHIVE_BYTES:
                raise ValueError()
            encrypted = bundle.read(entries[0])
    except (ValueError, RuntimeError, NotImplementedError, zipfile.BadZipFile):
        raise RuntimeError("Archive de configuration chiffrée invalide.") from None

    try:
        result = subprocess.run(
            ["openssl", "cms", "-decrypt", "-binary", "-inform", "DER",
             "-recip", str(directory / "recipient.pem"), "-inkey", str(directory / "key.pem")],
            input=encrypted, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=30, check=False,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("Délai dépassé pendant le déchiffrement de la configuration.") from None
    if result.returncode or not result.stdout:
        raise RuntimeError("Impossible de déchiffrer la configuration de cette demande.")

    path = project_dir / ".env"
    if project_dir.is_symlink() or path.is_symlink():
        raise RuntimeError("Le dossier projet et le .env ne doivent pas être des liens symboliques.")
    project_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=project_dir, prefix=".adminnginx-env-", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(result.stdout)
            output.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
