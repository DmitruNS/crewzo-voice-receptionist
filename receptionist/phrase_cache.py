"""Cache of the assistant's ready-made phrases (greeting, refusal, confirmation): synthesised once, then read from disk.

Key = sha256(model|voice|language|text). A repeated run spends no TTS quota on these phrases.
"""
import hashlib
import json
import os
import urllib.request

from . import keys
from .tts_elevenlabs import VOICE

DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cache", "fraze")

# Ready-made phrases by call language (agent.Poziv.jezik); a phrase without a translation is spoken in Serbian. A Russian
# caller found the Serbian fallback "To ne mogu da obećam..." unintelligible, hence the per-language entries. The
# greeting plays before the first utterance, when the call language is not known yet: Serbian only
FRAZE = {
    "pozdrav": {"sr": "Dobar dan, ordinacija Osmeh, ovde AI asistent. Razgovor se snima. Kako mogu da pomognem?"},
    "politika": {"sr": "To ne mogu da obećam. Preneću vaše pitanje kolegi, javiće vam se.",
                 "ru": "Этого я обещать не могу. Передам ваш вопрос коллеге, вам перезвонят.",
                 "en": "I can't promise that. I'll pass your question to a colleague, they'll get back to you."},
    "ack": {"sr": "Da, samo trenutak.", "ru": "Да, одну секунду.", "en": "Yes, just a moment."},
    "greska": {"sr": "Izvinite, imam tehničku smetnju. Preneću poruku kolegi i javiće vam se.",
               "ru": "Извините, у меня техническая неполадка. Передам ваше сообщение коллеге, вам перезвонят.",
               "en": "Sorry, I have a technical problem. I'll pass your message to a colleague, they'll get back to you."},
    # A vendor failure on one turn while the call goes on (agent._govor_hoda, OTKAZA_DO_KRAJA): no promise of a callback.
    # "greska" promises to pass the message to a colleague and the agent hangs up after it; used mid-call it announced a
    # callback after 5 s of vendor silence while the call continued to the booking
    "greska_hod": {"sr": ("Izvinite, imala sam kratku tehničku smetnju. Možete li da ponovite?",
                          "Veza mi je na trenutak zastala. Recite mi to još jednom, molim vas."),
                   "ru": ("Извините, была короткая техническая заминка. Повторите, пожалуйста.",
                          "Связь на секунду подвисла. Скажите это ещё раз, пожалуйста."),
                   "en": ("Sorry, I had a brief technical glitch. Could you say that again?",
                          "The line froze for a second. Could you tell me that once more?")},
    # "prenos": a bare "we do not have it" must come with a handover to a colleague; "ponovi_broj": the phone number
    # read-back was wrong or unclear
    "prenos": {"sr": "To ću proveriti. Preneću vaše pitanje kolegi, javiće vam se.",
               "ru": "Это я уточню. Передам ваш вопрос коллеге, вам перезвонят.",
               "en": "I'll check that. I'll pass your question to a colleague, they'll get back to you."},
    "ponovi_broj": {"sr": ("Možete li da mi ponovite broj telefona, polako?",
                           "Broj mi nije bio jasan. Recite ga još jednom, cifru po cifru?"),
                    "ru": ("Повторите, пожалуйста, номер телефона, помедленнее.",
                           "Номер я не разобрала. Продиктуйте ещё раз, по цифрам?"),
                    "en": ("Could you repeat your phone number, slowly?",
                           "I didn't get the number. Could you say it again, digit by digit?")},
    "termin_odbijen": {"sr": ("Taj termin ipak ne mogu da potvrdim. Preneću kolegi da vas pozove.",
                              "Nažalost, ni taj termin ne mogu da potvrdim. Kolega će vas pozvati."),
                       "ru": ("Это время я всё-таки подтвердить не могу. Передам коллеге, чтобы вам перезвонили.",
                              "К сожалению, и это время подтвердить не могу. Коллега вам перезвонит."),
                       "en": ("I can't confirm that time after all. I'll ask a colleague to call you.",
                              "Unfortunately, I can't confirm that time either. A colleague will call you.")},
    # The name in the booking tag was not said by the caller: the booking is not made and the name is asked again
    "ime_nepoznato": {"sr": ("Nisam dobro čula vaše ime i prezime. Kako se zovete?",
                             "Recite mi još jednom ime i prezime, molim vas."),
                      "ru": ("Я не расслышала ваше имя и фамилию. Как вас зовут?",
                             "Назовите, пожалуйста, ещё раз имя и фамилию."),
                      "en": ("I didn't catch your first and last name. What is your name?",
                             "Could you tell me your first and last name once more?")},
    # The doctor in the booking tag is not recognised or more than one is named (profile.lekar_iz_teksta): the booking is
    # not made, the slot is not lost, and the caller is asked about the doctor
    "lekar_pitanje": {"sr": ("Kod kog lekara želite da vas zakažem?", "Kod kog lekara da vas upišem?"),
                      "ru": ("К какому врачу вас записать?", "А к какому врачу записываемся?"),
                      "en": ("Which doctor would you like to book with?", "And which doctor should I book you with?")},
    # The caller spoke but recognition returned nothing (agent.Poziv._ponovi)
    "ponovite": {"sr": ("Izvinite, nisam dobro čula. Možete li da ponovite, molim vas?",
                        "Ovo mi nije stiglo jasno. Recite još jednom?"),
                 "ru": ("Извините, я не расслышала. Повторите, пожалуйста.",
                        "Не расслышала. Скажите ещё раз?"),
                 "en": ("Sorry, I didn't catch that. Could you repeat that, please?",
                        "That didn't come through clearly. Could you say it again?")},
    # The brain's speech called a slot busy that the calendar check found free
    "termin_slobodan": {"sr": ("Ispravka: taj termin je ipak slobodan. Da li želite da ga zakažem?",
                               "Pogrešila sam, taj termin je slobodan. Da vas upišem?"),
                        "ru": ("Поправлюсь: это время свободно. Записать вас?",
                               "Я ошиблась, это время свободно. Записать вас?"),
                        "en": ("Let me correct that: that time is free. Shall I book it for you?",
                               "My mistake, that time is free. Shall I book you in?")},
    # A booking tag in a turn that asks a confirmation question is not executed: instead of "booked ... is that right?"
    # the caller gets a question without a claim that the booking was made
    "pre_potvrde": {"sr": "Pre nego što upišem, da li je sve tačno?",
                    "ru": "Прежде чем записать, уточню: всё верно?",
                    "en": "Before I book it, is everything correct?"},
    # Call recording was switched off mid-booking (a lone "don't record") and the reply has no question about the
    # appointment: the code asks it itself, since "don't record" is ambiguous and the decision belongs to code, not to
    # the PRAVILA prompt.
    "prijem_pitanje": {"sr": "Snimanje razgovora sam isključila. A da li da vas zakažem?",
                       "ru": "Запись разговора выключила. А на приём вас записать?",
                       "en": "I've turned off call recording. Shall I still book your appointment?"},
    # A closing tag the model gave without any speech (agent._zavrsni_kodom): the s2s adapters end such a turn with the
    # action and no second response, so the code says what happens next. Live call 27.12.2026: two transfer requests
    # answered by a silent [PREBACI] were never executed and the caller waited 36 s in silence
    "povezujem": {"sr": ("Povezujem vas sa dežurnim lekarom, samo trenutak.",
                         "Odmah vas spajam sa dežurnim lekarom, ostanite na vezi."),
                  "ru": ("Соединяю вас с дежурным врачом, одну секунду.",
                         "Сейчас переключу вас на дежурного врача, оставайтесь на линии."),
                  "en": ("I'm connecting you to the doctor on duty, one moment.",
                         "I'm putting you through to the doctor on duty now, please stay on the line.")},
    "dovidjenja": {"sr": "Hvala na pozivu. Doviđenja.", "ru": "Спасибо за звонок. До свидания.",
                   "en": "Thank you for calling. Goodbye."},
}


def _jezik(ime: str, jezik: str) -> str:
    return jezik if jezik in FRAZE[ime] else "sr"


def varijanti(ime: str, jezik: str = "sr") -> int:
    """How many wordings a phrase has in the call language: a repeated phrase in a call sounds different
    (agent.Poziv._fraza). Without variants, s2s calls repeated the same apology 2-3 times within one call."""
    v = FRAZE[ime][_jezik(ime, jezik)]
    return len(v) if isinstance(v, tuple) else 1


def _tekst(ime: str, lang: str, n: int) -> str:
    v = FRAZE[ime][lang]
    return v[n % len(v)] if isinstance(v, tuple) else v


ULAW = "ulaw_8000"  # ElevenLabs output_format of the phone line: 8 kHz G.711 mu-law, the format of the call


def _put(model: str, lang: str, text: str) -> str:
    h = hashlib.sha256(f"{model}|{VOICE}|{lang}|{text}".encode()).hexdigest()[:20]
    return os.path.join(DIR, f"{h}.ulaw")


def ima(ime: str, model: str = "eleven_v4_turbo", jezik: str = "sr", n: int = 0) -> bool:
    """The phrase is already cached: no ElevenLabs key is needed for it."""
    lang = _jezik(ime, jezik)
    return os.path.exists(_put(model, lang, _tekst(ime, lang, n)))


def get(ime: str, model: str = "eleven_v4_turbo", jezik: str = "sr", n: int = 0) -> bytes:
    """Audio of wording n of a phrase (modulo their count) as 8 kHz mu-law; the cache is keyed by model, voice,
    language and text, each wording has its own file."""
    lang = _jezik(ime, jezik)
    text = _tekst(ime, lang, n)
    p = _put(model, lang, text)
    if os.path.exists(p):
        return open(p, "rb").read()
    # Offline tests (SEKRETAR_BEZ_MREZE=1, tests/call_flow): a phrase missing from the cache yields silence, not an
    # ElevenLabs request. Without this, a checkout lacking the cache directory synthesised phrases over the network and
    # an HTTP 429 aborted the suite without a result
    if os.environ.get("SEKRETAR_BEZ_MREZE") == "1":  # 20 ms of mu-law silence
        return b"\xff" * 160
    os.makedirs(DIR, exist_ok=True)
    body = json.dumps({"text": text, "model_id": model, "language_code": lang}).encode()
    req = urllib.request.Request(
        f"https://api.elevenlabs.io/v1/text-to-speech/{VOICE}?output_format={ULAW}", data=body,
        headers={"xi-api-key": keys.get("ELEVENLABS_API_KEY"), "Content-Type": "application/json"})
    data = urllib.request.urlopen(req, timeout=30).read()
    with open(p + ".tmp", "wb") as f:
        f.write(data)
    os.replace(p + ".tmp", p)
    with open(p + ".txt", "w", encoding="utf-8") as f:
        f.write(f"{model}\t{lang}\t{ULAW}\t{text}\n")
    return data


def tekst(ime: str, jezik: str = "sr", n: int = 0) -> str:
    return _tekst(ime, _jezik(ime, jezik), n)
