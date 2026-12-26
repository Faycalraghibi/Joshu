"""
Custom exceptions for the Agent Definition Loader.

Defines exception classes raised when parsing or validating agent definitions.
"""

from __future__ import annotations


class AgentError(Exception):
    """Base exception for all agent-related errors."""

    pass


class AgentValidationError(AgentError):
    """
    Raised when agent definition validation fails.

    This occurs when an AgentDefinition has missing required fields,
    invalid field values, or fails other validation constraints.
    """

    pass
