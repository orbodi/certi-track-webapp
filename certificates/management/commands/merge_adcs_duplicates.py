"""
Fusionne les lignes CSV/manuelles avec leur double importé depuis AD CS
Usage: python manage.py merge_adcs_duplicates [--apply]

Sans --apply, affiche seulement ce qui serait fait.
"""
from django.core.management.base import BaseCommand

from certificates.adcs import find_duplicates, merge_duplicates
from notifications.models import NotificationRule


class Command(BaseCommand):
    help = 'Fusionne les doublons entre anciens imports (CSV, manuel) et AD CS'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Applique la fusion')

    def handle(self, *args, **options):
        pairs, alone = find_duplicates()

        self.stdout.write(f'{len(pairs)} doublon(s) à fusionner :')
        for old, twin in pairs:
            self.stdout.write(f'  {old.common_name} ({old.valid_until:%d/%m/%Y})')
        self.stdout.write(f'{len(alone)} ancienne(s) ligne(s) sans équivalent AD CS, laissée(s) telle(s) quelle(s) :')
        for cert in alone:
            self.stdout.write(f'  {cert.common_name} ({cert.valid_until:%d/%m/%Y}) - {cert.issuer or "émetteur vide"}')

        # La fusion remplace l'émetteur par la CA : une règle peut en dépendre
        for rule in NotificationRule.objects.exclude(filter_by_issuer__isnull=True).exclude(filter_by_issuer=''):
            self.stdout.write(self.style.WARNING(
                f'Attention : la règle "{rule.name}" filtre sur l\'émetteur "{rule.filter_by_issuer}"'))

        if not options['apply']:
            self.stdout.write(self.style.WARNING('Simulation : rien n\'a été modifié. Relancer avec --apply pour fusionner.'))
            return
        archived = merge_duplicates(pairs)
        self.stdout.write(self.style.SUCCESS(
            f'{len(pairs)} doublon(s) fusionné(s), {archived} certificat(s) déjà renouvelé(s) archivé(s)'))
