import { describe, it, expect } from "vitest";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";

/**
 * Contradictions entre le site et le code, vérifiées sur le TEXTE SOURCE.
 *
 * Les autres tests parcourent les données typées (SECTEURS, VILLES...). Ici on
 * relit les fichiers eux-mêmes : une promesse peut être écrite dans un `<p>` de
 * page.tsx, dans une FAQ, dans un commentaire d'en-tête recopié ensuite par un
 * rédacteur. Le texte source les attrape tous.
 *
 * Chaque motif a coûté une correction : ne pas en retirer un sans retirer aussi
 * la raison pour laquelle le produit ne le fait pas.
 */

const RACINE = join(__dirname, "..");

function fichiersTexte(dossier: string): string[] {
  const sortie: string[] = [];
  for (const nom of readdirSync(dossier)) {
    if (nom === "node_modules" || nom === ".next") continue;
    const chemin = join(dossier, nom);
    if (statSync(chemin).isDirectory()) sortie.push(...fichiersTexte(chemin));
    else if (/\.(ts|tsx)$/.test(nom) && !/\.test\.tsx?$/.test(nom)) sortie.push(chemin);
  }
  return sortie;
}

const SOURCES_SITE = [join(RACINE, "app"), join(RACINE, "content")].flatMap(fichiersTexte);

function lire(chemin: string): string {
  // Les apostrophes typographiques échappées en JSX (&apos;) redeviennent des
  // apostrophes, sinon un motif ne reconnaît pas le texte que le visiteur lit.
  return readFileSync(chemin, "utf8").replace(/&apos;/g, "'").replace(/&nbsp;/g, " ");
}

describe("promesses que le code ne tient pas", () => {
  /**
   * brain.py règle 4 et exemple 3 : sur une information absente, l'assistant
   * reste en action='reply'. Or 'reply' ne notifie personne — ni le responsable,
   * ni une file d'attente. Annoncer un rappel est donc un mensonge au client,
   * et l'annoncer sur le site est une promesse de vente invérifiable.
   */
  it("n'annonce aucun rappel après une réponse de l'assistant", () => {
    const interdits = [
      /quelqu'un reviendra/i,
      /on vous rappelle(ra)?/i,
      /nous vous rappellerons/i,
      /\bil se renseigne\b/i,
      /qu'il se renseigne/i,
      /dit se renseigner/i,
    ];
    for (const chemin of SOURCES_SITE) {
      const texte = lire(chemin);
      for (const motif of interdits) {
        expect(texte, `promesse de rappel dans ${chemin} (motif ${motif})`).not.toMatch(motif);
      }
    }
  });
});
