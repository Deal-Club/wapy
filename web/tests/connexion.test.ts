import { describe, it, expect } from "vitest";
import {
  seConnecter,
  sessionDepuisFragment,
  messagesDepuisRequete,
  destination,
  espaceValide,
} from "@/lib/connexion";

const refus = (msg = "identifiants invalides") => async () => {
  throw new Error(msg);
};
const accepte = (token: string) => async () => ({ token });

/**
 * Le bug d'origine : un développeur avec de bons identifiants lisait
 * « identifiants invalides » sur /login parce que son compte vit dans l'autre
 * espace. La connexion doit essayer les deux avant de refuser.
 */
describe("seConnecter", () => {
  it("ouvre l'espace demandé quand il accepte", async () => {
    const s = await seConnecter("a@b.com", "x", { etablissement: accepte("T"), pont: refus() });
    expect(s).toEqual({ espace: "etablissement", token: "T" });
  });

  it("retombe sur l'autre espace quand le premier refuse", async () => {
    const s = await seConnecter("dev@b.com", "x", { etablissement: refus(), pont: accepte("P") });
    expect(s).toEqual({ espace: "pont", token: "P" });
  });

  it("commence par l'espace de la page où l'on est", async () => {
    const appels: string[] = [];
    const t = {
      etablissement: async () => {
        appels.push("etablissement");
        return { token: "T" };
      },
      pont: async () => {
        appels.push("pont");
        return { token: "P" };
      },
    };
    expect((await seConnecter("a@b.com", "x", t, "pont")).espace).toBe("pont");
    expect(appels).toEqual(["pont"]);
  });

  it("renvoie l'erreur du premier essai quand les deux refusent", async () => {
    await expect(
      seConnecter("a@b.com", "x", { etablissement: refus("identifiants invalides"), pont: refus("Identifiants invalides.") }),
    ).rejects.toThrow("identifiants invalides");
  });

  it("n'insiste pas sur l'autre espace après une borne de débit", async () => {
    let pontAppele = false;
    const t = {
      etablissement: refus("Trop de tentatives. Réessayez dans 42 s."),
      pont: async () => {
        pontAppele = true;
        return { token: "P" };
      },
    };
    await expect(seConnecter("a@b.com", "x", t)).rejects.toThrow("Réessayez dans");
    expect(pontAppele).toBe(false);
  });
});

describe("retour Google", () => {
  it("lit la session dans le fragment", () => {
    expect(sessionDepuisFragment("#token=abc.def&espace=pont")).toEqual({ espace: "pont", token: "abc.def" });
  });

  it("retombe sur l'établissement si l'espace est inconnu", () => {
    expect(sessionDepuisFragment("#token=abc&espace=autre")).toEqual({ espace: "etablissement", token: "abc" });
  });

  it("ne fabrique pas de session sans jeton", () => {
    expect(sessionDepuisFragment("")).toBeNull();
    expect(sessionDepuisFragment("#espace=pont")).toBeNull();
  });
});

describe("destinations", () => {
  it("chaque espace a sa page d'entrée", () => {
    expect(destination("etablissement")).toBe("/dashboard");
    expect(destination("pont")).toBe("/developpeurs/console");
    expect(espaceValide(undefined)).toBe("etablissement");
  });
});

describe("messages de la page de connexion", () => {
  it("explique une session expirée", () => {
    expect(messagesDepuisRequete("?expire=1").info).toMatch(/expiré/);
  });
  it("explique un lien de confirmation périmé", () => {
    expect(messagesDepuisRequete("?verifie=erreur").erreur).toMatch(/confirmation/);
  });
  it("explique un échec Google", () => {
    expect(messagesDepuisRequete("?google=erreur").erreur).toMatch(/Google/);
  });
  it("reste muette sans paramètre", () => {
    expect(messagesDepuisRequete("")).toEqual({ info: "", erreur: "" });
  });
});
