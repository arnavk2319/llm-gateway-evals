import type { Metadata } from "next";
import Link from "next/link";
import { AuthShell } from "@/components/AuthShell";

export const metadata: Metadata = { title: "Privacy" };

/**
 * Facts here come from what the gateway does (see README "Data lifecycle"). If behaviour changes, change this page in
 * the same pull request. "30 days" is GATEWAY_RETENTION_DAYS and the sampling retention; keep them in step.
 */
const H2 = { margin: "14px 0 0", fontSize: 16 } as const;

export default function Privacy() {
  return (
    <AuthShell side="steps" foot={<Link href="/terms" className="a">Terms of use</Link>}>
      <div className="stack" style={{ gap: 6 }}>
        <h1>Privacy</h1>
        <p className="note">Draft for review before sign-up opens to the public. Last updated 2026-12-29.</p>

        <h2 style={H2}>What this is</h2>
        <p>
          A gateway that sends your requests to AI model providers and records how they went, so quality and cost can be
          measured. It is a personal project run by one person, not a company service.
        </p>

        <h2 style={H2}>Who sees your prompts</h2>
        <p>
          Every prompt you send is forwarded to a model provider: Groq, and OpenRouter together with the model hosts behind
          it. They process it under their own terms. Requests to OpenRouter ask for endpoints that do not retain or train on
          prompts (<code>data_collection: deny</code>); each provider&apos;s free tier terms can change, so do not send
          anything you could not send to them directly.
        </p>

        <h2 style={H2}>What is stored by default</h2>
        <ul>
          <li>Your account: email address and a salted password hash (never the password).</li>
          <li>Your API keys: a hash and the first characters, never the key itself.</li>
          <li>
            For each request: time, model and provider used, token counts, cost, latency, status, the key name, and the
            kind of task it looked like. <strong>Not</strong> the prompt or the reply.
          </li>
          <li>Operational logs and error reports that contain no prompts or replies.</li>
        </ul>

        <h2 style={H2}>Optional: help evaluate quality</h2>
        <p>
          Off unless you switch it on in Account. When on, a small random sample of your calls is stored with secrets and
          email addresses removed, for up to 30 days, visible only to the gateway admin, and may be sent to judge models
          approved for it. Turning it off deletes everything stored so far.
        </p>

        <h2 style={H2}>Optional: background jobs</h2>
        <p>
          If the gateway offers background jobs and you use them, the request and its result are stored so you can fetch
          them later, and are deleted 24 hours after you submit the job, or when you delete the account.
        </p>

        <h2 style={H2}>How long</h2>
        <p>Request records and logs are deleted after 30 days. Account details stay until you delete the account.</p>

        <h2 style={H2}>Your controls</h2>
        <p>
          In Account you can download everything held about you as a file, and delete your account: your keys, request
          records and any stored samples go with it. Keys stop working within a minute of deletion.
        </p>

        <h2 style={H2}>Who else handles data</h2>
        <p>
          Hosting: Render (gateway), Vercel (dashboard), Neon (database). Email: Resend. Error reports: Sentry, configured
          not to send request bodies or user details.
        </p>

        <h2 style={H2}>Contact</h2>
        <p>Questions or deletion help: reply to any email this service sends you.</p>
      </div>
    </AuthShell>
  );
}
