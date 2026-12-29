import type { Metadata } from "next";
import Link from "next/link";
import { LoadError, PageHead } from "@/components/ui";
import { requireUser, scopeOf } from "@/lib/auth";
import { ago, int } from "@/lib/format";
import { getPolicyFileStatus, listPolicies, shortRelease, type PolicyFileStatus } from "@/lib/policies";
import { getDashboard } from "@/lib/queries";

export const metadata: Metadata = { title: "Policy versions" };
export const dynamic = "force-dynamic";

const TONE: Record<string, string> = { active: "ok", draft: "warn" };

const NOTICES: Record<string, string> = {
  "adopt-ok": "Done. The policy file is now the active version.",
  unreachable: "The gateway could not be reached.",
};

export default async function PolicyPage({ searchParams }: { searchParams: Promise<{ notice?: string }> }) {
  const user = await requireUser();
  if (user.role === "admin") return <AdminVersions notice={(await searchParams).notice} />;

  let policy;
  try {
    policy = (await getDashboard(24, scopeOf(user))).policy;
  } catch (e) {
    return (
      <>
        <PageHead title="Policy versions" />
        <LoadError title="Can't reach the gateway" error={e} />
      </>
    );
  }
  return (
    <>
      <PageHead title="Policy versions" sub="The routing policy ranks candidate models by cost, latency and quality." />
      <div className="card">
        {policy ? (
          <>
            <span className="pill ok">Active</span>
            <p style={{ margin: "10px 0 0", fontSize: 18, fontFamily: "var(--font-display)", fontWeight: 600 }}>Version {policy.version}</p>
            <p className="muted" style={{ margin: "2px 0 0" }}>
              Published {ago(policy.createdAt)}
            </p>
          </>
        ) : (
          <p className="muted" style={{ margin: 0 }}>No active routing policy has been recorded yet.</p>
        )}
      </div>
    </>
  );
}

async function AdminVersions({ notice }: { notice?: string }) {
  let versions;
  let file: PolicyFileStatus | null = null;
  try {
    versions = await listPolicies();
    file = await getPolicyFileStatus().catch(() => null);
  } catch (e) {
    return (
      <>
        <PageHead title="Policy versions" />
        <LoadError title="Can't read policy versions" error={e} />
      </>
    );
  }
  return (
    <>
      <PageHead
        title="Policy versions"
        sub="Every routing policy the gateway has published. A change to the policy file becomes a new version when the gateway next starts."
      />
      {notice ? (
        <p role="status" className="pill ok" style={{ height: "auto", padding: "8px 12px", whiteSpace: "normal" }}>
          {NOTICES[notice] ?? (notice.startsWith("refused:") ? notice.slice(8) : "That request was not valid.")}
        </p>
      ) : null}
      {file?.differs ? <FileBanner file={file} /> : null}
      {versions.length === 0 ? (
        <div className="empty">No policy versions have been recorded yet.</div>
      ) : (
        <section className="tablewrap">
          <table>
            <thead>
              <tr>
                <th>Version</th>
                <th>Status</th>
                <th>Source</th>
                <th className="n">Models</th>
                <th>Gateway</th>
                <th>Release</th>
                <th>Branch</th>
                <th>Published</th>
              </tr>
            </thead>
            <tbody>
              {versions.map((v) => (
                <tr key={v.version} style={{ height: 44 }}>
                  <td>
                    <Link href={`/routing/policy/${v.version}`}>
                      <strong>v{v.version}</strong>
                    </Link>
                  </td>
                  <td>
                    <span className={`pill ${TONE[v.status] ?? "mute"}`}>{v.status}</span>
                  </td>
                  <td>{v.source ?? v.createdBy ?? "–"}</td>
                  <td className="n">{v.modelCount === null ? "–" : int(v.modelCount)}</td>
                  <td>{v.appVersion ?? "–"}</td>
                  <td>
                    <code>{shortRelease(v.release)}</code>
                  </td>
                  <td>{v.gitBranch ?? "–"}</td>
                  <td>{ago(v.createdAt)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
    </>
  );
}

function FileBanner({ file }: { file: PolicyFileStatus }) {
  const parts = [
    file.modelsAdded?.length ? `adds ${file.modelsAdded.join(", ")}` : "",
    file.modelsRemoved?.length ? `removes ${file.modelsRemoved.join(", ")}` : "",
    file.modelsChanged?.length ? `changes ${file.modelsChanged.join(", ")}` : "",
    file.otherSections?.length ? `differs in ${file.otherSections.join(", ")}` : "",
  ].filter(Boolean);
  return (
    <div className="card" style={{ marginBottom: 16 }}>
      <span className="pill warn">File differs</span>
      <p style={{ margin: "8px 0 4px" }}>
        The policy file in this deploy is not the active version (v{file.activeVersion}, published by {file.activeSource ?? "unknown"}). A deploy never replaces a
        version someone published on purpose, so the file {parts.join("; ") || "differs"}.
      </p>
      <form method="post" action="/api/admin/policies/file/adopt">
        <button type="submit" className="btn">Adopt the file as a new version</button>
      </form>
    </div>
  );
}
