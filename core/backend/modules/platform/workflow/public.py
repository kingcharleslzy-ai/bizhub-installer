"""Public workflow activation surface."""

MODULE_ID = "platform.workflow"


def module_is_enabled() -> bool:
    from backend.architecture.platform_module_public import module_is_enabled as _enabled

    return _enabled(MODULE_ID)


def job_factory() -> None:
    return None


def registered_tool_ids() -> tuple[str, ...]:
    return ()


def __getattr__(name: str):
    if name in {
        "abandon_stale_workflow_runs",
        "attach_workflow_artifact",
        "ensure_workflow_definition",
        "finish_workflow_run",
        "link_workflow_business_entity",
        "record_workflow_step",
        "start_workflow_run",
        "summarize_workflow_runs",
        "workflow_run_to_dict",
        "get_workflow_run",
        "list_workflow_runs",
        "WorkflowLedgerUnavailable",
    }:
        from . import workflow_ledger_service as _workflow_ledger_service

        return getattr(_workflow_ledger_service, name)
    raise AttributeError(name)


def task_store():
    from . import tasks

    return tasks


__all__ = [
    "MODULE_ID", "module_is_enabled", "task_store",
    "abandon_stale_workflow_runs", "attach_workflow_artifact", "ensure_workflow_definition",
    "finish_workflow_run", "link_workflow_business_entity", "record_workflow_step",
    "start_workflow_run", "summarize_workflow_runs", "workflow_run_to_dict",
    "get_workflow_run", "list_workflow_runs", "WorkflowLedgerUnavailable",
]


# Read-only symbols resolvable through "platform.workflow.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()
