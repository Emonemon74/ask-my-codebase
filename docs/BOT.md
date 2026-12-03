# PR bot (GitHub App)

Install it on a repository and every pull request gets one comment, updated on each push:

- **Changed functions** with a risk level and the reasons (callers, other folders, no test reaches it, public API)
- **Likely broken**: functions the PR deletes that the new code still calls, with file and line
- **Could be affected**: callers up to 3 levels away (guesses marked *uncertain*)
- **Tests to run** as one command
- a short **AI review**, written from those lists (the lists never come from the AI)

## How it works

```
GitHub ──pull_request webhook──▶ POST /api/github/webhook
   │                               1. verify X-Hub-Signature-256 (HMAC of the raw body) → 401 if wrong
   │                               2. ignore: other events, drafts, closed PRs, private repos
   │                               3. BotRun row, unique per (repo, PR, head commit) → redeliveries do nothing
   │                               4. answer 202 right away; the job runs on an RQ worker (or a thread)
   │
   ◀── "Analysing…" comment ───── job: App JWT (RS256) → installation token (cached ~1 h)
   │                                    → fetch PR + diff → index the head commit → change impact
   ◀── the same comment, edited ──      → optional AI review (sanitised) → edit the comment
```

- **One comment per PR**: later pushes edit it (its id is stored with the runs).
- **Superseded commits**: if a newer push arrived while a job waited, the old job stops and the newer one comments.
- **Failures** turn the comment into "The analysis failed for this commit…" instead of leaving "Analysing…"; a
  redelivery of that commit retries it.
- **Private repositories are skipped.** Indexed code is visible on the site (repo list, search, Q&A), so private code
  must not be indexed until per-user access control exists (roadmap Phase C).
- **Prompt injection:** the AI reads the diff, which the PR author controls. Its text is posted only after removing
  HTML, images, links and @mentions (so it can't ping people or show phishing links), inside a section labelled as
  AI-written. The facts above it come from static analysis, not the AI.
- **Permissions:** contents read, pull requests write, metadata read. Nothing else.

## Set it up

You need the app running at a public HTTPS address (see the README's *Deploy*), or a tunnel for local testing:

```bash
cloudflared tunnel --url http://localhost:8020        # prints https://<random>.trycloudflare.com
```

Then create the App in one click (GitHub's manifest flow):

```bash
uv run amc-bot-setup --webhook-url https://<your-domain>/api/github/webhook --write-env
#   add --org <name> to create it under an organisation; --name to pick another App name
```

A local page opens and sends the App's settings to GitHub; click **Create GitHub App**. GitHub returns the App's id,
private key and webhook secret to the local page, which saves them to `data/github-app.pem` and
`data/github-app.env` (readable only by you) and, with `--write-env`, adds them to `.env`. Restart the API, then open the
install link it prints and choose a **public** repository. Open a pull request: the comment appears within a minute.

In production (`docker-compose.prod.yml`) put the three values in `deploy/.env.prod` instead:
`GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY` (the PEM with `\n` for newlines) and `GITHUB_WEBHOOK_SECRET`.

Optional settings: `BOT_REVIEW_DRAFTS=true` (also analyse drafts), `BOT_AI_REVIEW=false` (lists only).

### Beta users

The App is created **public** (`--private` makes it installable only by you), so beta users install it from
`https://github.com/apps/<app-name>/installations/new` on their own public repositories. Two settings keep a public
App from using up the LLM quota:

- `BOT_ALLOWED_OWNERS=you,friend1,friend2`: the bot only analyses repos of these users/orgs (empty = anyone).
  Others' pull requests are recorded as skipped and get no comment.
- `BOT_DAILY_RUNS_PER_OWNER=30`: analyses per repo owner per UTC day (0 = unlimited).

## Watching it

- `/bot` on the website lists recent runs (public repos only) and whether the App is configured.
- Grafana *PR bot* row: analyses by result (done / error / superseded) and webhooks by event and response.
  Rejected webhooks are counted as `event="unverified"`, never under the request's own header (anyone can send
  any value there, and unbounded label values would grow Prometheus without limit).

## Verified

- 20 tests with GitHub faked: beta allowlist and daily limit, signatures (missing, wrong secret, tampered body), ignored events, drafts, private repos,
  the analysing → result comment flow, installation token used and reset, redelivery, one comment across pushes,
  superseded commits, failure + retry, AI-text sanitising, untrusted paths in code spans, App JWT claims, token
  caching/refresh, the Redis-worker path, and metric labels.
- 6 tests for the one-click setup: requested permissions, public/private App, the manifest form, forged state refused, credentials saved
  with owner-only permissions and never shown.
- A real run on `pallets/itsdangerous#378` (real PR data, real indexing, real AI review; the comment printed instead of
  posted): finished in about 3 s.
- Not yet verified: a real GitHub App delivering real webhooks (needs a public URL; one-time setup above).
