"use client";
import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import SiteHeader from "@/components/SiteHeader";
import SiteFooter from "@/components/SiteFooter";
import { pont, poserJeton } from "@/lib/pont";
import { api, setToken } from "@/lib/api";
import BoutonGoogle from "@/components/BoutonGoogle";
import ChampMotDePasse from "@/components/ChampMotDePasse";

/*
  Porte d'entrée du pont. Un service distinct de l'assistant : on n'y vend pas
  de réponses automatiques, et le développeur qui arrive ici ne cherche pas un
  chatbot. La page dit donc d'abord ce que le pont fait et ce qu'il ne fait pas,
  parce qu'un développeur qui découvre les limites en production revient fâché.
*/
const CE_QUE_CA_FAIT = [
  "Envoyer un message depuis VOTRE numéro WhatsApp, par un appel HTTP",
  "Confirmer un paiement, une inscription, une commande",
  "Envoyer un code de vérification à usage unique",
];

const CE_QUE_CA_NE_FAIT_PAS = [
  "Aucune réponse automatique : le pont n'est pas l'assistant Wapy",
  "Aucune diffusion : chaque destinataire doit avoir accepté d'être contacté",
  "Aucun message vers un destinataire qui a répondu « STOP »",
];

export default function PageDeveloppeurs() {
  const router = useRouter();
  const [mode, setMode] = useState<"connexion" | "inscription">("inscription");
  const [nom, setNom] = useState("");
  const [email, setEmail] = useState("");
  const [motDePasse, setMotDePasse] = useState("");
  const [err, setErr] = useState("");
  const [envoi, setEnvoi] = useState(false);

  useEffect(() => {
    if (new URLSearchParams(window.location.search).get("google") === "erreur") {
      setMode("connexion");
      setErr("La connexion Google n'a pas abouti. Réessayez, ou utilisez votre mot de passe.");
    }
  }, []);

  async function soumettre(e: React.FormEvent) {
    e.preventDefault();
    setErr("");
    setEnvoi(true);
    try {
      if (mode === "inscription") {
        const r = await pont.inscription(nom, email, motDePasse);
        poserJeton(r.token);
        router.push("/developpeurs/console");
        return;
      }
      try {
        const r = await pont.connexion(email, motDePasse);
        poserJeton(r.token);
        router.push("/developpeurs/console");
      } catch (e1: any) {
        // Ces identifiants sont peut-être ceux d'un établissement : on essaie
        // l'autre espace avant de renvoyer « identifiants invalides ». Le
        // symétrique existe sur /login pour les comptes de pont.
        try {
          const r = await api.login(email, motDePasse);
          setToken(r.token);
          router.push("/dashboard");
        } catch {
          throw e1;
        }
      }
    } catch (e: any) {
      setErr(e.message || "Impossible de continuer.");
    } finally {
      setEnvoi(false);
    }
  }

  return (
    <div className="min-h-screen bg-cream">
      <SiteHeader lienSecondaire={{ href: "/tarifs", libelle: "Tarifs" }} />

      <main className="mx-auto grid max-w-5xl gap-10 px-4 py-12 md:grid-cols-2 md:py-16">
        <section>
          <span className="pill bg-brand-soft text-brand">Pont WhatsApp</span>
          <h1 className="mt-4 font-display text-[2rem] font-bold leading-[1.15] md:text-[2.6rem]">
            Envoyez un message WhatsApp <span className="text-brand">depuis votre application</span>
          </h1>
          <p className="mt-4 text-muted">
            Un appel HTTP, et le message part de votre propre numéro. Reçu de paiement, code de
            vérification, confirmation d&apos;inscription. Gratuit, sur validation.
          </p>

          <div className="mt-8 rounded-xl2 border border-line bg-surface p-5">
            <h2 className="font-display text-sm font-bold uppercase tracking-wide text-muted">
              Ce que fait le pont
            </h2>
            <ul className="mt-3 space-y-2 text-sm">
              {CE_QUE_CA_FAIT.map((t) => (
                <li key={t} className="flex gap-2">
                  <span aria-hidden="true" className="text-emerald">✓</span>
                  <span>{t}</span>
                </li>
              ))}
            </ul>
            <h2 className="mt-5 font-display text-sm font-bold uppercase tracking-wide text-muted">
              Ce qu&apos;il ne fait pas
            </h2>
            <ul className="mt-3 space-y-2 text-sm text-muted">
              {CE_QUE_CA_NE_FAIT_PAS.map((t) => (
                <li key={t} className="flex gap-2">
                  <span aria-hidden="true">·</span>
                  <span>{t}</span>
                </li>
              ))}
            </ul>
          </div>

          <p className="mt-5 text-sm text-muted">
            Vous pouvez lire la{" "}
            <Link href="/developpeurs/documentation" className="text-brand underline">
              documentation
            </Link>{" "}
            avant même de créer un compte : points d&apos;entrée, codes d&apos;erreur et exemples en
            Node, PHP et Python. Les règles que vous acceptez sont dans les{" "}
            <Link href="/developpeurs/conditions" className="text-brand underline">
              conditions d&apos;utilisation
            </Link>
            .
          </p>
        </section>

        <section>
          <div className="rounded-xl2 border border-line bg-surface p-6 shadow-lift">
            <div className="flex gap-2">
              {(["inscription", "connexion"] as const).map((m) => (
                <button
                  key={m}
                  type="button"
                  onClick={() => {
                    setMode(m);
                    setErr("");
                  }}
                  className={`rounded-lg px-3 py-1.5 text-sm font-semibold transition ${
                    mode === m ? "bg-brand text-white" : "bg-cream text-muted hover:text-ink"
                  }`}
                >
                  {m === "inscription" ? "Créer un compte" : "Se connecter"}
                </button>
              ))}
            </div>

            <form onSubmit={soumettre} className="mt-5 space-y-3">
              {mode === "inscription" && (
                <label className="block text-sm">
                  <span className="text-muted">Nom de votre application</span>
                  <input
                    required
                    value={nom}
                    onChange={(e) => setNom(e.target.value)}
                    className="mt-1 w-full rounded-lg border border-line bg-cream px-3 py-2"
                    placeholder="Gestion scolaire Étoile"
                  />
                </label>
              )}
              <label className="block text-sm">
                <span className="text-muted">Adresse électronique</span>
                <input
                  required
                  type="email"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  className="mt-1 w-full rounded-lg border border-line bg-cream px-3 py-2"
                  placeholder="dev@monapp.bj"
                />
              </label>
              <label className="block text-sm">
                <span className="text-muted">Mot de passe</span>
                <div className="mt-1">
                  <ChampMotDePasse
                    required
                    minLength={8}
                    value={motDePasse}
                    onChange={(e) => setMotDePasse(e.target.value)}
                    autoComplete={mode === "inscription" ? "new-password" : "current-password"}
                    className="w-full rounded-lg border border-line bg-cream px-3 py-2"
                    placeholder="8 caractères au minimum"
                  />
                </div>
              </label>

              {err && <p className="text-sm text-red-600">{err}</p>}

              <button type="submit" disabled={envoi} className="btn w-full">
                {envoi ? "Un instant…" : mode === "inscription" ? "Créer mon compte" : "Se connecter"}
              </button>

              {mode === "connexion" && (
                <p className="text-right text-xs">
                  <Link href="/mot-de-passe-oublie" className="text-brand underline">
                    Mot de passe oublié ?
                  </Link>
                </p>
              )}
            </form>

            <BoutonGoogle
              espace="pont"
              libelle={mode === "inscription" ? "Créer mon compte avec Google" : "Se connecter avec Google"}
            />

            <p className="mt-4 text-xs text-muted">
              L&apos;inscription est libre. L&apos;émission de messages, elle, attend notre
              validation : vous pouvez préparer toute votre intégration entre-temps.
            </p>
          </div>
        </section>
      </main>

      <SiteFooter />
    </div>
  );
}
