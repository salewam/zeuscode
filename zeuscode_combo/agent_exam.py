"""Explicitly approved, synthetic comparisons using the shared coordinator."""

from dataclasses import asdict
import asyncio
import time

import httpx

from . import advisor, modes, team_work
from .agent_checks import literal_checks, matches
from .team_recovery import ProviderFailure


async def compare(client, cases, local_key, external_key, *, approved_calls=0):
    if not cases or len(cases) > 100 or not local_key or not external_key:
        raise ValueError("Нужны задания и оба подключения")
    cases = tuple(cases)
    # Two initial cooperative proposals/reviews use two external calls; the
    # direct baseline uses one. The counter also bounds every optional repair.
    if type(approved_calls) is not int or approved_calls < len(cases) * 3:
        raise ValueError("Недостаточный лимит внешних запросов")
    for goal, answer in cases:
        if answer is None or not str(answer).strip() or not modes.automatic_topic(goal):
            raise ValueError("Задание не подходит для внешней проверки")
        advisor._safe_text(goal)
    remaining = approved_calls

    class ApprovedClient:
        async def post(self, url, **kwargs):
            nonlocal remaining
            if httpx.URL(url).host != "127.0.0.1":
                if remaining <= 0:
                    raise ProviderFailure("quota")
                remaining -= 1
            return await client.post(url, **kwargs)

    approved = ApprovedClient()


    results = []
    for index, (goal, expected) in enumerate(cases):
        variants = (("qwen", "local"), ("deepseek", "peer"), ("joint", "joint"))
        for name, mode in variants:
            started = time.monotonic()
            try:
                value = await team_work.collaborate(
                    approved, goal, local_key, external_key,
                    allow_external=mode != "local", participation=mode,
                    task_id=f"exam-{index}-{name}", checks=literal_checks(goal),
                    output_format=modes.output_format(goal), max_calls=8, timeout=240,
                )
                answer = value.answer
                status = value.status
                evidence = [asdict(item) for item in value.evidence]
                # Accuracy against a supplied oracle is distinct from workflow
                # verification. A correct-looking baseline remains unverified.
                correct = matches(answer, str(expected)) or answer.strip().casefold() == str(expected).strip().casefold()
                if status not in {"ok", "verified", "unverified"}:
                    correct = False
            except (ProviderFailure, ValueError, httpx.HTTPError, asyncio.TimeoutError):
                answer, status, evidence, correct = "", "failed", (), False
            results.append({"index": index, "variant": name, "seconds": round(time.monotonic() - started, 3),
                            "answer": answer, "status": status, "correct": correct,
                            "evidence": evidence})
    return results
