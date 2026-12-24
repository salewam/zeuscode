"""Public collaboration entry point; all task modes share one controller."""

from . import recovery_runtime, team_recovery


async def collaborate(
    client, topic: str, local_key: str, peer_key: str, planner=None, *,
    allow_external: bool = False, context: str = "", constraints: tuple[str, ...] = (),
    task_id: str = "", revision: int = 0, output_format: str = "text",
    checks: tuple[team_recovery.Check, ...] = (), deadline: float | None = None,
    calls_used: int = 0, max_calls: int = 8, timeout: float = 600,
    check=None, participation: str = "joint",
) -> team_recovery.Result:
    return await recovery_runtime.recover(
        client, topic, local_key=local_key, peer_key=peer_key, planner=planner,
        allow_external=allow_external, context=context, constraints=constraints,
        task_id=task_id, revision=revision, output_format=output_format, checks=checks,
        deadline=deadline, calls_used=calls_used, max_calls=max_calls, timeout=timeout,
        check=check, participation=participation,
    )
