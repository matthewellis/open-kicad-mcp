# SPDX-License-Identifier: Apache-2.0
"""The local git, run with an explicit argument list and an environment that the repository's
own configuration cannot turn into running other programs."""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

# A repository's own configuration can name programs for git to run. These switch them off.
_SAFE = ("-c", "core.fsmonitor=false", "-c", "log.showSignature=false", "--no-pager")
TIMEOUT_S = 10
#: Settings that name a program or turn one on, and what replaces a repository's own value:
#: the user's own value when they have one, else this. None marks a list (credential helpers).
#: ``remote.*.uploadpack`` and ``receivepack`` cannot be replaced this way (the first value
#: wins), so the commands that use them name the program on their command line instead.
_PROGRAMS: tuple[tuple[re.Pattern[str], str | None], ...] = tuple(
    (re.compile(pattern), value)
    for pattern, value in (
        (r"filter\..+\.(clean|smudge|process)", ""),
        (r"filter\..+\.required", "false"),
        (r"core\.sshcommand", "ssh"),
        (r"core\.(askpass|gitproxy|fsmonitor)", ""),
        (r"gpg\.(openpgp\.)?program", "gpg"),
        (r"gpg\.x509\.program", "gpgsm"),
        (r"gpg\.ssh\.program", "ssh-keygen"),
        (r"gpg\.ssh\.defaultkeycommand", ""),
        (r"(commit|tag|push)\.gpgsign", "false"),
        (r"diff\.external|diff\..+\.(textconv|command)", ""),
        (r"merge\..+\.driver", "false"),
        (r"credential\.(.+\.)?helper", None),
    )
)


class Git:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.program = shutil.which("git")
        self._answers: dict[tuple[str, ...], str | None] = {}

    @property
    def available(self) -> bool:
        return self.program is not None

    def run(self, *args: str) -> str | None:
        """The output of a git command, or None when git is missing or the command fails."""
        if self.program is None:
            return None
        if args not in self._answers:
            self._answers[args] = self._ask(self.program, args)
        return self._answers[args]

    def read(self, *args: str, timeout_s: float = TIMEOUT_S) -> tuple[int, bytes]:
        """The exit code and the exact output of a git command that only reads git's storage.

        Not for ``status``, which needs ``run`` to switch off the repository's filters. Raises
        ``FileNotFoundError`` without git, and ``subprocess.TimeoutExpired``.
        """
        if self.program is None:
            raise FileNotFoundError("git")
        done = self._start(self.program, args, self._environment(), timeout_s)
        return done.returncode, done.stdout

    def change(
        self, *args: str, timeout_s: float = TIMEOUT_S, protocols: str = ""
    ) -> tuple[int, bytes, str]:
        """Exit code, output and error text of a git command that may write, such as ``commit``.

        Hooks are off, and every program that the repository's own configuration names is
        replaced (see ``_PROGRAMS``). ``protocols`` lists the transports that a remote command
        may use (``GIT_ALLOW_PROTOCOL``); none by default. Raises ``FileNotFoundError`` without
        git, and ``subprocess.TimeoutExpired``.
        """
        if self.program is None:
            raise FileNotFoundError("git")
        env = self._environment() | {"GIT_ALLOW_PROTOCOL": protocols, "GIT_EDITOR": "true"}
        _override(env, self._overrides(self.program, env) or [])
        switches = ("-c", f"core.hooksPath={_no_hooks()}")
        done = self._start(self.program, (*switches, *args), env, timeout_s)
        return done.returncode, done.stdout, done.stderr.decode("utf-8", "replace")

    @staticmethod
    def _environment() -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env |= {"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
        # A partial clone would fetch what it lacks, through a program or address of its choice.
        return env | {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}

    def _ask(self, program: str, args: tuple[str, ...]) -> str | None:
        env = self._environment()
        if args[0] == "status":
            overrides = self._overrides(program, env)
            if overrides is None:
                return None
            _override(env, overrides)
            # A submodule has a configuration of its own, so git must not look inside.
            args = (*args, "--ignore-submodules=dirty")
        return self._text(program, args, env)

    def _overrides(self, program: str, env: dict[str, str]) -> list[tuple[str, str]] | None:
        """Replacements for the programs that the repository's own configuration names.

        The user's own setting (system or global), such as git-lfs, is kept; otherwise a
        harmless value is used. None when git cannot list the configuration.
        """
        listing = self._text(program, ("config", "--list", "--show-scope", "--includes", "-z"), env)
        if listing is None:
            return None
        words = listing.split("\0")
        own: dict[str, list[str]] = {}
        theirs: list[str] = []
        for scope, entry in zip(words[::2], words[1::2], strict=False):
            name, _, value = entry.partition("\n")
            if scope in ("system", "global"):
                own.setdefault(name, []).append(value)
            elif scope in ("local", "worktree") and name not in theirs:
                theirs.append(name)
        out: list[tuple[str, str]] = []
        for name in theirs:
            found = next(((v,) for pattern, v in _PROGRAMS if pattern.fullmatch(name)), None)
            if found is None:
                continue
            safe = found[0]
            if safe is None:  # a list: empty it, then put back the user's own entries
                out += [(name, ""), *((name, v) for v in own.get(name, []))]
            else:
                out.append((name, own[name][-1] if name in own else safe))
        return out

    def _text(self, program: str, args: tuple[str, ...], env: dict[str, str]) -> str | None:
        try:
            done = self._start(program, args, env, TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return done.stdout.decode("utf-8", "replace").strip() if done.returncode == 0 else None

    def _start(
        self, program: str, args: tuple[str, ...], env: dict[str, str], timeout_s: float
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [program, *_SAFE, *args],
            cwd=self.folder,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )


def _override(env: dict[str, str], values: list[tuple[str, str]]) -> None:
    """Set configuration values above every configuration file."""
    env["GIT_CONFIG_COUNT"] = str(len(values))
    for i, (name, value) in enumerate(values):
        env |= {f"GIT_CONFIG_KEY_{i}": name, f"GIT_CONFIG_VALUE_{i}": value}


@functools.cache
def _no_hooks() -> str:
    """A hooks folder with nothing in it."""
    return os.devnull if os.name != "nt" else tempfile.mkdtemp(prefix="okm-nohooks-")
