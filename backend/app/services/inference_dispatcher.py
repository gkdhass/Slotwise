"""Inference dispatch interface for Phase 4-2.

Phase 4 never fabricates a prediction. The preprocessing worker hands off through
this interface; the default implementation is a no-op and Phase 6 provides a
real dispatcher.
"""

from __future__ import annotations

from typing import Protocol


class InferenceDispatcher(Protocol):
    def dispatch(self, event_id: str) -> None:
        """Schedule inference for a preprocessed event. Must not block."""


class NoOpInferenceDispatcher:
    def dispatch(self, event_id: str) -> None:  # noqa: ARG002
        return None


default_dispatcher = NoOpInferenceDispatcher()
