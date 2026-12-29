import type { Metadata } from "next";
import { LoadError, PageHead } from "@/components/ui";
import { requireAdmin } from "@/lib/auth";
import { ago } from "@/lib/format";
import { getFlags, summary } from "@/lib/flags";
import { Switches } from "./Switches";

export const metadata: Metadata = { title: "Kill switches" };
export const dynamic = "force-dynamic";

export default async function SwitchesPage() {
  await requireAdmin();
  let flags;
  try {
    flags = await getFlags();
  } catch (e) {
    return (
      <>
        <PageHead title="Kill switches" />
        <LoadError title="Can't read the switches" error={e} />
      </>
    );
  }
  const off = summary(flags);
  return (
    <>
      <PageHead
        title="Kill switches"
        sub={`A switch takes effect on every gateway instance within a few seconds and is recorded in the audit log.${flags.shared ? "" : " This gateway has no database, so the switches apply to this process only and reset on restart."}`}
      />
      <p className={off.length ? "bad" : "muted"} role="status">
        {off.length ? `Switched off: ${off.join(" · ")}` : "Everything is on."}
        {flags.updatedAt ? ` Last changed ${ago(flags.updatedAt)} by ${flags.updatedBy}.` : ""}
      </p>
      <Switches flags={flags} />
    </>
  );
}
