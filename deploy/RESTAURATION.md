# Restaurer une sauvegarde Wapy

Les sauvegardes sont chiffrées avec [age](https://github.com/FiloSottile/age).
Le serveur ne détient que la clé **publique** (`/etc/wapy/backup-recipient.txt`) :
il sait écrire les archives, jamais les relire. Quelqu'un qui prendrait le
contrôle du serveur repartirait donc avec des fichiers illisibles.

La contrepartie est simple et sans appel : **sans la clé privée, les sauvegardes
sont définitivement perdues.** Personne ne peut la régénérer, ni nous, ni
l'hébergeur.

## La clé privée

- Clé publique correspondante : `age1w0xjvdse24saj6zad0d7ym2rva35y28wulmset4zvkpqc5axg5nqglu23e`
- Générée le 24 août 2026, en mémoire vive du serveur, puis effacée de celui-ci.
- À conserver dans un gestionnaire de mots de passe, **et** sur un support hors
  ligne. Ne jamais la remettre sur le serveur : ce serait annuler la protection.

Pour vérifier qu'une copie de la clé est la bonne, sans divulguer son contenu :

```bash
grep -oE 'age1[a-z0-9]+' cle-privee.txt | tail -1
# doit afficher exactement la clé publique ci-dessus
```

## Restaurer la base de données

```bash
# 1. Récupérer l'archive voulue
scp agmtec:/home/ubuntu/wapy-backups/db_AAAAMMJJ_HHMMSS.sql.gz.age .

# 2. Déchiffrer puis décompresser
age -d -i cle-privee.txt db_AAAAMMJJ_HHMMSS.sql.gz.age | gunzip > wapy.sql

# 3. Réinjecter dans Postgres (ÉCRASE les données en place)
cat wapy.sql | ssh agmtec 'cd /home/ubuntu/wapy-platform/deploy && \
  docker compose exec -T postgres psql -U wapy wapy'

# 4. Effacer la copie en clair : elle contient les données de tous les clients
shred -u wapy.sql
```

## Restaurer les sessions WhatsApp

Évite de refaire scanner un QR code à chaque client après un incident. Deux
volumes distincts, parce que le pont développeurs tourne dans son propre
conteneur :

| Archive | Volume | Contenu |
|---|---|---|
| `waha_sessions_*.tgz.age` | `deploy/waha_sessions` | sessions des clients Wapy |
| `waha_pont_sessions_*.tgz.age` | `deploy/waha_pont_sessions` | sessions du pont développeurs |

```bash
age -d -i cle-privee.txt waha_sessions_AAAAMMJJ_HHMMSS.tgz.age > sessions.tgz
scp sessions.tgz agmtec:/tmp/
ssh agmtec 'cd /home/ubuntu/wapy-platform/deploy && \
  docker compose stop waha && tar xzf /tmp/sessions.tgz && \
  docker compose start waha && rm /tmp/sessions.tgz'
```

Pour le pont, remplacer `waha` par `waha-pont` et l'archive correspondante.

## La copie hors du serveur

Des archives chiffrées posées à côté des données vivantes ne protègent que des
pannes logicielles. Un incendie, une erreur chez l'hébergeur ou un rançongiciel
emporte le disque et les sauvegardes du même coup. Elles sont donc recopiées
chaque nuit vers un espace distant.

Ce qui protège ces copies n'est pas la permission de la clé, mais **Object Lock**
activé sur le bucket. L'interface de Backblaze ne permet pas de créer une clé
privée du droit de suppression ; le refus vient donc du fichier lui-même, ce qui
est plus solide : peu importe la clé employée, un fichier sous rétention ne peut
pas être détruit. Vérifié le 24 août 2026 — une suppression réelle est refusée
avec `Access Denied (401)`.

Deux pièges autour de ce réglage, tous deux rencontrés :

- **Object Lock activé sans durée de rétention ne protège rien.** Il rend le
  verrouillage possible, mais chaque fichier arrive sans protection tant
  qu'aucune rétention par défaut n'est définie sur le bucket.
- **La rétention doit égaler le délai de masquage du cycle de vie.** Si elle est
  plus courte, quelqu'un qui aurait la clé peut *masquer* les archives — une
  opération qu'Object Lock laisse passer, car elle ne détruit rien — et la règle
  de cycle de vie les supprimera dès l'expiration de la rétention, donc en
  avance. Rétention et masquage réglés sur la même durée, l'opération n'avance
  plus rien.

Le script emploie `rclone copy` et jamais `rclone sync` : `sync` efface à
distance ce qui a disparu en local, ce qui rendrait à un attaquant exactement le
pouvoir qu'on cherche à lui retirer.

Pour tester soi-même que le verrou tient, `--b2-hard-delete` est indispensable.
Sans cette option, rclone ne supprime pas — il masque — et le test conclut à une
faille qui n'existe pas :

```bash
rclone --config /etc/wapy/rclone.conf --b2-hard-delete \
  deletefile "$(cat /etc/wapy/offsite-dest.txt)/fichier-temoin"
# doit échouer : « Access Denied (401 access_denied) »
```

L'expiration des vieilles archives ne peut donc pas être faite par le serveur :
elle se règle par une **règle de cycle de vie sur le bucket**, côté hébergeur.

| Fichier | Rôle |
|---|---|
| `/etc/wapy/rclone.conf` | identifiants de l'espace distant (600, `ubuntu`) |
| `/etc/wapy/offsite-dest.txt` | destination, ex. `b2:wapy-sauvegardes` |
| `~/wapy-backups/derniere-copie-distante.txt` | horodatage de la dernière copie réussie |
| `~/wapy-backups/offsite.log` | journal des transferts |

Tant que ces deux fichiers de configuration sont vides, la copie distante est
simplement ignorée et la surveillance ne s'en plaint pas. Dès qu'ils sont
renseignés, un silence de plus de 30 h déclenche une alerte Telegram.

```bash
# Vérifier ce qui est réellement arrivé à destination
ssh agmtec 'rclone --config /etc/wapy/rclone.conf ls "$(cat /etc/wapy/offsite-dest.txt)"'
```

## Vérifier que les sauvegardes tournent

Elles se sont déjà arrêtées douze nuits d'affilée sans que personne ne le
remarque : le cron appelait un script privé de son bit d'exécution, et l'erreur
`Permission denied` ne partait que dans un fichier journal que personne ne
lisait. Deux garde-fous ont été posés depuis.

```bash
# Date de la dernière sauvegarde réussie
ssh agmtec 'cat /home/ubuntu/wapy-backups/derniere-sauvegarde.txt'

# Dernières lignes du journal
ssh agmtec 'tail -5 /home/ubuntu/wapy-backups/backup.log'
```

`uptime.sh`, lancé toutes les trois minutes, compare l'âge de ce fichier à un
seuil de 30 heures et alerte sur Telegram s'il est dépassé. Le cron appelle
désormais `/bin/bash script.sh` plutôt que le script seul, de sorte qu'un bit
d'exécution reperdu lors d'un déploiement ne puisse plus arrêter les sauvegardes.

**Limite connue :** si `uptime.sh` meurt à son tour, plus rien n'alerte. Une
vraie garantie demande un témoin *hors de la machine* (par exemple un ping
périodique vers healthchecks.io, gratuit) qui crie quand le serveur cesse de
donner signe de vie. Ce point reste à mettre en place.

## Tester une restauration

Une sauvegarde jamais restaurée n'est pas une sauvegarde. Dernier test réussi :
**24 août 2026** — déchiffrement, décompression et relecture d'un dump de
34 tables, empreinte SHA-256 identique entre le serveur et le poste local.
À refaire au moins une fois par trimestre.
