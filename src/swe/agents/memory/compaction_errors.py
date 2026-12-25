# -*- coding: utf-8 -*-
"""Errors that must stop the current turn rather than trigger a replay."""


class CompactionRecoveryError(RuntimeError):
    """Continuing could overwrite published conversation history."""


class CompactionContextOverflow(RuntimeError):
    """The effective input still exceeds the selected model's window."""
