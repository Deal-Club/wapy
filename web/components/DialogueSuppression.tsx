"use client";
import { useEffect, useRef, useState } from "react";
import { AlertTriangle, X } from "lucide-react";

/**
 * Confirmation d'une suppression définitive, à la place du `prompt()` natif.
 *
 * Même exigence que lui : recopier le nom exact. Un bouton se clique par
 * réflexe ; recopier « Le Maquis du Bonheur » ne se fait pas par erreur. Le
 * bouton rouge ne s'active que lorsque la saisie correspond, l'erreur de
 * l'API s'affiche dans le dialogue, et Échap ou le fond referment sans rien
 * faire. Le focus est posé sur le champ à l'ouverture.
 */
export type CibleSuppression = {
  genre: "etablissement" | "pont";
  id: number;
  nom: string;
  detail?: string;
};

export default function DialogueSuppression({
  cible,
  onFermer,
  onSupprimer,
}: {
  cible: CibleSuppression | null;
  onFermer: () => void;
  onSupprimer: (cible: CibleSuppression) => Promise<void>;
}) {
  const [saisie, setSaisie] = useState("");
  const [erreur, setErreur] = useState("");
  const [occupe, setOccupe] = useState(false);
  const champ = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!cible) return;
    setSaisie("");
    setErreur("");
    setOccupe(false);
    const t = setTimeout(() => champ.current?.focus(), 30);
    const clavier = (e: KeyboardEvent) => e.key === "Escape" && !occupe && onFermer();
    window.addEventListener("keydown", clavier);
    return () => {
      clearTimeout(t);
      window.removeEventListener("keydown", clavier);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cible]);

  if (!cible) return null;

  const correspond = saisie.trim() === cible.nom.trim();
  const libelle = cible.genre === "pont" ? "le compte de pont" : "l'établissement";
  const emporte =
    cible.genre === "pont"
      ? ["Le journal d'envois et les numéros bloqués", "La clé d'API : elle cesse de fonctionner", "La session WhatsApp du pont"]
      : ["Conversations, carnet et rendez-vous", "Fiche, base de connaissances et abonnement", "Le numéro WhatsApp est déconnecté"];

  async function confirmer(e: React.FormEvent) {
    e.preventDefault();
    if (!correspond || occupe || !cible) return;
    setOccupe(true);
    setErreur("");
    try {
      await onSupprimer(cible);
    } catch (err: any) {
      setErreur(err?.message || "Suppression impossible pour le moment.");
      setOccupe(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-ink/40 p-4 backdrop-blur-[2px] sm:items-center"
      onMouseDown={(e) => e.target === e.currentTarget && !occupe && onFermer()}
    >
      <form
        role="dialog"
        aria-modal="true"
        aria-labelledby="titre-suppression"
        onSubmit={confirmer}
        className="w-full max-w-md rounded-xl2 border border-line bg-surface p-6 shadow-lift"
      >
        <div className="flex items-start gap-3">
          <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-red-50 text-red-600">
            <AlertTriangle className="h-5 w-5" aria-hidden="true" />
          </span>
          <div className="min-w-0 flex-1">
            <h2 id="titre-suppression" className="font-display text-lg font-bold leading-tight">
              Supprimer {libelle}
            </h2>
            <p className="mt-1 text-sm text-muted">
              <span className="font-semibold text-ink">{cible.nom}</span>
              {cible.detail ? <span> · {cible.detail}</span> : null}
            </p>
          </div>
          <button
            type="button"
            onClick={onFermer}
            disabled={occupe}
            aria-label="Fermer"
            className="-mr-1 -mt-1 rounded-full p-1.5 text-muted transition hover:bg-cream hover:text-ink"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        <ul className="mt-4 space-y-1.5 rounded-xl border border-red-100 bg-red-50/60 px-4 py-3 text-sm text-red-900">
          {emporte.map((l) => (
            <li key={l} className="flex gap-2">
              <span aria-hidden="true">·</span>
              <span>{l}</span>
            </li>
          ))}
          <li className="pt-1 font-semibold">Aucun retour possible.</li>
        </ul>

        <label className="mt-5 block text-sm">
          <span className="text-muted">
            Pour confirmer, recopiez <span className="font-semibold text-ink">{cible.nom}</span>
          </span>
          <input
            ref={champ}
            value={saisie}
            onChange={(e) => setSaisie(e.target.value)}
            autoComplete="off"
            spellCheck={false}
            disabled={occupe}
            className="input mt-1.5"
            aria-invalid={saisie.length > 0 && !correspond}
          />
        </label>

        {erreur && (
          <p className="mt-3 rounded-xl border border-red-200 bg-red-50 px-3.5 py-2.5 text-sm text-red-700">{erreur}</p>
        )}

        <div className="mt-5 flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <button type="button" onClick={onFermer} disabled={occupe} className="btn-ghost text-sm">
            Annuler
          </button>
          <button
            type="submit"
            disabled={!correspond || occupe}
            className="inline-flex shrink-0 items-center justify-center gap-2 whitespace-nowrap rounded-full bg-red-600 px-5 py-2.5 text-sm font-medium text-white shadow-soft transition hover:bg-red-700 disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:bg-red-600"
          >
            {occupe ? "Suppression…" : "Supprimer définitivement"}
          </button>
        </div>
      </form>
    </div>
  );
}
