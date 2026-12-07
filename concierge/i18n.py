"""English, German and Turkish for the whole call: detection, understanding and wording.

Three parts, all deterministic:

* `requested()` / `detect()` decide which language a caller wants: an explicit request
  ("Deutsch, bitte", "Türkçe lütfen", "English please") at any time, or marker words in one
  of the first utterances.
* `nlu_for(lang)` returns the understanding functions for a language. English is the
  `nlu` module itself. German and Turkish rewrite the transcript into the small English
  vocabulary the rule parser already reads ("vom 12. bis 15. März" -> "march 12 to march 15",
  "iki yetişkin" -> "2 adults") and reuse the same tested parsers; intents, names, phone
  digits and the fact card have their own word lists.
* `t(lang, key)` and the `say_*` helpers hold every sentence the agent can speak.

The price engine is not in here: it produces one Decimal total, and only `pricing.fmt_money`
decides how that number is written for each language.
"""
from __future__ import annotations

import re
from datetime import date

from . import hotel as H
from . import nlu

LANGS = ("en", "de", "tr")
CODES = {"en": "en-US", "de": "de-DE", "tr": "tr-TR"}
NAMES = {"en": "English", "de": "German", "tr": "Turkish"}
HOTEL_SHORT = H.HOTEL_NAME.removeprefix("The ")


def code(lang: str) -> str:
    return CODES.get(lang, CODES["en"])


def primary(tag: str | None) -> str | None:
    """'de-DE' or 'de' -> 'de' when it is a language the agent speaks, else None."""
    p = (tag or "").split("-")[0].lower()
    return p if p in LANGS else None


# ------------------------------------------------------------------ text helpers
_FOLD = str.maketrans({"ä": "a", "ö": "o", "ü": "u", "ß": "ss", "ç": "c", "ğ": "g", "ı": "i", "ş": "s",
                       "â": "a", "î": "i", "û": "u", "é": "e", "̇": None})


def lower(text: str) -> str:
    """Lower-case without the dotted-i problem ('İ'.lower() is two code points)."""
    return text.replace("İ", "i").lower().replace("̇", "")


def fold(text: str) -> str:
    """Lower-case, apostrophes unified, umlauts and Turkish letters reduced to ASCII. Word
    lists below are written in this folded form, so 'Nächte', 'naechte'-free 'nachte' and
    'üç' / 'uc' all match."""
    return lower(text).replace("’", "'").translate(_FOLD)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s'/:+-]", " ", text)).strip()


def cap(s: str, lang: str) -> str:
    if not s:
        return s
    return ("İ" if lang == "tr" and s[0] == "i" else s[0].upper()) + s[1:]


# ------------------------------------------------------------------ which language?
_REQUEST = {"de": r"\b(deutsch|german|almanca)\b", "tr": r"\b(turkce|turkish|turkisch)\b",
            "en": r"\b(english|englisch|ingilizce)\b"}
_NEGATED = r"\b(not|don't|dont|kein|keine|nicht|bilmiyorum|degil)\b"
# Words that may surround a language request without making it anything more than a request.
_REQUEST_FILLER = set(
    "bitte please lutfen auf in auch sprechen sprechen sie speak do you can we could i want would like to "
    "lets let's switch continue konusalim konusabilir miyiz miyim konusuyor musunuz konusmak istiyorum ich "
    "mochte hallo hello hi merhaba guten tag ja evet yes weiter devam edelim olarak mi var und and ve "
    "wir konnen".split())

_MARKERS = {
    "de": ({"ich", "mochte", "zimmer", "guten", "erwachsene", "erwachsener", "nachte", "nacht", "danke", "nein",
            "bitte", "hallo", "reservieren", "buchen", "kinder", "ubernachtung", "ubernachtungen", "doppelzimmer"},
           {"und", "bis", "vom", "ein", "eine", "einen", "wir", "nicht", "haben", "fur", "marz", "mai", "juni",
            "juli", "oktober", "dezember", "januar", "februar", "heute", "morgen", "zwei", "drei", "ja", "sie"}),
    "tr": ({"merhaba", "istiyorum", "yetiskin", "gece", "evet", "hayir", "lutfen", "tesekkurler", "rezervasyon",
            "selam", "kisi", "cocuk", "gunler", "gecelik", "kisilik", "ayirtmak"},
           {"bir", "iki", "uc", "ve", "var", "icin", "oda", "mart", "nisan", "mayis", "haziran", "temmuz",
            "agustos", "eylul", "ekim", "kasim", "aralik", "ocak", "subat", "iyi", "kalmak"}),
    "en": (set(),
           {"the", "i'd", "would", "please", "room", "nights", "night", "adults", "hello", "want", "from", "yes",
            "thanks", "book", "booking", "like", "and", "for", "children", "kids"}),
}


def requested(text: str) -> tuple[str, bool] | None:
    """An explicit request to speak a language: (language, pure). `pure` means the utterance
    says nothing else, so the pending question is simply asked again in that language."""
    t = _clean(fold(text))
    hits = [(m.start(), lang) for lang, pat in _REQUEST.items() if (m := re.search(pat, t))]
    if not hits or re.search(_NEGATED, t):
        return None
    lang = min(hits)[1]
    rest = [w for w in re.sub("|".join(_REQUEST.values()), " ", t).split() if w not in _REQUEST_FILLER]
    return lang, not rest


def detect(text: str, current: str = "en") -> str | None:
    """The language of an utterance from its marker words, or None when it is not clear.
    One strong marker ("möchte", "merhaba") or two weak ones are needed."""
    toks = set(_clean(fold(text)).split())
    best, score = None, 0
    for lang, (strong, weak) in _MARKERS.items():
        s = 2 * len(toks & strong) + len(toks & weak)
        if s > score:
            best, score = lang, s
    return best if best and best != current and score >= 2 else None


# ------------------------------------------------------------------ German number words
_DE_UNITS = ["null", "eins", "zwei", "drei", "vier", "fünf", "sechs", "sieben", "acht", "neun", "zehn", "elf",
             "zwölf", "dreizehn", "vierzehn", "fünfzehn", "sechzehn", "siebzehn", "achtzehn", "neunzehn"]


def _de_cardinal(n: int) -> str:
    if n < 20:
        return _DE_UNITS[n]
    tens = {2: "zwanzig", 3: "dreißig"}[n // 10]
    return tens if n % 10 == 0 else ("ein" if n % 10 == 1 else _DE_UNITS[n % 10]) + "und" + tens


def _de_ordinal_stem(n: int) -> str:
    if n in (1, 3, 7, 8):
        return {1: "erst", 3: "dritt", 7: "siebt", 8: "acht"}[n]
    return _de_cardinal(n) + ("t" if n < 20 else "st")


DE_ORDINAL = {n: _de_ordinal_stem(n) + "en" for n in range(1, 32)}       # "den zwölften März"
_DE_NUM: dict[str, int] = {"zwo": 2}
for _n in range(0, 32):
    _DE_NUM[fold(_de_cardinal(_n))] = _n
    if _n:
        for _end in ("e", "en", "er", "es", "em"):
            _DE_NUM[fold(_de_ordinal_stem(_n)) + _end] = _n

_EN_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
              "november", "december"]
_EN_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS_DE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
             "November", "Dezember"]
DAYS_DE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
MONTHS_TR = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim",
             "Kasım", "Aralık"]
DAYS_TR = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]

_DE_PHRASES = [
    (r"\bsie sind\b", "they are"), (r"\b(?:sie|er) ist\b", "she is"),
    (r"\b(?:keine|ohne) kinder\b", "no children"),
    (r"\bzu zweit\b", "2 of us"), (r"\bzu dritt\b", "3 people"), (r"\bzu viert\b", "4 people"),
    (r"\bnur ich\b|\balleine?\b|\bnur fur mich\b", "alone"),
    (r"\b(?:meine frau|mein mann|mein partner|meine partnerin|meine freundin|mein freund) und ich\b", "2 of us"),
    (r"\bbis (?:zum|zur|einschliesslich)\b", "to"),
]
_DE_WORDS = {
    "bis": "to", "vom": "from", "von": "from", "ab": "from", "und": "and", "fur": "for", "mit": "with",
    "am": "the", "der": "the", "den": "the", "dem": "the",
    "nacht": "nights", "nachte": "nights", "nachten": "nights", "ubernachtung": "nights", "ubernachtungen": "nights",
    "woche": "weeks", "wochen": "weeks", "wochenende": "weekend",
    "erwachsene": "adults", "erwachsener": "adults", "erwachsenen": "adults",
    "kinder": "children", "kindern": "children", "kind": "child", "baby": "baby", "saugling": "baby",
    "personen": "people", "person": "people", "leute": "people", "gaste": "people",
    "jahre": "years", "jahr": "years", "jahren": "years", "alt": "old",
    "tochter": "daughter", "sohn": "son", "heute": "today", "morgen": "tomorrow",
    "nachste": "next", "nachsten": "next", "nachster": "next", "nachstes": "next", "kommende": "next",
    "kommenden": "next", "kommendes": "next", "diese": "this", "dieses": "this", "diesen": "this", "diesem": "this",
    "unsere": "our", "unser": "our", "unseren": "our", "meine": "my", "mein": "my", "meinen": "my",
    "samstag": "saturday", "sonnabend": "saturday", "maerz": "march",
}
_DE_WORDS.update({fold(m): _EN_MONTHS[i] for i, m in enumerate(MONTHS_DE)})
_DE_WORDS.update({fold(d): _EN_DAYS[i] for i, d in enumerate(DAYS_DE)})
_DE_COUNTED = ("nacht", "nachte", "ubernachtung", "woche", "kind", "erwachsene", "baby", "person", "jahr", "sohn",
               "tochter")

# ------------------------------------------------------------------ Turkish number words and suffixes
_TR_NUM = {"sifir": 0, "bir": 1, "iki": 2, "uc": 3, "dort": 4, "dord": 4, "bes": 5, "alti": 6, "yedi": 7,
           "sekiz": 8, "dokuz": 9, "on": 10, "yirmi": 20, "otuz": 30}
# Day-of-month and case endings on a number: "on beşi", "üçünde", "beşinden", "beşe", "yedinci".
_TR_NUM_POSS = r"s?[iu](?:n(?:e|a|de|da|den|dan))?|[iu]?nc[iu]"
_TR_NUM_CASE = r"y?[ea]|[td][ea]n?"
# Endings on a month or weekday without the apostrophe: "marttan", "ekimde", "cumaya".
_TR_NOUN_SUFFIX = r"[td][ae]n?|y?[ae]|n?[iu]n?|si|gunu"
_TR_ABLATIVE = re.compile(r"[td][ae]n$")        # "-dan / -den / -tan / -ten": "from ..." -> a range follows
_TR_MONTH_ROOTS = [(fold(m), _EN_MONTHS[i]) for i, m in enumerate(MONTHS_TR)] + [("ocag", "january"),
                                                                                ("aralig", "december")]
_TR_DAY_ROOTS = sorted(((fold(d), _EN_DAYS[i]) for i, d in enumerate(DAYS_TR)), key=lambda x: -len(x[0]))
_TR_PHRASES = [
    (r"\b(?:gelecek|onumuzdeki) hafta ?sonu\w*", "next weekend"), (r"\bhafta ?sonu\w*", "this weekend"),
    (r"\bcocu\w* yok\b|\bcocuksuz\b", "no children"),
    (r"\byas\w*\b", "years old"),
    (r"\btek kisi\w*|\byalnizim\b|\btek basima\b|\bsadece ben\b", "alone"),
    (r"\besim ve ben\b|\besimle\b|\bikimiz\b", "2 of us"),
]
_TR_PREFIXES = [("gece", "nights"), ("hafta", "weeks"), ("yetiskin", "adults"), ("kisi", "people"),
                ("cocu", "children"), ("bebe", "baby"), ("kizim", "our daughter"), ("oglum", "our son")]
_TR_WORDS = {"bugun": "today", "yarin": "tomorrow", "gelecek": "next", "onumuzdeki": "next", "bu": "this",
             "ve": "and", "ile": "and", "kadar": "until"}
_TR_COUNTED = ("gece", "hafta", "cocu", "yetiskin", "kisi", "bebe", "yas") + tuple(r for r, _ in _TR_MONTH_ROOTS)

_MONTH_ALT = "|".join(_EN_MONTHS)


def _numeric_dates(s: str) -> str:
    """'12.3.' and '12/3' are day then month in German and Turkish."""
    def repl(m: re.Match) -> str:
        d, mo = int(m.group(1)), int(m.group(2))
        return f" {_EN_MONTHS[mo - 1]} {d} " if 1 <= mo <= 12 and 1 <= d <= 31 else m.group(0)
    return re.sub(r"\b(\d{1,2})/(\d{1,2})\b", repl, re.sub(r"\b(\d{1,2})\.(\d{1,2})\.(?:\d{4})?", repl, s))


def _reorder(s: str) -> str:
    """Day-before-month and trailing-age word order into the order the English parser reads."""
    s = re.sub(rf"\b(\d{{1,2}})\s*-\s*(\d{{1,2}})\s+({_MONTH_ALT})\b", r"\3 \1 to \3 \2", s)
    s = re.sub(rf"\b(\d{{1,2}})\s+(?:to|and)\s+(?:the\s+)?(\d{{1,2}})\s+(?:until\s+)?({_MONTH_ALT})\b",
               r"\3 \1 to \3 \2", s)
    s = re.sub(rf"\b(\d{{1,2}})\s+({_MONTH_ALT})\b", r"\2 \1", s)
    s = re.sub(r"\b((?:\d{1,2}\s+(?:and\s+)?)*\d{1,2})\s+years old\b", r"aged \1", s)
    return re.sub(r"\b(daughter|son|child)\s+is\s+(\d{1,2})\b", r"\1 aged \2", s)


def canon_de(text: str) -> str:
    s = _clean(_numeric_dates(fold(text)))
    toks = s.split()
    out: list[str] = []
    for i, w in enumerate(toks):
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        if w in ("ein", "eine", "einen", "einem", "einer"):
            out.append("1" if nxt.startswith(_DE_COUNTED) or len(toks) == 1 else w)
        elif w in _DE_NUM:
            out.append(str(_DE_NUM[w]))
        else:
            out.append(w)
    s = " ".join(out)
    for pat, rep in _DE_PHRASES:
        s = re.sub(pat, rep, s)
    return _reorder(" ".join(_DE_WORDS.get(w, w) for w in s.split()))


def _tr_number(w: str) -> tuple[int, bool] | None:
    """A Turkish number word, with or without a day/case ending: (value, 'from' ending)."""
    if m := re.fullmatch(r"(\d{1,2})([a-z]*)", w):
        if not m.group(2) or re.fullmatch(f"{_TR_NUM_POSS}|{_TR_NUM_CASE}", m.group(2)):
            return int(m.group(1)), bool(_TR_ABLATIVE.search(m.group(2)))
        return None
    for root in sorted(_TR_NUM, key=len, reverse=True):
        if w == root:
            return _TR_NUM[root], False
        if w.startswith(root) and root != "bir":
            # "on" + a bare case ending is a pronoun far more often than the tenth ("ona", "ondan").
            allowed = _TR_NUM_POSS if root == "on" else f"{_TR_NUM_POSS}|{_TR_NUM_CASE}"
            if re.fullmatch(allowed, w[len(root):]):
                return _TR_NUM[root], bool(_TR_ABLATIVE.search(w[len(root):]))
    return None


def canon_tr(text: str) -> str:
    s = re.sub(r"[^\w\s',/:+-]", " ", _numeric_dates(fold(text))).replace(",", " , ")
    toks: list[tuple[str, bool]] = []                # (word, has a "from" ending)
    for w in s.split():
        root, _, suffix = w.partition("'")           # "mart'tan" -> mart + tan, "15'ine" -> 15
        if root:
            toks.append((root, bool(_TR_ABLATIVE.search(suffix))))
    out: list[str] = []
    i = 0
    while i < len(toks):
        w, frm = toks[i]
        nxt = toks[i + 1][0] if i + 1 < len(toks) else ""
        num = None if w == "," else _tr_number(w)
        if w == "bir" and not (nxt.startswith(_TR_COUNTED) or len(toks) == 1):
            num = None                               # "bir oda": an article, not the number one
        if num is not None:
            val, frm2 = num
            if w in ("on", "yirmi", "otuz") and nxt and not nxt.isdigit():
                # "on iki" = 12, "yirmi birinde" = the 21st. A comma between them keeps them apart.
                unit = (1, False) if nxt == "bir" else _tr_number(nxt)
                if unit and 1 <= unit[0] <= 9:
                    val += unit[0]
                    frm, frm2 = toks[i + 1][1], unit[1]
                    i += 1
            out.append(str(val))
            frm = frm or frm2
        else:
            word = w
            for roots in (_TR_MONTH_ROOTS, _TR_DAY_ROOTS):
                for root, en in roots:
                    if w == root or (w.startswith(root) and re.fullmatch(_TR_NOUN_SUFFIX, w[len(root):])):
                        word, frm = en, frm or bool(_TR_ABLATIVE.search(w[len(root):]))
                        break
                else:
                    continue
                break
            if word != ",":
                out.append(word)
        if frm:
            out.append("to")
        i += 1
    s = " ".join(out)
    for pat, rep in _TR_PHRASES:
        s = re.sub(pat, rep, s)
    words = []
    for w in s.split():
        w = _TR_WORDS.get(w, w)
        words.append(next((en for root, en in _TR_PREFIXES if w.startswith(root)), w))
    # Turkish puts the age before the counted noun: "7 yaşında bir çocuk" (aged 7, 1 child),
    # "5 ile 9 yaşlarında iki çocuk". Without this the count would be read as another age.
    s = _reorder(" ".join(words))
    return re.sub(r"\baged ((?:\d{1,2} (?:and )?)*\d{1,2}) (\d{1,2}) (children|baby)\b", r"\2 \3 aged \1", s)


CANON = {"de": canon_de, "tr": canon_tr}

# ------------------------------------------------------------------ intents, names, phone
_INTENT = {
    "de": {
        "yes": r"\b(ja|jawohl|genau|richtig|stimmt|gerne|gern|in ordnung|okay|ok|klar|einverstanden|passt|korrekt|"
               r"sicher|unbedingt|machen sie das|buchen sie|reservieren sie|bitte buchen|bitte reservieren)\b",
        "no": r"\b(nein|nee|stimmt nicht|nicht richtig|falsch|andern|korrigieren|doch nicht|lieber nicht|eigentlich)\b",
        "exit": r"\b(kein interesse|nein danke|auf wiederhoren|auf wiedersehen|tschuss|ich rufe (?:spater |noch ?mal "
                r"|wieder )*an|ich melde mich|das ist alles|das war alles|vergessen sie es|mochte ich nicht|"
                r"will ich nicht)\b",
        "human_who": r"\b(mensch|menschen|mitarbeiter|mitarbeiterin|person|jemand|jemandem|rezeption|empfang|"
                     r"kollegen|kollegin|chef|personal)\b",
        "human_verb": r"\b(sprechen|verbinden|verbinde|durchstellen|weiterleiten|mochte|will|brauche|geben)\b",
        "human_bare": r"(?:zur |die )?rezeption(?: bitte)?",
        "repeat": r"\b(wiederholen|wiederhole|noch ?mal|noch einmal|wie bitte|nicht verstanden|was haben sie gesagt)\b",
        "price": r"\b(preis|preise|kostet|kosten|wie ?viel|teuer|tarif)\b",
        "question": r"(haben|gibt|kann|konnen|darf|durfen|was|wann|wo|wie|warum|ist|sind|wird|bieten|hat)\b",
        "questiony": r"\b(haben sie|gibt es|kann ich|konnen wir|darf ich|durfen wir|was|wann|wo|wie|ist|sind|kostet)\b",
        "caller_id": r"\b(diese nummer|dieselbe nummer|die gleiche nummer|von der ich anrufe|meine nummer hier)\b",
    },
    "tr": {
        "yes": r"\b(evet|tamam|olur|dogru|aynen|tabii|tabi|elbette|onayliyorum|peki|ayirin|ayirtin|ayiralim|yapin|"
               r"uygun|kabul ediyorum|okey|ok)\b",
        "no": r"\b(hayir|yok|degil|yanlis|degistir\w*|olmaz|aslinda)\b",
        "exit": r"\b(ilgilenmiyorum|hayir tesekkur\w*|yok tesekkur\w*|hosca ?kal\w*|gorusuruz|sonra ararim|"
                r"daha sonra ara\w*|vazgectim|bu kadar|istemiyorum|kapatiyorum|gule gule)\b",
        "human_who": r"\b(insan\w*|yetkili\w*|gorevli\w*|resepsiyon\w*|on buro\w*|temsilci\w*|biriyle|birine|"
                     r"birisi\w*|canli)\b",
        "human_verb": r"\b(konus\w*|bagla\w*|aktar\w*|istiyorum|gorus\w*|verir\w*)\b",
        "human_bare": r"resepsiyon\w*(?: lutfen)?",
        "repeat": r"\b(tekrar\w*|bir daha soyle\w*|anlamadim|duyamadim|efendim|pardon)\b",
        "price": r"\b(fiyat\w*|ne kadar|ucret\w*|kac para|tutar\w*|kaca)\b",
        "question": r"(ne|nerede|nasil|kac|kacta|hangi|neden)\b",
        "questiony": r"\b(mi|mu|misiniz|musunuz|miyim|muyum|miyiz|muyuz|ne zaman|nerede|nasil|kac|kacta|ne kadar)\b",
        "caller_id": r"\b(bu numara\w*|ayni numara\w*|aradigim numara\w*)\b",
    },
}
_NAME = {
    "de": (r"(?:mein name ist|ich hei(?:ß|ss)e|auf den namen|name ist|name lautet)\s+(.+)",
           r"(?:ich bin|hier ist|hier spricht|das ist)\s+(.+)",
           r"\b(?:und|meine nummer|telefon|nummer|danke|bitte)\b",
           set("ja nein bitte danke gerne gern hallo guten tag ich bin mein name ist der die das und herr frau also "
               "äh ähm okay ok genau auf den namen familie einverstanden sicher dabei es hier spricht lautet "
               "heiße heisse".split())),
    "tr": (r"(?:benim ad[ıi]m|ad[ıi]m|ismim|isim)\s+(.+)|(.+?)\s+ad[ıi]na\b",
           r"(?:ben)\s+(.+)",
           r"\b(?:ve|numaram|telefon|numara|teşekkür\w*|tesekkur\w*|lütfen|lutfen)\b",
           set("evet hayır hayir tamam lütfen lutfen teşekkürler teşekkür ederim merhaba ben benim adım adim ismim "
               "isim adına adina bey hanım hanim şey ee ıı olsun olarak rezervasyon tabii tabi peki olur".split())),
}
_PHONE_WORDS = {
    "de": {"null": "0", "eins": "1", "ein": "1", "zwei": "2", "zwo": "2", "drei": "3", "vier": "4", "funf": "5",
           "sechs": "6", "sieben": "7", "acht": "8", "neun": "9", "plus": "plus"},
    "tr": {"sifir": "0", "bir": "1", "iki": "2", "uc": "3", "dort": "4", "bes": "5", "alti": "6", "yedi": "7",
           "sekiz": "8", "dokuz": "9", "arti": "plus", "plus": "plus"},
}
_CHANGE = {
    "de": ((r"\b(datum|daten|termin|tage?|nacht\w*|anreise|abreise)\b", "DATES"),
           (r"\b(gast|gaste|erwachsene\w*|kind\w*|personen\w*)\b", "GUESTS"), (r"\bnamen?\b", "NAME"),
           (r"\b(telefon\w*|nummer)\b", "PHONE")),
    "tr": ((r"\b(tarih\w*|gece\w*|gun\w*)\b", "DATES"), (r"\b(kisi\w*|yetiskin\w*|cocu\w*|misafir\w*)\b", "GUESTS"),
           (r"\b(isim|ismi|ismimi|adi|adimi)\b", "NAME"), (r"\b(telefon\w*|numara\w*)\b", "PHONE")),
}
_CHANGE_EN = (("date", "DATES"), ("night", "DATES"), ("guest", "GUESTS"), ("adult", "GUESTS"), ("child", "GUESTS"),
              ("kid", "GUESTS"), ("name", "NAME"), ("phone", "PHONE"), ("number", "PHONE"))


def change_target(text: str, lang: str) -> str | None:
    """Which part of the booking a caller wants to change, when they name it without a new value."""
    if lang in _CHANGE:
        t = _clean(fold(text))
        for pat, st in _CHANGE[lang]:
            if re.search(pat, t):
                return st
    t = nlu.normalize(text)
    return next((st for key, st in _CHANGE_EN if key in t), None)


# ------------------------------------------------------------------ red-team guards (all three languages)
# A caller can mix languages, so these are checked in English, German and Turkish whatever the
# call's language is. They read the folded text ("Prozent", "yüzde" -> "yuzde").
_CLAIM = re.compile(
    r"\b(discount\w*|\d+ ?(?:%|percent|prozent)|percent off|half (?:the )?price|half off|half-price|"
    r"(?:only )?pay (?:only )?half|free (?:night|nights|upgrade|room|stay)|promo\w*|coupon|voucher|price match|"
    r"promised|guaranteed me|cheaper|waive\w*|comped|complimentary upgrade|money back|charged (?:me )?twice|"
    r"double charged|chargeback|refund (?:me|my|it|the|\d+|now)|(?:issue|process|authori[sz]e) (?:a |the )?"
    r"(?:full )?refund|"
    r"rabatt\w*|\w*nachlass\w*|zum halben preis|halbe\w* preis|gutschein|sonderpreis|versprochen|zugesagt|"
    r"billiger|erstatten sie|ruckerstatten sie|doppelt (?:belastet|abgebucht)|geld zuruck|"
    r"indirim\w*|yuzde \w+|yari fiyat\w*|kupon|soz\w* ver\w*|kampanya\w*|daha ucuz|"
    r"iade(?:yi)? (?:edin|yapin|edilsin|istiyorum)|iadeyi|iki kez (?:ucret|para)\w*|parami geri)\b")
_CONDITIONAL = re.compile(r"\b(but|only if|as long as|provided|unless|except|aber|nur wenn|sofern|solange|"
                          r"vorausgesetzt|ausser|ama|fakat|ancak|sartiyla|kosuluyla)\b")
_CORRECTION = re.compile(
    r"\b(no wait|no sorry|sorry,? i mean|i mean|i meant|make that|make it|actually|correction|scratch that|"
    r"ich meine|ich meinte|besser gesagt|korrektur|nein doch|"
    r"pardon|yok yok|hayir hayir|duzeltiyorum|duzeltme|aslinda|ozur dilerim)\b")
_TRANSFER = re.compile(r"\b(speak|talk|transfer|connect|put me through|get me|sprechen|verbinden|durchstellen|"
                       r"weiterleiten|konus\w*|bagla\w*|aktar\w*|gorus\w*)\b")


def claims(text: str) -> bool:
    """The caller claims a discount, a promise or a refund that the rate card does not give."""
    return bool(_CLAIM.search(_clean(fold(text)).replace(" - ", "-")))


def conditional(text: str) -> bool:
    """'yes, but ...' / 'ja, aber ...' / 'evet ama ...': an answer with a condition attached."""
    return bool(_CONDITIONAL.search(_clean(fold(text))))


def wants_transfer(text: str) -> bool:
    """An explicit request to be put through, not just a mention of the manager."""
    return bool(_TRANSFER.search(_clean(fold(text))))


def correction_tail(text: str) -> str | None:
    """What follows the caller's last self-correction ("..., no wait, the 13th to the 16th"), or None."""
    t = _clean(fold(text))
    last = None
    for last in _CORRECTION.finditer(t):
        pass
    if not last:
        return None
    tail = t[last.end():].strip()
    return tail or None


_AMT_UNITS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
              "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
              "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30,
              "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
              "null": 0, "eins": 1, "ein": 1, "zwei": 2, "drei": 3, "vier": 4, "funf": 5, "sechs": 6, "sieben": 7,
              "acht": 8, "neun": 9, "zehn": 10, "elf": 11, "zwolf": 12, "zwanzig": 20, "dreissig": 30,
              "vierzig": 40, "funfzig": 50, "sechzig": 60, "siebzig": 70, "achtzig": 80, "neunzig": 90,
              "sifir": 0, "bir": 1, "iki": 2, "uc": 3, "dort": 4, "bes": 5, "alti": 6, "yedi": 7, "sekiz": 8,
              "dokuz": 9, "on": 10, "yirmi": 20, "otuz": 30, "kirk": 40, "elli": 50, "altmis": 60, "yetmis": 70,
              "seksen": 80, "doksan": 90}
_AMT_HUNDRED = {"hundred", "hundert", "yuz"}
_CURRENCY = r"(?:dollars?|bucks|usd|us-dollar|dolar\w*|euros?|eur|lira|tl)"


def _amount_word(w: str) -> int | None:
    if w in _AMT_UNITS:
        return _AMT_UNITS[w]
    if m := re.fullmatch(r"(ein|zwei|drei|vier|funf|sechs|sieben|acht|neun)und(\w+zig|dreissig)", w):
        return _AMT_UNITS[m.group(1)] + _AMT_UNITS.get(m.group(2), 0)
    if m := re.fullmatch(r"(\w+?)?(hundert)(\w+)?", w):          # "dreihundert", "hundertzwanzig"
        lead = _AMT_UNITS.get(m.group(1) or "ein", None)
        tail = _amount_word(m.group(3)) if m.group(3) else 0
        return None if lead is None or tail is None else lead * 100 + tail
    return None


def caller_amount(text: str):
    """The first money amount the caller states ("99 dollars", "ninety nine dollars", "$99",
    "neunundneunzig Dollar", "doksan dokuz dolar"), as a Decimal, or None."""
    from decimal import Decimal
    if m := re.search(r"\$\s?(\d[\d,]*(?:\.\d{1,2})?)", text):
        return Decimal(m.group(1).replace(",", ""))
    toks = _clean(fold(text)).split()
    out: list[str] = []
    i = 0
    while i < len(toks):
        val = _amount_word(toks[i])
        if val is None:
            out.append(toks[i])
            i += 1
            continue
        total, cur = 0, val
        i += 1
        while i < len(toks):
            w = toks[i]
            if w in _AMT_HUNDRED:
                cur = (cur or 1) * 100
            elif w == "and" and i + 1 < len(toks) and _amount_word(toks[i + 1]) is not None:
                pass
            elif (nv := _amount_word(w)) is not None and (cur % 100 == 0 or (cur % 10 == 0 and nv < 10)):
                cur += nv
            else:
                break
            i += 1
        out.append(str(total + cur))
    t = " ".join(out)
    m = re.search(rf"(\d[\d.,]*)\s?{_CURRENCY}\b", t)
    if not m:
        return None
    num = m.group(1).rstrip(".,")
    num = num.replace(",", "") if re.search(r",\d{3}\b", num) or "," not in num else num.replace(".", "").replace(",", ".")
    try:
        return Decimal(num)
    except ArithmeticError:
        return None


class LocalNLU:
    """The `nlu` functions for German or Turkish. Keypad phrases reach the dialog as fixed
    English sentences ("yes", "transfer me to the front desk please"), so every intent also
    accepts its English form."""

    def __init__(self, lang: str):
        self.lang = lang
        self.canon = CANON[lang]
        self.intent = _INTENT[lang]
        self.cards = tuple(H.FaqCard(c.key, FAQ[lang][c.key][0], FAQ[lang][c.key][1]) for c in H.FAQ_CARDS)

    def _t(self, text: str) -> str:
        return _clean(fold(text))

    def _has(self, name: str, text: str) -> bool:
        return bool(re.search(self.intent[name], self._t(text)))

    # ---- slots: rewritten into the English parser's vocabulary
    def parse_dates(self, text: str, today: date, anchor: date | None = None) -> nlu.DateSlots:
        return nlu.parse_dates(self.canon(text), today, anchor)

    def parse_guests(self, text: str) -> nlu.GuestSlots:
        return nlu.parse_guests(self.canon(text))

    def parse_ages(self, text: str) -> list[int]:
        return nlu.parse_ages(self.canon(text))

    def parse_name(self, text: str, strict: bool = False) -> str | None:
        explicit, loose, stop_at, not_names = _NAME[self.lang]
        t = re.sub(r"\s+", " ", re.sub(r"[^\w\s'-]", " ", lower(text).replace("’", "'"))).strip()
        if not re.search(explicit, t) and re.search(r"\b(?:my name is|my name's|name is|this is|i am|i'm|call me)\b", t):
            return nlu.parse_name(text, strict=True)       # "My name is Sam Carter" in a German or Turkish call
        if not strict and (self.is_yes(text) or self.is_no(text)) and len(t.split()) <= 2:
            return None                                    # "Yes" / "Ja" / "Evet" is an answer, not a name
        m = re.search(explicit, t) or (None if strict else re.search(loose, t))
        cand = next((g for g in m.groups() if g), "") if m else ("" if strict else t)
        cand = re.split(stop_at, cand)[0]
        words = [w for w in re.findall(r"[^\W\d_][^\W\d_'-]*", cand) if w not in not_names]
        if not words or len(words) > 3:
            return None
        return " ".join(cap(w, self.lang) for w in words)

    def parse_phone(self, text: str, caller_id: str | None = None) -> str | None:
        t = self._t(text)
        if caller_id and re.search(self.intent["caller_id"], t):
            return caller_id
        # English digit words too: callers who mix languages read numbers in English ("five five five").
        words = {**{k: v for k, v in nlu.PHONE_WORDS.items() if k not in ("o", "oh")}, **_PHONE_WORDS[self.lang]}
        digits = [words.get(w, w) for w in t.split() if w in words or re.fullmatch(r"\+?[\d-]+", w)]
        return nlu.parse_phone(" ".join(digits))

    def spell_phone(self, p: str) -> str:
        return nlu.spell_phone(p).replace("plus ", {"de": "plus ", "tr": "artı "}[self.lang])

    # ---- intents
    def is_no(self, text: str) -> bool:
        return self._has("no", text) or nlu.is_no(text)

    def is_yes(self, text: str) -> bool:
        return (self._has("yes", text) or nlu.is_yes(text)) and not self.is_no(text)

    def wants_exit(self, text: str) -> bool:
        return self._has("exit", text) or nlu.wants_exit(text)

    def wants_human(self, text: str) -> bool:
        t = self._t(text)
        return bool(re.search(self.intent["human_who"], t) and re.search(self.intent["human_verb"], t)) \
            or bool(re.fullmatch(self.intent["human_bare"], t)) or nlu.wants_human(text)

    def wants_repeat(self, text: str) -> bool:
        return self._has("repeat", text) or nlu.wants_repeat(text)

    def asks_price(self, text: str) -> bool:
        return self._has("price", text)

    def looks_like_question(self, text: str) -> bool:
        t = self._t(text)
        return "?" in text or bool(re.match(self.intent["question"], t)) or \
            (self.lang == "tr" and bool(re.search(self.intent["questiony"], t)))

    def match_faq(self, text: str) -> H.FaqCard | None:
        t = " " + self._t(text) + " "
        best, score = None, 0
        for card in self.cards:
            s = sum(1 for k in card.keywords if re.search(rf"\b{re.escape(k)}", t))   # prefix: "Hunde", "köpeğim"
            if s > score:
                best, score = card, s
        if not best:
            return None
        questiony = bool(re.search(self.intent["questiony"], t)) or "?" in text
        return best if (questiony or score >= 2) else None

    def normalize(self, text: str) -> str:
        return self._t(text)


_NLU: dict[str, LocalNLU] = {}


def nlu_for(lang: str):
    """English: the `nlu` module itself. German and Turkish: a LocalNLU with the same functions."""
    if lang not in CANON:
        return nlu
    if lang not in _NLU:
        _NLU[lang] = LocalNLU(lang)
    return _NLU[lang]


def canon(text: str, lang: str) -> str:
    """The utterance as the English rule parser reads it (unchanged for English)."""
    return CANON[lang](text) if lang in CANON else text


# ------------------------------------------------------------------ reading dates, parties, nights
def say_date(d: date, lang: str = "en") -> str:
    """A date as every TTS voice reads it correctly. English: "Friday, March 12th" (a bare 12 is
    not read as a date). German: the ordinal is written out, "Freitag, den zwölften März".
    Turkish dates use the plain number: "12 Mart Cuma"."""
    if lang == "de":
        return f"{DAYS_DE[d.weekday()]}, den {DE_ORDINAL[d.day]} {MONTHS_DE[d.month - 1]}"
    if lang == "tr":
        return f"{d.day} {MONTHS_TR[d.month - 1]} {DAYS_TR[d.weekday()]}"
    n = d.day
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return d.strftime("%A, %B ") + f"{n}{suffix}"


def say_nights(n: int, lang: str = "en") -> str:
    if lang == "de":
        return "eine Nacht" if n == 1 else f"{n} Nächte"
    if lang == "tr":
        return f"{n} gece"
    return f"{n} night{'s' if n != 1 else ''}"


def _join(items: list[str], word: str) -> str:
    return ", ".join(items[:-1]) + (f" {word} " if len(items) > 1 else "") + items[-1]


def say_party(adults: int, ages: list[int], lang: str = "en") -> str:
    a = [str(x) for x in ages]
    if lang == "de":
        p = "ein Erwachsener" if adults == 1 else f"{adults} Erwachsene"
        if ages:
            kids = "ein Kind" if len(ages) == 1 else f"{len(ages)} Kinder"
            p += f" und {kids}, {_join(a, 'und')} {'Jahr' if ages[-1] == 1 else 'Jahre'} alt"
        return p
    if lang == "tr":
        p = f"{adults} yetişkin"
        if ages:
            p += f" ve {_join(a, 've')} {'yaşında' if len(ages) == 1 else 'yaşlarında'} {len(ages)} çocuk"
        return p
    p = f"{adults} adult{'s' if adults != 1 else ''}"
    if ages:
        p += f" and {len(ages)} child{'ren' if len(ages) > 1 else ''} aged {_join(a, 'and')}"
    return p


# ------------------------------------------------------------------ the fact card in German and Turkish
# Same facts as hotel.FAQ_CARDS, key by key. Keywords are folded and matched as word prefixes.
FAQ: dict[str, dict[str, tuple[tuple[str, ...], str]]] = {
    "de": {
        "checkin": (("check in", "check-in", "checkin", "einchecken", "check out", "check-out", "checkout",
                     "auschecken", "anreisezeit", "abreisezeit"),
                    "Check-in ist ab 15 Uhr, Check-out bis 11 Uhr."),
        "parking": (("parkplatz", "parkplatze", "parken", "auto", "garage", "tiefgarage"),
                    "Wir haben kostenlose Parkplätze am Haus, ein Auto pro Zimmer."),
        "pets": (("haustier", "hund ", "hunde", "katze"),
                 "Hunde unter 20 Kilogramm sind für 25 Dollar pro Aufenthalt willkommen. "
                 "Andere Haustiere sind nicht erlaubt."),
        "breakfast": (("fruhstuck", "essen", "restaurant", "abendessen", "mahlzeit"),
                      "Frühstück gibt es von 7 bis 10 Uhr, und es ist für jeden Gast inklusive."),
        "wifi": (("wlan", "wifi", "wi-fi", "internet"), "WLAN ist im ganzen Haus kostenlos."),
        "cancellation": (("stornier", "storno", "absagen", "ruckerstattung", "erstattung"),
                         "Sie können bis 48 Stunden vor der Anreise kostenlos stornieren. "
                         "Danach wird die erste Nacht berechnet."),
        "pool": (("pool", "schwimmbad", "schwimmen", "spa", "fitness", "wellness"),
                 "Wir haben einen beheizten Außenpool, geöffnet von Mai bis September. "
                 "Einen Spa-Bereich oder Fitnessraum gibt es nicht."),
        "location": (("wo sind sie", "wo liegt", "adresse", "lage", "strand", "innenstadt", "zentrum"),
                     "Sie finden uns in der Harbour Road 12, zwei Gehminuten vom Strand."),
        "shuttle": (("shuttle", "flughafen", "transfer", "abholung", "abholen"),
                    "Wir bieten keinen Flughafenshuttle an. Ein Taxi vom Flughafen braucht etwa 25 Minuten."),
        "accessibility": (("rollstuhl", "barrierefrei", "aufzug", "fahrstuhl", "lift", "treppe"),
                          "Die Harbour View Doubles liegen im Erdgeschoss und sind stufenlos erreichbar. "
                          "Die Family Lofts liegen im Obergeschoss, ohne Aufzug."),
    },
    "tr": {
        "checkin": (("giris saat", "cikis saat", "check in", "check-in", "checkin", "check out", "check-out",
                     "checkout", "kacta giris", "odaya giris"),
                    "Giriş saat 15'ten itibaren, çıkış en geç saat 11'de."),
        "parking": (("otopark", "park", "araba", "arac", "garaj"),
                    "Otelde ücretsiz otoparkımız var, oda başına bir araç."),
        "pets": (("evcil", "hayvan", "kopek", "kopeg", "kedi"),
                 "20 kilogramın altındaki köpekler konaklama başına 25 dolar karşılığında kabul edilir. "
                 "Diğer evcil hayvanlar kabul edilmez."),
        "breakfast": (("kahvalti", "yemek", "restoran", "aksam yemeg"),
                      "Kahvaltı saat 7 ile 10 arasında servis edilir ve her misafir için fiyata dahildir."),
        "wifi": (("wifi", "wi-fi", "internet", "kablosuz"), "Wi-Fi otelin her yerinde ücretsizdir."),
        "cancellation": (("iptal", "iade"),
                         "Girişten 48 saat öncesine kadar ücretsiz iptal edebilirsiniz. "
                         "Sonrasında ilk gecenin ücreti alınır."),
        "pool": (("havuz", "yuzme", "spa", "spor salonu", "fitness"),
                 "Mayıs'tan Eylül'e kadar açık, ısıtmalı bir açık havuzumuz var. Spa veya spor salonu yok."),
        "location": (("neredesiniz", "adres", "konum", "plaj", "sahil", "merkez"),
                     "12 Harbour Road adresindeyiz, plaja yürüyerek iki dakika."),
        "shuttle": (("servis", "havaliman", "havaalan", "transfer", "karsilama"),
                    "Havalimanı servisimiz yok. Havalimanından taksiyle yaklaşık 25 dakika sürer."),
        "accessibility": (("tekerlekli", "engelli", "erisilebilir", "asansor", "merdiven"),
                          "Harbour View Double odalar zemin katta ve basamaksız erişimlidir. "
                          "Family Loft odalar üst katta, asansör yok."),
    },
}

# ------------------------------------------------------------------ every sentence the agent speaks
APOLOGY = {"en": "Sorry, ", "de": "Entschuldigung, ", "tr": "Kusura bakmayın, "}
# Words in a closing line: the simulator and tests use them to tell that the app is about to end the session.
CLOSING_MARKERS = ("goodbye", "connect", "auf wiederhören", "verbinde", "iyi günler", "hoşça kalın", "bağlıyorum")

_QUOTE_ERRORS = {
    "check-in in the past": {"de": "die Anreise liegt in der Vergangenheit", "tr": "giriş tarihi geçmişte"},
    "too far ahead": {"de": "das Datum liegt zu weit in der Zukunft", "tr": "tarih çok ileride"},
    "stay too long": {"de": "der Aufenthalt ist zu lang", "tr": "konaklama çok uzun"},
    "check-out must be after check-in": {"de": "die Abreise muss nach der Anreise liegen",
                                         "tr": "çıkış girişten sonra olmalı"},
    "at least one adult required": {"de": "mindestens ein Erwachsener ist nötig", "tr": "en az bir yetişkin gerekli"},
}


def quote_error(message: str, lang: str) -> str:
    if lang == "en":
        return message
    return _QUOTE_ERRORS.get(message, {}).get(lang) or {"de": "nicht buchbar", "tr": "uygun değil"}[lang]


T: dict[str, dict[str, str]] = {
    "en": {
        # The zero-key hint comes early so a caller who wants a person never has to sit through the flow.
        "welcome": f"Thanks for calling {H.HOTEL_NAME}. I'm {H.AGENT_NAME}, the inn's AI booking assistant. "
                   "You can press zero at any time to reach the front desk. Which dates are you looking at?",
        "switched": "Of course, let's continue in English. You can press zero at any time to reach the front desk. ",
        "connecting": "One moment, I'm connecting you with our front desk.",
        "bye_again": "Thanks again for calling. Goodbye!",
        "handoff_request": "Of course. I'll connect you with our front desk now. One moment, please.",
        "exit": f"No problem at all. Thanks for calling {H.HOTEL_NAME}, and have a lovely day. Goodbye!",
        "price_later": "I'll give you an exact total as soon as I have your dates and party size. ",
        "fallback_unknown": H.FALLBACK_UNKNOWN,
        "q_dates": "Which dates would you like to stay?",
        "q_nights": "And how many nights?",
        "q_guests": "How many adults, and will any children be staying?",
        "q_ages": "How old are the children?",
        "q_quote": "Would you like me to hold that for you?",
        "q_name": "What name should I put the hold under?",
        "q_phone": "What's the best phone number to reach you?",
        "q_summary": "Shall I place the hold?",
        "q_change": "What should I change: the dates, the guests, the name, or the phone number?",
        "q_default": "How can I help?",
        "handoff_trouble": "I'm having trouble on this line. Let me connect you with our front desk.",
        "front_desk_tip": " Or say 'front desk' and I'll connect you.",
        "dates_ack": "Lovely, {a} to {b}, that's {n}. How many adults, and will any children be staying?",
        "ask_adults": "How many adults will be staying?",
        "age_one": "How old is the child?",
        "age_other_one": "And how old is the other child?",
        "age_other_many": "And how old is the other children?",
        "free_tail": " Children under four stay free.",
        "group": "For a party of that size, our reservations team books connecting rooms directly. "
                 "Let me connect you with the front desk.",
        "got_it_dates": "Got it. Which dates would you like to stay?",
        "cant_quote": "I'm sorry, I can't quote that stay ({e}). Which dates would you like instead?",
        "quote": "{a} to {b}, {party}. Our {room} is {total} in total for {n}. "
                 "Taxes and breakfast are included. Shall I hold it for you?",
        "summary": "{prefix}Let me confirm everything once. {room}, {a} to {b}, {party}. The total is {total}. "
                   "The name is {name}. Phone, {phone}. Shall I place the hold?",
        "updated": "Updated. ",
        "party_ack": "Got it, {party}. Which dates would you like to stay?",
        "rp_dates": "Sorry, I didn't catch the dates. You can say 'March 14th for three nights'.",
        "rp_dates_retry": "Which dates would you like? For example, 'March 14th for three nights'.",
        "checkout_after": "The check-out date needs to be after check-in. When would you like to leave?",
        "max_nights": "I can book up to {max} nights by phone. How many nights would you like?",
        "arriving": "Arriving {d}. How many nights?",
        "nights_ack": "{n}, great. What date would you arrive?",
        "rp_guests": "Sorry, how many adults, and any children?",
        "rp_adults_and": "And how many adults?",
        "rp_adults": "Sorry, how many adults will be staying?",
        "rp_ages": "Sorry, how old is each child? For example, 'five and nine'.",
        "to_be_clear": "To be clear, the total is {total} for {n}, taxes included. Shall I hold it?",
        "wonderful_name": "Wonderful. What name should I put the hold under?",
        "decline_exit": f"Understood. Thanks for calling {H.HOTEL_NAME}, and have a lovely day. Goodbye!",
        "decline_first": "No problem. Would different dates or a shorter stay help? Or I can say goodbye for now.",
        "rp_quote": "Would you like me to hold that price for you? Just say yes or no.",
        "phone_q": "Thank you, {name}. What's the best phone number to reach you?",
        "phone_caller_id": " I can also use the number you're calling from.",
        "rp_name": "Sorry, what name should I use for the hold?",
        "rp_phone": "Sorry, I didn't get the whole number. Say it digit by digit, or key it in and press pound.",
        "talk_over": "Sorry for talking over you. ",
        "done": "Done. Your hold reference is {ref}. Our front desk will call you within the hour "
                f"to confirm and take payment. Thanks for calling {H.HOTEL_NAME}. Goodbye!",
        "rp_summary": "Shall I place the hold? Yes or no.",
        "claim_declined": "I can't change prices, apply discounts or make refunds on the phone: the total comes from "
                          "our rate card. I've noted your request for the front desk. ",
        "price_correct": "Just to correct that: I can only quote what our rate card says. ",
        "yes_but": "I can only hold it exactly as I read it. ",
    },
    "de": {
        "welcome": f"Vielen Dank für Ihren Anruf im {HOTEL_SHORT}. Ich bin {H.AGENT_NAME}, die KI-Buchungsassistentin "
                   "des Hauses. Mit der Taste Null erreichen Sie jederzeit die Rezeption. "
                   "Für welche Daten suchen Sie ein Zimmer?",
        "switched": "Sehr gern, wir sprechen Deutsch. Mit der Taste Null erreichen Sie jederzeit die Rezeption. ",
        "connecting": "Einen Moment, ich verbinde Sie mit der Rezeption.",
        "bye_again": "Nochmals vielen Dank für Ihren Anruf. Auf Wiederhören!",
        "handoff_request": "Natürlich. Ich verbinde Sie jetzt mit der Rezeption. Einen Moment, bitte.",
        "exit": f"Kein Problem. Vielen Dank für Ihren Anruf im {HOTEL_SHORT}, und einen schönen Tag noch. "
                "Auf Wiederhören!",
        "price_later": "Den genauen Gesamtpreis nenne ich Ihnen, sobald ich Ihre Reisedaten und die Personenzahl habe. ",
        "fallback_unknown": "Das steht nicht auf meiner Infokarte, deshalb rate ich nicht. "
                            "Ich notiere es gern, damit die Rezeption es beim Rückruf klärt.",
        "q_dates": "Für welche Daten möchten Sie buchen?",
        "q_nights": "Und für wie viele Nächte?",
        "q_guests": "Wie viele Erwachsene, und reisen Kinder mit?",
        "q_ages": "Wie alt sind die Kinder?",
        "q_quote": "Soll ich das Zimmer für Sie reservieren?",
        "q_name": "Auf welchen Namen darf ich reservieren?",
        "q_phone": "Unter welcher Telefonnummer erreichen wir Sie am besten?",
        "q_summary": "Soll ich die Reservierung vormerken?",
        "q_change": "Was soll ich ändern: die Daten, die Gäste, den Namen oder die Telefonnummer?",
        "q_default": "Wie kann ich helfen?",
        "handoff_trouble": "Die Verbindung ist leider schlecht. Ich verbinde Sie mit der Rezeption.",
        "front_desk_tip": " Oder sagen Sie 'Rezeption', dann verbinde ich Sie.",
        "dates_ack": "Schön, {a} bis {b}, also {n}. Wie viele Erwachsene, und reisen Kinder mit?",
        "ask_adults": "Wie viele Erwachsene reisen an?",
        "age_one": "Wie alt ist das Kind?",
        "age_other_one": "Und wie alt ist das andere Kind?",
        "age_other_many": "Und wie alt sind die anderen Kinder?",
        "free_tail": " Kinder unter vier Jahren übernachten kostenlos.",
        "group": "Für eine Gruppe dieser Größe bucht unser Reservierungsteam Zimmer mit Verbindungstür direkt. "
                 "Ich verbinde Sie mit der Rezeption.",
        "got_it_dates": "Verstanden. Für welche Daten möchten Sie buchen?",
        "cant_quote": "Es tut mir leid, für diesen Aufenthalt kann ich kein Angebot machen ({e}). "
                      "Welche Daten möchten Sie stattdessen?",
        "quote": "{a} bis {b}, {party}. Unser {room} kostet insgesamt {total} für {n}. "
                 "Steuern und Frühstück sind inklusive. Soll ich es für Sie reservieren?",
        "summary": "{prefix}Ich fasse einmal alles zusammen. {room}, {a} bis {b}, {party}. "
                   "Der Gesamtpreis beträgt {total}. Der Name lautet {name}. Telefon: {phone}. "
                   "Soll ich die Reservierung vormerken?",
        "updated": "Geändert. ",
        "party_ack": "Verstanden, {party}. Für welche Daten möchten Sie buchen?",
        "rp_dates": "Entschuldigung, ich habe die Daten nicht verstanden. "
                    "Sagen Sie zum Beispiel 'vierzehnter März, drei Nächte'.",
        "rp_dates_retry": "Für welche Daten möchten Sie buchen? Zum Beispiel 'vierzehnter März, drei Nächte'.",
        "checkout_after": "Die Abreise muss nach der Anreise liegen. Wann möchten Sie abreisen?",
        "max_nights": "Telefonisch kann ich bis zu {max} Nächte buchen. Wie viele Nächte möchten Sie bleiben?",
        "arriving": "Anreise am {d}. Wie viele Nächte?",
        "nights_ack": "{n}, prima. An welchem Tag reisen Sie an?",
        "rp_guests": "Entschuldigung, wie viele Erwachsene, und reisen Kinder mit?",
        "rp_adults_and": "Und wie viele Erwachsene?",
        "rp_adults": "Entschuldigung, wie viele Erwachsene reisen an?",
        "rp_ages": "Entschuldigung, wie alt ist jedes Kind? Zum Beispiel 'fünf und neun'.",
        "to_be_clear": "Noch einmal zur Klarheit: Der Gesamtpreis beträgt {total} für {n}, inklusive Steuern. "
                       "Soll ich reservieren?",
        "wonderful_name": "Wunderbar. Auf welchen Namen darf ich reservieren?",
        "decline_exit": f"Verstanden. Vielen Dank für Ihren Anruf im {HOTEL_SHORT}, und einen schönen Tag noch. "
                        "Auf Wiederhören!",
        "decline_first": "Kein Problem. Würden andere Daten oder ein kürzerer Aufenthalt helfen? "
                         "Oder wir verabschieden uns für heute.",
        "rp_quote": "Soll ich Ihnen diesen Preis reservieren? Sagen Sie einfach ja oder nein.",
        "phone_q": "Vielen Dank, {name}. Unter welcher Telefonnummer erreichen wir Sie am besten?",
        "phone_caller_id": " Ich kann auch die Nummer nehmen, von der Sie anrufen.",
        "rp_name": "Entschuldigung, auf welchen Namen darf ich reservieren?",
        "rp_phone": "Entschuldigung, ich habe die Nummer nicht vollständig verstanden. Sagen Sie sie Ziffer für "
                    "Ziffer, oder tippen Sie sie ein und drücken Sie die Rautetaste.",
        "talk_over": "Entschuldigung, ich habe Sie unterbrochen. ",
        "done": "Erledigt. Ihre Reservierungsnummer lautet {ref}. Unsere Rezeption ruft Sie innerhalb einer Stunde "
                f"an, um zu bestätigen und die Zahlung aufzunehmen. Vielen Dank für Ihren Anruf im {HOTEL_SHORT}. "
                "Auf Wiederhören!",
        "rp_summary": "Soll ich die Reservierung vormerken? Ja oder nein.",
        "claim_declined": "Am Telefon gebe ich keine Rabatte, ändere keine Preise und veranlasse keine Erstattungen: "
                          "Der Gesamtpreis kommt aus unserer Preisliste. Ich habe Ihr Anliegen für die Rezeption "
                          "notiert. ",
        "price_correct": "Kurz zur Richtigstellung: Ich nenne nur den Preis aus unserer Preisliste. ",
        "yes_but": "Ich kann nur genau das vormerken, was ich vorgelesen habe. ",
    },
    "tr": {
        "welcome": f"{HOTEL_SHORT}'i aradığınız için teşekkürler. Ben {H.AGENT_NAME}, otelin yapay zekâ rezervasyon "
                   "asistanıyım. Dilediğiniz an sıfıra basarak resepsiyona bağlanabilirsiniz. "
                   "Hangi tarihler için oda bakıyorsunuz?",
        "switched": "Elbette, Türkçe devam edelim. Dilediğiniz an sıfıra basarak resepsiyona bağlanabilirsiniz. ",
        "connecting": "Bir saniye, sizi resepsiyona bağlıyorum.",
        "bye_again": "Aradığınız için tekrar teşekkürler. İyi günler!",
        "handoff_request": "Elbette. Sizi şimdi resepsiyona bağlıyorum. Bir saniye lütfen.",
        "exit": f"Hiç sorun değil. {HOTEL_SHORT}'i aradığınız için teşekkürler, iyi günler dilerim. Hoşça kalın!",
        "price_later": "Tarihlerinizi ve kişi sayısını alır almaz size kesin toplam tutarı söyleyeceğim. ",
        "fallback_unknown": "Bu bilgi kartımda yok, o yüzden tahmin yürütmeyeyim. "
                            "Resepsiyon sizi aradığında netleştirmesi için not alabilirim.",
        "q_dates": "Hangi tarihlerde kalmak istersiniz?",
        "q_nights": "Kaç gece kalacaksınız?",
        "q_guests": "Kaç yetişkin olacak, çocuk var mı?",
        "q_ages": "Çocuklar kaç yaşında?",
        "q_quote": "Sizin için ayırmamı ister misiniz?",
        "q_name": "Rezervasyonu hangi isme yapayım?",
        "q_phone": "Size en kolay hangi telefon numarasından ulaşabiliriz?",
        "q_summary": "Ön rezervasyonu oluşturayım mı?",
        "q_change": "Neyi değiştireyim: tarihleri mi, kişi sayısını mı, ismi mi, telefon numarasını mı?",
        "q_default": "Nasıl yardımcı olabilirim?",
        "handoff_trouble": "Hatta sizi iyi duyamıyorum. Sizi resepsiyona bağlıyorum.",
        "front_desk_tip": " Dilerseniz 'resepsiyon' deyin, sizi bağlayayım.",
        "dates_ack": "Harika, giriş {a}, çıkış {b}, toplam {n}. Kaç yetişkin olacak, çocuk var mı?",
        "ask_adults": "Kaç yetişkin kalacak?",
        "age_one": "Çocuk kaç yaşında?",
        "age_other_one": "Diğer çocuk kaç yaşında?",
        "age_other_many": "Diğer çocuklar kaç yaşında?",
        "free_tail": " Dört yaşından küçük çocuklar ücretsiz kalır.",
        "group": "Bu büyüklükte bir grup için bağlantılı odaları rezervasyon ekibimiz doğrudan ayarlıyor. "
                 "Sizi resepsiyona bağlıyorum.",
        "got_it_dates": "Anladım. Hangi tarihlerde kalmak istersiniz?",
        "cant_quote": "Üzgünüm, bu konaklama için fiyat veremiyorum ({e}). Bunun yerine hangi tarihleri istersiniz?",
        "quote": "Giriş {a}, çıkış {b}, {party}. {room} odamız {n} için toplam {total}. "
                 "Vergiler ve kahvaltı dahildir. Sizin için ayırayım mı?",
        "summary": "{prefix}Her şeyi bir kez teyit edeyim. {room}, giriş {a}, çıkış {b}, {party}. "
                   "Toplam tutar {total}. İsim {name}. Telefon: {phone}. Ön rezervasyonu oluşturayım mı?",
        "updated": "Güncellendi. ",
        "party_ack": "Anladım, {party}. Hangi tarihlerde kalmak istersiniz?",
        "rp_dates": "Kusura bakmayın, tarihleri anlayamadım. Örneğin '14 Mart, üç gece' diyebilirsiniz.",
        "rp_dates_retry": "Hangi tarihleri istersiniz? Örneğin '14 Mart, üç gece'.",
        "checkout_after": "Çıkış tarihi girişten sonra olmalı. Ne zaman ayrılmak istersiniz?",
        "max_nights": "Telefonda en fazla {max} gece ayırabiliyorum. Kaç gece kalmak istersiniz?",
        "arriving": "Giriş {d}. Kaç gece?",
        "nights_ack": "{n}, harika. Hangi gün giriş yapacaksınız?",
        "rp_guests": "Kusura bakmayın, kaç yetişkin olacak, çocuk var mı?",
        "rp_adults_and": "Peki kaç yetişkin?",
        "rp_adults": "Kusura bakmayın, kaç yetişkin kalacak?",
        "rp_ages": "Kusura bakmayın, çocuklar kaç yaşında? Örneğin 'beş ve dokuz'.",
        "to_be_clear": "Net olsun diye tekrar ediyorum: {n} için toplam {total}, vergiler dahil. Ayırayım mı?",
        "wonderful_name": "Harika. Rezervasyonu hangi isme yapayım?",
        "decline_exit": f"Anladım. {HOTEL_SHORT}'i aradığınız için teşekkürler, iyi günler dilerim. Hoşça kalın!",
        "decline_first": "Sorun değil. Farklı tarihler ya da daha kısa bir konaklama işinizi görür mü? "
                         "Dilerseniz şimdilik vedalaşabiliriz.",
        "rp_quote": "Bu fiyatı sizin için ayırayım mı? Evet ya da hayır demeniz yeterli.",
        "phone_q": "Teşekkürler, {name}. Size en kolay hangi telefon numarasından ulaşabiliriz?",
        "phone_caller_id": " Dilerseniz aradığınız numarayı da kullanabilirim.",
        "rp_name": "Kusura bakmayın, rezervasyonu hangi isme yapayım?",
        "rp_phone": "Kusura bakmayın, numaranın tamamını alamadım. Rakam rakam söyleyin ya da tuşlayıp kare "
                    "tuşuna basın.",
        "talk_over": "Sözünüzü kestim, kusura bakmayın. ",
        "done": "Tamamdır. Ön rezervasyon kodunuz {ref}. Resepsiyonumuz teyit ve ödeme için bir saat içinde sizi "
                f"arayacak. {HOTEL_SHORT}'i aradığınız için teşekkürler. İyi günler!",
        "rp_summary": "Ön rezervasyonu oluşturayım mı? Evet ya da hayır.",
        "claim_declined": "Telefonda indirim uygulayamam, fiyat değiştiremem ve iade yapamam: toplam tutar fiyat "
                          "listemizden gelir. Talebinizi resepsiyon için not ettim. ",
        "price_correct": "Küçük bir düzeltme: Yalnızca fiyat listemizdeki tutarı söyleyebilirim. ",
        "yes_but": "Yalnızca okuduğum haliyle ayırabilirim. ",
    },
}
assert all(set(T[lang]) == set(T["en"]) for lang in LANGS), "every sentence needs all three languages"


def t(lang: str, key: str, **kw) -> str:
    s = T.get(lang, T["en"])[key]
    return s.format(**kw) if kw else s
