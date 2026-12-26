"""Vendor API keys for the test bench. Values are never printed and never written to logs.

There is one source: an environment variable named after the key, otherwise the secrets file
`~/.config/crewzo-receptionist/keys` (another path: SEKRETAR_KLJUCEVI). The environment wins over the file (on-prem: the
customer's secret store feeds the environment). File format: lines `NAME=value`; empty lines and lines starting with `#`
are skipped; only the owner may access the file (mode 600), otherwise the key is refused with a reason: keys are not
taken from a file that other users can read. The file is re-read on every key request, so rotating a key needs no agent
restart. Key names: ELEVENLABS_API_KEY (Scribe and voice), ANTHROPIC_API_KEY (cascade brain), OPENAI_API_KEY (openai_rt,
openai_polu), GEMINI_API_KEY (gemini_live), GROQ_API_KEY (fast model of K10P); Twilio (twilio_bridge.py): TWILIO_AUTH_TOKEN
(webhook signatures), TWILIO_ACCOUNT_SID, TWILIO_API_KEY_SID, TWILIO_API_KEY_SECRET and TWILIO_TWIML_APP_SID (tokens of
the on-call page). Keys are not read from shell profile
`export` lines or from hardcoded per-file paths: that is unacceptable for a product."""
import os
import re
import stat
import time

PUT = os.path.join(os.path.expanduser("~"), ".config", "crewzo-receptionist", "keys")


class NemaKljuca(RuntimeError):
    """The key is missing or the secrets file is unusable; the text is the reason in words, without the key value."""


class LosaPrava(NemaKljuca):
    """The secrets file has unusable permissions: accessible to others, or unreadable even by its owner (mode 000,
    foreign file). Keys are not taken from it; the reason names the file path and what to do."""


# A key and its mask in a vendor error text: the value (sk-..., sk-ant-..., sk-proj-..., AIza..., gsk_..., ElevenLabs
# sk_..., xai-...) and the mask the vendor prints itself ("sk-proj-****...0000", "pogresan********roba"): the prefix and
# tail of a key are parts of it too. A bench key set in the environment or the file is also cut out by exact value,
# whatever its shape (skrij)
_KLJUC = re.compile(r"\b(?:(?:sk|gsk|xai)[-_]|AIza)[-_A-Za-z0-9*.\u2026]{4,}"
                    # a vendor mask of any key: OpenAI answers a wrong key by printing its prefix and tail around
                    # asterisks ("pogresan********roba"), so a token containing asterisks is cut out whole
                    r"|[^\s'\"]*\*{3,}[^\s'\"]*")


def skrij(tekst: str) -> str:
    """Vendor error text for the log: everything that looks like a key or its mask is replaced with "<kljuc>". Key
    values and their parts are never logged, neither whole nor as a prefix with a tail (the call log is read by the
    owner)."""
    tekst = _KLJUC.sub("<kljuc>", str(tekst))
    for ime in IMENA:
        try:
            v = os.environ.get(ime, "").strip() or _iz_fajla(ime)
        except (NemaKljuca, OSError):
            continue
        if v and len(v) >= 8:
            tekst = tekst.replace(v, "<kljuc>")
    return tekst


IMENA = ("ELEVENLABS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY")


def put() -> str:
    return os.environ.get("SEKRETAR_KLJUCEVI") or PUT


def _iz_fajla(name: str) -> str | None:
    p = put()
    try:
        fd = os.open(p, os.O_RDONLY)
    except FileNotFoundError:
        return None
    # mode 000, foreign file, directory instead of a file: the owner gets a reason, not an HTTP 500
    except OSError as e:
        raise LosaPrava(f"key file {p} cannot be read ({type(e).__name__}): the server owner needs read access, "
                        f"chmod 600") from None
    with os.fdopen(fd, encoding="utf-8") as f:
        mod = os.fstat(f.fileno()).st_mode
        if mod & (stat.S_IRWXG | stat.S_IRWXO):
            raise LosaPrava(f"key file {p} is accessible to users other than the owner (mode {stat.S_IMODE(mod):o}): "
                             f"run chmod 600")
        for line in f:
            ime, sep, vrednost = line.strip().partition("=")
            if sep and ime.strip() == name:  # a "#NAME=..." line does not equal the name: commented lines are not read
                return vrednost.strip()  # an empty value means the key is not set (see get)
    return None


def get(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    val = _iz_fajla(name)
    if not val:
        raise NemaKljuca(f"key {name} is not set (environment or file {put()})")
    return val


def zameni(ime: str, vrednost: str) -> str:
    """Write a new key value into the secrets file: other lines unchanged, atomic replace, mode 600. -> path of the
    backup of the previous file. Bench processes pick up the new key on their next request, no restart needed."""
    if ime not in IMENA or not vrednost or vrednost != vrednost.strip() or len(vrednost.splitlines()) != 1:
        raise NemaKljuca("the new key value is empty or not a single line")
    _iz_fajla(ime)  # permissions and readability of the file are checked with the same refusals
    p = os.path.realpath(put())
    staro = open(p, encoding="utf-8").read()
    redovi, nadjen = [], False
    for red in staro.splitlines():
        if red.strip().split("=", 1)[0].strip() == ime and "=" in red:
            if not nadjen:
                redovi.append(f"{ime}={vrednost}")
            nadjen = True
        else:
            redovi.append(red)
    if not nadjen:
        redovi.append(f"{ime}={vrednost}")
    kopija = f"{p}.prethodni-{time.strftime('%Y%m%d-%H%M%S')}"
    novi = f"{p}.novi-{os.getpid()}"
    for put_f, tekst in ((kopija, staro), (novi, "\n".join(redovi) + "\n")):
        with os.fdopen(os.open(put_f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            f.write(tekst)
            f.flush()
            os.fsync(f.fileno())
    os.replace(novi, p)
    return kopija
