"""MCP server: lets Claude Code, Cursor or any MCP client search a GitHub repo.

Run:  uv run amc-mcp          (stdio, for local clients)
Add to Claude Code:  claude mcp add ask-my-codebase -- uv --directory <this repo> run amc-mcp

The client's own model writes the answer; these tools just find the right code.
"""

from mcp.server.mcpserver import MCPServer

from . import callgraph, impact, overview
from .fetch import FetchError
from .registry import Registry, blob_url
from .retrieval import retrieve

mcp = MCPServer(
    "ask-my-codebase", instructions="Search public GitHub repos: index_repo first, then search_code and get_file."
)
registry = Registry()


def _rid(repo: str) -> str:
    rid = registry.resolve(repo)
    if not rid:
        raise ValueError(f"'{repo}' is not indexed. Call index_repo with its GitHub URL first.")
    return rid


@mcp.tool()
def index_repo(url: str) -> str:
    """Download and index a public GitHub repo (e.g. https://github.com/owner/repo).
    Takes from a few seconds to a few minutes. Re-indexing the same commit is instant."""
    try:
        job = registry.start(url, background=False)
    except FetchError as e:
        return f"Error: {e}"
    if job.status == "error":
        return f"Error: {job.message}"
    return f"Indexed {job.slug} as '{job.id}': {job.message}"


@mcp.tool()
def list_repos() -> str:
    """List repos that are already indexed."""
    repos = registry.list()
    if not repos:
        return "No repos indexed yet."
    return "\n".join(
        f"- {m['slug']} @ {m['sha'][:7]} ({m['files']} files, {m['chunks']} pieces) id={m['id']}" for m in repos
    )


@mcp.tool()
def repo_overview(repo: str) -> str:
    """A guided tour of an indexed repo: what it does, its main parts, how it works end to end,
    the 5 files to read first, and the most-used files. Call this before diving into a new repo."""
    idx = registry.get(_rid(repo))
    o = overview.get_overview(idx)
    t = o["tour"]
    lines = [f"# {idx.meta['slug']} @ {idx.meta['sha'][:7]}"]
    if o["notice"]:
        lines.append(f"(note: {o['notice']})")
    if t["summary"]:
        lines.append(t["summary"])
    if t["stack"]:
        lines.append("Stack: " + ", ".join(t["stack"]))
    if t["parts"]:
        lines.append("\n## Main parts\n" + "\n".join(f"- {p['path']}: {p['purpose']}" for p in t["parts"]))
    if t["flow"]:
        lines.append("\n## How it works\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(t["flow"], 1)))
    lines.append("\n## Start here\n" + "\n".join(f"- {p['path']}: {p['why']}" for p in t["start_here"]))
    keys = o["facts"]["key_files"]
    lines.append(
        "\n## Most-used files (by how many other files use what they define)\n"
        + "\n".join(f"- {k['path']} ({int(k['used_by_score'])}): {', '.join(k['defines'][:6])}" for k in keys)
    )
    return "\n".join(lines)


@mcp.tool()
def who_calls(repo: str, symbol: str, path: str | None = None) -> str:
    """Call graph for a function or class: who calls it (with file and line), what it calls,
    which tests use it, and how much code could be affected if it changes (up to 3 levels).
    Use before changing or deleting a function. Static, name-based analysis."""
    idx = registry.get(_rid(repo))
    graph = callgraph.get_graph(idx)
    found = graph.find(symbol, path)
    if not found:
        return f"No function or class named '{symbol}' found."
    out = [callgraph.facts_text(callgraph.describe(graph, found[0], idx.meta, blob_url))]
    if len(found) > 1:
        out.append(
            "Other definitions with this name: "
            + ", ".join(f"{n.path}:{n.start}" for n in found[1:6])
            + " (pass `path` to pick one)"
        )
    return "\n".join(out)


@mcp.tool()
def change_impact(repo: str, diff: str, depth: int = 3) -> str:
    """What could this change break, and which tests should run? Pass a unified diff (`git diff` output)
    and the repo indexed at the commit AFTER the change. Returns changed functions with risk, the callers
    that could be affected, and runnable test ids. Lists come from the call graph (static analysis)."""
    idx = registry.get(_rid(repo))
    return impact.format_text(impact.analyse(idx, diff, depth=max(1, min(depth, 5))))


@mcp.tool()
def search_code(repo: str, query: str, k: int = 8, path_prefix: str | None = None) -> str:
    """Find the code most relevant to a plain-English question or an identifier.
    `repo` can be 'owner/name' or a GitHub URL. Optional `path_prefix` limits results to a folder."""
    idx = registry.get(_rid(repo))
    hits = retrieve(idx, query, k=max(1, min(k, 20)), path_prefix=path_prefix).hits
    if not hits:
        return "No matches."
    out = []
    for n, h in enumerate(hits, 1):
        c = h.chunk
        title = f"[{n}] {c.path}:{c.start}-{c.end}" + (f" {c.kind} {c.name}" if c.name else "")
        out.append(f"{title}\n{blob_url(idx.meta, c.path, c.start, c.end)}\n```\n{c.text}\n```")
    return "\n\n".join(out)


@mcp.tool()
def get_file(repo: str, path: str, start: int = 1, end: int | None = None) -> str:
    """Read a file (or a line range of it) from an indexed repo."""
    idx = registry.get(_rid(repo))
    text = idx.file_text(path)
    if text is None:
        return f"File '{path}' not found (only source/text files are stored)."
    lines = text.splitlines()
    end = min(end or len(lines), len(lines), start + 499)
    return "\n".join(f"{i:>5}  {lines[i - 1]}" for i in range(max(1, start), end + 1))


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
