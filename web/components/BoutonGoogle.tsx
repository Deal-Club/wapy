import { urlGoogle } from "@/lib/api";

/**
 * « Continuer avec Google », pour les deux espaces.
 *
 * Un lien, pas un appel : la connexion Google est une suite de redirections
 * (API → Google → API → page `/connexion-google`), et un `fetch` ne peut pas
 * suivre la première d'entre elles vers un autre domaine. Le jeton revient
 * dans le fragment de l'URL, lu par `/connexion-google`.
 */
export default function BoutonGoogle({
  espace,
  libelle = "Continuer avec Google",
}: {
  espace: "etablissement" | "pont";
  libelle?: string;
}) {
  return (
    <div className="mt-4">
      <div className="flex items-center gap-3 text-xs uppercase tracking-wide text-muted">
        <span className="h-px flex-1 bg-line" />
        ou
        <span className="h-px flex-1 bg-line" />
      </div>
      <a
        href={urlGoogle(espace)}
        className="mt-4 flex w-full items-center justify-center gap-2.5 rounded-xl border border-line bg-surface px-4 py-2.5 text-sm font-semibold text-ink transition hover:bg-cream"
      >
        <svg aria-hidden="true" viewBox="0 0 24 24" width="18" height="18">
          <path fill="#EA4335" d="M12 10.2v3.9h5.4c-.2 1.3-1.6 3.8-5.4 3.8-3.3 0-5.9-2.7-5.9-6s2.6-6 5.9-6c1.9 0 3.1.8 3.8 1.5l2.6-2.5C16.8 3.3 14.6 2.3 12 2.3 6.6 2.3 2.3 6.6 2.3 12S6.6 21.7 12 21.7c5.6 0 9.3-3.9 9.3-9.5 0-.6-.1-1.1-.2-1.6H12z" />
          <path fill="#4285F4" d="M21.3 12.2c0-.6-.1-1.1-.2-1.6H12v3.9h5.4c-.2 1.1-.9 2.1-1.9 2.8v2.4h3.1c1.8-1.7 2.7-4.1 2.7-7.5z" />
          <path fill="#34A853" d="M12 21.7c2.6 0 4.8-.9 6.4-2.3l-3.1-2.4c-.9.6-2 1-3.3 1-2.5 0-4.7-1.7-5.5-4.1H3.3v2.5c1.6 3.2 4.9 5.3 8.7 5.3z" />
          <path fill="#FBBC05" d="M6.5 13.9c-.2-.6-.3-1.2-.3-1.9s.1-1.3.3-1.9V7.6H3.3C2.6 8.9 2.3 10.4 2.3 12s.3 3.1 1 4.4l3.2-2.5z" />
        </svg>
        {libelle}
      </a>
    </div>
  );
}
