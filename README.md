# Agentic Bill Review Web

Client-facing web foundation for the Open Telco IT Agentic Bill Review demo.

## Phase 0 goal

Validate the browser-only delivery path:

**GitHub Web -> GitHub Actions -> Vercel -> Next.js / TypeScript -> `/api/health`**

No Supabase, PBC or Anthropic call is made in this phase.

## Stack pinned for this starter

- Next.js `16.5.1`
- React / React DOM `19.3.1`
- TypeScript `7.0.2`
- Node.js `24.x` on GitHub Actions and Vercel

## Repository structure

```text
agentic-bill-review-web/
├── .env.example
├── .github/
│   └── workflows/
│       └── verify.yml
├── .gitignore
├── next-env.d.ts
├── next.config.ts
├── package.json
├── README.md
├── tsconfig.json
└── src/
    ├── app/
    │   ├── api/
    │   │   └── health/
    │   │       └── route.ts
    │   ├── globals.css
    │   ├── layout.tsx
    │   └── page.tsx
    ├── components/
    │   └── status-card.tsx
    └── lib/
        └── app-config.ts
```

## Browser-only setup

1. Create a private GitHub repository named `agentic-bill-review-web`.
2. Upload/create these files at the repository root, preserving the paths above.
3. GitHub Actions will run `npm install`, TypeScript checking and `next build` on GitHub-hosted infrastructure.
4. In Vercel, choose **Add New -> Project -> Import Git Repository**.
5. Select `agentic-bill-review-web`.
6. Keep the detected framework as **Next.js**.
7. In Vercel Project Settings -> Build and Deployment, set Node.js to `24.x`.
8. Deploy and open `<deployment-url>/api/health`.

The health endpoint returns the real Node.js version running on Vercel plus whether future integrations have been configured.

## Secrets

Never commit `.env`, `.env.local` or any real API key. `.env.example` is intentionally safe and contains only empty placeholders.

## Next phase

Phase 1 will connect the existing remote Customer Bill, Bill Review and Product Catalog APIs in read-only mode before enabling Anthropic.
