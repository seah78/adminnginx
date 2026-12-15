import re

from django import forms


class SiteProvisionForm(forms.Form):
    github_repo = forms.CharField(
        label="Repo GitHub",
        help_text="Format : owner/repository",
    )

    deployment_mode = forms.ChoiceField(
        label="Préparation du projet",
        choices=[("github", "Créer le .env et construire via GitHub Actions"),
                 ("existing", "Utiliser la configuration et l’image existantes")],
        initial="github",
    )
    github_local_env = forms.BooleanField(
        label="Écrire le .env localement via AdminNginx",
        required=False,
        help_text="Mode GitHub centralisé. Le dépôt doit fournir le workflow adminnginx-central-provision.yml.",
    )
    github_environment = forms.CharField(
        label="Environnement GitHub", required=False,
        help_text="Nom exact dans Settings → Environments (ex. production).",
    )
    github_ref = forms.CharField(label="Branche ou tag GitHub", initial="main", required=False)
    project_type = forms.ChoiceField(
        label="Type de projet", initial="auto",
        choices=[("auto", "Détecter Django automatiquement"), ("django", "Django"), ("other", "Autre")],
    )

    def clean_github_repo(self):
        value = self.cleaned_data["github_repo"].strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", value):
            raise forms.ValidationError("Utilisez owner/repository, sans URL ni chemin.")
        if value.split("/")[1].lower() in {"adminnginx", "nginx_proxy", "certbot"}:
            raise forms.ValidationError("Ce nom de projet est réservé.")
        return value

    def clean_domain(self):
        value = self.cleaned_data["domain"].strip().lower()
        if len(value) > 253 or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", value):
            raise forms.ValidationError("Saisissez un nom de domaine valide, sans protocole ni chemin.")
        return value

    def clean(self):
        data = super().clean()
        if data.get("deployment_mode") == "github" and not data.get("github_environment"):
            self.add_error("github_environment", "Indiquez l’environnement contenant les secrets du projet.")
        return data

    domain = forms.CharField(
        label="Domaine principal",
        help_text="Exemple : example.com",
    )

    include_www = forms.BooleanField(
        label="Inclure www",
        required=False,
        initial=True,
    )

    internal_port = forms.IntegerField(
        label="Port interne du conteneur",
        help_text=(
            "Port réellement écouté par l'application dans le conteneur "
            "(8000 par défaut pour Gunicorn/Django)."
        ),
        initial=8000,
        min_value=1,
        max_value=65535,
    )

    enable_media = forms.BooleanField(
        label="Partager le dossier media avec Nginx",
        help_text=(
            "Monte le volume externe webapps_media dans /app/media "
            "et publie uniquement le sous-dossier portant le nom du dépôt "
            "sous /media/. Configurez MEDIA_ROOT sur /app/media/<nom-du-dépôt>."
        ),
        required=False,
        initial=True,
    )

    certbot_email = forms.EmailField(
        label="Email Certbot",
    )


class DomainDiagnosticForm(forms.Form):
    domain = forms.CharField(
        label="Domaine",
        help_text="Exemple : example.com",
    )


class VhostEditForm(forms.Form):
    content = forms.CharField(
        label="Contenu du fichier",
        widget=forms.Textarea(
            attrs={
                "rows": 24,
                "class": "code-textarea",
            }
        ),
    )

class TwoFactorVerifyForm(forms.Form):
    token = forms.CharField(
        label="Code de vérification",
        max_length=6,
        min_length=6,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "one-time-code",
                "placeholder": "123456",
            }
        ),
    )
