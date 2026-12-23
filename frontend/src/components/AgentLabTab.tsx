"use client";

import React, { useState } from "react";
import { Bot, Send, Terminal, Wrench } from "lucide-react";

interface Props {
  orders: any[];
  tickets: any[];
  onRefresh: () => void;
}

export function AgentLabTab({ orders, tickets, onRefresh }: Props) {
  const [msg, setMsg] = useState("My order ORD-101 arrived spilled. Please check and issue a refund.");
  const [reply, setReply] = useState<any>(null);
  const [loading, setLoading] = useState(false);

  const [labOut, setLabOut] = useState<string>("");
  const [labBusy, setLabBusy] = useState(false);

  async function sendAgentChat(e: React.FormEvent) {
    e.preventDefault();
    if (!msg.trim()) return;
    setLoading(true);
    try {
      const res = await fetch("/api/agent/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: msg }),
      });
      const data = await res.json();
      setReply(data);
      onRefresh();
    } finally {
      setLoading(false);
    }
  }

  async function runGatewayProbe(mode: "chaos" | "pii" | "mcp") {
    setLabBusy(true);
    try {
      if (mode === "mcp") {
        const res = await fetch("/mcp", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            jsonrpc: "2.0",
            id: 1,
            method: "tools/call",
            params: { name: "which_team_spent_most", arguments: {} },
          }),
        });
        setLabOut(JSON.stringify(await res.json(), null, 2));
        return;
      }

      const headers: Record<string, string> = {
        "Content-Type": "application/json",
        Authorization: "Bearer tmt_admin_demo_key_001",
      };
      let prompt = "Say hello from Tomato Gateway.";
      if (mode === "chaos") {
        headers["X-Tomato-Chaos"] = "fail-provider=groq";
        prompt = "Reply in one short sentence confirming failover worked.";
      } else if (mode === "pii") {
        prompt =
          "Customer Aarav phone +91-9876543210, email aarav@tomato.in, PAN ABCDE1234F, आधार २३४५ ६७८९ ०१२३ asked about delivery.";
      }
      const res = await fetch("/v1/chat/completions", {
        method: "POST",
        headers,
        body: JSON.stringify({
          model: "auto",
          messages: [{ role: "user", content: prompt }],
        }),
      });
      setLabOut(JSON.stringify(await res.json(), null, 2));
      onRefresh();
    } finally {
      setLabBusy(false);
    }
  }

  return (
    <div className="space-y-6">
      <div className="grid gap-4 lg:grid-cols-2">
        {/* Refund Agent Chat */}
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-3">
          <h2 className="flex items-center gap-2 text-base font-semibold text-white">
            <Bot className="h-4 w-4 text-rose-400" /> Tomato Refund-Resolution Agent (M8)
          </h2>
          <p className="text-xs text-slate-400">
            Talks exclusively through <code className="text-cyan-300">/v1/chat/completions</code> using the active prompt from the Prompt Registry.
          </p>

          <form onSubmit={sendAgentChat} className="flex gap-2">
            <input
              value={msg}
              onChange={(e) => setMsg(e.target.value)}
              className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
            />
            <button
              disabled={loading}
              className="inline-flex items-center gap-1.5 rounded-lg bg-rose-600 px-3 py-2 text-xs font-semibold text-white hover:bg-rose-500 disabled:opacity-50"
            >
              <Send className="h-3.5 w-3.5" /> {loading ? "Running..." : "Send"}
            </button>
          </form>

          <div className="flex flex-wrap gap-1.5">
            {[
              "My order ORD-101 arrived spilled. Please refund me.",
              "Order ORD-103 worth 1850 INR had missing items.",
              "Can I get a refund for ORD-102 delivered 9 days ago?",
            ].map((q) => (
              <button
                key={q}
                onClick={() => setMsg(q)}
                className="rounded border border-slate-800 bg-slate-950 px-2 py-1 text-[11px] text-slate-300 hover:border-slate-700"
              >
                {q.slice(0, 46)}...
              </button>
            ))}
          </div>

          {reply && (
            <div className="space-y-2 rounded-lg border border-slate-800 bg-slate-950 p-3 text-xs">
              <div className="flex items-center justify-between text-[11px] text-slate-400">
                <span>Prompt Version: v{reply.prompt_version}</span>
                <span>Traces: {(reply.trace_ids || []).length}</span>
              </div>
              <div className="text-sm text-white">{reply.answer}</div>
              {(reply.tool_calls || []).length > 0 && (
                <div className="space-y-1 border-t border-slate-800 pt-2">
                  <div className="flex items-center gap-1 text-[11px] font-semibold text-amber-300">
                    <Wrench className="h-3 w-3" /> Tools Executed
                  </div>
                  {reply.tool_calls.map((tc: any, i: number) => (
                    <pre key={i} className="overflow-x-auto rounded bg-slate-900 p-2 font-mono text-[11px] text-slate-300">
                      {tc.tool}({JSON.stringify(tc.arguments)}) → {JSON.stringify(tc.result)}
                    </pre>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>

        {/* Gateway Chaos / PII / MCP Lab */}
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-3">
          <h2 className="flex items-center gap-2 text-base font-semibold text-white">
            <Terminal className="h-4 w-4 text-cyan-400" /> Gateway & MCP Quick Lab
          </h2>
          <p className="text-xs text-slate-400">
            Verify chaos failover, English + Hindi PII redaction, and the MCP server directly from your browser.
          </p>
          <div className="flex flex-wrap gap-2">
            <button
              disabled={labBusy}
              onClick={() => runGatewayProbe("chaos")}
              className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-1.5 text-xs font-semibold text-amber-300 hover:bg-amber-500/20"
            >
              Test Chaos Failover (groq → gemini)
            </button>
            <button
              disabled={labBusy}
              onClick={() => runGatewayProbe("pii")}
              className="rounded-lg border border-purple-500/40 bg-purple-500/10 px-3 py-1.5 text-xs font-semibold text-purple-300 hover:bg-purple-500/20"
            >
              Test PII Redaction (EN + Hindi)
            </button>
            <button
              disabled={labBusy}
              onClick={() => runGatewayProbe("mcp")}
              className="rounded-lg border border-cyan-500/40 bg-cyan-500/10 px-3 py-1.5 text-xs font-semibold text-cyan-300 hover:bg-cyan-500/20"
            >
              Query MCP: Top Spend Team
            </button>
          </div>
          {labOut && (
            <pre className="max-h-72 overflow-auto rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-[11px] text-emerald-300">
              {labOut}
            </pre>
          )}
        </div>
      </div>

      {/* Mock Orders & Refund Tickets */}
      <div className="grid gap-4 lg:grid-cols-2">
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
          <h3 className="mb-2 text-sm font-semibold text-white">Mock Orders DB</h3>
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-800 text-slate-400">
              <tr>
                <th className="py-1.5 pr-2">Order</th>
                <th className="py-1.5 pr-2">Items</th>
                <th className="py-1.5 pr-2">Amount</th>
                <th className="py-1.5">Status</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/60">
              {orders.map((o) => (
                <tr key={o.order_id}>
                  <td className="py-1.5 pr-2 font-mono text-cyan-300">{o.order_id}</td>
                  <td className="py-1.5 pr-2 text-slate-200">{o.item_summary}</td>
                  <td className="py-1.5 pr-2 text-slate-300">₹{o.amount_inr}</td>
                  <td className="py-1.5 text-slate-300">{o.status}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
          <h3 className="mb-2 text-sm font-semibold text-white">Refund Tickets Created</h3>
          {tickets.length === 0 ? (
            <p className="text-xs text-slate-500">No tickets yet — ask the Refund Agent about ORD-101 or ORD-103.</p>
          ) : (
            <div className="space-y-2">
              {tickets.map((tk) => (
                <div key={tk.id} className="rounded border border-slate-800 bg-slate-950 p-2 text-xs">
                  <span className="font-mono font-bold text-cyan-300">{tk.order_id}</span> ·{" "}
                  <span className="font-semibold text-emerald-300">{tk.action}</span> · ₹{tk.refund_amount_inr}
                  <div className="text-slate-400">{tk.reason}</div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
