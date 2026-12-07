# Version baseline

Pinned baseline for the initial browser-only deployment created on 2026-12-07.

| Component | Version | Purpose |
|---|---:|---|
| Node.js | 24.x | Cloud runtime used by GitHub Actions and Vercel |
| Next.js | 16.5.1 | Full-stack React framework |
| React | 19.3.1 | UI runtime |
| React DOM | 19.3.1 | Web renderer |
| TypeScript | 7.0.2 | Type checking and source language |
| @types/node | 24.19.4 | Node 24 type definitions |
| @types/react | 19.3.3 | React type definitions |
| @types/react-dom | 19.3.0 | React DOM type definitions |

## How this is checked without a local machine

The repository contains `.github/workflows/verify.yml`.

On every push to `main`, GitHub Actions:

1. creates an Ubuntu runner in GitHub's cloud;
2. installs Node.js 24;
3. prints Node and npm versions;
4. installs the pinned packages from `package.json`;
5. prints the installed Next.js, React, React DOM and TypeScript versions;
6. runs `npm run typecheck`;
7. runs `npm run build`.

The result is visible entirely in the browser under **GitHub -> repository -> Actions -> Verify web foundation**.
