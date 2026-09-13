"use client";
import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import { api, setToken } from "@/lib/api";
import { poserJeton } from "@/lib/pont";
import WapyMarque from "@/components/WapyMarque";

/**
 * Arrivée depuis le lien reçu par e-mail (`?token=`). Le jeton est lu depuis
 * l'URL au montage plutôt que par `useSearchParams` : ce dernier oblige à
 * envelopper la page dans un `Suspense` pour la génération statique, sans
 * rien apporter ici.
 *
 * Une fois le mot de passe changé, l'API renvoie une session : la personne
 * entre directement dans son espace (tableau de bord ou console), sans
 * repasser par la connexion.
 */
export default function PageReinitialiser() {
  const router = useRouter();
  const [token, setJeton] = useState<string | null>(null);
  const [mdp, setMdp] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [err, setErr] = useState("");
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    setJeton(new URLSearchParams(window.location.search).get("token") || "");
  }, []);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setErr("");
    if (mdp !== confirmation) {
      setErr("Les deux mots de passe ne sont pas identiques.");
      return;
    }
    setLoading(true);
    try {
      const r = await api.reinitialiser(token || "", mdp);
      if (r.espace === "pont") {
        poserJeton(r.token);
        router.replace("/developpeurs/console");
      } else {
        setToken(r.token);
        router.replace("/dashboard");
      }
    } catch (e: any) {
      setErr(e.message || "Ce lien n'est plus valable.");
    } finally {
      setLoading(false);
    }
  }

  return (
    <main className="relative min-h-screen overflow-hidden">
      <div aria-hidden="true" className="decor-points pointer-events-none absolute inset-0 hidden md:block" />
      <div className="relative mx-auto flex min-h-screen max-w-md flex-col justify-center px-4 py-10">
        <Link href="/" className="mb-6 inline-flex items-center gap-2 font-display text-2xl font-bold text-brand">
          <WapyMarque className="h-7 w-7" />
          Wapy
        </Link>

        <div className="rounded-xl2 border border-line bg-surface p-7 shadow-lift">
          <h1 className="font-display text-2xl font-bold">Nouveau mot de passe</h1>

          {token === "" ? (
            <>
              <p className="mt-3 text-muted">
                Ce lien est incomplet. Ouvrez-le depuis l&apos;e-mail reçu, ou demandez-en un nouveau.
              </p>
              <Link href="/mot-de-passe-oublie" className="btn mt-6 inline-block">
                Demander un nouveau lien
              </Link>
            </>
          ) : (
            <form onSubmit={submit} className="mt-6 space-y-4">
              <div>
                <label className="label">Nouveau mot de passe</label>
                <input
                  className="input"
                  type="password"
                  value={mdp}
                  onChange={(e) => setMdp(e.target.value)}
                  required
                  minLength={8}
                  autoComplete="new-password"
                />
                <p className="mt-1.5 text-xs text-muted">Huit caractères au minimum.</p>
              </div>
              <div>
                <label className="label">Confirmez-le</label>
                <input
                  className="input"
                  type="password"
                  value={confirmation}
                  onChange={(e) => setConfirmation(e.target.value)}
                  required
                  minLength={8}
                  autoComplete="new-password"
                />
              </div>
              {err && (
                <p className="rounded-xl border border-red-200 bg-red-50 px-3.5 py-2.5 text-sm text-red-700">
                  {err}{" "}
                  {err.includes("valable") && (
                    <Link href="/mot-de-passe-oublie" className="font-semibold underline">
                      Demander un nouveau lien
                    </Link>
                  )}
                </p>
              )}
              <button className="btn w-full" disabled={loading || token === null}>
                {loading ? "Enregistrement…" : "Enregistrer et me connecter"}
              </button>
            </form>
          )}
        </div>
      </div>
    </main>
  );
}
