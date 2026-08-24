#!/usr/bin/env bash
# Configure la copie des sauvegardes hors du serveur (Backblaze B2).
#
# À lancer depuis votre poste :
#   ssh -t agmtec 'bash /home/ubuntu/wapy-platform/deploy/configurer-hors-site.sh'
#
# Les identifiants sont saisis ici, sur le serveur. Ils ne passent donc ni par
# l'historique de vos commandes, ni par un presse-papier, ni par une
# conversation — trois endroits d'où une clé finit toujours par s'échapper.
set -euo pipefail
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

CONF=/etc/wapy/rclone.conf
DEST=/etc/wapy/offsite-dest.txt
BACKUP_DIR=/home/ubuntu/wapy-backups

echo "── Copie des sauvegardes hors du serveur (Backblaze B2) ──"
echo
read -rp "Nom du bucket (ex. wapy-sauvegardes) : " bucket
read -rp "keyID                                : " keyid
read -rsp "applicationKey (saisie invisible)    : " appkey; echo
echo

[ -n "$bucket" ] && [ -n "$keyid" ] && [ -n "$appkey" ] || { echo "Champ vide — abandon."; exit 1; }

umask 077
cat > "$CONF" <<CFG
[b2]
type = b2
account = $keyid
key = $appkey
hard_delete = false
CFG
chmod 600 "$CONF"

echo "1/4  Connexion à Backblaze…"
if ! rclone --config "$CONF" lsd "b2:$bucket" >/dev/null 2>&1; then
  echo "     ÉCHEC : bucket introuvable ou identifiants refusés."
  echo "     Vérifiez le nom du bucket et que la clé lui donne bien accès."
  rm -f "$CONF"; : > "$CONF"; chmod 600 "$CONF"
  exit 1
fi
echo "     OK"

echo "2/4  Envoi d'un fichier témoin…"
temoin="$BACKUP_DIR/.temoin-hors-site"
date -Is > "$temoin"
rclone --config "$CONF" copyto "$temoin" "b2:$bucket/.temoin-hors-site" >/dev/null 2>&1
echo "     OK"

# Le point décisif : la clé ne doit PAS pouvoir supprimer. C'est ce qui protège
# les sauvegardes d'un rançongiciel — un attaquant maître du serveur ne doit pas
# pouvoir effacer les copies distantes avec les identifiants qu'il y trouvera.
echo "3/4  Vérification que la clé NE PEUT PAS supprimer…"
if rclone --config "$CONF" deletefile "b2:$bucket/.temoin-hors-site" >/dev/null 2>&1; then
  echo
  echo "     ⚠  ATTENTION : cette clé PEUT supprimer des fichiers."
  echo "     Quelqu'un qui prendrait le serveur pourrait effacer les"
  echo "     sauvegardes distantes. Recréez une clé sans « deleteFiles »"
  echo "     puis relancez ce script. La configuration reste en place en"
  echo "     attendant : mieux vaut une copie imparfaite que pas de copie."
else
  echo "     OK — la clé est en écriture seule, les copies sont protégées."
fi
rm -f "$temoin"

echo "4/4  Première copie complète…"
echo "b2:$bucket" > "$DEST"
chmod 644 "$DEST"
rclone --config "$CONF" copy "$BACKUP_DIR" "b2:$bucket" \
  --include '*.age' --transfers 2 --retries 3
date -Is > "$BACKUP_DIR/derniere-copie-distante.txt"

echo
echo "── Terminé ──"
echo "Archives présentes à distance :"
rclone --config "$CONF" ls "b2:$bucket" | awk '{printf "  %10.1f Ko  %s\n", $1/1024, $2}'
echo
echo "Pensez à régler l'expiration côté Backblaze (Lifecycle Settings) :"
echo "la clé n'a pas le droit de supprimer, le serveur ne peut donc pas"
echo "faire le ménage lui-même. 30 jours de conservation est un bon réglage."
