#!/usr/bin/env bash
# Surveillance Wapy -> alerte Telegram UNIQUEMENT au changement d'état.
# Deux choses sont surveillées :
#   1. l'API répond-elle (pas juste le site statique) ;
#   2. les sauvegardes tournent-elles encore.
# Lancé par cron toutes les ~3 min.
# Secrets (TG_TOKEN / TG_CHAT) dans deploy/.uptime_env (hors dépôt Git).
set -uo pipefail
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

DIR="/home/ubuntu/wapy-platform/deploy"
ETATS="/home/ubuntu/wapy-backups"
STATE_FILE="$ETATS/uptime.state"
SAUVE_STATE="$ETATS/sauvegarde.state"
SAUVE_COEUR="$ETATS/derniere-sauvegarde.txt"
SEUIL_SAUVEGARDE_H=30            # le cron tourne à 3 h : 30 h tolèrent un décalage
URL="https://wapy.pro/api/widget/config?k=ping"  # exerce l'API
[ -f "$DIR/.uptime_env" ] && . "$DIR/.uptime_env"
: "${TG_TOKEN:=}" "${TG_CHAT:=}"

send() {
  [ -z "$TG_TOKEN" ] && return 0
  curl -s --max-time 15 "https://api.telegram.org/bot$TG_TOKEN/sendMessage" \
    -d chat_id="$TG_CHAT" --data-urlencode text="$1" >/dev/null 2>&1 || true
}

# --- 1) L'API répond-elle ? ---------------------------------------------
code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 "$URL" 2>/dev/null || echo 000)"
now="down"; [ "$code" = "200" ] && now="up"
prev="$(cat "$STATE_FILE" 2>/dev/null || echo up)"

if [ "$now" != "$prev" ]; then
  if [ "$now" = "up" ]; then
    send "✅ Wapy est de nouveau EN LIGNE (HTTP $code)."
  else
    send "🚨 Wapy est HORS LIGNE (HTTP $code). À vérifier sur le serveur."
  fi
  echo "$now" > "$STATE_FILE"
fi

# --- 2) Les sauvegardes tournent-elles encore ? --------------------------
# Une sauvegarde qui s'arrête ne fait aucun bruit : il ne se passe simplement
# plus rien. En août 2026, douze nuits d'échec sont passées inaperçues parce que
# le cron appelait un script privé de son bit d'exécution. On surveille donc
# l'âge du battement de cœur écrit par backup.sh à chaque succès.
if [ -f "$SAUVE_COEUR" ]; then
  age_h=$(( ( $(date +%s) - $(date -r "$SAUVE_COEUR" +%s) ) / 3600 ))
else
  age_h=999
fi
sauve_now="ok"; [ "$age_h" -ge "$SEUIL_SAUVEGARDE_H" ] && sauve_now="perimee"
sauve_prev="$(cat "$SAUVE_STATE" 2>/dev/null || echo ok)"

if [ "$sauve_now" != "$sauve_prev" ]; then
  if [ "$sauve_now" = "perimee" ]; then
    send "🚨 Wapy : aucune sauvegarde réussie depuis ${age_h} h. Voir /home/ubuntu/wapy-backups/backup.log."
  else
    send "✅ Wapy : les sauvegardes ont repris."
  fi
  echo "$sauve_now" > "$SAUVE_STATE"
fi
