"use client";

import { useState } from "react";

type View = "split" | "agent" | "billing";

export default function Home() {
  const [view, setView] = useState<View>("split");
  return (
    <main className="shell">
      <header className="topbar">
        <div>
          <div className="eyebrow">OPEN TELCO IT · AGENTIC ODA ENABLER</div>
          <h1>Agentic Bill Review</h1>
        </div>
        <div className="controls">
          <button className={view === "split" ? "active" : ""} onClick={() => setView("split")}>Vista demo</button>
          <button className={view === "agent" ? "active" : ""} onClick={() => setView("agent")}>Agentes</button>
          <button className={view === "billing" ? "active" : ""} onClick={() => setView("billing")}>Facturación</button>
          <a href="/storyboard.html" target="_blank" rel="noreferrer">Guion BR1</a>
        </div>
      </header>
      <section className={`workspace ${view}`}>
        {(view === "split" || view === "agent") && (
          <div className="panel agentPanel">
            <div className="panelTitle"><span>Orchestrator + Bill Reviewer + Bill Corrector</span><a href="/agent.html" target="_blank">Abrir ↗</a></div>
            <iframe title="Agentic Bill Review" src="/agent.html" />
          </div>
        )}
        {(view === "split" || view === "billing") && (
          <div className="panel billingPanel">
            <div className="panelTitle"><span>Customer Bill PBC · TMFC031 · TMF678</span><a href="/billing.html" target="_blank">Abrir ↗</a></div>
            <iframe title="Billing Operations" src="/billing.html" />
          </div>
        )}
      </section>
      <footer>Demo BR1 · ciclo 2026-12-D01 · PBCs deterministas + agentes + human-in-the-loop</footer>
    </main>
  );
}
