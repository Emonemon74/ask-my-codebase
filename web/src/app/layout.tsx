import type { Metadata } from "next";
import { Geist, Geist_Mono } from "next/font/google";
import { Header } from "@/components/Header";
import "./globals.css";

const geistSans = Geist({ variable: "--font-geist-sans", subsets: ["latin"] });
const geistMono = Geist_Mono({ variable: "--font-geist-mono", subsets: ["latin"] });

export const metadata: Metadata = {
  title: { default: "Ask My Codebase", template: "%s · Ask My Codebase" },
  description:
    "Ask plain-English questions about any GitHub repo, explore its call graph, and see what a pull request could break.",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en" className={`${geistSans.variable} ${geistMono.variable} h-full antialiased`}>
      <body className="flex min-h-full flex-col font-sans">
        <Header />
        <main className="mx-auto w-full max-w-6xl flex-1 px-5 py-8">{children}</main>
        <footer className="border-t border-line py-6 text-center text-xs text-muted">
          Static analysis + local embeddings + an LLM that only explains computed facts.{" "}
          <a className="underline" href="https://github.com/Emonemon74/ask-my-codebase" target="_blank" rel="noopener">
            Source on GitHub
          </a>
        </footer>
      </body>
    </html>
  );
}
