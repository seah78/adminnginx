"""Dispatch a secret-aware workflow; never retrieve or log secret values."""
import hashlib
import json
import os
import time
import uuid
from urllib.parse import quote

import requests


def prepare_github_project(data, project_dir):
    token = os.environ.get("ADMINNGINX_GITHUB_TOKEN")
    if not token:
        return False, "Configurez ADMINNGINX_GITHUB_TOKEN (Actions lecture/écriture sur le dépôt)."
    request_id = uuid.uuid4().hex
    base = f"https://api.github.com/repos/{data['github_repo']}"
    workflow = "adminnginx-provision.yml"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

    def api(method, path, **kwargs):
        response = requests.request(method, base + path, headers=headers, timeout=30, **kwargs)
        if not response.ok:
            # GitHub errors can include inputs; do not persist response bodies.
            raise RuntimeError(f"GitHub HTTP {response.status_code} : vérifiez le workflow, la référence et les droits du jeton.")
        return response.json() if response.content else {}

    try:
        environment = quote(data["github_environment"], safe="")
        api("GET", f"/environments/{environment}")
        api("POST", f"/actions/workflows/{workflow}/dispatches", json={
            "ref": data.get("github_ref") or "main",
            "inputs": {"environment": data["github_environment"], "request_id": request_id},
        })
        deadline = time.monotonic() + int(os.getenv("ADMINNGINX_BUILD_TIMEOUT", "1800"))
        run_id = None
        while time.monotonic() < deadline:
            if run_id is None:
                runs = api("GET", f"/actions/workflows/{workflow}/runs?event=workflow_dispatch&per_page=100")
                run = next((r for r in runs.get("workflow_runs", [])
                            if r.get("display_title") == f"adminnginx-{request_id}"), None)
                if run:
                    run_id = run["id"]
            else:
                run = api("GET", f"/actions/runs/{run_id}")
            if run_id and run.get("status") == "completed":
                if run.get("conclusion") != "success":
                    return False, f"Le workflow GitHub a échoué : {run.get('html_url', '')}"
                receipt = project_dir / f".adminnginx-{request_id}.json"
                if not receipt.is_file() or not (project_dir / ".env").is_file():
                    return False, "Workflow terminé mais .env/reçu absent ici : vérifiez le serveur de l’environnement GitHub."
                metadata = json.loads(receipt.read_text())
                digest = hashlib.sha256((project_dir / ".env").read_bytes()).hexdigest()
                if metadata.get("env_sha256") != digest:
                    return False, "Le .env a changé depuis sa préparation. Relancez l’ajout."
                data["ghcr_image"] = f"ghcr.io/{data['github_repo'].lower()}:provision-{request_id}"
                receipt.unlink()
                return True, f"Configuration prête et image construite : {run.get('html_url', '')}"
            time.sleep(5)
        return False, "Délai GitHub dépassé. Vérifiez les validations de l’environnement et le workflow avant de relancer."
    except requests.RequestException:
        return False, "Connexion GitHub impossible. Aucun secret n’a été enregistré dans les logs."
    except (OSError, ValueError, RuntimeError) as error:
        return False, str(error)
