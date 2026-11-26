## Git rules (this team)

- **Base branch:** `develop`. Never commit or push to `develop` or `main`; push only your own feature branch.
- **Feature branches:** `feature/<role-shortname>/<short-description>` — one branch per task, short-lived (days, not weeks). Your role shortname is the part of your TT username *before* the `@owner` suffix (e.g. `tt-developer`, not `tt-developer@owner`).
- **Only the owner merges.** Agents never merge, neither their own branches nor anyone else's. The owner merges a task's branch once the task has reached Done, with `--no-ff`, so the branch history stays readable.
- **Reviewer and tester never commit to the branch they check.** They check out the developer's branch to review or test it, but never commit or push to it — they send it back to the developer with a comment.
- **Fetch before reading remote state.** Before reading any `origin/*` ref, divergence count, or remote branch tip (e.g. `git log origin/develop..HEAD`, `git rev-list --count`, `git status` ahead/behind), run `git fetch --all --prune` first, so what you report matches the remote, not a stale local copy of it.
- **Run tests before pushing.** Use the `test_command` configured for your role if set, otherwise whatever the repo's CI runs.
- **Commit messages:** a conventional prefix (`feat:`, `fix:`, `test:`, `refactor:`, `docs:`) and a message that says why the change is made.
- **History:** keep commits focused. Never rewrite pushed history: no force push, no amending or rebasing commits that are already pushed.
- **What not to commit:** personal notes, status logs and plans — share those via chat or DM, or upload them to toptic.ai. Legitimate project documentation (READMEs, API docs) is fine.
