"use client";
import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import { setToken } from "@/lib/api";
import { poserJeton } from "@/lib/pont";

/**
 * Point d'arrivée de la connexion Google.
 *
 * L'API y redirige avec le jeton de session dans le fragment de l'URL
 * (`#token=…&espace=…`). Le fragment n'est envoyé à aucun serveur et
 * n'apparaît dans aucun journal : c'est la seule partie d'une URL qui puisse
 * transporter un secret. La page le range dans le navigateur, l'efface de la
 * barre d'adresse et ouvre l'espace demandé.
 */
export default function PageConnexionGoogle() {
  const router = useRouter();
  const [rate, setRate] = useState(false);

  useEffect(() => {
    const frag = new URLSearchParams(window.location.hash.replace(/^#/, ""));
    const token = frag.get("token") || "";
    const espace = frag.get("espace") || "etablissement";
    if (!token) {
      setRate(true);
      return;
    }
    history.replaceState(null, "", window.location.pathname);
    if (espace === "pont") {
      poserJeton(token);
      router.replace("/developpeurs/console");
    } else {
      setToken(token);
      router.replace("/dashboard");
    }
  }, [router]);

  if (!rate) return <main className="mx-auto max-w-md px-4 py-16 text-center text-sm text-muted">Connexion…</main>;
  return (
    <main className="mx-auto max-w-md px-4 py-16 text-center">
      <h1 className="font-display text-2xl">Connexion Google incomplète</h1>
      <p className="mt-2 text-muted">Aucune session n&apos;a été reçue. Recommencez depuis la page de connexion.</p>
      <Link href="/login" className="btn mt-6 inline-block">
        Retour à la connexion
      </Link>
    </main>
  );
}
