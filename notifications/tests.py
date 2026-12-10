"""
Tests de l'initialisation (lancée à chaque démarrage du conteneur web).

Elle ne doit jamais écraser la configuration faite via l'interface :
tâches planifiées, règles de notification, destinataires par défaut.

Lancer : docker compose exec web python manage.py test notifications -v 2
"""
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django_celery_beat.models import CrontabSchedule, PeriodicTask

from notifications.models import EmailSettings, NotificationRule


def run(command, *args, **kwargs):
    call_command(command, *args, stdout=StringIO(), **kwargs)


class InitCelerySchedulesTests(TestCase):
    MONTHLY_30 = 'Alerte mensuelle - Certificats 30 jours'

    def test_cree_les_taches_manquantes(self):
        run('init_celery_schedules')
        self.assertTrue(PeriodicTask.objects.filter(name=self.MONTHLY_30).exists())
        self.assertTrue(PeriodicTask.objects.filter(name='Mise à jour des jours restants').exists())

    def test_ne_modifie_pas_une_tache_existante(self):
        run('init_celery_schedules')
        # Configuration faite via l'interface : tâche désactivée, autre horaire
        custom, _ = CrontabSchedule.objects.get_or_create(
            minute='15', hour='6', day_of_week='*', day_of_month='1,24',
            month_of_year='*', timezone='UTC')
        task = PeriodicTask.objects.get(name=self.MONTHLY_30)
        task.enabled = False
        task.crontab = custom
        task.save()

        run('init_celery_schedules')  # redémarrage du conteneur web

        task.refresh_from_db()
        self.assertFalse(task.enabled)
        self.assertEqual(task.crontab_id, custom.id)

    def test_ne_touche_pas_aux_taches_ajoutees_via_l_interface(self):
        run('init_celery_schedules')
        schedule, _ = CrontabSchedule.objects.get_or_create(
            minute='0', hour='9', day_of_week='*', day_of_month='1,24',
            month_of_year='*', timezone='UTC')
        PeriodicTask.objects.create(
            name='Vérification des règles de notification',
            task='notifications.tasks.check_certificate_expirations',
            crontab=schedule, enabled=True)
        count = PeriodicTask.objects.count()

        run('init_celery_schedules')

        self.assertEqual(PeriodicTask.objects.count(), count)
        task = PeriodicTask.objects.get(name='Vérification des règles de notification')
        self.assertTrue(task.enabled)
        self.assertEqual(task.crontab_id, schedule.id)

    def test_reset_remet_la_configuration_par_defaut(self):
        run('init_celery_schedules')
        task = PeriodicTask.objects.get(name=self.MONTHLY_30)
        task.enabled = False
        task.save()

        run('init_celery_schedules', reset=True)

        task.refresh_from_db()
        self.assertTrue(task.enabled)
        self.assertEqual(task.crontab.day_of_month, '1')


class InitNotificationRulesTests(TestCase):

    def test_premiere_installation_cree_les_regles_et_les_destinataires(self):
        run('init_notification_rules', email='admin@example.com')
        self.assertEqual(NotificationRule.objects.count(), 2)
        self.assertEqual(EmailSettings.get_settings().default_recipients, 'admin@example.com')

    def test_ne_remplace_pas_les_destinataires_existants(self):
        settings = EmailSettings.get_settings()
        settings.default_recipients = 'equipe@atos.ai'
        settings.save()

        run('init_notification_rules', email='admin@example.com')

        self.assertEqual(EmailSettings.get_settings().default_recipients, 'equipe@atos.ai')

    def test_ne_recree_pas_les_regles_par_defaut(self):
        # L'équipe a remplacé les règles par défaut par sa propre règle
        NotificationRule.objects.create(
            name='Alerte mensuelle (45 jours)', days_before_expiration=45,
            email_recipients='equipe@atos.ai', is_active=True)
        NotificationRule.objects.create(
            name='Alerte 30 jours', days_before_expiration=30, is_active=False)

        run('init_notification_rules', email='admin@example.com')

        self.assertEqual(NotificationRule.objects.count(), 2)
        self.assertFalse(NotificationRule.objects.get(name='Alerte 30 jours').is_active)
        self.assertEqual(NotificationRule.objects.filter(is_active=True).count(), 1)

    def test_force_reprend_l_ancien_comportement(self):
        settings = EmailSettings.get_settings()
        settings.default_recipients = 'equipe@atos.ai'
        settings.save()
        NotificationRule.objects.create(name='Ma règle', days_before_expiration=45)

        run('init_notification_rules', email='admin@example.com', force=True)

        self.assertEqual(EmailSettings.get_settings().default_recipients, 'admin@example.com')
        self.assertEqual(NotificationRule.objects.count(), 3)
