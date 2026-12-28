"""Update an already provisioned GHCR image without regenerating the site."""
import fcntl
import json
import os
import re
import tempfile

import requests

from . import generator
from .operation_store import finish_operation
from .provisioner import PROTECTED_CONTAINERS, run_live_step


def image_site(vhost):
    name = vhost.get("container_name") or ""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) or name.lower() in PROTECTED_CONTAINERS:
        return None
    ports = set(re.findall(rf"proxy_pass\s+http://{re.escape(name)}:(\d{{1,5}})(?:[/;\s])", vhost["content"]))
    if len(ports) != 1:
        return None
    directory = generator.HOST_OPT_DIR / name
    override = directory / ".adminnginx-image.json"
    compose = directory / "docker-compose.prod.yml"
    env = directory / ".env"
    if any(path.is_symlink() for path in (directory, override, compose, env)):
        return None
    if not all(path.is_file() for path in (override, compose, env)):
        return None
    try:
        config = json.loads(override.read_text())
        image = config["services"][name]["image"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(image, str):
        return None
    match = re.fullmatch(
        r"ghcr\.io/([a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9_.-]*)"
        r"(?::(?:sha-[a-f0-9]{40}|provision-[a-f0-9]{32})|@sha256:[a-f0-9]{64})",
        image,
    )
    if not match:
        return None
    repository = match.group(1)
    if repository.split("/")[1] != name.lower():
        return None
    return {
        "deployment_mode": "github", "project_name": name, "container_name": name,
        "internal_port": int(ports.pop()), "github_repo": repository, "ghcr_image": image,
    }


def latest_published_image(repository):
    token = os.environ.get("ADMINNGINX_GITHUB_TOKEN")
    if not token:
        return False, "ADMINNGINX_GITHUB_TOKEN est absent."
    try:
        response = requests.get(
            f"https://api.github.com/repos/{repository}/actions/workflows/deploy.yml/runs",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            params={"branch": "main", "event": "push", "status": "success", "per_page": 1},
            timeout=20,
        )
        if not response.ok:
            return False, f"Recherche de l’image publiée refusée (GitHub HTTP {response.status_code}). Vérifiez le jeton et le workflow deploy.yml."
        runs = response.json().get("workflow_runs", [])
    except (requests.RequestException, ValueError):
        return False, "Impossible de consulter le workflow de publication GitHub."
    sha = runs[0].get("head_sha", "") if runs else ""
    if not re.fullmatch(r"[a-f0-9]{40}", sha):
        return False, "Aucun push réussi sur main dans le workflow deploy.yml."
    return True, f"ghcr.io/{repository}:sha-{sha}"


def deploy_image_update(data, image):
    directory = generator.HOST_OPT_DIR / data["project_name"]
    compose = directory / "docker-compose.prod.yml"
    override = directory / ".adminnginx-image.json"
    previous = override.read_bytes()
    updated = {**data, "ghcr_image": image}
    success, message = generator.run_application_compose(compose, updated, service_only=True)
    if success:
        success, message = generator.verify_application_container(updated)
    if success:
        # Apply existing vhosts against the container's new Docker address.
        success, _ = generator.nginx_reload()
        if not success:
            message = "L’image a démarré, mais Nginx n’a pas pu être rechargé."

    if not success:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
            try:
                output.write(previous)
                output.flush()
                os.replace(output.name, override)
            finally:
                if os.path.exists(output.name):
                    os.unlink(output.name)
        restored, _ = generator.run_application_compose(compose, data, write_image_override=False, service_only=True)
        if restored:
            restored, _ = generator.verify_application_container(data)
        if restored:
            restored, _ = generator.nginx_reload()
        status = "Image précédente restaurée." if restored else "La restauration de l’image précédente a échoué."
        return False, f"{message}\n{status}"
    return True, f"Image déployée : {image}"


def webhook_image(repository, sha):
    token = os.environ.get("ADMINNGINX_GITHUB_TOKEN")
    if not token:
        return False, "ADMINNGINX_GITHUB_TOKEN est absent."
    try:
        response = requests.get(
            f"https://api.github.com/repos/{repository}/git/ref/heads/main",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            timeout=20,
        )
        if not response.ok:
            return False, f"Vérification de main refusée (GitHub HTTP {response.status_code})."
        head = response.json().get("object", {}).get("sha")
    except (requests.RequestException, ValueError):
        return False, "Impossible de vérifier le commit actuel de main."
    if head != sha:
        return False, "Le commit signalé n’est plus en tête de main. Image écartée."
    return True, f"ghcr.io/{repository}:sha-{sha}"


def update_image_live(filename, operation_id, *, expected_repository=None, expected_sha=None):
    success = False
    try:
        with (generator.HOST_OPT_DIR / ".adminnginx-provision.lock").open("a") as lock:
            flags = fcntl.LOCK_EX if expected_repository else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(lock, flags)
            vhost = generator.get_vhost_detail(filename)
            data = image_site(vhost) if vhost else None
            if data is None or (expected_repository and data["github_repo"] != expected_repository):
                run_live_step(operation_id, "Vérification du site", lambda: (False, "Site non compatible avec la mise à jour par image."))
                return

            selected = []
            def lookup():
                if expected_sha:
                    found, output = webhook_image(data["github_repo"], expected_sha)
                else:
                    found, output = latest_published_image(data["github_repo"])
                if found:
                    selected.append(output)
                return found, output

            step = "Vérification de l’image du webhook" if expected_sha else "Recherche de la dernière image publiée"
            if not run_live_step(operation_id, step, lookup):
                return
            image = selected[0]
            if image == data["ghcr_image"]:
                success = run_live_step(operation_id, "Vérification de la version", lambda: (True, "Le site utilise déjà cette image."))
            else:
                success = run_live_step(operation_id, "Déploiement de l’image", lambda: deploy_image_update(data, image))
    except OSError:
        run_live_step(operation_id, "Accès au déploiement", lambda: (False, "Une opération est déjà en cours ou le montage /opt est inaccessible."))
    finally:
        finish_operation(operation_id, success)
