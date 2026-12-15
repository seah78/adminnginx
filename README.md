# adminnginx

[![forthebadge](https://forthebadge.com/images/badges/docker-container.svg)](https://forthebadge.com)

Interface graphique Django pour administrer un reverse proxy **Nginx + Docker + Let's Encrypt**.

---

## Objectif

adminnginx permet de :

- Visualiser les vhosts Nginx
- Gérer les certificats SSL
- Ajouter / modifier / supprimer des sites Docker
- Partager les médias Django avec Nginx
- Automatiser la configuration HTTP → HTTPS
- Générer automatiquement les certificats Let's Encrypt
- Lancer des diagnostics réseau (DNS / HTTP / HTTPS / SSL)
- Suivre les opérations en temps réel

---

## Prérequis

### Serveur

- Linux (Debian recommandé)
- Accès SSH
- Docker + Docker Compose installés

---

## Reverse proxy Nginx (OBLIGATOIRE)

`adminnginx` dépend d’un reverse proxy Nginx externe.

👉 Ce proxy doit être installé **avant** et est disponible ici :  
➡️ https://github.com/seah78/nginx_proxy

---

### 📦 Installation du proxy

Le chemin `/opt/nginx_proxy` est obligatoire avec la configuration fournie :
`adminnginx` utilise explicitement ce chemin pour les bind mounts Docker et
les opérations Certbot.

```bash
cd /opt
git clone https://github.com/seah78/nginx_proxy.git
cd /opt/nginx_proxy
docker compose up -d
```

---

### 📁 Structure attendue

Le projet doit être installé dans :

```text
/opt/nginx_proxy/
├── docker-compose.yml
├── nginx-config/
├── letsencrypt/
└── html/
```

Les vhosts placés dans `nginx-config` doivent obligatoirement se terminer par
`.conf`, par exemple :

```text
/opt/nginx_proxy/nginx-config/admin.example.com.conf
```

---

### Contrôle des vhosts au démarrage

À chaque démarrage du conteneur AdminNginx, la commande `check_vhosts` examine
les fichiers `.conf` et complète les écoutes IPv6 manquantes pour les ports
HTTP et HTTPS standard. Elle valide la configuration globale avec `nginx -t`
et recharge Nginx uniquement si des fichiers ont changé. En cas d'échec,
elle rétablit les fichiers modifiés et écrit le diagnostic dans les logs
d'AdminNginx. Les liens symboliques sont ignorés et les directives d'écoute
personnalisées restent à examiner dans l'éditeur de vhost.

Pour relancer ce contrôle sur un serveur déjà démarré :

```bash
docker exec adminnginx python manage.py check_vhosts
```

### Rôle du proxy

Ce proxy est utilisé par `adminnginx` pour :

- héberger les fichiers vhost (`nginx-config`)
- gérer les certificats SSL (`letsencrypt`)
- répondre aux challenges Let's Encrypt (`html`)
- router les requêtes vers les conteneurs Docker

---

### Important

- Les volumes doivent être accessibles par `adminnginx`
- Le réseau Docker (`internal_network`) doit être partagé
- Le conteneur doit s’appeler **nginx_proxy**
- Le volume Docker externe `webapps_media` doit exister
- Les commandes Certbot manuelles doivent utiliser les chemins absolus
  `/opt/nginx_proxy/letsencrypt` et `/opt/nginx_proxy/html`

Le proxy doit monter ce volume en lecture seule :

```yaml
services:
  nginx:
    volumes:
      - webapps_media:/srv/webapps-media:ro

volumes:
  webapps_media:
    external: true
```

---

## Installation de adminnginx

### 1. Cloner le projet

```bash
cd /opt
git clone https://github.com/seah78/adminnginx.git
cd adminnginx
```

---

### 2. Créer le fichier .env

Générer une clé secrète Django aléatoire :

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(64))"
```

Copier la valeur obtenue dans `DJANGO_SECRET_KEY`, puis créer le fichier
`.env` :

```env
DJANGO_SECRET_KEY=coller-ici-la-cle-generee
DJANGO_DEBUG=False
DJANGO_ALLOWED_HOSTS=adminnginx.mondomaine.com
CSRF_TRUSTED_ORIGINS=https://adminnginx.mondomaine.com

ADMINNGINX_NGINX_CONTAINER=nginx_proxy
ADMINNGINX_NGINX_CONFIG_DIR=/nginx-config
ADMINNGINX_HOST_OPT_DIR=/host/opt
ADMINNGINX_LETSENCRYPT_DIR=/letsencrypt
ADMINNGINX_OPERATIONS_DIR=/app/data/operations
ADMINNGINX_APPLICATION_START_TIMEOUT=30
ADMINNGINX_DEPLOYMENT_NAME=production-serveur-1
DOCKER_CONFIG_PATH=/home/debian/.docker
```

`DOCKER_CONFIG_PATH` doit désigner, sur l'hôte, le dossier `.docker` de
l'utilisateur avec lequel `docker login ghcr.io` a été exécuté. Exemples :

```env
# docker login exécuté avec l'utilisateur debian
DOCKER_CONFIG_PATH=/home/debian/.docker

# docker login exécuté avec sudo/root
DOCKER_CONFIG_PATH=/root/.docker
```

Ce dossier est monté en lecture seule dans `/root/.docker` dans le conteneur
`adminnginx`. Le partage du socket Docker seul ne transmet pas les
identifiants de registre du client exécuté sur l'hôte.

---

### 3. Lancer

```bash
docker compose -f docker-compose.prod.yml up -d
```

---

### 4. Collect static

```bash
docker exec adminnginx python manage.py collectstatic --noinput
```

---

### 5. Créer un superuser

```bash
docker exec -it adminnginx python manage.py createsuperuser
```

---

## Provisionnement d'un projet

Lors de l'ajout d'un domaine, `adminnginx` effectue désormais les contrôles
suivants avant de créer le vhost Nginx :

1. préparation de `/opt/<projet>` et du `.env` via GitHub Actions, puis build
   de l’image (mode GitHub), ou réutilisation des fichiers existants ;
2. génération du `docker-compose.prod.yml` s’il est absent, puis exécution
   de `docker compose up -d --pull always` ;
3. téléchargement de l'image GHCR et démarrage du conteneur applicatif ;
4. connexion au réseau externe `internal_network` ;
5. vérification que le conteneur reste actif ;
6. vérification que le port interne saisi répond depuis `adminnginx` ;
7. contrôle/création du superutilisateur si Django est détecté ;
8. création et validation du vhost Nginx ;
9. création du certificat puis activation HTTPS.

La configuration initiale du workflow, du jeton et des secrets est détaillée
plus bas dans **Ajout automatique depuis les secrets GitHub**.

En mode existant, l’écran de progression affiche les diagnostics et les
50 dernières lignes des logs applicatifs. En mode GitHub, ces sorties sont
masquées pour ne pas enregistrer de secrets applicatifs dans l’historique.

Les erreurs Docker Compose courantes sont traduites en messages dédiés :

- accès GHCR refusé (`denied` ou `unauthorized`) : image non encore publiée,
  package privé ou authentification `read:packages` absente ;
- image ou tag `latest` introuvable ;
- réseau externe `internal_network` absent ;
- volume externe `webapps_media` absent ;
- nom de conteneur déjà utilisé.

Une erreur de téléchargement ou de démarrage interrompt le provisionnement
avant la création du vhost. Elle ne doit donc pas rendre la configuration
globale de Nginx invalide.

Le délai d'attente du port applicatif est de 30 secondes par défaut. Il peut
être modifié dans `.env` :

```env
ADMINNGINX_APPLICATION_START_TIMEOUT=60
```

Le port interne proposé par défaut est `8000`, valeur habituellement utilisée
par Gunicorn pour les projets Django. Il doit correspondre au port réellement
écouté dans le conteneur, et non au port public 80 ou 443 de Nginx.

Pour une image GHCR privée, le moteur Docker utilisé par `adminnginx` doit
disposer des autorisations nécessaires pour télécharger l'image.

---

## Version déployée

Chaque build GitHub Actions publie trois tags pour la même image :

```text
latest
build-<numero-du-run>
sha-<commit-git-complet>
```

Le déploiement utilise le tag immuable `sha-<commit>` plutôt que `latest`.
Le checkout de `/opt/adminnginx` est également placé sur ce commit avant
l'exécution du Compose. Après le redémarrage, GitHub Actions compare le label OCI
`org.opencontainers.image.revision` du conteneur avec le commit attendu. Le
job échoue si les deux valeurs diffèrent.

La version est visible en bas de l'identité visuelle dans l'interface et via
un endpoint public non mis en cache :

```bash
curl https://adminnginx.mondomaine.com/version/
```

Exemple :

```json
{
  "version": "build-42",
  "git_sha": "abcdef1234567890",
  "short_sha": "abcdef123456",
  "build_date": "2026-07-27T12:00:00Z",
  "build_run": "123456789",
  "deployment": "production-serveur-1"
}
```

La variable suivante doit être différente sur chaque serveur :

```env
# Premier serveur
ADMINNGINX_DEPLOYMENT_NAME=production-serveur-1

# Second serveur
ADMINNGINX_DEPLOYMENT_NAME=production-serveur-2
```

Vérification directe sur un serveur :

```bash
docker inspect adminnginx \
  --format 'Version={{ index .Config.Labels "org.opencontainers.image.version" }} SHA={{ index .Config.Labels "org.opencontainers.image.revision" }} Image={{ .Config.Image }}'
```

Le workflow ne contient aucun nom de serveur ou d'environnement. Il construit
dynamiquement sa matrice depuis une variable de configuration GitHub nommée :

```text
ADMINNGINX_DEPLOY_ENVIRONMENTS
```

Créer cette variable dans **Settings → Secrets and variables → Actions →
Variables**. Sa valeur est un tableau JSON contenant les environnements à
déployer, par exemple :

```json
["production-ovh", "production-datacenter", "preproduction"]
```

Les noms et leur nombre ne figurent donc pas dans `deploy.yml`. Pour ajouter
ou retirer un serveur, modifier uniquement cette variable dans les paramètres
GitHub, sans commit.

Créer ensuite chaque environnement correspondant dans **Settings →
Environments**. Dans chacun, ajouter les mêmes noms de secrets avec les valeurs
propres au serveur :

```text
SERVER_HOST
SERVER_USER
SERVER_PORT
SERVER_SSH_KEY
```

Exemple de correspondance :

| Environnement | `SERVER_HOST` |
|---|---|
| premier nom du tableau JSON | adresse du premier serveur |
| second nom du tableau JSON | adresse du second serveur |

Les secrets définis directement au niveau du dépôt avec ces mêmes noms
doivent être déplacés dans les deux environnements. Sinon, les deux jobs
risquent d'utiliser la même cible.

Le build de l'image n'est exécuté qu'une fois. Les déploiements sont ensuite
lancés avec une matrice et `fail-fast: false` : l'échec d'un serveur n'annule
pas le déploiement des autres. Chaque job :

1. utilise les secrets de son environnement ;
2. déploie exactement le même tag `sha-<commit>` ;
3. injecte automatiquement `ADMINNGINX_DEPLOYMENT_NAME` avec le nom de
   l'environnement ;
4. vérifie que le SHA réellement exécuté correspond au SHA attendu.

GitHub conserve ainsi un historique de déploiement séparé pour chaque serveur.

La variable `ADMINNGINX_DEPLOY_ENVIRONMENTS` ne doit contenir que des noms
logiques, jamais d'adresse IP, d'utilisateur, de port sensible ou de clé. Les
informations de connexion restent exclusivement dans les secrets chiffrés des
environnements. Les variables GitHub ne sont pas masquées dans les logs.

---

## Sécurité

### Double authentification (2FA)

Admin Nginx permet d’activer une double authentification (TOTP) pour sécuriser l’accès au panel.

Après la première connexion :

1. Accéder à la page **Sécurité**
2. Cliquer sur **Activer la double authentification**
3. Scanner le QR code avec une application compatible :
   - Google Authenticator
   - Microsoft Authenticator
   - Authy
4. Valider avec le code à 6 chiffres

Une fois activée :

- Un code sera demandé à chaque connexion
- L’accès au dashboard est bloqué tant que la vérification n’est pas validée

---

### Désactivation

La désactivation nécessite la saisie d’un code valide.

---

### Procédure de secours

En cas de perte de l’application 2FA, il est possible de désactiver la protection depuis le serveur :

```bash
docker exec -it adminnginx python manage.py shell
```

Puis :

```bash
from django_otp.plugins.otp_totp.models import TOTPDevice
TOTPDevice.objects.all().delete()
```

## Notes

- nginx_proxy est obligatoire
- Vérifier les volumes
- Vérifier les permissions /opt

## Médias Django

Lors de la création d’un site, l’option **Partager le dossier media avec
Nginx** est activée par défaut. Elle :

- monte le volume externe `webapps_media` dans `/app/media` dans le conteneur
  applicatif ;
- ajoute un bloc Nginx `location /media/` servi depuis
  `/srv/webapps-media/<nom-du-dépôt>/`.

Le projet Django déployé doit utiliser les réglages suivants :

```python
MEDIA_URL = "/media/"
MEDIA_ROOT = "/app/media/<nom-du-dépôt>"
```

Par exemple, le dépôt `seah78/cvportfolio` génère l’alias
`/srv/webapps-media/cvportfolio/` ; configurer son `DJANGO_MEDIA_ROOT` sur
`/app/media/cvportfolio`. Le sous-dossier doit être accessible en écriture à
l’utilisateur du conteneur applicatif. Le montage du volume reste inchangé.

Cette convention s’applique aux vhosts nouvellement générés. Les fichiers
existants ne sont pas modifiés automatiquement : corriger leur alias dans
l’éditeur de vhost puis valider/recharger Nginx. Avant de régénérer un ancien
site qui utilisait la racine du volume, déplacer ses médias dans son propre
sous-dossier et adapter son MEDIA_ROOT. Aucun déplacement n’est automatique.

Créer le volume avant le premier déploiement s’il n’existe pas :

```bash
docker volume create webapps_media
```

Si un dossier bind-mounté comme `html`, `letsencrypt` ou `nginx-config` est
supprimé puis recréé pendant que les conteneurs fonctionnent, il faut recréer
les conteneurs pour reconstruire les montages :

```bash
cd /opt/nginx_proxy
docker compose down
docker compose up -d
```

---

# Auteur

[![forthebadge](https://forthebadge.com/images/badges/built-by-developers.svg)](https://forthebadge.com)

**Sébastien HERLANT**

## Ajout automatique depuis les secrets GitHub

Le formulaire propose maintenant **Créer le .env et construire via GitHub Actions**,
avec le nom exact de l'environnement GitHub et la branche/tag (par défaut `main`).
GitHub ne restitue jamais les valeurs des secrets par API : le workflow du dépôt
les utilise directement pour préparer le serveur par SSH, puis construire l'image.

### Installation à faire une fois par dépôt

Les fichiers prêts à copier sont :

- `deployment/adminnginx-provision.yml` → `.github/workflows/adminnginx-provision.yml` ;
- `deployment/adminnginx_prepare.py` → `.github/scripts/adminnginx_prepare.py`.

Ils doivent être commités et poussés, notamment sur la branche par défaut pour
activer `workflow_dispatch`, ainsi que sur la référence choisie. Des copies sont
préparées dans les checkouts locaux de `cvportfolio` et `star-seah-tizen`.
Les workflows existants déclenchés au push ne sont pas modifiés.

Dans `/opt/adminnginx/.env`, ajouter `ADMINNGINX_GITHUB_TOKEN` : un jeton GitHub
fine-grained limité aux dépôts à provisionner, avec **Actions: read/write**.
Ce droit couvre la vérification de l'environnement et le déclenchement du workflow.
Recréer le conteneur AdminNginx pour charger cette configuration. Le workflow
utilise son propre `GITHUB_TOKEN` pour publier l'image. Le serveur doit disposer
séparément d'un accès en lecture aux images privées sur GHCR.
`ADMINNGINX_BUILD_TIMEOUT=1800` fixe le délai maximal d'attente, validations GitHub
comprises. Un timeout n'annule pas le workflow : vérifier sa fin avant de relancer.

Dans chaque environnement GitHub, configurer :

- secrets `SERVER_HOST`, `SERVER_USER`, `SERVER_PORT`, `SERVER_SSH_KEY` ;
- secret `SERVER_KNOWN_HOSTS` : ligne known_hosts du serveur, vérifiée par un canal
  de confiance (pour un port non standard, utiliser `[hôte]:port`) ;
- secrets applicatifs avec leurs noms réels (`DJANGO_SECRET_KEY`, `DB_PASSWORD`, etc.) ;
- variable `ADMINNGINX_ENV_KEYS` : tableau JSON des seules variables à exporter.

Utiliser le même jeu de cinq secrets SSH pour chaque projet provisionné, avec
les valeurs propres au serveur cible. Les déploiements sur push de
`cvportfolio` et `star-seah-tizen` utilisent leurs secrets de dépôt, dont
`SERVER_APP_DIR`. Conserver ces secrets tant que ces workflows sont utilisés.
Le workflow de provisionnement déduit le chemin `/opt/<nom-du-dépôt>` et
n'utilise pas `SERVER_APP_DIR`. Pour ASTRA, saisir `seah78/ASTRA` dans AdminNginx
afin que le chemin corresponde à `/opt/ASTRA`.

Par exemple pour cvportfolio (compléter avec les paramètres SMTP/médias souhaités) :

```json
["DJANGO_SECRET_KEY", "DJANGO_DEBUG", "DJANGO_ALLOWED_HOSTS", "DJANGO_CSRF_TRUSTED_ORIGINS", "DJANGO_TRUST_PROXY", "DJANGO_MEDIA_ROOT", "DB_NAME", "DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT", "DJANGO_SUPERUSER_USERNAME", "DJANGO_SUPERUSER_EMAIL", "DJANGO_SUPERUSER_PASSWORD"]
```

Pour star-seah-tizen, utiliser notamment `DATABASE_URL` à la place des champs
`DB_*` (voir son `.env.example`). Adapter `DJANGO_SUPERUSER_<CHAMP>` au modèle
utilisateur du projet. Les valeurs non sensibles peuvent être des variables GitHub ;
les secrets de même nom prennent priorité. Toute clé listée doit avoir une valeur
configurée. Aucune valeur d'exemple n'est injectée automatiquement en production.
Les clés `SERVER_*`, `GITHUB_*`, `ADMINNGINX_*` sont interdites dans cette liste.

Le compte SSH doit pouvoir créer `/opt/<nom-du-dépôt>` et y écrire. Python 3 doit
être installé sur le serveur. Le montage `/opt:/host/opt` d'AdminNginx doit viser
ce même serveur. L'accès GHCR, PostgreSQL, le réseau `internal_network` et le volume
média restent des prérequis. `localhost` dans un conteneur désigne ce conteneur,
pas PostgreSQL sur l'hôte.

### Provisionnement centralisé sans SSH

Dans le formulaire, cocher **Écrire le .env localement via AdminNginx** pour
les dépôts qui fournissent le workflow `adminnginx-central-provision.yml`.
Copier ce workflow et `adminnginx_encrypt.py` depuis `deployment/` vers
`.github/workflows/` et `.github/scripts/` respectivement. Le script
`adminnginx_prepare.py` doit aussi être présent dans `.github/scripts/`
pour le rendu des valeurs. Le workflow doit être sur la branche par défaut et
sur la référence choisie.

Le workflow utilise `ADMINNGINX_ENV_KEYS` et les secrets applicatifs de
l’environnement sélectionné. Il vérifie l’image `sha-<commit>` déjà publiée sur GHCR par le
workflow de build du dépôt et transmet uniquement une
archive chiffrée pour la clé temporaire de cette demande. AdminNginx récupère
l’archive du run, déchiffre son contenu et remplace localement
`/opt/<nom-du-dépôt>/.env` avec les permissions `0600`. Aucun secret SSH n’est
requis pour ce mode. Le jeton GitHub existant couvre le téléchargement de
l’archive avec la permission Actions. L’authentification Docker pour GHCR
reste nécessaire pour les images privées.

### Déroulement et préservation des sites

1. Le workflow crée `/opt/<dépôt>` si nécessaire. Il remplace `.env` atomiquement à
   chaque provisionnement GitHub, avec les permissions `0600`.
   Les valeurs sont échappées pour Docker Compose, sans être affichées ni archivées.
2. GitHub construit et publie une image `provision-<identifiant-unique>`.
3. AdminNginx attend exactement ce run et vérifie le reçu présent sur son montage
   local et l'empreinte du `.env` avant tout démarrage. Une mauvaise cible SSH bloque l'ajout.
4. Le Compose existant est conservé ; sinon il est généré. Une surcharge
   `.adminnginx-image.json` sélectionne l'image du build et le `.env`. Le service
   applicatif doit porter le nom du dépôt. Les Compose personnalisés à chemins
   bind relatifs nécessitent des chemins hôte adaptés au montage `/host/opt`.
5. L'application démarre, ses migrations habituelles s'exécutent via son entrypoint,
   puis le conteneur, le réseau et le port sont vérifiés.
6. En mode automatique, `manage.py` dans le répertoire de travail indique Django.
   Pour une structure différente, adapter l'image ; choisir **Django** pour exiger
   ce contrôle ou **Autre** pour le désactiver.
7. Un superutilisateur actif existant est conservé. Sinon Django crée un compte à
   partir de `DJANGO_SUPERUSER_PASSWORD`, `DJANGO_SUPERUSER_<USERNAME_FIELD>` et des
   `REQUIRED_FIELDS`, après validation du mot de passe. Un compte ordinaire ou
   inactif du même identifiant n'est jamais modifié/promu : l'étape échoue.
8. Nginx et le certificat ne sont configurés qu'après ces vérifications.

Les ajouts simultanés via AdminNginx sont bloqués par un verrou. Éviter un déploiement
push concurrent sur le même projet. Les erreurs applicatives sont résumées sans
copier leurs logs potentiellement sensibles dans l'historique AdminNginx.
En cas d'échec après démarrage, le conteneur et les fichiers sont conservés pour
correction ; ce mécanisme ne réalise pas de rollback du site en production.

Le Compose principal garde le tag `latest` pour rester compatible avec les workflows
push existants. Pour redémarrer exactement l'image issue de l'ajout manuel :

```bash
docker compose -f docker-compose.prod.yml -f .adminnginx-image.json up -d
```

Pour appliquer une modification de configuration GitHub, relancer le
provisionnement depuis AdminNginx. Le `.env` est reconstruit intégralement à
partir de `ADMINNGINX_ENV_KEYS` : inclure toutes les clés requises par le site.
Une modification des secrets GitHub seule ne déclenche pas de déploiement.

## Mettre à jour l’image depuis une fiche de site

Le bouton **Mettre à jour l’image** apparaît pour les sites déjà provisionnés
avec une image GHCR `sha-<commit>` ou `provision-<identifiant>`, un fichier Compose et sa surcharge
AdminNginx. Il sélectionne le dernier push réussi sur `main` du workflow
`deploy.yml`, puis récupère et démarre son image. Ce workflow doit publier le
tag `sha-<commit>` sur GHCR. Le bouton ne déclenche aucun workflow et ne
régénère ni le `.env` ni le vhost. En cas d’échec, AdminNginx tente de
redémarrer l’image précédente.

## Accès de confiance depuis le domicile

Ce mode est désactivé par défaut. Dans le bloc HTTPS du vhost **AdminNginx**,
ajouter dans la location qui transmet à Django :

```nginx
proxy_set_header X-AdminNginx-Client-IP $remote_addr;
```

Nginx doit écraser cet en-tête et utiliser l’adresse du client telle qu’il la
voit. N’exposez pas directement le port Django sur Internet. Dans
`/opt/adminnginx/.env`, ajouter :

```dotenv
ADMINNGINX_HOME_USER=nom_du_superutilisateur
ADMINNGINX_HOME_NETWORKS=203.0.113.42/32
ADMINNGINX_TRUSTED_PROXY_IP=172.20.0.2
```

Remplacer les adresses d’exemple. Utiliser l’IP publique du domicile, avec
`/32` pour une IPv4 ou `/128` pour une IPv6. Plusieurs adresses ou réseaux
peuvent être indiqués séparés par des virgules. L’adresse du proxy est son IP
Docker stable et réservée à Nginx sur le réseau partagé avec AdminNginx.
Vérifier l’adresse réelle du conteneur :

```bash
docker inspect --format '{{with index .NetworkSettings.Networks "internal_network"}}{{.IPAddress}}{{end}}' nginx_proxy
```

Le compte doit être un superutilisateur actif avec un code TOTP déjà
configuré. Valider et recharger Nginx, puis recréer AdminNginx pour charger
son `.env`. Le raccourci s’applique requête par requête et ne crée pas de
session. La connexion et le contrôle 2FA habituels restent en place depuis
l’extérieur. Les pages de sécurité et l’administration Django utilisent
toujours le parcours d’authentification normal.
