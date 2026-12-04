# Veracode Workflow Integration - Upstream Sync

> **Community tool.** Not an official Veracode product and not supported by Veracode.

Updates the `veracode` repo in each of your GitHub organizations to the latest [veracode/github-actions-integration](https://github.com/veracode/github-actions-integration), one pull request per org, without breaking the changes you made to it.

---

## Why use it

- **Your customizations stay.** A file you changed is never replaced or merged into. It only gets upstream's action version bumps, new inputs on actions it already calls and, in `veracode.yml`, new settings. Everything else upstream changed in it is listed in the PR for you to apply by hand.
- **Files you never touched just update.** They're replaced by upstream's version, as are files upstream added or removed.
- **One command for one org or hundreds.** Dry run by default. Each org gets one PR that says either *safe to merge* or *fix before merging*.
- **It checks what would break a scan.** Missing secrets or variables, actions the org's Actions policy blocks, new required inputs on bumped actions, broken calls between workflows, and invalid YAML.
- **Nothing to clone.** Org repos are read and written through the GitHub API; only upstream is cloned (blobless, a few MB).
- **Safe to re-run.** An open PR is left alone, a declined update isn't proposed again, and a branch someone else committed to is never overwritten.

## Install

Python 3.10+ and git.

```
pip install -r requirements.txt
```

PyJWT is only needed for GitHub App auth.

## Quickstart

```
# 1. See what would change in one org. Nothing is written; read upstream-report/report.md
python veracode_upstream_sync.py --orgs my-org

# 2. Open its PR, merge it, run a scan
python veracode_upstream_sync.py --orgs my-org --apply

# 3. Roll out the upstream commit you tested, everywhere
python veracode_upstream_sync.py --orgs-file orgs.txt --ref <tested sha> --apply

# Let GitHub merge the PRs that have nothing to review, once checks and reviews pass
python veracode_upstream_sync.py --orgs-file orgs.txt --ref <tested sha> --apply --auto-merge

# Undo the last update in an org
python veracode_upstream_sync.py --orgs my-org --revert --apply
```

Without `--orgs` or `--orgs-file`, every org the token can see is used. `orgs.txt` takes one org per line; `#` starts a comment.

## What it changes

Each org's repo is compared with upstream's history:

| File in the org's repo | Result |
|---|---|
| Same as some upstream version (never edited) | Replaced by upstream's version; removed if upstream removed it |
| Customized (content upstream never had) | Kept. Gets: action version bumps, new `with:` inputs on actions it already calls, new `veracode.yml` settings. Everything else upstream changed is listed under **Upstream changes not applied** |
| Added by upstream | Added |
| Deleted by you, still in upstream | Left deleted (noted) |
| Removed by upstream, still used by one of your files | Kept |
| `repo_list.yml`, `--keep` globs | Never touched |
| `helper/cli/veracode-cli_*` | Never touched (the repo's own job updates them) |

Version bumps follow upstream only when upstream moved an action to one version. A version newer than upstream's, a commit SHA pin, or a branch ref is kept and listed. `veracode.yml` keeps every value you set; new settings are added with upstream's comments. Steps another tool added (for example the IaC step from Workflow-App-Bulk-Enterprise-Integration) live in a customized file, so they stay.

The last synced upstream commit is recorded in `.veracode-upstream-sync.json`. Repos without it are matched to the closest upstream commit.

## Results

| Status | Meaning |
|---|---|
| `ready` | Safe to merge, nothing to review |
| `review` | Safe to merge: your customized files are kept as they are; upstream changes not applied to them are listed |
| `fix-first` | Something would break a scan (listed). The PR is a draft labeled `needs-work` |
| `pr-open` | The PR for this upstream commit is already open |
| `up-to-date` | Already on this upstream commit (or a newer one), or nothing to change |
| `skipped` | No repo, empty, archived, disabled, no push access, App not installed/suspended, or this update was merged or declined before (`--force` proposes it again) |
| `error` | That org failed; the others still ran |
| `revert`, `reverted` | `--revert`: planned (dry run), or done |

Exit code `0`, `1` if any org errored, `2` on setup or auth (`401`) errors (credentials, missing token scopes, upstream unreadable), `130` on Ctrl-C (`SIGINT`), `143` on `SIGTERM`. On `SIGINT`, `SIGTERM`, or HTTP `401`, any completed orgs are flushed atomically to `--out` so you can continue with `--resume-from`.

## The pull request

Branch `veracode-upstream-sync/<upstream sha>`, labeled `veracode-upstream-sync`, sections in this order:

| Section | Contents |
|---|---|
| Status line | **Safe to merge** or **Fix before merging** |
| Fix before merging | What breaks a scan if merged as is, with where to fix it |
| Check | Worth confirming, not blocking: settings the token couldn't read, binaries you changed that upstream also changed, settings the Veracode app may stop sending |
| Your customized files (kept) | What each got from upstream (bumps, inputs, settings) and what it kept (newer or pinned versions) |
| Upstream changes not applied | Per file, upstream's remaining changes as a diff; `risky` marks lines that change how steps run (`container`, `runs-on`, `shell`, `env`, `if`, ...) |
| Files updated from upstream | Updated, added, removed |

### Checks

Only problems the update introduces are reported; problems the repo already had, or upstream's own files have, are not.

| Check | Fix before merging | Check |
|---|---|---|
| Secrets and variables the updated workflows start using | Not found in the repo, the org (shared with the repo) or the job's environment. A secret upstream renamed shows which old one to copy | The token can't list them |
| Actions the update starts calling | Blocked by the repo's Actions policy, or not pinned to a SHA where pinning is required | Allowed only for verified creators, or the token can't read the policy |
| Bumped actions | A newly required input you don't pass, or an input you pass that was removed | |
| Calls between workflows (`uses: ./...`) | Target missing, required input or secret not passed, undeclared input passed | |
| YAML | A changed file no longer parses | |

## Auto-merge

`--auto-merge` turns on GitHub's own [auto-merge](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/incorporating-changes-from-a-pull-request/automatically-merging-a-pull-request) for PRs with status `ready`. GitHub merges only once branch protection, required reviews and required checks pass; this tool never merges anything itself.

- An existing PR qualifies only if it isn't a draft or labeled `needs-work`, holds only this tool's commits, and changes exactly what a fresh run would.
- Auto-merge is pinned to the checked commit, so GitHub refuses it if the branch moved.
- The merge method is the only one the repo allows, else GitHub's default for the token.
- A PR GitHub can already merge (nothing pending) can't be queued: the report says to merge it by hand.

`--allow-auto-merge` also turns on the repo's **Allow auto-merge** setting where it's off: only in that repo, only when its PR qualifies. The PR gets the `auto-merge-allowed-by-sync` label as the record. A later run with either flag switches the setting back off once every labeled PR is merged or closed. A repo that already had it on is never changed.

With a dry run, both report what they would do (`would-enable`) and change nothing.

## Revert

`--revert` undoes the last update in each org:

- If its PR is still open: closes it and deletes the branch (if only this tool committed to it).
- If it was merged: opens a PR on `veracode-upstream-sync-revert/<sha>` that restores the files the update changed. Changes made after the update are kept (3-way merge per file). A file later edited on the same lines is left as it is and listed under **Fix before merging**; the PR is then a draft.

Later runs skip a reverted or declined upstream commit; `--force` proposes it again.

## Options

| Flag | Effect |
|---|---|
| `--orgs ORG ...` | Orgs, space or comma separated. Default: every org the token can see |
| `--orgs-file FILE` | One org per line, `#` comments; adds to `--orgs` |
| `--exclude-orgs ORG ...` | Orgs to skip |
| `--apply` | Make the changes. Without it nothing is written |
| `--ref REF` | Upstream branch, tag, commit or `latest-release` (highest `vX.Y.Z` tag). Default `main` |
| `--keep GLOB ...` | Extra files never to change (`repo_list.yml` always is) |
| `--force` | Propose an update that was merged or declined before; refresh an open PR |
| `--auto-merge` | See [Auto-merge](#auto-merge) |
| `--allow-auto-merge` | `--auto-merge`, plus turn on the repo's Allow auto-merge where needed |
| `--revert` | See [Revert](#revert). Can't be combined with `--auto-merge` |
| `--reviewers USER ...` | Request reviews; `team:<slug>` for a team |
| `--assign-drafts USER ...` | Assign PRs that need fixes |
| `--repo-name NAME` | Integration repo name. Default `veracode` |
| `--out DIR` | Report folder. Default `upstream-report` |
| `--resume-from PATH` | Prior `report.json` (or report folder); skips orgs with terminal outcomes and preserves prior entries |
| `--api URL` | GitHub Enterprise Cloud with data residency: `https://api.SUBDOMAIN.ghe.com` |
| `--workers N` | Orgs processed in parallel, 1 to 16. Default 4 |
| `--version` | Show version and exit |

3.x flag names still work: `--dry-run` (now the default; cannot be combined with `--apply`), `--upstream-ref`, `--out-dir`, `--api-base`. In dry-run mode all mutating API calls are blocked at the HTTP client layer.

## Credentials

### GitHub App (multi-org)

```bash
export GITHUB_APP_ID=123456          # the App ID or Client ID
export GITHUB_APP_PRIVATE_KEY=path/to/app.private-key.pem
```

`GITHUB_APP_PRIVATE_KEY` takes a path to the `.pem` file, the PEM text, or the PEM on one line with `\n`. Each org gets its own installation token (1 hour, renewed 10 minutes before expiry). Orgs where the App isn't installed, or is suspended, are reported as `skipped`; the run continues. Without `--orgs`, every org the App is installed on is used. Commits and PRs are authored by the App's bot.

The variables are read from the environment only: with a `.env` file, run `set -a; source .env; set +a` first.

| Permission (repository) | Access | Why |
|---|---|---|
| Contents | Read and write | read the repo, create the update commit and branch |
| Pull requests | Read and write | open, label, close and auto-merge PRs |
| Workflows | Read and write | change files under `.github/workflows/` |
| Metadata | Read | required by GitHub |
| Secrets, Variables | Read | secret and variable checks (optional) |
| Administration | Read; Read and write for `--allow-auto-merge` | Actions policy check (optional), the Allow auto-merge setting |

Without the optional permissions, those checks become **Check** items instead of failing.

### Token (when the App variables aren't set)

`GH_TOKEN` or `GITHUB_TOKEN`, else the `gh auth login` session.

| Token | Needs |
|---|---|
| Classic PAT | `repo` and `workflow` (checked before `--apply`); `read:org` to list orgs without `--orgs` |
| Fine-grained PAT | The repository permissions in the table above |

SAML SSO orgs need the token authorized for them.

## Output

`--out` (default `upstream-report/`):

| File | Contents |
|---|---|
| `report.md` | One row per org: result, PR and its **To do** ids (orgs with nothing to do are collapsed). Then each distinct item once, largest first, with the orgs it hits: `F1`… fix before merging, `C1`… check, `N1`… an upstream change not applied, as a diff |
| `actions.csv` | One row per org and id (`org, id, kind, file, item, pr`), to filter or assign in a spreadsheet |
| `N<n>.diff` | Each upstream change not applied |
| `files/<org>/<path>` | Each org's customized file as its PR leaves it, to apply `N` changes to; each `N` links one |
| `report.json` | Every field per org (including `todo`), plus the `items` list |
| `<org>.patch` | The change the PR makes (`git apply`-able); `<org>.revert.patch` with `--revert` |

An `N` item is keyed on upstream's change alone, so orgs that customized the same file differently share it when they're missing the same change. Work through the report by id: decide once, apply to the listed orgs.

## Limitations

- Customized files don't get upstream's other changes (new steps, changed scripts, `container:` and so on). That's the price of never breaking them; apply what you need from the PR's list. The report shows each change once with the orgs missing it.
- Customized means "content upstream never had at that path". A file with only line-ending changes counts as not customized.
- Auto-merge only qualifies `ready` PRs, so orgs with customized files that upstream also changed are never auto-merged.
- GitHub Enterprise Server isn't supported (GitHub.com and GHE.com are).
- Repos with trees too large for one API call are reported as errors.

## Troubleshooting

| Message | Fix |
|---|---|
| `The token is missing scope(s): workflow` | Add the `workflow` scope (needed to change files under `.github/workflows/`) |
| `branch ... has commits from someone else` | Someone pushed to the update branch: merge or close that PR, or delete the branch, then re-run |
| `Resource protected by organization SAML enforcement` | Authorize the token for that org's SSO |
| `Allow auto-merge is off in this repo` | Turn it on in the repo settings, or use `--allow-auto-merge` |
| `the PR can already merge ... merge it by hand` | Nothing is pending on the PR (no required checks or reviews), so GitHub can't queue it |

## Moving from 3.x

4.0 keeps the same marker file, branch names and labels, so PRs opened by 3.x are recognised (left open, or refreshed with `--force`). The differences:

- Dry run is the default; `--apply` makes changes.
- Customized files are no longer 3-way merged, so there are no conflicts. Upstream changes that 3.x merged into them are listed instead.
- Removed: `--adopt-new-defaults` (changed defaults show as not applied), `--report` (the report always goes to `--out`), `--branch-prefix`, `--title`, `--git-timeout`, `-v`, the 3.x per-repo CSV report (replaced by `actions.csv`), and effort levels.
