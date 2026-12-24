"""
Tests de l'initialisation (lancée à chaque démarrage du conteneur web).

Elle ne doit jamais écraser la configuration faite via l'interface :
tâches planifiées, règles de notification, destinataires par défaut.

Tests des envois : le serveur SMTP est simulé (aucun mail réel n'est envoyé).

Lancer : docker compose exec web python manage.py test notifications -v 2
"""
from datetime import timedelta
from io import StringIO
from smtplib import SMTPException
from unittest import mock

from django.core import mail
from django.core.mail import get_connection as django_get_connection
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone
from django_celery_beat.models import CrontabSchedule, PeriodicTask

from certificates.models import Certificate
from notifications import tasks
from notifications.models import EmailSettings, NotificationLog, NotificationRule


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


# ---------------------------------------------------------------------------
# Envois de notifications (SMTP simulé)
# ---------------------------------------------------------------------------

SMTP_TARGET = 'notifications.email_backend.get_connection'


def smtp_ok():
    """Connexion SMTP simulée : les mails arrivent dans django.core.mail.outbox."""
    return mock.patch(SMTP_TARGET, return_value=django_get_connection(
        'django.core.mail.backends.locmem.EmailBackend'))


class _FailingConnection:
    def send_messages(self, messages):
        raise SMTPException('Serveur SMTP indisponible (simulé)')


def smtp_ko():
    """Connexion SMTP simulée en panne."""
    return mock.patch(SMTP_TARGET, return_value=_FailingConnection())


def make_cert(name, days, **extra):
    return Certificate.objects.create(
        common_name=name, issuer='CA de test', import_method='manual',
        valid_until=timezone.now().date() + timedelta(days=days), **extra)


class NotificationTestCase(TestCase):
    def setUp(self):
        settings = EmailSettings.get_settings()
        settings.default_recipients = 'defaut@atos.test'
        settings.save()
        self.rule = NotificationRule.objects.create(
            name='Alerte mensuelle (45 jours)', days_before_expiration=45,
            email_recipients='a@atos.test\nb@atos.test', is_active=True,
            email_subject='Certificats arrivant à échéance')


class SendRuleAlertTests(NotificationTestCase):

    def test_envoie_un_mail_groupe_et_journalise(self):
        make_cert('proche.test', 10)
        make_cert('moyen.test', 40)
        make_cert('loin.test', 100)
        make_cert('remplace.test', 5, archived=True)

        with smtp_ok():
            tasks.send_rule_alert(self.rule.id)

        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ['a@atos.test', 'b@atos.test'])
        self.assertIn('proche.test', msg.body)
        self.assertIn('moyen.test', msg.body)
        self.assertNotIn('loin.test', msg.body)
        self.assertNotIn('remplace.test', msg.body)   # archivé : jamais notifié
        self.assertEqual(NotificationLog.objects.filter(status='sent').count(), 2)

    def test_echec_smtp_visible_et_journalise(self):
        make_cert('proche.test', 10)
        with smtp_ko(), self.assertRaises(SMTPException):
            tasks.send_rule_alert(self.rule.id)
        log = NotificationLog.objects.get()
        self.assertEqual(log.status, 'failed')
        self.assertIn('SMTP', log.error_message)

    def test_regle_inactive_n_envoie_rien(self):
        make_cert('proche.test', 10)
        self.rule.is_active = False
        self.rule.save()
        with smtp_ok():
            tasks.send_rule_alert(self.rule.id)
        self.assertEqual(len(mail.outbox), 0)

    def test_regle_inconnue_fait_echouer_la_tache(self):
        with self.assertRaises(NotificationRule.DoesNotExist):
            tasks.send_rule_alert(999999)


class CheckExpirationsTests(NotificationTestCase):

    def test_envoie_une_seule_fois_par_jour(self):
        make_cert('proche.test', 10)
        with smtp_ok():
            call_command('check_expirations', stdout=StringIO())
            call_command('check_expirations', stdout=StringIO())   # 2e passage le même jour
        self.assertEqual(len(mail.outbox), 1)

    def test_ignore_les_certificats_archives(self):
        make_cert('remplace.test', 10, archived=True)
        with smtp_ok():
            call_command('check_expirations', stdout=StringIO())
        self.assertEqual(len(mail.outbox), 0)

    def test_echec_smtp_fait_echouer_la_commande(self):
        make_cert('proche.test', 10)
        with smtp_ko(), self.assertRaises(CommandError):
            call_command('check_expirations', stdout=StringIO())
        self.assertEqual(NotificationLog.objects.filter(status='failed').count(), 1)

    def test_echec_smtp_fait_echouer_la_tache_celery(self):
        make_cert('proche.test', 10)
        with smtp_ko(), self.assertRaises(CommandError):
            tasks.check_certificate_expirations()

    def test_dry_run_n_envoie_rien(self):
        make_cert('proche.test', 10)
        with smtp_ko():   # même avec un SMTP en panne, le dry-run ne doit pas échouer
            call_command('check_expirations', dry_run=True, stdout=StringIO())
        self.assertEqual(NotificationLog.objects.count(), 0)


class SendCertificateAlertTests(NotificationTestCase):

    def test_envoie_et_journalise_sans_erreur(self):
        cert = make_cert('proche.test', 10)
        with smtp_ok():
            tasks.send_certificate_alert(cert.id, self.rule.id)
        self.assertEqual(len(mail.outbox), 1)
        log = NotificationLog.objects.get()
        self.assertEqual(log.status, 'sent')
        self.assertIn('proche.test', log.message)


class MonthlyAlertTests(NotificationTestCase):

    def test_echec_smtp_fait_echouer_la_tache(self):
        make_cert('proche.test', 10)
        with smtp_ko(), self.assertRaises(SMTPException):
            tasks.monthly_alert_30_days()

    def test_ignore_les_certificats_archives(self):
        make_cert('remplace.test', 5, archived=True)
        with smtp_ok():
            tasks.monthly_alert_7_days()
        self.assertEqual(len(mail.outbox), 0)
