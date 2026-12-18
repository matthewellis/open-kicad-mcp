# SPDX-License-Identifier: Apache-2.0
"""KiCad adapter layer.

Every interaction with KiCad goes through this package:

- ``discovery``: locating KiCad installations and ``kicad-cli``.
- ``sexpr``: KiCad S-expression file reading and writing, with lossless round-trip.
- ``formats``: the file-format version table (KiCad 9 / 10 / 11).
- ``documents``: new, empty KiCad documents.
- ``safety``: atomic writes, locks, backups and the multi-file journal.
- ``ipc``: the KiCad IPC API via kicad-python, with runtime capability probing.
- ``cli``: a ``kicad-cli`` runner for ERC/DRC/exports.
- ``capabilities``: the merged CLI, IPC and file-format capability view.
- ``sandbox``: a private KiCad for tests and the harness.

Tool modules never call KiCad directly.
"""
