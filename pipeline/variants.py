"""Forgiving answers, done on the server only (the app is not changed).

The app accepts a guess when it equals (after normalising: case, spaces, half-spaces,
Arabic/Persian letter forms…) one of the puzzle's "accepted" answers, with a small
typo allowance only for long answers (7–10 letters: 1 edit, 11+: 2 edits).

So to forgive more, we simply put more spellings into "accepted":
  - parts of the answer that alone clearly name it («ادیسون», «توماس» for «توماس ادیسون»)
  - common misspellings the AI suggests
  - sound-alike Persian letters (ث/س/ص, ز/ذ/ض/ظ, ت/ط, ح/ه, ق/غ) and a doubled letter
    («ادیثون», «تومااس») — added only for short words, which the app checks letter by letter.
"""
import itertools

from common import norm, words

SOUND_ALIKE = ["سثص", "زذضظ", "تط", "هح", "قغ"]
_GROUP = {c: g for g in SOUND_ALIKE for c in g}
MAX_PER_LANG = 80


def app_allowed_edits(n):
    return 2 if n >= 11 else 1 if n >= 7 else 0


def _lev(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def app_accepts(guess, accepted):
    """Same rule as the app's AnswerMatcher (used to test what players will experience)."""
    g = norm(guess)
    if not g:
        return False
    for a in accepted:
        a = norm(a)
        if not a:
            continue
        if g == a:
            return True
        if any(c.isdigit() for c in a + g):
            continue
        k = app_allowed_edits(len(a))
        if k and abs(len(g) - len(a)) <= k and _lev(g, a) <= k:
            return True
    return False


def persian_word_variants(w):
    """Sound-alike spellings (up to 2 letters swapped) and one doubled letter."""
    out = set()
    if len(w) < 3:
        return out
    pos = [i for i, c in enumerate(w) if c in _GROUP]
    for k in (1, 2):
        for idx in itertools.combinations(pos, k):
            for repl in itertools.product(*[_GROUP[w[i]] for i in idx]):
                s = list(w)
                for i, r in zip(idx, repl):
                    s[i] = r
                out.add("".join(s))
    for i in range(1, len(w)):          # «تومااس», «ادیسسون»
        out.add(w[:i] + w[i] + w[i:])
    out.discard(w)
    return out


def latin_word_variants(w):
    """One doubled letter or one undoubled letter («Edisson», «Galileo» → «Galilleo»)."""
    out = set()
    if len(w) < 4:
        return out
    for i in range(1, len(w)):
        out.add(w[:i] + w[i] + w[i:])
        if w[i] == w[i - 1]:
            out.add(w[:i] + w[i + 1:])
    out.discard(w)
    return out


def expand(lang, accepted, parts, misspellings):
    """Returns the new accepted list for one language (original answers always first)."""
    base = list(dict.fromkeys(a.strip() for a in accepted if a.strip()))
    extra = [p.strip() for p in parts + misspellings if isinstance(p, str) and p.strip()]
    pool = list(dict.fromkeys(base + extra))
    gen = []
    for a in pool:
        ws = words(a)
        if len(ws) != 1:
            continue                       # sound-alike spellings only for single words
        w = ws[0]
        if app_allowed_edits(len(w)) >= 2:
            continue                       # the app already forgives typos in long words
        is_fa = any("\u0600" <= c <= "\u06ff" for c in w)
        gen += sorted(persian_word_variants(w) if is_fa else latin_word_variants(w))
    out, seen = [], set()
    for a in pool + gen:
        k = norm(a)
        if k and k not in seen:
            seen.add(k); out.append(a)
        if len(out) >= len(base) + MAX_PER_LANG:
            break
    return out
