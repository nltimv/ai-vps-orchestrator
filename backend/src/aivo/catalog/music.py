"""The song facts ACE-Step 1.5 needs besides the description: tempo, key, time signature and the lyrics' language.

ComfyUI (0.32) requires them on ``TextEncodeAceStepAudio1.5``; ACE-Step's language model plans the song around
them. aivo has no fields for them, so they're read from the description where it says them ("90 bpm",
"in D minor", "waltz"), else guessed from the genre and mood, and varied per song by the seed. They're derived
from the user's words, so like those they never go into the unencrypted job record (``TEXT_PARAMS``).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

MUSIC_META = ("bpm", "keyscale", "timesignature", "language")

# the node's options (comfy_extras/nodes_ace.py, ComfyUI 0.32)
ROOTS = ("C", "C#", "Db", "D", "D#", "Eb", "E", "F", "F#", "Gb", "G", "G#", "Ab", "A", "A#", "Bb", "B")
KEYSCALES = tuple(f"{root} {quality}" for quality in ("major", "minor") for root in ROOTS)
TIME_SIGNATURES = ("2", "3", "4", "6")
LANGUAGES = (
    "ar", "az", "bg", "bn", "ca", "cs", "da", "de", "el", "en", "es", "fa", "fi", "fr", "he", "hi", "hr", "ht", "hu",
    "id", "is", "it", "ja", "ko", "la", "lt", "ms", "ne", "nl", "no", "pa", "pl", "pt", "ro", "ru", "sa", "sk", "sr",
    "sv", "sw", "ta", "te", "th", "tl", "tr", "uk", "ur", "vi", "yue", "zh", "unknown",
)  # fmt: skip
BPM_MIN, BPM_MAX = 40, 220  # what songs use (the node allows 10..300)

# genre or mood -> typical tempo; the first match wins, so specific names come before general words
TEMPOS: tuple[tuple[str, int], ...] = (
    (r"drum (?:and|&|n) bass|\bdnb\b|\bjungle\b", 174),
    (r"\bhardstyle\b|\bhardcore\b", 150),
    (r"\bdubstep\b|\btrap\b|\bgrime\b", 140),
    (r"\btrance\b", 138),
    (r"\btechno\b", 130),
    (r"\bhouse\b|\bedm\b|\bdisco\b|\bdance\b|\bclub\b", 124),
    (r"\bpunk\b", 170),
    (r"\bmetal\b", 150),
    (r"\breggaeton\b|\bdancehall\b", 95),
    (r"\breggae\b|\bdub\b", 76),
    (r"lo-?fi|\bchillhop\b", 80),
    (r"hip[- ]?hop|\brap\b|boom ?bap", 90),
    (r"\br&b\b|\brnb\b|\bsoul\b", 86),
    (r"\bfunk", 108),
    (r"\bwaltz\b", 90),
    (r"\bballad\b", 70),
    (r"\bambient\b|\bmeditat|\bsleep\b|\blullaby\b", 66),
    (r"\bblues\b", 80),
    (r"\bjazz\b|\bswing\b", 120),
    (r"\bcountry\b|\bfolk\b|\bacoustic\b|\bsinger[- ]songwriter\b", 100),
    (r"\bcinematic\b|\borchestral\b|\bepic\b|\bsoundtrack\b", 100),
    (r"\brock\b", 120),
    (r"\bpop\b", 112),
    (r"\bfast\b|\bupbeat\b|\benergetic\b|\bdriving\b", 128),
    (r"\bslow\b|\bchill\b|\brelax|\bcalm\b|\bmellow\b|\bsad\b", 76),
)
DEFAULT_BPM = 100
MINOR_MOODS = re.compile(
    r"\b(?:sad|dark|melanchol\w*|moody|gloomy|sorrow\w*|haunting|eerie|tense|ominous|brooding|somber|sombre|"
    r"heartbreak\w*|lonely|tragic|mysterious|minor)\b"
)
MAJOR_MOODS = re.compile(
    r"\b(?:happy|bright|uplifting|cheerful|joyful|joyous|sunny|playful|festive|triumphant|hopeful|feel[- ]good|major)\b"
)
# keys songs are often in, per mode: the seed picks one
COMMON = {"major": ("C", "G", "D", "A", "E", "F", "Bb", "Eb"), "minor": ("A", "E", "D", "B", "F#", "C", "G")}

EXPLICIT_BPM = re.compile(r"\b(\d{2,3})\s*(?:bpm|beats per minute)\b")
# "D minor", "F# major", "Bb min"; or "key of E" (major unless it says minor). A capital letter, so that
# "a minor detail" isn't A minor.
EXPLICIT_KEY = re.compile(r"\b([A-G])\s?(#|♯|b|♭|-sharp| sharp|-flat| flat)?\s?((?i:major|minor|maj|min))\b")
KEY_OF = re.compile(
    r"\bkey of ([a-g])\s?(#|♯|b|♭|-sharp| sharp|-flat| flat)?(?:\s?((?i:major|minor|maj|min))\b)?", re.IGNORECASE
)

# a few frequent words per language, for lyrics in Latin script
STOPWORDS: dict[str, frozenset[str]] = {
    "en": frozenset("the and you i is it my me to of in that your we be on with all for are this love".split()),
    "nl": frozenset("de het een en ik je jij niet van dat is op met mijn wij we zijn naar maar voor ook nog".split()),
    "de": frozenset("der die das und ich du nicht ist ein eine mit mein dich mich wir sind auf zu für auch".split()),
    "fr": frozenset("le la les et je tu ne pas est un une de des mon ma mes moi toi nous pour dans que qui".split()),
    "es": frozenset("el la los las y yo tu no es un una de que mi me te en por con para amor corazón".split()),
    "it": frozenset("il lo la gli le e io tu non è un una di che mi ti per con sono amore cuore".split()),
    "pt": frozenset("o a os as e eu tu não é um uma de que meu minha te em por com para amor coração".split()),
}
SCRIPTS: tuple[tuple[str, str], ...] = (  # checked in this order; Japanese mixes kana with Chinese characters
    ("HANGUL", "ko"),
    ("CJK", "zh"),
    ("CYRILLIC", "ru"),
    ("ARABIC", "ar"),
    ("HEBREW", "he"),
    ("GREEK", "el"),
    ("THAI", "th"),
    ("DEVANAGARI", "hi"),
)


def _bpm(text: str, seed: int) -> int:
    m = EXPLICIT_BPM.search(text)
    if m:
        return max(BPM_MIN, min(BPM_MAX, int(m.group(1))))
    base = next((bpm for pattern, bpm in TEMPOS if re.search(pattern, text)), DEFAULT_BPM)
    return max(BPM_MIN, min(BPM_MAX, base + (seed % 9) - 4))  # a little different per song


def _key(description: str, seed: int) -> str:
    m = EXPLICIT_KEY.search(description) or KEY_OF.search(description)
    if m:
        root = m.group(1).upper()
        acc = (m.group(2) or "").strip(" -").lower()
        if acc in ("#", "♯", "sharp"):
            root += "#"
        elif acc in ("b", "♭", "flat"):
            root += "b"
        quality = "minor" if (m.group(3) or "").lower() in ("minor", "min") else "major"
        key = f"{root} {quality}"
        if key in KEYSCALES:
            return key
    text = description.lower()
    minor = bool(MINOR_MOODS.search(text))
    major = bool(MAJOR_MOODS.search(text))
    quality = "minor" if minor and not major else "major" if major and not minor else ("minor", "major")[seed % 2]
    roots = COMMON[quality]
    return f"{roots[seed % len(roots)]} {quality}"  # the next song (seed + 1) gets another key


def _timesignature(text: str) -> str:
    if re.search(r"\bwaltz\b|\b3/4\b", text):
        return "3"
    if re.search(r"\b(?:6|12)/8\b", text):
        return "6"
    if re.search(r"\b2/4\b", text):
        return "2"
    return "4"


def _language(lyrics: str) -> str:
    letters = [c for c in lyrics if c.isalpha()]
    if not letters:
        return "unknown"
    names = [unicodedata.name(c, "") for c in letters]
    if sum(1 for n in names if "HIRAGANA" in n or "KATAKANA" in n) > len(letters) * 0.05:
        return "ja"
    for script, lang in SCRIPTS:
        n = sum(1 for n in names if script in n)
        if n > len(letters) / 3:
            return lang
    words = re.findall(r"[^\W\d_]+", lyrics.lower())
    if not words:
        return "unknown"
    scores = {lang: sum(1 for w in words if w in sw) for lang, sw in STOPWORDS.items()}
    best = max(scores, key=lambda k: scores[k])
    ranked = sorted(scores.values(), reverse=True)
    if ranked[0] < 2 or ranked[0] < len(words) * 0.05 or ranked[0] == ranked[1]:
        return "unknown"  # not sure: ACE-Step works it out itself
    return best


def music_meta(description: str, lyrics: str | None, instrumental: bool, seed: int) -> dict[str, Any]:
    """``bpm``, ``keyscale``, ``timesignature`` and ``language`` for one song of a creation (``seed``: its run's)."""
    text = description.lower()
    sung = "" if instrumental else (lyrics or "").strip()
    return {
        "bpm": _bpm(text, seed),
        "keyscale": _key(description, seed),
        "timesignature": _timesignature(text),
        "language": _language(sung) if sung else "unknown",
    }


def lyrics_length(seconds: float) -> str:
    """How much to write for a song of ``seconds`` (the lyrics writer's {length}): too many lines are rushed,
    too few leave long stretches without singing."""
    s = round(seconds)
    if s <= 40:
        return f"The song is about {s} seconds long: write one [Verse] of 4 lines and a [Chorus] of 4 lines."
    if s <= 90:
        return f"The song is about {s} seconds long: write [Verse], [Chorus], [Verse], [Chorus], 4 lines each."
    if s <= 150:
        return (
            f"The song is about {s} seconds long: write [Verse], [Chorus], [Verse], [Chorus], [Bridge], [Chorus], "
            "4 lines each."
        )
    return (
        f"The song is about {round(s / 60)} minutes long: write [Verse], [Pre-Chorus], [Chorus], [Verse], "
        "[Pre-Chorus], [Chorus], [Bridge], [Chorus], [Outro]: 4 lines each, 2 for the pre-chorus and outro."
    )
