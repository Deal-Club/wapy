"use client";
import { useEffect, useState } from "react";
import Link from "next/link";
import { Menu, X } from "lucide-react";

export type LienMenu = { href: string; libelle: string };

/**
 * Menu de l'en-tête sous `md`. Les liens de navigation y étaient masqués sans
 * remplacement : sur un téléphone, Fonctionnalités, Secteurs, Blog et FAQ
 * n'existaient pas. Un bouton, un panneau sous l'en-tête, fermé dès qu'un
 * lien est suivi ou qu'on appuie sur Échap.
 */
export default function MenuMobile({ entrees }: { entrees: LienMenu[] }) {
  const [ouvert, setOuvert] = useState(false);

  useEffect(() => {
    if (!ouvert) return;
    const fermer = (e: KeyboardEvent) => e.key === "Escape" && setOuvert(false);
    window.addEventListener("keydown", fermer);
    return () => window.removeEventListener("keydown", fermer);
  }, [ouvert]);

  return (
    <div className="md:hidden">
      <button
        type="button"
        onClick={() => setOuvert((o) => !o)}
        aria-expanded={ouvert}
        aria-controls="menu-mobile"
        aria-label={ouvert ? "Fermer le menu" : "Ouvrir le menu"}
        className="flex h-10 w-10 items-center justify-center rounded-full text-ink transition hover:bg-brand-soft"
      >
        {ouvert ? <X className="h-5 w-5" aria-hidden="true" /> : <Menu className="h-5 w-5" aria-hidden="true" />}
      </button>
      {ouvert && (
        <nav
          id="menu-mobile"
          className="absolute inset-x-0 top-full border-b border-line bg-cream/95 px-4 py-3 shadow-soft backdrop-blur"
        >
          <ul className="flex flex-col">
            {entrees.map((l) => (
              <li key={l.href}>
                <Link
                  href={l.href}
                  onClick={() => setOuvert(false)}
                  className="block rounded-lg px-3 py-2.5 text-base text-ink hover:bg-brand-soft"
                >
                  {l.libelle}
                </Link>
              </li>
            ))}
          </ul>
        </nav>
      )}
    </div>
  );
}
