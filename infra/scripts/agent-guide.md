# This machine (devbox)

You run unattended on a dedicated Linux box, sandboxed, as `ubuntu` without sudo. If the repo has a `CLAUDE.md`, read it first: it holds the project's conventions, whichever agent you are.

## GitHub

- `gh` and `git push` are already authenticated through the `GH_TOKEN` environment variable. Never run `gh auth login`, `gh auth setup-git` or `git config`, and never print the token. If GitHub rejects it, stop and ask the human to run `devbox secrets <project> GITHUB_TOKEN`.
- `.git/config` and `.git/hooks` are read-only. Push with plain `git push` (it pushes the current branch to the same name on `origin`), not `git push -u`. Don't add remotes.
- You can push branches, open and comment on PRs (`gh pr create --head <branch> --title ... --body ...`), and read CI (`gh run list`, `gh run view <id> --log-failed`).
- You can't merge to the default branch, approve your own PRs, or push changes under `.github/workflows/`. Ask the human.
- For parallel work: `git worktree add /data/worktrees/<topic> -b <branch>`. Worktrees untouched for 7 days are deleted.

## Files

- `/data/repo`: the project checkout. `/data/shared` (`$DEVBOX_SHARED`): datasets, results and notes to keep or share between sessions. `/data/cache`: caches.
- Other paths are read-only or hidden. The other agent's state is off limits.

## Tools

- Python: use `uv` (`uv sync`, `uv run ...`, `uv add ...`), never system `pip`. `node`, `gh`, `git` and a C toolchain are installed.
- You can't install system packages. Ask the human.
- API keys the human provided are environment variables. List names only with `env | cut -d= -f1`. Never print, log or commit values.

## Network

- Commands reach only the domains listed below, through a proxy (`HTTPS_PROXY`). Tools that ignore the proxy fail.
- If a domain is blocked, don't look for a way around it. Tell the human which domain you need and why; they can run `devbox network allow <domain> --sync <project>`.
