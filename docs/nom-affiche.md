# Le nom vu par le destinataire

## Le problème

Un client de l'établissement reçoit un message de Wapy et voit `+229 96 42 34 72`
au lieu de `FRATERNEL PLOMBERIE BTP`. Constaté le 14/09/2026 sur les deux
sessions actives : le profil WhatsApp de `t2` s'appelait `Yop` alors que
l'établissement s'appelle `Unico`, celui de `t12` s'appelait `Fraternel`.

La cause : rien ne poussait le nom de l'établissement vers WhatsApp. Le compte
lié garde le nom personnel du téléphone qui a scanné le QR code.

## Ce que la correction fait

`wa.definir_nom_profil(tenant)` écrit `Tenant.name` dans le profil WhatsApp de
la session (`PUT /api/{session}/profile/name`). Elle est appelée :

- à la transition vers `WORKING` poussée par WAHA sur le webhook ;
- à la même transition détectée par `GET /api/wa/status`, que sonde le tableau
  de bord — ce second point rattrape un changement de raison sociale.

Elle compare avant d'écrire : la transition se rejoue à chaque reconnexion, et
réécrire le profil à chaque fois exposerait le compte pour rien.

## Ce que la correction ne fait pas

Elle fixe le **pushName**. Cela suffit pour les notifications et pour l'affichage
dans les groupes. **Cela ne suffit pas** pour qu'un inconnu voie la raison
sociale en tête de conversation.

Trois cas, du plus favorable au moins favorable :

| Situation du destinataire | Ce qu'il voit |
|---|---|
| Il a enregistré le numéro | Le nom qu'il a lui-même saisi. Rien ne peut changer cela. |
| Numéro inconnu, compte lié **WhatsApp Business** | La raison sociale, avec la mention « compte professionnel ». |
| Numéro inconnu, compte lié **WhatsApp personnel** | Le numéro. Le pushName n'apparaît qu'en notification. |

**Conséquence opérationnelle :** pour que le nom de l'entreprise s'affiche
réellement à un prospect, le client doit lier un compte **WhatsApp Business**,
pas un WhatsApp personnel. C'est gratuit et l'application se télécharge
séparément ; la migration conserve l'historique et le numéro. Ce point doit
figurer dans le parcours de connexion, sinon la correction ci-dessus paraîtra
sans effet.

## Limite de longueur

WhatsApp refuse au-delà de 25 caractères (`NOM_PROFIL_MAX`). Un nom plus long
est tronqué plutôt que rejeté : mieux vaut un nom coupé qu'un numéro nu.
