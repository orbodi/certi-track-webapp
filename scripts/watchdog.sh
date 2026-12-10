#!/usr/bin/env bash
# =============================================================================
#  watchdog.sh — Surveillance de CertiTrack (à lancer par cron)
# =============================================================================
#
#  1. Lance "deploy-safe.sh check" (conteneurs, worker Celery, file Redis...).
#  2. Si des services sont arrêtés ou absents : les (re)démarre avec
#     "up -d --no-recreate" (les services qui tournent ne sont pas touchés),
#     puis revérifie.
#  3. Envoie un mail via la configuration SMTP de l'application :
#       - "réparé automatiquement" si le redémarrage a suffi ;
#       - "PANNE" si le problème persiste (au plus un mail par ALERT_EVERY_MIN) ;
#       - "rétabli" quand tout redevient normal après une panne.
#  Tout est journalisé dans WATCHDOG_LOG (seulement les incidents).
#
#  Installation (root) :
#    cat > /etc/cron.d/certitrack-watchdog <<EOF
#    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
#    */15 * * * * root bash $(pwd)/scripts/watchdog.sh
#    EOF
#
#  Variables (facultatives) :
#    ALERT_TO          destinataires, séparés par des virgules
#    ALERT_EVERY_MIN   délai minimum entre deux mails de panne (défaut 60)
#    WATCHDOG_LOG      journal (défaut /var/log/certitrack-watchdog.log)
# =============================================================================

set -uo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."

ALERT_TO=${ALERT_TO:-abdourakibou.ouro-bodi@atos.ai}
ALERT_EVERY_MIN=${ALERT_EVERY_MIN:-60}
LOG=${WATCHDOG_LOG:-/var/log/certitrack-watchdog.log}
STATE_DIR=backups
STATE_DOWN="$STATE_DIR/.watchdog_down"          # présent = panne en cours
STATE_ALERT="$STATE_DIR/.watchdog_last_alert"   # date du dernier mail de panne
export WORKER_TIMEOUT=${WORKER_TIMEOUT:-30}

mkdir -p "$STATE_DIR"
exec 9>"$STATE_DIR/.watchdog.lock"
flock -n 9 || exit 0   # une exécution précédente tourne encore

if docker compose version >/dev/null 2>&1; then DC=(docker compose); else DC=(docker-compose); fi
dc() { "${DC[@]}" "$@"; }

log() { echo "$(date '+%F %T') $*" >> "$LOG"; }
strip_colors() { sed 's/\x1b\[[0-9;]*m//g'; }

run_check() { bash scripts/deploy-safe.sh check 2>&1 | strip_colors; return "${PIPESTATUS[0]}"; }

send_mail() {   # $1 = sujet, corps sur l'entrée standard
    local subject=$1 body
    body=$(cat)
    if printf '%s\n' "$body" | dc exec -T -e WD_SUBJECT="$subject" -e WD_TO="$ALERT_TO" web \
        python manage.py shell -c "
import os, sys
from django.core.mail import EmailMessage
from notifications.email_backend import get_connection
from notifications.models import EmailSettings
s = EmailSettings.get_settings()
EmailMessage(os.environ['WD_SUBJECT'], sys.stdin.read(),
             f'{s.from_name} <{s.from_email}>',
             [a.strip() for a in os.environ['WD_TO'].split(',') if a.strip()],
             connection=get_connection()).send(fail_silently=False)
" >/dev/null 2>&1; then
        log "Mail envoyé à $ALERT_TO : $subject"
    else
        log "ÉCHEC de l'envoi du mail ($subject) : conteneur web ou SMTP indisponible"
        command -v logger >/dev/null && logger -t certitrack-watchdog "$subject (mail impossible)"
    fi
}

missing_services() {
    comm -23 <(dc config --services 2>/dev/null | sort) \
             <(dc ps --services --status running 2>/dev/null | sort)
}

# --- 1. Vérification -----------------------------------------------------------
if out=$(run_check); then
    if [ -f "$STATE_DOWN" ]; then
        log "Rétabli"
        printf 'CertiTrack fonctionne de nouveau normalement (%s).\n\n%s\n' \
            "$(hostname)" "$out" | send_mail "[CertiTrack] Rétabli"
        rm -f "$STATE_DOWN" "$STATE_ALERT"
    fi
    exit 0
fi

log "Problème détecté"
first_out=$out

# --- 2. Réparation automatique des services arrêtés --------------------------
missing=$(missing_services | tr '\n' ' ' | sed 's/ *$//')
repair_msg="Aucune réparation automatique possible (tous les conteneurs tournent)."
if [ -n "${missing// /}" ]; then
    log "Services absents : $missing -> up -d --no-recreate"
    # shellcheck disable=SC2086
    up_out=$(dc up -d --no-recreate $missing 2>&1)
    repair_msg="Services redémarrés automatiquement : $missing
$up_out"
    sleep "${WATCHDOG_SETTLE:-30}"
    if out=$(run_check); then
        log "Réparé automatiquement ($missing)"
        printf '%s\n\nLe problème a été corrigé automatiquement sur %s.\n\n--- Avant ---\n%s\n\n--- Après ---\n%s\n' \
            "$repair_msg" "$(hostname)" "$first_out" "$out" \
            | send_mail "[CertiTrack] Réparé automatiquement : $missing"
        rm -f "$STATE_DOWN" "$STATE_ALERT"
        exit 0
    fi
fi

# --- 3. Panne persistante : alerte (limitée) ---------------------------------
touch "$STATE_DOWN"
now=$(date +%s)
last=$(cat "$STATE_ALERT" 2>/dev/null || echo 0)
if (( now - last >= ALERT_EVERY_MIN * 60 )); then
    printf 'Problème sur CertiTrack (%s), non résolu automatiquement.\n\n%s\n\n%s\n\nPour diagnostiquer : cd %s && bash scripts/deploy-safe.sh check\n' \
        "$(hostname)" "$repair_msg" "$out" "$(pwd)" \
        | send_mail "[CertiTrack] PANNE - intervention nécessaire"
    echo "$now" > "$STATE_ALERT"
else
    log "Panne toujours en cours (mail déjà envoyé il y a moins de ${ALERT_EVERY_MIN} min)"
fi
exit 1
