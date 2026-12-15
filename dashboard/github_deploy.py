"""Dispatch and follow GitHub provisioning workflows."""
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import time
import uuid
from urllib.parse import quote

import requests

from .github_configuration import generate_recipient, install_configuration


def prepare_github_project(data, project_dir):
    if not data.get("github_local_env"):
        return run_github_provision(data, project_dir)
    try:
        with tempfile.TemporaryDirectory(prefix="adminnginx-recipient-") as directory:
            return run_github_provision(data, project_dir, Path(directory))
    except (OSError, subprocess.TimeoutExpired):
        return False, "Impossible de préparer la clé temporaire. Vérifiez OpenSSL et l’espace temporaire."


def run_github_provision(data, project_dir, recipient_dir=None):
    token = os.environ.get("ADMINNGINX_GITHUB_TOKEN")
    if not token:
        return False, "Configurez ADMINNGINX_GITHUB_TOKEN (Actions lecture/écriture sur le dépôt)."
    request_id = uuid.uuid4().hex
    base = f"https://api.github.com/repos/{data['github_repo']}"
    workflow = "adminnginx-central-provision.yml" if recipient_dir else "adminnginx-provision.yml"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

    def api(method, path, operation, missing="Vérifiez les droits du jeton.", **kwargs):
        try:
            response = requests.request(method, base + path, headers=headers, timeout=30, **kwargs)
        except requests.Timeout:
            raise RuntimeError(f"{operation} : GitHub n'a pas répondu dans le délai imparti.") from None
        except requests.RequestException:
            raise RuntimeError(f"{operation} : connexion à l'API GitHub impossible.") from None
        if not response.ok:
            hints = {
                401: "Jeton invalide, expiré ou révoqué.",
                403: "Vérifiez les permissions du jeton, les restrictions GitHub et la limite API.",
                404: missing,
                422: "Vérifiez la branche ou le tag et les paramètres du workflow.",
            }
            status = response.status_code
            raise RuntimeError(f"{operation} (GitHub HTTP {status}) : {hints.get(status, 'Requête refusée par GitHub.')}")
        return response.json() if response.content else {}

    try:
        environment = quote(data["github_environment"], safe="")
        api("GET", "", "Accès au dépôt",
            "Vérifiez owner/repository et l'accès de ADMINNGINX_GITHUB_TOKEN à ce dépôt.")
        api("GET", f"/environments/{environment}", "Accès à l'environnement GitHub",
            "Vérifiez le nom dans Settings → Environments et les droits de lecture du jeton.")
        api("GET", f"/actions/workflows/{workflow}", "Recherche du workflow de provisionnement",
            f"Vérifiez que .github/workflows/{workflow} est sur la branche par défaut.")
        inputs = {"environment": data["github_environment"], "request_id": request_id}
        if recipient_dir:
            inputs["recipient"] = generate_recipient(recipient_dir)
        dispatch = api("POST", f"/actions/workflows/{workflow}/dispatches", "Déclenchement du workflow",
                       "Vérifiez la référence choisie et la permission Actions : lecture/écriture.", json={
            "ref": data.get("github_ref") or "main",
            "inputs": inputs,
        })
        deadline = time.monotonic() + int(os.getenv("ADMINNGINX_BUILD_TIMEOUT", "1800"))
        run_id = dispatch.get("workflow_run_id")
        while time.monotonic() < deadline:
            if run_id is None:
                runs = api("GET", f"/actions/workflows/{workflow}/runs?event=workflow_dispatch&per_page=100", "Recherche de l’exécution GitHub")
                run = next((r for r in runs.get("workflow_runs", [])
                            if r.get("display_title") == f"adminnginx-{request_id}"), None)
                if run:
                    run_id = run["id"]
            else:
                run = api("GET", f"/actions/runs/{run_id}", "Suivi de l’exécution GitHub")
            if run_id and run.get("status") == "completed":
                if run.get("conclusion") != "success":
                    run_url = f"https://github.com/{data['github_repo']}/actions/runs/{run_id}"
                    try:
                        jobs = api("GET", f"/actions/runs/{run_id}/jobs", "Lecture des étapes GitHub")
                        detail = workflow_failure_detail(jobs)
                    except (RuntimeError, ValueError):
                        detail = ""
                    return False, f"Workflow GitHub terminé ({run.get('conclusion', 'échec')}). {detail} {run_url}".strip()
                image_tag = f"provision-{request_id}"
                if recipient_dir:
                    sha = run.get("head_sha", "")
                    if not re.fullmatch(r"[a-f0-9]{40}", sha):
                        return False, "GitHub n’a pas fourni le commit de l’image à déployer."
                    image_tag = f"sha-{sha}"
                    install_configuration(base, headers, run_id, request_id, recipient_dir, project_dir, api)
                else:
                    receipt = project_dir / f".adminnginx-{request_id}.json"
                    if not receipt.is_file() or not (project_dir / ".env").is_file():
                        return False, "Workflow terminé mais .env/reçu absent ici : vérifiez le serveur de l’environnement GitHub."
                    metadata = json.loads(receipt.read_text())
                    digest = hashlib.sha256((project_dir / ".env").read_bytes()).hexdigest()
                    if metadata.get("env_sha256") != digest:
                        return False, "Le .env a changé depuis sa préparation. Relancez l’ajout."
                    receipt.unlink()
                data["ghcr_image"] = f"ghcr.io/{data['github_repo'].lower()}:{image_tag}"
                return True, f"Configuration prête et image sélectionnée : {run.get('html_url', '')}"
            time.sleep(5)
        return False, "Délai GitHub dépassé. Vérifiez les validations de l’environnement et le workflow avant de relancer."
    except RuntimeError as error:
        return False, str(error)
    except OSError:
        return False, "Impossible d’accéder au .env ou au reçu sur le montage /opt. Vérifiez les permissions."
    except ValueError:
        return False, "Réponse GitHub, reçu de provisionnement ou délai configuré invalide."


def workflow_failure_detail(payload):
    messages = {
        "Vérifier l’image publiée": "Image du commit indisponible sur GHCR. Vérifiez que le workflow déclenché par le push a publié l’image et que GitHub Actions peut lire le paquet.",
        "Chiffrer la configuration": "Chiffrement du .env en échec. Vérifiez ADMINNGINX_ENV_KEYS et les valeurs de l’environnement GitHub.",
        "Publier la configuration chiffrée": "Publication de la configuration chiffrée en échec.",
        "Run actions/checkout@v4": "Récupération du code en échec. Vérifiez la référence et l’accès au dépôt.",
        "Préparer la configuration sur le serveur": "Préparation du .env en échec. Ouvrez cette étape dans GitHub Actions pour le diagnostic SSH ou configuration.",
        "Nom de l’image": "Le nom ou le tag de l’image n’a pas pu être déterminé.",
        "Run docker/setup-buildx-action@v3": "Initialisation du moteur de build Docker en échec.",
        "Run docker/login-action@v3": "Connexion de GitHub Actions à GHCR refusée ou indisponible. Vérifiez le GITHUB_TOKEN et le registre.",
        "Run docker/build-push-action@v6": "Construction ou publication GHCR en échec. Ouvrez cette étape pour distinguer une erreur de build d’un refus de publication.",
    }
    for job in payload.get("jobs", []):
        for step in job.get("steps", []):
            if step.get("conclusion") == "failure":
                return messages.get(step.get("name"), "Une étape du workflow a échoué. Consultez le journal GitHub.")
    return ""
