"""Small text helpers shared by search, deduplication and entity resolution."""
import re
import unicodedata
import zlib

from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS


def ascii_fold(text):
    """'Müller' -> 'Muller' (removes accents)."""
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()


def normalize_title(title):
    """Lower-case, '&' -> 'and', drop punctuation and extra spaces: robust key for comparing titles."""
    t = ascii_fold(title).lower().replace("&", " and ")
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def char_shingles(text, k=4):
    """Set of overlapping k-character pieces ('shingles'). 'graph' (k=3) -> {'gra','rap','aph'}.
    Character shingles survive typos and punctuation changes better than whole words."""
    t = f" {text} "
    if len(t) <= k:
        return {t}
    return {t[i:i + k] for i in range(len(t) - k + 1)}


def word_set(text, limit=None):
    words = re.findall(r"[a-z0-9]+", ascii_fold(text).lower())
    if limit:
        words = words[:limit]
    return {w for w in words if w not in ENGLISH_STOP_WORDS and len(w) > 2}


def jaccard(a, b):
    """Overlap of two sets: |A ∩ B| / |A ∪ B| (1.0 = identical, 0.0 = nothing in common)."""
    if not a and not b:
        return 0.0
    return len(a & b) / len(a | b)


def stable_hash(text):
    """Deterministic 32-bit hash (Python's built-in hash() changes between runs)."""
    return zlib.crc32(text.encode("utf-8"))


def query_terms(query):
    """Safe search terms for SQLite FTS: letters/digits only, stop words removed."""
    words = re.findall(r"[A-Za-z0-9]+", ascii_fold(query).lower())
    return [w for w in words if w not in ENGLISH_STOP_WORDS and len(w) > 1][:12]
