import fcntl
import os
import re
import socket
import subprocess
import time
import docker

from docker.errors import APIError, NotFound
from pathlib import Path


NGINX_CONFIG_DIR = Path(
    os.getenv(
        "ADMINNGINX_NGINX_CONFIG_DIR",
        "/data/nginx-config",
    )
)

HOST_OPT_DIR = Path(
    os.getenv(
        "ADMINNGINX_HOST_OPT_DIR",
        "/host/opt",
    )
)

LETSENCRYPT_DIR = Path(
    os.getenv(
        "ADMINNGINX_LETSENCRYPT_DIR",
        "/data/letsencrypt",
    )
)

NGINX_PROXY_CONTAINER = os.getenv(
    "ADMINNGINX_NGINX_CONTAINER",
    "nginx_proxy",
)

APPLICATION_NETWORK = "internal_network"
APPLICATION_START_TIMEOUT = int(
    os.getenv("ADMINNGINX_APPLICATION_START_TIMEOUT", "30")
)


def safe_compose_failure(output: str, returncode: int) -> str:
    normalized = output.lower()
    if "network" in normalized and ("not found" in normalized or "declared as external" in normalized):
        return "Réseau Docker externe introuvable. Vérifiez internal_network et les réseaux déclarés dans Compose."
    if "volume" in normalized and ("not found" in normalized or "declared as external" in normalized):
        return "Volume Docker externe introuvable. Vérifiez les volumes déclarés dans Compose."
    if any(marker in normalized for marker in ("manifest unknown", "no such image")) or (
        "manifest for" in normalized and "not found" in normalized
    ):
        return "Image ou tag introuvable sur GHCR. Vérifiez le tag publié par le workflow."
    if any(marker in normalized for marker in (
        "pull access denied", "unauthorized", "authentication required",
        "failed to authorize", "credential", "requested access to the resource is denied",
    )) or ("ghcr.io" in normalized and "denied" in normalized):
        return "Accès à l’image GHCR refusé. Vérifiez le login Docker, l’accès en lecture au paquet et DOCKER_CONFIG_PATH."
    if any(marker in normalized for marker in ("no such host", "i/o timeout", "tls handshake", "dial tcp")):
        return "Connexion de Docker au registre ou au réseau impossible. Vérifiez le DNS et la connectivité du serveur."
    if "already in use" in normalized:
        return "Conflit Docker. Vérifiez si le nom du conteneur ou le port est déjà utilisé."
    if "env file" in normalized or ".env" in normalized:
        return "Docker Compose ne peut pas charger le .env. Vérifiez sa présence, son format et ses permissions."
    if "docker daemon" in normalized or "docker.sock" in normalized:
        return "Moteur Docker inaccessible depuis AdminNginx. Vérifiez le service Docker et son socket."
    return f"Échec de docker compose up (code {returncode}). Consultez les journaux Docker sur le serveur."


def application_log_hint(logs: str) -> str:
    normalized = logs.lower()
    if "password authentication failed" in normalized or "access denied for user" in normalized:
        return "Authentification à la base de données refusée. Vérifiez le rôle et le mot de passe applicatifs."
    if "could not translate host name" in normalized or "name or service not known" in normalized:
        return "Nom d’hôte applicatif introuvable. Vérifiez notamment l’hôte de la base et le réseau Docker."
    if "connection refused" in normalized or "connection timed out" in normalized:
        return "Connexion à une dépendance refusée ou expirée. Vérifiez notamment la base de données, son hôte et son port."
    if re.search(r'database .* does not exist', normalized):
        return "Base de données introuvable. Vérifiez son nom et sa création sur le serveur."
    if "permission denied for schema" in normalized or "permission denied for table" in normalized:
        return "Permissions SQL insuffisantes. Vérifiez les droits du rôle applicatif sur la base et le schéma."
    if "migration" in normalized:
        return "Les logs mentionnent les migrations. Vérifiez leur exécution et l’état de la base."
    return "Consultez les logs du conteneur sur le serveur."


def explain_compose_failure(
    output: str,
    data: dict,
    returncode: int,
) -> str:
    if data.get("deployment_mode") == "github":
        return safe_compose_failure(output, returncode)

    normalized = output.lower()
    image_name = data["ghcr_image"]
    container_name = data["container_name"]

    if any(
        marker in normalized
        for marker in (
            "denied",
            "unauthorized",
            "authentication required",
            "requested access to the resource is denied",
        )
    ):
        return (
            f"GHCR refuse l'accès à l'image {image_name}.\n\n"
            "Causes probables :\n"
            "- le workflow GitHub Actions n'a pas encore publié l'image ;\n"
            "- le package GHCR est privé ;\n"
            "- le dossier d'authentification Docker de l'hôte n'est pas "
            "monté dans adminnginx ;\n"
            "- le compte ou le jeton utilisé n'a pas le droit read:packages.\n\n"
            "Si « docker pull » fonctionne sur l'hôte mais échoue ici, "
            "définissez DOCKER_CONFIG_PATH dans /opt/adminnginx/.env avec "
            "le chemin du dossier .docker de l'utilisateur authentifié, puis "
            "recréez adminnginx. Ce dossier est monté en lecture seule dans "
            "/root/.docker.\n\n"
            f"Sortie Docker Compose :\n{output}"
        )

    if any(
        marker in normalized
        for marker in (
            "manifest unknown",
            "not found",
            "no such image",
        )
    ):
        return (
            f"L'image {image_name} ou son tag « latest » est introuvable sur "
            "GHCR. Vérifiez le propriétaire, le nom du dépôt et la réussite "
            "du workflow GitHub Actions.\n\n"
            f"Sortie Docker Compose :\n{output}"
        )

    if "network" in normalized and (
        "not found" in normalized or "declared as external" in normalized
    ):
        return (
            f"Un réseau Docker externe requis est introuvable. Créez "
            f"{APPLICATION_NETWORK} avant de relancer le provisionnement :\n"
            f"docker network create {APPLICATION_NETWORK}\n\n"
            f"Sortie Docker Compose :\n{output}"
        )

    if "volume" in normalized and (
        "not found" in normalized or "declared as external" in normalized
    ):
        return (
            "Un volume Docker externe requis est introuvable. Si les médias "
            "sont activés, créez-le avec :\n"
            "docker volume create webapps_media\n\n"
            f"Sortie Docker Compose :\n{output}"
        )

    if (
        "already in use by container" in normalized
        or "container name" in normalized
        and "already in use" in normalized
    ):
        return (
            f"Le nom de conteneur {container_name} est déjà utilisé par un "
            "autre projet. Supprimez le conflit ou choisissez un autre nom.\n\n"
            f"Sortie Docker Compose :\n{output}"
        )

    return (
        f"Échec de docker compose up (code {returncode}).\n"
        f"{output or 'Aucune sortie Docker.'}\n\n"
        "Vérifiez l'image GHCR, les volumes et réseaux externes, puis les "
        f"éventuels conflits autour du conteneur {container_name}."
    )


def build_server_names(domain: str, include_www: bool) -> str:
    if include_www:
        return f"{domain} www.{domain}"
    return domain


def generate_media_location(data: dict) -> str:
    if not data.get("enable_media", False):
        return ""

    project_name = data.get("project_name", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", project_name):
        raise ValueError("Nom de projet invalide pour le dossier média.")

    return f"""
    location /media/ {{
        alias /srv/webapps-media/{project_name}/;
        autoindex off;
    }}
"""


def generate_docker_compose(data: dict) -> str:
    media_service = ""
    media_volume = ""
    env_file = ""

    if data.get("has_env_file", False):
        env_file = """    env_file:
      - .env
"""

    if data.get("enable_media", False):
        media_service = """    volumes:
      - webapps_media:/app/media
"""
        media_volume = """
volumes:
  webapps_media:
    external: true
"""

    return f"""services:
  {data["project_name"]}:
    image: {data["ghcr_image"]}
    container_name: {data["container_name"]}
    restart: unless-stopped
{env_file}\
{media_service}\
    networks:
      - internal_network
    expose:
      - "{data["internal_port"]}"

networks:
  internal_network:
    external: true
{media_volume}"""


def run_application_compose(
    compose_path: Path,
    data: dict,
    *,
    write_image_override: bool = True,
    service_only: bool = False,
) -> tuple[bool, str]:
    """Run the generated Compose project through the mounted Docker socket."""
    try:
        if not compose_path.is_file():
            return (
                False,
                f"Fichier Compose introuvable : {compose_path}",
            )

        overrides = []
        if data.get("deployment_mode") == "github":
            # Preserve existing volumes, database services and other production settings.
            import json
            override_path = compose_path.parent / ".adminnginx-image.json"
            if override_path.is_symlink():
                return False, "Le fichier de surcharge Compose ne doit pas être un lien symbolique."
            services = subprocess.run(
                ["docker", "compose", "-f", str(compose_path), "config", "--services"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if services.returncode:
                return False, "Validation du fichier Compose impossible. " + safe_compose_failure(services.stderr, services.returncode)
            if data["project_name"] not in services.stdout.splitlines():
                return False, "Le Compose existant doit déclarer un service portant le nom du dépôt."
            if write_image_override:
                override_path.write_text(json.dumps({"services": {data["project_name"]: {
                    "image": data["ghcr_image"], "env_file": [".env"]
                }}}))
            overrides = ["-f", str(override_path)]

        result = subprocess.run(
            [
                "docker",
                "compose",
                "--project-directory",
                str(compose_path.parent),
                "-f",
                str(compose_path),
                *overrides,
                "up",
                "-d",
                "--pull",
                "always",
                *(["--no-deps", data["project_name"]] if service_only else []),
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

        output = "\n".join(
            part.strip()
            for part in (result.stdout, result.stderr)
            if part.strip()
        )

        if result.returncode != 0:
            return (
                False,
                explain_compose_failure(
                    output,
                    data,
                    result.returncode,
                ),
            )

        return True, (output if data.get("deployment_mode") != "github" else "") or (
            f"Projet Compose démarré : {data['container_name']}"
        )

    except FileNotFoundError:
        return (
            False,
            "La commande « docker compose » est absente du conteneur "
            "adminnginx. Reconstruisez l'image avec le Dockerfile actuel.",
        )
    except subprocess.TimeoutExpired as error:
        if data.get("deployment_mode") == "github":
            return False, f"Délai dépassé pendant Docker Compose ({error.timeout} s). Vérifiez Docker, le registre et l’état du conteneur."
        output = "\n".join(
            part.strip()
            for part in (error.stdout, error.stderr)
            if part
        )
        return (
            False,
            "Le démarrage Docker Compose a dépassé 300 secondes.\n"
            f"{output or 'Aucune sortie Docker.'}",
        )
    except Exception as error:
        if data.get("deployment_mode") == "github":
            return False, "Impossible de préparer ou lancer Docker Compose. Vérifiez les droits sur le dossier projet et le socket Docker."
        return (
            False,
            f"Erreur inattendue pendant docker compose up : {error}",
        )


def verify_application_container(data: dict) -> tuple[bool, str]:
    """Check the state and shared network required for Nginx DNS."""
    container_name = data["container_name"]

    safe_logs = data.get("deployment_mode") == "github"

    def log_details(logs):
        if safe_logs:
            return application_log_hint(logs)
        return f"Derniers logs :\n{logs or 'Aucun log disponible.'}"

    try:
        client = docker.from_env()
        container = client.containers.get(container_name)
        container.reload()

        if container.status != "running":
            logs = container.logs(
                stdout=True,
                stderr=True,
                tail=50,
            ).decode("utf-8", errors="ignore")
            return (
                False,
                f"Le conteneur {container_name} n'est pas actif "
                f"(état : {container.status}).\n"
                + log_details(logs),
            )

        networks = container.attrs.get("NetworkSettings", {}).get(
            "Networks",
            {},
        )
        if APPLICATION_NETWORK not in networks:
            return (
                False,
                f"Le conteneur {container_name} n'est pas connecté au réseau "
                f"{APPLICATION_NETWORK}. Nginx ne pourra pas résoudre son nom.",
            )

        deadline = time.monotonic() + APPLICATION_START_TIMEOUT
        last_connection_error = ""

        while time.monotonic() <= deadline:
            container.reload()
            if container.status != "running":
                logs = container.logs(
                    stdout=True,
                    stderr=True,
                    tail=50,
                ).decode("utf-8", errors="ignore")
                return (
                    False,
                    f"Le conteneur {container_name} s'est arrêté pendant son "
                    f"démarrage (état : {container.status}).\n"
                    + log_details(logs),
                )

            try:
                with socket.create_connection(
                    (container_name, data["internal_port"]),
                    timeout=2,
                ):
                    break
            except OSError as error:
                last_connection_error = str(error)
                time.sleep(1)
        else:
            logs = container.logs(
                stdout=True,
                stderr=True,
                tail=50,
            ).decode("utf-8", errors="ignore")
            exposed_ports = sorted(
                (
                    container.attrs.get("Config", {})
                    .get("ExposedPorts", {})
                    .keys()
                )
            )
            exposed_hint = ""
            if exposed_ports:
                exposed_hint = (
                    "\nPorts déclarés par l'image : "
                    f"{', '.join(exposed_ports)}."
                )
            return (
                False,
                f"Le conteneur {container_name} est actif, mais son port "
                f"{data['internal_port']} ne répond pas après "
                f"{APPLICATION_START_TIMEOUT} secondes. Vérifiez le port "
                "interne saisi et la commande de démarrage de l'image.\n"
                + ("" if safe_logs else f"Dernière erreur réseau : {last_connection_error}\n")
                + f"{exposed_hint}\n"
                + log_details(logs),
            )

        network_ip = networks[APPLICATION_NETWORK].get(
            "IPAddress",
            "adresse non disponible",
        )
        return (
            True,
            f"Conteneur {container_name} actif sur {APPLICATION_NETWORK} "
            f"({network_ip}), accessible par Nginx sur le port "
            f"{data['internal_port']}.",
        )

    except NotFound:
        return (
            False,
            f"Le conteneur {container_name} est introuvable après sa création.",
        )
    except APIError as error:
        if safe_logs:
            return False, "Docker refuse la lecture de l’état du conteneur. Vérifiez le moteur et son socket."
        return (
            False,
            f"Impossible de vérifier le conteneur {container_name}.\n"
            f"Détail Docker : {error}",
        )
    except Exception as error:
        if safe_logs:
            return False, "Vérification du conteneur impossible. Vérifiez le moteur Docker et le socket."
        return (
            False,
            f"Erreur inattendue pendant la vérification de {container_name} : "
            f"{error}",
        )


def generate_nginx_vhost(data: dict) -> str:
    server_names = build_server_names(
        data["domain"],
        data["include_www"],
    )
    media_location = generate_media_location(data)

    return f"""server {{
    listen 80;
    listen [::]:80;
    server_name {server_names};

    location /.well-known/acme-challenge/ {{
        root /usr/share/nginx/html;
    }}
{media_location}

    location / {{
        proxy_pass http://{data["container_name"]}:{data["internal_port"]};
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }}
}}
"""


def generate_nginx_https_vhost(data: dict) -> str:
    server_names = build_server_names(
        data["domain"],
        data["include_www"],
    )
    media_location = generate_media_location(data)

    return f"""server {{
    listen 80;
    listen [::]:80;
    server_name {server_names};

    location /.well-known/acme-challenge/ {{
        root /usr/share/nginx/html;
    }}

    location / {{
        return 301 https://$host$request_uri;
    }}
}}

server {{
    listen 443 ssl;
    listen [::]:443 ssl;
    http2 on;
    server_name {server_names};

    ssl_certificate /etc/letsencrypt/live/{data["domain"]}/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/{data["domain"]}/privkey.pem;
{media_location}

    location / {{
        proxy_pass http://{data["container_name"]}:{data["internal_port"]};
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
    }}
}}
"""


def extract_server_names(content: str) -> list[str]:
    matches = re.findall(r"server_name\s+([^;]+);", content)
    domains = []

    for match in matches:
        for domain in match.split():
            if domain not in domains:
                domains.append(domain)

    return domains


def extract_proxy_container(content: str) -> str | None:
    match = re.search(
        r"proxy_pass\s+http://([a-zA-Z0-9_.-]+)(?::\d+)?",
        content,
    )

    if not match:
        return None

    return match.group(1)


def list_vhosts() -> list[dict]:
    vhosts = []

    if not NGINX_CONFIG_DIR.exists():
        return vhosts

    for conf_file in sorted(NGINX_CONFIG_DIR.glob("*.conf")):
        content = conf_file.read_text(
            encoding="utf-8",
            errors="ignore",
        )
        domains = extract_server_names(content)

        vhosts.append(
            {
                "file": conf_file.name,
                "path": str(conf_file),
                "domains": domains,
                "primary_domain": domains[0] if domains else "Non détecté",
                "container_name": extract_proxy_container(content),
                "content": content,
            }
        )

    return vhosts


def get_vhost_detail(filename: str) -> dict | None:
    safe_filename = Path(filename).name

    if not safe_filename.endswith(".conf"):
        return None

    conf_path = NGINX_CONFIG_DIR / safe_filename

    if not conf_path.exists():
        return None

    content = conf_path.read_text(
        encoding="utf-8",
        errors="ignore",
    )
    domains = extract_server_names(content)

    return {
        "file": safe_filename,
        "path": str(conf_path),
        "domains": domains,
        "primary_domain": domains[0] if domains else "Non détecté",
        "container_name": extract_proxy_container(content),
        "content": content,
    }


def add_ipv6_listeners(content: str) -> tuple[str, int]:
    """Pair standard wildcard IPv4 listeners with IPv6 in each server block."""
    tokens = re.finditer(
        r"""#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[{};]|(?:\\.|\$\{[^}]+\}|[^\s{};#"'\\])+""",
        content,
    )
    blocks = []
    directive = []
    edits = []
    for token in tokens:
        value = token.group()
        if value.startswith("#"):
            continue
        if value == "{":
            blocks.append([] if not blocks and directive == ["server"] else None)
        elif value == "}":
            if not blocks:
                return content, 0
            listeners = blocks.pop()
            if listeners is not None:
                ipv6_addresses = {address for address, _, _ in listeners if address.startswith("[")}
                for address, options, end in listeners:
                    port = address.removeprefix("0.0.0.0:").removeprefix("*:")
                    if (port, options) not in (("80", []), ("443", ["ssl"])):
                        continue
                    endpoint = f"[::]:{port}"
                    if endpoint in ipv6_addresses or (port == "80" and "[::]" in ipv6_addresses):
                        continue
                    line_start = content.rfind("\n", 0, end) + 1
                    indent = re.match(r"[ \t]*", content[line_start:]).group()
                    suffix = " ssl" if options else ""
                    edits.append((end, f"\n{indent}listen {endpoint}{suffix};"))
                    ipv6_addresses.add(endpoint)
        elif value == ";":
            if blocks and blocks[-1] is not None and directive[:1] == ["listen"] and len(directive) >= 2:
                blocks[-1].append((directive[1], directive[2:], token.end()))
        else:
            directive.append(value)
            continue
        directive.clear()

    if blocks:
        return content, 0
    for position, insertion in sorted(edits, reverse=True):
        content = content[:position] + insertion + content[position:]
    return content, len(edits)


def update_vhost_file(filename: str, content: str) -> bool:
    safe_filename = Path(filename).name

    if not safe_filename.endswith(".conf"):
        return False

    conf_path = NGINX_CONFIG_DIR / safe_filename

    if not conf_path.exists():
        return False

    conf_path.write_text(content, encoding="utf-8")

    return True


def validate_vhost_update(filename: str, content: str) -> tuple[bool, str]:
    try:
        with (HOST_OPT_DIR / ".adminnginx-provision.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            previous = get_vhost_detail(filename)
            if previous is None or not update_vhost_file(filename, content):
                return False, "Impossible d’enregistrer le fichier du vhost."
            success, output = nginx_test()
            if success:
                return True, output
            try:
                restored = update_vhost_file(filename, previous["content"])
            except OSError:
                restored = False
            status = "Fichier précédent rétabli." if restored else "Impossible de rétablir le fichier précédent."
            return False, f"Configuration refusée par Nginx. {status}\n{output}"
    except BlockingIOError:
        return False, "Une modification Nginx est déjà en cours. Réessayez après sa fin."
    except OSError:
        return False, "Impossible d’accéder au montage /opt ou d’écrire le fichier du vhost."


def list_ssl_certificates() -> list[dict]:
    certs = []

    live_dir = LETSENCRYPT_DIR / "live"

    if not live_dir.exists():
        return certs

    for cert_dir in sorted(live_dir.iterdir()):
        if not cert_dir.is_dir():
            continue

        if cert_dir.name == "README":
            continue

        fullchain = cert_dir / "fullchain.pem"
        privkey = cert_dir / "privkey.pem"

        certs.append(
            {
                "domain": cert_dir.name,
                "fullchain_exists": fullchain.exists(),
                "privkey_exists": privkey.exists(),
            }
        )

    return certs


def get_dashboard_summary() -> dict:
    vhosts = list_vhosts()
    certs = list_ssl_certificates()

    return {
        "vhosts_count": len(vhosts),
        "certificates_count": len(certs),
        "recent_vhosts": vhosts[:5],
        "certificates": certs,
    }


def run_nginx_command(command: list[str]) -> tuple[bool, str]:
    try:
        client = docker.from_env()
        container = client.containers.get(NGINX_PROXY_CONTAINER)

        result = container.exec_run(
            command,
            stdout=True,
            stderr=True,
        )

        output = result.output.decode("utf-8", errors="ignore")

        return result.exit_code == 0, output

    except Exception as error:
        return False, str(error)


def nginx_test() -> tuple[bool, str]:
    return run_nginx_command(["nginx", "-t"])


def nginx_reload() -> tuple[bool, str]:
    return run_nginx_command(["nginx", "-s", "reload"])


def run_certbot_certonly(data: dict) -> tuple[bool, str]:
    try:
        client = docker.from_env()

        command = [
            "certonly",
            "--webroot",
            "-w",
            "/usr/share/nginx/html",
            "-d",
            data["domain"],
            "--email",
            data["certbot_email"],
            "--agree-tos",
            "--no-eff-email",
            "--non-interactive",
        ]

        if data["include_www"]:
            command.extend(["-d", f"www.{data['domain']}"])

        output = client.containers.run(
            "certbot/certbot",
            command=command,
            remove=True,
            volumes={
                "/opt/nginx_proxy/letsencrypt": {
                    "bind": "/etc/letsencrypt",
                    "mode": "rw",
                },
                "/opt/nginx_proxy/html": {
                    "bind": "/usr/share/nginx/html",
                    "mode": "rw",
                },
            },
            detach=False,
        )

        return True, output.decode("utf-8", errors="ignore")

    except Exception as error:
        return False, str(error)
