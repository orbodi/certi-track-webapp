"""
Commande pour synchroniser les certificats depuis AD CS
Usage: python manage.py sync_adcs [--check]
"""
from django.core.management.base import BaseCommand, CommandError

from certificates.adcs import AdcsClient, AdcsError, sync


class Command(BaseCommand):
    help = 'Synchronise les certificats émis par AD CS (/certsrv)'

    def add_arguments(self, parser):
        parser.add_argument('--check', action='store_true',
                            help='Teste seulement la connexion, sans rien importer')

    def handle(self, *args, **options):
        try:
            if options['check']:
                AdcsClient().check()
                self.stdout.write(self.style.SUCCESS('Connexion AD CS réussie'))
                return
            run = sync()
        except AdcsError as e:
            raise CommandError(str(e)) from e
        if run is None:
            raise CommandError('Une synchronisation est déjà en cours')
        self.stdout.write(self.style.SUCCESS(f'Synchronisation terminée : {run.summary}'))
