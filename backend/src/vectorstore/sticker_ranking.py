"""Ранжування стікерів із best-stickers (dd76182), без побудови індексу."""

import math
import re

import numpy as np

SEMANTIC_THRESHOLD = 0.60
EXACT_TEXT_BONUS = 2.5

WORD_RE = re.compile(r"[^\w]+", re.UNICODE)

# Розкладка QWERTY <-> ЙЦУКЕН (для помилкової розкладки на кшталт ",fnz" -> "батя", "рк" -> "hr")
_EN_CHARS = "qwertyuiop[]asdfghjkl;'zxcvbnm,."
_UK_CHARS = "йцукенгшщзхїфівапролджєячсмитьбю"
EN_TO_UK = str.maketrans(_EN_CHARS + _EN_CHARS.upper(), _UK_CHARS + _UK_CHARS.upper())
UK_TO_EN = str.maketrans(_UK_CHARS + _UK_CHARS.upper(), _EN_CHARS + _EN_CHARS.upper())

# Двосторонні групи синонімів BEST Lviv для розширення запиту в лексичному пошуку
SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("іяк", "ejf", "ярмарок"),
    ("бек", "єбек", "bec", "ebec", "ubec"),
    ("ефар", "ефарник", "fr", "cr", "фандрейзинг"),
    ("хр", "hr", "ейчар", "ейчарка"),
    ("пр", "pr", "піар", "піарник"),
    ("іт", "it", "айті", "айтішник"),
    ("мв", "mw", "motivational"),
    ("фі", "fee", "внесок", "трежар", "treasurer"),
    ("бтв", "btw"),
    ("хакатон", "hack", "hackathon", "хацкатон"),
    ("ctf", "сітіеф", "ктф", "стф"),
    ("борд", "board"),
    ("вейн", "vein"),
    ("берн", "burn"),
    ("севедж", "саваж", "savage"),
    ("креатор", "creator"),
    ("бордхаб", "boardhub"),
    ("реборд", "reboard"),
    ("аборд", "aboard"),
    ("форевер", "24ever"),
    ("джем", "jam", "jamstickers"),
    ("леое", "leoe"),
    ("вайт", "біла", "white"),
    ("кібер", "cyber"),
    ("фул", "фули", "full"),
    ("обзік", "обзервер", "бейбі", "новачок", "observer"),
    ("мо", "mo", "організатор"),
    ("lg", "логіст"),
    ("pax", "пакс", "учасник"),
    ("кспз", "кт", "cskt"),
    ("фланки", "фланкібол", "пиво", "піво"),
    ("рекрутмент", "набір", "recruit"),
    ("батя", "ангел", "ментор"),
    ("гавно", "гімно", "гівно", "лайно"),
    ("сігма", "сігмачад", "sigma", "sigmachad"),
    ("лекс", "олексій", "oleksii", "leksii"),
    ("святик", "святослав"),
)

_UK_PHONETIC: dict[str, str] = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "h",
    "ґ": "h",
    "д": "d",
    "е": "e",
    "є": "e",
    "ж": "j",
    "з": "z",
    "и": "i",
    "і": "i",
    "ї": "i",
    "й": "i",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "h",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "sh",
    "ь": "",
    "ю": "u",
    "я": "a",
    "ы": "i",
    "э": "e",
    "ё": "o",
    "ъ": "",
}

_LAT_PHONETIC: dict[str, str] = {
    "c": "k",
    "q": "k",
    "w": "v",
    "y": "i",
    "g": "h",
    "x": "ks",
}


def to_phonetic(text: str) -> str:
    """Зведення кирилиці й латиниці до спільного фонетичного скелета (вейн == vein, уляна == uliana)."""
    norm = normalize_text(text)
    if not norm:
        return ""
    out: list[str] = []
    for word in norm.split():
        # Спеціальні біграми перед посимвольною заміною
        w = (
            word.replace("дж", "j")
            .replace("ch", "ch")
            .replace("sh", "sh")
            .replace("ts", "ts")
        )
        w = (
            w.replace("ya", "a")
            .replace("ia", "a")
            .replace("yu", "u")
            .replace("iu", "u")
            .replace("ye", "e")
            .replace("yi", "i")
        )
        chars: list[str] = []
        for ch in w:
            if ch in _UK_PHONETIC:
                chars.append(_UK_PHONETIC[ch])
            elif ch in _LAT_PHONETIC:
                chars.append(_LAT_PHONETIC[ch])
            else:
                chars.append(ch)
        out.append("".join(chars))
    return " ".join(w for w in out if w)


def normalize_text(text: str) -> str:
    """Нормалізація тексту для стійкого до регістру й апострофів пошуку."""
    # Апостроф часто пропускають: «д'яченко» і «дяченко» мають збігатися.
    cleaned = text.lower()
    for apostrophe in "'’ʼ`":
        cleaned = cleaned.replace(apostrophe, "")
    return " ".join(WORD_RE.sub(" ", cleaned).split())


_REPEATS = re.compile(r"([^\W\d_])\1+")


def squeeze(text: str) -> str:
    """Розтягнуті слова до звичайних: «таааак» → «так», «ахахаха» лишається."""
    return _REPEATS.sub(r"\1", text)


def swap_keyboard_layout(text: str) -> str:
    """Перетворення тексту між англійською та українською розкладками."""
    has_cyr = any("а" <= ch <= "я" or ch in "іїєґ" for ch in text.lower())
    has_lat = any("a" <= ch <= "z" for ch in text.lower())
    if has_lat and not has_cyr:
        return text.translate(EN_TO_UK)
    if has_cyr and not has_lat:
        return text.translate(UK_TO_EN)
    return text


def expand_query_tokens(tokens: list[str]) -> list[list[str]]:
    """Розширення кожного токена запиту синонімами BEST (для OR-збігу всередині одного токена)."""
    expanded: list[list[str]] = []
    for tok in tokens:
        alts = {tok}
        for group in SYNONYM_GROUPS:
            if any(
                tok == term or (len(tok) >= 3 and term.startswith(tok))
                for term in group
            ):
                alts.update(group)
        expanded.append(sorted(alts))
    return expanded


def _surname_forms(surname: str) -> set[str]:
    """Називний і поширені форми орудного та родового відмінків прізвища."""
    surname = surname.lower()
    forms = {surname}
    if surname.endswith(("ий", "ій")):
        inflected = surname[:-2] + "им"
        forms.add(surname[:-2] + "ого")
    elif surname.endswith("а"):
        inflected = surname[:-1] + ("ею" if surname[-2:-1] in "жчшщ" else "ою")
    elif surname.endswith("я"):
        inflected = surname[:-1] + "ею"
    elif surname.endswith(("ь", "ж", "ч", "ш", "щ")):
        inflected = surname.removesuffix("ь") + "ем"
    elif surname.endswith("й"):
        inflected = surname[:-1] + "єм"
    else:
        stem = surname.removesuffix("о")
        inflected = stem + "ом"
        forms.add(stem + "а")
    forms.add(inflected)
    # Чергування і → о в закритому складі: Явір → Явора, Федорів → Федорова.
    if len(surname) > 3 and surname[-2] == "і" and surname[-1] not in "аеиіїоуюяйь":
        stem = surname[:-2] + "о" + surname[-1]
        forms.update((stem + "а", stem + "ом", stem + "у", stem + "им"))
    return {normalize_text(form) for form in forms}


def _given_stem(name: str) -> str:
    """Ім'я без кінцевої голосної, щоб збігалися непрямі відмінки."""
    stem = name[:-1] if len(name) > 3 and name[-1] in "аяоейь" else name
    return stem if len(stem) >= 3 else name


def _term_matches(hay: str, hay_words: set[str], term: str) -> float:
    """Точний збіг слова (1.0), префікс слова (0.85) або підрядок для довгих слів (0.65)."""
    if not hay or not term:
        return 0.0
    if term in hay_words:
        return 1.0
    # Короткі токени (<=2 символи: "hr", "fr", "it", "фі", "мо") — лише ціле слово, без "drivetHRu"
    if len(term) <= 2:
        return 0.0
    # Префікс слова (наприклад "покур" -> "покурим", "ефар" -> "ефарників")
    if f" {term}" in f" {hay}":
        return 0.85
    # Підрядок всередині слова лише для достатньо довгих токенів (>=5 символів)
    if len(term) >= 5 and term in hay:
        return 0.65
    return 0.0


class StickerRanking:
    def __init__(self, records: list[dict], vectors: np.ndarray) -> None:
        self.records = records
        self.vectors = vectors
        self._norm_fields = []
        self._squeezed_text: list[str] = []
        self._word_sets = []
        self._phon_fields = []
        self._phon_words = []
        self._face_names = []
        self._topic_tags: list[set[str]] = []
        parsed_names: dict[str, tuple[set[str], str]] = {}
        for r in self.records:
            face_names = []
            for name in r.get("face_people") or []:
                if name not in parsed_names:
                    surname, _, given_name = name.partition(" ")
                    parsed_names[name] = (
                        _surname_forms(surname),
                        _given_stem(normalize_text(given_name)),
                    )
                face_names.append(parsed_names[name])
            self._face_names.append(face_names)
            topics = r.get("topics") or []
            self._topic_tags.append(
                {normalize_text(str(topic)).removeprefix("best ") for topic in topics}
            )
            nf = {
                "text": normalize_text(str(r.get("text_in_image") or "")),
                "situations": normalize_text(
                    " ".join(str(x) for x in (r.get("situations") or []))
                ),
                "topics": normalize_text(" ".join(str(x) for x in topics)),
                "people": normalize_text(
                    " ".join(str(x) for x in (r.get("people") or []))
                ),
                "pack": normalize_text(
                    f"{r.get('pack_title') or ''} {r.get('note') or ''} {r.get('category') or ''}"
                ),
                "vibe": normalize_text(str(r.get("vibe") or "")),
                "joke": normalize_text(str(r.get("joke") or "")),
                "emoji": str(r.get("emoji") or ""),
            }
            self._norm_fields.append(nf)
            self._squeezed_text.append(squeeze(nf["text"]))
            self._word_sets.append(
                {k: set(v.split()) for k, v in nf.items() if k != "emoji"}
            )
            pf = {
                k: to_phonetic(nf[k])
                for k in ("text", "situations", "people", "pack", "topics")
            }
            self._phon_fields.append(pf)
            self._phon_words.append({k: set(v.split()) for k, v in pf.items()})
        self.default_order = self._build_diverse_default_order()

    def _build_diverse_default_order(self) -> list[int]:
        """Стартова видача для порожнього запиту: свіжі популярні паки згори (round-robin)."""
        by_pack: dict[str, list[int]] = {}
        for idx, rec in enumerate(self.records):
            by_pack.setdefault(str(rec.get("pack_short_name")), []).append(idx)

        for indices in by_pack.values():
            indices.sort(
                key=lambda i: (
                    -int(self.records[i].get("standalone_score", 1)),
                    -int(bool(self.records[i].get("has_text"))),
                    int(self.records[i].get("index", 0)),
                )
            )

        def pack_rank(pack_name: str) -> float:
            rec = self.records[by_pack[pack_name][0]]
            recency = float(rec.get("recency", 0.5))
            uses = math.log1p(int(rec.get("pack_uses", 0))) / 5.0
            return 0.65 * recency + 0.35 * min(1.0, uses)

        sorted_packs = sorted(by_pack.keys(), key=lambda p: -pack_rank(p))
        order: list[int] = []
        layer = 0
        while True:
            added = False
            for p in sorted_packs:
                items = by_pack[p]
                if layer < len(items):
                    order.append(items[layer])
                    added = True
            if not added:
                break
            layer += 1
        return order

    def lexical_score(
        self,
        idx: int,
        raw_query: str,
        q_norm: str,
        expanded_tokens: list[list[str]],
        own_only: bool = False,
    ) -> float:
        """Лексична оцінка; own_only лишає поля самого стікера без тегів і паку."""
        fields = self._norm_fields[idx]
        words = self._word_sets[idx]
        score = 0.0

        if fields["emoji"] and fields["emoji"] in raw_query:
            score += 1.0

        if not q_norm:
            return score

        # Увесь напис стікера — це і є запит («так», «таааак», «лол»); лише для інлайн-пошуку.
        if not own_only and self._squeezed_text[idx] == squeeze(q_norm):
            score += EXACT_TEXT_BONUS

        # Точний збіг фрази (для коротких запитів <=3 символи — лише по межі слова)
        if len(q_norm) > 3:
            if q_norm in fields["text"]:
                score += 1.25
            elif q_norm in fields["situations"]:
                score += 0.95
            elif q_norm in fields["people"]:
                score += 0.90
            elif q_norm in fields["pack"] and not own_only:
                score += 0.70
        else:
            if q_norm in words["text"]:
                score += 1.25
            elif q_norm in words["situations"]:
                score += 0.95
            elif q_norm in words["people"]:
                score += 0.90
            elif q_norm in words["pack"] and not own_only:
                score += 0.70

        if expanded_tokens:
            field_weights = (
                ("text", 0.95),
                ("situations", 0.80),
                ("people", 0.85),
                ("topics", 0.60),
                ("pack", 0.55),
                ("vibe", 0.50),
                ("joke", 0.35),
            )
            if own_only:
                field_weights = tuple(
                    (name, weight)
                    for name, weight in field_weights
                    if name not in ("topics", "pack", "vibe")
                )
            phon_fields = self._phon_fields[idx]
            phon_words = self._phon_words[idx]
            phon_weights = (
                ("text", 0.80),
                ("people", 0.80),
                ("pack", 0.65),
                ("situations", 0.65),
                ("topics", 0.45),
            )
            if own_only:
                phon_weights = tuple(
                    (name, weight)
                    for name, weight in phon_weights
                    if name not in ("topics", "pack")
                )
            token_hits = 0.0
            for alts in expanded_tokens:
                best_tok = 0.0
                for alt in alts:
                    for fname, weight in field_weights:
                        m = _term_matches(fields[fname], words[fname], alt)
                        if m > 0:
                            best_tok = max(best_tok, weight * m)
                    # Фонетичний фолбек (укр <-> англ транслітерація: "вейн" -> "vein", "уляна" -> "uliana")
                    if best_tok < 0.5 and len(alt) >= 3:
                        p_alt = to_phonetic(alt)
                        if len(p_alt) >= 3:
                            for fname, weight in phon_weights:
                                m = _term_matches(
                                    phon_fields[fname], phon_words[fname], p_alt
                                )
                                if m > 0:
                                    best_tok = max(best_tok, weight * m)
                token_hits += best_tok
            score += token_hits / len(expanded_tokens)

        return score

    def person_match(self, idx: int, query: str) -> int:
        match = 0
        for surnames, given_name in self._face_names[idx]:
            if any(f" {surname} " in query for surname in surnames):
                # Основа імені з коротким закінченням: «назар» → «назара», «павл» → «павлом»,
                # але не «марк» → «маркетинг».
                if given_name and re.search(rf" {re.escape(given_name)}\w{{0,3}} ", query):
                    return 2
                match = 1
        return match

    def topic_match(self, idx: int, query: str, aliases: set[str]) -> int:
        tags = self._topic_tags[idx]
        if any(" " in tag and f" {tag} " in query for tag in tags):
            return 2
        return int(bool(tags & aliases))

    def rank(
        self, raw_query: str, vector: np.ndarray
    ) -> tuple[list[tuple[float, int]], int]:
        """Повертає відфільтрований список (score, idx) і кількість лексичних збігів."""
        q_norm = normalize_text(raw_query)
        q_tokens = [t for t in q_norm.split() if len(t) >= 2] or (
            [q_norm] if q_norm else []
        )
        expanded_tokens = expand_query_tokens(q_tokens)
        name_query = f" {q_norm} "

        cosines = self.vectors @ vector

        lex_hits: list[tuple[float, int]] = []
        sem_only: list[tuple[float, int]] = []
        fallback_pool: list[tuple[float, int]] = []

        for idx, rec in enumerate(self.records):
            st_score = int(rec.get("standalone_score", 1))
            lex = self.lexical_score(idx, raw_query, q_norm, expanded_tokens)
            person_match = self.person_match(idx, name_query)
            sem = max(0.0, float(cosines[idx]))
            recency = float(rec.get("recency", 0.5))
            q_bonus = 0.05 if st_score == 3 else (0.01 if st_score == 2 else -0.06)
            pop_bonus = 0.02 * min(1.0, math.log1p(int(rec.get("pack_uses", 0))) / 5.0)

            if lex > 0.0 or person_match:
                total = 0.70 * lex + 0.45 * sem + 0.22 * recency + q_bonus + pop_bonus
                # Підтверджене прізвище переважає звичайний текстовий збіг.
                total += 3.0 * person_match
                lex_hits.append((total, idx))
            else:
                fb_score = 0.60 * sem + 0.30 * recency + q_bonus + pop_bonus
                if sem >= SEMANTIC_THRESHOLD:
                    sem_only.append((fb_score, idx))
                else:
                    fallback_pool.append((fb_score, idx))

        lex_hits.sort(key=lambda pair: -pair[0])
        sem_only.sort(key=lambda pair: -pair[0])

        min_results = 10
        if lex_hits:
            sem_cap = 8 if len(lex_hits) >= 3 else 12
            combined = lex_hits + sem_only[:sem_cap]
        else:
            combined = sem_only[:12]

        # Гарантований мінімум видачі (добирається найближчими свіжими стікерами, щоб не було порожнього екрану)
        if len(combined) < min_results and fallback_pool:
            fallback_pool.sort(key=lambda pair: -pair[0])
            needed = min_results - len(combined)
            combined.extend(fallback_pool[:needed])

        return combined, len(lex_hits)
