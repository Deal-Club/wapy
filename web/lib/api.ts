const BASE = process.env.NEXT_PUBLIC_API_URL || "";

export function getToken(): string | null {
  if (typeof window === "undefined") return null;
  return localStorage.getItem("wapy_token");
}
export function setToken(t: string) {
  localStorage.setItem("wapy_token", t);
}
export function clearToken() {
  localStorage.removeItem("wapy_token");
}

/**
 * Session refusée par l'API alors qu'un jeton était présent : il est expiré ou
 * invalide. On l'oublie et on renvoie à la connexion. Sans cela, le tableau de
 * bord restait figé sur « Chargement… » avec un bouton Déconnexion jamais
 * affiché, et la page de connexion renvoyait au tableau de bord dès qu'un
 * jeton existait, valide ou non : l'administrateur ne pouvait plus en sortir.
 */
export function sessionExpiree() {
  clearToken();
  if (typeof window !== "undefined" && !window.location.pathname.startsWith("/login")) {
    window.location.replace("/login?expire=1");
  }
}

/** Adresse de départ de la connexion Google, pour un espace donné. */
export function urlGoogle(espace: "etablissement" | "pont"): string {
  return `${BASE}/auth/google?espace=${espace}`;
}

async function req(path: string, opts: RequestInit = {}): Promise<any> {
  const headers: Record<string, string> = { ...(opts.headers as Record<string, string>) };
  const tok = getToken();
  if (tok) headers["Authorization"] = `Bearer ${tok}`;
  const res = await fetch(BASE + path, { ...opts, headers });
  if (!res.ok) {
    let msg = res.statusText;
    try {
      const j = await res.json();
      msg = j.detail || msg;
    } catch {}
    // Les routes /auth/* répondent 401 pour un mauvais mot de passe : ce n'est
    // pas une session expirée. Seules les routes protégées le sont.
    if (res.status === 401 && tok && path.startsWith("/api/")) sessionExpiree();
    throw new Error(msg);
  }
  const ct = res.headers.get("content-type") || "";
  return ct.includes("application/json") ? res.json() : res;
}

export const api = {
  signup: (email: string, password: string, resto_nom: string) =>
    req("/auth/signup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password, resto_nom }),
    }),
  login: (email: string, password: string) =>
    req("/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    }),
  // Renouvellement glissant : l'API joint un jeton neuf quand celui-ci a plus
  // d'un jour. On le range aussitôt ; qui revient chaque jour n'expire jamais.
  me: async () => {
    const r = await req("/api/me");
    if (r?.token_renouvele) setToken(r.token_renouvele);
    return r;
  },
  renvoyerVerification: () => req("/auth/verification/renvoyer", { method: "POST" }),
  revoquerSessions: async () => {
    const r = await req("/api/sessions/revoquer", { method: "POST" });
    if (r?.token) setToken(r.token);
    return r;
  },
  motDePasseOublie: (email: string) =>
    req("/auth/mot-de-passe-oublie", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email }),
    }),
  reinitialiser: (token: string, mot_de_passe: string): Promise<{ token: string; espace: "etablissement" | "pont" }> =>
    req("/auth/reinitialiser", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token, mot_de_passe }),
    }),
  // Les autres sessions tombent avec l'ancien mot de passe ; celle-ci
  // continue avec le jeton neuf que l'API renvoie.
  changePassword: async (new_password: string) => {
    const r = await req("/api/change-password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ new_password }),
    });
    if (r?.token) setToken(r.token);
    return r;
  },
  getTeam: () => req("/api/team"),
  inviteMember: (email: string, phone: string, dialcode: string) =>
    req("/api/team/invite", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, phone, dialcode }),
    }),
  removeMember: (id: number) => req(`/api/team/${id}`, { method: "DELETE" }),
  adminTenants: () => req("/api/admin/tenants"),
  adminUpdateTenant: (id: number, patch: any) =>
    req(`/api/admin/tenants/${id}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    }),
  adminTenantConversations: (id: number) => req(`/api/admin/tenants/${id}/conversations`),
  adminDeleteTenant: (id: number) => req(`/api/admin/tenants/${id}`, { method: "DELETE" }),
  adminDeletePont: (id: number) => req(`/api/admin/pont/${id}`, { method: "DELETE" }),
  adminIncidents: (page = 1, par_page = 20) => req(`/api/admin/incidents?page=${page}&par_page=${par_page}`),
  adminPont: () => req("/api/admin/pont"),
  adminPontStatut: (id: number, statut: string) =>
    req(`/api/admin/pont/${id}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ statut }),
    }),
  waHealth: () => req("/api/wa/health"),
  getSectors: () => req("/api/sectors"),
  aiGenerate: (sector: string, description: string) =>
    req("/api/ai/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sector, description }),
    }),
  waLogout: () => req("/api/wa/logout", { method: "POST" }),
  getConfig: () => req("/api/config"),
  putConfig: (cfg: any) =>
    req("/api/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(cfg),
    }),
  putSettings: (s: any) =>
    req("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(s),
    }),
  importXlsx: (file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return req("/api/import", { method: "POST", body: fd });
  },
  getKnowledge: () => req("/api/knowledge"),
  addKnowledge: (file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return req("/api/knowledge", { method: "POST", body: fd });
  },
  removeKnowledge: (index: number) => req(`/api/knowledge/${index}`, { method: "DELETE" }),
  uploadImage: (file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return req("/api/upload", { method: "POST", body: fd });
  },
  mediaUrl: (p: string) => (!p ? "" : p.startsWith("http") ? p : BASE + p),
  templateUrl: () => BASE + "/api/template.xlsx",
  getConversations: () => req("/api/conversations"),
  getThread: (chatId: string) => req(`/api/conversations/${encodeURIComponent(chatId)}`),
  handoffReply: (chat_id: string, text: string) =>
    req("/api/handoff/reply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id, text }),
    }),
  handoffClose: (chat_id: string) =>
    req("/api/handoff/close", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id }),
    }),
  getUsage: () => req("/api/usage"),
  getRecords: () => req("/api/records"),
  getBookings: () => req("/api/bookings"),
  cancelBooking: (id: number) => req(`/api/bookings/${id}/cancel`, { method: "POST" }),
  googleStatus: () => req("/api/google/status"),
  googleConnect: () => req("/api/google/connect", { method: "POST" }),
  googleDisconnect: () => req("/api/google/disconnect", { method: "POST" }),
  getWidget: () => req("/api/widget"),
  setupWidget: (s: any) =>
    req("/api/widget/setup", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(s) }),
  getBlocklist: () => req("/api/blocklist"),
  saveBlocklist: (numbers: string[]) =>
    req("/api/blocklist", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ numbers }) }),
  getConnector: () => req("/api/connector"),
  saveConnector: (s: any) =>
    req("/api/connector", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(s) }),
  testConnector: (query: string) =>
    req("/api/connector/test", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ query }) }),
  getBilling: () => req("/api/billing"),
  getBillingHistory: () => req("/api/billing/historique"),
  getInvoice: (id: number) => req(`/api/billing/facture/${id}`),
  subscribe: (plan: string, addons: string[]) =>
    req("/api/billing/subscribe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ plan, addons }),
    }),
  upgradePlan: (plan: string) =>
    req("/api/billing/upgrade", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ plan }),
    }),
  addAddon: (addon: string) =>
    req("/api/billing/addon", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ addon }),
    }),
  staffVerifyStart: (number: string, dialcode: string) =>
    req("/api/staff/verify/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ number, dialcode }),
    }),
  staffVerifyConfirm: (code: string) =>
    req("/api/staff/verify/confirm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
    }),
  staffExclude: (chat_id: string) =>
    req("/api/staff/exclude", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id }),
    }),
  staffUnexclude: (chat_id: string) =>
    req("/api/staff/exclude/remove", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id }),
    }),
  aiLearn: () => req("/api/ai/learn", { method: "POST" }),
  getSuggestions: () => req("/api/suggestions"),
  acceptSuggestion: (id: number) => req(`/api/suggestions/${id}/accept`, { method: "POST" }),
  rejectSuggestion: (id: number) => req(`/api/suggestions/${id}/reject`, { method: "POST" }),
  waConnect: () => req("/api/wa/connect", { method: "POST" }),
  waStatus: () => req("/api/wa/status"),
  waPairingCode: (phone: string) =>
    req("/api/wa/pairing-code", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ phone }),
    }),
  waQrBlobUrl: async () => {
    const res: Response = await req("/api/wa/qr");
    const blob = await res.blob();
    return URL.createObjectURL(blob);
  },
};
