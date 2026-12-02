import Link from "next/link";
import { IndexRepoForm } from "@/components/IndexRepoForm";
import { LoginNotice } from "@/components/LoginNotice";
import { RepoList } from "@/components/RepoList";

export default function Home() {
  return (
    <div className="space-y-10">
      <LoginNotice />
      <section className="max-w-3xl">
        <h1 className="text-3xl font-semibold tracking-tight sm:text-4xl">Understand any codebase in minutes.</h1>
        <p className="mt-3 text-[15px] leading-relaxed text-muted">
          Paste a public GitHub repo. Get a guided tour, ask questions in plain English with answers that cite the exact
          lines, see who calls any function, and find out what a pull request could break before you merge it.
        </p>
        <div className="mt-6">
          <IndexRepoForm />
        </div>
        <p className="mt-3 text-sm">
          Have a pull request?{" "}
          <Link href="/review" className="font-medium text-accent hover:underline">
            Review its impact →
          </Link>
        </p>
      </section>

      <section>
        <h2 className="mb-3 text-sm font-semibold uppercase tracking-wider text-muted">Indexed repos</h2>
        <RepoList />
      </section>
    </div>
  );
}
