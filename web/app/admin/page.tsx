"use client";
import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { api, getToken, clearToken } from "@/lib/api";
import DialogueSuppression, { type CibleSuppression } from "@/components/DialogueSuppression";

// Doit rester aligné sur les modèles de `saas/billing.py` (PLANS[*].model).
// Sonnet 4.6 a été retiré : le cerveau envoie `output_config.format` (sorties
// structurées), que ce modèle ne prend pas en charge — le sélectionner cassait
// chaque message. Opus 4.8 et Sonnet 4.6 étaient de toute façon une génération
// en retard, à tarif identique : les choisir dégradait la qualité sans rien
// économiser.
const MODELS = [
  { id: "claude-haiku-4-5-20251001", label: "Haiku 4.5 (le moins cher)" },
  { id: "claude-sonnet-5", label: "Sonnet 5 (équilibré)" },
  { id: "claude-opus-5", label: "Opus 5 (max qualité)" },
];

// Coût IA du mois, en francs CFA. `cout_ia_xof` est un nombre à deux décimales :
// arrondi au franc, parce qu'un centime de franc CFA n'existe pas et que la
// colonne se lit d'un coup d'oeil. Un établissement sans appel du mois affiche
// un tiret, pas « 0 » : l'absence de donnée et une dépense nulle ne se lisent
// pas pareil.
function coutIa(xof: number | undefined): string {
  if (xof === undefined || xof === null) return "—";
  if (xof === 0) return "0 F";
  if (xof < 1) return "< 1 F";
  return `${Math.round(xof).toLocaleString("fr-FR")} F`;
}

export default function Admin() {
  const router = useRouter();
  const [tenants, setTenants] = useState<any[]>([]);
  const [incidents, setIncidents] = useState<any[]>([]);
  const [pageInc, setPageInc] = useState({ page: 1, pages: 1, total: 0, retention: 30 });
  const [pont, setPont] = useState<any[]>([]);
  const [pontIsole, setPontIsole] = useState(true);
  const [loading, setLoading] = useState(true);
  const [denied, setDenied] = useState(false);
  const [panne, setPanne] = useState(false);
  const [authed, setAuthed] = useState<boolean | null>(null);
  const [cible, setCible] = useState<CibleSuppression | null>(null);

  async function load() {
    try {
      setTenants((await api.adminTenants()).tenants);
      await chargerIncidents(1);
      const p = await api.adminPont();
      setPont(p.comptes);
      setPontIsole(p.waha_isole);
    } catch (e: any) {
      if ((e.message || "").includes("administrateur") || (e.message || "").includes("403")) setDenied(true);
      else setPanne(true);
    } finally {
      setLoading(false);
    }
  }
  async function chargerIncidents(page: number) {
    const r = await api.adminIncidents(page, 20);
    setIncidents(r.incidents);
    setPageInc({ page: r.page, pages: r.pages, total: r.total, retention: r.retention_jours ?? 30 });
  }

  useEffect(() => {
    if (!getToken()) { router.replace("/login"); setAuthed(false); return; }
    setAuthed(true);
    load();
  }, [router]);

  if (authed !== true) return null;

  async function patch(id: number, key: string, value: string) {
    setTenants((xs) => xs.map((t) => (t.id === id ? { ...t, [key === "wapy_model" ? "model" : key]: value } : t)));
    try { await api.adminUpdateTenant(id, { [key]: value }); } catch {}
  }

  // Suppression définitive : le dialogue fait recopier le nom, appelle la
  // route, affiche l'erreur éventuelle, puis recharge la liste.
  async function executerSuppression(c: CibleSuppression) {
    if (c.genre === "pont") await api.adminDeletePont(c.id);
    else await api.adminDeleteTenant(c.id);
    setCible(null);
    load();
  }

  if (loading) return <main className="mx-auto max-w-6xl px-4 py-10 text-sm text-muted">Chargement…</main>;
  if (panne)
    return (
      <main className="mx-auto max-w-lg px-4 py-16 text-center">
        <h1 className="font-display text-2xl">Impossible de charger l&apos;administration</h1>
        <p className="mt-2 text-muted">Votre session a peut-être expiré. Reconnectez-vous pour continuer.</p>
        <button className="btn mt-6" onClick={() => { clearToken(); router.replace("/login"); }}>Se reconnecter</button>
      </main>
    );
  if (denied)
    return (
      <main className="mx-auto max-w-lg px-4 py-16 text-center">
        <h1 className="font-display text-2xl">Accès administrateur requis</h1>
        <p className="mt-2 text-muted">Ce compte n'est pas administrateur de la plateforme.</p>
        <a className="btn mt-6 inline-block" href="/dashboard">Retour au tableau de bord</a>
      </main>
    );

  const badge = (s: string) =>
    s === "WORKING" ? "bg-emerald-soft text-emerald-dark" : s === "SCAN_QR_CODE" ? "bg-brand-soft text-brand-dark" : "bg-surface text-muted";
  const ago = (iso: string) => {
    if (!iso) return "—";
    return iso.replace("T", " ").slice(0, 16);
  };
  const unhealthy = tenants.filter((t) => t.wa_status && t.wa_status !== "WORKING" && t.wa_status !== "—").length;

  return (
    <main className="mx-auto max-w-6xl px-4 py-8">
      <div className="mb-6 flex flex-wrap items-center justify-between gap-y-3">
        <div>
          <div className="font-display text-2xl font-semibold text-brand">Wapy · Admin</div>
          <p className="text-sm text-muted">
            {tenants.length} comptes clients
            {unhealthy > 0 && <span className="ml-2 text-brand">· {unhealthy} session(s) à surveiller</span>}
          </p>
        </div>
        <div className="flex gap-2">
          <a className="btn-ghost text-sm" href="/dashboard">Mon tableau de bord</a>
          <button className="btn-ghost text-sm" onClick={() => { clearToken(); router.replace("/login"); }}>Déconnexion</button>
        </div>
      </div>

      <div className="card overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="text-left text-muted">
              <th className="p-2">#</th>
              <th className="p-2">Établissement</th>
              <th className="p-2">Propriétaire</th>
              <th className="p-2">WhatsApp</th>
              <th className="p-2">Vu (WORKING)</th>
              <th className="p-2">Reçus / Envoyés</th>
              {/* Coût IA du mois : l'API le renvoie (app.py, cout_ia_xof) mais
                  l'écran ne l'affichait pas. Un volume de messages ne dit rien de
                  la marge : un message Opus coûte cinq fois un message Haiku. */}
              <th className="p-2">Coût IA (mois)</th>
              <th className="p-2">Modèle</th>
              <th className="p-2">Plan</th>
              <th className="p-2">Statut</th>
              <th className="p-2"></th>
            </tr>
          </thead>
          <tbody>
            {tenants.map((t) => (
              <tr key={t.id} className="border-t border-line align-middle">
                <td className="p-2 text-muted">{t.id}</td>
                <td className="p-2 font-medium">
                  {t.name}
                  {!t.staff_ok && <span className="ml-2 text-xs text-brand" title="Aucun numéro d'alerte vérifié">⚠ pas d'alerte</span>}
                </td>
                <td className="p-2 text-muted">{t.owner || "—"}</td>
                <td className="p-2"><span className={`pill ${badge(t.wa_status)}`}>{t.wa_status}</span></td>
                <td className="p-2 text-xs text-muted">{ago(t.last_seen)}</td>
                <td className="p-2 text-muted">{t.messages_in} / {t.messages_out}</td>
                <td className="p-2 tabular-nums text-muted">{coutIa(t.cout_ia_xof)}</td>
                <td className="p-2">
                  <select className="input py-1 text-xs" value={t.model} onChange={(e) => patch(t.id, "wapy_model", e.target.value)}>
                    {MODELS.map((m) => <option key={m.id} value={m.id}>{m.label}</option>)}
                  </select>
                </td>
                <td className="p-2">
                  <select className="input py-1 text-xs" value={t.plan} onChange={(e) => patch(t.id, "plan", e.target.value)}>
                    {["free", "starter", "pro", "business"].map((p) => <option key={p} value={p}>{p}</option>)}
                  </select>
                </td>
                <td className="p-2">
                  <select
                    className={`input py-1 text-xs ${t.status === "suspended" ? "text-brand" : "text-emerald-dark"}`}
                    value={t.status}
                    onChange={(e) => patch(t.id, "status", e.target.value)}
                  >
                    <option value="active">actif</option>
                    <option value="suspended">suspendu</option>
                  </select>
                </td>
                <td className="p-2 text-right">
                  <button
                    onClick={() => setCible({ genre: "etablissement", id: t.id, nom: t.name, detail: t.owner || undefined })}
                    title="Supprimer définitivement cet établissement"
                    className="btn-ghost px-3 py-1 text-xs text-red-700 hover:border-red-300 hover:text-red-800"
                  >
                    Supprimer
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Pont développeurs. Un compte s'inscrit librement mais n'émet rien avant
          validation : sans cet écran, personne ne peut jamais émettre. */}
      <div className="card mt-6">
        <div className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
          <h3 className="font-display text-lg">Pont développeurs</h3>
          {!pontIsole && (
            <span className="rounded-lg bg-red-50 px-2 py-1 text-xs font-semibold text-red-700">
              WAHA non isolé : le pont partage le conteneur des assistants
            </span>
          )}
        </div>
        {pont.length === 0 ? (
          <p className="text-sm text-muted">Aucun compte développeur pour l&apos;instant.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-xs uppercase tracking-wide text-muted">
                  <th className="py-2">Application</th>
                  <th>Conditions</th>
                  <th>Clé</th>
                  <th className="tabular-nums">24 h</th>
                  <th className="tabular-nums">7 j</th>
                  <th>Statut</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {pont.map((p) => (
                  <tr key={p.id} className="border-t border-line">
                    <td className="py-2">
                      <b>{p.nom}</b>
                      <div className="text-xs text-muted">{p.email}</div>
                    </td>
                    <td>{p.conditions_acceptees ? "acceptées" : <span className="text-red-600">non</span>}</td>
                    <td>{p.cle_emise ? "émise" : "—"}</td>
                    <td className="tabular-nums">{p.envois_24h}</td>
                    <td className="tabular-nums">{p.envois_7j}</td>
                    <td>
                      <span
                        className={
                          p.statut === "actif"
                            ? "text-emerald-700"
                            : p.statut === "suspendu"
                              ? "text-red-600"
                              : "text-muted"
                        }
                      >
                        {p.statut.replace("_", " ")}
                      </span>
                    </td>
                    <td className="py-2 text-right">
                      <div className="flex justify-end gap-2">
                        {p.statut !== "actif" && (
                          <button
                            disabled={!p.conditions_acceptees}
                            title={
                              p.conditions_acceptees
                                ? "Autoriser ce compte à émettre"
                                : "Ce compte n'a pas encore accepté les conditions"
                            }
                            onClick={async () => {
                              await api.adminPontStatut(p.id, "actif");
                              load();
                            }}
                            className="btn-ghost px-3 py-1 text-xs disabled:opacity-40"
                          >
                            Valider
                          </button>
                        )}
                        {p.statut !== "suspendu" && (
                          <button
                            onClick={async () => {
                              await api.adminPontStatut(p.id, "suspendu");
                              load();
                            }}
                            className="btn-ghost px-3 py-1 text-xs"
                          >
                            Suspendre
                          </button>
                        )}
                        <button
                          onClick={() => setCible({ genre: "pont", id: p.id, nom: p.nom, detail: p.email })}
                          title="Supprimer définitivement ce compte de pont"
                          className="btn-ghost px-3 py-1 text-xs text-red-700 hover:border-red-300 hover:text-red-800"
                        >
                          Supprimer
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="card mt-6">
        <div className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
          <h3 className="font-display text-lg">Incidents récents (sessions WhatsApp)</h3>
          <span className="text-xs text-muted">
            {pageInc.total} au total · purgés après {pageInc.retention} jours
          </span>
        </div>
        {incidents.length === 0 ? (
          <p className="text-sm text-muted">Aucun incident. Toutes les sessions sont stables.</p>
        ) : (
          <>
            <div className="space-y-1.5">
              {incidents.map((i, k) => (
                <div key={k} className="flex items-center justify-between gap-3 rounded-lg border border-line px-3 py-2 text-sm">
                  <span className="min-w-0"><b>{i.tenant}</b> · <span className="text-brand">{i.status}</span> <span className="text-muted">({i.note})</span></span>
                  <span className="shrink-0 text-xs text-muted">{ago(i.at)}</span>
                </div>
              ))}
            </div>
            {pageInc.pages > 1 && (
              <nav className="mt-3 flex items-center justify-between text-sm" aria-label="Pages d'incidents">
                <button
                  className="btn-ghost px-3 py-1 text-xs disabled:opacity-40"
                  disabled={pageInc.page <= 1}
                  onClick={() => chargerIncidents(pageInc.page - 1)}
                >
                  ← Plus récents
                </button>
                <span className="text-xs text-muted">Page {pageInc.page} / {pageInc.pages}</span>
                <button
                  className="btn-ghost px-3 py-1 text-xs disabled:opacity-40"
                  disabled={pageInc.page >= pageInc.pages}
                  onClick={() => chargerIncidents(pageInc.page + 1)}
                >
                  Plus anciens →
                </button>
              </nav>
            )}
          </>
        )}
      </div>
      <DialogueSuppression cible={cible} onFermer={() => setCible(null)} onSupprimer={executerSuppression} />
    </main>
  );
}
