# SPDX-License-Identifier: Apache-2.0
"""project_vcs (A-INV-PRJ-06): git on a project, or on KiCad 10's local history."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import unquote, urlsplit

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad import design_diff
from open_kicad_mcp.kicad.git import Git
from open_kicad_mcp.kicad.safety import FileChange, current_revision
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.providers.gate import require_provider, scrub
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import PlanRevision, check_plan, invalid, refuse_open, write_files

Action = Literal[
    "status",
    "log",
    "diff",
    "init",
    "commit",
    "branch",
    "switch",
    "restore",
    "clone",
    "pull",
    "push",
]
REMOTE = frozenset({"clone", "pull", "push"})
HISTORY = frozenset({"status", "log", "diff", "restore"})
HISTORY_DIR = ".history"
#: Never staged by default: OKM's own state, KiCad's history and lock files, temporary files.
EXCLUDES = (
    ":(exclude).okm",
    f":(exclude){HISTORY_DIR}",
    ":(exclude,glob)**/~*.lck",
    ":(exclude,glob)**/.*.okm-*.tmp",
)
KICAD_SUFFIXES = (".kicad_sch", ".kicad_pcb", ".kicad_pro", ".kicad_sym", ".kicad_mod")
LOCAL_TIMEOUT_S = 60
REMOTE_TIMEOUT_S = 300
_NAME = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]{0,199}\Z")
_SECRET = re.compile(
    r"(?<=://)[^/@\s]+@|\b(?:gh[opsur]_|github_pat_|glpat-)[A-Za-z0-9_-]+|"
    r"(?i:authorization:\s*\S+(?:\s+\S+)?)"
)
MAX_MESSAGE_BYTES = 8 << 10
_SCHEMES = ("https", "ssh", "file")


class Author(Record):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    email: Annotated[str, Field(min_length=3, max_length=200)]


class ProjectVcsInput(ToolInput):
    project: Annotated[
        str | None, Field(description="Project file or directory. Not used by clone.")
    ] = None
    repository: Annotated[
        Literal["project", "local_history"],
        Field(description="local_history: the .history repository that KiCad 10 keeps."),
    ] = "project"
    action: Action
    files: Annotated[
        list[str] | None,
        Field(max_length=1000, description="Project-relative paths. Default: all project files."),
    ] = None
    message: Annotated[str | None, Field(min_length=1, description="Commit message.")] = None
    author: Annotated[Author | None, Field(description="Default: git's configuration.")] = None
    branch: Annotated[str | None, Field(description="branch: the new branch; switch: target.")] = (
        None
    )
    commit: Annotated[
        str | None, Field(description="restore: the commit to restore from; diff: compare with.")
    ] = None
    restore_scope: Literal["project", "files"] = "project"
    remote: str = "origin"
    url: Annotated[str | None, Field(description="clone: an https:// or ssh:// URL.")] = None
    clone_to: Annotated[str | None, Field(description="clone: a new directory.")] = None
    confirm: Annotated[
        bool, Field(description="Needed for clone, pull, push, switch, and to apply a restore.")
    ] = False
    discard_changes: Annotated[
        bool, Field(description="switch: drop uncommitted changes instead of refusing.")
    ] = False
    dry_run: Annotated[bool, Field(description="restore: only return the plan.")] = True
    expected_plan_revision: PlanRevision = None
    limit: Annotated[int, Field(ge=1, le=1000, description="log: most commits returned.")] = 50


class VcsFile(Record):
    path: str
    state: str


class Commit(Record):
    id: str
    author: str
    date: str
    message: str
    files_changed: int


class DiffFile(Record):
    path: str
    status: str
    semantic_summary: dict[str, Any] | None


class PlanItem(Record):
    path: str
    action: Literal["modify", "create"]


class ProjectVcsOutput(ToolOutput):
    action: str
    repository: str
    branch: str | None = None
    ahead: int | None = None
    behind: int | None = None
    files: list[VcsFile] | list[DiffFile] | None = None
    kicad_files_modified: list[str] | None = None
    commits: list[Commit] | None = None
    commit_id: str | None = None
    changed: bool | None = None
    plan: list[PlanItem] | None = None
    plan_revision: str | None = None
    restored: list[str] | None = None
    revisions: dict[str, str | None] | None = None
    remote: str | None = None
    transferred_refs: list[str] | None = None
    stderr_tail: str | None = None


@dataclass
class Repo:
    git: Git
    work: Path  #: the project directory
    prefix: str  #: the project directory, relative to the repository's top, with a slash
    history: bool

    def full(self, relative: str) -> str:
        return self.prefix + relative

    def local(self, full: str) -> str | None:
        return full[len(self.prefix) :] if full.startswith(self.prefix) else None


# Running git


def _redact(text: str, ctx: ToolContext) -> str:
    hidden = _SECRET.sub(lambda m: "***@" if m.group().endswith("@") else "***", text)
    return scrub(hidden, ctx.settings)[-2000:]


def _run(
    git: Git,
    ctx: ToolContext,
    *args: str,
    timeout_s: float = LOCAL_TIMEOUT_S,
    protocols: str = "",
    check: bool = True,
) -> tuple[int, bytes, str]:
    try:
        code, out, err = git.change(*args, timeout_s=timeout_s, protocols=protocols)
    except FileNotFoundError as exc:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            "git is not installed or not on the PATH.",
            reason="git_not_found",
            tool="git",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            f"git {args[0]} did not finish within {timeout_s:g} s.",
            reason="timeout",
            tool="git",
        ) from exc
    if check and code != 0:
        raise _failed(args[0], code, err, ctx)
    return code, out, err


def _failed(command: str, code: int, stderr: str, ctx: ToolContext) -> OkmError:
    tail = _redact(stderr.strip(), ctx)
    if re.search(r"Could not resolve host|unable to access|Connection (refused|timed out)", stderr):
        return OkmError(
            ErrorKind.NETWORK_ERROR,
            f"git {command} could not reach the remote.",
            service="git",
            stderr_tail=tail,
        )
    return OkmError(
        ErrorKind.EXTERNAL_TOOL_FAILED,
        f"git {command} failed (exit code {code}).",
        tool="git",
        exit_code=code,
        stderr_tail=tail,
    )


def _text(data: bytes) -> str:
    return data.decode("utf-8", "replace")


def _split(data: bytes) -> list[str]:
    return [p for p in _text(data).split("\0") if p]


# Repositories


def _open(files: ProjectFiles, args: ProjectVcsInput, ctx: ToolContext) -> Repo | None:
    """The repository, or None when the project is in none (init makes one)."""
    if args.repository == "local_history":
        folder = files.directory / HISTORY_DIR
        git = Git(folder)
        if not folder.is_dir() or _run(git, ctx, "rev-parse", "--git-dir", check=False)[0]:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"{files.name} has no local history: KiCad 10 keeps one in {HISTORY_DIR}.",
                capability="fmt_local_history",
                required_version="10",
            )
        return Repo(git, files.directory, "", history=True)
    git = Git(files.directory)
    code, out, _ = _run(git, ctx, "rev-parse", "--show-prefix", check=False)
    if code != 0:
        return None
    return Repo(git, files.directory, _text(out).strip(), history=False)


def _check_name(value: str | None, field: str) -> str:
    if value is None:
        raise invalid(field, f"{field} is needed for this action.", "missing_field")
    if not _NAME.match(value) or ".." in value or value.endswith((".lock", "/")):
        raise invalid(field, f"{value!r} is not a usable git name.", "bad_name")
    return value


def _resolve_commit(repo: Repo, ctx: ToolContext, commit: str | None, field: str) -> str:
    name = _check_name(commit, field)
    code, out, _ = _run(
        repo.git, ctx, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}", check=False
    )
    if code != 0:
        raise OkmError(ErrorKind.NOT_FOUND, f"There is no commit {name}.", what="commit", name=name)
    return _text(out).strip()


def _relative_files(repo: Repo, raw: list[str] | None) -> list[str] | None:
    if raw is None:
        return None
    out: list[str] = []
    for i, item in enumerate(raw):
        path = (repo.work / item).resolve()
        if not item or Path(item).is_absolute() or not path.is_relative_to(repo.work.resolve()):
            raise invalid(f"files[{i}]", f"{item!r} is not inside the project.", "outside_project")
        out.append(path.relative_to(repo.work.resolve()).as_posix())
    return out


def _pathspecs(repo: Repo, files: list[str] | None) -> list[str]:
    if files is None:
        return [".", *EXCLUDES]
    return [f":(literal){f}" for f in files]


# Actions


async def project_vcs(args: ProjectVcsInput, ctx: ToolContext) -> ProjectVcsOutput:
    action = args.action
    if args.repository == "local_history" and action not in HISTORY:
        raise invalid(
            "action", f"{action} is not possible on KiCad's local history.", "not_for_repository"
        )
    if action in REMOTE:
        require_provider(ctx.settings, "git_remote")
    needs_confirm = action in (*REMOTE, "switch") or (action == "restore" and not args.dry_run)
    if needs_confirm and not args.confirm:
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"{action} needs confirm: true.",
            reason="confirm_required",
            hint="Check what the action does, then repeat it with confirm: true.",
        )
    if action == "clone":
        return _clone(args, ctx)
    if args.project is None:
        raise invalid("project", "project is needed for this action.", "missing_field")
    files = resolve_project(args.project, ctx.settings)
    repo = _open(files, args, ctx)
    out = ProjectVcsOutput(action=action, repository=args.repository)
    if action == "init":
        if repo is None:
            _run(Git(files.directory), ctx, "init", "--quiet")
        out.changed = repo is None
        return out
    if repo is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{files.name} is not in a git repository.",
            what="repository",
            name=str(files.directory),
            hint="Use action init to start one.",
        )
    paths = _relative_files(repo, args.files)
    if action == "status":
        _status(repo, ctx, out)
    elif action == "log":
        out.commits = _log(repo, ctx, paths, args.limit)
    elif action == "diff":
        out.files = _diff(repo, ctx, paths, args.commit)
    elif action == "commit":
        _commit(repo, ctx, args, paths, out)
    elif action == "branch":
        name = _check_name(args.branch, "branch")
        if (
            _run(
                repo.git, ctx, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}", check=False
            )[0]
            == 0
        ):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"The branch {name} exists already.",
                reason="exists",
                paths=[],
            )
        _run(repo.git, ctx, "branch", "--no-track", name)
        out.branch, out.changed = name, True
    elif action == "switch":
        await _switch(repo, ctx, args, files, out)
    elif action == "restore":
        await _restore(repo, ctx, args, paths, out)
    else:
        await _remote(repo, ctx, args, files, out)
    return out


def _status(repo: Repo, ctx: ToolContext, out: ProjectVcsOutput) -> None:
    if repo.history:
        changes = _history_changes(repo, ctx, "HEAD", None)
        out.files = [VcsFile(path=p, state=s) for p, s in changes]
    else:
        _, data, _ = _run(
            repo.git,
            ctx,
            "status",
            "--porcelain=v2",
            "--branch",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--ignore-submodules=dirty",
            "--",
            ".",
        )
        found: list[VcsFile] = []
        for entry in _split(data):
            if entry.startswith("# branch.head "):
                head = entry.removeprefix("# branch.head ")
                out.branch = None if head == "(detached)" else head
            elif entry.startswith("# branch.ab "):
                ahead, behind = entry.split()[2:4]
                out.ahead, out.behind = int(ahead), -int(behind)
            elif entry[:2] in ("1 ", "u ", "? "):
                fields = entry.split(" ", {"1": 8, "u": 10, "?": 1}[entry[0]])
                local = repo.local(fields[-1])
                if local is not None and not local.startswith((".okm/", f"{HISTORY_DIR}/")):
                    found.append(VcsFile(path=local, state=_state(entry[0], fields)))
        out.files = found
        if out.ahead is None:
            out.ahead = out.behind = 0
    out.kicad_files_modified = [
        f.path for f in out.files if f.path.endswith(KICAD_SUFFIXES) and f.state != "untracked"
    ]


def _state(kind: str, fields: list[str]) -> str:
    if kind == "?":
        return "untracked"
    if kind == "u":
        return "conflicted"
    xy = fields[1]
    return "added" if "A" in xy else "deleted" if "D" in xy else "modified"


def _log(repo: Repo, ctx: ToolContext, paths: list[str] | None, limit: int) -> list[Commit]:
    spec = ["."] if paths is None and not repo.history else [f":(literal){p}" for p in paths or []]
    _, data, _ = _run(
        repo.git,
        ctx,
        "log",
        f"--max-count={limit}",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--format=%x1e%H%x1f%an <%ae>%x1f%aI%x1f%B%x1f",
        "--name-only",
        "--",
        *spec,
        check=False,
    )
    commits: list[Commit] = []
    for record in _text(data).split("\x1e")[1:]:
        parts = record.split("\x1f")
        if len(parts) < 5:
            continue
        names = [n for n in parts[4].splitlines() if n.strip()]
        commits.append(
            Commit(
                id=parts[0],
                author=parts[1],
                date=parts[2],
                message=parts[3].strip(),
                files_changed=len(names),
            )
        )
    return commits


def _blob(repo: Repo, ctx: ToolContext, commit: str, relative: str) -> bytes | None:
    code, data, _ = _run(
        repo.git, ctx, "cat-file", "blob", f"{commit}:{repo.full(relative)}", check=False
    )
    return data if code == 0 else None


def _tree(repo: Repo, ctx: ToolContext, commit: str) -> dict[str, str]:
    """Project-relative path -> blob id of every file in a commit."""
    spec = [] if repo.history else ["--", "."]
    _, data, _ = _run(repo.git, ctx, "ls-tree", "-r", "-z", "--full-name", commit, *spec)
    tree: dict[str, str] = {}
    for entry in _split(data):
        meta, _, name = entry.partition("\t")
        mode, kind, blob = meta.split()
        local = repo.local(name)
        if kind == "blob" and mode != "120000" and local and not local.startswith(".okm/"):
            tree[local] = blob
    return tree


def _blob_id(data: bytes, length: int) -> str:
    digest = hashlib.sha1 if length == 40 else hashlib.sha256
    return digest(b"blob %d\0" % len(data) + data).hexdigest()


def _history_changes(
    repo: Repo, ctx: ToolContext, commit: str, paths: list[str] | None
) -> list[tuple[str, str]]:
    """Files whose working copy differs from a history commit, worked out without writing."""
    changes: list[tuple[str, str]] = []
    for path, blob in sorted(_tree(repo, ctx, commit).items()):
        if paths is not None and path not in paths:
            continue
        target = repo.work / path
        if not target.is_file():
            changes.append((path, "deleted"))
        elif _blob_id(target.read_bytes(), len(blob)) != blob:
            changes.append((path, "modified"))
    return changes


def _diff(
    repo: Repo, ctx: ToolContext, paths: list[str] | None, commit: str | None
) -> list[DiffFile]:
    rev = _resolve_commit(repo, ctx, commit or "HEAD", "commit")
    if repo.history:
        changes = _history_changes(repo, ctx, rev, paths)
    else:
        spec = _pathspecs(repo, paths)
        _, data, _ = _run(
            repo.git,
            ctx,
            "diff",
            "--name-status",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            rev,
            "--",
            *spec,
        )
        items = _split(data)
        names = {"A": "added", "D": "deleted", "M": "modified", "T": "modified", "U": "conflicted"}
        changes = [
            (local, names.get(status[0], "modified"))
            for status, name in zip(items[::2], items[1::2], strict=False)
            if (local := repo.local(name)) is not None
        ]
        _, others, _ = _run(
            repo.git,
            ctx,
            "ls-files",
            "-z",
            "--others",
            "--exclude-standard",
            "--full-name",
            "--",
            *spec,
        )
        changes += [(p, "untracked") for n in _split(others) if (p := repo.local(n))]
    result: list[DiffFile] = []
    for path, status in changes:
        summary = None
        if status == "modified" and path.endswith(KICAD_SUFFIXES):
            summary = _semantic(repo, ctx, rev, path)
        result.append(DiffFile(path=path, status=status, semantic_summary=summary))
    return result


def _semantic(repo: Repo, ctx: ToolContext, rev: str, path: str) -> dict[str, Any] | None:
    old, target = _blob(repo, ctx, rev, path), repo.work / path
    if old is None or not target.is_file():
        return None
    try:
        kind = design_diff.detect_kind(old, path)
        diff = design_diff.compare(
            design_diff.read_side(old, path, kind, 0.001),
            design_diff.read_side(target.read_bytes(), path, kind, 0.001),
        )
    except OkmError as exc:
        ctx.warn("semantic_diff_failed", f"{path}: {exc.message}")
        return None
    return {
        "summary": diff.summary,
        "changes": diff.changes[:20],
        "truncated": len(diff.changes) > 20,
    }


def _commit(
    repo: Repo,
    ctx: ToolContext,
    args: ProjectVcsInput,
    paths: list[str] | None,
    out: ProjectVcsOutput,
) -> None:
    if args.message is None:
        raise invalid("message", "A commit needs a message.", "missing_field")
    if len(args.message.encode()) > MAX_MESSAGE_BYTES:
        raise invalid("message", "The message is longer than 8 KiB.", "too_long")
    spec = _pathspecs(repo, paths)
    _run(repo.git, ctx, "add", "--all", "--", *spec)
    _, staged, _ = _run(repo.git, ctx, "diff", "--cached", "--name-only", "-z", "--", *spec)
    names = _split(staged)
    out.changed = bool(names)
    if names:
        identity: list[str] = []
        if args.author is not None:
            author = args.author
            identity = ["-c", f"user.name={author.name}", "-c", f"user.email={author.email}"]
        literal = [f":(top,literal){n}" for n in names]
        _run(
            repo.git,
            ctx,
            *identity,
            "commit",
            "--quiet",
            "-m",
            args.message,
            "--only",
            "--",
            *literal,
        )
    out.commit_id = (
        _text(
            _run(repo.git, ctx, "rev-parse", "--verify", "--quiet", "HEAD", check=False)[1]
        ).strip()
        or None
    )


async def _switch(
    repo: Repo, ctx: ToolContext, args: ProjectVcsInput, files: ProjectFiles, out: ProjectVcsOutput
) -> None:
    name = _check_name(args.branch, "branch")
    if _run(repo.git, ctx, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}", check=False)[
        0
    ]:
        raise OkmError(ErrorKind.NOT_FOUND, f"There is no branch {name}.", what="branch", name=name)
    _, dirty, _ = _run(repo.git, ctx, "status", "--porcelain", "-z", "--untracked-files=no")
    if dirty and not args.discard_changes:
        raise OkmError(
            ErrorKind.CONFLICT,
            "The working tree has uncommitted changes.",
            reason="uncommitted_changes",
            hint="Commit them first, or repeat with discard_changes: true.",
            paths=[e[3:] for e in _split(dirty)],
        )
    _, moving, _ = _run(repo.git, ctx, "diff", "--name-only", "-z", "HEAD", name)
    top = Path(_text(_run(repo.git, ctx, "rev-parse", "--show-toplevel")[1]).strip())
    await refuse_open(ctx, [top / n for n in _split(moving)])
    switch = ["switch", "--quiet", *(["--discard-changes"] if args.discard_changes else []), name]
    _run(repo.git, ctx, *switch)
    out.branch, out.changed = name, True
    out.commit_id = _text(_run(repo.git, ctx, "rev-parse", "HEAD")[1]).strip()


async def _restore(
    repo: Repo,
    ctx: ToolContext,
    args: ProjectVcsInput,
    paths: list[str] | None,
    out: ProjectVcsOutput,
) -> None:
    commit = _resolve_commit(repo, ctx, args.commit, "commit")
    tree = _tree(repo, ctx, commit)
    if args.restore_scope == "files":
        if not paths:
            raise invalid("files", "restore_scope files needs files.", "missing_field")
        if missing := [p for p in paths if p not in tree]:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{missing[0]} is not in commit {commit[:12]}.",
                what="file",
                name=missing[0],
            )
        tree = {p: tree[p] for p in paths}
    plan: list[PlanItem] = []
    revisions: dict[str, str] = {}
    for path, blob in sorted(tree.items()):
        target = repo.work / path
        if target.is_file() and _blob_id(target.read_bytes(), len(blob)) == blob:
            continue
        plan.append(PlanItem(path=path, action="modify" if target.exists() else "create"))
        revisions[path] = current_revision(target) or "-"
    inputs = {"commit": commit, "repository": args.repository, "files": paths}
    revision = plan_revision("project_vcs", inputs, revisions, [p.model_dump() for p in plan])
    out.plan, out.plan_revision, out.commit_id = plan, revision, commit
    check_plan(args.dry_run, args.expected_plan_revision, revision)
    if args.dry_run or not plan:
        out.changed = False
        out.restored = [] if not args.dry_run else None
        return
    targets = [repo.work / p.path for p in plan]
    await refuse_open(ctx, targets)
    changes: list[FileChange] = []
    for item, target in zip(plan, targets, strict=True):
        data = _blob(repo, ctx, commit, item.path)
        assert data is not None
        changes.append(FileChange(target, current_revision(target), data))
    written = write_files(ctx, repo.work, changes, f"project_vcs restore {commit[:12]}")
    out.changed = True
    out.restored = [p.path for p in plan]
    out.revisions = {
        Path(path).relative_to(repo.work.resolve()).as_posix(): rev for path, rev in written.items()
    }


# Remote actions


def _check_url(url: str | None) -> str:
    if url is None:
        raise invalid("url", "clone needs a url.", "missing_field")
    parts = urlsplit(url)
    if parts.scheme not in ("https", "ssh") or not parts.hostname:
        raise invalid("url", "Only https:// and ssh:// URLs can be cloned.", "unsupported_scheme")
    if parts.password is not None or (parts.scheme == "https" and parts.username is not None):
        raise invalid(
            "url",
            "The URL holds credentials. Use git's credential helper instead.",
            "credentials_in_url",
        )
    return url


def _clone(args: ProjectVcsInput, ctx: ToolContext) -> ProjectVcsOutput:
    url = _check_url(args.url)
    if args.clone_to is None:
        raise invalid("clone_to", "clone needs clone_to.", "missing_field")
    target = resolve_path(args.clone_to, ctx.settings)
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise OkmError(
            ErrorKind.CONFLICT, f"{target} exists already.", reason="exists", paths=[str(target)]
        )
    if not target.parent.is_dir():
        raise invalid("clone_to", "The parent folder of clone_to does not exist.", "no_parent")
    _, _, err = _run(
        Git(target.parent),
        ctx,
        "clone",
        "--quiet",
        "--no-recurse-submodules",
        "--",
        url,
        str(target),
        timeout_s=REMOTE_TIMEOUT_S,
        protocols="https:ssh",
    )
    _, refs, _ = _run(Git(target), ctx, "for-each-ref", "--format=%(refname)")
    head = _run(Git(target), ctx, "rev-parse", "--verify", "--quiet", "HEAD", check=False)[1]
    return ProjectVcsOutput(
        action="clone",
        repository="project",
        remote="origin",
        transferred_refs=_text(refs).split(),
        commit_id=_text(head).strip() or None,
        changed=True,
        stderr_tail=_redact(err, ctx) or None,
    )


def _check_remote(repo: Repo, ctx: ToolContext, remote: str) -> None:
    """Refuse a remote that is not https, ssh, or a repository inside the allowed roots.

    Its URLs come from the repository's own configuration, which is untrusted. Both the fetch
    and the push URLs are checked, after git has applied its insteadOf rewriting.
    """
    urls: list[str] = []
    for push in (False, True):
        option = ["--push"] if push else []
        _, data, _ = _run(repo.git, ctx, "remote", "get-url", "--all", *option, remote)
        urls += _text(data).splitlines()
    for url in dict.fromkeys(u.strip() for u in urls if u.strip()):
        local = _local_path(url)
        if local is None:
            continue
        folder = Path(os.path.realpath(repo.work / local))
        roots = [Path(os.path.realpath(r)) for r in ctx.settings.allowed_roots]
        if not any(folder.is_relative_to(r) for r in roots):
            raise OkmError(
                ErrorKind.NOT_PERMITTED,
                f"The remote {remote} is a repository outside the folders this server may use.",
                reason="remote_outside_allowed_roots",
                hint="Use a remote inside the allowed roots, or an https:// or ssh:// remote.",
                path=str(folder),
            )


def _local_path(url: str) -> str | None:
    """The path of a local remote; None for https and ssh. Anything else is refused."""
    parts = urlsplit(url)
    if "::" in url.split("/", 1)[0] or (parts.scheme and parts.scheme not in _SCHEMES):
        if not re.match(r"[A-Za-z]:[\\/]", url):  # a Windows drive is a path
            raise OkmError(
                ErrorKind.NOT_PERMITTED,
                "Only https, ssh and local remotes can be used.",
                reason="transport_not_allowed",
                transport=parts.scheme or url.split("::", 1)[0],
            )
        return url
    if parts.scheme == "file":
        return unquote(parts.path)
    if parts.scheme in ("https", "ssh"):
        return None
    # git's scp-like form: [user@]host:path, with no slash before the colon.
    head = url.split("/", 1)[0]
    return None if ":" in head and not re.match(r"[A-Za-z]:\Z", head) else url


async def _remote(
    repo: Repo, ctx: ToolContext, args: ProjectVcsInput, files: ProjectFiles, out: ProjectVcsOutput
) -> None:
    remote = _check_name(args.remote, "remote")
    if _run(repo.git, ctx, "remote", "get-url", remote, check=False)[0] != 0:
        raise OkmError(
            ErrorKind.NOT_FOUND, f"There is no remote {remote}.", what="remote", name=remote
        )
    _check_remote(repo, ctx, remote)
    out.remote = remote
    # Local paths count as remotes too: they reach no network. _check_remote limits them.
    protocols = "https:ssh:file"
    if args.action == "push":
        code, data, err = _run(
            repo.git,
            ctx,
            "push",
            "--porcelain",
            "--receive-pack=git-receive-pack",
            remote,
            "HEAD",
            timeout_s=REMOTE_TIMEOUT_S,
            protocols=protocols,
            check=False,
        )
        if code != 0:
            raise _failed("push", code, err, ctx)
        out.transferred_refs = [
            line.split("\t")[1].split(":")[-1]
            for line in _text(data).splitlines()
            if line.count("\t") >= 2
        ]
        out.changed = any(
            not line.startswith("=") for line in _text(data).splitlines() if "\t" in line
        )
    else:
        await refuse_open(ctx, [], project=files)
        before = _text(_run(repo.git, ctx, "rev-parse", "HEAD")[1]).strip()
        branch = _text(_run(repo.git, ctx, "branch", "--show-current")[1]).strip()
        if not branch:
            raise invalid(
                "action",
                "No branch is checked out, so there is nothing to pull into.",
                "detached_head",
            )
        code, _, err = _run(
            repo.git,
            ctx,
            "pull",
            "--upload-pack=git-upload-pack",
            "--no-rebase",
            "--no-edit",
            "--quiet",
            remote,
            branch,
            timeout_s=REMOTE_TIMEOUT_S,
            protocols=protocols,
            check=False,
        )
        if code != 0:
            _, conflicted, _ = _run(
                repo.git, ctx, "diff", "--name-only", "-z", "--diff-filter=U", check=False
            )
            names = _split(conflicted)
            if names:
                _run(repo.git, ctx, "merge", "--abort", check=False)
                raise OkmError(
                    ErrorKind.CONFLICT,
                    "The pull ran into merge conflicts, so it was undone.",
                    reason="merge_conflict",
                    paths=names,
                )
            raise _failed("pull", code, err, ctx)
        out.commit_id = _text(_run(repo.git, ctx, "rev-parse", "HEAD")[1]).strip()
        out.changed = out.commit_id != before
        out.transferred_refs = []
    out.stderr_tail = _redact(err, ctx) or None
