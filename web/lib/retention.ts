/**
 * Durée de conservation des conversations, en jours.
 *
 * Doit rester égale à RETENTION_CONVERSATIONS_JOURS_DEFAUT (saas/health.py), que
 * la purge horaire applique vraiment. Un test Python verrouille l'égalité : une
 * durée changée dans le code sans l'être ici laisserait sur /confidentialite un
 * engagement que le produit ne tient pas.
 *
 * Elle vit dans lib/ et non dans la page : un fichier de page Next.js n'a le
 * droit d'exporter que `default` et `metadata`.
 */
export const RETENTION_CONVERSATIONS_JOURS = 365;
