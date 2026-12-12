"""Small reusable helpers: input cleaning, tag handling, validation."""
import re
from urllib.parse import urlparse

from constants import MAX_TAG_LENGTH, MAX_TAGS

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def clean_text(value, max_len=None):
    """Strip whitespace from form input; None becomes ''."""
    value = (value or "").strip()
    if max_len:
        value = value[:max_len]
    return value


def is_valid_email(email):
    return bool(EMAIL_RE.match(email or ""))


def email_domain_allowed(email, allowed_domains):
    """True if `email` is a valid address whose domain is EXACTLY one of `allowed_domains`.

    `allowed_domains`: lower-case domains, or ["*"] for any domain. Deliberately strict:
      * plain ASCII only, so look-alike letters (e.g. a Cyrillic 'с' in 'сhanakyauniversity') cannot pass;
      * exactly one '@'; the domain must be equal, not merely end with it: no subdomains
        (student.chanakyauniversity.edu.in), no look-alikes (evil-chanakyauniversity.edu.in), no suffixes
        (chanakyauniversity.edu.in.evil.com), no trailing dot.
    Case does not matter (the caller stores addresses in lower case).
    """
    email = (email or "").strip()
    if not is_valid_email(email) or not email.isascii() or email.count("@") != 1:
        return False
    if "*" in allowed_domains:
        return True
    domain = email.rsplit("@", 1)[1].lower()
    return domain in {d.lower() for d in allowed_domains}


def is_valid_url(url):
    try:
        parts = urlparse(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def normalize_tag(raw):
    """'Machine Learning ' -> 'machine-learning'. Returns '' if nothing usable is left."""
    tag = (raw or "").strip().lower().lstrip("#")
    tag = re.sub(r"[^a-z0-9+.#\- ]", "", tag)
    tag = re.sub(r"[\s_]+", "-", tag).strip("-")
    return tag[:MAX_TAG_LENGTH]


def parse_tags(raw):
    """Turn 'AI, machine learning, #NLP' into ['ai', 'machine-learning', 'nlp'] (unique, max 10)."""
    seen = []
    for part in re.split(r"[,;\n]", raw or ""):
        tag = normalize_tag(part)
        if tag and tag not in seen:
            seen.append(tag)
    return seen[:MAX_TAGS]


def get_or_create_tags(names):
    """Return Tag objects for the given names, creating missing ones."""
    from models import Tag, db

    if not names:
        return []
    existing = {t.name: t for t in Tag.query.filter(Tag.name.in_(names)).all()}
    result = []
    for name in names:
        tag = existing.get(name)
        if tag is None:
            tag = Tag(name=name)
            db.session.add(tag)
            existing[name] = tag
        result.append(tag)
    return result
