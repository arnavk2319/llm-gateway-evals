"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import type { FlagState } from "@/lib/flags";

type Patch = Record<string, unknown>;

/** Admin only: the kill switches. Each button changes one flag at once and the page reloads from the gateway. */
export function Switches({ flags }: { flags: FlagState }) {
  const router = useRouter();
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [note, setNote] = useState(flags.note);

  async function send(patch: Patch, confirmText?: string) {
    if (confirmText && !window.confirm(confirmText)) return;
    setBusy(true);
    setMsg(null);
    const res = await fetch("/api/admin/flags", { method: "PUT", headers: { "content-type": "application/json" }, body: JSON.stringify({ ...patch, note }) });
    if (!res.ok) setMsg((await res.json().catch(() => null))?.error ?? "Could not change the switch.");
    setBusy(false);
    router.refresh();
  }
  const toggle = (list: string[], name: string) => (list.includes(name) ? list.filter((x) => x !== name) : [...list, name]);

  return (
    <>
      <section className="card" style={{ marginBottom: 16 }}>
        <h3 style={{ marginTop: 0 }}>Reason (kept with the change)</h3>
        <input className="input" value={note} maxLength={200} onChange={(e) => setNote(e.target.value)} placeholder="e.g. provider returning empty replies" style={{ width: "100%" }} />
        {msg ? <p role="status" className="bad">{msg}</p> : null}
      </section>

      <section className="card" style={{ marginBottom: 16 }}>
        <h3 style={{ marginTop: 0 }}>Providers</h3>
        <p className="muted">A provider that is off is never chosen, and neither are its models. Requests move to the next best model.</p>
        {flags.providers.map((p) => {
          const off = flags.disabledProviders.includes(p);
          return (
            <button key={p} type="button" className="btn" disabled={busy} style={{ marginRight: 8 }}
              onClick={() => send({ disabledProviders: toggle(flags.disabledProviders, p) }, off ? undefined : `Turn off every ${p} model?`)}>
              {p}: {off ? "OFF, turn on" : "on, turn off"}
            </button>
          );
        })}
      </section>

      <section className="card" style={{ marginBottom: 16 }}>
        <h3 style={{ marginTop: 0 }}>Models</h3>
        <div className="tablewrap">
          <table>
            <thead><tr><th>Model</th><th>Provider</th><th>State</th><th /></tr></thead>
            <tbody>
              {flags.models.map((m) => {
                const off = flags.disabledModels.includes(m.id);
                const viaProvider = flags.disabledProviders.includes(m.provider);
                return (
                  <tr key={m.id} style={{ height: 40 }}>
                    <td>{m.id}</td>
                    <td>{m.provider}</td>
                    <td><span className={`pill ${off || viaProvider ? "bad" : "ok"}`}>{off ? "off" : viaProvider ? "off (provider)" : "on"}</span></td>
                    <td className="n">
                      <button type="button" className="btn" disabled={busy} onClick={() => send({ disabledModels: toggle(flags.disabledModels, m.id) })}>
                        {off ? "Turn on" : "Turn off"}
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </section>

      <section className="card">
        <h3 style={{ marginTop: 0 }}>Rollout and control plane</h3>
        <button type="button" className="btn" disabled={busy} style={{ marginRight: 8 }}
          onClick={() => send({ canaryOff: !flags.canaryOff })}>
          Canary: {flags.canaryOff ? "OFF, turn on" : "on, turn off"}
        </button>
        <button type="button" className="btn" disabled={busy}
          onClick={() => send({ controlPlanePaused: !flags.controlPlanePaused }, flags.controlPlanePaused ? undefined : "Pause the control plane? Scheduled runs will not start until you resume it.")}>
          Control plane: {flags.controlPlanePaused ? "PAUSED, resume" : "running, pause"}
        </button>
        <p className="muted">To force a policy version, activate it on the Policy versions page.</p>
      </section>
    </>
  );
}
