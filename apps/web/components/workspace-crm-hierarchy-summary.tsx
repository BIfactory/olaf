"use client";

import { useEffect, useState } from "react";

import { Alert } from "@/components/ui/card";
import {
  ApiError,
  type CrmSourceWorkspace,
  type WorkspaceMemberSummary,
  type WorkspaceParticipantSummary,
  workspaces,
} from "@/lib/api";

/**
 * Souhrnný CRM nadřazené komunity („Včetně podřízených komunit").
 *
 * Jen čtení: lidé z podřízených komunit se spravují v CRM své komunity
 * (poznámky, štítky, role, odebrání, export i hromadný e-mail zůstávají
 * per komunita), proto tu nejsou žádné akce ani proklik na detail.
 */
export function WorkspaceCrmHierarchySummary({ slug }: { slug: string }) {
  const [members, setMembers] = useState<WorkspaceMemberSummary[] | null>(null);
  const [participants, setParticipants] = useState<
    WorkspaceParticipantSummary[] | null
  >(null);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");

  useEffect(() => {
    let cancelled = false;
    Promise.all([
      workspaces.membersWithChildren(slug),
      workspaces.participantsWithChildren(slug),
    ])
      .then(([m, p]) => {
        if (cancelled) return;
        setMembers(m);
        setParticipants(p);
      })
      .catch((err) => {
        if (cancelled) return;
        setError(
          err instanceof ApiError && err.status === 403
            ? "Souhrn podřízených komunit vidí jen správci této komunity."
            : "Načtení souhrnu selhalo.",
        );
      });
    return () => {
      cancelled = true;
    };
  }, [slug]);

  if (error) return <Alert variant="danger">{error}</Alert>;
  if (!members || !participants) {
    return (
      <div className="flex justify-center py-12">
        <span className="inline-flex h-8 w-8 animate-spin rounded-full border-2 border-border-strong border-t-brand" />
      </div>
    );
  }

  const q = query.trim().toLowerCase();
  const match = (p: { full_name: string; email: string }) =>
    !q ||
    p.full_name.toLowerCase().includes(q) ||
    p.email.toLowerCase().includes(q);

  return (
    <div className="flex flex-col gap-6">
      <p className="max-w-2xl text-sm text-ink-500">
        Lidé z této komunity a ze všech aktivně připojených podřízených
        komunit, každý jen jednou. Pouze přehled — poznámky, tagy a správu
        členství upravíš v CRM příslušné komunity.
      </p>
      <input
        type="search"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        placeholder="Hledat podle jména nebo e-mailu…"
        className="w-full rounded-md border border-border bg-surface px-3 py-2 text-sm text-ink-900 focus-ring sm:max-w-md"
      />
      <SummaryTable
        title="Členové"
        rows={members.filter(match).map((m) => ({
          id: m.id,
          full_name: m.full_name,
          email: m.email,
          phone: m.phone,
          total: m.total_rsvps,
          sources: m.source_workspaces ?? [],
        }))}
      />
      <SummaryTable
        title="Účastníci akcí (nejsou členy)"
        rows={participants.filter(match).map((p) => ({
          id: p.id,
          full_name: p.full_name,
          email: p.email,
          phone: p.phone,
          total: p.total_rsvps,
          sources: p.source_workspaces ?? [],
        }))}
      />
    </div>
  );
}

interface Row {
  id: number;
  full_name: string;
  email: string;
  phone: string;
  total: number;
  sources: CrmSourceWorkspace[];
}

function SummaryTable({ title, rows }: { title: string; rows: Row[] }) {
  return (
    <section className="flex flex-col gap-3">
      <h2 className="text-lg font-semibold text-ink-900">
        {title} <span className="text-ink-500">({rows.length})</span>
      </h2>
      {rows.length === 0 ? (
        <p className="text-sm text-ink-500">Nikdo.</p>
      ) : (
        <div className="overflow-x-auto rounded-2xl border border-border bg-surface shadow-sm">
          <table className="w-full min-w-[640px] text-sm">
            <thead className="bg-surface-muted/60">
              <tr className="text-left text-xs font-medium uppercase tracking-wide text-ink-500">
                <th className="px-4 py-3">Jméno</th>
                <th className="px-4 py-3">Kontakt</th>
                <th className="px-4 py-3">Komunity</th>
                <th className="px-4 py-3 text-right">Přihlášek</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {rows.map((r) => (
                <tr key={r.id}>
                  <td className="px-4 py-3 align-top font-medium text-ink-900">
                    {r.full_name || r.email}
                  </td>
                  <td className="px-4 py-3 align-top text-ink-700">
                    <div className="break-all">{r.email}</div>
                    {r.phone && (
                      <div className="whitespace-nowrap text-ink-500">{r.phone}</div>
                    )}
                  </td>
                  <td className="px-4 py-3 align-top">
                    <div className="flex flex-wrap gap-1">
                      {r.sources.map((s) => (
                        <span
                          key={s.slug}
                          className="inline-flex items-center rounded-full border border-border bg-surface-muted px-2 py-0.5 text-xs text-ink-700"
                        >
                          {s.name}
                        </span>
                      ))}
                    </div>
                  </td>
                  <td className="px-4 py-3 text-right align-top tabular-nums text-ink-700">
                    {r.total}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
