"use client";
import { useState } from "react";
import { MailCheck } from "lucide-react";
import { api } from "@/lib/api";

/**
 * « Confirmez votre adresse » : affiché tant que le lien reçu à l'inscription
 * n'a pas été cliqué. Le compte fonctionne, mais rien de ce qui engage un
 * numéro WhatsApp ou une clé d'API n'est ouvert avant (cf. `_exiger_verification`
 * dans saas/app.py). Le même composant sert au tableau de bord et à la console :
 * la route de renvoi accepte la session de l'un ou l'autre espace.
 */
export default function BandeauVerification({ email, quoi }: { email: string; quoi: string }) {
  const [etat, setEtat] = useState<"" | "envoi" | "envoye" | "erreur">("");
  const [detail, setDetail] = useState("");

  async function renvoyer() {
    setEtat("envoi");
    setDetail("");
    try {
      await api.renvoyerVerification();
      setEtat("envoye");
    } catch (e: any) {
      setEtat("erreur");
      setDetail(e.message || "");
    }
  }

  return (
    <div className="mb-6 flex flex-wrap items-start gap-3 rounded-xl2 border border-amber-200 bg-amber-50 p-4 text-sm text-amber-900">
      <MailCheck className="mt-0.5 h-5 w-5 shrink-0" aria-hidden="true" />
      <div className="min-w-0 flex-1">
        <p className="font-semibold">Confirmez votre adresse e-mail</p>
        <p className="mt-0.5">
          Un lien a été envoyé à <strong>{email}</strong>. Cliquez-le pour {quoi}. Pensez au dossier des
          indésirables.
        </p>
        {etat === "envoye" && <p className="mt-1 font-medium">Nouveau lien envoyé.</p>}
        {etat === "erreur" && <p className="mt-1 font-medium">{detail || "Envoi impossible pour le moment."}</p>}
      </div>
      <button type="button" className="btn-ghost text-sm" onClick={renvoyer} disabled={etat === "envoi" || etat === "envoye"}>
        {etat === "envoi" ? "Envoi…" : "Renvoyer le lien"}
      </button>
    </div>
  );
}
