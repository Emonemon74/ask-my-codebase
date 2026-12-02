# Ask My Codebase: web app

Next.js 16 (App Router, React 19, TypeScript, Tailwind 4) front end for the Python API in the repo root.
The browser only talks to this app; `/api/*` is proxied to the API (see `next.config.ts`).

```bash
npm install
npm run dev          # http://localhost:3010, expects the API on http://127.0.0.1:8020
API_URL=https://your-api.example npm run build && npm start   # production
npm run lint && npm run typecheck
```

| Route | What it is |
|---|---|
| `/` | index a repo (live progress) and the list of indexed repos |
| `/repos/[id]` | repo tour + streaming chat with cited sources and call-graph diagrams |
| `/repos/[id]/graph?name=&path=` | interactive call-graph explorer (click a function to move to it; the URL is shareable) |
| `/review?pr=<url>` | pull-request impact review: changed functions, likely broken calls, affected callers, tests to run |

`src/lib/types.ts` mirrors the API's JSON; `src/lib/api.ts` has the fetch helpers and the Server-Sent Events reader.
