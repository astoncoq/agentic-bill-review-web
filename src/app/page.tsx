import { StatusCard } from "@/components/status-card";
import { appConfig } from "@/lib/app-config";

export default function Home() {
  return (
    <main className="shell">
      <section className="hero">
        <div className="eyebrow">{appConfig.subtitle}</div>
        <h1>{appConfig.name}</h1>
        <p className="hero__copy">
          Web foundation for the customer-facing demo. This first deployment validates
          GitHub → Vercel → Next.js/TypeScript before connecting any PBC or LLM.
        </p>
        <div className="hero__actions">
          <a className="button" href="/api/health">
            Open health endpoint
          </a>
          <span className="phase">{appConfig.phase}</span>
        </div>
      </section>

      <section className="grid" aria-label="Platform status">
        <StatusCard
          title="Web application"
          description="Next.js App Router and TypeScript are running on Vercel."
          status="ready"
        />
        <StatusCard
          title="Customer Bill PBC"
          description="TMF678 / bill-calculation integration will be connected in Phase 1."
          status="pending"
        />
        <StatusCard
          title="Bill Review PBC"
          description="Review API and deterministic review engine will be connected in Phase 1."
          status="pending"
        />
        <StatusCard
          title="Product Catalog"
          description="Existing TMF620 catalog API in Supabase will be connected in Phase 1."
          status="pending"
        />
        <StatusCard
          title="Agentic layer"
          description="Orchestrator, Bill Reviewer and Bill Corrector will be enabled after API validation."
          status="pending"
        />
        <StatusCard
          title="Human-in-the-loop"
          description="G1 hold, G2 source correction and G3 release controls will follow."
          status="pending"
        />
      </section>

      <section className="principle">
        <div>
          <span className="principle__label">Architecture principle</span>
          <h2>Agents reason. PBCs decide deterministically.</h2>
        </div>
        <p>
          The web layer will orchestrate the experience without moving bill calculation,
          anomaly detection, lifecycle rules or catalog data into the LLM.
        </p>
      </section>
    </main>
  );
}
