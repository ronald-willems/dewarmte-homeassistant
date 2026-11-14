#!/usr/bin/env python3
"""Watch the DeWarmte web app and API for changes we have not handled yet.

DeWarmte ships new features without telling anyone; we usually hear about them
as feature requests. This routine turns their deploys into a reviewable diff:

  1. `fetch`        HEAD the bundle; download it when Last-Modified or size
                    differ from the committed snapshot. Kept in .cache/.
  2. `snapshot`     Rewrite snapshots/ from the bundle (endpoints, write
                    bodies, fields read, enum vocabularies, settings model)
                    and, when tests/secrets.yaml exists, from the live API
                    (response key sets and OPTIONS choices, never values).
  3. `diff`         Compare the working tree snapshot with the one in HEAD.
  4. `triage`       Group the changes per topic (all sections a feature such
                    as `legionella` touches, together) and ask Claude, through
                    headless Claude Code with read-only tools in this repo,
                    whether each topic needs an issue. Verdicts follow
                    docs/PROJECT_SCOPE.md: `bug` (breaking upstream change),
                    `enhancement` with a fit of core / good / marginal /
                    out_of_scope, or `no_issue`. Writes drafts for the topics
                    that need an issue into .cache/dewarmte-watch/issues/ and
                    every verdict into .cache/dewarmte-watch/triage.md.
                    Delete a draft to reject it.
  5. `file-issues`  Post the remaining drafts with `gh issue create`.
                    Dry run unless --yes. Never files the same change twice.

`run` chains 1-4 and stops early when the bundle did not change. Commit
snapshots/ afterwards: the commit is the record that this version was reviewed.

    python scripts/dewarmte-watch.py run            # the manual routine
    python scripts/dewarmte-watch.py run --force    # even if unchanged
    python scripts/dewarmte-watch.py diff           # just show changes
    python scripts/dewarmte-watch.py diff --base v2.4.3   # against any commit or tag
    python scripts/dewarmte-watch.py triage --show-prompt  # what Claude is asked
    python scripts/dewarmte-watch.py file-issues    # list what would be filed
    python scripts/dewarmte-watch.py file-issues --yes

Deterministic vs AI: fetch, snapshot, diff and the grouping into topics are
plain code, so the same bundle always gives the same diff and the same topic
keys. The script also hands Claude facts it computed itself (which names our
code uses, at which path:line). Only the verdict is Claude's. Each verdict is
cached per change set in .cache/dewarmte-watch/triage/, so a rerun costs
nothing and a rejected draft is not drafted again; --retriage asks again.
To change how changes are judged, edit docs/PROJECT_SCOPE.md.

Exit codes: 0 no change, 1 changes found, 2 no committed baseline yet,
3 a triage call failed.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import webapp_bundle as wb  # noqa: E402

SNAPSHOTS = REPO / "snapshots"
CACHE = REPO / ".cache" / "dewarmte-watch"
BUNDLES = CACHE / "bundles"
ISSUES = CACHE / "issues"
FILED = ISSUES / "filed"
TRIAGE = CACHE / "triage"       # one verdict per change set, so each is paid for once
REPORT = CACHE / "triage.md"
SCOPE = REPO / "docs" / "PROJECT_SCOPE.md"
INTEGRATION = REPO / "custom_components" / "dewarmte"
SECRETS = REPO / "tests" / "secrets.yaml"
KEEP_BUNDLES = 5
LABEL = "upstream-change"
MARKER = "dewarmte-watch"
VERDICTS = ("bug", "enhancement", "no_issue")
FITS = ("core", "good", "marginal", "out_of_scope", "n/a")
FIT_COLORS = {"core": "0E8A16", "good": "5EBF6E", "marginal": "C5DEF5", "out_of_scope": "E4E669"}
# A Claude Code alias, so the newest Opus the installed CLI supports is used.
DEFAULT_MODEL = "opus"
CLAUDE_TIMEOUT = 900

# Words in a change key that say nothing about which feature it belongs to.
GENERIC_WORDS = {
    "v1", "customer", "products", "id", "settings", "results", "status",
    "get", "post", "patch", "put", "delete", "options",
    "required", "optional", "nullable", "unknown", "choice", "field", "string",
    "boolean", "integer", "float", "decimal", "list", "enum", "num", "bool",
    "double", "int", "datetime", "date", "time", "key", "single",
}


# --------------------------------------------------------------------------- helpers

def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_lines(relpath: str, lines: list[str]) -> None:
    path = SNAPSHOTS / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True)


def gh(*args: str) -> str:
    result = subprocess.run(["gh", *args], capture_output=True, text=True, cwd=REPO)
    if result.returncode != 0:
        raise SystemExit(f"gh {' '.join(args[:2])} failed: {result.stderr.strip()}")
    return result.stdout


def latest_bundle_path() -> Path | None:
    pointer = BUNDLES / "latest"
    if not pointer.exists():
        return None
    path = BUNDLES / pointer.read_text().strip()
    return path if path.exists() else None


def load_bundle(args: argparse.Namespace) -> wb.Bundle:
    if getattr(args, "file", None):
        return wb.Bundle.from_file(args.file)
    path = latest_bundle_path()
    if path is None:
        raise SystemExit("No cached bundle; run `fetch` first or pass --file.")
    meta = read_json(BUNDLES / f"{path.stem}.json")
    bundle = wb.Bundle.from_file(str(path))
    bundle.last_modified = meta.get("last_modified", bundle.last_modified)
    bundle.etag = meta.get("etag", "")
    return bundle


# --------------------------------------------------------------------------- fetch

def cmd_fetch(args: argparse.Namespace) -> bool:
    """Download the bundle when it changed. Returns True when a new one was stored."""
    meta = read_json(SNAPSHOTS / "bundle.json")
    probe = wb.head()
    unchanged = (
        meta
        and probe["last_modified"] == meta.get("last_modified")
        and probe["size"] == meta.get("size")
    )
    if unchanged and not args.force:
        print(f"bundle unchanged: Last-Modified {probe['last_modified']}, {probe['size']} bytes")
        return False

    bundle = wb.fetch()
    BUNDLES.mkdir(parents=True, exist_ok=True)
    path = BUNDLES / f"{bundle.sha256[:12]}.js"
    path.write_bytes(bundle.raw)
    (BUNDLES / f"{path.stem}.json").write_text(json.dumps({
        "last_modified": bundle.last_modified, "etag": bundle.etag, "sha256": bundle.sha256,
        "size": bundle.size, "fetched": dt.date.today().isoformat(),
    }, indent=2))
    (BUNDLES / "latest").write_text(path.name)
    for old in sorted(BUNDLES.glob("*.js"), key=lambda p: p.stat().st_mtime)[:-KEEP_BUNDLES]:
        old.unlink()
        (BUNDLES / f"{old.stem}.json").unlink(missing_ok=True)
    print(f"fetched {bundle.size} bytes, Last-Modified {bundle.last_modified}, "
          f"sha256 {bundle.sha256[:12]} -> {path.relative_to(REPO)}")
    if meta:
        print(f"previous: Last-Modified {meta.get('last_modified')}, {meta.get('size')} bytes")
    return True


# --------------------------------------------------------------------------- snapshot

def cmd_snapshot(args: argparse.Namespace) -> int:
    bundle = load_bundle(args)
    SNAPSHOTS.mkdir(exist_ok=True)
    (SNAPSHOTS / "bundle.json").write_text(json.dumps({
        "url": wb.BUNDLE_URL,
        "last_modified": bundle.last_modified,
        "etag": bundle.etag,
        "size": bundle.size,
        "sha256": bundle.sha256,
        "snapshot_date": dt.date.today().isoformat(),
    }, indent=2) + "\n")

    write_lines("endpoints.txt", wb.api_endpoints(bundle))
    write_lines("routes.txt", wb.app_routes(bundle))
    write_lines("write-bodies.txt", [f"{k}: {', '.join(v)}" for k, v in wb.write_bodies(bundle).items()])
    write_lines("fields.txt", [f"{k}: {', '.join(v)}" for k, v in wb.field_groups(bundle).items()])
    write_lines("enums.txt", [f"{k}: {', '.join(v)}" for k, v in wb.enum_values(bundle).items()])
    write_lines("settings-model.txt",
                [f"{f}: {wb.strip_helper(kind)}" for f, kind in sorted(wb.settings_fields(bundle))])
    print(f"snapshot written to {SNAPSHOTS.relative_to(REPO)}/ "
          f"(bundle {bundle.sha256[:12]}, Last-Modified {bundle.last_modified})")

    if args.no_api:
        return 0
    if not SECRETS.exists():
        print("tests/secrets.yaml not found; API snapshot skipped")
        return 0
    try:
        files = asyncio.run(api_snapshot())
    except Exception as err:  # noqa: BLE001 - report and keep the previous files
        print(f"API snapshot failed, previous api/ files kept: {err}")
        return 0
    for relpath, lines in files.items():
        write_lines(relpath, lines)
    print(f"API snapshot written: {', '.join(sorted(files))}")
    return 0


def shape(obj: object) -> list[str]:
    """Key paths of a JSON document, never its values. Keys that look like ids
    become {key} so no device id lands in the repo."""
    paths: set[str] = set()

    def walk(node: object, prefix: str) -> None:
        if isinstance(node, dict):
            if not node:
                paths.add(prefix or "{}")
            for key, value in node.items():
                key = "{key}" if re.fullmatch(r"[0-9a-fA-F-]{8,}|\d+", str(key)) else str(key)
                walk(value, f"{prefix}.{key}" if prefix else key)
        elif isinstance(node, list):
            if not node:
                paths.add(f"{prefix}[]")
            for item in node:
                walk(item, f"{prefix}[]")
        else:
            paths.add(prefix or "(scalar)")

    walk(obj, "")
    return sorted(paths)


async def api_snapshot() -> dict[str, list[str]]:
    """Key sets of the live GET responses and the OPTIONS metadata of every
    write endpoint, for the first device of each product type."""
    import aiohttp
    import yaml

    from custom_components.dewarmte.api.auth import DeWarmteAuth
    from custom_components.dewarmte.api.models.settings import SETTING_GROUPS

    creds = yaml.safe_load(SECRETS.read_text(encoding="utf-8"))["dewarmte"]
    files: dict[str, list[str]] = {}
    async with aiohttp.ClientSession() as session:
        auth = DeWarmteAuth(creds["username"], creds["password"], session)
        if not await auth.ensure_token():
            raise RuntimeError("login failed")

        async def request(method: str, path: str) -> dict:
            async with session.request(method, f"{auth.base_url}/{path}", headers=auth.headers) as response:
                if response.status != 200:
                    raise RuntimeError(f"{method} {path}: HTTP {response.status}")
                return await response.json()

        products = await request("GET", "customer/products/")
        files["api/products.txt"] = shape(products)
        files["api/tb-status.txt"] = shape(await request("GET", "customer/products/tb-status/"))

        first_of_type: dict[str, str] = {}
        for product in products.get("results", []):
            first_of_type.setdefault(product.get("type", "unknown"), product["id"])

        for ptype, pid in sorted(first_of_type.items()):
            files[f"api/settings.{ptype}.txt"] = shape(await request("GET", f"customer/products/{pid}/settings/"))
            if ptype == "PT":
                files[f"api/smart-control.{ptype}.txt"] = shape(
                    await request("GET", f"customer/products/{pid}/smart-control/"))
            choices: list[str] = []
            for group in SETTING_GROUPS.values():
                path = group.path or f"settings/{group.endpoint}/"
                try:
                    options = await request("OPTIONS", f"customer/products/{pid}/{path}")
                except RuntimeError as err:
                    choices.append(f"{path}: {err}")
                    continue
                for method, fields in sorted((options.get("actions") or {}).items()):
                    for name, meta in sorted(fields.items()):
                        head = (f"{method} {path} {name} ({meta.get('type')}, "
                                f"{'required' if meta.get('required') else 'optional'})")
                        values = [str(c.get("value")) for c in meta.get("choices", [])]
                        choices.append(f"{head}: {', '.join(values)}" if values else head)
            files[f"api/choices.{ptype}.txt"] = choices
    return files


# --------------------------------------------------------------------------- diff

@dataclass
class Change:
    section: str          # snapshot file without extension, e.g. "write-bodies"
    kind: str             # added | removed | changed
    key: str
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    @property
    def marker(self) -> str:
        return f"{self.section}:{self.key}"

    def describe(self) -> str:
        if self.kind == "changed":
            parts = [f"+{x}" for x in self.added] + [f"-{x}" for x in self.removed]
            return f"~ {self.key}: {' '.join(parts)}"
        return f"{'+' if self.kind == 'added' else '-'} {self.key}"


def parse_lines(lines: list[str]) -> dict[str, list[str] | None]:
    """`key: a, b` -> key with items; a bare line -> key without items."""
    out: dict[str, list[str] | None] = {}
    for line in lines:
        line = line.rstrip("\n")
        if not line:
            continue
        if ": " in line or line.endswith(":"):
            key, _, rest = line.partition(":")
            out[key] = [x for x in rest.strip().split(", ") if x]
        else:
            out[line] = None
    return out


def baseline_lines(relpath: str, base: str) -> list[str] | None:
    result = git("show", f"{base}:snapshots/{relpath}")
    return result.stdout.splitlines() if result.returncode == 0 else None


def compute_changes(base: str) -> tuple[list[Change], bool]:
    """All changes between the snapshot in `base` (a commit, tag or tree) and
    the working tree's."""
    if not SNAPSHOTS.exists():
        raise SystemExit("No snapshots/ directory; run `snapshot` first.")
    has_baseline = git("cat-file", "-e", f"{base}:snapshots/bundle.json").returncode == 0
    changes: list[Change] = []
    for path in sorted(SNAPSHOTS.rglob("*.txt")):
        relpath = str(path.relative_to(SNAPSHOTS))
        section = relpath[:-4]
        current = parse_lines(path.read_text(encoding="utf-8").splitlines())
        old_lines = baseline_lines(relpath, base)
        previous = parse_lines(old_lines) if old_lines is not None else {}
        for key in sorted(set(current) | set(previous)):
            if key not in previous:
                changes.append(Change(section, "added", key, added=current[key] or []))
            elif key not in current:
                changes.append(Change(section, "removed", key, removed=previous[key] or []))
            elif current[key] != previous[key]:
                now, before = set(current[key] or []), set(previous[key] or [])
                changes.append(Change(section, "changed", key,
                                      added=sorted(now - before), removed=sorted(before - now)))
    return changes, has_baseline


def print_changes(changes: list[Change], base: str) -> None:
    meta_now = read_json(SNAPSHOTS / "bundle.json")
    old = git("show", f"{base}:snapshots/bundle.json")
    meta_old = json.loads(old.stdout) if old.returncode == 0 else {}
    if meta_old.get("sha256") != meta_now.get("sha256"):
        print(f"bundle: {meta_old.get('last_modified', '(none)')} -> {meta_now.get('last_modified')}, "
              f"{meta_old.get('size', '?')} -> {meta_now.get('size')} bytes")
    else:
        print(f"bundle: unchanged ({meta_now.get('last_modified')})")
    if not changes:
        print("no snapshot changes")
        return
    by_section: dict[str, list[Change]] = {}
    for change in changes:
        by_section.setdefault(change.section, []).append(change)
    for section, items in by_section.items():
        counts = {k: sum(1 for c in items if c.kind == k) for k in ("added", "removed", "changed")}
        print(f"\n== {section} (+{counts['added']} -{counts['removed']} ~{counts['changed']})")
        for change in items:
            print(f"  {change.describe()}")


def cmd_diff(args: argparse.Namespace) -> int:
    changes, has_baseline = compute_changes(args.base)
    if not has_baseline:
        print(f"No snapshot in {args.base}: commit snapshots/ to make it the reference.")
        print_changes([], args.base)
        return 2
    print_changes(changes, args.base)
    return 1 if changes else 0


# --------------------------------------------------------------------------- evidence

_SOURCE_CACHE: list[tuple[str, int, str]] | None = None


def integration_lines() -> list[tuple[str, int, str]]:
    """(relpath, line number, code) for our Python source, `#` comments
    stripped so prose does not count."""
    global _SOURCE_CACHE
    if _SOURCE_CACHE is None:
        _SOURCE_CACHE = []
        for path in sorted(INTEGRATION.rglob("*.py")):
            rel = str(path.relative_to(REPO))
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                code = line.split("#", 1)[0]
                if code.strip():
                    _SOURCE_CACHE.append((rel, number, code))
    return _SOURCE_CACHE


def usages(token: str, limit: int = 3) -> list[str]:
    """Where our code uses the token as a string literal, attribute or
    identifier (`path:line`). A mention in a docstring does not count."""
    escaped = re.escape(token)
    pattern = re.compile(r"""(["'])%s\1|\.%s\b|\b%s\s*[=:(]""" % (escaped, escaped, escaped))
    hits = [f"{rel}:{number}" for rel, number, code in integration_lines() if pattern.search(code)]
    return hits[:limit] + ([f"(+{len(hits) - limit} more)"] if len(hits) > limit else [])


def tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z][a-z0-9_]+", text.lower())
    return [w for w in dict.fromkeys(words) if w not in GENERIC_WORDS and len(w) > 2]


def topic(change: Change) -> str:
    """The first meaningful word of a change key: `legionella` for both
    `/settings/legionella/` and `legionella_protection_day`, so the changes
    one upstream feature causes across sections are judged together."""
    words = [w for w in re.split(r"[^a-z0-9]+", change.key.lower())
             if w and w not in GENERIC_WORDS and len(w) > 2]
    return words[0] if words else slug(change.key)


def evidence(change: Change) -> list[str]:
    """Deterministic facts about one change for the triage prompt: which of
    the names involved our code uses, and where. Facts only; the verdict is
    Claude's."""
    facts = []
    names = tokens(change.key) + [t for item in change.added + change.removed for t in tokens(item)]
    for name in dict.fromkeys(names):
        found = usages(name)
        if found:
            facts.append(f"our code uses `{name}`: {', '.join(found)}")
    return facts or ["none of the names involved appear in our code"]


def change_lines(change: Change) -> list[str]:
    lines = [f"- `snapshots/{change.section}.txt`: {change.describe()}"]
    if change.kind != "changed" and (change.added or change.removed):
        lines.append(f"  - {'now' if change.kind == 'added' else 'was'}: "
                     f"{', '.join(change.added or change.removed)}")
    return lines


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


@dataclass
class Group:
    """All changes one upstream feature caused, judged as one."""
    name: str
    changes: list[Change]

    @property
    def key(self) -> str:
        fingerprint = hashlib.sha1("\n".join(sorted(c.marker for c in self.changes)).encode()).hexdigest()[:10]
        return f"{self.name}@{fingerprint}"


def group_changes(changes: list[Change]) -> list[Group]:
    groups: dict[str, list[Change]] = {}
    for change in changes:
        groups.setdefault(topic(change), []).append(change)
    return [Group(name, items) for name, items in sorted(groups.items())]


# --------------------------------------------------------------------------- triage

VERDICT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "fit", "issue_needed", "confidence", "title", "summary",
                 "impact", "reasoning", "suggested_work", "open_questions"],
    "properties": {
        "verdict": {"type": "string", "enum": list(VERDICTS),
                    "description": "bug = breaking upstream change for us; enhancement = new upstream "
                                   "capability we could support; no_issue = no consequence for us"},
        "fit": {"type": "string", "enum": list(FITS),
                "description": "how well an enhancement fits the project's purpose; n/a for bug and no_issue"},
        "issue_needed": {"type": "boolean",
                         "description": "true when a GitHub issue should be drafted for the maintainer"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "title": {"type": "string", "description": "issue title, written for users, without a prefix"},
        "summary": {"type": "string", "description": "what changed upstream, in 1-3 sentences"},
        "impact": {"type": "string", "description": "what it means for this integration and its users"},
        "reasoning": {"type": "string", "description": "why this verdict and fit, citing the scope document "
                                                       "and the code you checked (path:line)"},
        "suggested_work": {"type": "string", "description": "files and approach if an issue is needed, else empty"},
        "open_questions": {"type": "array", "items": {"type": "string"},
                           "description": "questions the maintainer must answer before acting; may be empty"},
    },
}

TRIAGE_INSTRUCTIONS = """\
You triage upstream changes for a Home Assistant custom integration for DeWarmte heat pumps \
(this repository, your working directory). DeWarmte changed its web app or API. A deterministic \
diff found the changes below, all belonging to the topic `{name}`. Decide whether they need a \
GitHub issue for the maintainer.

Judge them against the project scope below: its definitions of bug, enhancement (with fit \
core / good / marginal / out_of_scope) and no_issue are the rules. Set `fit` to `n/a` unless the \
verdict is enhancement.

Before deciding, check the code instead of guessing from names: use Grep, Glob and Read on \
`custom_components/dewarmte/` (the API layer is in `api/`), `custom_components/dewarmte/api/openapi.yaml`, \
`docs/WEBAPP_SCHEMA.md` and `snapshots/` (one item per line; `snapshots/api/` is the live API). \
A name we also use is not proof of breakage: find out whether we depend on the part that changed. \
Most changes after a DeWarmte deploy are web app internals; no_issue is the expected verdict for \
those. Prefer one precise sentence to three vague ones. Put anything you cannot settle from the \
repository in open_questions rather than guessing.

=== Project scope (docs/PROJECT_SCOPE.md) ===
{scope}

=== Changes for topic `{name}` ===
{changes}

=== Deterministic evidence ===
{evidence}

=== Other topics changed in the same diff (context only, judged separately) ===
{others}
"""


def triage_prompt(group: Group, others: list[str], scope: str) -> str:
    changes, facts = [], []
    for change in group.changes:
        changes += change_lines(change)
        facts += [f"- {change.describe()}: {fact}" for fact in evidence(change)]
    return TRIAGE_INSTRUCTIONS.format(
        name=group.name, scope=scope.strip(), changes="\n".join(changes),
        evidence="\n".join(facts), others=", ".join(others) or "(none)")


def ask_claude(prompt: str, model: str) -> dict:
    """One headless Claude Code run with read-only tools in the repo; returns
    the structured verdict plus `_model` and `_cost_usd`. Raises on failure."""
    command = [
        "claude", "-p", "--output-format", "json",
        "--json-schema", json.dumps(VERDICT_SCHEMA),
        "--model", model,
        "--tools", "Read,Grep,Glob",
        "--allowedTools", "Read,Grep,Glob",
        "--no-session-persistence",
        # Keep the context to this repo: no MCP connectors, skills or
        # user-level plugins, which otherwise multiply the cost per call.
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--setting-sources", "project,local",
    ]
    try:
        result = subprocess.run(command, input=prompt, capture_output=True, text=True,
                                cwd=REPO, timeout=CLAUDE_TIMEOUT)
    except FileNotFoundError:
        raise SystemExit("`claude` (Claude Code CLI) not found on PATH; triage needs it.") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"claude timed out after {CLAUDE_TIMEOUT}s") from None
    try:
        reply = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError(f"claude exited {result.returncode}: "
                           f"{(result.stderr or result.stdout).strip()[:300]}") from None
    verdict = reply.get("structured_output")
    if reply.get("is_error") or not isinstance(verdict, dict):
        raise RuntimeError(f"claude returned no verdict: {str(reply.get('result'))[:300]}")
    usage = reply.get("modelUsage") or {}
    verdict["_model"] = max(usage, key=lambda m: usage[m].get("costUSD", 0)) if usage else model
    verdict["_cost_usd"] = round(reply.get("total_cost_usd") or 0, 4)
    return verdict


def verdict_path(key: str) -> Path:
    return TRIAGE / f"{slug(key.replace('@', '-'))}.json"


def sort_key(group: Group, verdict: dict | None) -> tuple:
    if verdict is None:
        return (9, group.name)
    rank = {"bug": 0, "enhancement": 1, "no_issue": 3}[verdict["verdict"]]
    return (rank, FITS.index(verdict["fit"]), group.name)


def verdict_label(verdict: dict) -> str:
    if verdict["verdict"] == "enhancement":
        return f"enhancement/{verdict['fit']}"
    return verdict["verdict"]


def draft_text(group: Group, verdict: dict, base: str) -> str:
    meta = read_json(SNAPSHOTS / "bundle.json")
    base_commit = git("rev-parse", "--short", base).stdout.strip()
    labels = [LABEL, verdict["verdict"]]
    if verdict["verdict"] == "enhancement":
        labels.append(f"fit:{verdict['fit']}")
    changes = "\n".join(line for change in group.changes for line in change_lines(change))
    questions = "".join(f"\n- {q}" for q in verdict["open_questions"])
    sections = [
        f"**Upstream change**, triaged as **{verdict_label(verdict)}** "
        f"(confidence {verdict['confidence']}).",
        verdict["summary"],
        f"**Impact:** {verdict['impact']}",
        f"**Why:** {verdict['reasoning']}",
    ]
    if verdict["suggested_work"]:
        sections.append(f"**Suggested work:** {verdict['suggested_work']}")
    if questions:
        sections.append(f"**Open questions:**{questions}")
    sections.append(f"<details><summary>Changes in the snapshot ({len(group.changes)})</summary>\n\n"
                    f"{changes}\n\n</details>")
    sections.append(
        f"**Evidence:** web app bundle `main.dart.js`, Last-Modified {meta.get('last_modified')}, "
        f"sha256 `{meta.get('sha256', '')[:12]}`, compared with the snapshot in commit {base_commit}. "
        f"Run `python scripts/dewarmte-watch.py diff` to reproduce. Triaged by {verdict['_model']} "
        f"against `docs/PROJECT_SCOPE.md`.")
    body = "\n\n".join(sections)
    return (f"title: {verdict['title']}\nlabels: {', '.join(labels)}\nkey: {group.key}\n---\n"
            f"{body}\n\n<!-- {MARKER}: {group.key} -->\n")


def existing_draft_keys() -> set[str]:
    keys = set()
    for path in list(ISSUES.glob("*.md")) + list(FILED.glob("*.md")):
        match = re.search(r"^key: (.+)$", path.read_text(encoding="utf-8"), re.M)
        if match:
            keys.add(match.group(1).strip())
    return keys


def write_report(rows: list[tuple[Group, dict | None, str]], base: str) -> Path:
    """The full triage, every topic including the ones that need no issue."""
    meta = read_json(SNAPSHOTS / "bundle.json")
    out = [f"# dewarmte-watch triage", "",
           f"Bundle Last-Modified {meta.get('last_modified')}, compared with `{base}`. "
           f"Generated {dt.datetime.now().isoformat(timespec='seconds')}.", ""]
    for group, verdict, note in rows:
        if verdict is None:
            out += [f"## {group.name}: not triaged", "", f"{note}", ""]
        else:
            issue = "issue drafted" if verdict["issue_needed"] else "no issue"
            out += [f"## {group.name}: {verdict_label(verdict)}, {issue} ({verdict['confidence']})", "",
                    f"**{verdict['title']}**", "", verdict["summary"], "",
                    f"Why: {verdict['reasoning']}", ""]
            out += [f"- open question: {q}" for q in verdict["open_questions"]]
            if verdict["open_questions"]:
                out.append("")
        out += [line for change in group.changes for line in change_lines(change)] + [""]
    REPORT.write_text("\n".join(out), encoding="utf-8")
    return REPORT


def cmd_triage(args: argparse.Namespace) -> int:
    changes, has_baseline = compute_changes(args.base)
    if not has_baseline:
        print(f"No snapshot in {args.base}; nothing to triage. Commit snapshots/ first.")
        return 2
    groups = group_changes(changes)
    if not groups:
        print("no snapshot changes to triage")
        return 0
    if not SCOPE.exists():
        raise SystemExit(f"{SCOPE.relative_to(REPO)} is missing; triage judges changes against it.")
    scope = SCOPE.read_text(encoding="utf-8")
    names = [g.name for g in groups]
    prompts = {g.key: triage_prompt(g, [n for n in names if n != g.name], scope) for g in groups}
    if args.show_prompt:
        for group in groups:
            print(f"===== {group.key}\n{prompts[group.key]}")
        return 0

    TRIAGE.mkdir(parents=True, exist_ok=True)
    ISSUES.mkdir(parents=True, exist_ok=True)
    verdicts: dict[str, dict | None] = {}
    notes: dict[str, str] = {}
    fresh: set[str] = set()
    todo = []
    for group in groups:
        path = verdict_path(group.key)
        if path.exists() and not args.retriage:
            verdicts[group.key] = read_json(path).get("verdict")
        else:
            todo.append(group)
    print(f"{len(groups)} topic(s): {len(groups) - len(todo)} already triaged, "
          f"asking Claude ({args.model}) about {len(todo)}")

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = {pool.submit(ask_claude, prompts[g.key], args.model): g for g in todo}
        for future in as_completed(futures):
            group = futures[future]
            try:
                verdict = future.result()
            except RuntimeError as err:
                verdicts[group.key], notes[group.key] = None, f"triage failed: {err}"
                print(f"  {group.name}: FAILED: {err}")
                continue
            verdicts[group.key] = verdict
            fresh.add(group.key)
            verdict_path(group.key).write_text(json.dumps(
                {"key": group.key, "triaged_at": dt.datetime.now().isoformat(timespec="seconds"),
                 "changes": [c.describe() for c in group.changes], "verdict": verdict},
                indent=2) + "\n", encoding="utf-8")
            print(f"  {group.name}: {verdict_label(verdict)}, "
                  f"{'issue' if verdict['issue_needed'] else 'no issue'} (${verdict['_cost_usd']})")

    # Drafts only for fresh verdicts: a draft you deleted stays rejected,
    # because its verdict is cached and is not drafted again.
    known = existing_draft_keys()
    drafted = 0
    for group in sorted(groups, key=lambda g: sort_key(g, verdicts.get(g.key))):
        verdict = verdicts.get(group.key)
        if group.key not in fresh or not verdict or not verdict["issue_needed"] or group.key in known:
            continue
        path = ISSUES / f"{len(known) + drafted + 1:03d}-{verdict['verdict']}-{slug(group.name)}.md"
        path.write_text(draft_text(group, verdict, args.base), encoding="utf-8")
        drafted += 1
        print(f"draft [{verdict_label(verdict)}] {path.relative_to(REPO)}")

    rows = [(g, verdicts.get(g.key), notes.get(g.key, "")) for g in groups]
    rows.sort(key=lambda row: sort_key(row[0], row[1]))
    report = write_report(rows, args.base)
    print(f"\n{'topic':<24} {'verdict':<26} issue")
    for group, verdict, _ in rows:
        if verdict is None:
            print(f"{group.name:<24} {'(failed)':<26} -")
        else:
            print(f"{group.name:<24} {verdict_label(verdict):<26} {'yes' if verdict['issue_needed'] else 'no'}")
    print(f"\n{drafted} draft(s) written; full triage in {report.relative_to(REPO)}; "
          f"review drafts in {ISSUES.relative_to(REPO)}/ and delete the ones you reject")
    return 3 if notes else 0


# --------------------------------------------------------------------------- file-issues

def parse_draft(path: Path) -> tuple[dict[str, str], str]:
    header, _, body = path.read_text(encoding="utf-8").partition("\n---\n")
    fields = dict(line.split(": ", 1) for line in header.splitlines() if ": " in line)
    return fields, body


def ensure_labels(wanted: set[str]) -> None:
    names = {row["name"] for row in json.loads(gh("label", "list", "--json", "name", "--limit", "200"))}
    for label in sorted(wanted - names):
        if label == LABEL:
            color, text = "5319E7", "Change in the DeWarmte web app or API detected by dewarmte-watch"
        elif label.startswith("fit:"):
            fit = label[4:]
            color, text = FIT_COLORS.get(fit, "BFD4F2"), f"How well an enhancement fits the project scope: {fit}"
        else:
            continue  # bug / enhancement are GitHub defaults; never invent others
        gh("label", "create", label, "--color", color, "--description", text)
        print(f"created label {label}")


def cmd_file_issues(args: argparse.Namespace) -> int:
    drafts = sorted(ISSUES.glob("*.md")) if ISSUES.exists() else []
    if not drafts:
        print("no drafts")
        return 0
    if args.yes:
        ensure_labels({label.strip() for path in drafts
                       for label in parse_draft(path)[0].get("labels", "").split(",")})
    for path in drafts:
        fields, body = parse_draft(path)
        if "filed" in fields:
            _mark_filed(path, fields["filed"])
            continue
        marker = f"{MARKER}: {fields['key']}"
        found = json.loads(gh("issue", "list", "--state", "all", "--limit", "5",
                              "--search", f'"{marker}" in:body', "--json", "url"))
        if found:
            url = found[0]["url"]
            print(f"already filed: {url}  ({path.name})")
            _mark_filed(path, url)
            continue
        if not args.yes:
            print(f"would file: [{fields['labels']}] {fields['title']}  ({path.name})")
            continue
        url = gh("issue", "create", "--title", fields["title"],
                 "--label", fields["labels"].replace(" ", ""), "--body", body).strip()
        _mark_filed(path, url)
        print(f"filed: {url}  ({path.name})")
    if not args.yes:
        print("dry run; pass --yes to create the issues above")
    return 0


def _mark_filed(path: Path, url: str) -> None:
    """Record the issue URL and move the draft out of the pending folder."""
    text = path.read_text(encoding="utf-8")
    if "\nfiled: " not in text:
        text = text.replace("\n---\n", f"\nfiled: {url}\n---\n", 1)
    FILED.mkdir(parents=True, exist_ok=True)
    (FILED / path.name).write_text(text, encoding="utf-8")
    path.unlink()


# --------------------------------------------------------------------------- run

def cmd_run(args: argparse.Namespace) -> int:
    if not cmd_fetch(args) and not args.force:
        print("nothing to do")
        return 0
    cmd_snapshot(args)
    print()
    code = cmd_diff(args)
    if code == 1:
        print()
        if cmd_triage(args) == 3:
            return 3
    return code


def add_triage_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--model", default=DEFAULT_MODEL,
                   help=f"Claude Code model alias or id (default {DEFAULT_MODEL!r}: newest Opus the CLI supports)")
    p.add_argument("--jobs", type=int, default=3, help="topics triaged in parallel (default 3)")
    p.add_argument("--retriage", action="store_true", help="ask again even when a verdict is cached")
    p.add_argument("--show-prompt", action="store_true", help="print the prompts and stop; costs nothing")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("fetch", help="download the bundle when it changed")
    p.add_argument("--force", action="store_true", help="download even if unchanged")
    p.set_defaults(func=lambda a: (cmd_fetch(a), 0)[1])

    p = sub.add_parser("snapshot", help="rewrite snapshots/ from the cached bundle and live API")
    p.add_argument("--file", help="use this local main.dart.js instead of the cached one")
    p.add_argument("--no-api", action="store_true", help="skip the live API part")
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("diff", help="compare the working tree snapshot with the committed one")
    p.add_argument("--base", default="HEAD", help="commit, tag or tree to compare with (default HEAD)")
    p.set_defaults(func=cmd_diff)

    p = sub.add_parser("triage", help="ask Claude which changes need an issue; draft those")
    p.add_argument("--base", default="HEAD", help="commit, tag or tree to compare with (default HEAD)")
    add_triage_options(p)
    p.set_defaults(func=cmd_triage)

    p = sub.add_parser("file-issues", help="create GitHub issues from the remaining drafts")
    p.add_argument("--yes", action="store_true", help="actually create them (default: dry run)")
    p.set_defaults(func=cmd_file_issues)

    p = sub.add_parser("run", help="fetch, snapshot, diff and triage in one go")
    p.add_argument("--force", action="store_true", help="continue even when the bundle is unchanged")
    p.add_argument("--no-api", action="store_true", help="skip the live API part")
    p.add_argument("--base", default="HEAD", help="commit, tag or tree to compare with (default HEAD)")
    add_triage_options(p)
    p.set_defaults(func=cmd_run, file=None)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
