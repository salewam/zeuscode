import json
import re

import httpx

from .humanize import PLAIN


_NAME = r"(?:(?<!\w)(?:deep[\s-]*seek|[дж]ип\s*сик(?:ом|у|а|е|e)?)(?!\w)|ждипсик(?:ом|у|а|е)?)"
_ADVISOR_MENTION = re.compile(_NAME, re.IGNORECASE)
_COMMAND = re.compile(r"^\s*(?:обсуди\s+с\s+)?" + _NAME + r"\s*:\s*", re.IGNORECASE)
_NEGATION = (
    r"(?:\bбез\b|\bне\s+(?:спрашивай|спроси|обращайся|надо|используй|использовать|"
    r"зови|вызывай|отправляй|передавай|посылай|делись|показывай|подключай|советуйся)\b|"
    r"\b(?:without|no)\b|\b(?:don't|do\s+not)\s+(?:ask|use|consult|call|send|share)\b)"
)
_OPT_OUT = re.compile(
    r"(?:" + _NEGATION + r"[^.!?\n]*" + _NAME + r"|" + _NAME + r"[^.!?\n]*" + _NEGATION + r")",
    re.IGNORECASE,
)
_REMINDERS = re.compile(r"\A(?:\s*<system-reminder>.*?</system-reminder>\s*)+", re.DOTALL | re.IGNORECASE)
_SECRET = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
    r"|\b(?:sk-[a-zA-Z0-9_-]{12,}|gh[pousr]_[a-zA-Z0-9]{12,}|github_pat_[a-zA-Z0-9_]{12,}"
    r"|AKIA[A-Z0-9]{16}|Bearer\s+[a-zA-Z0-9._~+/-]{12,})"
    r"|\b(?:api[_ -]?key|access[_ -]?token|secret(?:[_ -]?key)?|password|passwd|пароль|токен)\s*['\"]?\s*[:=]\s*['\"]?[^\s'\"]{4,}",
    re.IGNORECASE,
)



def _safe_text(text: str) -> None:
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValueError("Invalid text") from None
    if not text.strip() or size > 12000 or _SECRET.search(text):
        raise ValueError("Empty, oversized or sensitive advisor text")


def extract_topic(body: dict) -> str | None:
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    message = messages[-1]
    if not isinstance(message, dict) or message.get("role") != "user":
        return None
    content = message.get("content")
    if isinstance(content, str):
        texts = [content]
        ambiguous = False
    elif isinstance(content, list):
        texts = [block.get("text") for block in content
                 if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)]
        ambiguous = len(texts) != len(content)
    else:
        return None

    candidates = []
    for text in texts:
        text = _REMINDERS.sub("", text).strip()
        if text:
            candidates.append(text)
    text = "\n".join(candidates)
    if not text or not _ADVISOR_MENTION.search(text) or _OPT_OUT.search(text):
        return None
    if ambiguous:
        raise ValueError("Advisor request must contain only text")
    topic = _COMMAND.sub("", text, count=1).strip()
    _safe_text(topic)
    return topic


async def _complete(client: httpx.AsyncClient, url: str, key: str, payload: dict, *, allow_length: bool = False) -> str:
    response = await client.post(url, headers={"Authorization": f"Bearer {key}"}, json=payload, follow_redirects=False)
    response.raise_for_status()
    try:
        choice = response.json()["choices"][0]
        text = choice["message"]["content"]
        if choice.get("finish_reason") not in ({"stop", "length"} if allow_length else {"stop"}) or not isinstance(text, str) or not text.strip():
            raise ValueError
    except (ValueError, KeyError, IndexError, TypeError):
        raise ValueError("Invalid advisor provider response") from None
    return text.strip()

ANSWER_RULES = PLAIN + ' ' + (
    'Выполни все части задания. Соблюдай указанный формат и объём без вступлений и заголовков. '
    'Если просят только вопрос, задай его без пояснений. Только JSON означает без Markdown. '
    'Не сортируй при фильтрации: просматривай слева направо. '
    'Вычисляй прямо в ответе: подстановка в исходное выражение → промежуточные значения → результат. '
    'Только потом покажи исправление.'
)


async def direct_answer(client: httpx.AsyncClient, topic: str, key: str) -> str:
    _safe_text(topic)
    return await _complete(client, 'https://api.deepseek.com/chat/completions', key, {
        'model': 'deepseek-flash', 'temperature': 0, 'max_tokens': 2048,
        'thinking': {'type': 'enabled' if re.search(r'\d', topic) and re.search(r'[%*/=]|процент|рассчита', topic, re.I) else 'disabled'}, 'stream': False,
        'messages': [
            {'role': 'system', 'content': (
                'Отвечай по-русски по существу. ' + ANSWER_RULES + ' '
                'При разборе кода укажи причину и конкретное исправление. '
                'Отделяй факты от предположений. У тебя нет доступа к файлам, серверам и инструментам.'
            )},
            {'role': 'user', 'content': topic},
        ],
    })



async def consult(client: httpx.AsyncClient, topic: str, qwen_key: str, deepseek_key: str) -> str:
    _safe_text(topic)
    local = "http://127.0.0.1:18080/v1/chat/completions"
    qwen_options = {"model": "ZEUSCODE", "id_slot": 0, "stream": False,
                    "chat_template_kwargs": {"enable_thinking": False, "reasoning_effort": "off"}}
    draft = await _complete(client, local, qwen_key, {
        **qwen_options, "max_tokens": 160,
        "messages": [
            {"role": "system", "content": "Ты Qwen. Дай короткий самостоятельный черновик ответа на вопрос, не более 120 слов. Не утверждай, что видел историю, файлы или другие данные, которых нет в сообщении."},
            {"role": "user", "content": topic},
        ],
    }, allow_length=True)
    _safe_text(draft)
    review = await _complete(client, "https://api.deepseek.com/chat/completions", deepseek_key, {
        "model": "deepseek-flash", "max_tokens": 2048, "thinking": {"type": "disabled"}, "stream": False,
        "messages": [
            {'role': 'system', 'content': 'Реши задачу пользователя самостоятельно. Черновик может ошибаться. Не пересказывай его. Отвечай кратко по-русски. Не заявляй о выполнении действий без подтверждения. ' + ANSWER_RULES},
            {"role": "user", "content": json.dumps({"topic": topic, "qwen_draft": draft}, ensure_ascii=False)},
        ],
    })
    return "Qwen + DeepSeek\n\n" + review


