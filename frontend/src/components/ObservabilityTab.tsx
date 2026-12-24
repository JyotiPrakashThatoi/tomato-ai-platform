"use client";

import React from "react";
import { Activity, AlertTriangle, CheckCircle2, RefreshCw, ShieldAlert, Zap } from "lucide-react";

interface Props {
  metrics: any;
  traces: any[];
  breakers: Record<string, any>;
  shadows: any[];
  refreshing?: boolean;
  lastUpdated?: string;
  onRefresh: () => void;
  onResetBreaker: (provider: string) => void;
}

export function ObservabilityTab({ metrics, traces, breakers, shadows, refreshing, lastUpdated, onRefresh, onResetBreaker }: Props) {
  const m = metrics || {};
  const spendByTeam: any[] = m.spend_by_team || [];
  const maxSpend = Math.max(0.0001, ...spendByTeam.map((t) => Number(t.spend_inr || 0)));

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-lg font-semibold text-white">Live Gateway Observability</h2>
          <p className="text-xs text-slate-400">Async trace pipeline via Redis Streams → PostgreSQL</p>
        </div>
        <div className="flex items-center gap-3">
          {lastUpdated && <span className="text-[11px] text-slate-500">Updated {lastUpdated}</span>}
          <button
            onClick={onRefresh}
            disabled={refreshing}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-800 disabled:opacity-60"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`} />
            {refreshing ? "Refreshing..." : "Refresh"}
          </button>
        </div>
      </div>

      {/* KPI Cards */}
      <div className="grid grid-cols-2 gap-3 md:grid-cols-4 lg:grid-cols-7">
        <KpiCard label="Total Requests" value={m.total_requests ?? 0} />
        <KpiCard label="p50 Latency" value={`${m.p50_latency_ms ?? 0} ms`} />
        <KpiCard label="p95 Latency" value={`${m.p95_latency_ms ?? 0} ms`} accent="text-amber-400" />
        <KpiCard label="Error Rate" value={`${((m.error_rate ?? 0) * 100).toFixed(1)}%`} accent="text-rose-400" />
        <KpiCard label="Cache Hit Rate" value={`${((m.cache_hit_rate ?? 0) * 100).toFixed(1)}%`} accent="text-emerald-400" />
        <KpiCard label="Total Spend" value={`₹${Number(m.total_cost_inr ?? 0).toFixed(3)}`} accent="text-cyan-400" />
        <KpiCard label="PII Redacted" value={m.pii_redacted_total ?? 0} accent="text-purple-400" />
      </div>

      <div className="grid gap-4 lg:grid-cols-3">
        {/* Spend by Team */}
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 lg:col-span-2">
          <h3 className="mb-3 text-sm font-semibold text-slate-200">Spend & Usage by Team</h3>
          {spendByTeam.length === 0 ? (
            <p className="text-xs text-slate-500">No requests traced yet. Test the gateway or Refund Agent.</p>
          ) : (
            <div className="space-y-3">
              {spendByTeam.map((t) => {
                const pct = Math.max(4, Math.round((Number(t.spend_inr || 0) / maxSpend) * 100));
                return (
                  <div key={t.team_name} className="space-y-1">
                    <div className="flex justify-between text-xs">
                      <span className="font-medium text-slate-200">{t.team_name}</span>
                      <span className="text-slate-400">
                        {t.requests} reqs · {t.tokens} toks · <strong className="text-cyan-300">₹{Number(t.spend_inr).toFixed(4)}</strong>
                      </span>
                    </div>
                    <div className="h-2 w-full overflow-hidden rounded-full bg-slate-800">
                      <div className="h-full rounded-full bg-gradient-to-r from-rose-500 to-amber-400" style={{ width: `${pct}%` }} />
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* Circuit Breakers */}
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
          <h3 className="mb-3 flex items-center gap-2 text-sm font-semibold text-slate-200">
            <Zap className="h-4 w-4 text-amber-400" /> Provider Circuit Breakers
          </h3>
          <div className="space-y-2.5">
            {Object.entries(breakers).map(([prov, cb]) => {
              const isOpen = cb.state === "OPEN";
              return (
                <div key={prov} className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950 px-3 py-2">
                  <div>
                    <div className="text-sm font-medium capitalize text-white">{prov}</div>
                    <div className="text-[11px] text-slate-400">
                      Failures: {cb.failures ?? 0}
                      {isOpen ? " · Cooldown 30s (or click Reset)" : ""}
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <span
                      className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-semibold ${
                        isOpen
                          ? "bg-rose-500/20 text-rose-300"
                          : cb.state === "HALF_OPEN"
                          ? "bg-amber-500/20 text-amber-300"
                          : "bg-emerald-500/20 text-emerald-300"
                      }`}
                    >
                      {isOpen ? <AlertTriangle className="h-3 w-3" /> : <CheckCircle2 className="h-3 w-3" />}
                      {cb.state}
                    </span>
                    {cb.state !== "CLOSED" && (
                      <button
                        onClick={() => onResetBreaker(prov)}
                        className="rounded border border-slate-700 px-2 py-0.5 text-[11px] text-slate-300 hover:bg-slate-800"
                      >
                        Reset
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      </div>

      {/* Shadow Comparisons (G3) */}
      {shadows.length > 0 && (
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
          <h3 className="mb-3 text-sm font-semibold text-slate-200">Shadow Traffic Comparisons (G3)</h3>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-800 text-slate-400">
                <tr>
                  <th className="py-2 pr-3">Primary</th>
                  <th className="py-2 pr-3">Shadow</th>
                  <th className="py-2 pr-3">Latency (Primary vs Shadow)</th>
                  <th className="py-2 pr-3">Cost ₹</th>
                  <th className="py-2">Shadow Preview</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/70">
                {shadows.map((s) => (
                  <tr key={s.id}>
                    <td className="py-2 pr-3 text-slate-200">{s.primary_provider}/{s.primary_model}</td>
                    <td className="py-2 pr-3 text-cyan-300">{s.shadow_provider}/{s.shadow_model}</td>
                    <td className="py-2 pr-3 text-slate-300">{s.primary_latency_ms}ms vs {s.shadow_latency_ms}ms</td>
                    <td className="py-2 pr-3 text-slate-300">₹{s.primary_cost_inr} vs ₹{s.shadow_cost_inr}</td>
                    <td className="py-2 text-slate-400">{s.shadow_preview?.slice(0, 90)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Live Traces */}
      <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
        <h3 className="mb-3 flex items-center gap-2 text-sm font-semibold text-slate-200">
          <Activity className="h-4 w-4 text-rose-400" /> Recent Traces (PII Redacted)
        </h3>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-800 text-slate-400">
              <tr>
                <th className="py-2 pr-3">Team</th>
                <th className="py-2 pr-3">Route</th>
                <th className="py-2 pr-3">Provider / Model</th>
                <th className="py-2 pr-3">Tokens</th>
                <th className="py-2 pr-3">Cost</th>
                <th className="py-2 pr-3">Latency</th>
                <th className="py-2 pr-3">Flags</th>
                <th className="py-2 pr-3">Status</th>
                <th className="py-2">Preview</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/60">
              {traces.map((t) => (
                <tr key={t.id} className="hover:bg-slate-800/30">
                  <td className="py-2 pr-3 font-medium text-slate-200">{t.team_name || "—"}</td>
                  <td className="py-2 pr-3 text-slate-400">{t.route}</td>
                  <td className="py-2 pr-3 text-slate-200">
                    <span className="font-medium text-cyan-300">{t.provider}</span>/{t.model}
                  </td>
                  <td className="py-2 pr-3 text-slate-300">{t.total_tokens}</td>
                  <td className="py-2 pr-3 text-slate-300">₹{Number(t.cost_inr || 0).toFixed(4)}</td>
                  <td className="py-2 pr-3 text-slate-300">{t.latency_ms} ms</td>
                  <td className="py-2 pr-3">
                    <div className="flex flex-wrap gap-1">
                      {t.cache_hit && <Badge color="emerald">CACHE</Badge>}
                      {t.fallback_used && <Badge color="amber">FALLBACK</Badge>}
                      {t.chaos_triggered && <Badge color="rose">CHAOS</Badge>}
                      {t.pii_redacted_count > 0 && <Badge color="purple">PII:{t.pii_redacted_count}</Badge>}
                      {t.schema_repaired && <Badge color="cyan">REPAIRED</Badge>}
                      {t.blocked && <Badge color="rose">BLOCKED</Badge>}
                    </div>
                  </td>
                  <td className="py-2 pr-3">
                    <span className={t.status_code >= 400 ? "text-rose-400 font-semibold" : "text-emerald-400 font-semibold"}>
                      {t.status_code}
                    </span>
                  </td>
                  <td className="max-w-xs truncate py-2 text-slate-400" title={t.request_preview || ""}>
                    {t.request_preview || t.error_message || "—"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}

function KpiCard({ label, value, accent = "text-white" }: { label: string; value: string | number; accent?: string }) {
  return (
    <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-3">
      <div className="text-[11px] font-medium uppercase tracking-wide text-slate-400">{label}</div>
      <div className={`mt-1 text-xl font-bold ${accent}`}>{value}</div>
    </div>
  );
}

function Badge({ children, color }: { children: React.ReactNode; color: "emerald" | "amber" | "rose" | "purple" | "cyan" }) {
  const map = {
    emerald: "bg-emerald-500/20 text-emerald-300",
    amber: "bg-amber-500/20 text-amber-300",
    rose: "bg-rose-500/20 text-rose-300",
    purple: "bg-purple-500/20 text-purple-300",
    cyan: "bg-cyan-500/20 text-cyan-300",
  };
  return <span className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${map[color]}`}>{children}</span>;
}
