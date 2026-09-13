/**
 * Logique de connexion partagée par /login, /developpeurs, /reinitialiser et
 * /connexion-google, sortie des pages pour être testée sans navigateur.
 *
 * Deux espaces coexistent : « etablissement » (tableau de bord) et « pont »
 * (console développeurs). Ils ont chacun leur jeton, leur clé de stockage et
 * leur page d'entrée. Tout ce qui décide « où va cette personne » est ici.
 */
export type Espace = "etablissement" | "pont";

export type Session = { espace: Espace; token: string };

export const DESTINATION: Record<Espace, string> = {
  etablissement: "/dashboard",
  pont: "/developpeurs/console",
};

export function espaceValide(v: unknown): Espace {
  return v === "pont" ? "pont" : "etablissement";
}

/** Où envoyer une session fraîchement ouverte. */
export function destination(espace: Espace): string {
  return DESTINATION[espace];
}

export type Tentatives = {
  etablissement: (email: string, mdp: string) => Promise<{ token: string }>;
  pont: (email: string, mdp: string) => Promise<{ token: string }>;
};

/**
 * Essaie l'espace demandé, puis l'autre. Un développeur qui se connecte sur
 * /login avec son compte de pont, ou un propriétaire sur /developpeurs, a de
 * bons identifiants : on ne lui dit « invalides » qu'après avoir tout essayé.
 * L'erreur renvoyée est celle du premier essai : c'est l'espace qu'il visait.
 */
export async function seConnecter(
  email: string,
  mdp: string,
  tentatives: Tentatives,
  dAbord: Espace = "etablissement",
): Promise<Session> {
  const ordre: Espace[] = dAbord === "pont" ? ["pont", "etablissement"] : ["etablissement", "pont"];
  let premiere: unknown = null;
  for (const espace of ordre) {
    try {
      const r = await tentatives[espace](email, mdp);
      return { espace, token: r.token };
    } catch (e) {
      // Une borne de débit (429) vaut pour les deux espaces : inutile d'insister.
      if (premiere === null) premiere = e;
      if (e instanceof Error && /Réessayez dans/.test(e.message)) throw e;
    }
  }
  throw premiere instanceof Error ? premiere : new Error("Identifiants invalides.");
}

/**
 * Session transportée dans le fragment d'URL par le retour Google
 * (`#token=…&espace=…`). Null si rien d'exploitable.
 */
export function sessionDepuisFragment(hash: string): Session | null {
  const frag = new URLSearchParams((hash || "").replace(/^#/, ""));
  const token = frag.get("token") || "";
  if (!token) return null;
  return { espace: espaceValide(frag.get("espace")), token };
}

/** Message à afficher sur la page de connexion d'après la chaîne de requête. */
export function messagesDepuisRequete(search: string): { info: string; erreur: string } {
  const q = new URLSearchParams((search || "").replace(/^\?/, ""));
  let info = "";
  let erreur = "";
  if (q.get("expire")) info = "Votre session a expiré. Reconnectez-vous pour continuer.";
  if (q.get("verifie") === "erreur") erreur = "Ce lien de confirmation n'est plus valable. Reconnectez-vous et demandez-en un nouveau.";
  if (q.get("google") === "erreur") erreur = "La connexion Google n'a pas abouti. Réessayez, ou utilisez votre mot de passe.";
  return { info, erreur };
}
