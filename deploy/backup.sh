#!/usr/bin/env bash
# Sauvegarde quotidienne Wapy : base Postgres + sessions WhatsApp (WAHA).
#
# Tout est chiffré avec age. Le serveur ne détient que la clé PUBLIQUE : il sait
# écrire les archives, jamais les relire. Une machine compromise ne livre donc
# pas les données de nos clients. Le déchiffrement exige la clé privée, gardée
# hors ligne par l'exploitant — voir deploy/RESTAURATION.md.
#
# Conserve les KEEP_DAYS derniers jours. Prévu pour être lancé par cron.
set -euo pipefail
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

DEPLOY_DIR="/home/ubuntu/wapy-platform/deploy"
BACKUP_DIR="/home/ubuntu/wapy-backups"
RECIPIENT="/etc/wapy/backup-recipient.txt"
RCLONE_CONF="/etc/wapy/rclone.conf"      # identifiants de l'espace distant
DEST_FILE="/etc/wapy/offsite-dest.txt"   # ex. « b2:wapy-sauvegardes »
KEEP_DAYS=7
STAMP="$(date +%Y%m%d_%H%M%S)"

mkdir -p "$BACKUP_DIR"
cd "$DEPLOY_DIR"

# Sans clé publique, on refuse de tourner. Écrire les dumps en clair « pour
# dépanner » recréerait exactement le risque que ce chiffrement supprime, et
# le ferait en silence. L'échec est visible : uptime.sh surveille la fraîcheur
# des sauvegardes et alerte sur Telegram.
if [ ! -s "$RECIPIENT" ]; then
  echo "$(date -Is) ECHEC : clé publique absente ($RECIPIENT) — rien n'a été sauvegardé" >&2
  exit 1
fi

# Une archive en cours d'écriture porte un nom que la purge ignore. Un arrêt en
# cours de route ne peut donc jamais laisser un fichier tronqué se faire passer
# pour une sauvegarde valide.
trap 'rm -f "$BACKUP_DIR"/.en-cours_*' EXIT

# 1) Base de données (dump SQL, compressé puis chiffré à la volée : le contenu
#    en clair ne touche jamais le disque)
#    « </dev/null » n'est pas décoratif : docker compose exec lit l'entrée
#    standard et avalerait ce qui suit si le script était lui-même alimenté par
#    un tube ou un heredoc. Sous cron l'entrée est vide, mais un lancement à la
#    main verrait la suite du script disparaître sans le moindre message.
tmp="$BACKUP_DIR/.en-cours_db_$STAMP"
docker compose exec -T postgres pg_dump -U wapy wapy </dev/null | gzip | age -R "$RECIPIENT" > "$tmp"
mv "$tmp" "$BACKUP_DIR/db_$STAMP.sql.gz.age"

# 2) Sessions WhatsApp — évite de re-scanner tous les QR après un incident.
#    Le pont développeurs tourne dans son propre conteneur, donc sur son propre
#    volume : l'oublier laisserait les comptes développeurs sans filet.
for vol in waha_sessions waha_pont_sessions; do
  [ -d "$DEPLOY_DIR/$vol" ] || continue
  tmp="$BACKUP_DIR/.en-cours_${vol}_$STAMP"

  # tar sort en code 1 quand un fichier bouge pendant la lecture. WAHA écrit en
  # continu, c'est donc attendu et sans gravité ; seul un code >= 2 est une
  # vraie panne. Sans cette nuance, « set -e » ferait échouer la sauvegarde
  # presque toutes les nuits.
  set +e
  tar czf - --warning=no-file-changed -C "$DEPLOY_DIR" "$vol" | age -R "$RECIPIENT" > "$tmp"
  etats=("${PIPESTATUS[@]}")
  set -e
  if [ "${etats[0]}" -ge 2 ] || [ "${etats[1]}" -ne 0 ]; then
    echo "$(date -Is) ECHEC archivage $vol (tar=${etats[0]} age=${etats[1]})" >&2
    exit 1
  fi
  mv "$tmp" "$BACKUP_DIR/${vol}_$STAMP.tgz.age"
done

# 3) Copie hors du serveur.
#    Les archives locales ne protègent que des pannes logicielles : un incendie,
#    une erreur chez l'hébergeur ou un rançongiciel emporte le disque et les
#    sauvegardes avec lui. La clé utilisée ici n'a volontairement PAS le droit
#    de suppression : quelqu'un qui prendrait le contrôle du serveur pourrait
#    détruire les données locales, mais ni lire ni effacer les copies distantes.
#    L'expiration des vieilles archives est donc réglée côté hébergeur, par une
#    règle de cycle de vie sur le bucket — pas ici.
if [ -s "$DEST_FILE" ] && [ -s "$RCLONE_CONF" ]; then
  dest="$(head -1 "$DEST_FILE")"
  # « copy » et non « sync » : sync efface à distance ce qui a disparu en local.
  # Ce serait rendre à un attaquant exactement le pouvoir qu'on vient de lui
  # retirer — il lui suffirait de vider le dossier local.
  if rclone --config "$RCLONE_CONF" copy "$BACKUP_DIR" "$dest" \
       --include '*.age' --transfers 2 --retries 3 >>"$BACKUP_DIR/offsite.log" 2>&1; then
    date -Is > "$BACKUP_DIR/derniere-copie-distante.txt"
  else
    echo "$(date -Is) ECHEC de la copie hors-site vers $dest — voir offsite.log" >&2
  fi
fi

# 4) Purge des sauvegardes locales plus vieilles que KEEP_DAYS jours
find "$BACKUP_DIR" -maxdepth 1 -type f \( -name 'db_*' -o -name 'waha*' \) \
  -mtime "+$KEEP_DAYS" -delete

# 5) Battement de cœur. C'est ce fichier que la surveillance interroge pour
#    savoir si les sauvegardes tournent encore. Sans lui, douze nuits d'échec
#    consécutives ont pu passer inaperçues en août 2026 : le cron appelait un
#    script sans bit d'exécution, et personne ne voyait le « Permission denied ».
date -Is > "$BACKUP_DIR/derniere-sauvegarde.txt"

echo "$(date -Is) backup OK -> db_$STAMP.sql.gz.age (+ sessions chiffrées)"
