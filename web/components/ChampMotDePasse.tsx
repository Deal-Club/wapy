"use client";
import { useState, type InputHTMLAttributes } from "react";
import { Eye, EyeOff } from "lucide-react";

/**
 * Champ mot de passe avec l'œil qui le dévoile.
 *
 * Masqué par défaut, comme partout ; l'œil sert à relire ce qu'on a tapé sur
 * un clavier de téléphone avant de valider, là où une faute de frappe fait
 * lire « identifiants invalides » sans qu'on sache pourquoi. Le bouton reste
 * accessible au clavier et annonce son état.
 *
 * Toutes les propriétés d'un `<input>` passent (valeur, `onChange`, `required`,
 * `minLength`, `autoComplete`…) ; seul `type` est tenu ici.
 */
export default function ChampMotDePasse({
  className = "input",
  ...props
}: Omit<InputHTMLAttributes<HTMLInputElement>, "type">) {
  const [visible, setVisible] = useState(false);
  return (
    <div className="relative">
      <input {...props} type={visible ? "text" : "password"} className={`${className} pr-11`} />
      <button
        type="button"
        onClick={() => setVisible((v) => !v)}
        aria-label={visible ? "Masquer le mot de passe" : "Afficher le mot de passe"}
        aria-pressed={visible}
        className="absolute inset-y-0 right-0 flex items-center px-3 text-muted transition hover:text-ink"
      >
        {visible ? <EyeOff className="h-4 w-4" aria-hidden="true" /> : <Eye className="h-4 w-4" aria-hidden="true" />}
      </button>
    </div>
  );
}
