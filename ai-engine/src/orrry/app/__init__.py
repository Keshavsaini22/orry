"""Application entrypoints: operator CLI, job scheduling service, and orchestrator."""

from orrry.app.cli import (
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_PERSISTENCE_ERROR,
    EXIT_RUNTIME_ERROR,
    EXIT_VALIDATION_ERROR,
    build_cli_parser,
    main,
)
from orrry.app.job_service import JobService
from orrry.app.process_control import (
    ContainmentCapabilities,
    detect_containment_capabilities,
    validate_containment_for_unattended_recovery,
)
from orrry.app.run_orchestrator import RunOrchestrator, convert_sigterm_to_interrupt
from orrry.app.worker import WorkerAttemptContext, WorkerLeaseWatchdog, run_worker_attempt
from orrry.app.worker_supervisor import SupervisorTickSummary, WorkerSupervisor

__all__ = [
    "ContainmentCapabilities",
    "EXIT_INTERRUPTED",
    "EXIT_OK",
    "EXIT_PERSISTENCE_ERROR",
    "EXIT_RUNTIME_ERROR",
    "EXIT_VALIDATION_ERROR",
    "JobService",
    "RunOrchestrator",
    "SupervisorTickSummary",
    "WorkerAttemptContext",
    "WorkerLeaseWatchdog",
    "WorkerSupervisor",
    "build_cli_parser",
    "convert_sigterm_to_interrupt",
    "detect_containment_capabilities",
    "main",
    "run_worker_attempt",
    "validate_containment_for_unattended_recovery",
]
