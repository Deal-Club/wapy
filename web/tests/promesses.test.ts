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
  /**
   * brain.py n'escalade pas sur une information absente (règle 4, exemple 3) :
   * « quand il ne sait pas, il vous passe la main » décrit un produit différent
   * de celui qui tourne. Le visiteur l'achèterait pour cette phrase.
   */
  it("ne fait pas du passage de main la réponse à une information manquante", () => {
    const interdits = [
      /quand il ne sait pas,? il[^.]{0,30}passe la main/i,
      /ne sait pas[^.]{0,20}(donc|alors)[^.]{0,20}(transf[eè]re|passe la main)/i,
    ];
    for (const chemin of SOURCES_SITE) {
      const texte = lire(chemin);
      for (const motif of interdits) {
        expect(texte, `escalade annoncée sur info manquante dans ${chemin}`).not.toMatch(motif);
      }
    }
  });

  /** Les montants des trois plans sont publiés sur /tarifs (content/plans.ts). */
  it("ne prétend pas que les tarifs ne sont pas publiés", () => {
    for (const chemin of SOURCES_SITE) {
      const texte = lire(chemin);
      expect(texte, `tarifs annoncés non publiés dans ${chemin}`)
        .not.toMatch(/montants? ne sont pas (encore )?publi[ée]s|tarifs? ne sont pas (encore )?publi[ée]s/i);
      expect(texte, `colonne Tarif annoncée vide dans ${chemin}`)
        .not.toMatch(/colonne Tarif reste vide/i);
    }
  });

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

describe("ce que la connexion par QR code implique", () => {
  /**
   * Wapy se connecte en scannant un QR code depuis le compte WhatsApp existant
   * (saas/wa.py). Ce n'est pas la voie prévue par Meta : l'API officielle
   * WhatsApp Business l'est. Présenter l'API officielle comme utile
   * « seulement » pour les envois en nombre cache le risque réel — WhatsApp peut
   * restreindre ou bloquer un numéro qui passe par un client non officiel.
   */
  it("ne réduit pas l'API officielle aux envois en nombre", () => {
    const comparatifs = lire(join(RACINE, "content", "comparatifs.ts"));
    expect(comparatifs).not.toMatch(/Seulement si vous envoyez des messages en nombre/i);
    // Le risque est nommé, en toutes lettres, au moins une fois.
    expect(comparatifs, "le risque de blocage du numéro n'est expliqué nulle part")
      .toMatch(/(bloquer|blocage|restreindre|restriction)[^.]{0,80}num[ée]ro|num[ée]ro[^.]{0,80}(bloqu|restrei)/i);
    expect(comparatifs, "la voie officielle de Meta n'est pas située")
      .toMatch(/n'est pas la voie (officielle|pr[ée]vue)|voie (officielle|pr[ée]vue) par Meta/i);
  });

  /**
   * /confidentialite annonce un serveur dédié en Europe. comparatifs.ts disait
   * l'inverse (« Nous ne publions pas d'engagement équivalent ») : des deux
   * pages, l'une mentait forcément.
   */
  it("dit la même chose que /confidentialite sur l'hébergement", () => {
    const comparatifs = lire(join(RACINE, "content", "comparatifs.ts"));
    const confidentialite = lire(join(RACINE, "app", "confidentialite", "page.tsx"));
    expect(confidentialite).toMatch(/serveur d[ée]di[ée][^.]{0,30}Europe/i);
    expect(comparatifs, "comparatifs.ts nie un engagement que /confidentialite publie")
      .not.toMatch(/Nous ne publions pas d'engagement [ée]quivalent/i);
  });
});
