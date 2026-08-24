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
