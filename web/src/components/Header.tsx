import Link from "next/link";
import { UserMenu } from "./UserMenu";

export function Header() {
  return (
    <header className="border-b border-line bg-surface">
      <nav className="mx-auto flex max-w-6xl items-center gap-6 px-5 py-3 text-sm">
        <Link href="/" className="flex items-center gap-2 font-semibold tracking-tight">
          <span aria-hidden className="grid h-6 w-6 place-items-center rounded-md bg-accent text-xs text-accent-ink">
            {"{}"}
          </span>
          Ask My Codebase
        </Link>
        <Link href="/" className="text-muted hover:text-ink">
          Repos
        </Link>
        <Link href="/review" className="text-muted hover:text-ink">
          Review a PR
        </Link>
        <Link href="/bot" className="text-muted hover:text-ink">
          PR bot
        </Link>
        <a
          href="https://github.com/Emonemon74/ask-my-codebase"
          target="_blank"
          rel="noopener"
          className="ml-auto text-muted hover:text-ink"
        >
          GitHub ↗
        </a>
        <UserMenu />
      </nav>
    </header>
  );
}
