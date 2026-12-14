"""Run only in GitHub Actions. Transfer application settings over verified SSH."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile


def render_env(secrets, variables, keys):
    if not isinstance(keys, list) or not keys:
        raise PreparationError("ADMINNGINX_ENV_KEYS doit être un tableau JSON non vide.")
    lines = []
    for key in keys:
        if not isinstance(key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise PreparationError("Nom de variable applicative invalide.")
        if key.startswith(("SERVER_", "GITHUB_", "ADMINNGINX_")):
            raise PreparationError("Les identifiants de déploiement ne sont pas des variables applicatives.")
        value = secrets.get(key, variables.get(key))
        if value is None or "\x00" in value:
            raise PreparationError(f"Variable absente ou invalide : {key}")
        # Compose double quotes decode escapes; $$ preserves literal dollar signs.
        lines.append(f"{key}={json.dumps(value.replace('$', '$$'), ensure_ascii=False)}\n")
    return "".join(lines)


REMOTE = '''
import hashlib, json, os, pathlib, sys, tempfile
payload = json.loads(sys.stdin.read())
project = pathlib.Path('/opt') / payload['project']
try:
    if project.is_symlink():
        raise OSError()
    project.mkdir(parents=True, exist_ok=True)
except OSError:
    sys.exit(73)
def write_atomic(path, content):
    if path.is_symlink():
        raise OSError()
    with tempfile.NamedTemporaryFile(dir=project, prefix='.adminnginx-tmp-', delete=False) as output:
        temporary = pathlib.Path(output.name)
        try:
            output.write(content)
            output.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

env = project / '.env'
content = payload['content'].encode('utf-8')
try:
    write_atomic(env, content)
except OSError:
    sys.exit(74)
try:
    receipt = project / ('.adminnginx-' + payload['request_id'] + '.json')
    digest = hashlib.sha256(content).hexdigest()
    write_atomic(receipt, json.dumps({'env_sha256': digest}).encode('utf-8'))
except OSError:
    sys.exit(75)
'''


class PreparationError(ValueError):
    """Diagnostic intended for the workflow log, without secret values."""


def explain_ssh_failure(returncode, stderr):
    if returncode == 73:
        return "SSH connecté, mais création du dossier projet impossible. Vérifiez les droits sur /opt."
    if returncode == 74:
        return "SSH connecté, mais préparation du .env impossible. Vérifiez les droits du compte SSH sur le dossier projet et le .env existant."
    if returncode == 75:
        return "SSH connecté, mais vérification du .env ou écriture du reçu impossible. Vérifiez les droits sur le dossier projet."
    if returncode == 127:
        return "SSH connecté, mais Python 3 est introuvable sur le serveur."
    message = stderr.lower()
    if any(marker in message for marker in ("host key verification failed", "host identification has changed", "host key is known")):
        return "Identité du serveur SSH refusée. Vérifiez SERVER_KNOWN_HOSTS, notamment [hôte]:port pour un port différent de 22."
    if any(marker in message for marker in ("invalid format", "error in libcrypto", "incorrect passphrase")):
        return "Clé privée SSH inutilisable. Vérifiez le contenu complet de SERVER_SSH_KEY et l’absence de phrase secrète."
    if "permission denied" in message:
        return "Authentification SSH refusée. Vérifiez SERVER_USER, SERVER_SSH_KEY et authorized_keys du compte cible."
    if "could not resolve hostname" in message:
        return "Résolution DNS SSH impossible. Vérifiez SERVER_HOST."
    if any(marker in message for marker in ("connection refused", "timed out", "no route to host", "network is unreachable")):
        return "Serveur SSH injoignable depuis GitHub Actions. Vérifiez SERVER_HOST, SERVER_PORT et le pare-feu."
    return f"Échec SSH ou exécution distante interrompue (code {returncode}). Vérifiez les journaux SSH du serveur."


def main():
    secrets = json.loads(os.environ["DEPLOY_SECRETS"])
    variables = json.loads(os.environ["DEPLOY_VARS"])
    project = os.environ["GITHUB_REPOSITORY"].split("/")[1]
    request_id = os.environ["REQUEST_ID"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", project) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise PreparationError("Projet ou identifiant de requête invalide.")
    try:
        keys = json.loads(variables.get("ADMINNGINX_ENV_KEYS", "[]"))
    except json.JSONDecodeError:
        raise PreparationError("ADMINNGINX_ENV_KEYS doit contenir un tableau JSON valide.") from None
    content = render_env(secrets, variables, keys)
    for name in ("SERVER_HOST", "SERVER_USER", "SERVER_SSH_KEY", "SERVER_KNOWN_HOSTS"):
        if not secrets.get(name):
            raise PreparationError(f"Secret GitHub absent ou vide : {name}.")
    host, user = secrets["SERVER_HOST"], secrets["SERVER_USER"]
    port = str(secrets.get("SERVER_PORT", "22"))
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", host) or host.startswith("-") or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", user) or not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise PreparationError("Paramètres SSH invalides.")
    with tempfile.TemporaryDirectory() as directory:
        key = Path(directory) / "key"
        key.write_text(secrets["SERVER_SSH_KEY"] + "\n")
        key.chmod(0o600)
        known_hosts = Path(directory) / "known_hosts"
        known_hosts.write_text(secrets["SERVER_KNOWN_HOSTS"] + "\n")
        result = subprocess.run([
            "ssh", "-i", str(key), "-p", port, "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=30", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={known_hosts}", f"{user}@{host}",
            "python3 -c " + shlex.quote(REMOTE),
        ], input=json.dumps({"project": project, "request_id": request_id, "content": content}),
            text=True, capture_output=True, timeout=120)
        if result.returncode:
            raise PreparationError(explain_ssh_failure(result.returncode, result.stderr))
    print("Configuration préparée ; aucun secret affiché.")


if __name__ == "__main__":
    try:
        main()
    except PreparationError as error:
        raise SystemExit(str(error)) from None
    except subprocess.TimeoutExpired:
        raise SystemExit("Délai dépassé pendant la préparation SSH du .env.") from None
    except Exception:
        # Do not expose exceptions containing payloads or third-party output.
        raise SystemExit("Préparation impossible. Vérifiez ADMINNGINX_ENV_KEYS, les secrets SSH et applicatifs, les droits /opt et Python 3 sur le serveur.")
