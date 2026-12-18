# SPDX-License-Identifier: Apache-2.0
"""Every network service is opt-in: check here before the first request."""

from __future__ import annotations

from ..errors import ErrorKind, OkmError
from ..settings import Settings, provider_variable

LABELS = {
    "jlcpcb": "The JLCPCB catalogue download",
    "lcsc": "The LCSC lookup",
    "parts_registry": "The parts registry",
    "digikey": "Digi-Key",
    "git_remote": "Talking to git remotes (clone, pull and push)",
    "pcm": "KiCad's plugin and content manager",
}


def require_provider(settings: Settings, name: str) -> None:
    if name not in settings.providers:
        key = provider_variable(name)
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"{LABELS.get(name, name)} uses the network and is switched off.",
            reason="provider_disabled",
            hint=f"Set {key}=1 and restart the server to allow it.",
            config_key=key,
        )


def require_credentials(settings: Settings, *names: str, what: str) -> list[str]:
    """The values of the named credentials, refused before any request if one is unset."""
    missing = [name for name in names if not settings.credentials.get(name)]
    if missing:
        raise OkmError(
            ErrorKind.CREDENTIALS_MISSING,
            f"{what} needs {', '.join(missing)} in the server's environment.",
            reason="missing",
            hint="Set them in the environment that starts the server, then restart it.",
            missing=missing,
        )
    return [settings.credentials[name] for name in names]


def scrub(text: str, settings: Settings) -> str:
    """Remove credential values from text that a person or a client may see."""
    for value in sorted(settings.credentials.values(), key=len, reverse=True):
        text = text.replace(value, "***")
    return text
