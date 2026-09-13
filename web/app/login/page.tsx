"use client";
import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import { api, setToken, getToken, clearToken } from "@/lib/api";
import { pont, poserJeton } from "@/lib/pont";
import InstallPrompt from "@/components/InstallPrompt";
import WapyMarque from "@/components/WapyMarque";
import PanneauAuth from "@/components/gabarit/PanneauAuth";
import BoutonGoogle from "@/components/BoutonGoogle";
import ChampMotDePasse from "@/components/ChampMotDePasse";

export default function LoginPage() {
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [err, setErr] = useState("");
  const [info, setInfo] = useState("");
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    const q = new URLSearchParams(window.location.search);
    if (q.get("expire")) setInfo("Votre session a expiré. Reconnectez-vous pour continuer.");
    if (q.get("google") === "erreur") setErr("La connexion Google n'a pas abouti. Réessayez, ou utilisez votre mot de passe.");

    // Déjà connecté (ex. retour arrière) -> on renvoie au tableau de bord.
    // Seulement si le jeton est encore accepté par l'API : un jeton expiré
    // renvoyait vers un tableau de bord qui ne chargeait jamais, et le retour
    // ici renvoyait au tableau de bord. Personne ne pouvait plus se déconnecter.
    if (getToken()) {
      api.me().then(() => router.replace("/dashboard")).catch(() => clearToken());
    }
  }, [router]);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setErr("");
    setLoading(true);
    try {
      try {
        const r = await api.login(email, password);
        setToken(r.token);
        router.replace("/dashboard");
      } catch (e1: any) {
        // Un compte développeur (pont) n'est pas un établissement : il vit
        // dans une autre table, et la page /developpeurs est la sienne. Mais
        // le lien « Connexion » du site mène ici, et plusieurs développeurs y
        // ont lu « identifiants invalides » avec de bons identifiants. On
        // essaie donc l'autre espace avant de refuser.
        try {
          const r = await pont.connexion(email, password);
          poserJeton(r.token);
          router.replace("/developpeurs/console");
        } catch {
          throw e1;
        }
      }
    } catch (e: any) {
      setErr(e.message || "Erreur");
    } finally {
      setLoading(false);
    }
  }

  return (
    <main className="relative min-h-screen overflow-hidden">
      {/* Même trame que le haut des pages publiques : on reste sur le site,
          pas dans une application détachée. */}
      <div
        aria-hidden="true"
        className="decor-points pointer-events-none absolute inset-0 hidden md:block"
      />

      <div className="relative mx-auto grid min-h-screen max-w-5xl items-center gap-16 px-4 py-10 lg:grid-cols-2">
        <PanneauAuth
          titre="Le tableau de bord de votre assistant"
          texte="Vos conversations, votre fiche et votre carnet de demandes, au même endroit que la connexion WhatsApp."
        />

        <div className="w-full max-w-md justify-self-center lg:justify-self-end">
          <InstallPrompt />

          {/* La marque n'est visible qu'ici sous `lg`, le panneau de gauche
              étant masqué : sans elle, la page de connexion ne porterait aucun
              retour vers le site. */}
          <Link
            href="/"
            className="mb-6 inline-flex items-center gap-2 font-display text-2xl font-bold text-brand lg:hidden"
          >
            <WapyMarque className="h-7 w-7" />
            Wapy
          </Link>

          <div className="rounded-xl2 border border-line bg-surface p-7 shadow-lift">
            <h1 className="font-display text-2xl font-bold">Connexion</h1>
            <p className="mt-1.5 text-sm text-muted">
              Tableau de bord de votre assistant, ou console développeurs : même porte.
            </p>

            <form onSubmit={submit} className="mt-6 space-y-4">
              {info && (
                <p className="rounded-xl border border-amber-200 bg-amber-50 px-3.5 py-2.5 text-sm text-amber-800">
                  {info}
                </p>
              )}
              <div>
                <label className="label">Email</label>
                <input className="input" type="email" value={email} onChange={(e) => setEmail(e.target.value)} required autoComplete="email" />
              </div>
              <div>
                <div className="flex items-baseline justify-between">
                  <label className="label">Mot de passe</label>
                  <Link href="/mot-de-passe-oublie" className="text-xs font-semibold text-brand hover:text-brand-dark">
                    Mot de passe oublié ?
                  </Link>
                </div>
                <ChampMotDePasse value={password} onChange={(e) => setPassword(e.target.value)} required autoComplete="current-password" />
              </div>
              {err && (
                <p className="rounded-xl border border-red-200 bg-red-50 px-3.5 py-2.5 text-sm text-red-700">
                  {err}
                </p>
              )}
              <button className="btn w-full" disabled={loading}>
                {loading ? "Connexion…" : "Se connecter"}
              </button>
            </form>

            <BoutonGoogle espace="etablissement" libelle="Se connecter avec Google" />

            <p className="mt-5 border-t border-line pt-5 text-center text-sm text-muted">
              Pas de compte ?{" "}
              <Link href="/signup" className="font-semibold text-brand hover:text-brand-dark">
                Créer un compte
              </Link>
            </p>
          </div>
        </div>
      </div>
    </main>
  );
}
