import re

from . import advisor


_PREFIX = re.compile(r"^\s*(qwen|квен|гвен|deepseek|авто)(?:\s*:\s*|\s+|$)", re.IGNORECASE)
_AGENT = re.compile(r"^\s*агент(?:\s*:\s*|\s+)", re.IGNORECASE)
_PRIVATE_CONTEXT = re.compile(
    # A bare a/b can be division; relative POSIX paths need an explicit
    # ./ or ../ prefix, or a filename extension that is not a decimal.
    # A slash directly after a call, subscript or grouped expression is
    # still part of that expression, not the start of an absolute path.
    r"(?<![\w./\\)\]}])(?:"
    r"(?:[\w.-]+/)+[\w.-]*\.[^\W\d][\w.-]*"
    r"|[\w.-]+\\[\w.\\-]+"
    r"|(?:~[/\\]|\.\.?[/\\])[^\s]+"
    r"|/(?:[^\W\d]|\.(?!\d)|-[^\W\d]|[\w.-]+/)[^\s]*"
    r"|[A-Z]:[\\/][^\s]*|\\\\[^\s]+)"
    r"|\b(?:изучи|проанализируй|исследуй|разбери)\s+проект\b"
    r"|https?://[^\s]+"
    r"|\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b"
    r"|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b",
    re.IGNORECASE,
)


_LOCAL = re.compile(
    r"\bбез\s+внешн\w*\s+(?:модел\w*|сервис\w*|передач\w*)\b|"
    r"\bне\s+(?:отправляй|передавай|пересылай)\b(?!\s+\w+\s+(?:в\s+функци\w*|функци\w+|по\s+ссылке)\b)|"
    r"^\s*(?:только\s+(?:qwen|квен|гвен|локально)\b|local[ -]+only\b|локально\s*[:—-])"
    r"|\bне\s+(?:отправляй|передавай)\s+(?:(?:этот\s+)?(?:запрос|код|данные|текст|это)\s+)?"
    r"(?:наружу|вовне|во?\s+внешн\w*|в\s+облако)\b",
    re.IGNORECASE,
)


def automatic_topic(text: str, *, allow_private: bool = False) -> str | None:
    """Admit task text for collaboration without guessing its complexity."""
    if not isinstance(text, str) or not text.strip() or _PREFIX.match(text):
        return None
    if advisor._OPT_OUT.search(text) or _LOCAL.search(text):
        return None
    if not allow_private and _PRIVATE_CONTEXT.search(text):
        return None
    if re.fullmatch(r"(?:да|нет|ок|разрешаю|отмена|отказ|не разрешаю)[.!]?", text.strip(), re.IGNORECASE):
        return None
    try:
        advisor._safe_text(text)
    except ValueError:
        return None
    return text


def participation(text: str) -> str:
    """Only an explicit user choice changes the participating models."""
    text = _AGENT.sub("", text, count=1).strip()
    if advisor._OPT_OUT.search(text) or _LOCAL.search(text):
        return "local"
    prefix = _PREFIX.match(text)
    if prefix:
        name = prefix.group(1).casefold()
        if name in {"qwen", "квен", "гвен"}:
            return "local"
        if name == "deepseek":
            return "peer"
    return "joint"


def route(parsed: dict, *, allow_private: bool = False) -> str | None:
    """Normalize the goal independently from the participation policy."""
    messages = parsed.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    message = messages[-1]
    if not isinstance(message, dict) or message.get("role") != "user":
        return None
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list) and content and all(
        isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        for block in content
    ):
        text = "\n".join(block["text"] for block in content)
    else:
        raise ValueError("Advisor request must contain only text")
    text = _AGENT.sub("", advisor._REMINDERS.sub("", text).strip(), count=1).strip()
    prefix = _PREFIX.match(text)
    goal = text[prefix.end():].strip() if prefix else text
    if not prefix:
        goal = re.sub(r"^(?:спроси|без)\s+deepseek\s*:\s*", "", goal, flags=re.IGNORECASE)
    if not goal:
        raise ValueError("Укажите задачу после выбора режима.")
    advisor._safe_text(goal)
    if participation(text) in {"local", "peer"}:
        return goal
    explicit = advisor.extract_topic(parsed) if prefix is None and goal == text else None
    return automatic_topic(explicit or goal, allow_private=allow_private)


def output_format(text: str) -> str:
    """Enforce an explicit format without guessing the programming language."""
    matches = tuple(re.finditer(
        r"\b(?:только|only|ровно|exactly)\s+(?:(?:в|in)\s+)?(?:(?:один|one|single)\s+)?"
        r"(?:(?:исправленн\w*|исполняем\w*|компактн\w*|валидн\w*|executable|compact|valid)\s+)?"
        r"(?:(?:блок|block)\s+)?(?:```)?(json|sql|python(?:[ -]+код)?|код|функци\w*)\b",
        text, re.IGNORECASE,
    ))
    if not matches:
        return "text"
    value = matches[-1].group(1).casefold()
    if value in {"json", "sql"}:
        return value
    if value.startswith("python"):
        return "python"
    python = re.search(r"\b(?:python|питон\w*|пайтон\w*)\b|\bdef\s+\w+\s*\(", text, re.IGNORECASE)
    other = re.search(r"\b(?:javascript|typescript|java|rust|golang|ruby|php|swift|kotlin)\b|\bc\+\+", text, re.IGNORECASE)
    return "python" if python and not other else "text"
