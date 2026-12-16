"""Application entrypoints: operator CLI and run lifecycle orchestrator."""

from orrry.app.cli import (
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_PERSISTENCE_ERROR,
    EXIT_RUNTIME_ERROR,
    EXIT_VALIDATION_ERROR,
    build_cli_parser,
    main,
)
from orrry.app.run_orchestrator import RunOrchestrator, convert_sigterm_to_interrupt

__all__ = [
    "EXIT_INTERRUPTED",
    "EXIT_OK",
    "EXIT_PERSISTENCE_ERROR",
    "EXIT_RUNTIME_ERROR",
    "EXIT_VALIDATION_ERROR",
    "RunOrchestrator",
    "build_cli_parser",
    "convert_sigterm_to_interrupt",
    "main",
]
