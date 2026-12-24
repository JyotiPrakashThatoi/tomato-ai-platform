"use client";

import React, { useState } from "react";
import { ArrowUpCircle, FlaskConical, Play } from "lucide-react";

interface Props {
  prompts: any[];
  datasets: any[];
  runs: any[];
  onRefresh: () => void;
}

export function PromptsEvalsTab({ prompts, datasets, runs, onRefresh }: Props) {
  const [slug, setSlug] = useState("refund_agent_system");
  const [template, setTemplate] = useState("");
  const [running, setRunning] = useState(false);

  async function handleAddVersion(e: React.FormEvent) {
    e.preventDefault();
    if (!template.trim()) return;
    await fetch("/api/admin/prompts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ slug, template, variables: ["brand"] }),
    });
    setTemplate("");
    onRefresh();
  }

  async function handlePromote(pSlug: string, version: number) {
    await fetch(`/api/admin/prompts/${pSlug}/promote`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ version }),
    });
    onRefresh();
  }

  const hasActiveRun = runs.some((r) => r.status === "queued" || r.status === "running");

  async function handleTriggerEval(datasetId: string) {
    setRunning(true);
    try {
      await fetch("/api/admin/evals/runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dataset_id: datasetId,
          prompt_slug: "refund_agent_system",
          versions: [1, 2],
          models: ["groq/openai/gpt-oss-20b", "gemini/gemini-3.5-flash-lite"],
        }),
      });
      onRefresh();
    } finally {
      setRunning(false);
    }
  }

  return (
    <div className="space-y-6">
      {/* Prompt Registry */}
      <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-4">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-base font-semibold text-white">Prompt Registry (Zero-Deploy Promotion)</h2>
            <p className="text-xs text-slate-400">Promote any prompt version live; Redis cache invalidates immediately.</p>
          </div>
        </div>

        {prompts.map((p) => (
          <div key={p.slug} className="space-y-2 rounded-lg border border-slate-800 bg-slate-950 p-3">
            <div className="flex items-center justify-between">
              <div>
                <span className="font-mono text-sm font-bold text-cyan-300">{p.slug}</span>
                <span className="ml-2 rounded bg-emerald-500/20 px-2 py-0.5 text-[11px] font-semibold text-emerald-300">
                  LIVE: v{p.active_version}
                </span>
              </div>
            </div>
            <div className="grid gap-2 md:grid-cols-2">
              {(p.versions || []).map((v: any) => {
                const isLive = v.version === p.active_version;
                return (
                  <div
                    key={v.id}
                    className={`rounded-lg border p-3 text-xs ${
                      isLive ? "border-emerald-500/50 bg-emerald-950/20" : "border-slate-800 bg-slate-900/70"
                    }`}
                  >
                    <div className="mb-1.5 flex items-center justify-between">
                      <span className="font-semibold text-white">Version v{v.version}</span>
                      {!isLive ? (
                        <button
                          onClick={() => handlePromote(p.slug, v.version)}
                          className="inline-flex items-center gap-1 rounded bg-cyan-600 px-2 py-0.5 text-[11px] font-semibold text-white hover:bg-cyan-500"
                        >
                          <ArrowUpCircle className="h-3 w-3" /> Promote Live
                        </button>
                      ) : (
                        <span className="text-[11px] font-semibold text-emerald-400">ACTIVE</span>
                      )}
                    </div>
                    <pre className="whitespace-pre-wrap font-mono text-[11px] text-slate-300">{v.template}</pre>
                  </div>
                );
              })}
            </div>
          </div>
        ))}

        <form onSubmit={handleAddVersion} className="space-y-2 border-t border-slate-800 pt-3">
          <div className="text-xs font-medium text-slate-300">Create New Prompt Version</div>
          <div className="flex gap-2">
            <input
              value={slug}
              onChange={(e) => setSlug(e.target.value)}
              className="w-56 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-white"
            />
            <input
              value={template}
              onChange={(e) => setTemplate(e.target.value)}
              placeholder="New template with {{brand}} variable..."
              className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-white"
            />
            <button className="rounded-lg bg-slate-800 px-3 py-1.5 text-xs font-semibold text-white hover:bg-slate-700">
              Save Version
            </button>
          </div>
        </form>
      </div>

      {/* Eval Datasets & Comparison Runs */}
      <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-4">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="flex items-center gap-2 text-base font-semibold text-white">
              <FlaskConical className="h-4 w-4 text-amber-400" /> Eval Runner (v1 vs v2 across Groq & Gemini)
            </h2>
            <p className="text-xs text-slate-400">Compares prompt versions across 2 real models on accuracy, latency, and ₹ cost.</p>
          </div>
          {datasets[0] && (
            <button
              disabled={running || hasActiveRun}
              onClick={() => handleTriggerEval(datasets[0].id)}
              className="inline-flex items-center gap-1.5 rounded-lg bg-amber-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-amber-500 disabled:opacity-50"
            >
              <Play className="h-3.5 w-3.5" />{" "}
              {running || hasActiveRun ? "Running Eval (auto-updating)..." : `Run Eval (${datasets[0].name})`}
            </button>
          )}
        </div>

        {runs.map((run) => (
          <div key={run.id} className="rounded-lg border border-slate-800 bg-slate-950 p-3">
            <div className="mb-2 flex items-center justify-between text-xs">
              <span className="font-mono text-slate-300">Run {run.id.slice(0, 8)} · {run.prompt_slug}</span>
              <span
                className={`rounded px-2 py-0.5 font-semibold ${
                  run.status === "completed" ? "bg-emerald-500/20 text-emerald-300" : "bg-amber-500/20 text-amber-300"
                }`}
              >
                {run.status.toUpperCase()}
              </span>
            </div>
            {run.summary?.comparisons && (
              <table className="w-full text-left text-xs">
                <thead className="border-b border-slate-800 text-slate-400">
                  <tr>
                    <th className="py-1.5 pr-3">Prompt</th>
                    <th className="py-1.5 pr-3">Model</th>
                    <th className="py-1.5 pr-3">Accuracy</th>
                    <th className="py-1.5 pr-3">Avg Latency</th>
                    <th className="py-1.5">Total Cost ₹</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60">
                  {run.summary.comparisons.map((c: any, idx: number) => (
                    <tr key={idx}>
                      <td className="py-1.5 pr-3 font-semibold text-cyan-300">v{c.prompt_version}</td>
                      <td className="py-1.5 pr-3 text-slate-200">{c.model}</td>
                      <td className="py-1.5 pr-3 text-emerald-300 font-semibold">
                        {(Number(c.accuracy) * 100).toFixed(0)}% ({c.passed_cases}/{c.total_cases})
                      </td>
                      <td className="py-1.5 pr-3 text-slate-300">{c.avg_latency_ms} ms</td>
                      <td className="py-1.5 text-slate-300">₹{Number(c.total_cost_inr).toFixed(5)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}
