# SPDX-License-Identifier: Apache-2.0
"""Files embedded in a board, schematic, symbol or footprint (A-INV-PRJ-05).

KiCad does not document the layout. It was learnt from files that kicad-cli 9.0.6 and 10.0.6
wrote, and from which files they accept::

    (embedded_files
        (file
            (name "part.step")
            (type model)
            (data |<base64 of a zstd frame, broken into lines>|)
            (checksum "<32 hexadecimal digits>")))

KiCad drops a file whose checksum is wrong, and KiCad 10 then refuses a whole footprint library.
``sch upgrade`` of kicad-cli 10.0.6 loses the section of a schematic.

Documents may come from anyone, so names, sizes and counts are not trusted.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

import mmh3
import zstandard

from ..errors import ErrorKind, OkmError
from .safety import atomic_write
from .sexpr import Node, build, parse, quote

FileKind = Literal["font", "datasheet", "model", "worksheet", "other"]
KINDS: tuple[FileKind, ...] = get_args(FileKind)
URI = "kicad-embed://"

MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_FILES = 1000
_MAX_WINDOW = 128 * 1024 * 1024
_LINE = 76


@dataclass(frozen=True)
class EmbeddedFile:
    name: str
    kind: str
    packed: str  # base64 of the zstd frame, without line breaks
    checksum: str


def pack(name: str, kind: FileKind, data: bytes) -> EmbeddedFile:
    """A new entry for ``data``."""
    check_name(name)
    if len(data) > MAX_FILE_BYTES:
        raise _too_large(name)
    packed = base64.b64encode(zstandard.compress(data)).decode("ascii")
    return EmbeddedFile(name, kind, packed, checksum(data))


def unpack(file: EmbeddedFile, *, limit: int = MAX_FILE_BYTES) -> bytes:
    """The content, which is never larger than ``limit`` and fits its checksum."""
    if len(file.packed) > 2 * limit + 1024:  # base64 adds a third, and zstd next to nothing
        raise _too_large(file.name)
    try:
        raw = base64.b64decode(file.packed, validate=True)
        decoder = zstandard.ZstdDecompressor(max_window_size=_MAX_WINDOW)
        with decoder.stream_reader(raw) as stream:
            data = stream.read(limit + 1)
    except (binascii.Error, zstandard.ZstdError) as exc:
        raise _invalid(file.name, "cannot be unpacked", "corrupt_data") from exc
    if len(data) > limit:
        raise _too_large(file.name)
    if checksum(data) != file.checksum.upper():
        raise _invalid(file.name, "does not fit its checksum", "checksum_mismatch")
    return data


def unpack_all(files: Iterable[EmbeddedFile]) -> Iterator[tuple[EmbeddedFile, bytes]]:
    """Every content in turn, with a limit on the sum of their sizes."""
    left = MAX_TOTAL_BYTES
    for file in files:
        data = unpack(file, limit=min(left, MAX_FILE_BYTES))
        left -= len(data)
        yield file, data


def entries(root: Node) -> Iterator[EmbeddedFile]:
    """The entries of a whole document, also those inside its symbols and footprints."""
    for section in root.walk():
        if section.head == "embedded_files":
            yield from map(_read_entry, section.find_all("file"))


def check_document(data: bytes, name: str) -> None:
    """Refuse a document with a damaged embedded file.

    KiCad 10.0.6 drops such a file from a schematic, refuses a library and hangs on a board. What
    is only too large for this server is left to KiCad, and so is a document that does not parse.
    """
    if b"embedded_files" not in data:
        return
    try:
        root = parse(data).root
    except OkmError:
        return
    for file in entries(root):
        try:
            unpack(file)
        except OkmError as exc:
            if exc.reason in {"checksum_mismatch", "corrupt_data"}:
                exc.message = f"{name}: {exc.message}"
                exc.hint = "Remove or replace the file with manage_embedded_files."
                exc.fields["document"] = name
                raise


# The section ------------------------------------------------------------------------------------


def read(owner: Node) -> list[EmbeddedFile]:
    """The entries of a document, symbol or footprint. Their contents are not unpacked yet."""
    section = owner.find("embedded_files")
    nodes = [] if section is None else list(section.find_all("file"))
    if len(nodes) > MAX_FILES:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The document has more than {MAX_FILES} embedded files.",
            reason="too_many_files",
            count=len(nodes),
        )
    return [_read_entry(node) for node in nodes]


def _read_entry(node: Node) -> EmbeddedFile:
    data = node.find("data")
    atoms = [] if data is None else data.atoms()
    return EmbeddedFile(
        name=node.value_of("name") or "",
        kind=node.value_of("type") or "other",
        packed="".join(atom.raw for atom in atoms).strip("|"),
        checksum=node.value_of("checksum") or "",
    )


def find(owner: Node, name: str) -> EmbeddedFile:
    found = next((f for f in read(owner) if f.name == name), None)
    if found is None:
        raise OkmError(
            ErrorKind.NOT_FOUND, f"No embedded file is named {name}.", what="name", name=name
        )
    return found


def add(owner: Node, file: EmbeddedFile, *, replace: bool = False) -> None:
    """Add an entry. An entry of the same name is a conflict unless it may be replaced."""
    check_name(file.name)
    # Both stand in the file without quotes, and an entry that was read may hold anything.
    if file.kind not in KINDS:
        raise _invalid(file.name, "has a type that KiCad does not know", "unknown_kind")
    if not re.fullmatch(r"[A-Za-z0-9+/]*={0,2}", file.packed):
        raise _invalid(file.name, "is not base64 text", "corrupt_data")
    present = read(owner)
    if any(f.name == file.name for f in present):
        if not replace:
            raise OkmError(
                ErrorKind.CONFLICT,
                f"A file named {file.name} is already embedded.",
                reason="name_exists",
                name=file.name,
            )
        remove(owner, file.name)
    elif len(present) >= MAX_FILES:
        raise _invalid(file.name, f"would be one more than {MAX_FILES} files", "too_many_files")
    section = owner.find("embedded_files")
    if section is None:
        section = build("embedded_files")
        fonts, model = owner.find("embedded_fonts"), owner.find("model")
        if fonts is not None:
            owner.insert_after(fonts, section)
        elif model is not None:
            owner.insert_before(model, section)
        else:
            owner.append(section)
    margin = "\n" + "\t" * (_depth(section) + 2)
    lines = (file.packed[i : i + _LINE] for i in range(0, len(file.packed), _LINE))
    # Parsed, so that the tree has the same tokens, one for each line, as when it is read back.
    entry = parse(
        f"(file{margin}(name {quote(file.name)}){margin}(type {file.kind})"
        f"{margin}(data |{(margin + chr(9)).join(lines)}|)"
        f"{margin}(checksum {quote(file.checksum)}){margin[:-1]})"
    )
    section.append(entry.root)


def remove(owner: Node, name: str) -> None:
    """Remove every entry of that name, and the section when it becomes empty."""
    find(owner, name)
    section = owner.find("embedded_files")
    assert section is not None
    for node in list(section.find_all("file")):
        if node.value_of("name") == name:
            section.remove(node)
    if section.find("file") is None:
        owner.remove(section)


def _depth(node: Node) -> int:
    depth = 0
    while node.parent is not None:
        node, depth = node.parent, depth + 1
    return depth


# Files on disk ----------------------------------------------------------------------------------


def extract(file: EmbeddedFile, folder: Path, name: str | None = None) -> Path:
    """Write the content to a new file directly inside ``folder``. Nothing is overwritten.

    ``name`` is the caller's choice; without it the embedded name is used, if it is a plain one.
    """
    target = folder / check_name(file.name if name is None else name)
    data = unpack(file)
    # A symbolic link would lead the write elsewhere, also one whose target does not exist.
    if target.is_symlink() or target.exists():
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{target.name} exists, so nothing was written.",
            reason="target_exists",
            paths=[str(target)],
        )
    atomic_write(target, data, must_not_exist=True)
    return target


def check_name(name: str) -> str:
    """A name that is one plain file name on every system."""
    if (
        not 1 <= len(name.encode("utf-8", "surrogatepass")) <= 255
        or name != name.strip()
        or name.endswith(".")
        or re.search(r'[<>:"/\\|?*\x00-\x1f\x7f\ud800-\udfff]', name)
        or re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", name)
    ):
        raise _invalid(name, "is not a plain file name", "unsafe_name")
    return name


def _invalid(name: str, problem: str, reason: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"The embedded file {name[:100]!r} {problem}.",
        reason=reason,
        name=name[:300],
    )


def _too_large(name: str) -> OkmError:
    return _invalid(name, "is larger than this server unpacks or embeds", "too_large")


# Checksum ---------------------------------------------------------------------------------------

_SEED = 0xABBA2345
_MASK = (1 << 64) - 1
_FACTORS = (0xFF51AFD7ED558CCD, 0xC4CEB9FE1A85EC53)


def checksum(data: bytes) -> str:
    """KiCad's checksum: MurmurHash3 (x64, 128 bits) with a seed and padding of its own.

    The seed was solved from checksums that KiCad wrote. Data that does not fill its last
    16-byte block is padded with zeros to the next multiple of four and hashed with that length.
    When the padding completes the block, KiCad leaves the whole block out and only counts it.
    """
    rest = len(data) % 16
    if rest < 12:
        high, low = _hash(data + bytes(-rest % 4 or 4) if rest else data)
    else:
        blocks = len(data) - rest
        high, low = _finish(*_unfinish(*_hash(data[:blocks]), blocks), blocks + 16)
    return f"{high:016X}{low:016X}"


def _hash(data: bytes) -> tuple[int, int]:
    return mmh3.hash64(data, seed=_SEED, x64arch=True, signed=False)


def _finish(high: int, low: int, length: int) -> tuple[int, int]:
    """MurmurHash3's last step, from its state after the blocks."""
    high, low = _sums(high ^ length, low ^ length)
    return _sums(_mix(high), _mix(low))


def _unfinish(high: int, low: int, length: int) -> tuple[int, int]:
    high, low = _differences(high, low)
    high, low = _differences(_unmix(high), _unmix(low))
    return high ^ length, low ^ length


def _sums(high: int, low: int) -> tuple[int, int]:
    high = (high + low) & _MASK
    return high, (low + high) & _MASK


def _differences(high: int, low: int) -> tuple[int, int]:
    low = (low - high) & _MASK
    return (high - low) & _MASK, low


def _mix(value: int) -> int:
    for factor in _FACTORS:
        value = (value ^ value >> 33) * factor & _MASK
    return value ^ value >> 33


def _unmix(value: int) -> int:
    for factor in reversed(_FACTORS):
        value = (value ^ value >> 33) * pow(factor, -1, 1 << 64) & _MASK
    return value ^ value >> 33
