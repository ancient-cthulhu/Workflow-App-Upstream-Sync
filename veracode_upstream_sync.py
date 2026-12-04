#!/usr/bin/env python3
"""Update each org's `veracode` repo to the latest Veracode GitHub workflow integration, by pull request.

Files you never changed are updated to upstream's version. Files you customized are kept as they are;
from upstream they only get action version bumps and new inputs on actions they already call (and, in
veracode.yml, new settings). Every other upstream change to them is listed in the PR and the report.

    python veracode_upstream_sync.py --orgs my-org            # dry run: writes upstream-report/report.md
    python veracode_upstream_sync.py --orgs my-org --apply    # opens the pull requests

Credentials: GITHUB_APP_ID + GITHUB_APP_PRIVATE_KEY (GitHub App, a token per org), else GH_TOKEN / gh auth.

Community tool, not an official Veracode product.
"""

from __future__ import annotations

import argparse
import base64
import collections
import concurrent.futures as cf
import copy
import csv
import dataclasses
import datetime as dt
import difflib
import email.utils
import fnmatch
import hashlib
import html
import http.client
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

__version__ = "4.0.0"

UPSTREAM = "https://github.com/veracode/github-actions-integration.git"
MARKER = ".veracode-upstream-sync.json"  # the last synced upstream commit (same file as 3.x)
BRANCH_PREFIX = "veracode-upstream-sync/"  # + upstream sha[:10]; same branches as 3.x
REVERT_PREFIX = "veracode-upstream-sync-revert/"
TRAILER = "Veracode-Upstream-Sync"  # commit trailer that marks this tool's commits
SYNC_LABEL = "veracode-upstream-sync"
NEEDS_WORK = "needs-work"
ALLOWED_LABEL = "auto-merge-allowed-by-sync"  # PRs --allow-auto-merge turned the repo setting on for
PROTECTED = ("repo_list.yml",)  # org data: never changed
CLI_RE = re.compile(r"^helper/cli/veracode-cli_")  # updated by the repo's own job
WORKFLOW_DIR = ".github/workflows/"
USES_LINE_RE = re.compile(r"^(\s*-?\s*uses:\s*['\"]?)([^\s'\"#@]+)@([^\s'\"#]+)(['\"]?)\s*(?:#.*)?$")
VERSION_RE = re.compile(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")
SHA_RE = re.compile(r"[0-9a-f]{40}")
REF_RE = re.compile(r"\b(secrets|vars)\.([A-Za-z_][A-Za-z0-9_]*)")
RENAMED_SECRETS = {
    "VERACODE_API_ID": "API_ID",
    "VERACODE_API_KEY": "API_KEY",
    "VERACODE_AGENT_TOKEN": "SRCCLR_API_TOKEN",
}
VERACODE_TIP = " (adding `veracode/*` to the allowed actions covers every Veracode action, now and later)"
RISKY_KEYS = ("container", "runs-on", "shell", "services", "needs", "permissions", "secrets", "env", "if")
DIFF_LIMIT = 12000  # characters of not-applied diff per file in a PR body
NL = "\n"
UTC = dt.timezone(dt.timedelta(0))
ORG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
SAFE_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
TERMINAL_STATUSES = frozenset(
    {"ready", "review", "fix-first", "pr-open", "up-to-date", "skipped", "revert", "reverted"}
)
_INSTALL_TOKEN_RE = re.compile(r"^/app/installations/\d+/access_tokens$")
_GQL_MUTATION_RE = re.compile(r"(^|\s)mutation\b")


def _valid_org(name: str) -> bool:
    return bool(ORG_RE.fullmatch(name)) and ".." not in name


def _valid_repo(name: str) -> bool:
    return bool(REPO_RE.fullmatch(name)) and name not in (".", "..") and ".." not in name


def _q_ref(ref: str) -> str:
    return urllib.parse.quote(ref, safe="/")


def _urlopen(req_or_url, timeout: int):
    url = req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else str(req_or_url)
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc or any(c.isspace() for c in url):
        raise GitHubError(0, f"refused non-HTTPS URL: {parsed.scheme or 'missing scheme'}")
    return urllib.request.urlopen(req_or_url, timeout=timeout)  # nosec B310


def _retry_after(value: str | None) -> int:
    if not value:
        return 0
    s = value.strip()
    try:
        return max(0, int(float(s)))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(s)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0, int(when.timestamp() - time.time()))
    except (TypeError, ValueError):
        return 0


def _fence(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _md_cell(text: str) -> str:
    return text.replace("\r", " ").replace("\n", " ").replace("|", r"\|")


def _safe_child(base: Path, *parts: str) -> Path:
    root = base.resolve()
    cur = root
    for part in parts:
        if not part or "\x00" in part or "\\" in part:
            raise ValueError(f"unsafe path segment: {part!r}")
        for seg in part.split("/"):
            if seg in ("", ".", "..") or ":" in seg:
                raise ValueError(f"unsafe path segment: {part!r}")
            cur = cur / seg
    resolved = cur.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"path escapes output directory: {parts!r}")
    return cur


def _write_atomic(path: Path, content: str, newline: str | None = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as fh:
            fh.write(content)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- GitHub
class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str, types=(), skip=False):
        super().__init__(f"HTTP {status}: {message}" if status else message)
        self.status, self.types, self.skip = status, set(types), skip  # skip: report the org as skipped


class GitHub:
    """Small REST client: JSON in/out, waits out rate limits, paces writes, retries server errors."""

    def __init__(
        self,
        token_for,
        api: str = "https://api.github.com",
        read_only: bool = False,
        on_unauthorized=None,
        write_interval: float = 1.0,
    ):
        self.token_for, self.api = token_for, api.rstrip("/")
        self.read_only = read_only
        self.on_unauthorized = on_unauthorized
        self.write_interval = write_interval
        self.calls = 0
        self._lock = threading.Lock()
        self._write_next: dict[str, float] = {}

    def _is_write(self, method: str, path: str, body) -> bool:
        m = method.upper()
        if m in ("GET", "HEAD"):
            return False
        rel = path.removeprefix(self.api)
        if m == "POST" and _INSTALL_TOKEN_RE.fullmatch(rel):
            return False
        if m == "POST" and rel == "/graphql":
            q = (body or {}).get("query", "") if isinstance(body, dict) else ""
            return bool(_GQL_MUTATION_RE.search(q))
        return True

    def _pace_write(self, scope: str) -> None:
        if self.write_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._write_next.get(scope, 0.0))
            self._write_next[scope] = slot + self.write_interval
            wait = slot - now
        if wait > 0:
            time.sleep(wait)

    def req(self, method: str, path: str, org: str | None = None, body=None, token=None, raw=False):
        url = path if path.startswith("https://") else self.api + path
        is_write = self._is_write(method, path, body)
        if self.read_only and is_write:
            raise GitHubError(0, f"refused write {method} {path} in dry-run (read-only) mode")
        data = json.dumps(body).encode() if body is not None else None
        retried_auth = False
        for attempt in range(6):
            if is_write:
                self._pace_write(org.lower() if (org and self.on_unauthorized) else "__global__")
            r = urllib.request.Request(url, data=data, method=method)
            r.add_header("Accept", "application/vnd.github+json")
            r.add_header("X-GitHub-Api-Version", "2022-11-28")
            r.add_header("User-Agent", f"veracode-upstream-sync/{__version__}")
            tok = token() if callable(token) else (token or self.token_for(org))
            if tok:
                r.add_header("Authorization", f"Bearer {tok}")
            if data is not None:
                r.add_header("Content-Type", "application/json")
            with self._lock:
                self.calls += 1
            try:
                with _urlopen(r, timeout=60) as resp:
                    text = resp.read()
                    return text if raw else (json.loads(text) if text else None)
            except urllib.error.HTTPError as e:
                msg = e.read().decode(errors="replace")
                if e.code == 401 and token is None and org is not None and self.on_unauthorized and not retried_auth:
                    self.on_unauthorized(org)
                    retried_auth = True
                    continue
                remaining, reset = e.headers.get("x-ratelimit-remaining"), e.headers.get("x-ratelimit-reset")
                low = msg.lower()
                limited = e.code == 429 or (
                    e.code == 403 and ("rate limit" in low or "abuse" in low or remaining == "0")
                )
                if limited and attempt < 5:
                    retry_after = _retry_after(e.headers.get("retry-after"))
                    if retry_after > 0:
                        wait = retry_after
                    elif remaining == "0" and reset:
                        try:
                            wait = int(reset) - int(time.time()) + 2
                        except ValueError:
                            wait = 60
                    else:
                        wait = min(60 * (2**attempt), 300)
                    time.sleep(min(max(wait, 5), 900))
                    continue
                if e.code >= 500 and method == "GET" and attempt < 5:
                    time.sleep(2**attempt)
                    continue
                try:
                    msg = json.loads(msg).get("message", msg)
                except (ValueError, AttributeError):
                    pass
                raise GitHubError(e.code, str(msg)[:300]) from None
            except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as e:
                if method == "GET" and attempt < 5:
                    time.sleep(2**attempt)
                    continue
                raise GitHubError(0, str(e)) from None
        raise GitHubError(0, "gave up after retries")

    def pages(self, path: str, org: str | None = None, key: str | None = None):
        sep = "&" if "?" in path else "?"
        for page in range(1, 100):
            data = self.req("GET", f"{path}{sep}per_page=100&page={page}", org)
            items = (data or {}).get(key, []) if key else (data or [])
            yield from items
            if len(items) < 100:
                return

    def graphql(self, query: str, variables: dict, org: str | None = None) -> dict:
        data = self.req("POST", self.api + "/graphql", org, {"query": query, "variables": variables}) or {}
        if data.get("errors"):
            errs = data["errors"]
            raise GitHubError(
                0, "; ".join(str(x.get("message", "")) for x in errs)[:300], [x.get("type") for x in errs]
            )
        return data.get("data") or {}


class Auth:
    """A token per org: GitHub App installation tokens (GITHUB_APP_ID + GITHUB_APP_PRIVATE_KEY),
    else GH_TOKEN / GITHUB_TOKEN / the `gh auth login` session."""

    def __init__(self, api: str, read_only: bool = False):
        self.app_id = (os.environ.get("GITHUB_APP_ID") or "").strip()
        key = os.environ.get("GITHUB_APP_PRIVATE_KEY") or ""
        self.token = None
        self.cache: dict[str, tuple[str, float]] = {}
        self.lock = threading.Lock()
        self._org_locks: dict[str, threading.Lock] = {}
        if self.app_id or key:
            if not (self.app_id and key):
                print(
                    "Set both GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY (or neither, to use a token).", file=sys.stderr
                )
                raise SystemExit(2)
            if "PRIVATE KEY" not in key:
                stripped = key.strip()
                try:
                    if stripped and os.path.isfile(stripped):
                        key = Path(stripped).read_text(encoding="utf-8")
                except (OSError, ValueError):
                    pass
            self.key = key.replace("\\n", "\n")
            if "PRIVATE KEY" not in self.key:
                print("GITHUB_APP_PRIVATE_KEY must be a PEM private key or the path to a .pem file.", file=sys.stderr)
                raise SystemExit(2)
            try:
                import jwt
                from jwt.algorithms import has_crypto
            except ImportError:
                print('GitHub App auth needs PyJWT: pip install "PyJWT[crypto]>=2.15.1"', file=sys.stderr)
                raise SystemExit(2) from None
            if not has_crypto or not hasattr(jwt, "encode"):
                print('GitHub App auth needs PyJWT[crypto]: pip install "PyJWT[crypto]>=2.15.1"', file=sys.stderr)
                raise SystemExit(2)
        else:
            self.token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or _gh_token()
            if not self.token:
                print(
                    "No credentials: set GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY, set GH_TOKEN, or run `gh auth login`.",
                    file=sys.stderr,
                )
                raise SystemExit(2)
        self.gh = GitHub(
            self.for_org,
            api,
            read_only=read_only,
            on_unauthorized=self.invalidate if self.is_app else None,
        )

    @property
    def is_app(self) -> bool:
        return self.token is None

    def _jwt(self) -> str:
        import jwt

        now = int(time.time())
        try:
            return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.app_id}, self.key, algorithm="RS256")
        except (ValueError, TypeError, NotImplementedError, jwt.PyJWTError) as e:
            raise GitHubError(0, f"can't sign with GITHUB_APP_PRIVATE_KEY: {e}") from None

    def invalidate(self, org: str) -> None:
        with self.lock:
            self.cache.pop(org.lower(), None)

    def _org_lock(self, key: str) -> threading.Lock:
        with self.lock:
            lk = self._org_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._org_locks[key] = lk
            return lk

    def for_org(self, org: str | None) -> str | None:
        if not self.is_app:
            return self.token
        if org is None:
            return None  # public reads
        key = org.lower()
        with self.lock:
            tok, exp = self.cache.get(key, ("", 0.0))
            if tok and exp - time.time() > 600:
                return tok
        with self._org_lock(key):
            with self.lock:
                tok, exp = self.cache.get(key, ("", 0.0))
                if tok and exp - time.time() > 600:
                    return tok
            try:
                inst = self.gh.req("GET", f"/orgs/{_q(org)}/installation", token=self._jwt)
            except GitHubError as e:
                if e.status == 404:
                    raise GitHubError(0, "the GitHub App isn't installed on this org", skip=True) from None
                if e.status == 401:
                    raise GitHubError(
                        401, f"{e} (check GITHUB_APP_ID matches the private key, and the clock)"
                    ) from None
                raise
            if not isinstance(inst, dict) or not inst.get("id"):
                raise GitHubError(0, "unexpected installation response from GitHub")
            if inst.get("suspended_at"):
                raise GitHubError(0, "the GitHub App is suspended on this org", skip=True)
            data = self.gh.req("POST", f"/app/installations/{inst['id']}/access_tokens", token=self._jwt)
            exp_s = data["expires_at"]
            exp_s = f"{exp_s[:-1]}+00:00" if exp_s.endswith("Z") else exp_s
            expires = dt.datetime.fromisoformat(exp_s).timestamp()
            with self.lock:
                self.cache[key] = (data["token"], expires)
            return data["token"]

    def all_orgs(self) -> list[str]:
        if not self.is_app:
            return sorted(o["login"] for o in self.gh.pages("/user/orgs"))
        out = []
        for page in range(1, 1000):
            data = self.gh.req("GET", f"/app/installations?per_page=100&page={page}", token=self._jwt) or []
            out += data
            if len(data) < 100:
                break
        return sorted(i["account"]["login"] for i in out if i.get("target_type") == "Organization")

    def missing_scopes(self) -> list[str]:
        """Classic tokens list their scopes in X-OAuth-Scopes; fine-grained tokens and Apps send none."""
        if self.is_app:
            return []
        r = urllib.request.Request(self.gh.api + "/user", headers={"Authorization": f"Bearer {self.token}"})
        try:
            with _urlopen(r, timeout=30) as resp:
                header = resp.headers.get("X-OAuth-Scopes")
        except (urllib.error.URLError, TimeoutError, GitHubError, OSError):
            return []
        if header is None:
            return []
        have = {x.strip() for x in header.split(",")}
        return [s for s in ("repo", "workflow") if s not in have]


def _gh_token() -> str | None:
    try:
        p = subprocess.run(
            ["gh", "auth", "token"], check=False, capture_output=True, text=True, encoding="utf-8", timeout=20
        )
        return p.stdout.strip() or None if p.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


# --------------------------------------------------------------------------- upstream (local clone)
def git(cwd, *args, binary=False) -> str | bytes:
    p = subprocess.run(["git", *args], check=False, cwd=cwd, capture_output=True, timeout=600)
    if p.returncode:
        err = re.sub(r"https://[^@\s]+@", "https://***@", p.stderr.decode(errors="replace").strip())
        raise RuntimeError(f"git {' '.join(args[:2])}: {err[-300:]}")
    return p.stdout if binary else p.stdout.decode("utf-8", errors="replace")


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


class Upstream:
    """Blobless clone of the upstream repo: every commit's file list, file contents on demand."""

    def __init__(self, url: str, ref: str, workdir: Path):
        if ref.startswith("-") or any(c.isspace() for c in ref):
            raise RuntimeError(f"invalid upstream ref: {ref!r}")
        self.url, self.dir = url, workdir / "upstream"
        git(workdir, "clone", "--quiet", "--filter=blob:none", "--no-checkout", "--", url, str(self.dir))
        if ref == "latest-release":
            tags = [t for t in git(self.dir, "tag").split() if VERSION_RE.fullmatch(t)]
            if not tags:
                sys.exit("No vX.Y.Z tags upstream")
            ref = max(tags, key=lambda t: tuple(int(x or 0) for x in VERSION_RE.fullmatch(t).groups()))
        self.ref = ref
        try:
            self.sha = git(self.dir, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
        except RuntimeError:
            self.sha = git(self.dir, "rev-parse", "--verify", f"origin/{ref}^{{commit}}").strip()
        self.commits = git(self.dir, "rev-list", self.sha).split()  # newest first
        self.trees: dict[str, dict[str, tuple[str, str]]] = {}
        self.history: dict[str, set[str]] = collections.defaultdict(set)  # path -> every blob it ever had
        for c in self.commits:
            t = self.tree_at(c)
            for p, (_, s) in t.items():
                self.history[p].add(s)
        self.tree = self.trees[self.sha]
        self._blobs: dict[str, bytes] = {}
        self._lock = threading.Lock()

    def tree_at(self, commit: str) -> dict[str, tuple[str, str]]:
        if commit not in self.trees:
            out = {}
            for line in git(self.dir, "ls-tree", "-r", "--full-tree", commit).splitlines():
                meta, path = line.split("\t", 1)
                mode, kind, sha = meta.split()
                if kind == "blob":
                    out[path] = (mode, sha)
            self.trees[commit] = out
        return self.trees[commit]

    def blob(self, sha: str) -> bytes:
        with self._lock:
            if sha not in self._blobs:
                self._blobs[sha] = git(self.dir, "cat-file", "blob", sha, binary=True)
            return self._blobs[sha]

    def is_ancestor(self, a: str, b: str) -> bool:
        if not (SHA_RE.fullmatch(a) and SHA_RE.fullmatch(b)):
            return False
        p = subprocess.run(
            ["git", "merge-base", "--is-ancestor", a, b], check=False, cwd=self.dir, capture_output=True, timeout=120
        )
        return p.returncode == 0

    def text(self, entry) -> str:
        return self.blob(entry[1]).decode("utf-8") if entry else ""

    def best_base(self, tree: dict[str, tuple[str, str]]) -> str | None:
        """The upstream commit sharing the most identical files with the repo (oldest on a tie)."""
        pairs = {(p, s) for p, (_, s) in tree.items() if not CLI_RE.match(p)}
        best, best_commit = 0, None
        for c in reversed(self.commits):
            score = sum(1 for p, (_, s) in self.trees[c].items() if (p, s) in pairs)
            if score > best:
                best, best_commit = score, c
        return best_commit


# --------------------------------------------------------------------------- YAML text helpers
def load_yaml(text: str):
    try:
        return yaml.safe_load(text), None
    except yaml.YAMLError as e:
        return None, str(e).replace(NL, " ")[:200]


def flatten(obj, prefix=()) -> dict:
    if isinstance(obj, dict) and obj:
        out = {}
        for k, v in obj.items():
            out.update(flatten(v, (*prefix, k)))
        return out
    return {prefix: obj}


def _ind(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _content(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#")


def _is_item(line: str) -> bool:
    s = line.lstrip()
    return s.startswith("- ") or s.rstrip() == "-"


def _block_end(lines: list[str], i: int) -> int:
    """End (exclusive) of the key or list item at line i, without trailing blank or comment lines."""
    ind, item = _ind(lines[i]), _is_item(lines[i])
    j = i + 1
    while j < len(lines):
        if _content(lines[j]):
            k = _ind(lines[j])
            if k < ind or (k == ind and (item or not _is_item(lines[j]))):
                break
        j += 1
    while j > i + 1 and (
        not lines[j - 1].strip() or (lines[j - 1].lstrip().startswith("#") and _ind(lines[j - 1]) <= ind)
    ):
        j -= 1
    return j


def locate(lines: list[str], path) -> tuple[int, int] | None:
    """(line, end) of a mapping key path, e.g. ["jobs", "scan", "steps"]."""
    start, end, found = 0, len(lines), None
    for key in path:
        pat = re.compile(rf"^\s*(['\"]?){re.escape(str(key))}\1\s*:(\s|$)")
        child, hit = None, None
        for j in range(start, end):
            if _content(lines[j]):
                child = _ind(lines[j]) if child is None else child
                if _ind(lines[j]) == child and pat.match(lines[j]):
                    hit = j
                    break
        if hit is None:
            return None
        start, end, found = hit + 1, _block_end(lines, hit), (hit, _block_end(lines, hit))
    return found


def _reindent(chunk: list[str], delta: int) -> list[str]:
    out = []
    for ln in chunk:
        ln = ln if ln.endswith(NL) else ln + NL
        if ln.strip() and delta > 0:
            ln = " " * delta + ln
        elif ln.strip() and delta < 0:
            ln = ln[min(-delta, _ind(ln)) :]
        out.append(ln)
    return out


def _step_region(lines: list[str], job: str, index: int) -> tuple[int, list[str]] | None:
    """(offset, lines) of step `index` of a job, its `- ` blanked so locate() reads its keys."""
    loc = locate(lines, ["jobs", job, "steps"])
    if not loc:
        return None
    i, e = loc
    items = [j for j in range(i + 1, e) if _content(lines[j]) and _is_item(lines[j])]
    if not items:
        return None
    ind = _ind(lines[items[0]])
    items = [j for j in items if _ind(lines[j]) == ind]
    if index >= len(items):
        return None
    s = items[index]
    end = min(_block_end(lines, s), items[index + 1] if index + 1 < len(items) else e)
    region = list(lines[s:end])
    region[0] = region[0][:ind] + " " + region[0][ind + 1 :]
    return s, region


def _region(lines: list[str], where: tuple):
    if where[0] == "job":
        loc = locate(lines, ["jobs", where[1]])
        return (loc[0] + 1, lines[loc[0] + 1 : loc[1]]) if loc else None
    return _step_region(lines, where[1], where[2])


# --------------------------------------------------------------------------- keep-customized rules
def _version(ref: str):
    m = VERSION_RE.fullmatch(ref)
    return tuple(int(x or 0) for x in m.groups()) if m else None


def _refs(text: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = collections.defaultdict(set)
    for ln in text.splitlines():
        if m := USES_LINE_RE.match(ln):
            out[m.group(2)].add(m.group(3))
    return out


def bump_versions(text: str, base: str, theirs: str) -> tuple[str, list[tuple], list[str]]:
    """Move each action upstream moved to one version to that version. Yours stays if newer, a SHA or a branch.
    (text, [(action, from, to)], kept notes)."""
    b, t = _refs(base), _refs(theirs)
    bumps = {a: (b[a] - t[a], min(t[a])) for a in b.keys() & t.keys() if len(t[a]) == 1 and b[a] - t[a]}
    lines = text.splitlines(keepends=True)
    done, kept = [], []
    for i, ln in enumerate(lines):
        m = USES_LINE_RE.match(ln.rstrip("\r\n"))
        if not m or m.group(2) not in bumps or m.group(3) == bumps[m.group(2)][1]:
            continue
        (olds, new), mine = bumps[m.group(2)], m.group(3)
        vm, vn = _version(mine), _version(new)
        if mine in olds or (vm and vn and vm < vn):
            lines[i] = ln[: m.start(3)] + new + ln[m.end(3) :]
            done.append((m.group(2), mine, new))
        else:
            why = (
                "pinned to a commit" if SHA_RE.fullmatch(mine) else "newer than upstream's" if vm and vn else "a branch"
            )
            kept.append(f"`{m.group(2)}@{mine}` kept ({why}); upstream uses `{new}`")
    return "".join(lines), list(dict.fromkeys(done)), list(dict.fromkeys(kept))


def uses_sites(doc) -> dict[tuple, tuple]:
    """(job, action, n) -> (where, site) for each job or step calling an action or reusable workflow."""
    out: dict[tuple, tuple] = {}
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    for job, spec in jobs.items() if isinstance(jobs, dict) else ():
        if not isinstance(spec, dict):
            continue
        seen: collections.Counter = collections.Counter()
        sites = [(("job", job), spec)] if isinstance(spec.get("uses"), str) else []
        steps = spec.get("steps") if isinstance(spec.get("steps"), list) else []
        sites += [(("step", job, i), st) for i, st in enumerate(steps)]
        for where, site in sites:
            if isinstance(site, dict) and isinstance(site.get("uses"), str):
                action = site["uses"].split("@")[0]
                out[(job, action, seen[action])] = (where, site)
                seen[action] += 1
    return out


def _with(site):
    w = site.get("with")
    return {} if w is None else w if isinstance(w, dict) else None


def _site(doc, where):
    job = doc["jobs"][where[1]]
    return job if where[0] == "job" else job["steps"][where[2]]


def add_new_inputs(text: str, base: str, theirs: str) -> tuple[str, list[str]]:
    """Inputs upstream added to a call that already existed, added to the same call here (with comments),
    unless it already sets them. Each insertion must parse to exactly the expected document."""
    M, B, T = (load_yaml(x)[0] for x in (text, base, theirs))
    if not all(isinstance(x, dict) for x in (M, B, T)):
        return text, []
    sb, st = uses_sites(B), uses_sites(T)
    added = []
    for key, (twhere, tsite) in st.items():
        so = uses_sites(M)
        if key not in sb or key not in so:
            continue
        tw, bw, ow = _with(tsite), _with(sb[key][1]), _with(so[key][1])
        if tw is None or bw is None or ow is None:
            continue
        new = [k for k in tw if k not in bw and k not in ow]
        if not new:
            continue
        where = so[key][0]
        expected = copy.deepcopy(M)
        _site(expected, where)["with"] = {**ow, **{k: tw[k] for k in new}}
        result = _insert_inputs(text, theirs, where, twhere, new)
        if result is not None and load_yaml(result)[0] == expected:
            text, M = result, expected
            added += [f"`{k}` on `{key[1]}` (job `{key[0]}`)" for k in new]
    return text, added


def _insert_inputs(text: str, theirs: str, where, twhere, keys) -> str | None:
    ol, tl = text.splitlines(keepends=True), theirs.splitlines(keepends=True)
    mine, up = _region(ol, where), _region(tl, twhere)
    if not mine or not up:
        return None
    (off, region), treg = mine, up[1]
    chunks, t_child = [], None
    for k in keys:
        loc = locate(treg, ["with", k])
        if not loc:
            return None
        s, e = loc
        t_child = _ind(treg[s])
        while s > 0 and treg[s - 1].lstrip().startswith("#") and _ind(treg[s - 1]) == t_child:
            s -= 1
        chunks += treg[s:e]
    w = locate(region, ["with"])
    if w:
        rest = region[w[0]].split(":", 1)[1].split("#", 1)[0].strip()
        if rest:
            return None  # `with: {a: 1}` flow style
        child = next((_ind(region[j]) for j in range(w[0] + 1, w[1]) if _content(region[j])), _ind(region[w[0]]) + 2)
        pos, head = off + w[1], []
    else:
        key_ind = next((_ind(ln) for ln in region if _content(ln)), None)
        if key_ind is None:
            return None
        end = len(region)
        while end > 0 and not _content(region[end - 1]):
            end -= 1
        child, pos, head = key_ind + 2, off + end, [" " * key_ind + "with:" + NL]
    if pos > 0 and not ol[pos - 1].endswith(NL):
        ol[pos - 1] += NL
    ol[pos:pos] = head + _reindent(chunks, child - t_child)
    return "".join(ol)


def add_new_settings(text: str, base: str, theirs: str) -> tuple[str, list[str]]:
    """New upstream settings (keys upstream added, missing here) copied in with their comments, after
    their upstream neighbour. Your values are never changed. Used for veracode.yml."""
    added = []
    for _ in range(200):
        M, B, T = (load_yaml(x)[0] for x in (text, base, theirs))
        if not all(isinstance(x, dict) for x in (M, T)):
            return text, added
        B = B if isinstance(B, dict) else {}
        todo = None
        for path in flatten(T):
            for n in range(1, len(path) + 1):
                p = path[:n]
                if _get(B, p) is _MISSING and _get(M, p) is _MISSING and isinstance(_get(M, p[:-1]), dict):
                    todo = p
                    break
            if todo:
                break
        if not todo:
            return text, added
        new = _insert_setting(text, theirs, todo)
        expected = copy.deepcopy(M)
        _get(expected, todo[:-1])[todo[-1]] = _get(T, todo)
        if new is None or load_yaml(new)[0] != expected:
            return text, added  # could not place it cleanly: it shows under "not applied"
        text = new
        added.append(".".join(map(str, todo)))
    return text, added


_MISSING = object()


def _get(obj, path):
    for k in path:
        if not isinstance(obj, dict) or k not in obj:
            return _MISSING
        obj = obj[k]
    return obj


def _insert_setting(text: str, theirs: str, path: tuple) -> str | None:
    tl, ml = theirs.splitlines(keepends=True), text.splitlines(keepends=True)
    T, M = load_yaml(theirs)[0], load_yaml(text)[0]
    loc = locate(tl, [str(k) for k in path])
    if not loc:
        return None
    ts, te = loc
    t_ind = _ind(tl[ts])
    while ts > 0 and tl[ts - 1].lstrip().startswith("#") and _ind(tl[ts - 1]) == t_ind:
        ts -= 1
    parent = path[:-1]
    if parent:
        lp = locate(ml, [str(k) for k in parent])
        if not lp:
            return None
        ps, pe = lp
        child = next((_ind(ml[j]) for j in range(ps + 1, pe) if _content(ml[j])), _ind(ml[ps]) + 2)
    else:
        ps, pe, child = -1, len(ml), 0
    keys, m_parent = list(_get(T, parent)), _get(M, parent)
    pos = None
    for sibling in reversed(keys[: keys.index(path[-1])]):
        if sibling in m_parent and (ls := locate(ml, [str(k) for k in (*parent, sibling)])):
            pos = ls[1]
            break
    if pos is None:
        pos = pe if parent else len(ml)
    if pos > 0 and not ml[pos - 1].endswith(NL):
        ml[pos - 1] += NL
    ml[pos:pos] = _reindent(tl[ts:te], child - t_ind)
    return "".join(ml)


def _bare(line: str) -> str:
    return re.sub(r"[\s'\"]", "", line)


def not_applied(after_base: str, theirs: str, ours: str) -> str:
    """Upstream's changes still missing, as diff hunks; hunks this file already has, and quote or
    spacing-only changes, are left out."""
    have = {_bare(x) for x in ours.splitlines() if _bare(x)}
    diff = list(difflib.unified_diff(after_base.splitlines(), theirs.splitlines(), lineterm="", n=2))
    out, hunk = [], []
    for ln in [*diff[2:], "@@"]:
        if ln.startswith("@@"):
            add = [_bare(x[1:]) for x in hunk if x[:1] == "+" and _bare(x[1:])]
            rem = [_bare(x[1:]) for x in hunk if x[:1] == "-" and _bare(x[1:])]
            done = all(a in have for a in add) and not any(r in have for r in rem)
            if hunk and sorted(add) != sorted(rem) and not done:
                out += hunk
            hunk = [ln]
        else:
            hunk.append(ln)
    return NL.join(out)


def risky(diff: str) -> list[str]:
    """Keys in changed lines that change how steps run: these are the ones to read first."""
    found = set()
    for ln in diff.splitlines():
        if ln[:1] in "+-" and (m := re.match(r"^[+-]\s*-?\s*([A-Za-z_-]+):", ln)) and m[1] in RISKY_KEYS:
            found.add(m[1])
    return sorted(found)


def keep_customized(ours: str, base: str, theirs: str, path: str) -> tuple[str, list[str], list[str], list, str]:
    """Your file + upstream's version bumps, new inputs and (veracode.yml) new settings.
    (text, applied notes, kept notes, bumps, not-applied diff)."""
    crlf = "\r\n" in ours
    o, b, t = (x.replace("\r\n", NL) for x in (ours, base, theirs))
    out, applied, kept, bumps, after_base = o, [], [], [], b
    if path.endswith((".yml", ".yaml")):
        out, bumps, kept = bump_versions(o, b, t)
        applied += [f"`{a}` {old} to {new}" for a, old, new in bumps]
        out, inputs = add_new_inputs(out, b, t)
        applied += [f"new input {x}" for x in inputs]
        after_base = add_new_inputs(bump_versions(b, b, t)[0], b, t)[0]
        if path == "veracode.yml":
            out, settings = add_new_settings(out, b, t)
            applied += [f"new setting `{s}`" for s in settings]
            after_base = add_new_settings(after_base, b, t)[0]
    rest = not_applied(after_base, t, out)
    return (out.replace(NL, "\r\n") if crlf else out), applied, kept, bumps, rest


# --------------------------------------------------------------------------- checks
def workflow_problems(files: dict[str, str]) -> set[tuple[str, str]]:
    """(file, problem): local `uses:` targets that don't exist, and reusable-workflow calls whose
    inputs or secrets don't match what the called workflow declares."""
    out = set()
    paths = set(files)
    docs = {
        p: load_yaml(t)[0] for p, t in files.items() if p.startswith(WORKFLOW_DIR) and p.endswith((".yml", ".yaml"))
    }
    for p, doc in docs.items():
        for (job, target, _), (where, site) in uses_sites(doc).items():
            if not target.startswith("./"):
                continue
            rel = target[2:].rstrip("/")
            exists = rel in paths or any(x.startswith(rel + "/") for x in paths)
            if not exists:
                out.add((p, f"job `{job}` uses `{target}`, which doesn't exist"))
                continue
            if where[0] != "job" or rel not in docs:
                continue
            called = docs[rel] or {}
            on = called.get("on", called.get(True)) if isinstance(called, dict) else None
            wc = on.get("workflow_call") if isinstance(on, dict) else None
            wc = wc if isinstance(wc, dict) else {}
            declared = wc.get("inputs") if isinstance(wc.get("inputs"), dict) else {}
            secrets = wc.get("secrets") if isinstance(wc.get("secrets"), dict) else {}
            given = _with(site) or {}
            for name, spec in declared.items():
                spec = spec if isinstance(spec, dict) else {}
                if spec.get("required") and "default" not in spec and name not in given:
                    out.add((p, f"job `{job}` doesn't pass required input `{name}` to `{target}`"))
            for name in given:
                if name not in declared:
                    out.add((p, f"job `{job}` passes input `{name}`, which `{target}` doesn't declare"))
            passed = site.get("secrets")
            if passed != "inherit":
                passed = passed if isinstance(passed, dict) else {}
                for name, spec in secrets.items():
                    if isinstance(spec, dict) and spec.get("required") and name not in passed:
                        out.add((p, f"job `{job}` doesn't pass required secret `{name}` to `{target}`"))
    return out


class ActionInputs:
    """Inputs an action declares at a ref (its action.yml), cached. None if it can't be read."""

    def __init__(self, gh: GitHub):
        self.gh, self.cache, self.lock = gh, {}, threading.Lock()

    def get(self, action: str, ref: str):
        key = (action, ref)
        with self.lock:
            if key in self.cache:
                return self.cache[key]
        parts = action.split("/")
        result = None
        safe_parts = (
            len(parts) >= 2
            and not action.startswith(("./", "docker://"))
            and all(SAFE_SEG_RE.fullmatch(seg) and seg not in (".", "..") for seg in parts)
            and bool(ref)
            and ".." not in ref
            and not any(c.isspace() for c in ref)
        )
        if safe_parts:
            repo = f"{_q(parts[0])}/{_q(parts[1])}"
            sub = "/".join(_q(seg) for seg in parts[2:])
            for name in ("action.yml", "action.yaml"):
                path = f"{sub}/{name}" if sub else name
                url = f"https://raw.githubusercontent.com/{repo}/{_q(ref)}/{path}"
                req = urllib.request.Request(url, headers={"User-Agent": f"veracode-upstream-sync/{__version__}"})
                try:
                    with _urlopen(req, timeout=30) as r:
                        doc = load_yaml(r.read().decode("utf-8", "replace"))[0]
                    inputs = doc.get("inputs") if isinstance(doc, dict) else None
                    result = inputs if isinstance(inputs, dict) else {}
                    break
                except (urllib.error.URLError, TimeoutError, UnicodeDecodeError, http.client.HTTPException, OSError, GitHubError):
                    continue
        with self.lock:
            self.cache[key] = result
        return result


def action_problems(text: str, bumps: list, inputs: ActionInputs) -> list[str]:
    """For each bumped action: required inputs at the new version you don't pass, and inputs you pass
    that it no longer declares. Only problems the old version didn't have."""
    doc = load_yaml(text)[0]
    if not isinstance(doc, dict) or not bumps:
        return []
    moved = {a: (old, new) for a, old, new in bumps}
    out = []
    for (job, action, _), (_, site) in uses_sites(doc).items():
        if action not in moved:
            continue
        old, new = moved[action]
        before, after = inputs.get(action, old), inputs.get(action, new)
        if after is None or before is None:
            continue
        given = _with(site) or {}
        for name, spec in after.items():
            spec = spec if isinstance(spec, dict) else {}
            was = before.get(name) if isinstance(before.get(name), dict) else None
            newly_required = (
                spec.get("required")
                and "default" not in spec
                and not (was and was.get("required") and "default" not in was)
            )
            if newly_required and name not in given:
                out.append(f"`{action}@{new}` in job `{job}` now requires input `{name}`")
        for name in given:
            if name in before and name not in after:
                out.append(f"`{action}@{new}` in job `{job}` no longer has input `{name}` you pass")
    return sorted(set(out))


def payload_keys(text: str) -> set[str]:
    return set(re.findall(r"client_payload\.user_config\.([A-Za-z0-9_]+)", text))


def udiff(old: str, new: str, path: str, existed: bool = True, exists: bool = True) -> str:
    """A unified diff `git apply` accepts: line endings kept, a missing final newline marked."""
    out = []
    a, b = (f"a/{path}" if existed else "/dev/null"), (f"b/{path}" if exists else "/dev/null")
    for ln in difflib.unified_diff(old.splitlines(True), new.splitlines(True), a, b):
        out.append(ln if ln.endswith(NL) else ln + NL + "\\ No newline at end of file" + NL)
    return "".join(out)


def uses_refs(text: str) -> set[str]:
    """`owner/repo[/path]@ref` of every remote action or reusable workflow the file calls."""
    out = set()
    for ln in text.splitlines():
        if (m := USES_LINE_RE.match(ln)) and not m.group(2).startswith(("./", "docker://")):
            out.add(f"{m.group(2)}@{m.group(3)}")
    return out


def _names(gh: GitHub, path: str, org: str, key: str) -> set[str] | None:
    """Upper-cased names in a secrets or variables listing; None if the token can't read it."""
    try:
        return {str(x.get("name", "")).upper() for x in gh.pages(path, org, key)}
    except GitHubError:
        return None


def _environments(text: str) -> set[str]:
    """Environments the workflow's jobs run in (literal names): their secrets count too."""
    doc = load_yaml(text)[0]
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    out = set()
    for job in jobs.values() if isinstance(jobs, dict) else ():
        env = job.get("environment") if isinstance(job, dict) else None
        env = env.get("name") if isinstance(env, dict) else env
        if isinstance(env, str) and env.strip() and "${{" not in env:
            out.add(env.strip())
    return out


def check_secrets(gh: GitHub, plan: Plan, before: dict[str, str], after: dict[str, str]) -> None:
    """Secrets and variables the updated workflows use that the current ones don't, and that this repo
    can't see (repo, org shared with the repo, or the job's environment)."""
    had = {(k, n.upper()) for t in before.values() for k, n in REF_RE.findall(t)}
    needed: dict[tuple, tuple] = {}
    for p, t in sorted(after.items()):
        if before.get(p) != t:
            for kind, name in REF_RE.findall(t):
                if (kind, name.upper()) not in had and name.upper() != "GITHUB_TOKEN":
                    needed.setdefault((kind, name.upper()), (name, p))
    for kind, label in (("secrets", "secret"), ("vars", "variable")):
        wanted = [(ref[1], name, p) for ref, (name, p) in sorted(needed.items()) if ref[0] == kind]
        if not wanted:
            continue
        key = "secrets" if kind == "secrets" else "variables"
        lists = [_names(gh, f"/repos/{plan.repo}/actions/{ep}", plan.org, key) for ep in (key, f"organization-{key}")]
        for upper, name, p in wanted:
            envs = [
                _names(gh, f"/repos/{plan.repo}/environments/{urllib.parse.quote(e, safe='')}/{key}", plan.org, key)
                for e in sorted(_environments(after[p]))
            ]
            readable = [x for x in lists + envs if x is not None]
            if any(upper in x for x in readable):
                continue
            old = RENAMED_SECRETS.get(upper) if kind == "secrets" else None
            what = f"`{name}`" + (
                f" with the value of `{old}` (upstream renamed it)" if old and (kind, old) in had else ""
            )
            if len(readable) < len(lists) + len(envs):
                plan.check.append(
                    f"Confirm {label} {what} exists for this repo, used by `{p}` (the token can't list {label}s)"
                )
            else:
                plan.fix.append(
                    f"Add {label} {what} (org or repo Settings > Secrets and variables > Actions), used by `{p}`"
                )


def _pattern_allows(uses: str, pattern: str) -> bool:
    """GitHub's allow-list match: case-insensitive; `owner/repo@ref` allows only that ref."""
    uses, pattern = uses.lower(), pattern.strip().lower()
    if fnmatch.fnmatchcase(uses, pattern):
        return True
    if "@" in pattern and not pattern.endswith("@*"):
        return False
    return fnmatch.fnmatchcase(uses.split("@")[0], pattern.split("@")[0])


def check_actions_policy(gh: GitHub, plan: Plan, new_uses: set[str]) -> None:
    """Actions the update starts calling that the repo's Actions policy doesn't allow."""
    if not new_uses:
        return
    try:
        policy = gh.req("GET", f"/repos/{plan.repo}/actions/permissions", plan.org) or {}
        selected = {}
        if policy.get("allowed_actions") == "selected":
            selected = gh.req("GET", f"/repos/{plan.repo}/actions/permissions/selected-actions", plan.org) or {}
    except GitHubError:
        names = ", ".join(f"`{u.split('@')[0]}`" for u in sorted(new_uses))
        plan.check.append(f"Confirm the Actions policy allows {names} (the token can't read it)")
        return
    allowed = policy.get("allowed_actions")
    for uses in sorted(new_uses):
        name = uses.split("@")[0]
        tip = VERACODE_TIP if name.lower().startswith("veracode/") else ""
        github_owned = selected.get("github_owned_allowed") and name.split("/")[0].lower() in ("actions", "github")
        by_pattern = any(_pattern_allows(uses, pat) for pat in selected.get("patterns_allowed") or [])
        if not (allowed == "all" or (allowed == "selected" and (github_owned or by_pattern))):
            if allowed == "selected" and selected.get("verified_allowed"):  # no API tells who is verified
                plan.check.append(
                    f"Confirm `{name}` is from a verified creator, or allow it in Settings > Actions{tip}"
                )
            else:
                plan.fix.append(f"Allow the action `{name}` in Settings > Actions (the policy blocks it){tip}")
        if policy.get("sha_pinning_required") and not SHA_RE.fullmatch(uses.split("@")[-1]):
            plan.fix.append(f"Pin `{uses}` to a full commit SHA (this repo requires it)")


# --------------------------------------------------------------------------- per-repo plan
@dataclasses.dataclass
class Plan:
    org: str
    repo: str = ""
    status: str = ""  # ready, review, fix-first, pr-open, up-to-date, skipped, error; --revert: revert, reverted
    detail: str = ""
    pr: str = ""
    verdict: str = ""  # ready, review or fix-first, also when a PR is already open
    base: str = ""
    base_how: str = ""
    updated: list = dataclasses.field(default_factory=list)
    added: list = dataclasses.field(default_factory=list)
    removed: list = dataclasses.field(default_factory=list)
    kept: dict = dataclasses.field(default_factory=dict)  # path -> {"applied": [...], "kept": [...]}
    not_applied: dict = dataclasses.field(default_factory=dict)  # path -> diff
    notes: list = dataclasses.field(default_factory=list)  # informational
    fix: list = dataclasses.field(default_factory=list)  # must fix before merging
    check: list = dataclasses.field(default_factory=list)  # worth checking, not blocking
    superseded: list = dataclasses.field(default_factory=list)  # older update PRs closed (or to close)
    auto_merge: dict = dataclasses.field(default_factory=dict)
    auto_merge_setting: str = ""
    writes: dict = dataclasses.field(default_factory=dict)  # path -> (mode, bytes | None for delete)
    diffs: dict = dataclasses.field(default_factory=dict)  # path -> unified diff of this PR's change


STATUS_DETAIL = {
    "ready": "safe to merge",
    "review": "safe to merge; review what wasn't applied",
    "fix-first": "fix before merging",
}


def _text(data: bytes) -> str | None:
    if b"\0" in data[:8000]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _q(ref: str) -> str:
    return urllib.parse.quote(ref, safe="")


def get_tree(gh: GitHub, plan: Plan, sha: str) -> dict[str, tuple[str, str]]:
    data = gh.req("GET", f"/repos/{plan.repo}/git/trees/{sha}?recursive=1", plan.org)
    if data.get("truncated"):
        raise GitHubError(0, "repo tree too large for the API")
    return {t["path"]: (t["mode"], t["sha"]) for t in data["tree"] if t["type"] == "blob"}


def get_blob(gh: GitHub, plan: Plan, sha: str, cache: dict) -> bytes:
    if sha not in cache:
        cache[sha] = base64.b64decode(gh.req("GET", f"/repos/{plan.repo}/git/blobs/{sha}", plan.org)["content"])
    return cache[sha]


def _ours(message: str) -> bool:
    lines = message.splitlines()
    return any(ln.startswith(f"{TRAILER}:") for ln in lines) or message.startswith("Update Veracode integration")


def tool_only(gh: GitHub, plan: Plan, base: str, head: str) -> bool:
    """Every commit on `head` that isn't on `base` was made by this tool."""
    try:
        cmp = gh.req("GET", f"/repos/{plan.repo}/compare/{_q(base)}...{_q(head)}", plan.org) or {}
    except GitHubError:
        return False
    commits = cmp.get("commits") or []
    return cmp.get("total_commits", len(commits)) <= len(commits) and all(
        _ours((c.get("commit") or {}).get("message", "")) for c in commits
    )


def _unreadable(e: GitHubError, args) -> tuple[str, str]:
    if e.skip:
        return "skipped", str(e)
    return ("skipped", f"no `{args.repo_name}` repo") if e.status == 404 else ("error", str(e))


def plan_repo(auth: Auth, up: Upstream, org: str, args, inputs: ActionInputs) -> Plan:
    gh = auth.gh
    plan = Plan(org, f"{org}/{args.repo_name}")
    try:
        repo = gh.req("GET", f"/repos/{plan.repo}", org)
    except GitHubError as e:
        plan._auth_error = e.status == 401
        plan.status, plan.detail = _unreadable(e, args)
        return plan
    if repo.get("archived"):
        plan.status, plan.detail = "skipped", "repo is archived"
        return plan
    if repo.get("disabled"):
        plan.status, plan.detail = "skipped", "repo is disabled"
        return plan
    if args.apply and not auth.is_app and repo.get("permissions") and not repo["permissions"].get("push"):
        plan.status, plan.detail = "skipped", "the token can't push to this repo"
        return plan
    plan.repo = repo.get("full_name") or plan.repo
    branch = repo.get("default_branch")
    if not branch:
        plan.status, plan.detail = "skipped", "repo is empty"
        return plan
    try:
        head = gh.req("GET", f"/repos/{plan.repo}/commits/{_q(branch)}", org)["sha"]
    except GitHubError as e:
        if e.status == 409 or (e.status == 404 and ("empty" in str(e).lower() or repo.get("size") == 0)):
            plan.status, plan.detail = "skipped", "repo is empty"
            return plan
        raise
    plan._default, plan._head, plan._pr = branch, head, None
    ours = get_tree(gh, plan, head)
    cache: dict[str, bytes] = {}

    def mine(path) -> bytes:
        return get_blob(gh, plan, ours[path][1], cache)

    marker = None
    if MARKER in ours:
        try:
            raw_marker = json.loads(mine(MARKER)).get("commit")
            marker = raw_marker if isinstance(raw_marker, str) and SHA_RE.fullmatch(raw_marker) else None
        except (ValueError, AttributeError):
            marker = None
    if marker == up.sha:
        plan.status, plan.detail = "up-to-date", f"already on upstream {up.sha[:7]}"
        return plan
    if marker and marker not in up.trees and up.is_ancestor(up.sha, marker):
        plan.status, plan.detail = "up-to-date", f"already on newer upstream {marker[:7]}"
        return plan
    if marker in up.trees:
        plan.base, plan.base_how = marker, "last sync"
    else:
        plan.base, plan.base_how = up.best_base(ours) or "", "best match"
    base = up.trees.get(plan.base, {})

    plan._branch = f"{BRANCH_PREFIX}{up.sha[:10]}"
    owner = plan.repo.split("/", 1)[0]
    same = gh.req("GET", f"/repos/{plan.repo}/pulls?state=all&head={_q(owner)}:{_q(plan._branch)}", org) or []
    open_now = next((pr for pr in same if pr["state"] == "open"), None)
    if open_now:
        plan._pr, plan.pr = open_now, open_now["html_url"]
        if not (args.force or args.auto_merge):
            plan.status, plan.detail = "pr-open", "PR already open"
            return plan
    elif same and not args.force:
        plan.pr = same[0]["html_url"]
        plan.status, plan.detail = "skipped", "this upstream commit's PR was merged or closed before (use --force)"
        return plan
    plan._older = [
        pr
        for pr in gh.pages(f"/repos/{plan.repo}/pulls?state=open", org)
        if pr["head"]["ref"].startswith(BRANCH_PREFIX)
        and pr["head"]["ref"] != plan._branch
        and ((pr["head"].get("repo") or {}).get("full_name") or "").lower() == plan.repo.lower()
    ]

    keep_globs = (*PROTECTED, *args.keep)

    def customized(p) -> bool:
        """Content never seen in upstream's history (line endings ignored)."""
        sha = ours[p][1]
        if sha in up.history.get(p, ()):
            return False
        data = mine(p)
        return not (b"\r\n" in data and blob_sha(data.replace(b"\r\n", b"\n")) in up.history.get(p, ()))

    theirs = up.tree
    kept_texts: dict[str, str] = {}
    for p in sorted(set(ours) | set(theirs)):
        if p == MARKER or CLI_RE.match(p):
            continue
        Y, T, B = ours.get(p), theirs.get(p), base.get(p)
        if Y and T and Y[1] == T[1]:
            continue
        if any(fnmatch.fnmatch(p, g) for g in keep_globs):
            if Y and T:
                plan.notes.append(f"`{p}`: protected, upstream's version not applied")
            continue
        if Y is None:
            if B is None:
                plan.writes[p] = (T[0], up.blob(T[1]))
                plan.added.append(p)
            else:
                plan.notes.append(f"`{p}`: you deleted it; upstream still has it (not restored)")
            continue
        is_custom = customized(p)
        if T is None:
            if is_custom:
                plan.notes.append(f"`{p}`: upstream removed it; yours is kept")
            else:
                plan.writes[p] = (Y[0], None)
                plan.removed.append(p)
            continue
        if not is_custom:
            plan.writes[p] = (T[0], up.blob(T[1]))
            plan.updated.append(p)
            continue
        o_text, t_text = _text(mine(p)), _text(up.blob(T[1]))
        if o_text is None or t_text is None:
            plan.kept[p] = {"applied": [], "kept": ["not text: kept as is"]}
            plan.check.append(f"`{p}` is a binary file you changed; upstream changed it too (yours kept)")
            continue
        b_text = (_text(up.blob(B[1])) or "") if B else ""
        new, applied, kept_notes, bumps, rest = keep_customized(o_text, b_text, t_text, p)
        kept_texts[p] = new
        plan.kept[p] = {"applied": applied, "kept": kept_notes}
        if rest:
            plan.not_applied[p] = rest
        if new != o_text:
            plan.writes[p] = (Y[0], new.encode("utf-8"))
        if p.endswith((".yml", ".yaml")):
            plan.fix += [f"`{p}`: {x}" for x in action_problems(new, bumps, inputs)]

    # files upstream removed that a kept file still refers to: keep them
    for p in list(plan.removed):
        if any(p in t for t in kept_texts.values()):
            plan.removed.remove(p)
            del plan.writes[p]
            plan.notes.append(f"`{p}`: upstream removed it, kept because your customized files use it")

    plan._kept_texts = kept_texts
    if not plan.writes:
        plan.status, plan.detail = "up-to-date", "nothing to change"
        return plan

    final = {p: d for p, (_, d) in plan.writes.items() if d is not None}

    def final_text(p):
        return _text(final[p] if p in final else mine(p)) or ""

    def current_text(p):
        return _text(mine(p)) or ""

    def wf(p):
        return p.startswith(WORKFLOW_DIR) and p.endswith((".yml", ".yaml"))

    def calls(p):
        return wf(p) or (p.startswith(".github/actions/") and p.endswith((".yml", ".yaml")))
    after_paths = [p for p in set(ours) | set(final) if p not in plan.writes or plan.writes[p][1] is not None]
    for p in sorted(p for p in final if p.endswith((".yml", ".yaml"))):
        err = load_yaml(final_text(p))[1]
        if err and not load_yaml(up.text(theirs.get(p)) if p in theirs else "")[1]:
            plan.fix.append(f"`{p}` is not valid YAML: {err}")
    before_wf = {p: current_text(p) for p in ours if wf(p)}
    after_wf = {p: final_text(p) for p in after_paths if wf(p)}
    after = workflow_problems(after_wf)
    pure = workflow_problems({p: up.text(e) for p, e in theirs.items() if wf(p)})
    plan.fix += [f"`{f}`: {x}" for f, x in sorted(after - workflow_problems(before_wf) - pure)]
    upstream_keys = set().union(*(payload_keys(up.text(e)) for p, e in theirs.items() if wf(p)))
    for p, t in kept_texts.items():
        gone = sorted(payload_keys(t) - upstream_keys) if wf(p) else []
        if gone:
            plan.check.append(
                f"`{p}` reads settings upstream's workflows no longer read: {', '.join(gone)} "
                "(the Veracode app may stop sending them)"
            )
    check_secrets(gh, plan, before_wf, after_wf)
    before_uses = set().union(set(), *(uses_refs(current_text(p)) for p in ours if calls(p)))
    after_uses = set().union(set(), *(uses_refs(final_text(p)) for p in after_paths if calls(p)))
    check_actions_policy(gh, plan, after_uses - before_uses)

    for p, (_, d) in plan.writes.items():
        old = _text(mine(p)) if p in ours else ""
        new = _text(d) if d is not None else ""
        if old is not None and new is not None:
            plan.diffs[p] = udiff(old, new, p, p in ours, d is not None)
    plan.writes[MARKER] = (
        "100644",
        (json.dumps({"upstream": up.url, "ref": up.ref, "commit": up.sha}, indent=2) + NL).encode(),
    )
    plan.verdict = "fix-first" if plan.fix else "review" if (plan.not_applied or plan.check) else "ready"
    if plan._pr and not args.force:
        plan.status, plan.detail = "pr-open", "PR already open"
    else:
        plan.status, plan.detail = plan.verdict, STATUS_DETAIL[plan.verdict]
    return plan


# --------------------------------------------------------------------------- PR
STATUS_LINE = {
    "ready": "**Safe to merge.** Nothing to review.",
    "review": "**Safe to merge.** Your customized files are kept; upstream changes not applied to them are listed below.",
    "fix-first": "**Fix before merging.** See the list below.",
}


def pr_body(plan: Plan, up: Upstream) -> str:
    web = up.url.removesuffix(".git")
    lines = [
        STATUS_LINE[plan.verdict],
        "",
        (
            f"Updates this repo to Veracode upstream [`{up.sha[:7]}`]({web}/commit/{up.sha}) "
            f"(was `{plan.base[:7] or 'unknown'}`, {plan.base_how})."
        ),
        "",
    ]
    if plan.fix:
        lines += ["### Fix before merging", "", *(f"- [ ] {x}" for x in plan.fix), ""]
    if plan.check:
        lines += ["### Check", "", *(f"- [ ] {x}" for x in plan.check), ""]
    kept = {
        p: k["applied"] + k["kept"] for p, k in plan.kept.items() if k["applied"] or k["kept"] or p in plan.not_applied
    }
    if kept:
        lines += ["### Your customized files (kept)", ""]
        for p, bits in kept.items():
            lines.append(f"- `{p}`" + (f": {'; '.join(bits)}" if bits else ": as is"))
        lines.append("")
    if plan.not_applied:
        lines += [
            "### Upstream changes not applied",
            "",
            (
                "Upstream also changed these files, which you customized. Merging without these changes keeps "
                "today's behaviour. Apply any you want by hand. Lines marked as risky change how steps run."
            ),
            "",
        ]
        for p, d in plan.not_applied.items():
            r = risky(d)
            title = f"<code>{html.escape(p)}</code>" + (f" (risky: {', '.join(r)})" if r else "")
            body = d if len(d) <= DIFF_LIMIT else d[:DIFF_LIMIT].rsplit(NL, 1)[0] + NL + "... (cut, see the report)"
            fence = _fence(body)
            lines += [f"<details><summary>{title}</summary>", "", f"{fence}diff", body, fence, "", "</details>", ""]
    files = [("Updated", plan.updated), ("Added", plan.added), ("Removed", plan.removed)]
    if any(f for _, f in files):
        lines += ["<details><summary>Files updated from upstream</summary>", ""]
        for title, fs in files:
            if fs:
                lines += [f"**{title}**", "", *(f"- `{p}`" for p in fs), ""]
        lines += ["</details>", ""]
    if plan.notes:
        lines += ["<details><summary>Notes</summary>", "", *(f"- {x}" for x in plan.notes), "", "</details>", ""]
    lines += [
        "After merging, run one scan to confirm it works.",
        "",
        f"<sub>veracode_upstream_sync.py {__version__}</sub>",
    ]
    body = NL.join(lines)
    return body if len(body) < 60000 else body[:60000].rsplit(NL, 1)[0] + NL + "\n_(cut: see the report)_"


def _best_effort(call) -> str:
    """Follow-up calls (labels, reviewers, comments) must not fail the repo: return the error instead."""
    try:
        call()
        return ""
    except GitHubError as e:
        return str(e)


def commit_writes(gh: GitHub, plan: Plan, parent: str, message: str) -> str:
    """One commit with every planned write on top of `parent`. Text goes inline in the tree request."""
    entries = []
    for p, (mode, data) in sorted(plan.writes.items()):
        entry = {"path": p, "mode": mode, "type": "blob"}
        if data is None:
            entry["sha"] = None
        elif (text := _text(data)) is not None:
            entry["content"] = text
        else:
            body = {"content": base64.b64encode(data).decode(), "encoding": "base64"}
            entry["sha"] = gh.req("POST", f"/repos/{plan.repo}/git/blobs", plan.org, body)["sha"]
        entries.append(entry)
    tree_sha = gh.req("GET", f"/repos/{plan.repo}/git/commits/{parent}", plan.org)["tree"]["sha"]
    tree = gh.req("POST", f"/repos/{plan.repo}/git/trees", plan.org, {"base_tree": tree_sha, "tree": entries})["sha"]
    body = {"message": message, "tree": tree, "parents": [parent]}
    return gh.req("POST", f"/repos/{plan.repo}/git/commits", plan.org, body)["sha"]


def push_branch(gh: GitHub, plan: Plan, branch: str, commit: str) -> None:
    """Create or move the branch. Never overwrites a branch someone else committed to."""
    try:
        gh.req("POST", f"/repos/{plan.repo}/git/refs", plan.org, {"ref": f"refs/heads/{branch}", "sha": commit})
        return
    except GitHubError as e:
        if e.status != 422 or "already exists" not in str(e).lower():
            raise
    if not tool_only(gh, plan, plan._head, branch):
        raise GitHubError(0, f"branch {branch} has commits from someone else; merge or close its PR, or delete it")
    gh.req("PATCH", f"/repos/{plan.repo}/git/refs/heads/{_q_ref(branch)}", plan.org, {"sha": commit, "force": True})


def follow_up(gh: GitHub, plan: Plan, number: int, args, labels: list[str], draft: bool, refresh=False) -> None:
    issue = f"/repos/{plan.repo}/issues/{number}"
    errors = [_best_effort(lambda: gh.req("POST", f"{issue}/labels", plan.org, {"labels": labels}))]
    if refresh and not draft:
        errors.append(_best_effort(lambda: _delete_label(gh, plan, number, NEEDS_WORK)))
    users = [r for r in args.reviewers if not r.startswith("team:")]
    teams = [r.split(":", 1)[1] for r in args.reviewers if r.startswith("team:")]
    if users or teams:
        body = {"reviewers": users, "team_reviewers": teams}
        errors.append(
            _best_effort(
                lambda: gh.req("POST", f"/repos/{plan.repo}/pulls/{number}/requested_reviewers", plan.org, body)
            )
        )
    if draft and args.assign_drafts:
        errors.append(
            _best_effort(lambda: gh.req("POST", f"{issue}/assignees", plan.org, {"assignees": args.assign_drafts}))
        )
    plan.notes += [f"PR follow-up failed: {e}" for e in errors if e]


def _delete_label(gh: GitHub, plan: Plan, number: int, label: str) -> None:
    try:
        gh.req("DELETE", f"/repos/{plan.repo}/issues/{number}/labels/{_q(label)}", plan.org)
    except GitHubError as e:
        if e.status != 404:
            raise


MARK_READY_MUTATION = """mutation($id: ID!) {
  markPullRequestReadyForReview(input: {pullRequestId: $id}) { pullRequest { isDraft } }
}"""
CONVERT_DRAFT_MUTATION = """mutation($id: ID!) {
  convertPullRequestToDraft(input: {pullRequestId: $id}) { pullRequest { isDraft } }
}"""


def open_pr(auth: Auth, up: Upstream, plan: Plan, args) -> None:
    gh = auth.gh
    msg = f"Update Veracode integration to upstream {up.sha[:10]}\n\n{TRAILER}: {up.sha}\n"
    commit = commit_writes(gh, plan, plan._head, msg)
    push_branch(gh, plan, plan._branch, commit)
    title = f"Veracode integration update ({up.sha[:7]})"
    draft = bool(plan.fix)
    if plan._pr:  # --force on an open PR: refresh it
        pr = gh.req(
            "PATCH",
            f"/repos/{plan.repo}/pulls/{plan._pr['number']}",
            plan.org,
            {"title": title, "body": pr_body(plan, up)},
        )
        was_draft = bool(pr.get("draft"))
        node_id = pr.get("node_id") or plan._pr.get("node_id")
        if node_id and was_draft != draft:
            mut = CONVERT_DRAFT_MUTATION if draft else MARK_READY_MUTATION
            err = _best_effort(lambda: gh.graphql(mut, {"id": node_id}, plan.org))
            if err:
                plan.notes.append(f"PR follow-up failed: could not update draft state: {err}")
            else:
                pr["draft"] = draft
    else:
        payload = {
            "title": title,
            "head": plan._branch,
            "base": plan._default,
            "body": pr_body(plan, up),
            "draft": draft,
        }
        try:
            pr = gh.req("POST", f"/repos/{plan.repo}/pulls", plan.org, payload)
        except GitHubError as e:
            if not (e.status == 422 and draft and "draft" in str(e).lower()):
                raise
            pr = gh.req("POST", f"/repos/{plan.repo}/pulls", plan.org, {**payload, "draft": False})
    refresh = plan._pr is not None
    plan._pr, plan.pr, plan._commit = pr, pr["html_url"], commit
    follow_up(gh, plan, pr["number"], args, [SYNC_LABEL] + ([NEEDS_WORK] if draft else []), draft, refresh)
    for old in plan._older:  # an older upstream commit's PR: replaced by this one
        n = old["number"]
        comment = {"body": f"Superseded by #{pr['number']} (newer upstream)."}
        err = _best_effort(
            lambda n=n, c=comment: gh.req("POST", f"/repos/{plan.repo}/issues/{n}/comments", plan.org, c)
        )
        err = err or _best_effort(
            lambda n=n: gh.req("PATCH", f"/repos/{plan.repo}/pulls/{n}", plan.org, {"state": "closed"})
        )
        if err:
            plan.notes.append(f"could not close older update PR #{n}: {err}")
            continue
        plan.superseded.append(n)
        if tool_only(gh, plan, plan._head, old["head"]["ref"]):
            _best_effort(
                lambda o=old: gh.req(
                    "DELETE", f"/repos/{plan.repo}/git/refs/heads/{_q_ref(o['head']['ref'])}", plan.org
                )
            )


# --------------------------------------------------------------------------- auto-merge
# GitHub's own auto-merge: GitHub merges only once branch protection, required reviews and checks pass.
AUTO_MERGE_READY = "every check passed and nothing to review"
MERGE_METHODS = (("MERGE", "mergeCommitAllowed"), ("SQUASH", "squashMergeAllowed"), ("REBASE", "rebaseMergeAllowed"))
AUTO_MERGE_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    autoMergeAllowed mergeCommitAllowed squashMergeAllowed rebaseMergeAllowed viewerDefaultMergeMethod
    pullRequest(number: $number) { id state isDraft merged headRefOid autoMergeRequest { mergeMethod } }
  }
}"""
REPO_QUERY = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    autoMergeAllowed mergeCommitAllowed squashMergeAllowed rebaseMergeAllowed viewerDefaultMergeMethod
  }
}"""
ENABLE_AUTO_MERGE = """mutation($id: ID!, $method: PullRequestMergeMethod!, $head: GitObjectID!) {
  enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: $method, expectedHeadOid: $head}) {
    pullRequest { autoMergeRequest { mergeMethod } }
  }
}"""


def pick_merge_method(repo: dict) -> str | None:
    """The only merge method the repo allows, else GitHub's default for this token if allowed, else the first."""
    allowed = [m for m, flag in MERGE_METHODS if repo.get(flag)]
    if len(allowed) == 1:
        return allowed[0]
    default = repo.get("viewerDefaultMergeMethod")
    return default if default in allowed else (allowed[0] if allowed else None)


def _refused(e: GitHubError) -> str:
    low = str(e).lower()
    if "clean status" in low:
        return "the PR can already merge (no required reviews or checks pending), so GitHub can't queue it: merge it by hand"
    if "auto merge is not allowed" in low or "auto-merge is not allowed" in low:
        return "Allow auto-merge is off in this repo (Settings > General; --allow-auto-merge turns it on)"
    if e.types & {"FORBIDDEN", "INSUFFICIENT_SCOPES"} or e.status in (401, 403) or "not accessible" in low:
        return f"no permission to enable auto-merge: {e}"
    return f"GitHub refused: {e}"


def existing_pr_problem(gh: GitHub, plan: Plan, pr: dict) -> str | None:
    """An open update PR may auto-merge only if it holds only this tool's commits and changes exactly
    what this run would change."""
    if pr.get("draft"):
        return "the PR is a draft"
    if NEEDS_WORK in {lb.get("name") for lb in pr.get("labels") or []}:
        return f"the PR is labeled {NEEDS_WORK}"
    if not tool_only(gh, plan, plan._head, pr["head"]["sha"]):
        return "the PR branch has commits from someone else"
    try:
        cmp = gh.req("GET", f"/repos/{plan.repo}/compare/{plan._head}...{pr['head']['sha']}", plan.org) or {}
    except GitHubError as e:
        return f"could not compare the PR: {e}"
    have = {}
    for f in cmp.get("files") or []:
        have[f["filename"]] = None if f.get("status") == "removed" else f.get("sha")
        if f.get("previous_filename"):
            have[f["previous_filename"]] = None
    want = {p: (blob_sha(d) if d is not None else None) for p, (_, d) in plan.writes.items()}
    have.pop(MARKER, None), want.pop(MARKER, None)
    if have != want:
        return "the PR no longer matches a fresh run; re-run with --force to refresh it"
    return None


def auto_merge(gh: GitHub, plan: Plan, args) -> dict:
    """Turn on GitHub's auto-merge for this run's PR when it qualifies. Never raises."""
    dry = not args.apply
    pr = plan._pr
    out: dict = {"pr": pr["number"] if pr else None}

    def result(status: str, reason: str) -> dict:
        return {**out, "status": status, "reason": reason}

    if plan.verdict != "ready":
        return result("not-eligible", "only PRs with nothing to fix or review qualify")
    head = getattr(plan, "_commit", None)
    if pr and not head:  # opened by an earlier run: check it again
        if problem := existing_pr_problem(gh, plan, pr):
            return result("not-eligible", problem)
        head = pr["head"]["sha"]
    owner, name = plan.repo.split("/")
    try:
        if pr:
            repo = gh.graphql(AUTO_MERGE_QUERY, {"owner": owner, "name": name, "number": pr["number"]}, plan.org)
        else:
            repo = gh.graphql(REPO_QUERY, {"owner": owner, "name": name}, plan.org)
        repo = repo.get("repository") or {}
    except GitHubError as e:
        return result("unavailable", _refused(e))
    method = pick_merge_method(repo)
    if method is None:
        return result("unavailable", "the repo allows no merge method")
    out["merge_method"] = method.lower()
    live = repo.get("pullRequest")
    if live:
        if live.get("merged") or live.get("state") != "OPEN":
            return result("not-eligible", "the PR is closed")
        if live.get("autoMergeRequest"):
            return result("already-enabled", "auto-merge was already on")
        if live.get("isDraft"):
            return result("not-eligible", "the PR is a draft")
        if head and live.get("headRefOid") != head:
            return result("unavailable", "the PR branch changed after it was checked; re-run")
    if not repo.get("autoMergeAllowed"):
        if not args.allow_auto_merge:
            return result(
                "unavailable",
                "Allow auto-merge is off in this repo (Settings > General; --allow-auto-merge turns it on)",
            )
        if not dry and pr:
            issue = f"/repos/{plan.repo}/issues/{pr['number']}"
            try:  # the label first: it is the record a later run uses to switch the setting back off
                gh.req("POST", f"{issue}/labels", plan.org, {"labels": [ALLOWED_LABEL]})
                gh.req("PATCH", f"/repos/{plan.repo}", plan.org, {"allow_auto_merge": True})
            except GitHubError as e:
                _best_effort(lambda: _delete_label(gh, plan, pr["number"], ALLOWED_LABEL))
                return result("unavailable", f"could not turn on Allow auto-merge (needs repo admin): {e}")
        out["allowed_auto_merge"] = True
    if dry or not live:
        return result("would-enable", AUTO_MERGE_READY)
    try:
        gh.graphql(
            ENABLE_AUTO_MERGE, {"id": live["id"], "method": method, "head": head or live["headRefOid"]}, plan.org
        )
    except GitHubError as e:
        return result("unavailable", _refused(e))
    return result("enabled", AUTO_MERGE_READY)


def restore_auto_merge_setting(gh: GitHub, plan: Plan, dry: bool) -> str:
    """Switch Allow auto-merge back off where --allow-auto-merge turned it on, once every PR it was turned
    on for is merged or closed (those PRs carry ALLOWED_LABEL). A setting that was already on is never
    touched. Never raises."""
    if plan.auto_merge.get("allowed_auto_merge"):
        return ""
    try:
        marked = [
            i
            for i in gh.pages(f"/repos/{plan.repo}/issues?state=all&labels={ALLOWED_LABEL}", plan.org)
            if "pull_request" in i
        ]
        if not marked or any(i.get("state") == "open" for i in marked):
            return ""
        number = plan.auto_merge.get("pr")
        if plan.auto_merge.get("status") in ("enabled", "already-enabled") and number:  # still needs it
            if not dry:
                gh.req("POST", f"/repos/{plan.repo}/issues/{number}/labels", plan.org, {"labels": [ALLOWED_LABEL]})
            return ""
        if dry:
            return "would switch Allow auto-merge back off"
        if (gh.req("GET", f"/repos/{plan.repo}", plan.org) or {}).get("allow_auto_merge"):
            gh.req("PATCH", f"/repos/{plan.repo}", plan.org, {"allow_auto_merge": False})
        for i in marked:
            _delete_label(gh, plan, i["number"], ALLOWED_LABEL)
    except GitHubError as e:
        return f"could not switch Allow auto-merge back off: {e}"
    return "switched Allow auto-merge back off"


# --------------------------------------------------------------------------- revert
def merge3(ours: str, base: str, theirs: str) -> tuple[str, bool]:
    """git merge-file: (result, had conflicts)."""
    with tempfile.TemporaryDirectory() as td:
        files = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            f = Path(td) / name
            f.write_bytes(text.encode("utf-8"))
            files.append(str(f))
        p = subprocess.run(["git", "merge-file", "-p", "--", *files], check=False, capture_output=True, timeout=120)
    return p.stdout.decode("utf-8", "replace"), p.returncode != 0


def revert_repo(auth: Auth, org: str, args) -> Plan:
    """Undo the last update: close its PR if still open, else open a PR that undoes the merged one.
    Only that update's changes are undone; later changes to the same files are kept."""
    gh = auth.gh
    plan = Plan(org, f"{org}/{args.repo_name}")
    try:
        repo = gh.req("GET", f"/repos/{plan.repo}", org)
    except GitHubError as e:
        plan._auth_error = e.status == 401
        plan.status, plan.detail = _unreadable(e, args)
        return plan
    if repo.get("archived"):
        plan.status, plan.detail = "skipped", "repo is archived"
        return plan
    if repo.get("disabled"):
        plan.status, plan.detail = "skipped", "repo is disabled"
        return plan
    if args.apply and not auth.is_app and repo.get("permissions") and not repo["permissions"].get("push"):
        plan.status, plan.detail = "skipped", "the token can't push to this repo"
        return plan
    plan.repo = repo.get("full_name") or plan.repo
    plan._default = repo.get("default_branch")
    if not plan._default:
        plan.status, plan.detail = "skipped", "repo is empty"
        return plan
    try:
        plan._head = gh.req("GET", f"/repos/{plan.repo}/commits/{_q(plan._default)}", org)["sha"]
    except GitHubError as e:
        if e.status == 409 or (e.status == 404 and ("empty" in str(e).lower() or repo.get("size") == 0)):
            plan.status, plan.detail = "skipped", "repo is empty"
            return plan
        raise
    mine = [
        p
        for p in gh.pages(f"/repos/{plan.repo}/pulls?state=all", org)
        if p["head"]["ref"].startswith(BRANCH_PREFIX)
        and ((p["head"].get("repo") or {}).get("full_name") or "").lower() == plan.repo.lower()
    ]
    if open_prs := [p for p in mine if p["state"] == "open"]:
        nums = ", ".join(f"#{p['number']}" for p in open_prs)
        plan.pr = open_prs[0]["html_url"]
        if not args.apply:
            plan.status, plan.detail = "revert", f"would close the open update PR {nums} (not merged)"
            return plan
        for p in open_prs:
            gh.req("PATCH", f"/repos/{plan.repo}/pulls/{p['number']}", org, {"state": "closed"})
            if tool_only(gh, plan, plan._head, p["head"]["ref"]):
                _best_effort(
                    lambda p=p: gh.req("DELETE", f"/repos/{plan.repo}/git/refs/heads/{_q_ref(p['head']['ref'])}", org)
                )
        plan.status, plan.detail = "reverted", f"closed the open update PR {nums} (it was not merged)"
        return plan
    merged = sorted((p for p in mine if p.get("merged_at")), key=lambda p: (p["merged_at"], p["number"]))
    if not merged:
        plan.status, plan.detail = "skipped", "nothing to revert: no merged update PR"
        return plan
    pr = merged[-1]
    sha10 = pr["head"]["ref"].rsplit("/", 1)[-1]
    plan._branch = REVERT_PREFIX + sha10
    owner = plan.repo.split("/", 1)[0]
    for p in gh.req("GET", f"/repos/{plan.repo}/pulls?state=all&head={_q(owner)}:{_q(plan._branch)}", org) or []:
        if p["state"] == "open":
            plan.status, plan.detail, plan.pr = "pr-open", "revert PR already open", p["html_url"]
            return plan
        if (p.get("merged_at") or "") > pr["merged_at"]:
            plan.status, plan.detail, plan.pr = "skipped", f"#{pr['number']} was already reverted", p["html_url"]
            return plan
    after = pr["head"]["sha"]
    merge = pr.get("merge_commit_sha")
    if merge and merge != after:
        anchor = gh.req("GET", f"/repos/{plan.repo}/git/commits/{merge}", org)["parents"][0]["sha"]
    else:  # fast-forward: the commit before the update
        commits = gh.req("GET", f"/repos/{plan.repo}/pulls/{pr['number']}/commits?per_page=100", org) or []
        anchor = (commits[0].get("parents") or [{}])[0].get("sha") if commits else None
        if not anchor:
            plan.status, plan.detail = "error", f"can't tell what #{pr['number']} changed; revert it by hand"
            return plan
    before = gh.req("GET", f"/repos/{plan.repo}/compare/{anchor}...{after}", org)["merge_base_commit"]["sha"]
    ours, a_tree, b_tree = (get_tree(gh, plan, c) for c in (plan._head, after, before))
    cache: dict[str, bytes] = {}
    for path in sorted(p for p in set(a_tree) | set(b_tree) if not CLI_RE.match(p)):
        a, b, o = a_tree.get(path), b_tree.get(path), ours.get(path)
        if a == b or o == b:
            continue  # not part of the update, or already undone
        if o == a:
            plan.writes[path] = (b[0], get_blob(gh, plan, b[1], cache)) if b else (o[0], None)
            (plan.updated if a and b else plan.added if b else plan.removed).append(path)
            continue
        texts = [_text(get_blob(gh, plan, x[1], cache)) if x else None for x in (o, a, b)]
        if None in texts:
            plan.fix.append(f"`{path}` changed after the update: revert it by hand")
            continue
        result, conflict = merge3(*texts)
        if conflict:
            plan.fix.append(f"`{path}` changed after the update on the same lines: revert it by hand")
            continue
        plan.writes[path] = (o[0], result.encode("utf-8"))
        plan.updated.append(path)
    if not plan.writes and not plan.fix:
        plan.status, plan.detail = "skipped", f"nothing to revert: files already match the state before #{pr['number']}"
        return plan
    for p, (_, d) in plan.writes.items():
        old = _text(get_blob(gh, plan, ours[p][1], cache)) if p in ours else ""
        new = _text(d) if d is not None else ""
        if old is not None and new is not None:
            plan.diffs[p] = udiff(old, new, p, p in ours, d is not None)
    plan.verdict = "fix-first" if plan.fix else "ready"
    plan.status = "revert"
    plan.detail = f"revert of #{pr['number']}" + (" (fix before merging)" if plan.fix else "")
    if args.apply and plan.writes:
        msg = f"Revert Veracode integration update {sha10}\n\nReverts #{pr['number']}.\n\n{TRAILER}: revert {sha10}\n"
        commit = commit_writes(gh, plan, plan._head, msg)
        push_branch(gh, plan, plan._branch, commit)
        clean_title = " ".join(str(pr.get("title") or "").split())[:240]
        payload = {
            "title": f"Revert: {clean_title}",
            "head": plan._branch,
            "base": plan._default,
            "body": revert_body(plan, pr, sha10),
            "draft": bool(plan.fix),
        }
        new = gh.req("POST", f"/repos/{plan.repo}/pulls", org, payload)
        plan.pr, plan.status = new["html_url"], "reverted"
        follow_up(gh, plan, new["number"], args, [SYNC_LABEL, "revert"], bool(plan.fix))
    return plan


def revert_body(plan: Plan, pr: dict, sha10: str) -> str:
    lines = [
        (
            f"Reverts #{pr['number']} (upstream `{sha10[:7]}`): files go back to how they were before that update. "
            "Changes made after it are kept."
        ),
        "",
    ]
    if plan.fix:
        lines += ["### Fix before merging", "", *(f"- [ ] {x}" for x in plan.fix), ""]
    for title, files in (("Restored", plan.updated), ("Re-added", plan.added), ("Removed", plan.removed)):
        if files:
            lines += [f"**{title}**", "", *(f"- `{p}`" for p in files), ""]
    lines += [f"Later runs skip upstream `{sha10[:7]}` for this repo; `--force` applies it again."]
    return NL.join(lines)


# --------------------------------------------------------------------------- report
ORDER = ["fix-first", "error", "review", "ready", "revert", "reverted", "pr-open", "up-to-date", "skipped"]


def split_hunks(diff: str) -> list[str]:
    """A not-applied diff as one entry per upstream change (hunk body, without its @@ line)."""
    out, cur = [], []
    for ln in diff.splitlines():
        if ln.startswith("@@"):
            if cur:
                out.append(NL.join(cur))
            cur = []
        else:
            cur.append(ln)
    if cur:
        out.append(NL.join(cur))
    return out


def _cell(value: str) -> str:
    """CSV cell a spreadsheet won't run as a formula."""
    s = "" if value is None else str(value)
    if s and (s[0] in ("=", "+", "-", "@", "\t", "\r") or s.lstrip()[:1] in ("=", "+", "-", "@")):
        return "'" + s
    return s


def issues(plans: list[Plan]) -> tuple[list[tuple], dict[str, list[str]]]:
    """Each distinct problem once, largest first, with an id: F fix before merging, C check, N upstream
    changes not applied. N is keyed on each upstream change (whatever else the org customized), then the
    changes to one file that the same orgs lack are one item. Returns ([(id, kind, file, text, orgs)], org -> ids)."""
    groups: dict[tuple, list[str]] = collections.defaultdict(list)
    hunks: dict[tuple, set] = {}
    for p in plans:
        for x in p.fix:
            groups[("F", "", x)].append(p.org)
        for x in p.check:
            groups[("C", "", x)].append(p.org)
        for f, d in p.not_applied.items():
            for h in dict.fromkeys(split_hunks(d)):
                hunks.setdefault((f, h), set()).add(p.org)
    same: dict[tuple, list[str]] = {}
    for (f, h), orgs in hunks.items():
        same.setdefault((f, frozenset(orgs)), []).append(h)
    for (f, orgs), hs in same.items():
        groups[("N", f, (NL + "@@" + NL).join(hs))] = list(orgs)
    out, ids = [], collections.defaultdict(list)
    for kind in "FCN":
        mine = sorted(((k, v) for k, v in groups.items() if k[0] == kind), key=lambda x: (-len(x[1]), x[0]))
        for n, ((_, f, text), orgs) in enumerate(mine, 1):
            out.append((f"{kind}{n}", kind, f, text, sorted(set(orgs), key=_natural)))
            for o in set(orgs):
                ids[o].append(f"{kind}{n}")
    return out, ids


def write_report(plans: list[Plan], up: Upstream | None, out: Path, args) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    by = collections.defaultdict(list)
    for p in plans:
        by[p.status].append(p)
    when = dt.datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    mode = "changes made" if args.apply else "dry run, nothing changed (add --apply to make the changes)"
    counts = ", ".join(f"{len(by[s])} {s}" for s in ORDER if by[s])
    if args.revert or up is None:
        what = "Revert of the last update" if args.revert else "Upstream update"
    else:
        what = f"Upstream `{up.sha[:7]}`" if up.sha.startswith(up.ref) else f"Upstream `{up.ref}` at `{up.sha[:7]}`"
    found, todo = issues(plans)
    am = any(p.auto_merge for p in plans)
    lines = [
        "# Veracode upstream update",
        "",
        f"{what}, {when}, {mode}.",
        f"{len(plans)} repos: {counts}.",
        "",
    ]
    n = {k: sum(1 for i in found if i[1] == k) for k in "FCN"}
    parts = [
        f"{n['F']} to fix before merging (F)",
        f"{n['C']} to check (C)",
        f"{n['N']} upstream changes not applied (N)",
    ]
    if any(n.values()):
        lines += ["Distinct items: " + ", ".join(x for x, c in zip(parts, n.values()) if c) + ".", ""]

    def row(p: Plan) -> str:
        link = f"[PR]({p.pr})" if p.pr else ""
        cells = [_md_cell(p.org), _md_cell(p.detail or p.status), link, " ".join(sorted(todo.get(p.org, []), key=_id_order))]
        if am:
            a = p.auto_merge
            reason = (
                f": {a['reason']}" if a.get("reason") and a.get("status") not in ("enabled", "would-enable") else ""
            )
            cells.append(_md_cell(f"{a.get('status', '')}{reason}"))
        return "| " + " | ".join(cells) + " |"

    head = "| Org | Result | PR | To do |" + (" Auto-merge |" if am else "")
    sep = "|---|---|---|---|" + ("---|" if am else "")
    ordered = sorted(plans, key=lambda p: (ORDER.index(p.status) if p.status in ORDER else 9, _natural(p.org)))
    quiet = [p for p in ordered if p.status in ("up-to-date", "skipped") and not todo.get(p.org)]
    active = [p for p in ordered if p not in quiet]
    if active:
        lines += [head, sep, *(row(p) for p in active), ""]
    if quiet:
        lines += [f"<details><summary>Nothing to do: {len(quiet)} repos</summary>", "", head, sep]
        lines += [*(row(p) for p in quiet), "", "</details>", ""]

    files = out / "files"
    for title, kind in (("Fix before merging", "F"), ("Check", "C")):
        items = [i for i in found if i[1] == kind]
        if items:
            lines += [f"## {title}", ""]
            lines += [f"- **{i}** {text} ({len(orgs)}: {', '.join(orgs)})" for i, _, _, text, orgs in items] + [""]
    changes = [i for i in found if i[1] == "N"]
    if changes:
        lines += [
            "## Upstream changes not applied",
            "",
            "Each change once, with the orgs whose customized file doesn't have it. Apply it by hand where you want it.",
            "",
        ]
        for i, _, f, text, orgs in changes:
            r = risky(text)
            example = f"files/{orgs[0]}/{f}"
            k = text.count(NL + "@@" + NL) + 1
            changed = sum(1 for ln in text.splitlines() if ln[:1] in "+-")
            lines += [
                f"### {i}. `{f}` ({len(orgs)} orgs), {k} change{'s' * (k > 1)}"
                + (f", risky: {', '.join(r)}" if r else ""),
                "",
                f"Orgs: {', '.join(orgs)}. Example file: [{example}]({urllib.parse.quote(example)})",
                "",
            ]
            fence = _fence(text)
            block = [f"{fence}diff", text, fence, ""]
            if changed > 40:
                block = [f"<details><summary>diff ({changed} changed lines, also in {i}.diff)</summary>", "", *block]
                block += ["</details>", ""]
            lines += block
            _write_atomic(out / f"{i}.diff", text + NL)
        for p in plans:  # each org's customized file as the PR leaves it, to edit
            for f in p.not_applied:
                text = getattr(p, "_kept_texts", {}).get(f)
                if text is not None:
                    dest = _safe_child(files, p.org, f)
                    _write_atomic(dest, text)
    notes = collections.defaultdict(list)
    for p in plans:
        for x in p.notes:
            if x.startswith(("PR follow-up", "could not")):
                notes[x].append(p.org)
    if notes:
        lines += ["## Follow-ups that failed", "", *(f"- {x} ({', '.join(sorted(o))})" for x, o in notes.items()), ""]
    errors = [p for p in plans if p.status == "error"]
    if errors:
        lines += ["## Errors", "", *(f"- {p.org}: {p.detail}" for p in errors), ""]
    report = out / "report.md"
    _write_atomic(report, NL.join(lines))

    pr_of = {p.org: p.pr for p in plans}
    kinds = {"F": "fix before merging", "C": "check", "N": "upstream change not applied"}
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["org", "id", "kind", "file", "item", "pr"])
    for i, kind, f, text, orgs in found:
        item = (
            text
            if kind != "N"
            else f"apply {i}.diff" + (f" (risky: {', '.join(risky(text))})" if risky(text) else "")
        )
        for o in orgs:
            w.writerow([_cell(x) for x in (o, i, kinds[kind], f, item, pr_of.get(o, ""))])
    _write_atomic(out / "actions.csv", buf.getvalue())

    data = [{k: v for k, v in dataclasses.asdict(p).items() if k not in ("writes", "diffs")} for p in plans]
    for d in data:
        d["todo"] = sorted(todo.get(d["org"], []), key=_id_order)
    meta = {"upstream": up.sha if up else None, "version": __version__, "applied": args.apply}
    items = [{"id": i, "kind": kinds[k], "file": f, "item": t, "orgs": o} for i, k, f, t, o in found]
    _write_atomic(out / "report.json", json.dumps({**meta, "items": items, "repos": data}, indent=2))
    for p in plans:
        if p.diffs:
            name = f"{p.org}.revert.patch" if args.revert else f"{p.org}.patch"
            _write_atomic(_safe_child(out, name), "".join(p.diffs.values()))
    return report


def _natural(name: str) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def _id_order(i: str) -> tuple:
    return ("FCN".index(i[0]), int(i[1:]))


# --------------------------------------------------------------------------- main
def _split(values) -> list[str]:
    return [x for v in values or [] for x in re.split(r"[,\s]+", v) if x]


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--orgs", nargs="+", default=[], help="orgs, space or comma separated (default: every org you can see)"
    )
    ap.add_argument("--orgs-file", help="file with one org per line (# comments allowed); adds to --orgs")
    ap.add_argument("--exclude-orgs", nargs="+", default=[], help="orgs to skip")
    ap.add_argument("--apply", action="store_true", help="make the changes (default: dry run)")
    ap.add_argument("--dry-run", action="store_true", help=argparse.SUPPRESS)  # the default; 3.x flag
    ap.add_argument(
        "--ref", "--upstream-ref", default="main", help="upstream branch, tag, commit or latest-release (default: main)"
    )
    ap.add_argument(
        "--keep", nargs="+", default=[], metavar="GLOB", help="extra files never to change (repo_list.yml always is)"
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="update again even if this upstream commit's PR was merged or closed; refresh an open one",
    )
    ap.add_argument(
        "--revert",
        action="store_true",
        help="undo the last update: close its open PR, or open a PR that reverts the merged one",
    )
    ap.add_argument(
        "--auto-merge", action="store_true", help="turn on GitHub auto-merge for PRs with nothing to fix or review"
    )
    ap.add_argument(
        "--allow-auto-merge",
        action="store_true",
        help="--auto-merge, and turn on the repo's Allow auto-merge where it's off (switched back off later)",
    )
    ap.add_argument(
        "--reviewers", nargs="+", default=[], metavar="USER", help="request reviews; team:<slug> for a team"
    )
    ap.add_argument("--assign-drafts", nargs="+", default=[], metavar="USER", help="assign PRs that need fixes")
    ap.add_argument("--repo-name", default="veracode", help="integration repo name (default: veracode)")
    ap.add_argument("--out", "--out-dir", default="upstream-report", help="report folder (default: upstream-report)")
    ap.add_argument(
        "--resume-from",
        metavar="PATH",
        help="prior report.json (or report folder); skips terminal orgs and preserves prior entries",
    )
    ap.add_argument("--upstream", default=UPSTREAM, help=argparse.SUPPRESS)
    ap.add_argument(
        "--api", "--api-base", default="https://api.github.com", help="API URL (GHE.com: https://api.SUBDOMAIN.ghe.com)"
    )
    ap.add_argument("--workers", type=int, default=4, help="repos in parallel, 1 to 16 (default: 4)")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)
    args.auto_merge = args.auto_merge or args.allow_auto_merge
    args.orgs, args.exclude_orgs = _split(args.orgs), _split(args.exclude_orgs)
    args.reviewers, args.assign_drafts = _split(args.reviewers), _split(args.assign_drafts)
    if args.dry_run and args.apply:
        ap.error("--dry-run can't be combined with --apply")
    if not args.api.startswith("https://"):
        ap.error("--api must be https")
    if not _valid_repo(args.repo_name):
        ap.error(f"invalid --repo-name: {args.repo_name!r}")
    if args.ref.startswith("-") or any(c.isspace() for c in args.ref):
        ap.error(f"invalid --ref: {args.ref!r}")
    if args.upstream.startswith("-"):
        ap.error(f"invalid --upstream: {args.upstream!r}")
    if args.revert and args.auto_merge:
        ap.error("--revert can't be combined with --auto-merge")
    return args


def _plan_from_dict(raw: dict) -> Plan:
    fields = {f.name for f in dataclasses.fields(Plan) if f.name not in ("writes", "diffs")}
    kwargs = {k: v for k, v in raw.items() if k in fields}
    return Plan(**kwargs)


def _load_resume(path_str: str, args, up: Upstream | None) -> tuple[dict[str, Plan], set[str]]:
    src = Path(path_str)
    if src.is_dir():
        src = src / "report.json"
    try:
        doc = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RuntimeError(f"can't read --resume-from {src}: {e}") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("repos"), list):
        raise TypeError(f"invalid --resume-from report format: {src}")
    if args.apply and doc.get("applied") is False:
        raise RuntimeError(f"can't resume an --apply run from dry-run report {src}")
    if up is not None and doc.get("upstream") and doc["upstream"] != up.sha and not args.force:
        raise RuntimeError(
            f"prior report {src} is for upstream {doc['upstream'][:7]}, not {up.sha[:7]} (use --ref or --force)"
        )
    prior: dict[str, Plan] = {}
    terminal: set[str] = set()
    for entry in doc["repos"]:
        if not isinstance(entry, dict) or not entry.get("org"):
            continue
        p = _plan_from_dict(entry)
        key = p.org.lower()
        prior[key] = p
        if p.status in TERMINAL_STATUSES:
            terminal.add(key)
    return prior, terminal


def main(argv=None) -> int:
    args = parse_args(argv)
    auth = Auth(args.api, read_only=not args.apply)
    if args.apply and (missing := auth.missing_scopes()):
        print(f"The token is missing scope(s): {', '.join(missing)}", file=sys.stderr)
        return 2
    orgs = list(args.orgs)
    if args.orgs_file:
        try:
            lines = Path(args.orgs_file).read_text(encoding="utf-8").splitlines()
        except OSError as e:
            print(f"Can't read --orgs-file: {e}", file=sys.stderr)
            return 2
        orgs += [x.split("#", 1)[0].strip() for x in lines if x.split("#", 1)[0].strip()]
    if not orgs:
        try:
            orgs = auth.all_orgs()
        except GitHubError as e:
            print(f"Can't list orgs: {e}", file=sys.stderr)
            return 2
    found: dict[str, str] = {}
    for o in orgs:
        if not _valid_org(o):
            print(f"Invalid org name: {o!r}", file=sys.stderr)
            return 2
        found.setdefault(o.lower(), o)
    skip = {o.lower() for o in args.exclude_orgs}
    orgs = [o for k, o in found.items() if k not in skip]
    if not orgs:
        print("No orgs found.", file=sys.stderr)
        return 2
    work = Path(tempfile.mkdtemp(prefix="vus-"))
    up = None
    prior_plans: dict[str, Plan] = {}
    plans_by_org: dict[str, Plan] = {}
    stop_event = threading.Event()
    stop_state: dict[str, str | bool | None] = {"sig": None, "auth": False}

    def _on_sigterm(_signum, _frame):
        stop_state["sig"] = "SIGTERM"
        stop_event.set()

    prev_sigterm = None
    try:
        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
    except (ValueError, OSError, AttributeError):
        prev_sigterm = None

    def _flush_partial(reason: str) -> None:
        merged = list(plans_by_org.values())
        if not merged:
            return
        try:
            report = write_report(merged, up, Path(args.out), args)
            print(f"\n{reason}: partial report saved to {report} ({len(merged)} orgs)", file=sys.stderr)
        except OSError as e:
            print(f"\n{reason}: could not save partial report: {e}", file=sys.stderr)

    try:
        if not args.revert:
            print(f"Reading upstream {args.ref} ...", flush=True)
            try:
                up = Upstream(args.upstream, args.ref, work)
            except (RuntimeError, subprocess.SubprocessError) as e:
                print(f"Can't read upstream: {e}", file=sys.stderr)
                return 2
        terminal_orgs: set[str] = set()
        if args.resume_from:
            try:
                prior_plans, terminal_orgs = _load_resume(args.resume_from, args, up)
            except (RuntimeError, TypeError) as e:
                print(f"Resume error: {e}", file=sys.stderr)
                return 2
            plans_by_org.update(prior_plans)
            run_orgs = [o for o in orgs if o.lower() not in terminal_orgs]
            skipped_resume = len(orgs) - len(run_orgs)
            if skipped_resume:
                print(f"Resuming: skipping {skipped_resume} org(s) with terminal outcomes.", flush=True)
        else:
            run_orgs = list(orgs)
        what = "revert" if args.revert else f"upstream {up.ref} at {up.sha[:7]}"
        print(f"{what}: {len(run_orgs)} org(s) to run, {'making changes' if args.apply else 'dry run'}.", flush=True)
        inputs = ActionInputs(auth.gh)

        def one(org):
            if stop_event.is_set():
                return None
            plan = Plan(org, f"{org}/{args.repo_name}")
            try:
                if args.revert:
                    return revert_repo(auth, org, args)
                plan = plan_repo(auth, up, org, args, inputs)
                if args.apply and plan.status in ("ready", "review", "fix-first"):
                    open_pr(auth, up, plan, args)
                if args.auto_merge and plan.status in ("ready", "review", "fix-first", "pr-open"):
                    plan.auto_merge = auto_merge(auth.gh, plan, args)
                if args.auto_merge and plan.status not in ("skipped", "error"):
                    plan.auto_merge_setting = restore_auto_merge_setting(auth.gh, plan, not args.apply)
                    if plan.auto_merge_setting:
                        plan.notes.append(plan.auto_merge_setting)
                if not args.apply and getattr(plan, "_older", None) and plan.status in STATUS_DETAIL:
                    plan.notes.append(
                        "would close older update PR " + ", ".join(f"#{p['number']}" for p in plan._older)
                    )
                return plan
            except Exception as e:  # noqa: BLE001  one repo failing never stops the others
                if isinstance(e, GitHubError) and e.status == 401:
                    plan._auth_error = True
                plan.status, plan.detail = "error", str(e)[:300]
                return plan

        with cf.ThreadPoolExecutor(max(1, min(args.workers, 16))) as ex:
            pending = {ex.submit(one, o): o for o in run_orgs}
            try:
                while pending:
                    if stop_event.is_set():
                        for fut in pending:
                            fut.cancel()
                        break
                    done, _ = cf.wait(pending, timeout=0.25, return_when=cf.FIRST_COMPLETED)
                    for fut in done:
                        pending.pop(fut, None)
                        plan = fut.result()
                        if plan is None:
                            continue
                        plans_by_org[plan.org.lower()] = plan
                        am = f" | auto-merge: {plan.auto_merge['status']}" if plan.auto_merge else ""
                        print(f"  {plan.org:<30} {plan.detail or plan.status}{am} {plan.pr}", flush=True)
                        if getattr(plan, "_auth_error", False):
                            stop_state["auth"] = True
                            stop_event.set()
                            for rem in pending:
                                rem.cancel()
                            break
            except KeyboardInterrupt:
                stop_state["sig"] = "SIGINT"
                stop_event.set()
                for fut in pending:
                    fut.cancel()
                _flush_partial("Interrupted")
                return 130

        if stop_state["sig"] == "SIGTERM":
            _flush_partial("Terminated")
            return 143
        if stop_state["auth"]:
            _flush_partial("Authentication failed (HTTP 401)")
            return 2

        plans = list(plans_by_org.values())
        report = write_report(plans, up, Path(args.out), args)
        print(f"\nReport: {report}  ({auth.gh.calls} API calls)")
        return 1 if any(p.status == "error" for p in plans) else 0
    except KeyboardInterrupt:
        _flush_partial("Interrupted")
        return 130
    finally:
        if prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (ValueError, OSError, AttributeError):
                pass

        def unlock(func, path, _):  # git object files are read-only on Windows
            os.chmod(path, 0o700)
            func(path)

        shutil.rmtree(work, onerror=unlock)


if __name__ == "__main__":
    sys.exit(main())
