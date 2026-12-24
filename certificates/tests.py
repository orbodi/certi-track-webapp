"""
Tests de la synchronisation AD CS et de l'enregistrement des scans.
Le serveur AD CS est simulé : aucun accès réseau.

Lancer : docker compose exec web python manage.py test certificates -v 2
"""
import os
import ssl
import tempfile
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID, ObjectIdentifier
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from kombu.exceptions import OperationalError

from certificates import adcs, tasks
from certificates.models import AdcsPreview, AdcsRequest, AdcsSync, Certificate
from certificates.utils import CertificateScanner, save_scan_result
from notifications.models import NotificationLog

KEY = ec.generate_private_key(ec.SECP256R1())
CA = 'eid-CA-01-CA'
URL = 'https://ca.test/certsrv'


def make_x509(cn, days, sans=(), eku=ExtendedKeyUsageOID.SERVER_AUTH, template=1):
    now = timezone.now()
    subject = [x509.NameAttribute(NameOID.COMMON_NAME, cn)] if cn else []
    # SEQUENCE { OID 1.2.<template> }, comme l'extension "modèle" de Microsoft
    der = bytes([0x30, 4, 0x06, 2, 0x2A, template])
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name(subject))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA)]))
        .public_key(KEY.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1000))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.ExtendedKeyUsage([eku]), False)
        .add_extension(x509.UnrecognizedExtension(ObjectIdentifier('1.3.6.1.4.1.311.21.7'), der), False)
    )
    if sans:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(s) for s in sans]), False)
    return builder.sign(KEY, hashes.SHA256())


class FakeResponse:
    def __init__(self, status=200, content=b'<html></html>'):
        self.status_code, self.content = status, content


class FakeServer:
    """Remplace requests.Session.get"""
    def __init__(self, certs=(), status=200):
        self.certs, self.status, self.asked, self.fail_at = dict(certs), status, [], None

    def __call__(self, url, params=None, timeout=None, verify=None):
        request_id = (params or {}).get('ReqID')
        self.asked.append(request_id)
        if request_id is not None and request_id == self.fail_at:
            return FakeResponse(503)
        cert = self.certs.get(request_id)
        if cert:
            return FakeResponse(content=cert.public_bytes(serialization.Encoding.PEM))
        return FakeResponse(self.status)


@override_settings(ADCS_URL=URL, ADCS_USERNAME='x@test', ADCS_PASSWORD='x', ADCS_CA_CERT='',
                   ADCS_INSECURE=False, ADCS_TLS_FINGERPRINT='', ADCS_MAX_GAP=5)
class AdcsSyncTests(TestCase):

    def sync(self, server):
        with mock.patch('requests.Session.get', side_effect=server):
            return adcs.sync()

    def test_importe_puis_ne_lit_que_les_nouveaux(self):
        server = FakeServer({1: make_x509('a.test', 200, ['a.test']), 4: make_x509('b.test', 10)})
        run = self.sync(server)
        self.assertEqual((run.status, run.created), ('success', 2))
        cert = Certificate.objects.get(common_name='a.test')
        self.assertEqual((cert.import_method, cert.issuer, cert.san_list), ('adcs', CA, ['a.test']))
        self.assertEqual(Certificate.objects.get(common_name='b.test').status, 'expiring_soon')

        server.asked.clear()
        server.certs[6] = make_x509('c.test', 200)
        run = self.sync(server)
        self.assertEqual(run.created, 1)
        self.assertNotIn(1, server.asked)
        self.assertNotIn(4, server.asked)

    def test_demande_en_attente_approuvee_plus_tard(self):
        server = FakeServer({1: make_x509('a.test', 200), 3: make_x509('b.test', 200)})
        self.sync(server)
        server.certs[2] = make_x509('attente.test', 200)
        self.assertEqual(self.sync(server).created, 1)

    def test_complete_une_ligne_csv_sans_doublon(self):
        x = make_x509('csv.test', 200)
        row = Certificate.objects.create(
            common_name='csv.test', issuer=CA, import_method='csv', environment='prod',
            notes='à garder', template_name='CertSSLIdemia', needs_enrichment=True,
            valid_until=(timezone.now() + timedelta(days=200)).date())
        run = self.sync(FakeServer({1: x}))
        self.assertEqual((run.created, run.updated, Certificate.objects.count()), (0, 1, 1))
        row.refresh_from_db()
        self.assertTrue(row.serial_number)
        self.assertEqual((row.environment, row.notes, row.template_name, row.import_method),
                         ('prod', 'à garder', 'CertSSLIdemia', 'csv'))
        self.assertFalse(row.needs_enrichment)

    def old_row(self, name, days, **extra):
        return Certificate.objects.create(
            common_name=name, issuer='ANID', import_method='csv', key_usage='Authentification du serveur',
            valid_until=(timezone.now() + timedelta(days=days)).date(), **extra)

    def test_reconnait_un_csv_dont_l_emetteur_est_l_organisation(self):
        row = self.old_row('csv.test', 200, notes='note')
        run = self.sync(FakeServer({1: make_x509('csv.test', 200)}))
        self.assertEqual((run.created, run.updated), (0, 1))
        row.refresh_from_db()
        self.assertEqual((row.issuer, row.notes), (CA, 'note\nDélivré par (avant AD CS) : ANID'))

    def test_fusionne_les_doublons_existants(self):
        self.sync(FakeServer({1: make_x509('d.test', 10), 2: make_x509('d.test', 10),
                              3: make_x509('d.test', 300), 4: make_x509('seul.test', 50)}))
        # Doublons créés avant la correction : 3 lignes CSV pour 2 certificats
        Certificate.objects.filter(archived=True).update(archived=False)
        rows = [self.old_row('d.test', 10, environment='prod') for _ in range(3)]
        autre = self.old_row('autre.test', 40)
        twin = Certificate.objects.filter(import_method='adcs', common_name='d.test').order_by('pk').first()
        NotificationLog.objects.create(certificate=twin, status='sent', recipients='x', subject='x')

        call_command('merge_adcs_duplicates', stdout=StringIO())  # simulation
        self.assertEqual(Certificate.objects.count(), 8)

        call_command('merge_adcs_duplicates', apply=True, stdout=StringIO())
        self.assertEqual(Certificate.objects.count(), 6)
        for row in rows:
            row.refresh_from_db()
            self.assertEqual(row.environment, 'prod')
        self.assertEqual([bool(r.serial_number) for r in rows], [True, True, False])
        self.assertEqual([r.archived for r in rows], [True, True, False])  # renouvelé par le n° 3
        self.assertEqual(NotificationLog.objects.get().certificate, rows[0])
        self.assertEqual(AdcsRequest.objects.filter(certificate__isnull=False).count(), 4)
        autre.refresh_from_db()
        self.assertEqual(autre.issuer, 'ANID')

        call_command('merge_adcs_duplicates', apply=True, stdout=StringIO())  # relance sans effet
        self.assertEqual(Certificate.objects.count(), 6)

    def test_reconnait_les_noms_modifies_par_le_csv(self):
        now = timezone.now()
        multi = (x509.CertificateBuilder()
                 .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, n) for n in ('a.test', 'b.test')]))
                 .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA)]))
                 .public_key(KEY.public_key()).serial_number(77)
                 .not_valid_before(now).not_valid_after(now + timedelta(days=90)).sign(KEY, hashes.SHA256()))
        self.old_row('.apps.test', 200)
        self.old_row('b.test a.test', 90)
        autre = self.old_row('a.test c.test', 90)
        run = self.sync(FakeServer({1: make_x509('*.apps.test', 200), 2: multi}))
        self.assertEqual((run.created, run.updated), (0, 2))
        autre.refresh_from_db()
        self.assertIsNone(autre.serial_number)

    @staticmethod
    def preview(user, server):
        AdcsPreview.objects.all().delete()
        preview = AdcsPreview.objects.create(created_by=user)
        with mock.patch('requests.Session.get', side_effect=server):
            adcs.fetch_preview(preview.pk, 'u@test', 'secret-x')
        preview.refresh_from_db()
        return preview

    @override_settings(STATICFILES_STORAGE='django.contrib.staticfiles.storage.StaticFilesStorage')
    def test_parcours_complet_avec_apercu(self):
        user = User.objects.create_user('u')
        self.client.force_login(user)
        url = reverse('certificates:adcs_preview')
        self.sync(FakeServer({1: make_x509('deja.test', 200)}))
        self.old_row('csv.test', 100)
        server = FakeServer({1: make_x509('deja.test', 200), 2: make_x509('neuf.test', 50),
                             3: make_x509('csv.test', 100), 4: make_x509('refuse.test', 60),
                             5: make_x509(f'{CA}-Xchg', 5)})
        preview = self.preview(user, server)
        self.assertEqual(Certificate.objects.count(), 2)  # rien d'importé à ce stade
        self.assertNotIn(1, server.asked)
        page = self.client.get(url)
        self.assertEqual([(r['common_name'], r['action'], r['checked']) for r in page.context['rows']], [
            ('neuf.test', 'Nouveau', True), ('refuse.test', 'Nouveau', True),
            ('csv.test', 'Complète une ligne existante', True)])

        page = self.client.post(url, {'request_id': ['2', '3', '999']}, follow=True)
        self.assertContains(page, '1 nouveau(x), 1 complété(s)')
        self.assertEqual(Certificate.objects.count(), 3)
        self.assertFalse(AdcsPreview.objects.exists())

        # Écarté : ignoré par la synchronisation, reproposé non coché dans l'aperçu
        self.assertEqual(self.sync(server).created, 0)
        rows = adcs.preview_rows(self.preview(user, server))
        self.assertEqual([(r['common_name'], r['checked']) for r in rows], [('refuse.test', False)])
        self.client.post(url, {'request_id': '4'})
        self.assertTrue(Certificate.objects.filter(common_name='refuse.test').exists())
        self.assertEqual(self.preview(user, server).items, [])
        self.assertContains(self.client.get(url), 'CertiTrack est à jour')

    def test_apercu_deja_importe_entre_temps_sans_doublon(self):
        user = User.objects.create_user('u')
        server = FakeServer({1: make_x509('a.test', 200)})
        preview = self.preview(user, server)
        self.sync(server)
        run = adcs.import_preview(preview, {1})
        self.assertEqual((run.created, Certificate.objects.count()), (0, 1))

    def test_apercu_refuse_et_prive(self):
        user = User.objects.create_user('u')
        server = FakeServer(status=401)
        preview = self.preview(user, server)
        self.assertEqual((preview.status, len(server.asked)), ('failed', 1))
        self.assertIn('401', preview.message)
        self.assertNotIn('secret-x', str(AdcsPreview.objects.values()))
        self.client.force_login(User.objects.create_user('autre'))
        self.assertRedirects(self.client.get(reverse('certificates:adcs_preview')),
                             reverse('certificates:adcs_connect'), fetch_redirect_response=False)

    @override_settings(STATICFILES_STORAGE='django.contrib.staticfiles.storage.StaticFilesStorage')
    def test_formulaire_de_connexion(self):
        url = reverse('certificates:adcs_connect')
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(User.objects.create_user('u'))
        with mock.patch('certificates.adcs.start_preview') as start:
            page = self.client.post(url, {'username': 'compte.eid.local', 'password': 'secret-x'})
            self.assertContains(page, 'Format attendu')
            self.assertNotContains(page, 'secret-x')
            start.assert_not_called()
            self.client.post(url, {'username': 'compte@eid.local', 'password': ' secret-x '})
            self.assertEqual(start.call_args.args[1:], ('compte@eid.local', ' secret-x '))

    def test_archive_un_certificat_renouvele(self):
        self.sync(FakeServer({1: make_x509('r.test', 10, ['r.test']),
                              2: make_x509('r.test', 400, ['r.test', 'alias.test'])}))
        self.assertEqual(Certificate.objects.filter(common_name='r.test', archived=False).count(), 1)
        self.assertTrue(Certificate.objects.get(archived=True).archived_reason.startswith('Remplacé'))

    def test_garde_visible_un_certificat_different_de_meme_nom(self):
        self.sync(FakeServer({
            1: make_x509('d.test', 10, ['d.test', 'autre.test']),              # SAN perdu
            2: make_x509('d.test', 11, ['d.test'], template=2),                # autre modèle
            3: make_x509('d.test', 12, ['d.test'], ExtendedKeyUsageOID.CLIENT_AUTH),  # autre usage
            4: make_x509('d.test', 400, ['d.test']),
        }))
        self.assertEqual(Certificate.objects.filter(archived=False).count(), 4)

    def test_vieux_expires_archives_et_recents_visibles(self):
        self.sync(FakeServer({1: make_x509('vieux.test', -400), 2: make_x509('recent.test', -60)}))
        self.assertTrue(Certificate.objects.get(common_name='vieux.test').archived)
        self.assertFalse(Certificate.objects.get(common_name='recent.test').archived)

    def test_certificat_supprime_non_reimporte(self):
        server = FakeServer({1: make_x509('a.test', 200)})
        self.sync(server)
        Certificate.objects.all().delete()
        self.sync(server)
        self.assertEqual(Certificate.objects.count(), 0)

    def test_sans_nom_et_certificats_techniques(self):
        run = self.sync(FakeServer({1: make_x509('', 200, ['san.test']), 2: make_x509(f'{CA}-Xchg', 5)}))
        self.assertEqual((run.created, run.ignored), (1, 1))
        self.assertEqual(Certificate.objects.get().common_name, 'san.test')

    def test_refus_une_seule_tentative(self):
        server = FakeServer(status=401)
        with self.assertLogs('certificates', 'ERROR'), self.assertRaises(adcs.AdcsError):
            self.sync(server)
        self.assertEqual(len(server.asked), 1)
        run = AdcsSync.objects.get()
        self.assertEqual(run.status, 'failed')
        self.assertIn('401', run.message)

    def test_reprend_apres_une_coupure(self):
        server = FakeServer({1: make_x509('a.test', 200), 3: make_x509('b.test', 200)})
        server.fail_at = 2
        with self.assertLogs('certificates', 'ERROR'), self.assertRaises(adcs.AdcsError):
            self.sync(server)
        self.assertEqual(AdcsRequest.objects.count(), 1)
        server.fail_at = None
        self.assertEqual(self.sync(server).created, 1)

    def test_une_seule_synchronisation_a_la_fois(self):
        running = AdcsSync.objects.create()
        self.assertIsNone(self.sync(FakeServer()))
        AdcsSync.objects.filter(pk=running.pk).update(started_at=timezone.now() - timedelta(hours=3))
        self.assertEqual(self.sync(FakeServer({1: make_x509('a.test', 200)})).status, 'success')
        running.refresh_from_db()
        self.assertEqual(running.status, 'failed')

    def test_tache_sans_configuration(self):
        with override_settings(ADCS_USERNAME=''):
            self.assertIn('non configuré', tasks.sync_adcs())
        self.assertFalse(AdcsSync.objects.exists())

    @override_settings(STATICFILES_STORAGE='django.contrib.staticfiles.storage.StaticFilesStorage')
    def test_page_et_bouton(self):
        url = reverse('certificates:adcs_sync')
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(User.objects.create_user('u'))
        AdcsSync.objects.create(status='failed', message='panne simulée')
        self.assertContains(self.client.get(url), 'panne simulée')
        self.assertContains(self.client.get(reverse('certificates:import_choice')), url)
        with mock.patch('certificates.views.sync_adcs.apply_async') as launch:
            self.client.post(url)
            launch.assert_called_once()
        with mock.patch('certificates.views.sync_adcs.apply_async', side_effect=OperationalError):
            self.assertContains(self.client.post(url, follow=True), 'Redis est injoignable')


class TlsFingerprintTests(TestCase):
    """Vrai serveur TLS local, dont le certificat ne porte pas le bon nom."""

    def setUp(self):
        cert = make_x509(CA, 100)
        self.fingerprint = cert.fingerprint(hashes.SHA256()).hex(':').upper()
        with tempfile.NamedTemporaryFile(suffix='.pem', delete=False) as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM) + KEY.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()))
        self.addCleanup(os.unlink, f.name)
        requests_seen = self.requests_seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests_seen.append(self.path)
                self.send_response(200)
                self.send_header('Content-Length', '0')
                self.end_headers()

            def log_message(self, *args):
                pass

        class Server(ThreadingHTTPServer):
            def handle_error(self, *args):  # connexions refusées par le client
                pass

        server = Server(('127.0.0.1', 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(f.name)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f'https://127.0.0.1:{server.server_port}/certsrv'

    def check(self, fingerprint):
        with override_settings(ADCS_URL=self.url, ADCS_USERNAME='x@test', ADCS_PASSWORD='x',
                               ADCS_CA_CERT='', ADCS_INSECURE=False,
                               ADCS_TLS_FINGERPRINT=fingerprint):
            adcs.AdcsClient().check()

    def test_bonne_empreinte_acceptee(self):
        self.check(self.fingerprint)
        self.assertEqual(len(self.requests_seen), 1)

    def test_autre_certificat_refuse_avant_tout_envoi(self):
        for fingerprint in ('AA:' * 31 + 'AA', ''):
            with self.assertRaisesMessage(adcs.AdcsError, 'refusé'):
                self.check(fingerprint)
        self.assertEqual(self.requests_seen, [])

    def test_empreinte_mal_saisie(self):
        with self.assertRaisesMessage(adcs.AdcsError, 'invalide'):
            self.check('0E:8E')


class ScanTests(TestCase):

    def scan(self, x):
        return CertificateScanner().parse_certificate(x)

    def test_enregistre_puis_met_a_jour(self):
        cert, created = save_scan_result(self.scan(make_x509('s.test', 10)), {'import_method': 'scan'})
        self.assertTrue(created)
        again, created = save_scan_result(self.scan(make_x509('s.test', 300)), {'import_method': 'scan'})
        self.assertEqual((again.pk, created), (cert.pk, False))

    def test_scan_d_un_certificat_deja_connu_par_ad_cs(self):
        result = self.scan(make_x509('s.test', 10))
        cert, _ = save_scan_result(result, {'import_method': 'adcs', 'notes': 'garder'})
        save_scan_result(self.scan(make_x509('s.test', 300)), {'import_method': 'adcs'})
        again, created = save_scan_result(result, {'import_method': 'scan', 'notes': '', 'scan_port': 8443})
        self.assertEqual((again.pk, created), (cert.pk, False))
        self.assertEqual((again.import_method, again.notes, again.scan_port), ('adcs', 'garder', 8443))


class AutoScanTests(TransactionTestCase):

    def test_scan_automatique_avec_numero_deja_pris(self):
        result = CertificateScanner().parse_certificate(make_x509('s.test', 10))
        save_scan_result(result, {'import_method': 'adcs'})
        row = Certificate.objects.create(common_name='s.test', issuer=CA, import_method='csv',
                                         valid_until=timezone.now().date(), needs_enrichment=True)
        with mock.patch.object(CertificateScanner, 'scan_host', return_value=result):
            self.assertIn('1 erreurs', tasks.auto_scan_certificates())
        row.refresh_from_db()
        self.assertTrue(row.scan_error)
