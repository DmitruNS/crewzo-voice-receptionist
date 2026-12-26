"""WER of caller utterances: one implementation shared by the voice probe and the run summary (analysis.py).

Normalization: lower case, Cyrillic -> Latin, no punctuation, plus numbers (receptionist/numbers.py): spelled-out
numerals ("nula šezdeset četiri") and digits ("064") are compared digit by digit. Without this, a correctly
recognized phone number "064 222 33 44" against a reference spelled in words counted as 10 errors out of 13 words.
"""
import unicodedata

from .numbers import reci, u_brojeve


def norm(t: str) -> list[str]:
    out = []
    for w in u_brojeve(reci(unicodedata.normalize("NFC", t))):
        if w == "%":
            continue
        out += list(w) if w.isdigit() else [w]
    return out


def wer(ref: str, hyp: str) -> tuple[int, int]:
    """-> (errors: substitutions + insertions + deletions, reference word count)"""
    r, h = norm(ref), norm(hyp)
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            cur = d[j]
            d[j] = min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
            prev = cur
    return d[len(h)], len(r)
