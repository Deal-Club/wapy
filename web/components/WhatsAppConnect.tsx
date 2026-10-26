"use client";
import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";

export default function WhatsAppConnect({ onConnected }: { onConnected?: () => void }) {
  const [status, setStatus] = useState("");
  const [qr, setQr] = useState("");
  const [phase, setPhase] = useState<"idle" | "connecting" | "connected">("idle");
  const [err, setErr] = useState("");
  const timer = useRef<any>(null);
  const [parCode, setParCode] = useState(false);
  const [numero, setNumero] = useState("");
  const [code, setCode] = useState("");
  const [codeErr, setCodeErr] = useState("");
  const [codeEnCours, setCodeEnCours] = useState(false);

  useEffect(() => {
    api.waStatus().then((s) => {
      setStatus(s.status);
      if (s.status === "WORKING") setPhase("connected");
    }).catch(() => {});
  }, []);

  async function connect() {
    setErr("");
    try {
      await api.waConnect();
      setPhase("connecting");
    } catch (e: any) {
      setErr(e.message || "Connexion impossible");
    }
  }
  async function demanderCode() {
    setCodeErr("");
    setCode("");
    setCodeEnCours(true);
    try {
      const r = await api.waPairingCode(numero);
      setCode(r.code);
    } catch (e: any) {
      const m: Record<string, string> = {
        "numero-invalide": "Numéro invalide : saisissez-le avec l'indicatif du pays, par exemple 229 01 40 36 20 70.",
        "session-pas-prete": "La connexion n'est pas encore prête. Patientez quelques secondes et réessayez.",
        "email-non-verifie": "Confirmez d'abord votre adresse e-mail.",
      };
      setCodeErr(m[e.message] || "Le code n'a pas pu être généré. Réessayez, ou utilisez le QR code.");
    } finally {
      setCodeEnCours(false);
    }
  }
  async function disconnect() {
    await api.waLogout().catch(() => {});
    setPhase("idle");
    setStatus("STOPPED");
    setQr("");
    setParCode(false);
    setCode("");
  }

  useEffect(() => {
    if (phase !== "connecting") return;
    async function tick() {
      try {
        const s = await api.waStatus();
        setStatus(s.status);
        if (s.status === "WORKING") {
          clearInterval(timer.current);
          setPhase("connected");
          onConnected?.();
          return;
        }
        if (s.status === "SCAN_QR_CODE") setQr(await api.waQrBlobUrl());
      } catch {}
    }
    tick();
    timer.current = setInterval(tick, 4000);
    return () => clearInterval(timer.current);
  }, [phase, onConnected]);

  return (
    <div className="space-y-4 text-center">
      {phase === "connected" ? (
        <div className="rounded-xl2 border border-emerald/30 bg-emerald-soft p-6">
          <div className="text-4xl">✅</div>
          <p className="mt-2 font-display text-xl text-emerald-dark">WhatsApp connecté</p>
          <p className="mt-1 text-sm text-muted">Statut : {status}</p>
          <button className="btn-ghost mt-4 text-sm" onClick={disconnect}>Déconnecter ce numéro</button>
        </div>
      ) : phase === "connecting" ? (
        <>
          <div className="mx-auto flex h-64 w-64 items-center justify-center rounded-xl2 border-4 border-brand/70 bg-white p-2">
            {qr ? <img src={qr} alt="QR WhatsApp" className="h-full w-full" /> : <span className="text-muted">Génération du QR…</span>}
          </div>
          <p className="text-sm text-muted">
            Sur le téléphone : WhatsApp → Réglages → Appareils liés → Lier un appareil. Statut : <b>{status || "démarrage"}</b>
          </p>
          {!parCode ? (
            <button className="text-sm text-brand underline" onClick={() => setParCode(true)}>
              Je n&apos;ai qu&apos;un téléphone : lier avec un code
            </button>
          ) : (
            <div className="mx-auto max-w-sm space-y-3 rounded-xl2 border border-line bg-white p-4 text-left">
              <p className="text-sm text-muted">
                Saisissez le numéro WhatsApp de l&apos;établissement, avec l&apos;indicatif du pays.
              </p>
              <input
                className="input w-full"
                inputMode="tel"
                placeholder="229 01 40 36 20 70"
                value={numero}
                onChange={(e) => setNumero(e.target.value)}
              />
              <button className="btn-emerald w-full" onClick={demanderCode} disabled={codeEnCours || !numero.trim()}>
                {codeEnCours ? "Génération…" : "Obtenir mon code"}
              </button>
              {code && (
                <div className="space-y-2 text-center">
                  <p className="font-display text-3xl tracking-widest text-emerald-dark">{code}</p>
                  <p className="text-sm text-muted">
                    Dans WhatsApp : Réglages → Appareils liés → Lier un appareil → <b>Lier avec le numéro de téléphone</b>,
                    puis saisissez ce code.
                  </p>
                </div>
              )}
              {codeErr && <p className="text-sm text-brand">{codeErr}</p>}
            </div>
          )}
          <button className="btn-ghost text-sm" onClick={disconnect}>Annuler</button>
        </>
      ) : (
        <>
          <p className="text-muted">Connectez le WhatsApp de l&apos;établissement. Vous pourrez le changer à tout moment.</p>
          <button className="btn-emerald" onClick={connect}>Générer le QR code</button>
        </>
      )}
      {err && <p className="text-sm text-brand">{err}</p>}
    </div>
  );
}
