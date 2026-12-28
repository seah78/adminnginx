"""Receive GitHub workflow notifications for configured sites."""
import hmac
import json
import os
import re
import threading
import tempfile
from pathlib import Path

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import generator
from .image_update import image_site, update_image_live, webhook_image
from .operation_store import create_operation, finish_operation
from .provisioner import run_live_step


SITES = {
    "adminnginx": ("seah78/adminnginx", None, "ADMINNGINX_SELF_WEBHOOK_SECRET"),
    "astra": ("seah78/astra", "astra.seah.ovh.conf", "ADMINNGINX_ASTRA_WEBHOOK_SECRET"),
    "cvportfolio": (
        "seah78/cvportfolio", "sebastien.herlant.fr.conf",
        "ADMINNGINX_CVPORTFOLIO_WEBHOOK_SECRET",
    ),
    "star-seah-tizen": (
        "seah78/star-seah-tizen", "star-seah-tizen.com.conf",
        "ADMINNGINX_STAR_SEAH_TIZEN_WEBHOOK_SECRET",
    ),
}


@csrf_exempt
@require_POST
def github_workflow_webhook(request, site="astra"):
    if site not in SITES:
        return JsonResponse({"status": "disabled"}, status=404)
    repository, filename, secret_name = SITES[site]
    secret = os.environ.get(secret_name)
    if not secret:
        return JsonResponse({"status": "disabled"}, status=404)

    body = request.body
    signature = request.headers.get("X-Hub-Signature-256", "")
    expected = "sha256=" + hmac.digest(secret.encode(), body, "sha256").hex()
    if not hmac.compare_digest(signature.encode(), expected.encode()):
        return JsonResponse({"status": "invalid_signature"}, status=403)

    event = request.headers.get("X-GitHub-Event")
    if event == "ping":
        return JsonResponse({"status": "ok"})
    if event != "workflow_run":
        return JsonResponse({"status": "ignored"})

    try:
        payload = json.loads(body)
        run = payload["workflow_run"]
        eligible = (
            payload["repository"]["full_name"].lower() == repository
            and payload["action"] == "completed"
            and run["conclusion"] == "success"
            and run["event"] == "push"
            and run["head_branch"] == "main"
            and run["path"] == ".github/workflows/deploy.yml"
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return JsonResponse({"status": "invalid_payload"}, status=400)

    if not eligible:
        return JsonResponse({"status": "ignored"})

    sha = run.get("head_sha", "")
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}", sha):
        return JsonResponse({"status": "invalid_commit"}, status=400)

    if filename is None:
        operation_id = create_operation("self_update")
        threading.Thread(
            target=queue_adminnginx_update, args=(repository, sha, operation_id), daemon=True,
        ).start()
        return JsonResponse({"status": "accepted", "operation_id": operation_id}, status=202)

    vhost = generator.get_vhost_detail(filename)
    data = image_site(vhost) if vhost else None
    if not data or data["github_repo"] != repository:
        return JsonResponse({"status": "site_unavailable"}, status=409)

    operation_id = create_operation("update_image")
    threading.Thread(
        target=update_image_live,
        args=(filename, operation_id),
        kwargs={"expected_repository": repository, "expected_sha": sha},
        daemon=True,
    ).start()
    return JsonResponse({"status": "accepted", "operation_id": operation_id}, status=202)


def queue_adminnginx_update(repository, sha, operation_id):
    def queue():
        valid, message = webhook_image(repository, sha)
        if not valid:
            return False, message
        directory = Path("/app/data")
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as pending:
            try:
                pending.write(f"{sha}\n".encode())
                pending.flush()
                os.replace(pending.name, directory / "adminnginx-update.pending")
            finally:
                Path(pending.name).unlink(missing_ok=True)
        return True, "Mise à jour transmise au service hôte. Consultez le journal adminnginx-update."

    success = run_live_step(operation_id, "Transmission du déploiement au serveur", queue)
    finish_operation(operation_id, success)
