import type { Metadata } from "next";
import Link from "next/link";
import { AuthShell } from "@/components/AuthShell";

export const metadata: Metadata = { title: "Terms of use" };

const H2 = { margin: "14px 0 0", fontSize: 16 } as const;

export default function Terms() {
  return (
    <AuthShell side="steps" foot={<Link href="/privacy" className="a">Privacy</Link>}>
      <div className="stack" style={{ gap: 6 }}>
        <h1>Terms of use</h1>
        <p className="note">Draft for review before sign-up opens to the public. Last updated 2026-12-29.</p>

        <h2 style={H2}>The service</h2>
        <p>
          A personal, best-effort project. It can change, break or disappear without notice, and comes with no guarantee of
          availability, accuracy or fitness for any purpose. Do not build anything critical on it.
        </p>

        <h2 style={H2}>Acceptable use</h2>
        <ul>
          <li>Keep your API keys private; you are responsible for what is done with them.</li>
          <li>No unlawful content, harassment, malware, or attempts to attack, scrape or overload the service.</li>
          <li>No sending other people&apos;s personal data, or secrets and credentials, in prompts.</li>
          <li>Follow the terms of the underlying providers (Groq, OpenRouter and the models behind it).</li>
          <li>Do not try to bypass limits, create many accounts, or resell access.</li>
        </ul>

        <h2 style={H2}>Limits and removal</h2>
        <p>
          Requests may be rate limited and capped per day. Accounts or keys that break these terms or put the service at risk can
          be disabled at any time.
        </p>

        <h2 style={H2}>Your content</h2>
        <p>
          You keep what you send and receive. Model output may be wrong or unsafe; check it before relying on it. See{" "}
          <Link href="/privacy" className="a">Privacy</Link> for what is stored.
        </p>

        <h2 style={H2}>Liability</h2>
        <p>The service is provided as is. To the extent the law allows, its operator is not liable for loss from using it.</p>
      </div>
    </AuthShell>
  );
}
