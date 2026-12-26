"""Key source of the receptionist (receptionist/keys.py): the environment first, otherwise a secrets file with
`NAME=value` lines and mode 600; shell profile files and hard-coded paths are never read. No network and no real keys
are touched (the test writes its own file in a temporary directory).
Run: .venv/bin/python -m tests.keys (exit code 1 on failure)."""
import os
import subprocess
import sys
import tempfile

from receptionist import keys

bad = 0
IME = "GEMINI_API_KEY"


def proveri(ime, ok, detalj=""):
    global bad
    bad += not ok
    print("OK " if ok else "FAIL", ime, detalj)


def greska(f) -> str | None:
    """Message of the keys.get failure, or None. A foreign exception is returned as a string naming its type."""
    try:
        f()
    except keys.NemaKljuca as e:
        return str(e)
    except Exception as e:  # noqa: BLE001
        return f"FOREIGN EXCEPTION {type(e).__name__}: {e}"
    return None


def main():
    staro = {k: os.environ.get(k) for k in (IME, "SEKRETAR_KLJUCEVI", "HOME")}
    os.environ.pop(IME, None)
    with tempfile.TemporaryDirectory() as d:
        put = os.path.join(d, "kljucevi")
        os.environ["SEKRETAR_KLJUCEVI"] = put
        # no file: the failure names the key and the path, never a value
        g = greska(lambda: keys.get(IME))
        proveri("no file: NemaKljuca names the key and the file path", g is not None and IME in g and put in g, str(g))

        fd = os.open(put, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("# test keys\n\nGROQ_API_KEY=groq-vrednost\n" f"{IME} = gem=sa=jednako \n"
                    "#OPENAI_API_KEY=zakomentarisan\nANTHROPIC_API_KEY=\n")
        proveri("mode 600 file: key value (surrounding spaces stripped, '=' inside the value kept)",
                keys.get(IME) == "gem=sa=jednako", repr(keys.get(IME)))
        proveri("mode 600 file: another key on its own line", keys.get("GROQ_API_KEY") == "groq-vrednost")
        g = greska(lambda: keys.get("OPENAI_API_KEY"))
        proveri("a line starting with # is ignored: key not set", g is not None and "OPENAI_API_KEY" in g, str(g))
        g = greska(lambda: keys.get("ANTHROPIC_API_KEY"))
        proveri("empty value means key not set, not an empty string", g is not None and "ANTHROPIC_API_KEY" in g, str(g))

        os.environ[IME] = " iz-okruzenja "
        proveri("environment wins over the file", keys.get(IME) == "iz-okruzenja", repr(keys.get(IME)))
        os.environ[IME] = ""
        proveri("empty environment variable: the file is used", keys.get(IME) == "gem=sa=jednako")
        os.environ.pop(IME)

        for prava in (0o640, 0o604, 0o660):
            os.chmod(put, prava)
            g = greska(lambda: keys.get(IME))
            proveri(f"mode {prava:o}: LosaPrava with a reason (chmod 600), value neither returned nor named",
                    g is not None and "chmod 600" in g and "gem=sa" not in g
                    and isinstance(_iskljucenje(lambda: keys.get(IME)), keys.LosaPrava), str(g))
        os.chmod(put, 0o000)
        try:
            e = _iskljucenje(lambda: keys.get(IME))
        finally:
            os.chmod(put, 0o600)
        proveri("mode 000 (file unreadable by its owner): LosaPrava with the path and chmod 600, not PermissionError", isinstance(e, keys.LosaPrava) and put in str(e) and "chmod 600" in str(e), repr(e))

        # vendor error texts written to the log carry neither the key nor its mask: "sk-proj-****...0000" OpenAI,
        # AIza... Google, sk_ ElevenLabs, sk-ant- Anthropic, gsk_ Groq; the configured key is removed by exact value
        # even when it has no recognizable form
        os.environ[IME] = "proizvoljan-kljuc-bez-forme-42"
        izvor = ("Incorrect API key provided: sk-proj-****...0000. | AIzaSyD-x_1234567 | sk_0123456789abcdef | "
                 "sk-ant-api03-ABCdef | gsk_ABCDEFGH1234 | k=proizvoljan-kljuc-bez-forme-42 | skipped sketch | "
                 "Incorrect API key provided: pogresan********roba. You can find")
        t = keys.skrij(izvor)
        proveri("skrij: keys, masks and the configured key are cut out whole, ordinary words starting with sk- are not",
                t.count("<kljuc>") == 7 and not any(x in t for x in ("sk-proj", "0000", "AIza", "sk_0", "sk-ant", "gsk_",
                                                                       "proizvoljan", "pogresan", "roba", "*")) and "skipped sketch" in t, t)
        os.environ.pop(IME)

        # shell profile (export) and old hard-coded paths are not read: a HOME with .zshrc and key files
        home = os.path.join(d, "home")
        os.makedirs(os.path.join(home, ".config", "legacy-keys"))
        with open(os.path.join(home, ".zshrc"), "w", encoding="utf-8") as f:
            f.write("export ELEVENLABS_API_KEY=iz-zshrc\n")
        with open(os.path.join(home, ".config", "legacy-keys", "anthropic.api-key"), "w", encoding="utf-8") as f:
            f.write("iz-anthropic\n")
        with open(os.path.join(home, ".config", "legacy-keys", "openai.api-key"), "w", encoding="utf-8") as f:
            f.write("iz-openai\n")
        kod = ("import os; from receptionist import keys\n"
               "for k in ('ELEVENLABS_API_KEY', 'ANTHROPIC_API_KEY', 'OPENAI_API_KEY'):\n"
               "    try: print(k, keys.get(k))\n"
               "    except keys.NemaKljuca: print(k, 'NEMA')\n")
        env = {k: v for k, v in os.environ.items() if k not in ("ELEVENLABS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
                                                                 "SEKRETAR_KLJUCEVI", "SEKRETAR_ANTHROPIC_KEY_FILE",
                                                                 "SEKRETAR_OPENAI_KEY_FILE")}
        env["HOME"] = home
        p = subprocess.run([sys.executable, "-c", kod], env=env, capture_output=True, text=True,
                           cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        izlaz = p.stdout.split()
        proveri("~/.zshrc and old key files are not read: all three keys are NEMA; default path is "
                "~/.config/crewzo-receptionist/keys", p.returncode == 0 and izlaz.count("NEMA") == 3
                and "iz-zshrc" not in p.stdout and "iz-anthropic" not in p.stdout and "iz-openai" not in p.stdout,
                p.stdout + p.stderr[-300:])
        env["SEKRETAR_KLJUCEVI"] = ""
        p = subprocess.run([sys.executable, "-c", "from receptionist import keys; print(keys.put())"], env=env,
                           capture_output=True, text=True, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        proveri("default path under HOME: ~/.config/crewzo-receptionist/keys",
                p.stdout.strip() == os.path.join(home, ".config", "crewzo-receptionist", "keys"), p.stdout + p.stderr[-200:])
    for k, v in staro.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    print(f"\nfailures: {bad}")
    sys.exit(1 if bad else 0)


def _iskljucenje(f):
    try:
        f()
    except Exception as e:  # noqa: BLE001
        return e
    return None


if __name__ == "__main__":
    main()
