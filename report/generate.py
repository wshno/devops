#!/usr/bin/env python3
"""Repository report (hourly in the daytime): release drift, open PRs, framework versions and quality per repo.

Usage: generate.py <repos.yaml> <out-dir>

Writes <out-dir>/index.html and <out-dir>/data.json. Per repo, from the GitHub API:

  release     latest GitHub release (tag, date)
  unreleased  commits and changed files/lines from that tag to the default branch, files under
              .github/ and YAML files in the root (tool configs) left out: they need no release
  prs         open pull requests: Dependabot, Renovate and the rest
  frameworks  Node (package.json engines, .nvmrc/.node-version, Dockerfile `FROM node:N`, workflow
              node_version / node-version), Python (pyproject.toml requires-python, .python-version,
              Dockerfile `FROM python:X.Y`, workflow python_version / python-version; red once
              endoflife.date marks it EOL), .NET TargetFramework(s) from *.csproj /
              Directory.Build.props, and the npm packages in `minimums` from every package.json,
              each against its minimum in repos.yaml: below is red, at or above green. A
              `recommended` version (repos.yaml) adds yellow between the two. .NET is also red once
              endoflife.date marks it EOL. npm's latest shows in the tooltip.
  workflows   runs of every workflow on the latest release tag (container.yml publishing images and
              manifests, npm/NuGet deploys), the newest `release_workflow` run when it is newer than
              that release (a failed "Create release" leaves no tag), and the newest finished run on
              the default branch of each workflow in `branch_workflows` (repos.yaml)
  quality     summary.json (hwinther/reusable-workflows docs/quality-artifact.md) from the newest
              `quality-summary` workflow artifact on the default branch
  branches    branches without an open PR (GraphQL), in both tables: "delete" when the last PR was
              merged or nothing is ahead of the default branch (squash merges leave the branch
              "ahead", so the PR state decides), "after merge" when it got commits after its PR
              merged, "no PR" when it has commits of its own and never had a PR, "closed PR" when
              its PR was closed unmerged. `ignore_branches` (fnmatch
              patterns, top level and per repo) leaves long-lived branches out.

Auth: GITHUB_TOKEN_<OWNER> (owner upper-cased, `-` as `_`) per owner, else GITHUB_TOKEN. A GitHub
App installation token per owner needs contents, pull requests, actions and metadata: read.
"""

import fnmatch
import html
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from base64 import b64decode
from datetime import datetime, timezone
from pathlib import Path

import yaml

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
NOW = datetime.now(timezone.utc)
PROJECT_FILE = re.compile(
    r"(^|/)([^/]+\.csproj|Directory\.Build\.props|package\.json|\.nvmrc|\.node-version|Dockerfile[^/]*"
    r"|pyproject\.toml|\.python-version)$"
    r"|^\.github/workflows/[^/]+\.ya?ml$"
)
DOCKER_NODE = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(?:\S+/)?node:(\d+)", re.MULTILINE | re.IGNORECASE)
WORKFLOW_NODE = re.compile(r"node[_-]version:\s*[\"']?(\d+)")
DOCKER_PYTHON = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(?:\S+/)?python:(\d+\.\d+)", re.MULTILINE | re.IGNORECASE)
WORKFLOW_PYTHON = re.compile(r"python[_-]version:\s*[\"']?(\d+\.\d+)")
REQUIRES_PYTHON = re.compile(r"^\s*requires-python\s*=\s*[\"']([^\"']+)", re.MULTILINE)
TARGET_FRAMEWORK = re.compile(r"<TargetFrameworks?>([^<]+)</TargetFrameworks?>")
NET_TFM = re.compile(r"^net(\d+)\.(\d+)")
# Changes that need no release: everything under .github/ and YAML files in the repository root
# (tool configs such as .poutine.yml, codecov.yml), not YAML further down.
NO_RELEASE_PATH = re.compile(r"^\.github/|^[^/]+\.ya?ml$")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def token_for(owner):
    return os.environ.get("GITHUB_TOKEN_" + owner.upper().replace("-", "_")) or os.environ.get("GITHUB_TOKEN", "")


# GitHub answers with the odd 5xx ("Internal Server Error", "Egress is over the account limit"); one of
# those used to fail the whole report. Retry them with a short backoff, honouring Retry-After.
RETRY_DELAYS = [2, 5, 10]


def urlopen_read(request, timeout):
    for delay in [*RETRY_DELAYS, None]:
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code < 500 or delay is None:
                raise
            retry_after = error.headers.get("Retry-After", "")
            wait = min(int(retry_after), 60) if retry_after.isdigit() else delay
            print(f"  HTTP {error.code} from {request.full_url}, retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)


def get(url, owner=None, raw=False):
    headers = {"Accept": "application/json", "User-Agent": "wshno-devops-report"}
    if url.startswith(API):
        headers.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
    if owner:
        headers["Authorization"] = f"Bearer {token_for(owner)}"
    body = urlopen_read(urllib.request.Request(url, headers=headers), timeout=30)
    return body if raw else json.loads(body)


def gh(path, owner):
    return get(f"{API}{path}", owner)


def try_gh(path, owner):
    try:
        return gh(path, owner)
    except urllib.error.HTTPError as error:
        if error.code in (404, 409):  # no release / empty repo
            return None
        raise


def days_since(timestamp):
    return (NOW - datetime.fromisoformat(timestamp.replace("Z", "+00:00"))).days


def release_and_drift(repo, owner, branch):
    release = try_gh(f"/repos/{repo}/releases/latest", owner)
    if not release:
        return None, None
    info = {"tag": release["tag_name"], "url": release["html_url"], "publishedAt": release["published_at"], "ageDays": days_since(release["published_at"])}
    try:
        compare = try_gh(f"/repos/{repo}/compare/{release['tag_name']}...{branch}?per_page=100", owner)
    except urllib.error.HTTPError as error:
        if error.code < 500:
            raise
        print(f"  compare failed with HTTP {error.code} after retries; drift unknown", file=sys.stderr)
        compare = None
    if not compare:
        return info, None
    files = [f for f in compare.get("files", []) if not NO_RELEASE_PATH.search(f["filename"])]
    drift = {
        "commits": compare["ahead_by"],
        "files": len(files),
        "additions": sum(f["additions"] for f in files),
        "deletions": sum(f["deletions"] for f in files),
        "url": compare["html_url"],
        "truncated": len(compare.get("files", [])) >= 300,
    }
    return info, drift


# A finished run with one of these conclusions says nothing about the workflow's health (superseded by
# a newer push, or every job skipped), so the default-branch column looks past it.
RUN_NOT_DECISIVE = {"cancelled", "skipped", "neutral", "stale"}


def run_info(run):
    if run["status"] != "completed":
        state = "running"
    else:
        state = "ok" if run["conclusion"] == "success" else "failed"
    return {"name": run["name"], "path": run["path"], "state": state, "conclusion": run["conclusion"],
            "url": run["html_url"], "createdAt": run["created_at"], "attempt": run.get("run_attempt", 1)}


def workflow_runs(repo, owner, branch, release, release_file, watch):
    """Release and default-branch workflow state.

    tagRuns: the newest run per workflow on the latest release tag. A re-run keeps its run (the
    conclusion is the newest attempt's), so re-running a failed publish turns it green; a cancelled
    run on a tag counts as failed, since nothing was published.
    createRelease: the newest run of release_file, only when it started after the latest release.
    branch: per workflow file in watch that the repo has, its newest finished, decisive run on the
    default branch that a pull request did not trigger.
    """
    listed = try_gh(f"/repos/{repo}/actions/workflows?per_page=100", owner) or {}
    files = {w["path"].rsplit("/", 1)[-1]: w for w in listed.get("workflows", []) if w["state"] == "active"}
    result = {"tagRuns": [], "createRelease": None, "branch": []}
    if release:
        tag = urllib.parse.quote(release["tag"], safe="")
        runs = (try_gh(f"/repos/{repo}/actions/runs?branch={tag}&event=push&per_page=50", owner) or {}).get("workflow_runs", [])
        newest = {}
        for run in runs:  # newest first
            newest.setdefault(run["path"], run)
        result["tagRuns"] = [run_info(run) for run in newest.values() if run["conclusion"] != "skipped"]
    if release_file in files:
        runs = (try_gh(f"/repos/{repo}/actions/workflows/{files[release_file]['id']}/runs?per_page=1", owner) or {}).get("workflow_runs", [])
        if runs and (not release or runs[0]["created_at"] > release["publishedAt"]):
            result["createRelease"] = run_info(runs[0])
    ref = urllib.parse.quote(branch, safe="")
    for name in watch:
        if name not in files:
            continue
        runs = (try_gh(f"/repos/{repo}/actions/workflows/{files[name]['id']}/runs?branch={ref}&per_page=20"
                       "&exclude_pull_requests=true", owner) or {}).get("workflow_runs", [])
        for run in runs:
            if run["event"] == "pull_request" or run["status"] != "completed" or run["conclusion"] in RUN_NOT_DECISIVE:
                continue
            result["branch"].append(run_info(run))
            break
    return result


def open_prs(repo, owner):
    prs, page = [], 1
    while True:
        batch = gh(f"/repos/{repo}/pulls?state=open&per_page=100&page={page}", owner)
        prs += batch
        if len(batch) < 100:
            break
        page += 1
    counts = {"total": len(prs), "dependabot": 0, "renovate": 0, "other": 0}
    for pr in prs:
        login = pr["user"]["login"]
        key = "dependabot" if login.startswith("dependabot") else "renovate" if login.startswith("renovate") else "other"
        counts[key] += 1
    return counts


def open_issues(repo, owner, meta, open_pr_count):
    """Open issues (not PRs), without Renovate's Dependency Dashboard, and how many a bot opened.

    Bot-opened issues are scheduled workflows reporting a failure (nightly-preview-e2e and the like).
    Listing issues needs Issues: read on the automation app; without it the repo's open_issues_count
    (issues plus PRs) minus the open PRs gives the count alone, dashboard included.
    """
    try:
        items, page = [], 1
        while True:
            batch = gh(f"/repos/{repo}/issues?state=open&per_page=100&page={page}", owner)
            items += batch
            if len(batch) < 100:
                break
            page += 1
    except urllib.error.HTTPError as error:
        if error.code not in (403, 404):
            raise
        return {"total": max(meta.get("open_issues_count", 0) - open_pr_count, 0), "bots": None}
    issues = [i for i in items if "pull_request" not in i]
    issues = [i for i in issues if not (i["user"]["login"].startswith("renovate") and i["title"] == "Dependency Dashboard")]
    return {"total": len(issues), "bots": sum(1 for i in issues if i["user"].get("type") == "Bot")}


BRANCHES_QUERY = """
query($owner: String!, $name: String!, $default: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    refs(refPrefix: "refs/heads/", first: 50, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        name
        target { ... on Commit { committedDate } }
        open: associatedPullRequests(states: OPEN) { totalCount }
        last: associatedPullRequests(first: 1, orderBy: {field: CREATED_AT, direction: DESC}) {
          nodes { number state url mergedAt }
        }
        compare(headRef: $default) { aheadBy behindBy }
      }
    }
  }
}
"""

# Always left out: merge-queue temporaries.
IGNORED_BRANCHES = ["gh-readonly-queue/*"]


def graphql(query, variables, owner):
    request = urllib.request.Request(
        f"{API}/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Authorization": f"Bearer {token_for(owner)}", "Content-Type": "application/json",
                 "User-Agent": "wshno-devops-report"},
    )
    body = json.loads(urlopen_read(request, timeout=60))
    if body.get("errors"):
        raise RuntimeError("; ".join(e.get("message", "") for e in body["errors"]))
    return body["data"]


def stale_branches(repo, owner, default, ignore):
    """Branches without an open PR, newest first. None when the query fails (the report still renders)."""
    name_owner, name = repo.split("/")
    patterns = IGNORED_BRANCHES + list(ignore)
    items, after = [], None
    try:
        while True:
            refs = graphql(BRANCHES_QUERY, {"owner": name_owner, "name": name, "default": default, "after": after},
                           owner)["repository"]["refs"]
            for ref in refs["nodes"]:
                branch = ref["name"]
                if branch == default or ref["open"]["totalCount"] or any(fnmatch.fnmatch(branch, p) for p in patterns):
                    continue
                last = (ref["last"]["nodes"] or [None])[0]
                # Base = this branch, head = default: behindBy is what the branch has that the default lacks.
                ahead, behind = ref["compare"]["behindBy"], ref["compare"]["aheadBy"]
                date = (ref["target"] or {}).get("committedDate")
                merged = last and last["state"] == "MERGED"
                # Pushed to after its PR merged (the push recreates a deleted branch): those commits
                # may be work that never reached the default branch.
                after_merge = merged and ahead and date and last.get("mergedAt") and date > last["mergedAt"]
                status = ("aftermerge" if after_merge else "delete" if ahead == 0 or merged
                          else "closed" if last else "nopr")
                items.append({"name": branch, "status": status, "ahead": ahead, "behind": behind, "lastCommit": date,
                              "ageDays": days_since(date) if date else None, "pr": last})
            if not refs["pageInfo"]["hasNextPage"]:
                break
            after = refs["pageInfo"]["endCursor"]
    except (urllib.error.URLError, RuntimeError, KeyError, TypeError) as error:
        print(f"  branches: {error}", file=sys.stderr)
        return None
    items.sort(key=lambda b: b["lastCommit"] or "", reverse=True)
    counts = {s: sum(1 for b in items if b["status"] == s) for s in ("delete", "nopr", "closed", "aftermerge")}
    return {"total": len(items), **counts, "items": items}


def dotnet_cycles():
    cycles = get("https://endoflife.date/api/dotnet.json")
    ga = [c for c in cycles if c.get("releaseDate", "9999") <= NOW.strftime("%Y-%m-%d")]
    latest = max(int(c["cycle"].split(".")[0]) for c in ga)
    return {c["cycle"].split(".")[0]: c for c in cycles}, latest


def python_cycles():
    return {c["cycle"]: c for c in get("https://endoflife.date/api/python.json")}


def past_eol(cycle):
    return bool(cycle and cycle.get("eol") not in (None, False, True) and cycle["eol"] < NOW.strftime("%Y-%m-%d"))


def npm_latest(package, cache):
    if package not in cache:
        try:
            cache[package] = get(f"https://registry.npmjs.org/{package.replace('/', '%2F')}/latest")["version"]
        except (urllib.error.URLError, KeyError, ValueError):
            cache[package] = None
    return cache[package]


def version_tuple(spec):
    match = re.search(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", str(spec or ""))
    return tuple(int(x or 0) for x in match.groups()) if match else None


def meets(version, minimum):
    """version >= minimum, comparing as many parts as the minimum gives ("19", "0.88")."""
    parts = len(str(minimum).split("."))
    return version_tuple(version)[:parts] >= version_tuple(minimum)[:parts]


def grade(version, minimum, recommended):
    """below (red) under the minimum, warn (yellow) under the recommended version, else ok."""
    if minimum is not None and not meets(version, minimum):
        return "below"
    if recommended is not None and not meets(version, recommended):
        return "warn"
    return "ok"


def frameworks(repo, owner, branch, minimums, recommended, dotnet, pythons, npm_cache):
    tree = try_gh(f"/repos/{repo}/git/trees/{branch}?recursive=1", owner)
    paths = [t["path"] for t in (tree or {}).get("tree", []) if t["type"] == "blob" and PROJECT_FILE.search(t["path"])]
    npm_packages = [p for p in minimums if p not in ("node", "dotnet", "python")]
    tfms, npm, node, python = set(), {}, {}, {}
    for path in paths[:80]:
        content = try_gh(f"/repos/{repo}/contents/{path}?ref={branch}", owner)
        if not content or "content" not in content:
            continue
        text = b64decode(content["content"]).decode("utf-8", "replace")
        name = path.rsplit("/", 1)[-1]
        if name == "package.json":
            try:
                manifest = json.loads(text)
            except ValueError:
                continue
            engine = (manifest.get("engines") or {}).get("node")
            if version_tuple(engine):
                node[path] = version_tuple(engine)[0]
            deps = {**manifest.get("devDependencies", {}), **manifest.get("dependencies", {})}
            for package in npm_packages:
                if package in deps and version_tuple(deps[package]):
                    npm.setdefault(package, {}).setdefault(deps[package].lstrip("^~="), []).append(path)
        elif name in (".nvmrc", ".node-version"):
            if version_tuple(text.strip()):
                node[path] = version_tuple(text.strip())[0]
        elif name in ("pyproject.toml", ".python-version"):
            found = REQUIRES_PYTHON.findall(text) if name == "pyproject.toml" else [text.strip()]
            versions = [v for v in found if version_tuple(v)]
            if versions:
                python[path] = min(versions, key=version_tuple)
        elif name.startswith("Dockerfile"):
            majors = [int(m) for m in DOCKER_NODE.findall(text)]
            if majors:
                node[path] = min(majors)
            if DOCKER_PYTHON.findall(text):
                python[path] = min(DOCKER_PYTHON.findall(text), key=version_tuple)
        elif path.startswith(".github/workflows/"):
            majors = [int(m) for m in WORKFLOW_NODE.findall(text)]
            if majors:
                node[path] = min(majors)
            if WORKFLOW_PYTHON.findall(text):
                python[path] = min(WORKFLOW_PYTHON.findall(text), key=version_tuple)
        else:
            for value in TARGET_FRAMEWORK.findall(text):
                tfms.update(t.strip() for t in value.split(";") if NET_TFM.match(t.strip()))

    node_out = None
    if node:
        lowest, highest = min(node.values()), max(node.values())
        minimum = minimums.get("node")
        node_out = {
            "version": str(lowest) if lowest == highest else f"{lowest}-{highest}",
            "minimum": minimum, "recommended": recommended.get("node"),
            "status": "unknown" if minimum is None else grade(lowest, minimum, recommended.get("node")),
            "sources": dict(sorted(node.items())),
        }

    python_out = None
    if python:
        cycles_by_minor = {path: ".".join(map(str, version_tuple(v)[:2])) for path, v in python.items()}
        lowest = min(cycles_by_minor.values(), key=version_tuple)
        highest = max(cycles_by_minor.values(), key=version_tuple)
        minimum = minimums.get("python")
        status = grade(lowest, minimum, recommended.get("python"))
        cycle = pythons.get(lowest)
        python_out = {
            "version": lowest if lowest == highest else f"{lowest}-{highest}",
            "minimum": minimum, "recommended": recommended.get("python"),
            "eol": cycle.get("eol") if cycle else None,
            "status": "below" if status == "below" or past_eol(cycle) else "unknown" if minimum is None else status,
            "sources": dict(sorted(cycles_by_minor.items())),
        }

    cycles, latest_major = dotnet
    dotnet_out = []
    for tfm in sorted(tfms, key=lambda t: version_tuple(t[3:])):
        major = NET_TFM.match(tfm).group(1)
        cycle = cycles.get(major)
        eol = past_eol(cycle)
        status = grade(major, minimums.get("dotnet"), recommended.get("dotnet"))
        dotnet_out.append({
            "tfm": tfm, "minimum": minimums.get("dotnet"), "recommended": recommended.get("dotnet"),
            "eol": cycle.get("eol") if cycle else None, "latestMajor": latest_major,
            "status": "below" if eol or not cycle else status,
        })

    npm_out = []
    for package in npm_packages:
        for version, used_in in sorted(npm.get(package, {}).items()):
            npm_out.append({
                "name": package, "version": version, "minimum": minimums[package], "recommended": recommended.get(package),
                "latest": npm_latest(package, npm_cache),
                "status": grade(version, minimums[package], recommended.get(package)), "usedIn": sorted(used_in),
            })
    return {"node": node_out, "python": python_out, "dotnet": dotnet_out, "npm": npm_out}


def quality(repo, owner, branch):
    artifacts = try_gh(f"/repos/{repo}/actions/artifacts?name=quality-summary&per_page=20", owner)
    for artifact in (artifacts or {}).get("artifacts", []):
        if artifact.get("expired") or (artifact.get("workflow_run") or {}).get("head_branch") != branch:
            continue
        request = urllib.request.Request(
            artifact["archive_download_url"],
            headers={"Authorization": f"Bearer {token_for(owner)}", "User-Agent": "wshno-devops-report"},
        )
        try:
            urllib.request.build_opener(NoRedirect).open(request, timeout=30)
            return None, None
        except urllib.error.HTTPError as redirect:
            if redirect.code not in (301, 302, 303, 307):
                raise
            blob = get(redirect.headers["Location"], raw=True)
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            summary = json.loads(archive.read("summary.json"))
            names = archive.namelist()
            details = json.loads(archive.read("details.json")) if "details.json" in names else None
        summary["ageDays"] = days_since(artifact["created_at"])
        return summary, details
    return None, None


def collect(config):
    dotnet = dotnet_cycles()
    pythons = python_cycles()
    npm_cache = {}
    rows = []
    for entry in config["repos"]:
        repo = entry["repo"]
        owner = repo.split("/")[0]
        print(f"{repo} ...", file=sys.stderr)
        meta = gh(f"/repos/{repo}", owner)
        branch = meta["default_branch"]
        ignore = config.get("ignore_branches", []) + entry.get("ignore_branches", [])
        prs = open_prs(repo, owner)
        issues = open_issues(repo, owner, meta, prs["total"])
        if entry.get("report") == "prs":
            rows.append({
                "repo": repo, "url": meta["html_url"], "kind": entry.get("kind", "other"), "private": meta["private"],
                "report": "prs", "defaultBranch": branch, "prs": prs, "issues": issues,
                "branches": stale_branches(repo, owner, branch, ignore),
            })
            continue
        release, drift = release_and_drift(repo, owner, branch)
        rows.append({
            "repo": repo,
            "url": meta["html_url"],
            "kind": entry.get("kind", "app"),
            "private": meta["private"],
            "report": "full",
            "defaultBranch": branch,
            "release": release,
            "unreleased": drift,
            "prs": prs,
            "issues": issues,
            "branches": stale_branches(repo, owner, branch, ignore),
            "frameworks": frameworks(repo, owner, branch, {**config["minimums"], **entry.get("minimums", {})},
                                    {**config.get("recommended", {}), **entry.get("recommended", {})}, dotnet, pythons, npm_cache),
        })
        rows[-1]["workflows"] = workflow_runs(repo, owner, branch, release, config.get("release_workflow", "tag-and-release.yml"),
                                              entry.get("branch_workflows", config.get("branch_workflows", [])))
        rows[-1]["quality"], rows[-1]["qualityDetails"] = quality(repo, owner, branch)
    return {"generatedAt": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"), "dotnetLatestMajor": dotnet[1], "minimums": config["minimums"],
            "recommended": config.get("recommended", {}), "coverageThreshold": config.get("coverage_threshold", 70), "repos": rows}


# --- HTML -----------------------------------------------------------------------------------------

# Light by default; dark when the OS/browser asks for it (theme "auto"), or when the viewer picks
# it with the toggle (data-theme on <html>, remembered in localStorage).
DARK = """--bg:#151514; --card:#1e1e1c; --text:#ecebe6; --muted:#9c9b94; --line:#33322e;
  --ok:#6fd08c; --ok-bg:#16301f; --warn:#f0c46a; --warn-bg:#3a2d10; --bad:#ff8a7a; --bad-bg:#3d1a16; --link:#8ab4ff;
  color-scheme:dark;"""

STYLE = """
:root { --bg:#f7f7f5; --card:#fff; --text:#1d1d1b; --muted:#6b6b66; --line:#e3e2dc;
  --ok:#1f7a3a; --ok-bg:#e3f3e8; --warn:#8a5a00; --warn-bg:#fbefd5; --bad:#b42318; --bad-bg:#fde7e4; --link:#1d5fbf;
  color-scheme:light; }
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) { """ + DARK + """ } }
:root[data-theme="dark"] { """ + DARK + """ }
header { display:flex; justify-content:space-between; align-items:flex-start; gap:16px; flex-wrap:wrap }
.theme, .seg { display:inline-flex; border:1px solid var(--line); border-radius:8px; overflow:hidden; background:var(--card) }
.theme button, .seg button { font:inherit; font-size:12px; color:var(--muted); background:none; border:0; padding:5px 10px; cursor:pointer }
.theme button + button, .seg button + button { border-left:1px solid var(--line) }
.theme button[aria-pressed="true"], .seg button[aria-pressed="true"] { color:var(--text); background:var(--line) }
* { box-sizing:border-box }
body { margin:0; background:var(--bg); color:var(--text); font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif }
/* Wide enough for the repository table (Vulnerabilities is the last column) on a wide screen; the
   table still scrolls inside .wrap below its min-width. */
main { max-width:2400px; margin:0 auto; padding:24px 16px }
h1 { font-size:20px; margin:0 0 4px } h2 { font-size:16px; margin:28px 0 10px }
.wrap.fit { display:inline-block; max-width:100% } table.narrow { min-width:0; width:auto } .prs { white-space:nowrap } table.narrow td.num { text-align:right; min-width:90px } .sub { color:var(--muted); margin:0 0 20px }
.wrap { overflow-x:auto; background:var(--card); border:1px solid var(--line); border-radius:10px }
/* The repository table scrolls inside the window both ways, so its horizontal scrollbar is always on
   screen in a narrow window; the header row and the repository column stay put while scrolling. */
.wrap.scroll { overflow:auto; max-height:calc(100vh - 120px) }
.wrap.scroll thead th { position:sticky; top:0; z-index:2; background:var(--card) }
.wrap.scroll td:first-child, .wrap.scroll th:first-child { position:sticky; left:0; z-index:1; background:var(--card) }
.wrap.scroll th:first-child { z-index:3 }
details.legend { margin-top:28px } details.legend > summary { font-size:16px; font-weight:700; cursor:pointer; margin-bottom:10px }
table { border-collapse:collapse; width:100%; min-width:1100px }
th, td { text-align:left; vertical-align:top; padding:10px 12px; border-bottom:1px solid var(--line) }
th { font-size:12px; font-weight:600; color:var(--muted); text-transform:uppercase; letter-spacing:.03em; white-space:nowrap }
tr:last-child td { border-bottom:0 }
a { color:var(--link); text-decoration:none } a:hover { text-decoration:underline }
a.drill { color:inherit; display:inline-block } a.drill:hover { text-decoration:none; outline:1px dashed var(--line); outline-offset:3px }
.muted { color:var(--muted) } .num { font-variant-numeric:tabular-nums }
.chip { display:inline-block; padding:1px 7px; margin:0 4px 4px 0; border-radius:999px; font-size:12px; white-space:nowrap }
.chip.ok { color:var(--ok); background:var(--ok-bg) } .chip.below { color:var(--bad); background:var(--bad-bg) }
.chip.warn { color:var(--warn); background:var(--warn-bg) } a.chip:hover { text-decoration:none; outline:1px solid currentColor }
.chip.unknown { color:var(--muted); background:var(--line) } .chip sup { font-size:10px; margin-left:2px }
.ok { color:var(--ok) } .warn { color:var(--warn) } .bad { color:var(--bad); font-weight:600 }
.kind { font-size:11px; color:var(--muted); margin-left:6px }
"""


# In <head>, so the chosen theme applies before the first paint. localStorage can be unavailable
# (private windows, blocked storage): then the page simply follows the OS.
THEME_SCRIPT = """<script>
(function () {
  var key = "devops-report-theme";
  function stored() { try { return localStorage.getItem(key) || "auto"; } catch (e) { return "auto"; } }
  function apply(theme) {
    if (theme === "auto") document.documentElement.removeAttribute("data-theme");
    else document.documentElement.setAttribute("data-theme", theme);
    document.querySelectorAll(".theme button").forEach(function (b) {
      b.setAttribute("aria-pressed", String(b.dataset.theme === theme));
    });
  }
  apply(stored());
  function openLegend() {
    var legend = document.getElementById("legend");
    if (legend && location.hash === "#legend") { legend.open = true; legend.scrollIntoView(); }
  }
  window.addEventListener("hashchange", openLegend);
  document.addEventListener("DOMContentLoaded", function () {
    openLegend();
    apply(stored());
    document.querySelectorAll(".theme button").forEach(function (b) {
      b.addEventListener("click", function () {
        try { localStorage.setItem(key, b.dataset.theme); } catch (e) {}
        apply(b.dataset.theme);
      });
    });
  });
})();
</script>"""

THEME_TOGGLE = """<div class="theme" role="group" aria-label="Theme">
<button type="button" data-theme="auto" aria-pressed="true">Auto</button>
<button type="button" data-theme="light" aria-pressed="false">Light</button>
<button type="button" data-theme="dark" aria-pressed="false">Dark</button>
</div>"""


def esc(value):
    return html.escape(str(value))


# Thresholds for yellow (warn) and red (bad). The cells and the legend under the table both read
# these, so the legend can't drift from what is highlighted. Coverage uses coverage_threshold from
# repos.yaml, yellow down to COVERAGE_WARN_MARGIN points below it.
AGE_WARN_DAYS = 30  # release age and branch last commit: yellow after this
AGE_BAD_DAYS = 90  # ... and red after this
DRIFT_BAD_COMMITS = 20  # unreleased commits on main
NOPR_BAD_DAYS = 30  # oldest branch with no PR
QUALITY_STALE_DAYS = 7  # quality data from an older run
COVERAGE_WARN_MARGIN = 15
WARNINGS_BAD = 20


def age_class(age, fresh="ok"):
    return fresh if age <= AGE_WARN_DAYS else "warn" if age <= AGE_BAD_DAYS else "bad"


def cell_release(r):
    rel = r["release"]
    if not rel:
        return '<span class="muted">no release</span>'
    age = rel["ageDays"]
    cls = age_class(age)
    return f'<a href="{esc(rel["url"])}">{esc(rel["tag"])}</a><br><span class="{cls}">{age} d ago</span>'


RUN_CHIP = {"ok": "ok", "running": "warn", "failed": "below"}


def run_chip(run, label=None):
    title = f"{run['name']}: {run['conclusion'] or 'in progress'} · {run['createdAt']}"
    if run["attempt"] > 1:
        title += f" · attempt {run['attempt']}"
    return f'<a class="chip {RUN_CHIP[run["state"]]}" href="{esc(run["url"])}" title="{esc(title)}">{esc(label or run["name"])}</a>'


def cell_release_runs(r):
    """Runs on the latest release tag, and a failed or running "Create release" newer than it."""
    w = r.get("workflows") or {}
    chips = []
    created = w.get("createRelease")
    if created and created["state"] != "ok":
        chips.append(run_chip(created, f"{created['name']} {'running' if created['state'] == 'running' else 'failed'}"))
    chips += [run_chip(run) for run in w.get("tagRuns", [])]
    if chips:
        return "".join(chips)
    # Some release tags trigger nothing (reusable-workflows' tags are pushed from a freeze commit and
    # build nothing; wsh-pve's releases come from its build workflows), so no runs is not a warning.
    return '<span class="muted">no runs on the tag</span>' if r["release"] else '<span class="muted">-</span>'


def cell_branch_runs(r):
    runs = (r.get("workflows") or {}).get("branch", [])
    return "".join(run_chip(run) for run in runs) or '<span class="muted">-</span>'


def cell_drift(r):
    d = r["unreleased"]
    if not d:
        return '<span class="muted">–</span>'
    if d["files"] == 0:
        return f'<span class="ok">nothing to release</span><br><span class="muted">{d["commits"]} commits (.github and root YAML only)</span>' if d["commits"] else '<span class="ok">up to date</span>'
    cls = "warn" if d["commits"] < DRIFT_BAD_COMMITS else "bad"
    more = "+" if d["truncated"] else ""
    return (f'<a href="{esc(d["url"])}" class="{cls}">{d["commits"]} commits</a><br>'
            f'<span class="num muted">{d["files"]}{more} files, +{d["additions"]} −{d["deletions"]}</span>')


PR_QUERIES = {
    "other": "is:pr is:open -author:app/dependabot -author:app/renovate",
    "dependabot": "is:pr is:open author:app/dependabot",
    "renovate": "is:pr is:open author:app/renovate",
}


def pr_link(r, kind, label=""):
    """The count of one PR kind, linked to the repo's pull request list filtered the same way."""
    count = r["prs"][kind]
    if not count:
        return ""
    url = f'{r["url"]}/pulls?q={urllib.parse.quote_plus(PR_QUERIES[kind])}'
    return f'<a class="num" href="{esc(url)}">{count}</a>{label}'


def cell_prs(r):
    p = r["prs"]
    if not p["total"]:
        return '<span class="muted">none</span>'
    parts = [pr_link(r, "other", " open") or '<span class="num">0</span> open']
    for kind, label in (("dependabot", " Dependabot"), ("renovate", " Renovate")):
        if p[kind]:
            parts.append(pr_link(r, kind, label))
    return "<br>".join(parts)


ISSUE_QUERIES = {
    "all": "is:issue is:open -author:app/renovate",
    "bots": "is:issue is:open author:app/github-actions",
}


def cell_issues(r):
    """Open issues; the ones a workflow opened (a scheduled run failing) in red."""
    i = r.get("issues") or {"total": 0, "bots": None}
    if not i["total"]:
        return '<span class="muted">none</span>'
    url = f'{r["url"]}/issues?q={urllib.parse.quote_plus(ISSUE_QUERIES["all"])}'
    parts = [f'<a class="num" href="{esc(url)}">{i["total"]}</a> open']
    if i["bots"]:
        url = f'{r["url"]}/issues?q={urllib.parse.quote_plus(ISSUE_QUERIES["bots"])}'
        parts.append(f'<a class="bad num" href="{esc(url)}">{i["bots"]}</a> <span class="bad">from workflows</span>')
    return "<br>".join(parts)


BRANCH_STATUS = {"nopr": ("no PR", "below"), "aftermerge": ("commits after merge", "below"),
                 "closed": ("closed PR", "unknown"), "delete": ("delete", "ok")}


def branches_page_name(repo):
    return f"branches-{repo.replace('/', '-')}.html"


def cell_branches(r):
    """Branches without an open PR: the ones that should get one first, then the ones to delete."""
    b = r.get("branches")
    if b is None:
        return '<span class="muted">–</span>'
    if not b["total"]:
        return '<span class="muted">none</span>'
    parts = []
    if b["nopr"]:
        oldest = max(i["ageDays"] or 0 for i in b["items"] if i["status"] == "nopr")
        cls = "warn" if oldest <= NOPR_BAD_DAYS else "bad"
        parts.append(f'<span class="{cls} num">{b["nopr"]}</span> no PR')
    if b["aftermerge"]:
        parts.append(f'<span class="warn num">{b["aftermerge"]}</span> after merge')
    if b["closed"]:
        parts.append(f'<span class="num">{b["closed"]}</span> closed PR')
    if b["delete"]:
        parts.append(f'<span class="muted num">{b["delete"]} to delete</span>')
    return f'<a class="drill" href="{esc(branches_page_name(r["repo"]))}">{"<br>".join(parts)}</a>'


def render_branches_page(r):
    b = r["branches"]
    default = r["defaultBranch"]
    rows = []
    for i in b["items"]:
        label, cls = BRANCH_STATUS[i["status"]]
        quoted = urllib.parse.quote(i["name"], safe="/")
        compare = f'{r["url"]}/compare/{urllib.parse.quote(default, safe="/")}...{quoted}'
        pr = i["pr"]
        pr_html = (f'<a href="{esc(pr["url"])}">#{pr["number"]}</a> <span class="muted">{esc(pr["state"].lower())}</span>'
                   if pr else '<span class="muted">none</span>')
        age = i["ageDays"]
        age_cls = "muted" if age is None else age_class(age, fresh="muted")
        rows.append(
            f'<tr data-tags="{i["status"]}"><td class="file"><a href="{esc(r["url"])}/tree/{esc(quoted)}">{esc(i["name"])}</a></td>'
            f'<td><span class="chip {cls}">{label}</span></td>'
            f'<td class="num"><a href="{esc(compare)}">+{i["ahead"]} / −{i["behind"]}</a></td>'
            f'<td class="num"><span class="{age_cls}">{"" if age is None else f"{age} d"}</span></td><td>{pr_html}</td></tr>'
        )
    filters = filter_buttons("branch-table", [("all", f"All ({b['total']})"), ("nopr", f"No PR ({b['nopr']})"),
                                              ("aftermerge", f"After merge ({b['aftermerge']})"),
                                              ("closed", f"Closed PR ({b['closed']})"), ("delete", f"Delete ({b['delete']})")])
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(r["repo"])} · branches</title><style>{STYLE}{PAGE_STYLE}</style>{THEME_SCRIPT}{PAGE_SCRIPT}</head>
<body><main>
<header><h1><a href="index.html">Repository report</a> / <a href="{esc(r["url"])}">{esc(r["repo"])}</a></h1>{THEME_TOGGLE}</header>
<p class="sub">Branches without an open pull request, newest commit first.
<span class="chip below">no PR</span> has commits of its own and never had a PR: open one or delete it.
<span class="chip below">commits after merge</span> pushed to after its PR merged: check that nothing was lost.
<span class="chip unknown">closed PR</span> its PR was closed unmerged.
<span class="chip ok">delete</span> its PR was merged, or nothing on it is missing from {esc(default)}.
Ahead / behind is against {esc(default)}; with squash merges a merged branch still shows commits ahead.
Last commit turns <span class="warn">yellow after {AGE_WARN_DAYS} d</span> and <span class="bad">red after {AGE_BAD_DAYS} d</span>.</p>
{filters}
<div class="wrap fit"><table id="branch-table" class="narrow"><thead><tr><th>Branch</th><th>Status</th><th>Ahead / behind</th>
<th>Last commit</th><th>Last PR</th></tr></thead><tbody>
{chr(10).join(rows)}
</tbody></table></div>
</main></body></html>
"""


def chip(status, label, title, newer=False):
    mark = '<sup title="newer major on npm">\u2191</sup>' if newer else ""
    return f'<span class="chip {status}" title="{esc(title)}">{esc(label)}{mark}</span>'


def wanted(x):
    """Tooltip start: the minimum, plus the recommended version when one is set."""
    return f"minimum {x['minimum']}" + (f" | recommended {x['recommended']}" if x.get("recommended") else "")


def cell_frameworks(r):
    f = r["frameworks"]
    chips = []
    if f["node"]:
        n = f["node"]
        sources = ", ".join(f"{path}: {major}" for path, major in n["sources"].items())
        chips.append(chip(n["status"], f"Node {n['version']}", f"{wanted(n)} | {sources}"))
    if f.get("python"):
        py = f["python"]
        sources = ", ".join(f"{path}: {v}" for path, v in py["sources"].items())
        chips.append(chip(py["status"], f"Python {py['version']}", f"{wanted(py)} | EOL {py['eol']} | {sources}"))
    for d in f["dotnet"]:
        chips.append(chip(d["status"], f".NET {d['tfm'][3:]}", f"{wanted(d)} | EOL {d['eol']} | newest {d['latestMajor']}"))
    for p in f["npm"]:
        latest = version_tuple(p["latest"])
        newer = bool(latest and latest[0] > version_tuple(p["version"])[0])
        title = f"{wanted(p)} | latest {p['latest']} | {', '.join(p['usedIn'])}"
        chips.append(chip(p["status"], f"{p['name']} {p['version']}", title, newer))
    return "".join(chips) or '<span class="muted">-</span>'


def cell_tests(q):
    if not q:
        return '<span class="muted">no quality data</span>'
    out = []
    for kind, t in q["totals"]["tests"].items():
        cls = "bad" if t["failed"] else "ok"
        out.append(f'<span class="{cls} num">{t["passed"]}/{t["total"]}</span> <span class="muted">{esc(kind)}</span>')
    age = q.get("ageDays", 0)
    out.append(f'<span class="{"muted" if age <= QUALITY_STALE_DAYS else "warn"}">{age} d old</span>')
    return "<br>".join(out)


def drill(r, anchor, html_):
    """Wrap a quality cell in a link to the repo's drill-down page when it has details."""
    if not r.get("qualityDetails") or not html_:
        return html_
    return f'<a class="drill" href="{esc(page_name(r["repo"]))}#{anchor}">{html_}</a>'


def cell_coverage(q, threshold):
    if not q:
        return ""
    out = []
    for name, c in q["components"].items():
        pct = (c.get("coverage") or {}).get("lines", {}).get("percent")
        if pct is not None:
            cls = "ok" if pct >= threshold else "warn" if pct >= threshold - COVERAGE_WARN_MARGIN else "bad"
            out.append(f'<span class="{cls} num">{pct:.0f} %</span> <span class="muted">{esc(name)}</span>')
    combined = q.get("totals", {}).get("coverage", {}).get("combined")
    pct = (combined or {}).get("lines", {}).get("percent")
    if pct is not None:
        cls = "ok" if pct >= threshold else "warn" if pct >= threshold - COVERAGE_WARN_MARGIN else "bad"
        title = " + ".join(combined["components"]) + ", a line counts when either covers it"
        out.append(f'<span class="{cls} num" title="{esc(title)}">{pct:.0f} %</span> <span class="muted">combined</span>')
    return "<br>".join(out)


def cell_warnings(q):
    if not q or not any("warnings" in c for c in q["components"].values()):
        return ""
    total = q["totals"].get("warnings", 0)
    return f'<span class="{"ok" if total == 0 else "warn" if total < WARNINGS_BAD else "bad"} num">{total}</span>'


def cell_vulns(q, details=None):
    if not q or not any("vulnerabilities" in c for c in q["components"].values()):
        return ""
    groups = cves(details) if details and details.get("vulnerabilities") is not None else None
    if groups is None:  # no details.json: package-match counts from the summary
        v = q["totals"]["vulnerabilities"]
        crit, high = v["bySeverity"]["critical"], v["bySeverity"]["high"]
        cls = "bad" if crit else "warn" if high else "ok"
        return f'<span class="{cls} num">{crit} crit, {high} high</span><br><span class="muted num">{v["total"]} total, {v["fixable"]} fixable</span>'
    crit = sum(1 for g in groups if g["severity"] == "critical")
    high = sum(1 for g in groups if g["severity"] == "high")
    severe_fixable = sum(1 for g in groups if g["severity"] in ("critical", "high") and g["fixedIn"])
    cls = "bad" if crit else "warn" if high else "ok"
    note = f"{severe_fixable} of them fixable, " if crit + high else ""
    return (f'<span class="{cls} num">{crit} crit, {high} high CVEs</span><br>'
            f'<span class="muted num">{note}{len(groups)} advisories in all</span>')


def repo_cell(r):
    return f'<td><a href="{esc(r["url"])}">{esc(r["repo"])}</a><span class="kind">{esc(r["kind"])}{" · private" if r["private"] else ""}</span></td>'


# --- Per-repo drill-down page ----------------------------------------------------------------------

PAGE_STYLE = """
.filters { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:0 0 10px }
.filters .seg button { font-size:13px }
.filters input { font:inherit; font-size:13px; padding:5px 8px; border:1px solid var(--line); border-radius:8px;
  background:var(--card); color:var(--text); min-width:220px }
.bar { display:inline-block; width:60px; height:6px; border-radius:3px; background:var(--line); vertical-align:middle;
  margin-right:6px; overflow:hidden }
.bar i { display:block; height:100%; background:var(--ok) } .bar.low i { background:var(--bad) }
td.file { font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:12px; word-break:break-all }
details summary { cursor:pointer; color:var(--link) }
details ul { margin:6px 0 0; padding-left:18px } details li { margin:2px 0 }
.chip.critical, .chip.high { color:var(--bad); background:var(--bad-bg) }
.chip.medium { color:var(--warn); background:var(--warn-bg) }
.chip.low, .chip.negligible, .chip.unknown { color:var(--muted); background:var(--line) }
.empty { color:var(--muted); padding:12px 0 }
"""

# Filter buttons share the theme toggle's look. Each group filters the rows of one table by a
# data-* attribute; the search box narrows the coverage table by file name.
PAGE_SCRIPT = """<script>
document.addEventListener("DOMContentLoaded", function () {
  document.querySelectorAll("[data-filter-group]").forEach(function (group) {
    var table = document.getElementById(group.dataset.filterGroup);
    var search = group.querySelector("input");
    function apply() {
      var active = group.querySelector("button[aria-pressed=true]").dataset.value;
      var text = search ? search.value.toLowerCase() : "";
      table.querySelectorAll("tbody tr").forEach(function (row) {
        var match = active === "all" || (" " + row.dataset.tags + " ").indexOf(" " + active + " ") >= 0;
        if (text && (row.dataset.file || "").indexOf(text) < 0) match = false;
        row.hidden = !match;
      });
    }
    group.querySelectorAll("button").forEach(function (b) {
      b.addEventListener("click", function () {
        group.querySelectorAll("button").forEach(function (o) { o.setAttribute("aria-pressed", String(o === b)); });
        apply();
      });
    });
    if (search) search.addEventListener("input", apply);
    apply();
  });
});
</script>"""


def page_name(repo):
    return f"repo-{repo.replace('/', '-')}.html"


def filter_buttons(table_id, options, search=None):
    buttons = "".join(
        f'<button type="button" data-value="{esc(value)}" aria-pressed="{str(i == 0).lower()}">{esc(label)}</button>'
        for i, (value, label) in enumerate(options)
    )
    box = f'<input type="search" placeholder="{esc(search)}" aria-label="{esc(search)}">' if search else ""
    return f'<div class="filters" data-filter-group="{table_id}"><div class="seg" role="group">{buttons}</div>{box}</div>'


def coverage_section(details, threshold):
    files = [dict(f, component=name) for name, c in (details.get("coverage") or {}).items() for f in c["files"]]
    if not files:
        return '<p class="empty">No per-file coverage in this run.</p>'
    files.sort(key=lambda f: (f["lines"]["percent"] if f["lines"]["percent"] is not None else 101, f["file"]))
    below = sum(1 for f in files if (f["lines"]["percent"] or 0) < threshold)
    full = sum(1 for f in files if f["lines"]["percent"] == 100)
    rows = []
    for f in files:
        pct = f["lines"]["percent"] or 0
        tags = ("below" if pct < threshold else "above") + (" full" if pct == 100 else "")
        branches = f["branches"]["percent"]
        rows.append(
            f'<tr data-tags="{tags}" data-file="{esc(f["file"].lower())}">'
            f'<td class="file">{esc(f["file"])}</td><td class="muted">{esc(f["component"])}</td>'
            f'<td class="num">{f["lines"]["covered"]}/{f["lines"]["total"]}</td>'
            f'<td class="num"><span class="bar{" low" if pct < threshold else ""}"><i style="width:{pct:.0f}%"></i></span>{pct:.1f} %</td>'
            f'<td class="num muted">{"" if branches is None else f"{branches:.0f} %"}</td></tr>'
        )
    return (
        filter_buttons("coverage-table", [("below", f"Under {threshold} % ({below})"), ("all", f"All ({len(files)})"),
                                          ("full", f"100 % ({full})")], search="Filter files")
        + '<div class="wrap fit"><table id="coverage-table" class="narrow"><thead><tr><th>File</th><th>Component</th>'
        + '<th>Lines</th><th>Line coverage</th><th>Branches</th></tr></thead><tbody>'
        + "\n".join(rows) + "</tbody></table></div>"
    )


def warnings_section(details):
    groups = [dict(g, component=name) for name, gs in (details.get("warnings") or {}).items() for g in gs]
    if not groups:
        return '<p class="empty">No warnings in this run.</p>'
    rows = []
    for g in sorted(groups, key=lambda g: -g["count"]):
        examples = "".join(
            f'<li><code>{esc(e["file"])}{":" + str(e["line"]) if e["line"] else ""}</code> {esc(e["message"])}</li>'
            for e in g["examples"]
        )
        more = f' <span class="muted">(first {len(g["examples"])})</span>' if g["count"] > len(g["examples"]) else ""
        rows.append(
            f'<tr><td><code>{esc(g["code"])}</code></td><td class="num">{g["count"]}</td>'
            f'<td class="muted">{esc(g["component"])} / {esc(g["source"])}</td>'
            f'<td><details><summary>examples{more}</summary><ul>{examples}</ul></details></td></tr>'
        )
    return ('<div class="wrap fit"><table class="narrow"><thead><tr><th>Code</th><th>Count</th><th>Where</th>'
            '<th>Examples</th></tr></thead><tbody>' + "\n".join(rows) + "</tbody></table></div>")


SEVERITY_ORDER = ["critical", "high", "medium", "low", "negligible", "unknown"]


def cves(details):
    """Vulnerability matches grouped per advisory: one CVE in five packages built from the same source
    (gcc-14-base, libgcc-s1, libstdc++6, ...) is one problem, not five."""
    groups = {}
    for v in details.get("vulnerabilities") or []:
        g = groups.setdefault(v["id"], {"id": v["id"], "severity": v["severity"], "url": v.get("url"),
                                        "packages": [], "fixedIn": set(), "components": set()})
        if SEVERITY_ORDER.index(v["severity"]) < SEVERITY_ORDER.index(g["severity"]):
            g["severity"] = v["severity"]
        g["packages"].append(v)
        g["fixedIn"].update(v["fixedIn"])
        g["components"].add(v["component"])
    return sorted(groups.values(), key=lambda g: (SEVERITY_ORDER.index(g["severity"]), g["id"] or ""))


def vulnerabilities_section(details):
    groups = cves(details)
    if not groups:
        return '<p class="empty">No vulnerabilities in this run.</p>'
    severe = sum(1 for g in groups if g["severity"] in ("critical", "high"))
    fixable = sum(1 for g in groups if g["fixedIn"])
    rows = []
    for g in groups:
        tags = ("severe " if g["severity"] in ("critical", "high") else "") + ("fixable" if g["fixedIn"] else "")
        ident = f'<a href="{esc(g["url"])}">{esc(g["id"])}</a>' if g.get("url") else esc(g["id"])
        packages = "<br>".join(
            f'<code>{esc(p["package"])}</code> <span class="muted">{esc(p["version"])} ({esc(p["type"] or "")})</span>'
            for p in sorted(g["packages"], key=lambda p: p["package"] or "")
        )
        fixed = esc(", ".join(sorted(g["fixedIn"]))) or '<span class="muted">no fix yet</span>'
        rows.append(
            f'<tr data-tags="{tags.strip()}"><td><span class="chip {esc(g["severity"])}">{esc(g["severity"])}</span></td>'
            f'<td>{ident}</td><td>{packages}</td><td class="num">{fixed}</td>'
            f'<td class="muted">{esc(", ".join(sorted(g["components"])))}</td></tr>'
        )
    matches = len(details.get("vulnerabilities") or [])
    return (
        f'<p class="muted">{len(groups)} advisories across {matches} package matches.</p>'
        + filter_buttons("vuln-table", [("severe", f"Critical & high ({severe})"), ("fixable", f"Fixable ({fixable})"),
                                        ("all", f"All ({len(groups)})")])
        + '<div class="wrap fit"><table id="vuln-table" class="narrow"><thead><tr><th>Severity</th><th>Advisory</th>'
        + '<th>Packages</th><th>Fixed in</th><th>Image</th></tr></thead><tbody>'
        + "\n".join(rows) + "</tbody></table></div>"
    )


def render_repo_page(r, data):
    q, details = r["quality"], r.get("qualityDetails") or {}
    run = q.get("run", {}).get("url", "")
    commit = (q.get("commit") or "")[:7]
    threshold = data["coverageThreshold"]
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(r["repo"])} · quality</title><style>{STYLE}{PAGE_STYLE}</style>{THEME_SCRIPT}{PAGE_SCRIPT}</head>
<body><main>
<header><h1><a href="index.html">Repository report</a> / <a href="{esc(r["url"])}">{esc(r["repo"])}</a></h1>{THEME_TOGGLE}</header>
<p class="sub">Quality from <a href="{esc(run)}">run {esc(q.get("run", {}).get("id", ""))}</a> on {esc(commit)}
({esc(q.get("version", ""))}), {q.get("ageDays", 0)} d old ·
<a href="#coverage">coverage</a> · <a href="#warnings">warnings</a> · <a href="#vulnerabilities">vulnerabilities</a></p>
<h2 id="coverage">Line coverage per file</h2>
{coverage_section(details, threshold)}
<h2 id="warnings">Warnings</h2>
{warnings_section(details)}
<h2 id="vulnerabilities">Vulnerabilities</h2>
{vulnerabilities_section(details)}
</main></body></html>
"""


def legend(threshold):
    """What turns a cell green, yellow or red, built from the same constants the cells use."""
    t, low = threshold, threshold - COVERAGE_WARN_MARGIN
    rows = [
        ("Latest release", f"≤ {AGE_WARN_DAYS} d old", f"{AGE_WARN_DAYS + 1}–{AGE_BAD_DAYS} d old", f"> {AGE_BAD_DAYS} d old"),
        ("Release workflows", "every run on the latest release tag succeeded", "a run still going",
         "a run on the tag failed or was cancelled; Create release failed after the latest release"),
        ("Workflows on main", "newest finished run succeeded (cancelled and skipped runs are passed over)", "–", "newest finished run failed"),
        ("Unreleased on main", "nothing to release", f"1–{DRIFT_BAD_COMMITS - 1} commits", f"≥ {DRIFT_BAD_COMMITS} commits"),
        ("Branches without PR", "–", f"branch with no PR, oldest ≤ {NOPR_BAD_DAYS} d; commits after merge",
         f"branch with no PR older than {NOPR_BAD_DAYS} d"),
        ("Frameworks", "at or above recommended (minimum when none is set)",
         "at or above minimum, below recommended (recommended in repos.yaml)", "below minimum or EOL"),
        ("Tests", "all passed", f"quality data older than {QUALITY_STALE_DAYS} d", "any test failed"),
        ("Line coverage", f"≥ {t} %", f"{low}–{t} %", f"< {low} %"),
        ("Warnings", "0", f"1–{WARNINGS_BAD - 1}", f"≥ {WARNINGS_BAD}"),
        ("Vulnerabilities", "no critical or high", "high, no critical", "any critical"),
    ]
    body = "\n".join(f'<tr><td>{esc(col)}</td><td class="ok">{esc(ok)}</td><td class="warn">{esc(warn)}</td>'
                     f'<td class="bad">{esc(bad)}</td></tr>' for col, ok, warn, bad in rows)
    return f"""<details class="legend" id="legend"><summary>Thresholds</summary>
<div class="wrap fit"><table class="narrow">
<thead><tr><th>Column</th><th>Green</th><th>Yellow (warning)</th><th>Red (error)</th></tr></thead>
<tbody>
{body}
</tbody></table></div></details>"""


def render(data):
    pr_rows = []
    for r in (r for r in data["repos"] if r["report"] == "prs"):
        pr_rows.append(
            f'<tr>{repo_cell(r)}<td class="num">{pr_link(r, "other")}</td>'
            f'<td class="num">{pr_link(r, "dependabot")}</td><td class="num">{pr_link(r, "renovate")}</td>'
            f'<td class="prs">{cell_issues(r)}</td><td>{cell_branches(r)}</td></tr>'
        )
    rows = []
    for r in (r for r in data["repos"] if r["report"] == "full"):
        q = r["quality"]
        rows.append(
            f"<tr>{repo_cell(r)}"
            f"<td>{cell_release(r)}</td><td>{cell_release_runs(r)}</td><td>{cell_branch_runs(r)}</td><td>{cell_drift(r)}</td><td class=\"prs\">{cell_prs(r)}</td>"
            f"<td class=\"prs\">{cell_issues(r)}</td>"
            f"<td class=\"prs\">{cell_branches(r)}</td><td>{cell_frameworks(r)}</td>"
            f"<td>{cell_tests(q)}</td><td>{drill(r, 'coverage', cell_coverage(q, data['coverageThreshold']))}</td>"
            f"<td>{drill(r, 'warnings', cell_warnings(q))}</td><td>{drill(r, 'vulnerabilities', cell_vulns(q, r.get('qualityDetails')))}</td>"
            "</tr>"
        )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Repository report</title><style>{STYLE}</style>{THEME_SCRIPT}</head>
<body><main>
<header><h1>Repository report</h1>{THEME_TOGGLE}</header>
<p class="sub">Generated {esc(data["generatedAt"])} · newest .NET: {data["dotnetLatestMajor"]} ·
<span class="chip ok">current</span><span class="chip warn">below recommended</span><span class="chip below">below minimum / EOL</span>
<span class="muted">\u2191 newer major on npm</span> ·
<a href="#legend">thresholds</a> · <a href="data.json">data.json</a></p>
<div class="wrap scroll"><table>
<thead><tr><th>Repository</th><th>Latest release</th><th>Release workflows</th><th>Workflows on main</th><th>Unreleased on main</th><th>Open PRs</th><th>Open issues</th>
<th>Branches without PR</th><th>Frameworks</th><th>Tests</th><th>Line coverage</th><th>Warnings</th><th>Vulnerabilities</th></tr></thead>
<tbody>
{chr(10).join(rows)}
</tbody></table></div>
{f'''<h2>Open pull requests</h2>
<div class="wrap fit"><table class="narrow">
<thead><tr><th>Repository</th><th>Open</th><th>Dependabot</th><th>Renovate</th><th>Open issues</th><th>Branches without PR</th></tr></thead>
<tbody>
{chr(10).join(pr_rows)}
</tbody></table></div>''' if pr_rows else ""}
{legend(data["coverageThreshold"])}
</main></body></html>
"""


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    config = yaml.safe_load(Path(sys.argv[1]).read_text(encoding="utf-8"))
    out = Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)
    data = collect(config)
    for r in data["repos"]:
        if r.get("qualityDetails"):
            (out / page_name(r["repo"])).write_text(render_repo_page(r, data), encoding="utf-8")
        if r.get("branches") and r["branches"]["total"]:
            (out / branches_page_name(r["repo"])).write_text(render_branches_page(r), encoding="utf-8")
    public = {**data, "repos": [{k: v for k, v in r.items() if k != "qualityDetails"} for r in data["repos"]]}
    (out / "data.json").write_text(json.dumps(public, indent=2) + "\n", encoding="utf-8")
    (out / "index.html").write_text(render(data), encoding="utf-8")


if __name__ == "__main__":
    main()
