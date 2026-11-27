"""Idempotent bootstrap executed inside the application's own Django runtime."""
import docker

SCRIPT = '''
import os
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.db import transaction
User = get_user_model()
with transaction.atomic():
    if User._default_manager.filter(is_superuser=True, is_active=True).exists():
        print("Superutilisateur actif déjà présent : conservé.")
    else:
        fields = list(dict.fromkeys([User.USERNAME_FIELD] + list(User.REQUIRED_FIELDS)))
        values = {field: os.environ.get("DJANGO_SUPERUSER_" + field.upper(), "") for field in fields}
        password = os.environ.get("DJANGO_SUPERUSER_PASSWORD", "")
        if not password or not all(values.values()):
            raise RuntimeError("Identifiants DJANGO_SUPERUSER_* manquants.")
        if User._default_manager.filter(**{User.USERNAME_FIELD: values[User.USERNAME_FIELD]}).exists():
            raise RuntimeError("Identifiant déjà utilisé : aucune promotion automatique.")
        validate_password(password, User(**values))
        User._default_manager.create_superuser(password=password, **values)
        print("Superutilisateur créé.")
'''


def ensure_django_superuser(data):
    if data.get("project_type", "auto") == "other":
        return True, "Projet non Django."
    try:
        client = docker.from_env(timeout=120)
        container = client.containers.get(data["container_name"])
        probe = container.exec_run(["sh", "-c", "test -f manage.py"])
        if probe.exit_code != 0:
            if data.get("project_type", "auto") == "auto" and probe.exit_code == 1:
                return True, "Aucun projet Django détecté dans le répertoire de travail."
            return False, "Impossible de détecter Django ; vérifiez Python et manage.py dans le conteneur."
        result = container.exec_run(["python", "manage.py", "shell", "-c", SCRIPT])
        if result.exit_code:
            return False, "Échec du contrôle Django. Vérifiez les migrations, DJANGO_SUPERUSER_<champ>, DJANGO_SUPERUSER_PASSWORD et la politique de mot de passe. Un identifiant existant n’est jamais promu ni modifié."
        # Application output may contain sensitive settings: return only our status.
        return True, "Superutilisateur Django actif vérifié ou créé."
    except Exception:
        return False, "Impossible d’exécuter le contrôle Django dans le conteneur."
