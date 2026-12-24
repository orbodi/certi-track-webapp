"""
Commande pour initialiser les tâches planifiées Celery dans la base de données
Usage: python manage.py init_celery_schedules [--reset]

Par défaut, seules les tâches MANQUANTES sont créées : les tâches existantes
(activation, horaire, description) ne sont jamais modifiées, pour préserver
la configuration faite via l'interface. Cette commande est lancée à chaque
démarrage du conteneur web (docker-entrypoint.sh).

--reset : remet les tâches existantes à leur horaire et activation par défaut
          (ancien comportement).
"""
from django.core.management.base import BaseCommand
from django_celery_beat.models import PeriodicTask, CrontabSchedule
import json


class Command(BaseCommand):
    help = 'Initialise les tâches planifiées Celery Beat dans la base de données'
    
    def add_arguments(self, parser):
        parser.add_argument(
            '--reset',
            action='store_true',
            help='Remet les tâches existantes à leur horaire et activation par défaut',
        )
    
    def handle(self, *args, **options):
        reset = options.get('reset', False)
        self.stdout.write(self.style.SUCCESS('🔧 Initialisation des tâches planifiées Celery...'))
        
        # Créer les planifications crontab
        schedules = {
            'monthly_alert_30d': self._get_or_create_schedule(hour=9, minute=0, day_of_month='1'),  # 1er du mois
            'monthly_alert_7d': self._get_or_create_schedule(hour=9, minute=0, day_of_month='24'),  # 7 jours avant fin de mois
            'daily_summary': self._get_or_create_schedule(hour=9, minute=0),
            'auto_scan': self._get_or_create_schedule(hour=2, minute=0, day_of_week='0'),  # Dimanche
            'sync_adcs': self._get_or_create_schedule(hour=1, minute=0),  # Tous les jours à 01:00 UTC
            'update_days': self._get_or_create_schedule(hour=0, minute=30),  # Tous les jours à 00:30 UTC
        }
        
        # Créer ou mettre à jour les tâches périodiques
        tasks = [
            {
                'name': 'Alerte mensuelle - Certificats 30 jours',
                'task': 'notifications.tasks.monthly_alert_30_days',
                'schedule': schedules['monthly_alert_30d'],
                'enabled': True,
                'description': 'Alerte mensuelle pour les certificats expirant dans 30 jours ou moins (1er du mois)'
            },
            {
                'name': 'Alerte mensuelle - Certificats 7 jours',
                'task': 'notifications.tasks.monthly_alert_7_days',
                'schedule': schedules['monthly_alert_7d'],
                'enabled': True,
                'description': 'Alerte mensuelle pour les certificats expirant dans 7 jours ou moins (7 jours avant fin de mois)'
            },
            {
                'name': 'Résumé quotidien',
                'task': 'notifications.tasks.send_daily_summary_task',
                'schedule': schedules['daily_summary'],
                'enabled': True,
                'description': 'Envoie un résumé quotidien des certificats'
            },
            {
                'name': 'Scan automatique des certificats',
                'task': 'certificates.tasks.auto_scan_certificates',
                'schedule': schedules['auto_scan'],
                'enabled': True,
                'description': 'Scan automatique hebdomadaire des certificats (dimanche)'
            },
            {
                'name': 'Mise à jour des jours restants',
                'task': 'certificates.tasks.update_days_remaining',
                'schedule': schedules['update_days'],
                'enabled': True,
                'description': 'Met à jour quotidiennement le champ days_remaining de tous les certificats'
            },
            {
                'name': 'Synchronisation AD CS',
                'task': 'certificates.tasks.sync_adcs',
                'schedule': schedules['sync_adcs'],
                'enabled': True,
                'description': 'Récupère chaque nuit les nouveaux certificats émis par AD CS'
            },
        ]
        
        for task_data in tasks:
            task, created = PeriodicTask.objects.get_or_create(
                name=task_data['name'],
                defaults={
                    'task': task_data['task'],
                    'crontab': task_data['schedule'],
                    'enabled': task_data['enabled'],
                    'description': task_data.get('description', ''),
                }
            )
            
            if created:
                self.stdout.write(self.style.SUCCESS(f'  ✓ Tâche créée: {task_data["name"]}'))
            elif reset:
                # --reset : remettre la tâche à sa configuration par défaut
                task.task = task_data['task']
                task.crontab = task_data['schedule']
                task.enabled = task_data['enabled']
                task.description = task_data.get('description', '')
                task.save()
                self.stdout.write(self.style.WARNING(f'  ⟳ Tâche réinitialisée: {task_data["name"]}'))
            else:
                # Ne pas toucher à une tâche existante (config faite via l'interface)
                self.stdout.write(f'  = Tâche existante conservée: {task_data["name"]}')
        
        self.stdout.write(self.style.SUCCESS('\n✅ Initialisation terminée!'))
        self.stdout.write(self.style.SUCCESS('💡 Vous pouvez maintenant modifier les horaires via l\'interface web'))
        self.stdout.write(self.style.SUCCESS('   ou via Django Admin: /admin/django_celery_beat/periodictask/'))
    
    def _get_or_create_schedule(self, minute=0, hour=0, day_of_week='*', day_of_month='*', month_of_year='*'):
        """Crée ou récupère une planification crontab"""
        schedule, created = CrontabSchedule.objects.get_or_create(
            minute=str(minute),
            hour=str(hour),
            day_of_week=str(day_of_week),
            day_of_month=str(day_of_month),
            month_of_year=str(month_of_year),
            timezone='UTC'
        )
        return schedule

