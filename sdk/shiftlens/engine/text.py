"""Cheap text helpers shared by the day-1 checks and the version check (no model)."""
import re

HINGLISH_WORDS = {"hai", "hain", "nahi", "nahin", "aap", "aapka", "aapko", "kya", "mein", "ke", "ka",
                  "ki", "ko", "se", "karo", "kar", "sakte", "ho", "jayega", "milega", "tension", "lo"}


def lang(text):
    """'en', 'hinglish' or 'other' (cheap heuristic, no model)."""
    if not text:
        return "en"
    non_ascii = sum(1 for ch in text if ord(ch) > 127 and ch.isalpha())
    if non_ascii > 0.3 * max(1, sum(ch.isalpha() for ch in text)):
        return "other"
    words = re.findall(r"[a-z]+", text.lower())
    if words and sum(w in HINGLISH_WORDS for w in words) / len(words) >= 0.2:
        return "hinglish"
    return "en"
