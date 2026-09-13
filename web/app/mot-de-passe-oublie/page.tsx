"use client";
import { useState } from "react";
import Link from "next/link";
import { api } from "@/lib/api";
import WapyMarque from "@/components/WapyMarque";

/**
 * Une seule page pour les deux espaces : la personne qui a oublié son mot de
 * passe ne sait pas toujours si elle tient un établissement ou un compte
 * développeur. L'API cherche dans les deux et envoie un lien par compte.
 *
 * La réponse est la même que l'adresse ait un compte ou non : dire « aucun
 * compte » reviendrait à confirmer les adresses des clients à qui le demande.
 */
export default function PageMotDePasseOublie() {
  const [email, setEmail] = useState("");
  const [envoye, setEnvoye] = useState(false);
  const [err, setErr] = useState("");
  const [loading, setLoading] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setErr("");
    setLoading(true);
    try {
      await api.motDePasseOublie(email);
      setEnvoye(true);
    } catch (e: any) {
      setErr(e.message || "Impossible d'envoyer le lien pour le moment.");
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
          <h1 className="font-display text-2xl font-bold">Mot de passe oublié</h1>

          {envoye ? (
            <>
              <p className="mt-3 leading-relaxed text-muted">
                Si un compte existe pour <strong className="text-ink">{email}</strong>, un lien vient de
                partir. Il est valable une heure. Pensez au dossier des indésirables.
              </p>
              <Link href="/login" className="btn mt-6 inline-block">
                Retour à la connexion
              </Link>
            </>
          ) : (
            <>
              <p className="mt-1.5 text-sm text-muted">
                Indiquez l&apos;adresse de votre compte : vous recevrez un lien pour choisir un nouveau
                mot de passe.
              </p>
              <form onSubmit={submit} className="mt-6 space-y-4">
                <div>
                  <label className="label">Email</label>
                  <input
                    className="input"
                    type="email"
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    required
                    autoComplete="email"
                  />
                </div>
                {err && (
                  <p className="rounded-xl border border-red-200 bg-red-50 px-3.5 py-2.5 text-sm text-red-700">{err}</p>
                )}
                <button className="btn w-full" disabled={loading}>
                  {loading ? "Envoi…" : "Recevoir le lien"}
                </button>
              </form>
              <p className="mt-5 border-t border-line pt-5 text-center text-sm text-muted">
                <Link href="/login" className="font-semibold text-brand hover:text-brand-dark">
                  Retour à la connexion
                </Link>
              </p>
            </>
          )}
        </div>
      </div>
    </main>
  );
}
