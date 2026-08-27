# HTTPS sur `wapy.51.210.108.173.sslip.io` (serveur Plesk)

Le VPS tourne sous **Plesk** : nginx (Plesk) détient les ports 80/443 et sert les
sites en prod. On **ne touche pas** aux configs Plesk. On ajoute un bloc nginx
**isolé par `server_name`** (fichier dédié dans `conf.d`), validé par `nginx -t`
avant tout reload (rollback auto sinon), et un certificat Let's Encrypt via acme.sh.

La stack Docker (postgres/waha/api/web/caddy) tourne dans `/home/ubuntu/wapy-platform/deploy`,
Caddy exposé sur **127.0.0.1:8080** uniquement. nginx proxy le domaine vers ce port.

## 1. Bloc nginx `/etc/nginx/conf.d/wapy-proxy.conf`

Important : écouter sur l'**IP spécifique** (Plesk bind nginx sur `51.210.108.173`),
sinon le bloc est masqué par le serveur par défaut de Plesk.

```nginx
server {
    listen 51.210.108.173:80;
    server_name wapy.51.210.108.173.sslip.io;
    location ^~ /.well-known/acme-challenge/ {
        root /var/www/wapy-acme;
        default_type "text/plain";
        allow all;
    }
    location / { return 301 https://$host$request_uri; }
}
server {
    listen 51.210.108.173:443 ssl;
    server_name wapy.51.210.108.173.sslip.io;
    ssl_certificate     /etc/nginx/wapy/wapy.crt;
    ssl_certificate_key /etc/nginx/wapy/wapy.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

`sudo nginx -t && sudo systemctl reload nginx`

## 2. Certificat Let's Encrypt (acme.sh, mode webroot)

```bash
curl https://get.acme.sh | sh -s email=login@lannkin.com
/root/.acme.sh/acme.sh --server letsencrypt \
  --issue -d wapy.51.210.108.173.sslip.io -w /var/www/wapy-acme
/root/.acme.sh/acme.sh --install-cert -d wapy.51.210.108.173.sslip.io \
  --key-file /etc/nginx/wapy/wapy.key \
  --fullchain-file /etc/nginx/wapy/wapy.crt \
  --reloadcmd "systemctl reload nginx"
```

Renouvellement automatique : cron acme.sh (`--cron`, 4×/jour) recharge nginx.

## 3. Refuser les domaines inconnus (`00-refus-domaines-inconnus.conf`)

Isoler un bloc par `server_name` ne suffit pas. **Quand aucun bloc n'est marqué
`default_server`, nginx promeut d'office le premier bloc rencontré pour une
adresse d'écoute** — ici celui de Wapy. Conséquence : n'importe quel domaine
pointé vers cette machine sans y être configuré affichait le site Wapy.

C'est arrivé le 24 août 2026 avec `camaras-inspeccion.com`, un domaine d'AGM TEC
dont le DNS pointe ici mais qui n'a jamais eu de site sur cette machine. Un tiers
l'a ouvert, y a trouvé Wapy, et a demandé si le serveur avait été piraté. Le
certificat présenté était celui de `wapy.pro`, ce qui aggravait l'impression.

Ce n'était pas une intrusion, mais le problème est réel : sur un serveur qui ne
nous appartient pas, notre produit interceptait les domaines de son propriétaire.
N'importe qui peut d'ailleurs pointer un domaine vers cette IP.

```nginx
server {
    listen 51.210.108.173:80 default_server;
    listen [2001:41d0:305:2100::2955]:80 default_server;
    server_name _;
    return 404;
}
server {
    listen 51.210.108.173:443 ssl default_server;
    listen [2001:41d0:305:2100::2955]:443 ssl default_server;
    server_name _;
    ssl_reject_handshake on;   # nginx >= 1.19.4
}
```

Trois points qui comptent :

- **Les deux familles d'adresses.** nginx écoute en IPv4 *et* en IPv6 ; ne couvrir
  que l'IPv4 laisserait passer les visiteurs modernes, qui préfèrent l'IPv6.
- **`ssl_reject_handshake` plutôt qu'un `return 404` en HTTPS.** Répondre en HTTPS
  imposerait de présenter un certificat — celui de `wapy.pro` — à un domaine tiers.
  Le rejet coupe la poignée de main : rien n'est divulgué.
- **Les vhosts Plesk ne sont pas touchés.** Ils déclarent un `server_name`
  explicite, qui l'emporte toujours sur le bloc par défaut. Vérifié après
  rechargement : `camera-inspection.com`, `preprod.agm-tec.com`, `leadkly` et
  `alloartisan` répondent comme avant.

Avant toute modification : `sudo cp -a /etc/nginx/conf.d /root/nginx-conf.d.avant-<date>`,
puis `nginx -t` et **reload** (jamais `restart`) — une configuration refusée laisse
l'ancienne en service et les sites d'AGM TEC en ligne.

## 4. Sécurité

Le port 8080 n'est **pas** exposé publiquement (Caddy bind `127.0.0.1:8080`), donc
l'app n'est accessible qu'en HTTPS via le domaine. Les scripts de mise en place
(`wapy_https_1.sh`, `wapy_https_2.sh`) valident `nginx -t` et rollback en cas d'erreur.
