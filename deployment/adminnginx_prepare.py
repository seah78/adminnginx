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
        raise ValueError("ADMINNGINX_ENV_KEYS doit être un tableau JSON non vide.")
    lines = []
    for key in keys:
        if not isinstance(key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ValueError("Nom de variable applicative invalide.")
        if key.startswith(("SERVER_", "GITHUB_", "ADMINNGINX_")):
            raise ValueError("Les identifiants de déploiement ne sont pas des variables applicatives.")
        value = secrets.get(key, variables.get(key))
        if value is None or "\x00" in value:
            raise ValueError(f"Variable absente ou invalide : {key}")
        # Compose double quotes decode escapes; $$ preserves literal dollar signs.
        lines.append(f"{key}={json.dumps(value.replace('$', '$$'), ensure_ascii=False)}\n")
    return "".join(lines)


REMOTE = '''
import hashlib, json, os, pathlib, sys, tempfile
payload = json.loads(sys.stdin.read())
project = pathlib.Path('/opt') / payload['project']
if project.is_symlink():
    raise RuntimeError('Dossier symbolique interdit')
project.mkdir(parents=True, exist_ok=True)
env = project / '.env'
if env.is_symlink():
    raise RuntimeError('Fichier symbolique interdit')
if not env.exists():
    fd, name = tempfile.mkstemp(prefix='.env-', dir=project)
    try:
        with os.fdopen(fd, 'w') as output:
            output.write(payload['content'])
        # Atomic create without overwriting a configuration installed concurrently.
        os.link(name, env)
    finally:
        os.unlink(name)
receipt = project / ('.adminnginx-' + payload['request_id'] + '.json')
with receipt.open('x') as output:
    json.dump({'env_sha256': hashlib.sha256(env.read_bytes()).hexdigest()}, output)
'''


def main():
    secrets = json.loads(os.environ["DEPLOY_SECRETS"])
    variables = json.loads(os.environ["DEPLOY_VARS"])
    project = os.environ["GITHUB_REPOSITORY"].split("/")[1]
    request_id = os.environ["REQUEST_ID"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", project) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise ValueError("Projet ou identifiant de requête invalide.")
    keys = json.loads(variables.get("ADMINNGINX_ENV_KEYS", "[]"))
    content = render_env(secrets, variables, keys)
    host, user = secrets["SERVER_HOST"], secrets["SERVER_USER"]
    port = str(secrets.get("SERVER_PORT", "22"))
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", host) or host.startswith("-") or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", user) or not port.isdigit():
        raise ValueError("Paramètres SSH invalides.")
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
            raise RuntimeError("Préparation SSH impossible : vérifiez droits /opt, clé, hôte connu et Python 3.")
    print("Configuration préparée ; aucun secret affiché.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Do not expose exceptions containing payloads or third-party output.
        raise SystemExit("Préparation impossible. Vérifiez ADMINNGINX_ENV_KEYS, les secrets SSH et applicatifs, les droits /opt et Python 3 sur le serveur.")
