import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Tomato AI Platform — LLM Gateway & Control Plane",
  description: "OpenAI-compatible LLM gateway, routing, guardrails, semantic cache, prompt registry, evals, and observability.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className="dark">
      <body className="min-h-screen bg-slate-950 text-slate-100 antialiased">
        {children}
      </body>
    </html>
  );
}
