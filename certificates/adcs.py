"""
Synchronisation des certificats émis par AD CS, via l'interface web /certsrv.

/certsrv ne sait pas lister les certificats : on lit les numéros de demande
(ReqID) un par un. Chaque numéro trouvé est mémorisé (AdcsRequest), donc une
synchronisation ne lit ensuite que les nouveaux numéros. Lecture seule côté CA.
"""
import logging
import re
import threading
from datetime import timedelta
from pathlib import Path

import requests
from cryptography import x509
from cryptography.x509.oid import NameOID, ObjectIdentifier
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Max
from django.utils import timezone
from requests.adapters import HTTPAdapter
from requests_ntlm import HttpNtlmAuth

from .models import AdcsPreview, AdcsRequest, AdcsSync, Certificate
from .utils import CertificateScanner, to_date

logger = logging.getLogger(__name__)

TIMEOUT = 20
# Au-delà, une synchronisation restée "en cours" est considérée comme interrompue
STALE_AFTER = timedelta(hours=2)
PREVIEW_STALE_AFTER = timedelta(minutes=30)

# Extensions Microsoft : modèle de certificat (v2 : OID, v1 : nom)
TEMPLATE_V2 = ObjectIdentifier('1.3.6.1.4.1.311.21.7')
TEMPLATE_V1 = ObjectIdentifier('1.3.6.1.4.1.311.20.2')

# Certificats techniques d'échange de clés de la CA : renouvelés chaque semaine
TECHNICAL_CN = re.compile(r'-Xchg(\(\d+\))?$', re.IGNORECASE)

# Champs techniques repris du certificat
DETAIL_FIELDS = (
    'issuer', 'serial_number', 'san_list', 'fingerprint_sha256',
    'signature_algorithm', 'public_key_size', 'pem_data',
    'is_self_signed', 'is_ca_certificate', 'key_usage',
)


class AdcsError(Exception):
    """Erreur de synchronisation, avec un message lisible par l'utilisateur."""


class FingerprintAdapter(HTTPAdapter):
    """N'accepte que le certificat TLS ayant exactement cette empreinte SHA-256."""

    def __init__(self, fingerprint):
        self.fingerprint = fingerprint
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, assert_fingerprint=self.fingerprint, **kwargs)


def is_configured():
    return bool(settings.ADCS_URL and settings.ADCS_USERNAME)


class AdcsClient:
    def __init__(self, username=None, password=None):
        """Sans argument : compte de service du fichier .env."""
        if username is None:
            if not is_configured():
                raise AdcsError('AD CS non configuré : renseigner ADCS_URL et ADCS_USERNAME')
            if not settings.ADCS_PASSWORD:
                raise AdcsError('Mot de passe AD CS absent : renseigner ADCS_PASSWORD')
            username, password = settings.ADCS_USERNAME, settings.ADCS_PASSWORD
        self.url = settings.ADCS_URL.rstrip('/')
        self.session = requests.Session()
        self.session.auth = HttpNtlmAuth(username, password)
        # Passé à chaque requête : sinon la variable REQUESTS_CA_BUNDLE serait prioritaire
        self.verify = True
        fingerprint = settings.ADCS_TLS_FINGERPRINT.replace(':', '').strip().lower()
        if fingerprint:
            if not re.fullmatch('[0-9a-f]{64}', fingerprint):
                raise AdcsError('ADCS_TLS_FINGERPRINT invalide : empreinte SHA-256 attendue')
            # L'empreinte remplace la vérification par CA et par nom de serveur
            self.session.mount(self.url, FingerprintAdapter(fingerprint))
            self.verify = False
        elif settings.ADCS_INSECURE:
            logger.warning('AD CS : vérification TLS désactivée (ADCS_INSECURE)')
            self.verify = False
        elif settings.ADCS_CA_CERT:
            if not Path(settings.ADCS_CA_CERT).is_file():
                raise AdcsError(f'Certificat racine introuvable : {settings.ADCS_CA_CERT}')
            self.verify = settings.ADCS_CA_CERT

    def _get(self, path, **params):
        try:
            response = self.session.get(
                f'{self.url}/{path}', params=params, timeout=TIMEOUT, verify=self.verify)
        except requests.exceptions.SSLError as e:
            raise AdcsError(f'Certificat TLS du serveur AD CS refusé (voir ADCS_CA_CERT ou ADCS_TLS_FINGERPRINT) : {e}') from e
        except requests.RequestException as e:
            raise AdcsError(f'Serveur AD CS injoignable : {e}') from e
        # Arrêt au premier refus : insister pourrait verrouiller le compte AD
        if response.status_code == 401:
            raise AdcsError('Authentification AD CS refusée (401) : vérifier le compte et le mot de passe')
        if response.status_code == 403:
            raise AdcsError('Accès AD CS interdit (403)')
        if response.status_code in (502, 503, 504):
            raise AdcsError(f'Serveur AD CS indisponible ({response.status_code})')
        return response

    def check(self):
        response = self._get('')
        if response.status_code != 200:
            raise AdcsError(f'Réponse inattendue du serveur AD CS ({response.status_code})')

    def fetch(self, request_id):
        """Certificat x509 de ce numéro, ou None s'il n'en a pas."""
        response = self._get('certnew.cer', ReqID=request_id, Enc='b64')
        if b'-----BEGIN CERTIFICATE-----' not in response.content:
            return None
        return x509.load_pem_x509_certificate(response.content)


def _display_name(cert, request_id):
    """Nom affiché si le certificat n'a pas de Common Name."""
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = san.get_values_for_type(x509.DNSName) or san.get_values_for_type(x509.RFC822Name)
        if names:
            return names[0]
    except (x509.ExtensionNotFound, ValueError):
        pass
    return f'AD CS demande n° {request_id}'


def _template_key(pem):
    """Identifie le modèle de certificat (comparaison uniquement)."""
    try:
        extensions = x509.load_pem_x509_certificate(pem.encode()).extensions
    except ValueError:
        return None
    for oid in (TEMPLATE_V2, TEMPLATE_V1):
        try:
            extension = extensions.get_extension_for_oid(oid).value
        except x509.ExtensionNotFound:
            continue
        if hasattr(extension, 'template_id'):  # cryptography >= 42
            return extension.template_id.dotted_string
        value = extension.value
        if oid == TEMPLATE_V2 and len(value) > 3 and value[1] < 0x80 and value[2] == 0x06:
            # SEQUENCE { OID, version... } : ne garder que l'OID, pas la version
            return value[2:4 + value[3]]
        return value
    return b''


def _usages(pem):
    """Usages lus dans le certificat : le champ key_usage peut venir d'un CSV."""
    data = CertificateScanner().parse_certificate(x509.load_pem_x509_certificate(pem.encode()))
    return data.get('key_usage')


def _norm(name):
    """Les exports CSV affichent parfois "*.domaine" sous la forme ".domaine"."""
    name = name.strip().lower()
    return f'*{name}' if name.startswith('.') else name


def _same_name(row_name, cert_name, cert_pem):
    """
    Compare le nom d'une ligne CSV/manuelle à celui d'un certificat. Un certificat à
    plusieurs Common Name y apparaît comme "a.test b.test", dans un ordre quelconque.
    """
    if _norm(row_name) == _norm(cert_name):
        return True
    names = row_name.split()
    if len(names) < 2:
        return False
    subject = x509.load_pem_x509_certificate(cert_pem.encode()).subject
    cns = [a.value for a in subject.get_attributes_for_oid(NameOID.COMMON_NAME)]
    return sorted(map(_norm, names)) == sorted(map(_norm, cns))


def _find_existing(data, valid_until):
    """
    Certificat déjà connu : même numéro de série, sinon ligne CSV/manuelle de même
    nom et même date. L'émetteur n'est pas comparé : les CSV y mettent parfois
    l'organisation (ANID, EID...) au lieu de la CA.
    """
    found = Certificate.objects.filter(serial_number=data['serial_number']).first()
    if found:
        return found
    rows = Certificate.objects.filter(valid_until=valid_until, serial_number__isnull=True)
    for row in rows.order_by('archived', 'pk'):
        if _same_name(row.common_name, data['common_name'], data['pem_data']):
            return row
    return None


def _set_details(obj, data):
    """Copie les champs techniques en conservant ce qui a été saisi (environnement, notes, tags...)."""
    old_issuer = (obj.issuer or '').strip()
    if old_issuer and old_issuer.lower() != data['issuer'].lower():
        # Ne pas perdre l'information du CSV
        line = f'Délivré par (avant AD CS) : {old_issuer}'
        obj.notes = f'{obj.notes}\n{line}' if obj.notes else line
    for field in DETAIL_FIELDS:
        if field == 'key_usage' and obj.key_usage:
            continue
        setattr(obj, field, data[field])
    obj.valid_from = to_date(data['valid_from'])
    obj.valid_until = to_date(data['valid_until'])
    obj.needs_enrichment = False
    obj.scan_error = None


def _parse(cert, request_id):
    data = CertificateScanner().parse_certificate(cert, _display_name(cert, request_id))
    if not data.get('success'):
        raise AdcsError(f"Certificat illisible (ReqID {request_id}) : {data.get('error')}")
    data['common_name'] = data['common_name'][:255]
    data['issuer'] = data['issuer'][:255]
    data['key_usage'] = data['key_usage'][:255] if data['key_usage'] else None
    return data


def _expired_long_ago(valid_until):
    return valid_until < timezone.now().date() - timedelta(days=settings.ADCS_ARCHIVE_EXPIRED_DAYS)


def _store(cert, request_id):
    """Enregistre le certificat. Renvoie (Certificate ou None, 'created'|'updated'|'ignored')."""
    data = _parse(cert, request_id)
    if TECHNICAL_CN.search(data['common_name']):
        AdcsRequest.objects.create(request_id=request_id)
        return None, 'ignored'

    valid_until = to_date(data['valid_until'])
    with transaction.atomic():
        obj = _find_existing(data, valid_until)
        outcome = 'updated' if obj else 'created'
        if obj is None:
            obj = Certificate(common_name=data['common_name'], import_method='adcs')
            if _expired_long_ago(valid_until):
                _archive(obj, "Déjà expiré depuis longtemps lors de l'import AD CS")
        _set_details(obj, data)
        obj.save()
        # La demande existe déjà si le certificat avait été supprimé ou écarté
        AdcsRequest.objects.update_or_create(
            request_id=request_id, defaults={'certificate': obj})
    return obj, outcome


def _archive(cert, reason):
    cert.archived = True
    cert.archived_at = timezone.now()
    cert.archived_reason = reason


def _archive_replaced(new_ids):
    """
    Archive les certificats remplacés par un certificat lu pendant ce passage.

    Volontairement prudent : même nom, même CA, même modèle, mêmes usages, et le
    nouveau couvre tous les SAN de l'ancien. Dans le doute, l'ancien reste
    visible : mieux vaut une alerte de trop qu'une alerte manquée.
    """
    count = 0
    today = timezone.now().date()
    for new in Certificate.objects.filter(pk__in=new_ids, archived=False, valid_until__gte=today):
        older = Certificate.objects.filter(
            issuer__iexact=new.issuer,
            valid_until__lt=new.valid_until, archived=False,
            adcs_requests__isnull=False,
        ).exclude(pk=new.pk).distinct()
        for old in older:
            if (old.pem_data and _norm(old.common_name) == _norm(new.common_name)
                    and _template_key(old.pem_data) == _template_key(new.pem_data)
                    and _usages(old.pem_data) == _usages(new.pem_data)
                    and set(old.san_list) <= set(new.san_list)):
                _archive(old, f"Remplacé par certificat plus récent (exp: {new.valid_until:%d/%m/%Y})")
                old.save()
                count += 1
    return count


def find_duplicates():
    """
    Couples (ancienne ligne CSV/manuelle, ligne AD CS) désignant le même certificat :
    même nom et même date d'expiration, l'ancienne ligne n'ayant pas de numéro de série.
    """
    available = {}
    for twin in Certificate.objects.filter(import_method='adcs').order_by('archived', 'pk'):
        available.setdefault(twin.valid_until, []).append(twin)
    pairs, alone = [], []
    old_rows = Certificate.objects.exclude(import_method='adcs').filter(serial_number__isnull=True)
    for old in old_rows.order_by('archived', 'pk'):
        twins = available.get(old.valid_until, [])
        twin = next((t for t in twins if _same_name(old.common_name, t.common_name, t.pem_data)), None)
        if twin:
            twins.remove(twin)
            pairs.append((old, twin))
        else:
            alone.append(old)
    return pairs, alone


def merge_duplicates(pairs):
    """Fusionne chaque couple dans l'ancienne ligne. Renvoie le nombre de certificats archivés."""
    with transaction.atomic():
        for old, twin in pairs:
            data = {field: getattr(twin, field) for field in
                    (*DETAIL_FIELDS, 'valid_from', 'valid_until')}
            # Rattacher les données liées (demande AD CS, journal des alertes), puis supprimer
            for relation in Certificate._meta.related_objects:
                relation.related_model.objects.filter(
                    **{relation.field.name: twin}).update(**{relation.field.name: old})
            Certificate.objects.filter(pk=twin.pk).delete()  # libère le numéro de série
            _set_details(old, data)
            old.save()
        # Les lignes complétées peuvent maintenant être comparées à leur renouvellement
        linked = Certificate.objects.filter(adcs_requests__isnull=False).values_list('pk', flat=True)
        return _archive_replaced(list(linked))


def _start():
    """Crée la ligne de suivi, ou renvoie None si une synchronisation est en cours."""
    now = timezone.now()
    running = AdcsSync.objects.filter(status='running')
    running.filter(started_at__lt=now - STALE_AFTER).update(
        status='failed', finished_at=now, message='Synchronisation interrompue')
    if running.exists():
        return None
    return AdcsSync.objects.create()


def _scan(client, known, on_step=None):
    """
    Lit sur AD CS les certificats dont le numéro n'est pas dans `known`.
    Produit des couples (ReqID, certificat x509).
    """
    last = AdcsRequest.objects.aggregate(m=Max('request_id'))['m'] or 0
    # Relire les trous récents : une demande en attente a pu être approuvée
    start = max(1, last - settings.ADCS_MAX_GAP)
    # Numéros plus anciens, vus mais absents de `known` (supprimés ou écartés)
    seen = AdcsRequest.objects.filter(request_id__lt=start).values_list('request_id', flat=True)
    for request_id in sorted(set(seen) - known):
        cert = client.fetch(request_id)
        if cert:
            yield request_id, cert

    request_id, empty = start, 0
    while request_id <= last or empty < settings.ADCS_MAX_GAP:
        if request_id in known:
            empty = 0
        else:
            cert = client.fetch(request_id)
            if cert is None:
                empty += 1
            else:
                empty = 0
                yield request_id, cert
        if on_step:
            on_step(request_id)
        request_id += 1


def fetch_preview(preview_id, username, password):
    """
    Lit AD CS avec le compte saisi et remplit l'aperçu, sans rien importer.
    Le mot de passe reste en mémoire le temps de la lecture : il n'est jamais enregistré.
    """
    preview = AdcsPreview.objects.get(pk=preview_id)
    items = []

    def on_step(request_id):
        if request_id % 10 == 0:
            AdcsPreview.objects.filter(pk=preview_id).update(progress=request_id)

    try:
        client = AdcsClient(username, password)
        client.check()
        known = set(AdcsRequest.objects.filter(certificate__isnull=False)
                    .values_list('request_id', flat=True))
        for request_id, cert in _scan(client, known, on_step):
            data = _parse(cert, request_id)
            if not TECHNICAL_CN.search(data['common_name']):
                items.append({'request_id': request_id, 'pem': data['pem_data']})
        preview.status = 'ready'
    except Exception as e:
        preview.status = 'failed'
        if isinstance(e, AdcsError):
            preview.message = str(e)
        else:
            preview.message = 'Erreur inattendue pendant la lecture (voir les logs du serveur)'
            logger.exception("Aperçu AD CS en échec")
    preview.items = items if preview.status == 'ready' else []
    # update() : sans effet si l'aperçu a été abandonné entre-temps
    AdcsPreview.objects.filter(pk=preview_id).update(
        status=preview.status, message=preview.message, items=preview.items)


def start_preview(user, username, password):
    """Démarre la lecture en arrière-plan et renvoie l'aperçu (un seul par utilisateur)."""
    AdcsPreview.objects.filter(created_by=user).delete()
    AdcsPreview.objects.filter(created_at__lt=timezone.now() - timedelta(days=1)).delete()
    preview = AdcsPreview.objects.create(created_by=user)

    def run():
        try:
            fetch_preview(preview.pk, username, password)
        finally:
            connection.close()

    # Un thread et non Celery : le mot de passe ne transite pas par Redis
    threading.Thread(target=run, daemon=True).start()
    return preview


def preview_rows(preview):
    """Lignes affichées dans l'aperçu, avec ce que l'import ferait."""
    seen = set(AdcsRequest.objects.values_list('request_id', flat=True))
    rows = []
    for item in preview.items:
        data = _parse(x509.load_pem_x509_certificate(item['pem'].encode()), item['request_id'])
        valid_until = to_date(data['valid_until'])
        existing = _find_existing(data, valid_until)
        if existing:
            action, color = 'Complète une ligne existante', 'info'
        elif item['request_id'] in seen:
            action, color = 'Supprimé ou écarté auparavant', 'secondary'
        elif _expired_long_ago(valid_until):
            action, color = 'Nouveau, archivé (expiré)', 'secondary'
        else:
            action, color = 'Nouveau', 'success'
        rows.append({
            'request_id': item['request_id'], 'common_name': data['common_name'],
            'issuer': data['issuer'], 'valid_until': valid_until,
            'days': (valid_until - timezone.now().date()).days,
            'action': action, 'color': color,
            'checked': bool(existing) or item['request_id'] not in seen,
        })
    return sorted(rows, key=lambda row: (row['valid_until'], row['request_id']))


def import_preview(preview, selected):
    """
    Importe les certificats choisis. Les autres sont notés comme écartés : la
    synchronisation automatique ne les importera pas, l'aperçu les reproposera.
    Renvoie l'AdcsSync, ou None si une synchronisation est en cours.
    """
    run = _start()
    if run is None:
        return None
    touched = []
    try:
        with transaction.atomic():
            linked = set(AdcsRequest.objects.filter(certificate__isnull=False)
                         .values_list('request_id', flat=True))
            for item in preview.items:
                request_id = item['request_id']
                if request_id in linked:  # importé entre-temps par la synchronisation
                    continue
                if request_id not in selected:
                    AdcsRequest.objects.get_or_create(request_id=request_id)
                    run.ignored += 1
                    continue
                obj, outcome = _store(x509.load_pem_x509_certificate(item['pem'].encode()), request_id)
                setattr(run, outcome, getattr(run, outcome) + 1)
                if obj:
                    touched.append(obj.pk)
            run.archived = _archive_replaced(touched)
            preview.delete()
        run.status = 'success'
        run.message = f'Import avec aperçu par {preview.created_by}'
    except Exception as e:
        run.created = run.updated = run.ignored = run.archived = 0
        run.status = 'failed'
        run.message = f"Import avec aperçu annulé, rien n'a été importé : {e}"
        logger.exception('Import AD CS avec aperçu en échec')
    run.finished_at = timezone.now()
    run.save()
    return run


def sync():
    """Lance une synchronisation. Renvoie l'AdcsSync, ou None si une autre est en cours."""
    run = _start()
    if run is None:
        return None

    touched = []
    try:
        client = AdcsClient()
        client.check()

        known = set(AdcsRequest.objects.values_list('request_id', flat=True))
        for request_id, cert in _scan(client, known):
            obj, outcome = _store(cert, request_id)
            setattr(run, outcome, getattr(run, outcome) + 1)
            if obj:
                touched.append(obj.pk)
            run.save()

        if not known and not (run.created or run.updated or run.ignored):
            raise AdcsError('Connexion réussie, mais aucun certificat lisible (voir ADCS_MAX_GAP)')
        run.status = 'success'
    except Exception as e:
        run.status = 'failed'
        run.message = str(e) if isinstance(e, AdcsError) else f'Erreur inattendue : {e}'
        logger.error('Synchronisation AD CS en échec : %s', run.message)
        raise
    finally:
        # Même après une erreur, traiter ce qui a déjà été importé
        run.archived = _archive_replaced(touched)
        run.finished_at = timezone.now()
        run.save()
    logger.info('Synchronisation AD CS : %s', run.summary)
    return run
