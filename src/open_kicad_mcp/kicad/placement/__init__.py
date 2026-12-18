# SPDX-License-Identifier: Apache-2.0
"""Judging and planning where footprints go. Nothing here changes a board.

``parts`` reads footprints as :class:`~.parts.Part`, also at positions they do not have yet. The
other modules hold one algorithm each: scoring, the ratsnest, the planners and the BGA fanout.
"""
