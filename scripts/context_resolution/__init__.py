"""Local, deterministic context selection and safe materialization."""

from .resolver import ContextResolutionError, ContextResult, resolve_context

__all__ = ["ContextResolutionError", "ContextResult", "resolve_context"]
