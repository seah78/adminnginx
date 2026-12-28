"""Receive GitHub workflow notifications for the ASTRA deployment pilot."""
import hmac
import json
import os
import re
import threading

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import generator
from .image_update import image_site, update_image_live
from .operation_store import create_operation


REPOSITORY = "seah78/astra"
VHOST = "astra.seah.ovh.conf"


@csrf_exempt
@require_POST
def github_workflow_webhook(request):
    secret = os.environ.get("ADMINNGINX_ASTRA_WEBHOOK_SECRET")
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
            payload["repository"]["full_name"].lower() == REPOSITORY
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

    vhost = generator.get_vhost_detail(VHOST)
    data = image_site(vhost) if vhost else None
    if not data or data["github_repo"] != REPOSITORY:
        return JsonResponse({"status": "site_unavailable"}, status=409)

    operation_id = create_operation("update_image")
    threading.Thread(
        target=update_image_live,
        args=(VHOST, operation_id),
        kwargs={"expected_repository": REPOSITORY, "expected_sha": sha},
        daemon=True,
    ).start()
    return JsonResponse({"status": "accepted", "operation_id": operation_id}, status=202)
