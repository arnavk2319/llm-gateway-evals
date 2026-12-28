"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";

/** Admin only: start a control-plane run, then refresh until it finishes. */
export function RunNow({ running }: { running: boolean }) {
  const router = useRouter();
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  return (
    <>
      <button
        type="button"
        className="btn"
        disabled={busy || running}
        onClick={async () => {
          setBusy(true);
          setMsg(null);
          const res = await fetch("/api/admin/evaluation/run", { method: "POST" });
          if (!res.ok) setMsg(res.status === 409 ? "A run is already in progress." : "Could not start a run.");
          for (let i = 0; res.ok && i < 60; i++) {
            await new Promise((r) => setTimeout(r, 2000));
            router.refresh();
            const s = await fetch("/api/admin/evaluation/run").then((r) => r.json(), () => null);
            if (s && !s.running) break;
          }
          setBusy(false);
          router.refresh();
        }}
      >
        {busy || running ? "Running…" : "Run now"}
      </button>
      {msg ? <span className="muted" role="status"> {msg}</span> : null}
    </>
  );
}
