"use client";

import React, { useState } from "react";
import { KeyRound, Plus, Shield } from "lucide-react";

interface Props {
  teams: any[];
  onRefresh: () => void;
}

export function TeamsTab({ teams, onRefresh }: Props) {
  const [name, setName] = useState("");
  const [policy, setPolicy] = useState("fastest");
  const [rpm, setRpm] = useState(60);
  const [budget, setBudget] = useState(500);
  const [blocked, setBlocked] = useState("cryptocurrency, politics");
  const [createdKey, setCreatedKey] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim()) return;
    setBusy(true);
    try {
      const res = await fetch("/api/admin/teams", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: name.trim(),
          routing_policy: policy,
          rpm_limit: Number(rpm),
          budget_inr: Number(budget),
          blocked_topics: blocked.split(",").map((s) => s.trim()).filter(Boolean),
        }),
      });
      const data = await res.json();
      if (data.api_key) setCreatedKey(data.api_key);
      setName("");
      onRefresh();
    } finally {
      setBusy(false);
    }
  }

  async function updatePolicy(teamId: string, newPolicy: string) {
    await fetch(`/api/admin/teams/${teamId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ routing_policy: newPolicy }),
    });
    onRefresh();
  }

  async function mintKey(teamId: string) {
    const res = await fetch(`/api/admin/teams/${teamId}/keys`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ label: `key-${Date.now().toString().slice(-4)}` }),
    });
    const data = await res.json();
    if (data.api_key) setCreatedKey(data.api_key);
    onRefresh();
  }

  return (
    <div className="space-y-6">
      <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
        <h2 className="mb-3 flex items-center gap-2 text-sm font-semibold text-white">
          <Plus className="h-4 w-4 text-rose-400" /> Provision Product Team & API Key
        </h2>
        <form onSubmit={handleCreate} className="grid gap-3 md:grid-cols-6">
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="Team name (e.g. growth-team)"
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white md:col-span-2"
          />
          <select
            value={policy}
            onChange={(e) => setPolicy(e.target.value)}
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
          >
            <option value="fastest">fastest</option>
            <option value="cheapest">cheapest</option>
            <option value="best_quality">best_quality</option>
          </select>
          <input
            type="number"
            value={rpm}
            onChange={(e) => setRpm(Number(e.target.value))}
            placeholder="RPM"
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
          />
          <input
            type="number"
            value={budget}
            onChange={(e) => setBudget(Number(e.target.value))}
            placeholder="Budget INR"
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
          />
          <button
            disabled={busy}
            className="rounded-lg bg-rose-600 px-4 py-2 text-xs font-semibold text-white hover:bg-rose-500 disabled:opacity-50"
          >
            {busy ? "Creating..." : "Create Team"}
          </button>
          <input
            value={blocked}
            onChange={(e) => setBlocked(e.target.value)}
            placeholder="Blocked topics (comma-separated)"
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-300 md:col-span-6"
          />
        </form>
        {createdKey && (
          <div className="mt-3 rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-300">
            New API Key (copy now): <code className="ml-2 select-all font-mono font-bold text-white">{createdKey}</code>
          </div>
        )}
      </div>

      <div className="grid gap-4 md:grid-cols-2">
        {teams.map((t) => (
          <div key={t.id} className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
            <div className="flex items-start justify-between gap-2">
              <div>
                <h3 className="text-base font-semibold text-white">{t.name}</h3>
                <p className="text-xs text-slate-400">
                  RPM: {t.rpm_limit} · Budget: ₹{Number(t.spent_inr).toFixed(4)} / ₹{t.budget_inr} · Tokens: {t.tokens_used}
                </p>
              </div>
              <select
                value={t.routing_policy}
                onChange={(e) => updatePolicy(t.id, e.target.value)}
                className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1 text-xs text-cyan-300"
              >
                <option value="fastest">fastest</option>
                <option value="cheapest">cheapest</option>
                <option value="best_quality">best_quality</option>
                <option value="ab_test">ab_test</option>
              </select>
            </div>

            <div className="mt-3 flex flex-wrap items-center gap-2 text-[11px] text-slate-400">
              <span className="inline-flex items-center gap-1 rounded bg-slate-800 px-2 py-0.5">
                <Shield className="h-3 w-3 text-purple-400" />
                Blocked: {(t.blocked_topics || []).length ? t.blocked_topics.join(", ") : "none"}
              </span>
              <span className="rounded bg-slate-800 px-2 py-0.5">
                Cache: {t.cache_enabled ? `ON (>=${t.cache_threshold}, ${t.cache_ttl_seconds}s)` : "OFF"}
              </span>
            </div>

            <div className="mt-3 flex items-center justify-between border-t border-slate-800 pt-2.5">
              <div className="text-xs text-slate-400">
                Keys: {(t.keys || []).map((k: any) => `${k.key_prefix}...${k.raw_hint}`).join(", ") || "—"}
              </div>
              <button
                onClick={() => mintKey(t.id)}
                className="inline-flex items-center gap-1 rounded border border-slate-700 px-2 py-1 text-[11px] text-slate-200 hover:bg-slate-800"
              >
                <KeyRound className="h-3 w-3" /> Mint Key
              </button>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
