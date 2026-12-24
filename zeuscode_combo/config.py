from dataclasses import dataclass
import os
import re
from pathlib import Path

SCOPE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")


@dataclass(frozen=True)
class Settings:
    qwen_url: str = "http://127.0.0.1:8081"
    qwen_model: str = "ZEUSCODE-QWEN"
    deepseek_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-v4-pro"
    deepseek_documented_version: str = "DeepSeek-V4-Pro-0813"
    api_key_file: Path = Path("/etc/zeuscode/gateway.key")
    deepseek_key_file: Path = Path("/etc/zeuscode/deepseek.key")
    database_path: Path = Path("/var/lib/zeuscode/combo.sqlite3")
    public_model: str = "ZEUSCODE"
    max_rounds: int = 2
    max_calls: int = 10
    max_generated_tokens: int = 24576
    max_draft_tokens: int = 4096
    max_critique_tokens: int = 1024
    request_timeout_seconds: float = 600.0
    stage_timeout_seconds: float = 300.0
    max_request_bytes: int = 8 * 1024 * 1024
    default_scope: str = "zeuscode-owner"

    @classmethod
    def from_env(cls) -> "Settings":
        names = {
            "qwen_url": "QWEN_URL", "qwen_model": "QWEN_MODEL",
            "deepseek_url": "DEEPSEEK_URL", "deepseek_model": "DEEPSEEK_MODEL",
            "deepseek_documented_version": "DEEPSEEK_DOCUMENTED_VERSION",
            "api_key_file": "API_KEY_FILE", "deepseek_key_file": "DEEPSEEK_KEY_FILE",
            "database_path": "DATABASE_PATH", "public_model": "PUBLIC_MODEL",
            "max_rounds": "MAX_ROUNDS", "max_calls": "MAX_CALLS",
            "max_generated_tokens": "MAX_GENERATED_TOKENS", "max_draft_tokens": "MAX_DRAFT_TOKENS",
            "max_critique_tokens": "MAX_CRITIQUE_TOKENS",
            "request_timeout_seconds": "REQUEST_TIMEOUT_SECONDS",
            "stage_timeout_seconds": "STAGE_TIMEOUT_SECONDS", "max_request_bytes": "MAX_REQUEST_BYTES",
            "default_scope": "DEFAULT_SCOPE",
        }
        defaults = cls()
        values = {}
        for field, variable in names.items():
            raw = os.getenv("ZEUSCODE_" + variable)
            if raw is not None:
                current = getattr(defaults, field)
                values[field] = Path(raw) if isinstance(current, Path) else type(current)(raw)
        settings = cls(**values)
        if settings.max_rounds not in (1, 2):
            raise ValueError("MAX_ROUNDS must be 1 or 2")
        if not SCOPE_PATTERN.fullmatch(settings.default_scope):
            raise ValueError("DEFAULT_SCOPE must match [A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
        for field in ("max_calls", "max_generated_tokens", "max_draft_tokens", "max_critique_tokens",
                      "request_timeout_seconds", "stage_timeout_seconds", "max_request_bytes"):
            if getattr(settings, field) <= 0:
                raise ValueError(f"{field} must be positive")
        return settings

    def gateway_key(self) -> str:
        return self.api_key_file.read_text().strip()

    def deepseek_key(self) -> str | None:
        try:
            return self.deepseek_key_file.read_text().strip() or None
        except FileNotFoundError:
            return None
