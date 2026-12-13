/**
 * M03 · the front door: paste a repository link.
 *
 * The same page is the no-repo path (FR-3.18): a student with nothing to
 * paste is told that is fine, and nothing about the rest of the platform
 * waits on it. A missing repo never changes a score.
 */

import { useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";

import { Button, Card, ErrorNote } from "@ai/core";

import { M03Error, knownRepos, useConnectGitHub, useGitHubRepos, useSubmitRepo } from "../api";

export function RepoPage() {
  const [target, setTarget] = useState("");
  const [params] = useSearchParams();
  const [showRepos, setShowRepos] = useState(params.get("github") === "connected");
  const [search, setSearch] = useState("");
  const [submittedSearch, setSubmittedSearch] = useState("");
  const connect = useConnectGitHub();
  const repos = useGitHubRepos(showRepos, submittedSearch);
  const submit = useSubmitRepo();
  const navigate = useNavigate();
  const earlier = knownRepos();

  const analyse = (value: string) => submit.mutate(value, { onSuccess: (res) => navigate(`/github/${res.id}`) });
  const go = (event: React.FormEvent) => {
    event.preventDefault();
    if (!target.trim()) return;
    analyse(target);
  };

  const named = submit.error instanceof M03Error ? submit.error.named : null;

  return (
    <div className="mx-auto max-w-3xl">
      <p className="rule-label">GitHub</p>
      <h1 className="mt-1 text-title font-semibold text-ink">Questions about your own code</h1>
      <p className="mt-2 max-w-2xl text-ink-soft">
        Paste a link to a repository you built. We read it without running it, find the decisions you
        made in it, and turn them into questions an interviewer could ask. This never scores you, and a
        repository you leave out changes nothing.
      </p>

      <form onSubmit={go} className="mt-6 flex flex-col gap-3 sm:flex-row">
        <input
          value={target}
          onChange={(e) => setTarget(e.target.value)}
          placeholder="https://github.com/you/your-project"
          aria-label="Repository link"
          className="min-w-0 flex-1 rounded-lg border border-line bg-surface px-3 py-2 text-ink"
        />
        <Button type="submit" disabled={!target.trim() || submit.isPending}>
          {submit.isPending ? "Reading…" : "Analyse"}
        </Button>
      </form>

      <section className="mt-6 space-y-3" aria-label="GitHub repositories">
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" disabled={connect.isPending} onClick={() => connect.mutate()}>
            {connect.isPending ? "Connecting…" : "Connect GitHub"}
          </Button>
          {!showRepos && <Button variant="ghost" onClick={() => setShowRepos(true)}>Browse public repositories</Button>}
        </div>
        {params.get("github") === "failed" && <ErrorNote message="GitHub connection did not complete. Try again or paste a link." />}
        {connect.error && <ErrorNote message={connect.error.message} />}
        {repos.isFetching && <p role="status" className="text-sm text-ink-soft">Loading repositories…</p>}
        {repos.error && <ErrorNote message={repos.error.message} onRetry={() => void repos.refetch()} />}
        {repos.data && (
          <>
            <form className="flex flex-wrap gap-2" onSubmit={(event) => { event.preventDefault(); setSubmittedSearch(search.trim()); }}>
              <input type="search" aria-label="Search public repositories" placeholder="Search public repositories"
                className="min-w-0 rounded-lg border border-line bg-surface px-3 py-2 text-ink"
                value={search} onChange={(event) => setSearch(event.target.value)} />
              <Button type="submit" variant="secondary">Search</Button>
            </form>
            {repos.data.repos.length === 0 && <p className="text-sm text-ink-soft">No public repositories found.</p>}
            <ul className="divide-y divide-line">
              {repos.data.repos.map((repo) => (
                <li key={repo.full_name} className="flex flex-wrap items-center justify-between gap-2 py-2">
                  <span className="break-all text-sm text-ink">{repo.full_name}{repo.is_fork ? " (fork)" : ""}</span>
                  <Button size="sm" variant="secondary" disabled={submit.isPending}
                    aria-label={`Analyse ${repo.full_name}`} onClick={() => analyse(repo.full_name)}>Analyse</Button>
                </li>
              ))}
            </ul>
          </>
        )}
      </section>

      {named && (
        <div className="mt-4">
          <ErrorNote
            message={named.message}
            detail={named.offer.includes("continue_without_repo") ? "You can carry on without a repository." : undefined}
          />
        </div>
      )}
      {submit.isError && !named && <div className="mt-4"><ErrorNote message="That didn't go through. Try again." /></div>}

      <p className="mt-4 text-sm text-ink-soft">
        Also solve problems on Codeforces, LeetCode, CodeChef or HackerRank?{" "}
        <Link to="/github/profiles" className="text-brand hover:underline">Add those profiles</Link>
      </p>

      <div className="mt-10">
        <Card title="Earlier analyses">
          {earlier.length === 0 ? (
            <p className="text-sm text-ink-soft">Nothing yet. Paste a link above to start.</p>
          ) : (
            <ul className="divide-y divide-line">
              {earlier.map((r) => (
                <li key={r.id} className="flex items-baseline justify-between gap-4 py-2">
                  <Link to={`/github/${r.id}`} className="font-medium text-brand hover:underline">
                    {r.label}
                  </Link>
                  <span className="provenance">{new Date(r.at).toLocaleDateString()}</span>
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>
    </div>
  );
}
