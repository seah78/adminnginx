import threading
import base64
import qrcode

from io import BytesIO
from django.contrib import messages
from django_otp.plugins.otp_totp.models import TOTPDevice

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render, redirect
from django.views.decorators.http import require_POST

from .forms import (
    SiteProvisionForm,
    DomainDiagnosticForm,
    VhostEditForm,
    TwoFactorVerifyForm,
)

from .generator import (
    add_ipv6_listeners,
    validate_vhost_update,
    list_vhosts,
    get_vhost_detail,
    get_dashboard_summary,
    nginx_test,
    nginx_reload,
)

from .image_update import image_site, update_image_live
from .diagnostics import run_domain_diagnostics
from .operation_store import create_operation, get_operation
from .provisioner import provision_site_live, delete_site_live
from .version import get_version_info


def version_view(request):
    response = JsonResponse(get_version_info())
    response["Cache-Control"] = "no-store"
    return response


@login_required
def dashboard_home(request):
    summary = get_dashboard_summary()

    return render(
        request,
        "dashboard/index.html",
        {
            "summary": summary,
        },
    )


@login_required
def site_create(request):
    form = SiteProvisionForm()

    if request.method == "POST":
        form = SiteProvisionForm(request.POST)

        if form.is_valid():
            data = form.cleaned_data.copy()

            owner, repo = data["github_repo"].split("/")

            data["project_name"] = repo
            data["container_name"] = repo
            data["server_path"] = f"/opt/{repo}"
            data["ghcr_image"] = f"ghcr.io/{owner.lower()}/{repo.lower()}:latest"

            operation_id = create_operation("provision_site")

            thread = threading.Thread(
                target=provision_site_live,
                args=(data, operation_id),
                daemon=True,
            )
            thread.start()

            return redirect(
                "operation_progress",
                operation_id=operation_id,
            )

    return render(
        request,
        "dashboard/site_create.html",
        {
            "form": form,
        },
    )


@login_required
def site_list(request):
    vhosts = list_vhosts()
    for vhost in vhosts:
        vhost["can_update_image"] = image_site(vhost) is not None

    return render(
        request,
        "dashboard/site_list.html",
        {
            "vhosts": vhosts,
        },
    )


@login_required
def site_detail(request, filename):
    vhost = get_vhost_detail(filename)

    if vhost is None:
        return render(
            request,
            "dashboard/site_detail.html",
            {
                "vhost": None,
                "diagnostics": [],
            },
            status=404,
        )

    diagnostics = []

    if vhost["primary_domain"] != "Non détecté":
        diagnostics = run_domain_diagnostics(
            vhost["primary_domain"]
        )

    return render(
        request,
        "dashboard/site_detail.html",
        {
            "vhost": vhost,
            "diagnostics": diagnostics,
            "can_update_image": image_site(vhost) is not None,
        },
    )


@login_required
@require_POST
def site_update_image(request, filename):
    vhost = get_vhost_detail(filename)
    if vhost is None or image_site(vhost) is None:
        messages.error(request, "Ce site ne dispose pas d’une image publiée compatible.")
        return redirect("site_detail", filename=filename)
    operation_id = create_operation("update_image")
    threading.Thread(target=update_image_live, args=(filename, operation_id), daemon=True).start()
    return redirect("operation_progress", operation_id=operation_id)


@login_required
def site_edit(request, filename):
    vhost = get_vhost_detail(filename)

    if vhost is None:
        return render(
            request,
            "dashboard/site_edit.html",
            {
                "vhost": None,
                "form": None,
            },
            status=404,
        )

    content = vhost["content"]
    _, missing_ipv6 = add_ipv6_listeners(content)
    form = VhostEditForm(initial={"content": content})
    preview_count = None
    validation_output = ""

    if request.method == "POST":
        form = VhostEditForm(request.POST)
        if form.is_valid():
            submitted = form.cleaned_data["content"]
            if request.POST.get("action") == "preview_ipv6":
                corrected, preview_count = add_ipv6_listeners(submitted)
                form = VhostEditForm(initial={"content": corrected})
            else:
                success, validation_output = validate_vhost_update(filename, submitted)
                if success:
                    return redirect("site_detail", filename=filename)
                form.add_error("content", "Enregistrement impossible. Consultez le diagnostic ci-dessous.")

    return render(request, "dashboard/site_edit.html", {
        "vhost": vhost,
        "form": form,
        "missing_ipv6": missing_ipv6,
        "preview_count": preview_count,
        "validation_output": validation_output,
    })


@login_required
def site_delete(request, filename):
    if request.method != "POST":
        return redirect("site_detail", filename=filename)

    operation_id = create_operation("delete_site")

    thread = threading.Thread(
        target=delete_site_live,
        args=(filename, operation_id),
        daemon=True,
    )
    thread.start()

    return redirect(
        "operation_progress",
        operation_id=operation_id,
    )


@login_required
@require_POST
def nginx_test_view(request, filename):
    success, output = nginx_test()

    request.session["nginx_test"] = {
        "success": success,
        "output": output,
    }

    return redirect("site_detail", filename=filename)


@login_required
@require_POST
def nginx_reload_view(request, filename):
    success, output = nginx_reload()

    request.session["nginx_reload"] = {
        "success": success,
        "output": output,
    }

    return redirect("site_detail", filename=filename)


@login_required
def diagnostics_view(request):
    form = DomainDiagnosticForm()
    results = None
    domain = None

    if request.method == "POST":
        form = DomainDiagnosticForm(request.POST)

        if form.is_valid():
            domain = form.cleaned_data["domain"].strip().lower()
            results = run_domain_diagnostics(domain)

    return render(
        request,
        "dashboard/diagnostics.html",
        {
            "form": form,
            "results": results,
            "domain": domain,
        },
    )


@login_required
def operation_progress(request, operation_id):
    return render(
        request,
        "dashboard/operation_progress.html",
        {
            "operation_id": operation_id,
        },
    )


@login_required
def operation_status(request, operation_id):
    return JsonResponse(get_operation(operation_id))


@login_required
def security_view(request):
    device = TOTPDevice.objects.filter(
        user=request.user,
        confirmed=True,
    ).first()

    return render(
        request,
        "dashboard/security.html",
        {
            "two_factor_enabled": device is not None,
        },
    )


@login_required
def two_factor_setup(request):
    device, created = TOTPDevice.objects.get_or_create(
        user=request.user,
        name="default",
        defaults={
            "confirmed": False,
        },
    )

    if device.confirmed:
        return redirect("security")

    form = TwoFactorVerifyForm()

    if request.method == "POST":
        form = TwoFactorVerifyForm(request.POST)

        if form.is_valid():
            token = form.cleaned_data["token"]

            if device.verify_token(token):
                device.confirmed = True
                device.save()

                messages.success(
                    request,
                    "La double authentification est activée.",
                )

                return redirect("security")

            messages.error(
                request,
                "Code invalide. Réessaie avec un nouveau code.",
            )

    qr = qrcode.make(device.config_url)

    stream = BytesIO()
    qr.save(stream, format="PNG")

    qr_base64 = base64.b64encode(
        stream.getvalue()
    ).decode("utf-8")

    return render(
        request,
        "dashboard/two_factor_setup.html",
        {
            "form": form,
            "device": device,
            "qr_base64": qr_base64,
        },
    )


@login_required
def two_factor_disable(request):
    device = TOTPDevice.objects.filter(
        user=request.user,
        confirmed=True,
    ).first()

    if device is None:
        return redirect("security")

    form = TwoFactorVerifyForm()

    if request.method == "POST":
        form = TwoFactorVerifyForm(request.POST)

        if form.is_valid():
            token = form.cleaned_data["token"]

            if device.verify_token(token):
                TOTPDevice.objects.filter(user=request.user).delete()

                messages.success(
                    request,
                    "La double authentification est désactivée.",
                )

                return redirect("security")

            messages.error(
                request,
                "Code invalide. La double authentification n’a pas été désactivée.",
            )

    return render(
        request,
        "dashboard/two_factor_disable.html",
        {
            "form": form,
        },
    )

@login_required
def two_factor_verify(request):
    form = TwoFactorVerifyForm()

    if request.method == "POST":
        form = TwoFactorVerifyForm(request.POST)

        if form.is_valid():
            token = form.cleaned_data["token"]

            devices = TOTPDevice.objects.filter(
                user=request.user,
                confirmed=True,
            )

            for device in devices:
                if device.verify_token(token):
                    request.session["two_factor_verified"] = True
                    return redirect("dashboard")

            messages.error(request, "Code invalide.")

    return render(
        request,
        "dashboard/two_factor_verify.html",
        {
            "form": form,
        },
    )
