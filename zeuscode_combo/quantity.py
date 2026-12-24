"""Точный расчёт стоимости для ограниченных шаблонов текстовых задач."""

import re
from fractions import Fraction

_WORD_NUMBERS = {
    "один": 1, "одна": 1, "одно": 1, "два": 2, "две": 2,
    "три": 3, "четыре": 4, "пять": 5, "шесть": 6,
    "семь": 7, "восемь": 8, "девять": 9, "десять": 10,
}
_COUNT = r"\d+|" + "|".join(_WORD_NUMBERS)
_NUMBER = r"\d+(?:[.,]\d+)?"
_WORD = r"[а-яё]+"
_ENDINGS = ("", "а", "я", "ы", "и", "ов", "ев", "ей", "у", "ю", "е", "ом", "ам")


def _count(value: str) -> int:
    return _WORD_NUMBERS[value] if value in _WORD_NUMBERS else int(value)


def _number(value: str) -> Fraction:
    return Fraction(value.replace(",", "."))


def _same_item(first: str, second: str) -> bool:
    if first == second:
        return True
    for left in _ENDINGS:
        if left and not first.endswith(left):
            continue
        root = first[:-len(left)] if left else first
        if len(root) >= 3 and any(second == root + right for right in _ENDINGS):
            return True
    # Беглая гласная: кружек — кружки.
    return first.endswith("ек") and second == first[:-2] + "ки"


def _decimal(value: Fraction) -> str | None:
    denominator = value.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        return None
    places = max(twos, fives)
    scaled = value.numerator * 2 ** (places - twos) * 5 ** (places - fives)
    if not places:
        return str(scaled)
    digits = str(scaled).zfill(places + 1)
    return f"{digits[:-places]}.{digits[-places:]}".rstrip("0").rstrip(".")


def price_answer(goal: str) -> str | None:
    """Вернуть точную стоимость, только если все условия распознаны."""
    text = " ".join(goal.strip().lower().split())
    text = re.sub(r" (?:ответ(?:ьте)?[: ]+)?только число[.!]?$", "", text)
    parts = re.split(r"[.!] +", text, maxsplit=2)
    if len(parts) not in (2, 3):
        return None
    initial = re.fullmatch(
        rf"(?P<count>{_COUNT}) (?:одинаковы[хе] )?(?P<item>{_WORD}) "
        rf"стоил[аио] (?P<price>{_NUMBER}) (?:рублей|рубля|рубль|руб\.?)", parts[0],
    ) or re.fullmatch(
        rf"за (?P<count>{_COUNT}) (?P<item>{_WORD}) (?:заплатили|отдали) "
        rf"(?P<price>{_NUMBER}) (?:рублей|рубля|рубль|руб\.?)", parts[0],
    )
    if not initial:
        return None
    percent = None
    decrease = False
    question_text = parts[-1]
    if len(parts) == 3:
        change = re.fullmatch(
            rf"(?:затем |после этого )?(?:цена (?P<price_change>выросла|повысилась|увеличилась|снизилась|уменьшилась)|"
            rf"(?P<item_change>они подорожали|они подешевели|товар подорожал|товар подешевел)) "
            rf"на (?P<percent>{_NUMBER})\s*(?:%|процентов|процента|процент)", parts[1],
        )
        if not change:
            return None
        percent = _number(change["percent"])
        verb = change["price_change"] or change["item_change"]
        decrease = verb in {"снизилась", "уменьшилась", "они подешевели", "товар подешевел"}
    else:
        prefix = re.match(rf"после подорожания на (?P<percent>{_NUMBER})\s*(?:%|процентов|процента|процент) ", question_text)
        if prefix:
            percent = _number(prefix["percent"])
            question_text = question_text[prefix.end():]
    question = re.fullmatch(
        rf"сколько (?:теперь )?(?:будут стоить|стоят|стоит) (?P<quantity>{_COUNT})"
        rf"(?: (?:таких |такие |такого |такой )?(?P<requested>(?!со\b|с\b){_WORD}))?"
        rf"(?: со скидкой (?P<discount>{_NUMBER})\s*(?:%|процентов|процента|процент))?"
        rf"(?: (?:с |и )(?:разовой )?доставкой(?: за| стоимостью)? (?P<delivery>{_NUMBER})"
        rf"(?: (?:рублей|рубля|рубль|руб\.?))?)?\?", question_text,
    )
    if not question or (percent is not None and question["discount"] is not None):
        return None
    if question["discount"] is not None:
        percent = _number(question["discount"])
        decrease = True
    if percent is None or (decrease and percent > 100):
        return None
    count = _count(initial["count"])
    if not count or (question["requested"] and not _same_item(initial["item"], question["requested"])):
        return None
    factor = 1 - percent / 100 if decrease else 1 + percent / 100
    result = _number(initial["price"]) * _count(question["quantity"]) * factor / count
    if question["delivery"] is not None:
        result += _number(question["delivery"])
    return _decimal(result)
