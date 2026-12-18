# SPDX-License-Identifier: Apache-2.0
"""Network services, each switched off until the user enables it, and the local parts catalogue.

- ``gate``: refuses a service that is off, before any request.
- ``http``: the only code here that opens a connection.
- ``values`` and ``packages``: what part descriptions and package names say.
- ``catalogue``: the SQLite parts catalogue.
- ``feed``: builds the catalogue from a published database.
"""
