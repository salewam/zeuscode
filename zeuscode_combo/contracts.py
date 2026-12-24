from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["input", "candidate", "tool_result"]
    index: int = Field(ge=0)
    quote: str = Field(min_length=1, max_length=400)


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    severity: Literal["must_fix", "note"]
    issue: str = Field(min_length=1, max_length=600)
    evidence: Evidence
    proposed_change: str = Field(min_length=1, max_length=600)


class Critique(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdict: Literal["accept", "revise", "reject"]
    findings: list[Finding] = Field(default_factory=list, max_length=6)


@dataclass
class ComboResult:
    message: dict[str, Any]
    finish_reason: str
    usage: dict[str, int | None]
    trace: dict[str, Any] = field(default_factory=dict)


class ComboError(Exception):
    def __init__(self, message: str, *, code: str, status: int = 502):
        super().__init__(message)
        self.code = code
        self.status = status


class ProviderError(ComboError):
    pass
