"use client";

import React, { useCallback, useEffect, useState } from "react";
import { Activity, Bot, FileCode2, Users } from "lucide-react";
import { ObservabilityTab } from "@/components/ObservabilityTab";
import { TeamsTab } from "@/components/TeamsTab";
import { PromptsEvalsTab } from "@/components/PromptsEvalsTab";
import { AgentLabTab } from "@/components/AgentLabTab";

type TabId = "observability" | "teams" | "prompts" | "agent";

export default function HomePage() {
  const [tab, setTab] = useState<TabId>("observability");
  const [metrics, setMetrics] = useState<any>(null);
  const [traces, setTraces] = useState<any[]>([]);
  const [breakers, setBreakers] = useState<Record<string, any>>({});
  const [shadows, setShadows] = useState<any[]>([]);
  const [teams, setTeams] = useState<any[]>([]);
  const [prompts, setPrompts] = useState<any[]>([]);
  const [datasets, setDatasets] = useState<any[]>([]);
  const [runs, setRuns] = useState<any[]>([]);
  const [orders, setOrders] = useState<any[]>([]);
  const [tickets, setTickets] = useState<any[]>([]);
  const [refreshing, setRefreshing] = useState(false);
  const [lastUpdated, setLastUpdated] = useState("");

  const loadAll = useCallback(async () => {
    setRefreshing(true);
    try {
      const [m, tr, cb, sh, tm, pr, ds, rn, ord, tk] = await Promise.all([
        fetch("/api/admin/observability/metrics").then((r) => r.json()),
        fetch("/api/admin/observability/traces?limit=40").then((r) => r.json()),
        fetch("/api/admin/circuit-breakers").then((r) => r.json()),
        fetch("/api/admin/observability/shadow").then((r) => r.json()),
        fetch("/api/admin/teams").then((r) => r.json()),
        fetch("/api/admin/prompts").then((r) => r.json()),
        fetch("/api/admin/evals/datasets").then((r) => r.json()),
        fetch("/api/admin/evals/runs").then((r) => r.json()),
        fetch("/api/agent/orders").then((r) => r.json()),
        fetch("/api/agent/tickets").then((r) => r.json()),
      ]);
      setMetrics(m);
      setTraces(tr.traces || []);
      setBreakers(cb.circuit_breakers || {});
      setShadows(sh.comparisons || []);
      setTeams(tm.teams || []);
      setPrompts(pr.prompts || []);
      setDatasets(ds.datasets || []);
      setRuns(rn.runs || []);
      setOrders(ord.orders || []);
      setTickets(tk.tickets || []);
      setLastUpdated(new Date().toLocaleTimeString());
    } catch {
      // Gateway might still be starting up
    } finally {
      setRefreshing(false);
    }
  }, []);

  const hasActiveEval = runs.some((r) => r.status === "queued" || r.status === "running");

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  useEffect(() => {
    const intervalMs = hasActiveEval ? 2000 : 8000;
    const id = setInterval(loadAll, intervalMs);
    return () => clearInterval(id);
  }, [loadAll, hasActiveEval]);

  async function resetBreaker(provider: string) {
    await fetch(`/api/admin/circuit-breakers/${provider}/reset`, { method: "POST" });
    loadAll();
  }

  const tabs: { id: TabId; label: string; icon: React.ReactNode }[] = [
    { id: "observability", label: "Observability", icon: <Activity className="h-4 w-4" /> },
    { id: "teams", label: "Teams & Policies", icon: <Users className="h-4 w-4" /> },
    { id: "prompts", label: "Prompts & Evals", icon: <FileCode2 className="h-4 w-4" /> },
    { id: "agent", label: "Refund Agent & Lab", icon: <Bot className="h-4 w-4" /> },
  ];

  return (
    <div className="mx-auto max-w-7xl px-4 py-6 sm:px-6">
      <header className="mb-6 flex flex-col gap-4 border-b border-slate-800 pb-5 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <div className="flex items-center gap-2.5">
            <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-rose-600 text-sm font-black text-white">
              T
            </span>
            <h1 className="text-xl font-bold tracking-tight text-white">Tomato AI Platform</h1>
            <span className="rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-0.5 text-[11px] font-medium text-emerald-300">
              OpenAI Gateway · Live
            </span>
          </div>
          <p className="mt-1 text-xs text-slate-400">
            Data Plane (<code className="text-slate-300">/v1/chat/completions</code>) · Routing & Chaos Failover · Semantic Cache · Guardrails · Prompt Registry · Refund Agent
          </p>
        </div>

        <nav className="flex flex-wrap gap-1.5 rounded-xl border border-slate-800 bg-slate-900 p-1">
          {tabs.map((t) => (
            <button
              key={t.id}
              onClick={() => setTab(t.id)}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                tab === t.id
                  ? "bg-rose-600 text-white shadow"
                  : "text-slate-300 hover:bg-slate-800 hover:text-white"
              }`}
            >
              {t.icon}
              {t.label}
            </button>
          ))}
        </nav>
      </header>

      <main>
        {tab === "observability" && (
          <ObservabilityTab
            metrics={metrics}
            traces={traces}
            breakers={breakers}
            shadows={shadows}
            refreshing={refreshing}
            lastUpdated={lastUpdated}
            onRefresh={loadAll}
            onResetBreaker={resetBreaker}
          />
        )}
        {tab === "teams" && <TeamsTab teams={teams} onRefresh={loadAll} />}
        {tab === "prompts" && (
          <PromptsEvalsTab prompts={prompts} datasets={datasets} runs={runs} onRefresh={loadAll} />
        )}
        {tab === "agent" && <AgentLabTab orders={orders} tickets={tickets} onRefresh={loadAll} />}
      </main>
    </div>
  );
}
