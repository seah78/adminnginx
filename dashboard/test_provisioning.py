import hashlib
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from deployment.adminnginx_prepare import explain_ssh_failure, render_env, REMOTE
from .django_bootstrap import ensure_django_superuser, SCRIPT
from .forms import SiteProvisionForm
from .github_deploy import prepare_github_project
from .generator import explain_compose_failure, verify_application_container
from .provisioner import _provision_site_live


class EnvironmentTests(SimpleTestCase):
    def test_values_roundtrip_without_interpolation(self):
        values = {"PASSWORD": "a'$#\\b\nnext", "URL": "${PASSWORD}", "EMPTY": ""}
        content = render_env(values, {}, list(values))
        import shutil
        import subprocess
        if not shutil.which("docker"):
            self.skipTest("Docker Compose CLI unavailable")
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            (path / ".env").write_text(content)
            compose = path / "compose.yml"
            compose.write_text("services:\n  app:\n    image: busybox\n    env_file: .env\n")
            result = subprocess.run(["docker", "compose", "-f", str(compose), "config", "--format", "json"], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            actual = json.loads(result.stdout)["services"]["app"]["environment"]
            # `config` re-escapes dollars so its output can be loaded again.
            self.assertEqual({k: v.replace("$$", "$") for k, v in actual.items()}, values)

    def test_deployment_credentials_are_excluded(self):
        for key in ["SERVER_SSH_KEY", "GITHUB_TOKEN", "ADMINNGINX_TOKEN"]:
            with self.assertRaises(ValueError):
                render_env({key: "secret"}, {}, [key])

    def test_missing_variable_fails(self):
        with self.assertRaises(ValueError):
            render_env({}, {}, ["DB_PASSWORD"])

    def test_remote_refresh_is_private_and_replaces_existing(self):
        import subprocess
        with tempfile.TemporaryDirectory() as root:
            script = REMOTE.replace("pathlib.Path('/opt')", f"pathlib.Path({root!r})")
            def run(request, content):
                return subprocess.run([os.sys.executable, "-c", script], input=json.dumps({
                    "project": "example", "request_id": request, "content": content,
                }), text=True, capture_output=True)
            self.assertEqual(run("a" * 32, "PASSWORD='first'\n").returncode, 0)
            env = Path(root) / "example/.env"
            self.assertEqual(env.stat().st_mode & 0o777, 0o600)
            self.assertEqual(run("a" * 32, "PASSWORD='second'\n").returncode, 0)
            self.assertEqual(env.read_text(), "PASSWORD='second'\n")
            self.assertEqual(env.stat().st_mode & 0o777, 0o600)
            receipt = env.parent / (".adminnginx-" + "a" * 32 + ".json")
            self.assertEqual(json.loads(receipt.read_text())["env_sha256"],
                             hashlib.sha256(env.read_bytes()).hexdigest())


class GithubTests(SimpleTestCase):
    @patch.dict(os.environ, {"ADMINNGINX_GITHUB_TOKEN": "private-token"})
    @patch("dashboard.github_deploy.time.sleep")
    @patch("dashboard.github_deploy.uuid.uuid4")
    @patch("dashboard.github_deploy.requests.request")
    def test_waits_for_exact_run_and_local_receipt(self, request, uuid, sleep):
        uuid.return_value.hex = "a" * 32
        run = {"id": 123, "display_title": "adminnginx-" + "a" * 32, "status": "in_progress"}
        def response(body):
            result = MagicMock(ok=True, content=b"json")
            result.json.return_value = body
            return result
        request.side_effect = [response({}), response({}), response({}), response({}), response({"workflow_runs": [run]}),
                               response({**run, "status": "completed", "conclusion": "success"})]
        data = {"github_repo": "owner/project", "github_environment": "production"}
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            (path / ".env").write_text("SECRET='value'")
            (path / (".adminnginx-" + "a" * 32 + ".json")).write_text(json.dumps({
                "env_sha256": hashlib.sha256((path / ".env").read_bytes()).hexdigest(),
            }))
            self.assertTrue(prepare_github_project(data, path)[0])
            self.assertEqual(data["ghcr_image"], "ghcr.io/owner/project:provision-" + "a" * 32)
            self.assertFalse(list(path.glob(".adminnginx-*.json")))

    @patch.dict(os.environ, {"ADMINNGINX_GITHUB_TOKEN": ""})
    def test_missing_token_stops(self):
        self.assertFalse(prepare_github_project({}, Path("/unused"))[0])

    @patch.dict(os.environ, {"ADMINNGINX_GITHUB_TOKEN": "private-token"})
    @patch("dashboard.github_deploy.requests.request")
    def test_environment_404_identifies_api_call_without_response_body(self, request):
        request.side_effect = [
            MagicMock(ok=True, content=b""),
            MagicMock(ok=False, status_code=404, text="hidden-password"),
        ]
        ok, message = prepare_github_project(
            {"github_repo": "owner/project", "github_environment": "production"}, Path("/unused")
        )
        self.assertFalse(ok)
        self.assertIn("Accès à l'environnement GitHub (GitHub HTTP 404)", message)
        self.assertNotIn("hidden-password", message)

    @patch.dict(os.environ, {"ADMINNGINX_GITHUB_TOKEN": "private-token"})
    @patch("dashboard.github_deploy.requests.request")
    def test_failed_workflow_identifies_registry_login(self, request):
        def response(body):
            result = MagicMock(ok=True, content=b"json")
            result.json.return_value = body
            return result
        request.side_effect = [
            response({}), response({}), response({}),
            response({"workflow_run_id": 123}),
            response({"status": "completed", "conclusion": "failure"}),
            response({"jobs": [{"steps": [
                {"name": "Run docker/login-action@v3", "conclusion": "failure"},
            ]}]}),
        ]
        ok, message = prepare_github_project(
            {"github_repo": "owner/project", "github_environment": "production"}, Path("/unused")
        )
        self.assertFalse(ok)
        self.assertIn("Connexion de GitHub Actions à GHCR", message)
        self.assertIn("/actions/runs/123", message)

    def test_compose_failure_classifies_registry_auth_without_raw_output(self):
        message = explain_compose_failure(
            "unauthorized: hidden-password", {"deployment_mode": "github"}, 1
        )
        self.assertIn("Accès à l’image GHCR refusé", message)
        self.assertNotIn("hidden-password", message)

    @patch("dashboard.generator.docker.from_env")
    def test_container_failure_classifies_database_auth_without_raw_output(self, docker):
        container = docker.return_value.containers.get.return_value
        container.status = "exited"
        container.logs.return_value = b"password authentication failed for user hidden-password"
        ok, message = verify_application_container(
            {"deployment_mode": "github", "container_name": "example"}
        )
        self.assertFalse(ok)
        self.assertIn("Authentification à la base de données refusée", message)
        self.assertNotIn("hidden-password", message)

    def test_ssh_failure_separates_host_identity_auth_and_permissions(self):
        for code, output, category in [
            (255, "Host key verification failed. hidden-host", "SERVER_KNOWN_HOSTS"),
            (255, "Permission denied (publickey). hidden-host", "Authentification SSH refusée"),
            (74, "hidden-host", "préparation du .env impossible"),
        ]:
            with self.subTest(category=category):
                message = explain_ssh_failure(code, output)
                self.assertIn(category, message)
                self.assertNotIn("hidden-host", message)


class FormTests(SimpleTestCase):
    def test_invalid_paths_and_domain_injection_rejected(self):
        for repo in ["owner/../x", "owner/nginx_proxy", "owner/../../etc"]:
            form = SiteProvisionForm({"github_repo": repo, "domain": "example.com;"})
            self.assertFalse(form.is_valid())
            self.assertIn("github_repo", form.errors)
            self.assertIn("domain", form.errors)

    def test_github_requires_environment(self):
        form = SiteProvisionForm({"deployment_mode": "github"})
        self.assertFalse(form.is_valid())
        self.assertIn("github_environment", form.errors)


class DjangoBootstrapTests(SimpleTestCase):
    @patch("dashboard.django_bootstrap.docker.from_env")
    def test_auto_skips_non_django(self, docker):
        container = docker.return_value.containers.get.return_value
        container.exec_run.return_value.exit_code = 1
        self.assertTrue(ensure_django_superuser({"container_name": "example"})[0])
        self.assertEqual(container.exec_run.call_count, 1)

    def test_existing_superuser_is_not_changed(self):
        user = MagicMock()
        user._default_manager.filter.return_value.exists.return_value = True
        with patch("django.contrib.auth.get_user_model", return_value=user), patch("django.db.transaction.atomic"):
            exec(SCRIPT, {})
        user._default_manager.create_superuser.assert_not_called()

    def test_missing_superuser_is_created_from_environment(self):
        user = MagicMock(USERNAME_FIELD="email", REQUIRED_FIELDS=[])
        user._default_manager.filter.return_value.exists.return_value = False
        with patch("django.contrib.auth.get_user_model", return_value=user), patch("django.db.transaction.atomic"), patch("django.contrib.auth.password_validation.validate_password"), patch.dict(os.environ, {"DJANGO_SUPERUSER_EMAIL": "admin@example.com", "DJANGO_SUPERUSER_PASSWORD": "test-pass"}):
            exec(SCRIPT, {})
        user._default_manager.create_superuser.assert_called_once_with(email="admin@example.com", password="test-pass")

    @patch("dashboard.provisioner.finish_operation")
    @patch("dashboard.provisioner.run_application_compose")
    @patch("dashboard.provisioner.prepare_github_project", return_value=(False, "build failed"))
    @patch("dashboard.provisioner.start_operation_step")
    @patch("dashboard.provisioner.update_operation_step")
    def test_build_failure_stops_before_compose_and_nginx(self, update, start, github, compose, finish):
        with tempfile.TemporaryDirectory() as root, patch("dashboard.provisioner.HOST_OPT_DIR", Path(root)), patch("dashboard.provisioner.NGINX_CONFIG_DIR", Path(root)):
            _provision_site_live({"project_name": "example", "domain": "example.com", "deployment_mode": "github"}, "test")
            self.assertFalse((Path(root) / "example.com.conf").exists())
        compose.assert_not_called()
        finish.assert_called_once_with("test", False)

class FailureBoundaryTests(SimpleTestCase):
    @patch.dict(os.environ, {"ADMINNGINX_GITHUB_TOKEN": "private-token"})
    @patch("dashboard.github_deploy.time.sleep")
    @patch("dashboard.github_deploy.uuid.uuid4")
    @patch("dashboard.github_deploy.requests.request")
    def test_wrong_server_and_failed_build_never_select_image(self, request, uuid, sleep):
        uuid.return_value.hex = "a" * 32
        for conclusion in ("success", "failure"):
            def response(body):
                result = MagicMock(ok=True, content=b"json")
                result.json.return_value = body
                return result
            run = {"id": 123, "display_title": "adminnginx-" + "a" * 32, "status": "completed", "conclusion": conclusion}
            request.side_effect = [response({}), response({}), response({}), response({}), response({"workflow_runs": [run]}), response({"jobs": []})]
            data = {"github_repo": "owner/project", "github_environment": "production"}
            with tempfile.TemporaryDirectory() as root:
                self.assertFalse(prepare_github_project(data, Path(root))[0])
            self.assertNotIn("ghcr_image", data)

    @patch("dashboard.provisioner.finish_operation")
    @patch("dashboard.provisioner.run_live_step")
    def test_existing_compose_is_preserved(self, step, finish):
        def execute_until_start(operation_id, name, callback):
            if name == "Démarrage Docker Compose":
                return False
            return callback()[0]
        step.side_effect = execute_until_start
        with tempfile.TemporaryDirectory() as root, patch("dashboard.provisioner.HOST_OPT_DIR", Path(root)):
            project = Path(root) / "example"
            project.mkdir()
            compose = project / "docker-compose.prod.yml"
            compose.write_text("custom volumes and database configuration")
            _provision_site_live({"project_name": "example", "domain": "example.com"}, "test")
            self.assertEqual(compose.read_text(), "custom volumes and database configuration")
        finish.assert_called_once_with("test", False)

    def test_existing_non_admin_is_not_promoted(self):
        user = MagicMock(USERNAME_FIELD="email", REQUIRED_FIELDS=[])
        user._default_manager.filter.return_value.exists.side_effect = [False, True]
        with patch("django.contrib.auth.get_user_model", return_value=user), patch("django.db.transaction.atomic"), patch.dict(os.environ, {"DJANGO_SUPERUSER_EMAIL": "admin@example.com", "DJANGO_SUPERUSER_PASSWORD": "test-pass"}):
            with self.assertRaisesRegex(RuntimeError, "Identifiant déjà utilisé"):
                exec(SCRIPT, {})
        user._default_manager.create_superuser.assert_not_called()


class CentralConfigurationTests(SimpleTestCase):
    @patch.dict(os.environ, {"ADMINNGINX_GITHUB_TOKEN": "private-token"})
    @patch("dashboard.github_deploy.install_configuration")
    @patch("dashboard.github_deploy.generate_recipient", return_value="public-certificate")
    @patch("dashboard.github_deploy.requests.request")
    def test_central_provision_reuses_published_commit_image(self, request, recipient, install):
        sha = "b" * 40
        bodies = [{}, {}, {}, {"workflow_run_id": 123},
                  {"status": "completed", "conclusion": "success", "head_sha": sha}]
        request.side_effect = [
            MagicMock(ok=True, content=b"json", **{"json.return_value": body})
            for body in bodies
        ]
        data = {"github_repo": "owner/ASTRA", "github_environment": "production",
                "github_local_env": True}
        self.assertTrue(prepare_github_project(data, Path("/unused"))[0])
        self.assertEqual(data["ghcr_image"], f"ghcr.io/owner/astra:sha-{sha}")
        install.assert_called_once()

    def test_artifact_round_trip_and_failed_decryption_preserves_environment(self):
        import io
        import shutil
        import subprocess
        import sys
        import zipfile
        from .github_configuration import generate_recipient, install_configuration

        if not shutil.which("openssl"):
            self.skipTest("OpenSSL unavailable")
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            project = directory / "project"
            certificate = generate_recipient(directory)
            artifact = directory / "configuration.cms"
            subprocess.run(
                [sys.executable, "deployment/adminnginx_encrypt.py"],
                env={**os.environ, "ADMINNGINX_RECIPIENT": certificate,
                     "ADMINNGINX_ENCRYPTED_PATH": str(artifact),
                     "DEPLOY_SECRETS": '{"TEST_PASSWORD":"secret-value"}',
                     "DEPLOY_VARS": '{"ADMINNGINX_ENV_KEYS":"[\\"TEST_PASSWORD\\"]"}'},
                check=True, capture_output=True,
            )
            request_id = "a" * 32
            api = MagicMock(return_value={
                "artifacts": [{"id": 42, "name": f"adminnginx-env-{request_id}"}],
            })

            def download(encrypted):
                archive = io.BytesIO()
                with zipfile.ZipFile(archive, "w") as bundle:
                    bundle.writestr("configuration.cms", encrypted)
                response = MagicMock(ok=True)
                response.__enter__.return_value = response
                response.iter_content.return_value = [archive.getvalue()]
                return response

            base = "https://api.github.com/repos/owner/project"
            encrypted = artifact.read_bytes()
            with patch("dashboard.github_configuration.requests.get", return_value=download(encrypted)):
                install_configuration(base, {}, 123, request_id, directory, project, api)
            env = project / ".env"
            self.assertEqual(env.read_text(), 'TEST_PASSWORD="secret-value"\n')
            self.assertEqual(env.stat().st_mode & 0o777, 0o600)
            corrupt = encrypted[:-1] + bytes([encrypted[-1] ^ 1])
            with patch("dashboard.github_configuration.requests.get", return_value=download(corrupt)):
                with self.assertRaisesRegex(RuntimeError, "déchiffrer"):
                    install_configuration(base, {}, 123, request_id, directory, project, api)
            self.assertEqual(env.read_text(), 'TEST_PASSWORD="secret-value"\n')


class ImageUpdateTests(SimpleTestCase):
    def test_existing_provision_tag_is_eligible_for_first_image_update(self):
        from .image_update import image_site

        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "ASTRA"
            directory.mkdir()
            (directory / ".env").touch()
            (directory / "docker-compose.prod.yml").touch()
            image = "ghcr.io/seah78/astra:provision-" + "a" * 32
            (directory / ".adminnginx-image.json").write_text(json.dumps({
                "services": {"ASTRA": {"image": image}},
            }))
            vhost = {"container_name": "ASTRA", "content": "proxy_pass http://ASTRA:8000;"}
            with patch("dashboard.generator.HOST_OPT_DIR", Path(root)):
                self.assertEqual(image_site(vhost)["ghcr_image"], image)
                digest = "ghcr.io/seah78/astra@sha256:" + "b" * 64
                (directory / ".adminnginx-image.json").write_text(json.dumps({
                    "services": {"ASTRA": {"image": digest}},
                }))
                self.assertEqual(image_site(vhost)["ghcr_image"], digest)

    @patch.dict(os.environ, {"ADMINNGINX_GITHUB_TOKEN": "private-token"})
    @patch("dashboard.image_update.requests.get")
    def test_selects_latest_successful_push_image(self, get):
        from .image_update import latest_published_image

        get.return_value.json.return_value = {"workflow_runs": [{"head_sha": "b" * 40}]}
        self.assertEqual(latest_published_image("seah78/astra"), (True, "ghcr.io/seah78/astra:sha-" + "b" * 40))
        self.assertEqual(get.call_args.kwargs["params"]["branch"], "main")

    def test_failed_image_restores_compose_override_without_touching_env(self):
        from .image_update import deploy_image_update

        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "ASTRA"
            directory.mkdir()
            env = directory / ".env"
            env.write_text("PASSWORD=unchanged")
            override = directory / ".adminnginx-image.json"
            override.write_text("original")
            data = {"project_name": "ASTRA", "ghcr_image": "old-image"}

            def compose(path, image_data, **kwargs):
                if image_data["ghcr_image"] == "new-image":
                    override.write_text("candidate")
                    return False, "pull refused"
                self.assertEqual(override.read_text(), "original")
                return True, ""

            with patch("dashboard.generator.HOST_OPT_DIR", Path(root)), \
                 patch("dashboard.generator.run_application_compose", side_effect=compose), \
                 patch("dashboard.generator.verify_application_container", return_value=(True, "")), \
                 patch("dashboard.generator.nginx_reload", return_value=(True, "")):
                success, message = deploy_image_update(data, "new-image")
            self.assertFalse(success)
            self.assertIn("Image précédente restaurée", message)
            self.assertEqual(env.read_text(), "PASSWORD=unchanged")


class TrustedHomeTests(SimpleTestCase):
    @patch.dict(os.environ, {"ADMINNGINX_TRUSTED_PROXY_IP": "172.20.0.2",
                             "ADMINNGINX_HOME_NETWORKS": "203.0.113.42/32,2001:db8:1::/64"})
    def test_requires_exact_proxy_and_a_single_allowed_client_address(self):
        from django.test import RequestFactory
        from .middleware import is_trusted_home_request

        for peer, address, trusted in [
            ("172.20.0.2", "203.0.113.42", True),
            ("172.20.0.2", "2001:db8:1::5", True),
            ("172.20.0.2", "203.0.113.43", False),
            ("172.20.0.3", "203.0.113.42", False),
            ("172.20.0.2", "203.0.113.42, 203.0.113.43", False),
        ]:
            with self.subTest(peer=peer, address=address):
                request = RequestFactory().get(
                    "/", REMOTE_ADDR=peer, HTTP_X_ADMINNGINX_CLIENT_IP=address,
                )
                self.assertEqual(is_trusted_home_request(request), trusted)

    @patch.dict(os.environ, {"ADMINNGINX_HOME_USER": "admin"})
    @patch("dashboard.middleware.is_trusted_home_request", return_value=True)
    @patch("dashboard.middleware.get_user_model")
    @patch("dashboard.middleware.TOTPDevice.objects.filter")
    def test_home_identity_is_request_local_and_does_not_apply_to_security(self, devices, model, trusted):
        from django.contrib.auth.models import AnonymousUser
        from django.test import RequestFactory
        from .middleware import TrustedHomeMiddleware

        model.return_value.USERNAME_FIELD = "username"
        user = model.return_value.objects.filter.return_value.first.return_value
        devices.return_value.exists.return_value = True
        middleware = TrustedHomeMiddleware(lambda request: request.user)
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        request.session = {}
        self.assertIs(middleware(request), user)
        self.assertEqual(request.session, {})

        security_request = RequestFactory().get("/security/")
        security_request.user = AnonymousUser()
        self.assertIs(middleware(security_request), security_request.user)
        self.assertFalse(security_request.user.is_authenticated)


class AstraWebhookTests(SimpleTestCase):
    @patch.dict(os.environ, {"ADMINNGINX_ASTRA_WEBHOOK_SECRET": "pilot-secret"})
    @patch("dashboard.github_webhook.threading.Thread")
    @patch("dashboard.github_webhook.create_operation", return_value="pilot-operation")
    @patch("dashboard.github_webhook.image_site", return_value={"github_repo": "seah78/astra"})
    @patch("dashboard.github_webhook.generator.get_vhost_detail", return_value={"file": "astra.seah.ovh.conf"})
    def test_only_signed_successful_publication_queues_update(self, vhost, site, operation, worker):
        import hmac
        from django.test import Client

        payload = {
            "action": "completed", "repository": {"full_name": "seah78/ASTRA"},
            "workflow_run": {
                "path": ".github/workflows/deploy.yml", "head_branch": "main",
                "event": "push", "conclusion": "success", "head_sha": "a" * 40,
            },
        }

        def deliver(conclusion, signed):
            payload["workflow_run"]["conclusion"] = conclusion
            body = json.dumps(payload).encode()
            signature = hmac.digest(b"pilot-secret", body, "sha256").hex()
            return Client(enforce_csrf_checks=True).post(
                "/webhooks/github/astra/", body, content_type="application/json",
                headers={"X-GitHub-Event": "workflow_run",
                         "X-Hub-Signature-256": f"sha256={signature}" if signed else "invalid"},
            )

        self.assertEqual(deliver("success", False).status_code, 403)
        self.assertEqual(deliver("failure", True).json()["status"], "ignored")
        worker.assert_not_called()
        response = deliver("success", True)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["operation_id"], "pilot-operation")
        self.assertEqual(worker.call_args.kwargs["kwargs"], {"expected_repository": "seah78/astra", "expected_sha": "a" * 40})
        worker.return_value.start.assert_called_once()


    @patch.dict(os.environ, {"ADMINNGINX_GITHUB_TOKEN": "private-token"})
    @patch("dashboard.image_update.requests.get")
    def test_exact_webhook_image_requires_current_main_commit(self, get):
        from .image_update import webhook_image

        sha = "a" * 40
        get.return_value.json.return_value = {"object": {"sha": sha}}
        self.assertEqual(webhook_image("seah78/astra", sha), (True, f"ghcr.io/seah78/astra:sha-{sha}"))
        self.assertFalse(webhook_image("seah78/astra", "b" * 40)[0])
