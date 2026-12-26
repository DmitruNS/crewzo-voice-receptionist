"""Sign-in by a secret link for the private pages of the bench bridges: the owner settings of web_phone.py and the
page of the person on duty of twilio_bridge.py.

A link `<path>?<parameter>=<secret>` (the secret comes from an environment variable, at least 128 bits) is only a
sign-in: the bridge answers 200 with a hop page and sets a cookie that holds an HMAC of the secret, not the secret
itself (`__Host-` prefix, HttpOnly, Secure, SameSite=Strict). The hop page itself navigates to the path without the
parameter; not a 303: in a redirect chain started by a click on a foreign site (mail, Telegram Web) the browser does not
send a Strict cookie. After that the pages check only the cookie, so the secret travels in one sign-in request and never
in request addresses, tab history or Referer. Without the secret in the environment the pages are closed to everyone.
Messenger link previews are refused: a link with a secret is opened by the messenger server, not by its recipient.
"""
import hmac
import os

from aiohttp import web

# link previews of messengers and social networks: a link with a secret is opened by the messenger server, not by the
# person it was sent to (a TelegramBot request used to get the page with 200). Such a request gets 403 and a log line
PREVJU = ("telegrambot", "whatsapp", "facebookexternalhit", "slackbot", "twitterbot", "discordbot", "skypeuripreview",
          "viber", "linkedinbot", "vkshare", "googlebot", "bingbot")


def pregled(req: web.Request) -> bool:
    """The request comes from a messenger or search engine link preview."""
    return any(b in req.headers.get("User-Agent", "").lower() for b in PREVJU)


class UlazPoLinku:
    """One private page family: the secret's environment variable, the link parameter, the cookie name, the purpose
    string of the cookie HMAC (cookies of different pages never match each other) and the hop page."""

    def __init__(self, env: str, parametar: str, kolacic: str, svrha: bytes, strana_ulaza: str):
        self.env, self.parametar, self.kolacic = env, parametar, kolacic
        self.svrha, self.strana_ulaza = svrha, strana_ulaza

    def _tajna(self) -> str:
        return os.environ.get(self.env, "")

    def vrednost(self) -> bytes | None:
        """The cookie value: an HMAC of the secret. No secret gives None."""
        tajna = self._tajna()
        return hmac.new(tajna.encode(), self.svrha, "sha256").hexdigest().encode() if tajna else None

    def ulaz(self, req: web.Request) -> bool:
        """The sign-in link parameter is right and the request is not a link preview (constant-time comparison, as
        bytes: compare_digest on strings with non-ASCII characters raises TypeError)."""
        tajna = self._tajna()
        if not tajna or pregled(req):
            return False
        return hmac.compare_digest(req.query.get(self.parametar, "").encode(), tajna.encode())

    def ok(self, req: web.Request) -> bool:
        """The cookie set by the sign-in is right. The link parameter has no effect here: the secret must not travel in
        request addresses."""
        t = self.vrednost()
        return t is not None and hmac.compare_digest(req.cookies.get(self.kolacic, "").encode(), t)

    def odgovor_ulaza(self) -> web.FileResponse:
        """The answer to a right sign-in link: the hop page with the cookie."""
        r = web.FileResponse(self.strana_ulaza, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        r.set_cookie(self.kolacic, self.vrednost().decode(), path="/", secure=True, httponly=True, samesite="Strict")
        return r
