#!/usr/bin/env bash
# =============================================================================
#  deploy-safe.sh — Déploiement CertiTrack sans perte de configuration
# =============================================================================
#
#  Usage (depuis la racine du projet, sur le serveur) :
#
#    ./scripts/deploy-safe.sh deploy  [--no-pull] [--no-restore-config] [--force] [--yes]
#    ./scripts/deploy-safe.sh check
#    ./scripts/deploy-safe.sh backup
#    ./scripts/deploy-safe.sh rollback <dossier_sauvegarde> [--restore-db] [--yes]
#
#  deploy   : sauvegarde -> git pull -> build -> up -d (sans "down") -> migrate
#             -> remise en place de la config (règles, planifications, destinataires)
#             -> vérifications. En cas d'échec, affiche la commande de retour arrière.
#  check    : vérifications seules (conteneurs, worker, file Redis, Beat, config).
#             Code de sortie non nul en cas de problème : utilisable dans un cron.
#  backup   : sauvegarde seule (base complète + config + commit git).
#  rollback : revient au commit de la sauvegarde, reconstruit, remet la config.
#             --restore-db restaure aussi la base complète (perte des données
#             saisies depuis la sauvegarde).
#
#  Pourquoi remettre la config ? Au démarrage du conteneur web, docker-entrypoint.sh
#  lance init_celery_schedules (réactive les tâches et remet leurs horaires) et
#  init_notification_rules --email admin@example.com (écrase les destinataires
#  par défaut). Le script restaure l'état d'avant le déploiement.
#  --no-restore-config désactive cette restauration (le diff reste affiché).
#
#  Les sauvegardes vont dans ./backups/<date>/ (ignoré par git, droits 700 :
#  elles contiennent le mot de passe SMTP). Les KEEP_BACKUPS plus récentes
#  sont conservées (10 par défaut).
# =============================================================================

set -Eeuo pipefail

# --- Paramètres --------------------------------------------------------------
cd "$(dirname "$(readlink -f "$0")")/.."
PROJECT_DIR=$(pwd)
BACKUP_ROOT="$PROJECT_DIR/backups"
CONTAINER_APP_DIR=/app                 # montage ".:/app" du docker-compose.yml
KEEP_BACKUPS=${KEEP_BACKUPS:-10}
WEB_TIMEOUT=${WEB_TIMEOUT:-300}        # secondes d'attente max du conteneur web
WORKER_TIMEOUT=${WORKER_TIMEOUT:-120}  # secondes d'attente max du worker Celery
QUEUE_WARN=${QUEUE_WARN:-20}           # alerte si plus de N tâches en attente
DB_USER=${DB_USER:-certitrack_user}
DB_NAME=${DB_NAME:-certitrack}
DB_PORT=${DB_PORT:-5444}

# --- Affichage ---------------------------------------------------------------
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
info()    { echo -e "${BLUE}[INFO]${NC} $*"; }
ok()      { echo -e "${GREEN}[OK]${NC} $*"; }
warn()    { echo -e "${YELLOW}[ATTENTION]${NC} $*"; }
err()     { echo -e "${RED}[ERREUR]${NC} $*" >&2; }
die()     { err "$*"; exit 1; }
step()    { CURRENT_STEP="$*"; echo; echo -e "${BLUE}==== $* ====${NC}"; }
CURRENT_STEP="initialisation"
BACKUP_DIR=""
DEPLOY_IN_PROGRESS=0

# En cas d'arrêt pendant un déploiement (commande en échec ou die), afficher
# l'étape fautive et la commande de retour arrière.
on_exit() {
    local rc=$?
    if (( rc != 0 && DEPLOY_IN_PROGRESS )); then
        err "Échec pendant l'étape : $CURRENT_STEP"
        print_rollback_hint
    fi
}
trap on_exit EXIT

# --- Docker Compose ----------------------------------------------------------
DC=()
init_docker() {
    if docker compose version >/dev/null 2>&1; then
        DC=(docker compose)
    elif command -v docker-compose >/dev/null 2>&1; then
        DC=(docker-compose)
    else
        die "Docker Compose introuvable"
    fi
    [ -f docker-compose.yml ] || die "docker-compose.yml introuvable dans $PROJECT_DIR"
}
dc()     { "${DC[@]}" "$@"; }
manage() { dc exec -T web python manage.py "$@"; }

# Résumé lisible de la configuration de notification (sert au diff avant/après).
read -r -d '' PY_CONFIG_SUMMARY <<'PY' || true
from notifications.models import NotificationRule, EmailSettings
from django_celery_beat.models import PeriodicTask
s = EmailSettings.get_settings()
print('NOTIFICATIONS', 'activees' if s.enable_notifications else 'DESACTIVEES')
for e in sorted(x.strip() for x in s.default_recipients.splitlines() if x.strip()):
    print('DESTINATAIRE_DEFAUT', e)
for r in NotificationRule.objects.order_by('name'):
    print('REGLE', 'ACTIVE' if r.is_active else 'inactive', '|', r.days_before_expiration, 'j |', r.name, '|', ', '.join(r.get_recipients_list()))
for t in PeriodicTask.objects.order_by('name'):
    print('TACHE', 'ACTIVE' if t.enabled else 'inactive', '|', t.crontab or t.interval or t.clocked or t.solar, '|', t.name, '|', t.task, t.args)
PY

read -r -d '' PY_WEB_READY <<'PY' || true
import sys, urllib.request, urllib.error
try:
    urllib.request.urlopen("http://127.0.0.1:8002/", timeout=5)
except urllib.error.HTTPError as e:
    sys.exit(0 if e.code < 500 else 1)
except Exception:
    sys.exit(1)
PY

config_summary() { manage shell -c "$PY_CONFIG_SUMMARY"; }

confirm() {
    [ "${ASSUME_YES:-0}" = 1 ] && return 0
    local answer
    read -r -p "$1 Taper 'oui' pour continuer : " answer
    [ "$answer" = "oui" ] || die "Annulé."
}

# --- Briques -----------------------------------------------------------------
do_backup() {
    step "Sauvegarde"
    local ts
    ts=$(date +%Y%m%d-%H%M%S)
    BACKUP_DIR="$BACKUP_ROOT/$ts"
    mkdir -p "$BACKUP_DIR"
    chmod 700 "$BACKUP_ROOT" "$BACKUP_DIR"

    if git rev-parse --git-dir >/dev/null 2>&1; then
        git rev-parse HEAD > "$BACKUP_DIR/commit.txt"
        info "Commit actuel : $(git log -1 --oneline)"
    fi

    info "Dump de la base PostgreSQL..."
    dc exec -T db pg_dump -U "$DB_USER" -p "$DB_PORT" -Fc "$DB_NAME" > "$BACKUP_DIR/db.dump"
    [ -s "$BACKUP_DIR/db.dump" ] || die "Le dump de la base est vide"

    info "Export de la configuration (planifications, règles, paramètres email)..."
    manage dumpdata django_celery_beat notifications.notificationrule notifications.emailsettings \
        --indent 2 -o "$CONTAINER_APP_DIR/backups/$ts/config.json"
    [ -s "$BACKUP_DIR/config.json" ] || die "L'export de la configuration est vide (montage /app ?)"
    config_summary > "$BACKUP_DIR/config_avant.txt"
    chmod 600 "$BACKUP_DIR"/*

    echo "$BACKUP_DIR" > "$BACKUP_ROOT/LATEST"
    ok "Sauvegarde : $BACKUP_DIR ($(du -sh "$BACKUP_DIR" | cut -f1))"
}

wait_web() {
    step "Attente du conteneur web (initialisation de l'entrypoint)"
    local waited=0
    until dc exec -T web python -c "$PY_WEB_READY" >/dev/null 2>&1; do
        (( waited >= WEB_TIMEOUT )) && die "Le web ne répond pas après ${WEB_TIMEOUT}s (docker compose logs web)"
        sleep 5; waited=$((waited + 5))
    done
    ok "Web opérationnel (${waited}s)"
}

wait_worker() {
    local waited=0
    until dc exec -T celery celery -A config inspect ping --timeout 5 >/dev/null 2>&1; do
        (( waited >= WORKER_TIMEOUT )) && return 1
        sleep 5; waited=$((waited + 5))
    done
    return 0
}

restore_config() {
    local dir=$1
    step "Remise en place de la configuration de la sauvegarde"
    if manage loaddata "$CONTAINER_APP_DIR/backups/$(basename "$dir")/config.json"; then
        # Prévenir Celery Beat que les planifications ont changé
        manage shell -c "from django_celery_beat.models import PeriodicTasks; PeriodicTasks.update_changed()" >/dev/null
        ok "Configuration restaurée"
    else
        warn "Échec de la restauration de la configuration (schéma modifié par une migration ?)"
        warn "Vérifier le diff ci-dessous et corriger à la main via l'interface."
    fi
}

show_config_diff() {
    local dir=$1
    config_summary > "$dir/config_apres.txt"
    chmod 600 "$dir/config_apres.txt"
    if diff -u "$dir/config_avant.txt" "$dir/config_apres.txt" > "$dir/config_diff.txt"; then
        ok "Configuration identique à celle d'avant le déploiement"
    else
        warn "La configuration diffère de celle d'avant le déploiement :"
        sed -n '3,$p' "$dir/config_diff.txt" | grep -E '^[+-]' || true
    fi
}

prune_backups() {
    local old
    old=$(find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -name '2*' | sort -r | tail -n +"$((KEEP_BACKUPS + 1))")
    if [ -n "$old" ]; then
        echo "$old" | xargs rm -rf
        info "Anciennes sauvegardes supprimées : $(echo "$old" | wc -l)"
    fi
}

ensure_gitignore() {
    if [ -f .gitignore ] && ! grep -qxF 'backups/' .gitignore; then
        printf '\n# Sauvegardes de deploy-safe.sh (contiennent des secrets)\nbackups/\n' >> .gitignore
        info "backups/ ajouté au .gitignore"
    fi
}

# --- Vérifications -----------------------------------------------------------
do_check() {
    step "Vérifications"
    local problems=0

    # 1. Tous les services du docker-compose tournent
    local expected running missing
    expected=$(dc config --services | sort)
    running=$(dc ps --services --status running 2>/dev/null | sort || true)
    missing=$(comm -23 <(echo "$expected") <(echo "$running"))
    if [ -n "$missing" ]; then
        err "Service(s) arrêté(s) ou absent(s) : $(echo "$missing" | tr '\n' ' ')"
        err "  -> relancer avec : ${DC[*]} up -d $(echo "$missing" | tr '\n' ' ')"
        problems=$((problems + 1))
    else
        ok "Services en marche : $(echo "$running" | tr '\n' ' ')"
    fi

    # 2. Le worker Celery répond
    if echo "$running" | grep -qx celery && wait_worker; then
        ok "Worker Celery : répond au ping"
    else
        err "Worker Celery : aucune réponse"
        problems=$((problems + 1))
    fi

    # 3. File d'attente Redis
    local queue
    queue=$(dc exec -T redis redis-cli llen celery 2>/dev/null | tr -dc '0-9' || true)
    if [ -z "$queue" ]; then
        err "Redis : impossible de lire la file 'celery'"
        problems=$((problems + 1))
    elif (( queue > QUEUE_WARN )); then
        err "File Celery : $queue tâche(s) en attente (le worker ne suit pas ?)"
        problems=$((problems + 1))
    else
        ok "File Celery : $queue tâche(s) en attente"
    fi

    # 4. Celery Beat envoie des tâches (au moins une sur 25 h)
    local sent
    sent=$(dc logs --since 25h celery-beat 2>/dev/null | grep -c "Sending due task" || true)
    if (( sent > 0 )); then
        ok "Celery Beat : $sent tâche(s) envoyée(s) sur les dernières 25 h"
    else
        warn "Celery Beat : aucune tâche envoyée sur 25 h (normal juste après un redémarrage)"
    fi

    # 5. Configuration actuelle
    echo
    info "Configuration actuelle :"
    config_summary | sed 's/^/    /' || { err "Lecture de la configuration impossible"; problems=$((problems + 1)); }

    # 6. Ce que les règles enverraient aujourd'hui
    echo
    info "Simulation des règles (aucun envoi) :"
    manage check_expirations --dry-run | sed 's/^/    /' || { err "check_expirations a échoué"; problems=$((problems + 1)); }

    echo
    if (( problems > 0 )); then
        err "$problems problème(s) détecté(s)"
        return 1
    fi
    ok "Tout est en ordre"
}

# --- Commandes ---------------------------------------------------------------
cmd_deploy() {
    local pull=1 restore=1 force=0
    for arg in "$@"; do
        case $arg in
            --no-pull) pull=0 ;;
            --no-restore-config) restore=0 ;;
            --force) force=1 ;;
            --yes) ASSUME_YES=1 ;;
            *) die "Option inconnue : $arg" ;;
        esac
    done

    step "Contrôles préalables"
    git rev-parse --git-dir >/dev/null 2>&1 || die "Ce dossier n'est pas un dépôt git"
    # core.fileMode=false : un simple chmod (droits d'exécution) n'est pas une modification
    local dirty
    dirty=$(git -c core.fileMode=false status --porcelain --untracked-files=no)
    if [ -n "$dirty" ] && (( pull == 0 )); then
        warn "Fichiers modifiés localement : ils sont déployés tels quels (--no-pull)"
    elif [ -n "$dirty" ] && (( force == 0 )); then
        git -c core.fileMode=false status --short --untracked-files=no
        echo
        echo "  Pour voir la nature des changements (droits, fins de ligne ou vrai contenu) :"
        echo "    git diff --stat        # tout"
        echo "    git diff -w --stat     # en ignorant espaces et fins de ligne"
        die "Fichiers modifiés localement sur le serveur. Les committer/annuler, ou relancer avec --force."
    fi
    ensure_gitignore
    ok "Branche $(git rev-parse --abbrev-ref HEAD)"

    DEPLOY_IN_PROGRESS=1
    do_backup
    local old_commit
    old_commit=$(cat "$BACKUP_DIR/commit.txt")

    if (( pull )); then
        step "Récupération du code (git pull --ff-only)"
        git pull --ff-only
        if [ "$(git rev-parse HEAD)" = "$old_commit" ]; then
            info "Aucun nouveau commit"
        else
            info "Nouveaux commits :"
            git log --oneline "$old_commit..HEAD" | sed 's/^/    /'
        fi
    fi

    step "Construction des images"
    dc build

    step "Redémarrage des services (sans 'down')"
    dc up -d

    wait_web

    step "Migrations"
    manage migrate --noinput
    if manage showmigrations --plan | grep -q '\[ \]'; then
        die "Des migrations restent non appliquées"
    fi
    ok "Base à jour"

    if (( restore )); then
        restore_config "$BACKUP_DIR"
    else
        warn "Configuration non restaurée (--no-restore-config)"
    fi
    show_config_diff "$BACKUP_DIR"

    step "Attente du worker Celery"
    wait_worker && ok "Worker prêt" || warn "Le worker ne répond pas encore"

    DEPLOY_IN_PROGRESS=0
    prune_backups
    if do_check; then
        echo
        ok "Déploiement terminé. Sauvegarde : $BACKUP_DIR"
    else
        echo
        warn "Déploiement terminé avec des problèmes (voir ci-dessus)."
        print_rollback_hint
        exit 1
    fi
}

print_rollback_hint() {
    [ -n "$BACKUP_DIR" ] && [ -f "$BACKUP_DIR/config.json" ] || return 0
    echo
    warn "Pour revenir à l'état d'avant le déploiement :"
    echo "    ./scripts/deploy-safe.sh rollback $BACKUP_DIR"
    echo "    (ajouter --restore-db si une migration a cassé la base ;"
    echo "     les données saisies depuis la sauvegarde seront perdues)"
}

cmd_rollback() {
    local dir="${1:-}" restore_db=0
    [ -n "$dir" ] || die "Usage : $0 rollback <dossier_sauvegarde> [--restore-db] [--yes]"
    shift
    for arg in "$@"; do
        case $arg in
            --restore-db) restore_db=1 ;;
            --yes) ASSUME_YES=1 ;;
            *) die "Option inconnue : $arg" ;;
        esac
    done
    dir=$(readlink -f "$dir")
    [ -f "$dir/config.json" ] || die "Sauvegarde invalide : $dir/config.json introuvable"
    [ "$(dirname "$dir")" = "$BACKUP_ROOT" ] || die "La sauvegarde doit être dans $BACKUP_ROOT"

    local commit=""
    [ -f "$dir/commit.txt" ] && commit=$(cat "$dir/commit.txt")

    step "Retour arrière vers $(basename "$dir")"
    if [ -n "$commit" ] && [ "$(git rev-parse HEAD)" != "$commit" ]; then
        echo "  - Code remis au commit : $(git log -1 --oneline "$commit")"
    else
        echo "  - Code : inchangé (déjà au commit de la sauvegarde)"
    fi
    echo "  - Configuration de notification remise à son état sauvegardé"
    (( restore_db )) && echo -e "  - ${RED}Base de données ENTIÈREMENT restaurée : tout ce qui a été saisi depuis la sauvegarde sera perdu${NC}"
    confirm "Confirmer le retour arrière ?"

    if [ -n "$commit" ] && [ "$(git rev-parse HEAD)" != "$commit" ]; then
        if [ -n "$(git -c core.fileMode=false status --porcelain --untracked-files=no)" ]; then
            git -c core.fileMode=false status --short --untracked-files=no
            die "Fichiers modifiés localement : le retour du code (git reset --hard) les effacerait. Les sauvegarder/committer d'abord."
        fi
        step "Code : git reset --hard $commit"
        git reset --hard "$commit"
    fi

    step "Construction des images"
    dc build

    if (( restore_db )); then
        step "Restauration complète de la base"
        dc stop web celery celery-beat
        dc exec -T db pg_restore -U "$DB_USER" -p "$DB_PORT" -d "$DB_NAME" \
            --clean --if-exists --no-owner < "$dir/db.dump"
        ok "Base restaurée"
    fi

    step "Redémarrage des services"
    dc up -d
    wait_web
    restore_config "$dir"
    step "Attente du worker Celery"
    wait_worker && ok "Worker prêt" || warn "Le worker ne répond pas encore"
    do_check
}

usage() {
    sed -n '6,31p' "$0" | sed -e 's/^#$//' -e 's/^#  \{0,1\}//'
}

main() {
    local cmd="${1:-}"
    [ $# -gt 0 ] && shift
    case "$cmd" in
        deploy|check|backup|rollback) init_docker ;;
    esac
    case "$cmd" in
        deploy)   cmd_deploy "$@" ;;
        check)    do_check ;;
        backup)   ensure_gitignore; do_backup; prune_backups ;;
        rollback) cmd_rollback "$@" ;;
        -h|--help|help|"") usage ;;
        *) usage; exit 1 ;;
    esac
}

main "$@"
