import json
import re


PLAIN = (
    "Отвечай простыми, естественными русскими словами, без жаргона и нравоучений. "
    "Сначала скажи главное, затем нужные подробности. Сохраняй формат, который попросил пользователь. "
    "Не приписывай себе или другим действия, которых не было, и не выдавай догадки за факты."
)


def server_report(values):
    if not values:
        return "Не удалось получить данные по SSH. Поэтому сделать вывод о файлах нельзя."

    main_functions, main_handlers, main_line, gateway_functions, gateway_handlers, gateway_line = values[:6]
    lines = ["Проверили два файла API, не запуская приложение."]
    if main_handlers == gateway_handlers:
        lines.append(f"Главное: обработчиков поровну — по {main_handlers} в каждом файле.")
    else:
        primary = "main.py" if main_handlers > gateway_handlers else "console_gateway.py"
        lines.append(
            f"Главное: больше обработчиков в `{primary}` — {max(main_handlers, gateway_handlers)} "
            f"из {main_handlers + gateway_handlers} в двух файлах."
        )
    for name, functions, handlers, line in (
        ("main.py", main_functions, main_handlers, main_line),
        ("console_gateway.py", gateway_functions, gateway_handlers, gateway_line),
    ):
        ref = f"{name}:{line}" if line else name
        lines.append(f"- `{ref}`: функций — {functions}, обработчиков — {handlers}.")
    lines.append("Обработчик — это часть программы, которая отвечает на определённый запрос.")
    if len(values) >= 8:
        imports = values[6:8]
        if any(imports):
            for src, dst, line in (
                ("main.py", "console_gateway.py", imports[0]),
                ("console_gateway.py", "main.py", imports[1]),
            ):
                if line:
                    lines.append(f"`{src}:{line}` импортирует `{dst}`: файл подключает код другого файла. Это не доказывает, что этот код выполнялся.")
        else:
            lines.append("Прямой импорт между файлами не найден. Они могут быть связаны другим способом.")
    else:
        lines.append("Данных об импортах между файлами нет, поэтому сказать, есть ли они, нельзя.")
    lines.append("Ссылки ведут к обработчикам. Работу API и приложения не проверяли.")
    return "\n".join(lines)


def pilot_text(goal, result) -> str:
    answer = result.answer
    if result.status != "unverified":
        return answer
    if re.search(
        r"\b(?:только|лишь|без\s+(?:пояснений|объяснений|комментариев|добавлений)|"
        r"одним\s+(?:словом|предложением)|в\s+одно\s+слово|"
        r"only|exactly|verbatim|nothing\s+else|no\s+(?:explanation|commentary)|"
        r"one\s+word|json|yaml|xml|csv|tsv|sql|html|код|code|скрипт|script)\b",
        goal,
        re.IGNORECASE,
    ):
        return answer
    text = answer.strip()
    if not text or not re.search(r"[^\W\d_]\S*\s+\S*[^\W\d_]", text):
        return answer
    try:
        json.loads(text)
    except ValueError:
        pass
    else:
        return answer
    if (
        text.startswith(("{", "[", "<", "|", "#!"))
        or "`" in text
        or "~~~" in text
        or re.search(
            r"(?m)^(?:\t| {4})|"
            r"^\s*(?:def|async\s+def|class|import|from|return|raise|"
            r"function|const|let|var|export|package|public|private|"
            r"SELECT|INSERT|UPDATE|DELETE|CREATE|curl|sudo|npm|pip)\b|"
            r"^\s*[\w.]+\s*\(|"
            r"^\s*[\w.\[\]\"']+\s*(?::[^=\n]+)?=|"
            r"^\s*(?:if|for|while|with|try|except)\b.*[:{]\s*$|"
            r"^\s*\w[\w-]*:\s|[;{}]\s*$",
            answer,
        )
    ):
        return answer
    notice = (
        "Часть проверки не сработала. Ответ не подтверждён."
        if any("provider_error" in step for step in result.steps)
        else "Без независимой проверки."
    )
    if text.endswith(notice):
        return answer
    return f"{answer}\n\n{notice}"
