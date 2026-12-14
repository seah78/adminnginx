import fcntl

from django.core.management.base import BaseCommand, CommandError

from dashboard import generator


class Command(BaseCommand):
    help = "Contrôle les vhosts, complète les écoutes IPv6 standard et valide Nginx."

    def handle(self, *args, **options):
        try:
            with (generator.HOST_OPT_DIR / ".adminnginx-provision.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.check_vhosts()
        except BlockingIOError as error:
            raise CommandError("Une opération Nginx est en cours. Relancez check_vhosts après sa fin.") from error
        except OSError as error:
            raise CommandError(f"Impossible d’accéder aux fichiers des vhosts : {error}") from error

    def check_vhosts(self):
        if not generator.NGINX_CONFIG_DIR.is_dir():
            raise CommandError("Le dossier des vhosts Nginx est inaccessible.")

        changes = {}
        checked = 0
        for path in sorted(generator.NGINX_CONFIG_DIR.glob("*.conf")):
            if path.is_symlink() or not path.is_file():
                self.stderr.write(f"{path.name} ignoré : fichier non ordinaire.")
                continue
            original = path.read_text(encoding="utf-8")
            checked += 1
            corrected, count = generator.add_ipv6_listeners(original)
            if count:
                changes[path.name] = (original, corrected, count)

        written = {}
        try:
            for filename, (original, corrected, _) in changes.items():
                written[filename] = original
                if not generator.update_vhost_file(filename, corrected):
                    raise CommandError(f"Impossible de corriger {filename}.")

            success, output = generator.nginx_test()
            if not success:
                raise CommandError(f"Validation Nginx en échec :\n{output}")
            if changes:
                success, output = generator.nginx_reload()
                if not success:
                    raise CommandError(f"Rechargement Nginx en échec :\n{output}")
        except (OSError, CommandError) as error:
            failed_restores = []
            for filename, original in written.items():
                try:
                    if not generator.update_vhost_file(filename, original):
                        failed_restores.append(filename)
                except OSError:
                    failed_restores.append(filename)
            if failed_restores:
                raise CommandError(
                    f"{error}\nRestauration impossible : {', '.join(failed_restores)}"
                ) from error
            if written:
                self.stderr.write("Fichiers précédents rétablis.")
            raise

        for filename, (_, _, count) in changes.items():
            self.stdout.write(f"{filename} : {count} écoute(s) IPv6 ajoutée(s).")
        self.stdout.write(f"{checked} vhost(s) contrôlé(s), {len(changes)} corrigé(s).")
