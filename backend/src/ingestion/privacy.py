"""Маскування карток та IBAN перед індексацією.

Файли з паролями й таблиці контактів, позначені як інфобуки, пропускаються
за назвою. Номери телефонів у решті документів зберігаються.
"""

import re
from collections.abc import Callable

# За назвою файлу: вміст таких файлів маскуванням не врятувати.
SECRET_FILE = re.compile(
    r"password|парол|info(?:rmation)?[ _-]?book|інфо[ _-]?бук", re.IGNORECASE
)

# Межі — не лише цифри: цифровий відрізок hex-id сторінки чи числовий id у
# посиланні може пройти Luhn, і маска зіпсувала б посилання. Між групами буває
# й нерозривний пробіл.
CARD = re.compile(r"(?<![0-9A-Za-z/=_])\d(?:[ \u00a0-]?\d){12,}(?![0-9A-Za-z])")
IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]){11,30}\b")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


def _iban_valid(raw: str) -> bool:
    """Контрольна сума ISO 13616: без неї під шаблон лізуть коди й артикули."""
    s = raw.replace(" ", "")
    moved = s[4:] + s[:4]
    return int("".join(str(int(c, 36)) for c in moved)) % 97 == 1


def _valid_prefix(raw: str, valid: Callable[[str], bool]) -> int:
    """Довжина найдовшого префікса за групами, що проходить перевірку; 0 — немає.

    Шаблон жадібний і захоплює сусіднє слово («UA… EUR»): сума тоді не сходиться,
    а коротший збіг re.sub уже не пробує.
    """
    ends = [i for i in range(len(raw) - 1, 0, -1) if raw[i] in " -"]
    for end in [len(raw), *ends]:
        if valid(raw[:end]):
            return end
    return 0


def _is_card(groups: list[str]) -> bool:
    """Перші цифри й довжини груп відрізняють номер картки від ідентифікаторів,
    двійкових чисел, років і сум із сусідніх клітинок."""
    digits = "".join(groups)
    sizes = [len(g) for g in groups]
    return (
        13 <= len(digits) <= 19
        and (
            digits[0] in "3456"
            or "2200" <= digits[:4] <= "2720"
            or digits.startswith("9804")
        )
        and (
            len(sizes) == 1
            or sizes == [4, 6, 5]
            or (set(sizes[:-1]) == {4} and sizes[-1] <= 4)
        )
        and _luhn(digits)
    )


def is_secret_file(name: str) -> bool:
    return bool(SECRET_FILE.search(name))


def mask(text: str) -> tuple[str, int]:
    """Текст із замаскованими картками й IBAN і скільки замін зроблено."""
    hits = 0

    def iban(m: re.Match) -> str:
        nonlocal hits
        raw = m.group()
        end = _valid_prefix(
            raw, lambda s: len(s.replace(" ", "")) >= 15 and _iban_valid(s)
        )
        if not end:
            return raw
        hits += 1
        return "[IBAN]" + raw[end:]

    def card(m: re.Match) -> str:
        nonlocal hits
        raw = m.group()
        # Поруч із карткою бувають телефон, дата чи сума: перебираються всі
        # відрізки ряду, від довших; у картці щонайбільше п'ять груп.
        spans = [g.span() for g in re.finditer(r"\d+", raw)]
        out, done, first = "", 0, 0
        while first < len(spans):
            for last in range(min(len(spans), first + 5), first, -1):
                if _is_card([raw[a:b] for a, b in spans[first:last]]):
                    out += raw[done : spans[first][0]] + "[номер картки]"
                    done, first = spans[last - 1][1], last
                    hits += 1
                    break
            else:
                first += 1
        return out + raw[done:]

    # IBAN першим: у ньому самому є довгий ряд цифр, який міг би пройти Luhn
    text = IBAN.sub(iban, text)
    text = CARD.sub(card, text)
    return text, hits
