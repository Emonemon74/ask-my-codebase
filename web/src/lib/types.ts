// Shapes of the Python API's JSON responses (amc/api.py).

export type RepoMeta = {
  id: string;
  slug: string;
  sha: string;
  ref: string;
  files: number;
  chunks: number;
  indexed_at: string;
  embed_model: string;
};

export type JobStatus = "queued" | "downloading" | "chunking" | "embedding" | "ready" | "error";

export type Job = {
  id: string;
  slug: string;
  status: JobStatus;
  message: string;
  done: number;
  total: number;
  seconds?: number | null;
};

export type Source = {
  n: number;
  path: string;
  start: number;
  end: number;
  kind: string;
  name: string;
  score: number;
  url: string;
  code: string;
};

export type GraphRef = {
  name: string;
  kind: string;
  path: string;
  start: number;
  end: number;
  is_test: boolean;
  url: string;
  line?: number;
  how?: string;
  depth?: number;
};

export type GraphDetail = {
  symbol: GraphRef;
  callers: GraphRef[];
  tested_by: GraphRef[];
  calls: GraphRef[];
  impact: { count: number; files: number; non_test: number; items: GraphRef[] };
};

export type SymbolMatch = { name: string; kind: string; path: string; start: number; is_test: boolean };

export type SymbolResult = { matches: SymbolMatch[]; detail: GraphDetail };

export type Tour = {
  summary: string;
  stack: string[];
  parts: { path: string; purpose: string; url: string }[];
  flow: string[];
  start_here: { path: string; why: string; url: string }[];
  questions: string[];
};

export type Overview = { tour: Tour; dropped_paths: number; notice: string | null };

export type Risk = { level: "high" | "medium" | "low" | "none"; reasons: string[]; callers: number; tested: boolean };

export type TestRef = { id: string; path: string; name: string; framework: string; direct: boolean };

export type ImpactResult = {
  summary: {
    files_changed: number;
    changed_symbols: number;
    affected: number;
    affected_confident: number;
    tests: number;
    depth: number;
  };
  changed: (GraphRef & { risk: Risk })[];
  affected: (GraphRef & { depth: number; via: string[]; confident: boolean })[];
  tests: TestRef[];
  module_level_only: string[];
  not_analysed: string[];
  deleted_files: string[];
  removed_definitions: string[];
  removed_still_called: { name: string; uses: { path: string; line: number; url: string }[] }[];
  docs_drift?: { name: string; mentions: { path: string; line: number; text: string; url: string }[] }[];
  signature_changes?: {
    name: string;
    path: string;
    start: number;
    old: string;
    new: string;
    changes: string[];
    checked_calls: number;
    skipped: string | null;
    broken_calls: { caller: string; path: string; line: number; reason: string; url: string }[];
  }[];
  no_patch?: string[];
  review: string | null;
  notice: string | null;
  repo?: { id: string; slug: string; sha: string };
  pr?: { title: string; number: number; state: string; head_sha: string };
  review_id?: string; // set when a signed-in user's review was saved
};

export type ImpactPending = { status: "indexing"; job: Job; repo_id: string };

export type ChatTurn = { role: "user" | "assistant"; content: string };

export type User = { id: number; login: string; name: string | null; avatar_url: string | null };
export type Me = { user: User | null; login_enabled: boolean };

export type SavedMessage = {
  question: string;
  answer: string;
  sources: Source[];
  graph: GraphDetail[];
  model: string | null;
  first_token_ms: number | null;
  total_ms: number | null;
  created_at: string;
};

export type ConversationSummary = {
  id: string;
  repo_id: string;
  repo_slug: string;
  title: string;
  shared: boolean;
  created_at: string;
  updated_at: string;
};

export type Conversation = ConversationSummary & { share_token: string | null; messages: SavedMessage[] };
export type SharedConversation = Omit<ConversationSummary, "shared"> & { owner: string | null; messages: SavedMessage[] };

export type ReviewSummary = {
  id: string;
  pr_url: string;
  repo_id: string;
  title: string;
  shared: boolean;
  created_at: string;
  changed: number;
  affected: number;
  tests: number;
  likely_broken: number;
};

export type SavedReview = ReviewSummary & { share_token: string | null; result: ImpactResult };
export type SharedReview = Omit<ReviewSummary, "shared"> & { owner: string | null; result: ImpactResult };

export type BotRun = {
  repo: string;
  pr: number;
  head_sha: string;
  status: "queued" | "running" | "done" | "error" | "skipped";
  detail: string;
  summary: { changed_symbols?: number; affected?: number; tests?: number; likely_broken?: number };
  created_at: string;
};
export type BotRuns = { configured: boolean; runs: BotRun[] };

export type HealthItem = {
  name: string;
  kind: string;
  path: string;
  start: number;
  url: string;
  lines?: number;
  callers?: number;
  caller_files?: number;
};
export type HealthReport = {
  repo: RepoMeta;
  summary: { definitions: number; files: number; unused_private: number; unused_public: number; unused_lines: number; untested_public: number | null };
  unused: HealthItem[];
  unused_public: HealthItem[];
  hotspots: HealthItem[];
  untested: HealthItem[];
  notes: string;
};
