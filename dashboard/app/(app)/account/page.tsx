import type { Metadata } from "next";
import { PageHead } from "@/components/ui";
import { requireUser } from "@/lib/auth";
import { PASSWORD_MIN } from "@/lib/password";
import { findActiveById, userUsage, type Meter } from "@/lib/users";

export const metadata: Metadata = { title: "Account" };
export const dynamic = "force-dynamic";

const NOTICES: Record<string, [string, "ok" | "bad"]> = {
  "check-email": ["We sent a confirmation link to your email address. It works once and expires in 24 hours.", "ok"],
  wait: ["A link was sent a moment ago. Check your inbox (and spam), or try again in a minute.", "ok"],
  "mail-failed": ["We could not send the email. Try again shortly.", "bad"],
  verified: ["Your email address is confirmed. You can create API keys.", "ok"],
  "password-changed": ["Password changed. Every other session was signed out.", "ok"],
  "wrong-password": ["The current password is wrong.", "bad"],
  "sampling-on": ["Thanks. A small sample of your calls will be stored with secrets and emails removed, and used only to score model quality.", "ok"],
  "sampling-off": ["Sampling is off. Anything already stored was deleted.", "ok"],
  "admin-cannot-delete": ["An admin account can't be deleted here, so the gateway can't lock itself out. Ask another admin to demote it first.", "bad"],
  "delete-unconfirmed": ["Type DELETE in capitals to confirm. Nothing was deleted.", "bad"],
  "weak-password": [`Use a new password of at least ${PASSWORD_MIN} characters.`, "bad"],
};

const meter = (m: Meter) => (m.limit > 0 ? `${m.used.toLocaleString()} of ${m.limit.toLocaleString()}` : `${m.used.toLocaleString()} (no limit)`);

export default async function Account({ searchParams }: { searchParams: Promise<Record<string, string | undefined>> }) {
  const user = await requireUser();
  const sp = await searchParams;
  const sampling = Boolean((await findActiveById(user.id).catch(() => null))?.evalSampling);
  const usage = await userUsage(user.id).catch(() => null);
  const notice = sp.notice ? NOTICES[sp.notice] : undefined;
  return (
    <div style={{ maxWidth: 520 }}>
      <PageHead title="Account" />
      {notice ? (
        <p role="status" className={`pill ${notice[1]}`} style={{ height: "auto", padding: "8px 12px", whiteSpace: "normal" }}>
          {notice[0]}
        </p>
      ) : null}

      <section className="card">
        <h2 style={{ marginTop: 0 }}>Email</h2>
        <p style={{ margin: "0 0 8px" }}>
          {user.email} <span className={`pill ${user.verified ? "ok" : "warn"}`}>{user.verified ? "confirmed" : "not confirmed"}</span>
        </p>
        {user.verified ? null : (
          <form method="post" action="/api/verify/send">
            <p className="muted">Confirm your address to create API keys.</p>
            <button type="submit" className="btn">Send the confirmation email again</button>
          </form>
        )}
      </section>

      <section className="card">
        <h2 style={{ marginTop: 0 }}>Help evaluate model quality</h2>
        <p className="muted" style={{ marginTop: 0 }}>
          Off by default. When on, a small random sample of your calls is stored for up to 30 days with secrets and email
          addresses removed, shown only to the gateway admin, and may be sent to judge models that are approved for it.
          Turning it off deletes everything stored so far.
        </p>
        <form method="post" action="/api/account/eval-sampling" className="stack">
          <label className="field" style={{ flexDirection: "row", gap: 8, alignItems: "center" }}>
            <input type="checkbox" name="enabled" defaultChecked={sampling} /> Allow sampling of my calls
          </label>
          <button type="submit" className="btn">Save</button>
        </form>
      </section>

      {usage ? (
        <section className="card">
          <h2 style={{ marginTop: 0 }}>Your usage</h2>
          <p className="muted" style={{ marginTop: 0 }}>Counted in UTC. Limits are soft: calls still in flight can run a little over.</p>
          <p style={{ margin: "0 0 4px" }}>Requests today: {meter(usage.dailyRequests)}</p>
          <p style={{ margin: "0 0 4px" }}>Tokens today: {meter(usage.dailyTokens)}</p>
          <p style={{ margin: 0 }}>Requests in the last 30 days: {meter(usage.requests30d)}</p>
        </section>
      ) : null}

      <section className="card">
        <h2 style={{ marginTop: 0 }}>Your data</h2>
        <p className="muted" style={{ marginTop: 0 }}>
          Download your account details, API key list (never the keys themselves), request records and any stored samples
          as one JSON file.
        </p>
        <a className="btn" href="/api/account/export" download>Download my data</a>
      </section>

      <section className="card">
        <h2 style={{ marginTop: 0 }}>Change password</h2>
        <form method="post" action="/api/account/password" className="stack">
          <label className="field">
            Current password
            <input className="input" type="password" name="current" autoComplete="current-password" required />
          </label>
          <label className="field">
            New password
            <input className="input" type="password" name="password" autoComplete="new-password" minLength={PASSWORD_MIN} required />
            <span className="hint">At least {PASSWORD_MIN} characters. Changing it signs out every other browser.</span>
          </label>
          <div>
            <button type="submit" className="btn pri">Change password</button>
          </div>
        </form>
      </section>

      <section className="card" style={{ borderColor: "var(--bad, #c0392b)" }}>
        <h2 style={{ marginTop: 0 }}>Delete my account</h2>
        <p className="muted" style={{ marginTop: 0 }}>
          Permanently deletes your account, your API keys (they stop working within a minute), and every request record and
          stored sample linked to you. It cannot be undone. Download your data first if you want a copy.
        </p>
        <form method="post" action="/api/account/delete" className="stack">
          <label className="field">
            Password
            <input className="input" type="password" name="password" autoComplete="current-password" required />
          </label>
          <label className="field">
            Type DELETE to confirm
            <input className="input" type="text" name="confirm" autoComplete="off" required />
          </label>
          <div>
            <button type="submit" className="btn">Delete my account</button>
          </div>
        </form>
      </section>
    </div>
  );
}
