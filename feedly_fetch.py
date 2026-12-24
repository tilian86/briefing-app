"""Feedly-Merkliste ("Read later") automatisch ins Briefing holen.

06.10.2026: Feedfunk ersetzt Feedly (FEEDLY_AKTIV = False). Die Artikel kommen
jetzt nur noch aus dem Feedfunk-Korb (vorauswahl_quelle.py); Volltext-Laden,
Paywall-Pruefung und Zeitungs-Logins laufen unveraendert hier. Der Feedly-Teil
unten bleibt als Reserve stehen.

Florian kuratiert im Feedly: alles Interessante bekommt das Lesezeichen. Dieses
Modul holt die Merkliste, laedt die Volltexte (auch hinter Paywall, ueber ein
persistentes Browser-Profil mit seinen Zeitungs-Logins) und liefert sie im
gleichen "mmm"-Blockformat wie TabClip — direkt einsetzbar im Paywall-Feld.

Technik: Playwright-Chromium mit PERSISTENTEM Profil (~/.briefing_news_profile),
gleiches Muster wie reader_upload.py. Einmal-Login im sichtbaren Fenster
(--login) bei Feedly, GEA und SWP/Tagblatt, danach laeuft alles headless.

WICHTIG — leises Scheitern ist verboten: Wenn ein Zeitungs-Login abgelaufen ist,
bekommt man statt Volltext nur den Anriss. Solche Treffer werden erkannt
(_detect_paywall_teaser, gleiche Logik wie in der TabClip-Extension), NICHT ins
Briefing uebernommen und laut gemeldet. Sie bleiben ausserdem in der Merkliste
stehen, damit nach dem Neu-Anmelden nichts verloren ist.

Das Feedly-Zugangstoken wird ausschliesslich IM Browser verwendet (fetch im
Seitenkontext) und niemals ausgelesen, geloggt oder gespeichert.

CLI:  python3 feedly_fetch.py --login    (sichtbares Fenster, einmalig)
      python3 feedly_fetch.py --status   (angemeldet? Exit 0/1)
      python3 feedly_fetch.py --list     (Merkliste zeigen, nichts laden)
      python3 feedly_fetch.py --fetch    (Volltexte holen, Blockformat ausgeben)
"""

import html
import json
import os
import re
import sys
import time
import browser_pfad  # muss VOR jedem Playwright-Import stehen (25.08.)
import fehlerbuch
import urllib.parse

PROFILE_DIR = os.path.expanduser("~/.briefing_news_profile")

# 13.09.: Der GEA haengt die Anmeldung seit seiner Umstellung (09.09.) an
# SITZUNGS-Cookies (rfFId, rfFUd, rfFp — ohne Ablaufdatum). Chromium wirft
# solche Cookies beim Beenden weg, und Playwright startet den Browser bei
# jedem Abruf neu. Folge: Florian meldete sich dreimal an, und jeder Abruf
# war trotzdem abgemeldet — Plus-Artikel kamen als Blindtext. Sein normales
# Chrome ueberlebt das nur, weil es beim Start die letzte Sitzung wieder-
# herstellt. Genau das bauen wir nach: Sitzungs-Cookies beim Anmelden
# sichern, beim Start wieder einsetzen. Es ist seine eigene, selbst getippte
# Anmeldung — der Server kann sie jederzeit fuer ungueltig erklaeren.
SITZUNG_PATH = os.path.expanduser("~/.briefing_news_sitzung.json")
_SITZUNG_DOMAINS = ("gea.de", "swp.de", "tagblatt.de", "feedly.com")
_COOKIE_FELDER = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")


def _sitzung_sichern(ctx, erzwingen: bool = False) -> int:
    """Sichert die Sitzungs-Cookies der Zeitungen. Rueckgabe: Anzahl.

    Kopflose Laeufe sichern nur, wenn sie selbst mit einer wiederhergestellten
    Sitzung gestartet sind — sonst wuerde ein abgemeldeter Lauf die gute
    Sicherung mit einer anonymen Sitzung ueberschreiben."""
    if not erzwingen and not getattr(ctx, "_briefing_sitzung", False):
        return 0
    try:
        alle = ctx.cookies()
    except Exception:
        return 0
    behalten = [{k: c.get(k) for k in _COOKIE_FELDER if k in c}
                for c in alle
                if float(c.get("expires", -1) or -1) < 0
                and any(d in (c.get("domain") or "") for d in _SITZUNG_DOMAINS)]
    if not behalten:
        return 0
    tmp = SITZUNG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"stand": time.time(), "cookies": behalten}, f)
    os.replace(tmp, SITZUNG_PATH)
    try:
        os.chmod(SITZUNG_PATH, 0o600)
    except Exception:
        pass
    return len(behalten)


def _sitzung_wiederherstellen(ctx) -> int:
    """Setzt gesicherte Sitzungs-Cookies in den frisch gestarteten Browser ein."""
    try:
        with open(SITZUNG_PATH, encoding="utf-8") as f:
            cookies = (json.load(f) or {}).get("cookies") or []
    except Exception:
        return 0
    if not cookies:
        return 0
    try:
        ctx.add_cookies(cookies)
    except Exception:
        return 0
    ctx._briefing_sitzung = True
    return len(cookies)
FEEDLY_URL = "https://feedly.com/i/saved"

# 06.10.2026: Feedfunk ersetzt Feedly. Die Artikel kommen nur noch aus dem
# Feedfunk-Korb (vorauswahl_quelle), Erledigt-Meldungen gehen nur dorthin.
# Kein Feedly-Browser, kein Feedly-Login mehr. Der Feedly-Code bleibt stehen —
# auf True zurueck, und alles laeuft wieder wie vorher.
FEEDLY_AKTIV = False
QUELLE_NAME = "Feedly" if FEEDLY_AKTIV else "Feedfunk"

# Zeitungen mit Abo-Login im Browser-Profil. Ohne Feedly wird der Login-Test vor
# dem Abruf nur noch gebraucht, wenn im Korb ein Artikel von dort liegt.
ABO_DOMAINS = ("gea.de", "swp.de", "tagblatt.de")

BLOCK_SEPARATOR = "\n\nmmm\n\n"

# Ab dieser Laenge gilt der im RSS mitgelieferte Text als vollwertig — dann
# muss die Artikelseite gar nicht erst geoeffnet werden (schneller, keine
# Login-Abhaengigkeit). Deutsche Nachrichten-Feeds liefern meist nur Anrisse,
# deshalb greift das eher selten.
FEED_TEXT_MIN_CHARS = 1500

# Zeitungen, bei denen ein Login noetig ist. Nur fuer die Anzeige/Statistik —
# ob ein Text wirklich abgeschnitten ist, entscheidet die Teaser-Erkennung.
PAYWALL_DOMAINS = (
    "gea.de", "swp.de", "tagblatt.de", "faz.net", "sueddeutsche.de",
    "zeit.de", "handelsblatt.com", "nytimes.com", "spiegel.de",
    "kontextwochenzeitung.de", "athletic.com", "wsj.com", "ft.com",
)

# Zeitungen OHNE Abo — dort kommt zwangslaeufig nur der Anriss. 26.08.: Florian
# hat kein Spiegel-Abo; seine beiden Spiegel-Artikel wurden jedes Mal als
# "Problem — Login pruefen" gemeldet, obwohl es nichts zu pruefen gab. Solche
# Treffer werden jetzt ruhig uebersprungen statt als Handlungsbedarf gemeldet.
# 21.10.2026: Auch bei Sueddeutsche und Investing.com hat Florian kein Abo —
# ihre Artikel kamen sonst jeden Tag als "Problem" zurueck.
KEIN_ZUGANG_DOMAINS = (
    "spiegel.de",
    "sueddeutsche.de",
    "investing.com",
)


def _ohne_zugang(url: str) -> bool:
    host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in KEIN_ZUGANG_DOMAINS)


# Spiegel der TabClip-Extension (extensions/tabclip/shared.js) — beide Listen
# bei Aenderungen synchron halten.
PAYWALL_MARKERS = (
    "sie haben bereits ein abo", "jetzt weiterlesen", "kennenlernabo", "jahresabo",
    "monatsabo", "probeabo", "kostenlos digitalzugang freischalten", "unbegrenzt lesen auf",
    "swp+", "tagblatt+", "sie wollen mehr", "digital-abo", "digitalabo",
    "anmelden und weiterlesen", "registrieren und weiterlesen", "jetzt registrieren",
    "jetzt anmelden", "bereits abonnent", "schon abonnent", "sind sie bereits abonnent",
    "jetzt kostenlos testen", "angebot auswählen", "zugriff auf alle artikel",
    "alle artikel frei lesen", "premium-artikel", "exklusiv für abonnenten",
    "artikel für abonnenten",
)


# Ab dieser Laenge ist ein Text erkennbar ein Volltext — dann sind Woerter wie
# "Jahresabo" oder "Jetzt anmelden" bloss Inhalt (Newsletter-Kasten, Kommentare,
# oder ein Artikel, der ueber Abos berichtet) und kein Hinweis auf einen Anriss.
VOLLTEXT_AB_WOERTERN = 400


# 16.12.2026 (Wartungslauf): the-decoder.de haengt unter JEDEN Artikel einen
# Werbekasten "THE DECODER+ ... Schon Abonnent? Anmelden". Der Abruf nimmt den Kasten
# mit, und die kurzen Meldungen (300-380 Woerter inkl. Kasten, Artikel selbst ca. 150)
# galten deshalb als "Paywall-Hinweis" — ~15 Fehlalarme zwischen 20.11. und 01.12.
# Geprueft an einem Beispielartikel: Text frei lesbar und vollstaendig, der Hinweis
# steht nur im Kasten darunter. Fuer diese Domain zaehlt NUR dieser eine Marker nicht;
# die uebrigen Marker und die Kuerze-Regel (unter 100 Woerter) gelten weiter.
MARKER_IGNORIEREN_FUER = {
    "the-decoder.de": ("schon abonnent",),
}


def _ignorierte_marker(url: str) -> tuple:
    host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    for dom, marker in MARKER_IGNORIEREN_FUER.items():
        if host == dom or host.endswith("." + dom):
            return marker
    return ()


# 24.12.2026: zeit.de zeigte dem Abruf statt des Artikels eine Sperrseite ("Ihre Anfrage
# wurde blockiert ...", 477 Woerter). Die war lang genug, um als Volltext durchzugehen —
# zwoelf Artikel galten als "vollstaendig". Eine Sperrseite erkennt man am ANFANG der
# Seite; ein Artikel UEBER Sperren hat dort Ueberschrift und Vorspann und ist laenger.
SPERRSEITE_BIS_WOERTER = 700
SPERRSEITE_ANFANG_ZEICHEN = 500
SPERRSEITE_MARKER = (
    "ihre anfrage wurde blockiert",
    "vor unbefugten und automatisierten zugriffen",
    "bestätigen sie, dass sie ein mensch sind",
    "verify you are human",
    "verifying you are human",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "sorry, you have been blocked",
    "our systems have detected unusual traffic",
    "you don't have permission to access",
)


def _sperrseite(text: str) -> bool:
    """True, wenn die Seite den automatischen Abruf abgewiesen hat statt den Artikel zu zeigen."""
    t = (text or "").strip()
    if len(t.split()) > SPERRSEITE_BIS_WOERTER:
        return False
    anfang = t[:SPERRSEITE_ANFANG_ZEICHEN].lower().replace("\u2019", "'")
    return any(m in anfang for m in SPERRSEITE_MARKER)


def _detect_paywall_teaser(text: str, url: str = ""):
    """Gibt einen Grund zurueck, wenn der Text nach Anriss statt Volltext aussieht.

    11.08.: Die Marker-Suche schlug im ganzen Text zu — und warf damit vier
    vollstaendige Artikel raus: heise (849 W, "Jetzt anmelden" im Newsletter-
    Kasten), Kontext (2142 W, dito), stadt-bremerhaven (2512 W, "Probeabo" war
    das THEMA des Artikels; 1856 W, "Jahresabo" stand in einem Leserkommentar).
    Marker zaehlen deshalb nur noch bei kurzen Texten.
    """
    t = (text or "").strip()
    if not t:
        return "leer"
    lower = t.lower()
    words = len(t.split())
    # 11.09.: Der GEA hat am 09.09. sein Anmeldesystem umgestellt. Seitdem liefert
    # er statt des Artikeltexts Blindtext ("Lorem ipsum dolor sit amet ...") — 110
    # Wörter, also zu lang für die Kürze-Regel und ohne Abo-Marker. Vier Artikel
    # scheiterten deshalb beim Schreiben, zehn weitere wurden aus dem Anriss
    # geschrieben, als wäre es der Artikel. Blindtext ist IMMER eine Sperre.
    if "lorem ipsum dolor sit amet" in lower:
        return "Blindtext statt Artikel — die Anmeldung bei dieser Zeitung trägt nicht mehr"
    if _sperrseite(t):
        return "Seite sperrt automatische Abrufe — kein Artikeltext"
    if words < VOLLTEXT_AB_WOERTERN:
        _ignoriert = _ignorierte_marker(url)   # 16.12.2026: Werbekasten, s. o.
        for marker in PAYWALL_MARKERS:
            if marker in _ignoriert:
                continue
            if marker in lower:
                return f"Paywall-Hinweis „{marker}“ bei nur {words} Wörtern"
    mid_sentence = t[-1] not in '.!?"\'»)' or t.endswith("…") or t.endswith("...")
    if words < 100 and (mid_sentence or words < 60):
        return f"verdächtig kurz ({words} Wörter) — Teaser statt Volltext?"
    return None


def _domain(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower().lstrip("www.")
    except Exception:
        return ""


def _is_paywall_domain(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in PAYWALL_DOMAINS)


def _ist_abo_domain(url: str) -> bool:
    host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in ABO_DOMAINS)


def login_check_noetig() -> bool:
    """Braucht der Abruf vorher den Login-Test? Mit Feedly immer. Ohne Feedly nur,
    wenn im Feedfunk-Korb ein Artikel von GEA/SWP/Tagblatt liegt — sonst startet
    fuer einen reinen Korb ohne Abo-Artikel gar kein Login-Browser.
    Im Zweifel (Korb nicht lesbar) lieber testen: True."""
    if FEEDLY_AKTIV:
        return True
    try:
        import vorauswahl_quelle
        items = vorauswahl_quelle.holen()
        if vorauswahl_quelle.letzter_fehler:
            return True
        return any(_ist_abo_domain(i.get("url", "")) for i in items)
    except Exception:
        return True


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p\s*>", "\n\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t ]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ── Browser ────────────────────────────────────────────────────────────────

def _launch(headless: bool = True):
    """Startet den Browser mit dem persistenten Profil.

    Wichtig: Chromium sperrt ein Profil — es kann immer nur EIN Prozess damit
    arbeiten. Lief parallel schon ein Abruf, scheiterte der zweite frueher mit
    einer kryptischen Playwright-Meldung (05.08.: ein Parallel-Testlauf hat
    Florians laufenden Abruf abgeschossen, ohne dass es jemand gemerkt hat).
    Jetzt gibt es dafuer eine klare Ansage.
    """
    from playwright.sync_api import sync_playwright
    p = sync_playwright().start()
    try:
        ctx = p.chromium.launch_persistent_context(
            PROFILE_DIR, headless=headless,
            viewport={"width": 1400, "height": 900}, locale="de-DE",
            args=["--disable-blink-features=AutomationControlled"],
        )
    except Exception as exc:
        try:
            p.stop()
        except Exception:
            pass
        text = str(exc)
        if browser_pfad.ist_browser_fehler(text):
            raise RuntimeError(browser_pfad.NACHINSTALL_HINWEIS) from exc
        if "ProcessSingleton" in text or "SingletonLock" in text or "already in use" in text.lower():
            raise RuntimeError(
                "Das Browser-Profil ist gerade belegt — es läuft schon ein Artikel-Abruf "
                "oder Login-Test. Bitte warten, bis der fertig ist, dann erneut versuchen."
            ) from exc
        raise
    _sitzung_wiederherstellen(ctx)
    return p, ctx


def _page(ctx):
    return ctx.pages[0] if ctx.pages else ctx.new_page()


# JS laeuft IM Seitenkontext von feedly.com. Das Zugangstoken bleibt dadurch im
# Browser — es wird nie nach Python zurueckgegeben, geloggt oder gespeichert.
_API_JS = """
async ([path, method]) => {
  const findToken = () => {
    const fields = ["feedlyToken", "access_token", "accessToken", "oauthToken", "token"];
    for (let i = 0; i < localStorage.length; i++) {
      const raw = localStorage.getItem(localStorage.key(i)) || "";
      if (raw.length < 20 || raw.indexOf("{") === -1) continue;
      try {
        const obj = JSON.parse(raw);
        for (const f of fields) {
          if (typeof obj?.[f] === "string" && obj[f].length > 20) return obj[f];
        }
      } catch (e) { /* kein JSON */ }
    }
    return null;
  };

  const url = "https://api.feedly.com" + path;
  const attempt = async (headers) => {
    const res = await fetch(url, { method, headers, credentials: "include" });
    const body = await res.text();
    return { status: res.status, body };
  };

  let out = await attempt({});
  if (out.status === 401 || out.status === 403) {
    const token = findToken();
    if (token) out = await attempt({ Authorization: "OAuth " + token });
  }
  return out;
}
"""


def _api(page, path: str, method: str = "GET", versuche: int = 3):
    """Feedly-API-Aufruf im Seitenkontext. Gibt geparstes JSON zurueck.

    Mit Wiederholung: nach vielen Aufrufen kurz hintereinander (z. B. 16 mal
    Loeschen) antwortet Feedly zeitweise gar nicht — beobachtet am 01.08. Ein
    einzelner Aussetzer soll den ganzen Abruf nicht kippen.
    """
    letzter = None
    out = None
    for versuch in range(1, max(1, versuche) + 1):
        try:
            out = page.evaluate(_API_JS, [path, method])
            break
        except Exception as exc:
            letzter = exc
            if "Failed to fetch" not in str(exc) or versuch == versuche:
                raise RuntimeError(
                    f"Feedly antwortet gerade nicht ({path}). "
                    f"Kurz warten und nochmal versuchen.") from exc
            page.wait_for_timeout(1500 * versuch)
    if out is None:
        raise RuntimeError(f"Feedly antwortet gerade nicht ({path}).") from letzter

    status = out.get("status")
    body = out.get("body") or ""
    if status in (429, 503):
        raise RuntimeError("Feedly bremst gerade ab (zu viele Anfragen). "
                           "In ein paar Minuten nochmal versuchen.")
    if status != 200:
        raise RuntimeError(f"Feedly-API {path} antwortete mit HTTP {status}.")
    if not body.strip():
        return {}
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Feedly-API {path}: Antwort nicht lesbar ({exc}).") from exc


def _open_feedly(page) -> None:
    """Feedly oeffnen und warten, bis die Seite WIRKLICH bereit ist.

    Wichtig: Die API-Aufrufe laufen im Seitenkontext. Steht die Seite noch auf
    about:blank oder einer Fehlerseite, scheitert jedes fetch() mit „Failed to
    fetch" — und das sah dann faelschlich nach „nicht angemeldet" aus (01.08.).
    """
    letzter = None
    for versuch in range(3):
        try:
            page.goto(FEEDLY_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:
            letzter = exc
            page.wait_for_timeout(2000 * (versuch + 1))
            continue
        try:
            page.wait_for_function(
                "() => location.hostname.endsWith('feedly.com') "
                "&& document.readyState !== 'loading'",
                timeout=20000)
            page.wait_for_timeout(2500)
            # Feedly liefert bei Drosselung eine nackte Seite „Too Many
            # Requests (HAP429)" aus. Ohne diese Erkennung sah das aus wie
            # „nicht angemeldet" — mit falscher Login-Aufforderung (01.08.).
            try:
                if "HAP429" in (page.inner_text("body") or "")[:400]:
                    raise RuntimeError(
                        "Feedly bremst gerade ab (zu viele Anfragen in kurzer Zeit). "
                        "Deine Anmeldung ist in Ordnung — bitte 10-15 Minuten warten.")
            except RuntimeError:
                raise
            except Exception:
                pass
            return
        except RuntimeError:
            # Eigene, aussagekräftige Meldung (z. B. Drosselung) — nicht
            # wiederholen und nicht hinter einer Sammelmeldung verstecken.
            raise
        except Exception as exc:
            letzter = exc
            page.wait_for_timeout(2000 * (versuch + 1))
    if letzter:
        raise RuntimeError(f"Feedly-Seite lädt nicht ({letzter.__class__.__name__}).")


def _login_state(page) -> tuple:
    """('ok'|'anonym'|'netz', detail) — trennt „nicht angemeldet" von „Netz kaputt".

    Ohne diese Unterscheidung meldete ein Netzaussetzer „Nicht bei Feedly
    angemeldet" und schickte einen zum Login, obwohl die Anmeldung stand (01.08.).
    """
    try:
        profile = _api(page, "/v3/profile")
        return ("ok", profile.get("id") or "") if profile.get("id") else ("anonym", "")
    except RuntimeError as exc:
        text = str(exc)
        if "antwortet gerade nicht" in text or "bremst" in text:
            return ("netz", text)
        return ("anonym", text)
    except Exception as exc:
        return ("netz", str(exc))


def _logged_in_now(page) -> bool:
    return _login_state(page)[0] == "ok"


# ── Merkliste ──────────────────────────────────────────────────────────────

def _entry_url(entry: dict) -> str:
    for alt in entry.get("alternate") or []:
        href = (alt or {}).get("href")
        if href and href.startswith("http"):
            return href
    for key in ("canonicalUrl", "originId"):
        val = entry.get(key)
        if isinstance(val, str) and val.startswith("http"):
            return val
    return ""


def list_saved(page, limit: int = 2000) -> list:
    """Liest die Read-later-Liste. Ergebnis: Liste von dicts."""
    profile = _api(page, "/v3/profile")
    user_id = profile.get("id")
    if not user_id:
        raise RuntimeError("Feedly-Profil nicht lesbar — bist du angemeldet?")

    stream_id = f"user/{user_id}/tag/global.saved"
    # 10.08.: Kein Deckel mehr — Feedly liefert die Liste seitenweise, also wird
    # geblaettert, bis nichts mehr kommt. Vorher holten wir stur die neuesten 100;
    # bei ~120 markierten fielen die 20 aeltesten unbemerkt hinten runter.
    # `limit` ist nur noch eine Notbremse gegen Endlosschleifen.
    basis = ("/v3/streams/contents?streamId=" + urllib.parse.quote(stream_id, safe="")
             + "&count=250&ranked=newest")
    roh, fortsetzung = [], None
    while True:
        pfad = basis + (f"&continuation={urllib.parse.quote(fortsetzung, safe='')}" if fortsetzung else "")
        data = _api(page, pfad)
        seite = data.get("items") or []
        roh.extend(seite)
        fortsetzung = data.get("continuation")
        if not fortsetzung or not seite or len(roh) >= max(int(limit), 250):
            break

    items = []
    for entry in roh:
        url = _entry_url(entry)
        if not url:
            continue
        feed_html = ((entry.get("content") or {}).get("content")
                     or (entry.get("summary") or {}).get("content") or "")
        items.append({
            "entry_id": entry.get("id") or "",
            "title": (entry.get("title") or "").strip() or url,
            "url": url,
            "feed": ((entry.get("origin") or {}).get("title") or "").strip(),
            "published": entry.get("published") or entry.get("crawled") or 0,
            "feed_text": _strip_html(feed_html),
            "text": "",
            "source": "",
            "problem": "",
        })
    return {"user_id": user_id, "items": items}


# ── Volltexte ──────────────────────────────────────────────────────────────

# Gleiche Strategie wie die TabClip-Extension: bevorzugt den Artikel-Container,
# faellt aber auf den ganzen Body zurueck, damit nie Inhalt verloren geht.
_EXTRACT_JS = """
() => {
  const bodyText = (document.body?.innerText || "").trim();
  let best = "";
  for (const sel of ["article", "main", '[role="main"]']) {
    for (const el of document.querySelectorAll(sel)) {
      const t = (el.innerText || "").trim();
      if (t.length > best.length) best = t;
    }
  }
  if (best.length >= 500 && best.length >= bodyText.length * 0.5) return best;
  return bodyText;
}
"""


def _fetch_article_text(page, url: str) -> str:
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(1800)
    # Cookie-Banner einmalig wegklicken (Profil merkt sich die Entscheidung).
    for label in ("Alle ablehnen", "Ablehnen", "Nur notwendige", "Reject all"):
        try:
            btn = page.locator(f"text={label}")
            if btn.count() and btn.first.is_visible():
                btn.first.click(timeout=2500)
                page.wait_for_timeout(800)
                break
        except Exception:
            pass
    return (page.evaluate(_EXTRACT_JS) or "").strip()


# ── Original-Pressemitteilung statt gesperrter Seite ───────────────────────
# 21.10.2026: medicalxpress.com antwortet dem Headless-Browser mit HTTP 400 — alle
# zehn Artikel im Korb kamen als "Teaser" zurueck. Fast jeder Beitrag dort ist aber
# eine Pressemitteilung (Uni-Newsroom, EurekAlert!, Journal), die frei lesbar ist.
# Fuer diese Domains laden wir deshalb NICHT die gesperrte Seite (und umgehen
# nichts), sondern lassen die Claude-CLI (Max-Abo, Sonnet) die Original-Quelle
# suchen und laden die mit dem normalen Abruf. Klappt das nicht, gilt der Artikel
# wie "kein Zugang": still uebersprungen und aus dem Korb genommen.
ORIGINALQUELLE_DOMAINS = ("medicalxpress.com",)
ORIGINALQUELLE_TIMEOUT_S = 150
# Kopier-/Zwischenseiten, die selbst NICHT die Original-Pressemitteilung sind.
_KEINE_ORIGINALQUELLE = (
    "medicalxpress.com", "phys.org", "sciencex.com", "techxplore.com",
    "news.google.com", "facebook.com", "twitter.com", "x.com", "linkedin.com",
    "youtube.com", "reddit.com",
)

_ORIGINALQUELLE_PROMPT = """Aufgabe: Finde die ORIGINAL-Pressemitteilung zu einem Forschungsbeitrag.

Der Beitrag steht auf medicalxpress.com, das ist aber nur eine Kopie und fuer uns gesperrt. \
Rufe medicalxpress.com, phys.org und sciencex.com NICHT ab. Suche stattdessen mit WebSearch die frei lesbare \
Original-Quelle: die Pressemitteilung der Universitaet/Forschungseinrichtung (Newsroom), eine EurekAlert!-Meldung \
oder die Pressemitteilung des Fachjournals. Bevorzuge die Seite der Einrichtung vor EurekAlert!, und beides vor \
Nachrichtenseiten. Keine Bezahlschranken, keine PDF-Studien, keine Social-Media-Seiten. \
Pruefe mit WebFetch kurz, dass die Seite wirklich zu DIESEM Beitrag gehoert (gleiche Studie/Einrichtung) \
und den Text frei zeigt. Hoechstens 3 bis 4 Suchen.

BEITRAG (deutscher Titel und Anriss aus unserem Feed, die Originalsprache ist meist Englisch):
Titel: {titel}
Anriss: {anriss}
Adresse der gesperrten Kopie (nur zur Orientierung, die Adresse verraet oft den englischen Titel): {url}

AUSGABE: Gib NUR die Adresse(n) aus: bis zu 3, die beste zuerst, je eine pro Zeile, ohne jeden weiteren Text. \
Findest du keine passende frei lesbare Original-Pressemitteilung, schreibe nur das Wort KEINE."""


def _braucht_originalquelle(url: str) -> bool:
    host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in ORIGINALQUELLE_DOMAINS)


def _originalquelle_urls(antwort: str) -> list:
    """Zieht die Adressen aus der Antwort der CLI und wirft Kopier-/Social-Seiten raus."""
    urls = []
    for roh in re.findall(r"https?://[^\s<>\")\]]+", antwort or ""):
        u = roh.rstrip(".,;:)*`'")
        host = (urllib.parse.urlparse(u).hostname or "").lower()
        if not host or any(host == d or host.endswith("." + d) for d in _KEINE_ORIGINALQUELLE):
            continue
        if u.lower().split("?")[0].endswith(".pdf"):
            continue
        if u not in urls:
            urls.append(u)
    return urls[:3]


def _originalquelle_suchen(item: dict, timeout_s: int = ORIGINALQUELLE_TIMEOUT_S) -> list:
    """Fragt die Claude-CLI (nur WebSearch/WebFetch) nach der Original-Pressemitteilung.

    Gleiche Umgebung wie alle Briefing-Aufrufe (briefing_core): ANTHROPIC_* raus,
    CLAUDE_CODE_DISABLE_CLAUDE_MDS=1, Max-Abo statt API-Schluessel. Gibt eine Liste
    von Adressen zurueck, bei jedem Fehler []."""
    try:
        import briefing_core as _bc
        cli = _bc._locate_claude_cli()
        if not cli:
            return []
        prompt = _ORIGINALQUELLE_PROMPT.format(
            titel=(item.get("title") or "")[:300],
            anriss=(item.get("feed_text") or "")[:700] or "(kein Anriss)",
            url=item.get("url") or "")
        # --tools/--mcp-config selbst setzen: dann laesst _run_claude_cli_subprocess_
        # streaming den Aufruf unangetastet (keine Connectoren, keine Schreibwerkzeuge).
        cmd = [cli, "--print", "--output-format", "text", "--model", "sonnet",
               "--dangerously-skip-permissions", "--effort", _bc.cli_effort("mechanik"),
               "--tools", "WebSearch,WebFetch",
               "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
        sr = _bc._run_claude_cli_subprocess_streaming(
            cmd, prompt, timeout_seconds=timeout_s, expected_duration_s=45.0,
            label="Original-Pressemitteilung suchen", use_caffeinate=False,
            idle_timeout_s=float(timeout_s), parse_stream_json=True)
        if not sr.get("ok") or sr.get("returncode") not in (0, None):
            return []
        return _originalquelle_urls(sr.get("stdout") or "")
    except Exception as exc:
        print(f"  ! Original-Quellen-Suche fehlgeschlagen: {exc.__class__.__name__}: {str(exc)[:120]}",
              file=sys.stderr)
        return []


def _originalquelle_holen(neue_seite, item: dict, say=None):
    """Holt statt der gesperrten Seite die frei lesbare Original-Pressemitteilung.

    neue_seite: Funktion, die eine frische Browser-Seite liefert (der Browser startet
    erst dann). Rueckgabe: (text, quell_url) oder None. Wirft nie — der Lauf darf
    an einem einzelnen Artikel nicht scheitern."""
    def _sag(msg):
        if say:
            try:
                say(msg)
            except Exception:
                pass

    try:
        kandidaten = _originalquelle_suchen(item)
        if not kandidaten:
            return None
        for quelle in kandidaten:
            seite = None
            try:
                seite = neue_seite()
                text = _fetch_article_text(seite, quelle)
            except Exception as exc:
                _sag(f"   · {_domain(quelle)} nicht ladbar ({exc.__class__.__name__})")
                continue
            finally:
                if seite is not None:
                    try:
                        seite.close()
                    except Exception:
                        pass
            grund = _detect_paywall_teaser(text)
            if grund:
                _sag(f"   · {_domain(quelle)} unbrauchbar: {grund}")
                continue
            kopf = f"Quelle: Pressemitteilung {_domain(quelle)} ({quelle})"
            return kopf + "\n\n" + text, quelle
    except Exception as exc:
        print(f"  ! Original-Quelle fuer '{(item.get('title') or '')[:50]}': "
              f"{exc.__class__.__name__}", file=sys.stderr)
    return None


def _norm_url(url: str) -> str:
    """URL-Form fuer den Dublettenvergleich: ohne Schema, www, Tracking und Slash."""
    u = (url or "").strip()
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"^www\.", "", u)
    u = u.split("#")[0]
    u = re.sub(r"[?&](utm_[^&]*|fbclid|gclid|ref)=[^&]*", "", u)
    return u.rstrip("/?&").lower()


def fetch_all(limit: int = 2000, progress=None, headless: bool = True,
              skip_urls=None, skip_ids=None) -> dict:
    """Holt Merkliste + Volltexte (seit 06.10.2026 ohne Feedly: nur den Feedfunk-Korb).

    skip_urls / skip_ids: was schon im Briefing-Feld steht bzw. schon auf der
    Aufraeum-Liste vorgemerkt ist, wird uebersprungen — sonst landet derselbe
    Artikel beim zweiten Knopfdruck ein zweites Mal im Feld.

    Rueckgabe: {"ok": [...], "problems": [...], "skipped": [...], "user_id": str}
    "ok" enthaelt nur Eintraege mit brauchbarem Volltext.
    """
    def say(msg):
        if progress:
            try:
                progress(msg)
            except Exception:
                pass

    # 06.10.2026: Der Browser startet erst, wenn er wirklich gebraucht wird — mit
    # Feedly sofort, mit Feedfunk erst für den ersten Artikel, dessen Feed-Text
    # nicht reicht. Ein leerer Korb kommt so ganz ohne Browser aus.
    p = ctx = page = None

    def _seite():
        nonlocal p, ctx, page
        if page is None:
            p, ctx = _launch(headless=headless)
            page = _page(ctx)
        return page

    def _neue_seite():
        _seite()
        return ctx.new_page()

    try:
        vw_doppelt = []
        vw_items = []
        if FEEDLY_AKTIV:
            _open_feedly(_seite())
            _zustand, _detail = _login_state(page)
            if _zustand == "netz":
                raise RuntimeError(f"Feedly ist gerade nicht erreichbar. {_detail}")
            if _zustand != "ok":
                raise RuntimeError(
                    "Nicht bei Feedly angemeldet. Einmalig einrichten:\n"
                    "    python3 feedly_fetch.py --login"
                )

            listing = list_saved(page, limit=limit)
            items = listing["items"]
            user_id = listing["user_id"]
            say(f"{len(items)} Artikel in der Merkliste.")
            # 09.08.: Bei limit=100 fielen 20 aeltere Artikel unbemerkt hinten runter
            # ("ranked=newest" holt die NEUESTEN zuerst) — deshalb Deckel auf 250 und
            # eine laute Warnung, falls er doch erreicht wird.
            if len(items) >= limit:
                say(f"⚠️ Notbremse bei {limit} Einträgen gegriffen — das wäre höchst ungewöhnlich, bitte melden!")

            # 05.10.: Zweite Quelle — was Florian auf der Feedfunk-Seite angehakt hat
            # (entry_id "vw:…"). Steht derselbe Artikel schon in der Merkliste, gilt er
            # als übersprungen (wird nach dem Briefing trotzdem im Korb abgehakt).
            # Ein Netzproblem dort darf das Briefing nie stören: holen() liefert dann [].
            try:
                import vorauswahl_quelle
                vw_items = vorauswahl_quelle.holen()
                if vorauswahl_quelle.letzter_fehler:
                    say(f"⚠️ Feedfunk-Vorauswahl übersprungen: {vorauswahl_quelle.letzter_fehler}")
            except Exception as exc:
                vw_items = []
                say(f"⚠️ Feedfunk-Vorauswahl übersprungen ({exc.__class__.__name__})")
        else:
            # 06.10.2026: Feedfunk ist die einzige Quelle. Hier darf ein Fehler
            # NICHT still [] werden — sonst sähe ein Netzproblem aus wie "Korb leer".
            import vorauswahl_quelle
            if not vorauswahl_quelle.eingerichtet():
                raise RuntimeError("Feedfunk ist nicht eingerichtet (~/.feedfunk/sync.json fehlt).")
            items = vorauswahl_quelle.holen()
            if vorauswahl_quelle.letzter_fehler:
                raise RuntimeError(f"{vorauswahl_quelle.letzter_fehler} — bitte gleich noch mal versuchen.")
            user_id = ""
            say(f"{len(items)} Artikel im Feedfunk-Korb.")
        if vw_items:
            _merk_urls = {_norm_url(i["url"]) for i in items}
            vw_neu = []
            for i in vw_items:
                if _norm_url(i["url"]) in _merk_urls:
                    vw_doppelt.append(i)
                else:
                    _merk_urls.add(_norm_url(i["url"]))
                    vw_neu.append(i)
            items = items + vw_neu
            say(f"+ {len(vw_neu)} aus der Feedfunk-Vorauswahl"
                + (f" ({len(vw_doppelt)} standen schon in der Merkliste)." if vw_doppelt else "."))

        # Dubletten aussortieren, BEVOR die Volltexte geladen werden — spart
        # Zeit und verhindert, dass derselbe Artikel zweimal im Feld landet.
        _skip_urls = {_norm_url(u) for u in (skip_urls or []) if u}
        _skip_ids = set(skip_ids or [])
        skipped = [i for i in items
                   if _norm_url(i["url"]) in _skip_urls or i["entry_id"] in _skip_ids]
        if skipped:
            _skip_set = {id(i) for i in skipped}
            items = [i for i in items if id(i) not in _skip_set]
            say(f"{len(skipped)} bereits im Briefing — übersprungen.")
        # Vorauswahl-Einträge, die schon als Merklisten-Artikel kommen: mit auf die
        # Aufräumliste (über "skipped"), damit sie nach dem Briefing aus dem Korb gehen.
        skipped = skipped + vw_doppelt

        ok, problems, ohne_zugang = [], [], []
        for idx, item in enumerate(items, 1):
            title = item["title"][:55]
            # 1) Reicht der Text aus dem Feed schon?
            if len(item["feed_text"]) >= FEED_TEXT_MIN_CHARS:
                item["text"] = item["feed_text"]
                item["source"] = "Feed"
            elif _braucht_originalquelle(item["url"]):
                # 21.10.2026: gesperrte Seite (medicalxpress) -> Original-Pressemitteilung.
                say(f"[{idx}/{len(items)}] suche Original-Pressemitteilung: {title}")
                _orig = _originalquelle_holen(_neue_seite, item, say)
                if _orig:
                    item["text"], item["original_url"] = _orig
                    item["source"] = "Pressemitteilung"
                else:
                    item["problem"] = "Original-Pressemitteilung nicht gefunden — übersprungen"
                    ohne_zugang.append(item)
                    continue
            else:
                say(f"[{idx}/{len(items)}] lade: {title}")
                seite = _seite()   # Startfehler (Profil belegt …) sollen den Abruf abbrechen
                try:
                    item["text"] = _fetch_article_text(seite, item["url"])
                    item["source"] = "Seite"
                except Exception as exc:
                    item["problem"] = f"Seite nicht ladbar ({exc.__class__.__name__})"
                    problems.append(item)
                    continue

            reason = _detect_paywall_teaser(item["text"], item.get("url"))
            # Der laengere von beiden gewinnt — manchmal hat der Feed mehr als
            # die Seite (z. B. wenn die Seite hinter einer Huerde steht).
            if reason and len(item["feed_text"]) > len(item["text"]):
                item["text"] = item["feed_text"]
                item["source"] = "Feed"
                reason = _detect_paywall_teaser(item["text"], item.get("url"))

            if reason and _ohne_zugang(item.get("url")):
                # Kein Abo, kein Handlungsbedarf: still uebergehen und aus der
                # Merkliste nehmen, damit er nicht immer wieder auftaucht.
                item["problem"] = "kein Abo bei dieser Zeitung — übersprungen"
                ohne_zugang.append(item)
            elif reason:
                item["problem"] = reason
                problems.append(item)
                fehlerbuch.eintragen("Feedly-Volltext", reason,
                                     {"titel": item.get("title", "")[:90],
                                      "url": item.get("url", "")[:140]})
            else:
                ok.append(item)

        _zusatz = f", {len(ohne_zugang)} ohne Zugang übersprungen" if ohne_zugang else ""
        say(f"Fertig: {len(ok)} vollständig, {len(problems)} problematisch{_zusatz}.")
        return {"ok": ok, "problems": problems, "skipped": skipped,
                "ohne_zugang": ohne_zugang, "user_id": user_id}
    finally:
        if ctx is not None:
            try:
                _sitzung_sichern(ctx)
            except Exception:
                pass
            try:
                ctx.close()
            except Exception:
                pass
        if p is not None:
            try:
                p.stop()
            except Exception:
                pass


def mark_done(entry_ids, user_id: str = "", headless: bool = True) -> int:
    """Entfernt Eintraege aus der Feedly-Merkliste. Gibt die Anzahl zurueck.

    Wird bewusst ERST nach einem erfolgreichen Briefing aufgerufen — bricht der
    Lauf ab, bleibt die Merkliste vollstaendig erhalten.
    """
    entry_ids = [e for e in (entry_ids or []) if e]
    if not entry_ids:
        return 0

    # 05.10.: "vw:"-Ids stammen aus der Feedfunk-Vorauswahl — die gehen an den
    # Feedfunk-Korb, nicht an Feedly. Ohne Feedly-Ids startet gar kein Browser.
    vw_ids = [e for e in entry_ids if str(e).startswith("vw:")]
    entry_ids = [e for e in entry_ids if not str(e).startswith("vw:")]
    removed_vw = 0
    if vw_ids:
        try:
            import vorauswahl_quelle
            removed_vw = vorauswahl_quelle.erledigt(vw_ids)
        except Exception as exc:
            print(f"  ! Feedfunk-Korb nicht abgehakt: {exc}", file=sys.stderr)
    if not entry_ids:
        return removed_vw
    if not FEEDLY_AKTIV:
        # 06.10.2026: Feedly ist abgeschaltet. Alte Feedly-Ids (noch vorgemerkt aus
        # der Zeit davor) gehen nirgends mehr hin — als erledigt zählen, damit sie
        # nicht ewig auf der Aufräumliste stehen. Feedly selbst bleibt unberührt.
        print(f"  · {len(entry_ids)} alte Feedly-Einträge nicht mehr abgehakt "
              "(Feedly ist abgeschaltet).", file=sys.stderr)
        return removed_vw + len(entry_ids)

    p, ctx = _launch(headless=headless)
    try:
        page = _page(ctx)
        _open_feedly(page)
        if not user_id:
            user_id = (_api(page, "/v3/profile") or {}).get("id") or ""
        if not user_id:
            raise RuntimeError("Feedly-Profil nicht lesbar — nichts entfernt.")

        tag_id = urllib.parse.quote(f"user/{user_id}/tag/global.saved", safe="")
        # Feedly nimmt mehrere Eintraege pro Aufruf (kommagetrennt). 16 einzelne
        # Loeschungen haben am 01.08. eine Sperre ausgeloest (HAP429) — in
        # Zehnergruppen sind daraus zwei Aufrufe statt sechzehn.
        removed = 0
        gruppen = [entry_ids[i:i + 10] for i in range(0, len(entry_ids), 10)]
        # 11.09.: Zwei Aufraeum-Laeufe kurz hintereinander (zwei Briefings aus einem
        # Artikelberg) — ab dem fuenften Zehnerpaket antwortete Feedly nicht mehr,
        # 89 Artikel blieben stehen. Deshalb jetzt mit Geduld statt stur durch:
        # bei Abweisung warten und nochmal, mit wachsender Pause.
        for nr, gruppe in enumerate(gruppen):
            ids = ",".join(urllib.parse.quote(e, safe="") for e in gruppe)
            for versuch, pause_ms in enumerate((0, 15000, 45000, 90000)):
                if pause_ms:
                    print(f"  … Gruppe {nr + 1}: warte {pause_ms // 1000}s und versuche es nochmal.",
                          file=sys.stderr)
                    page.wait_for_timeout(pause_ms)
                try:
                    _api(page, f"/v3/tags/{tag_id}/{ids}", method="DELETE")
                    removed += len(gruppe)
                    break
                except Exception as exc:
                    letzter = str(exc)[:120]
            else:
                print(f"  ! Gruppe {nr + 1} bleibt stehen: {letzter}", file=sys.stderr)
            if nr + 1 < len(gruppen):
                page.wait_for_timeout(2500)   # freundlich zum Server bleiben
        return removed + removed_vw
    finally:
        try:
            _sitzung_sichern(ctx)
        except Exception:
            pass
        try:
            ctx.close()
        except Exception:
            pass
        try:
            p.stop()
        except Exception:
            pass


# ── Zeitungs-Login-Test ────────────────────────────────────────────────────
# Startseite je Zeitung → erster Artikel-Link → Volltext holen → Anriss-Pruefung.
# Damit prueft man VOR dem Briefing, ob die Logins noch tragen (Tagblatt wirft
# einen gelegentlich raus). Hinweis: Erwischt der Test zufaellig einen freien
# Artikel, kann er "ok" melden, obwohl das Login weg ist — deshalb prueft der
# eigentliche Abruf trotzdem weiterhin jeden einzelnen Artikel.
# Kontoseiten mit Anmelde-Zeichen. 21.10.2026: Nur noch ein ZUSATZ-Hinweis, kein
# Urteil mehr. Die Kontoseite zeigte "Abmelden", waehrend die Abo-Artikel schon
# gesperrt waren (Konto-Sitzung und Abo-Freischaltung laufen getrennt ab) — der
# Test meldete "angemeldet", und das Briefing bekam 350-Woerter-Anrisse. Maßgeblich
# ist jetzt allein, ob ein ECHTER Abo-Artikel vollstaendig kommt (siehe
# _zeitung_pruefen).
KONTO_PROBEN = {
    "SWP/Tagblatt": ("https://www.swp.de/mein-konto", "abmelden"),
}


NEWSPAPER_PROBES = (
    # GEA-Ressortseiten enden auf .html — ohne das kommt eine Fehlerseite (03.08. getestet).
    ("GEA", "https://www.gea.de/reutlingen.html"),
    ("SWP/Tagblatt", "https://www.swp.de/lokales/tuebingen/"),
)

_FIND_ARTICLE_LINKS_JS = """
() => {
  const out = [];
  for (const a of document.querySelectorAll('a[href]')) {
    const h = a.href || "";
    if ((/_arid,\\d+\\.html/.test(h) || /-\\d{6,}\\.html/.test(h)) && !out.includes(h)) out.push(h);
    if (out.length >= 6) break;
  }
  return out;
}
"""

# 21.10.2026: Wie oben, aber MIT Bezahl-Kennzeichnung der Karte auf der Listenseite
# (GEA: Klasse "paywall", SWP: Plus-Symbol "plus--whitemode"/"plus-icon"). Damit prueft
# der Login-Test gezielt Abo-Artikel statt zufaelliger freier Meldungen.
_FIND_ARTICLE_CARDS_JS = r"""
() => {
  const out = [], seen = new Set();
  for (const a of document.querySelectorAll('a[href]')) {
    const h = a.href || "";
    if (!(/_arid,\d+\.html/.test(h) || /-\d{6,}\.html/.test(h)) || seen.has(h)) continue;
    seen.add(h);
    const card = a.closest('article, li, [class*=teaser], [class*=card]')
      || (a.parentElement && a.parentElement.parentElement);
    const html = card ? card.outerHTML : "";
    out.push({url: h, bezahl: /paywall|plus-icon|plus--whitemode/i.test(html)});
    if (out.length >= 16) break;
  }
  return out;
}
"""


# Eindeutige Beweise fuer "nicht angemeldet" — diese Saetze stehen NUR in der
# Anmelde-Aufforderung, nicht im Artikeltext. 14.08.: Der alte Test nahm einen
# zufaelligen Artikel von der Startseite; erwischte er einen freien, meldete er
# faelschlich "angemeldet", waehrend neun Premium-Artikel als Anriss zurueckkamen.
LOGIN_AUFFORDERUNG = (
    "sie haben bereits ein abo", "hier einloggen", "jetzt weiterlesen mit",
    "kennenlernabo", "anmelden und weiterlesen",
)


LOGIN_CHECK_CACHE = os.path.expanduser("~/.briefing_login_check.json")


def login_check_zwischenstand(max_alter_min: int = 180):
    """Gespeichertes Login-Ergebnis, wenn es noch frisch genug ist — sonst None.
    Startet KEINEN Browser. (21.10.2026: aus login_check_cached herausgeloest, damit die
    Selbst-Anmeldung selbst entscheidet, ob sie frisch pruefen muss.)"""
    import time as _t
    try:
        daten = json.loads(open(LOGIN_CHECK_CACHE, encoding="utf-8").read())
        if (_t.time() - daten.get("stand", 0)) < max_alter_min * 60:
            erg = daten.get("ergebnis") or []
            if not FEEDLY_AKTIV:   # alter Zwischenstand von vor der Umstellung
                erg = [e for e in erg if e.get("name") != "Feedly"]
            return erg
    except Exception:
        pass
    return None


def login_check_cached(max_alter_min: int = 180) -> list:
    """Login-Ergebnis mit Zwischenspeicher — damit der Abruf nicht jedes Mal
    25 Sekunden extra braucht. 16.08.: Florian soll VOR dem Holen erfahren,
    dass ein Login weg ist, statt hinterher Anrisse im Feld zu finden."""
    erg = login_check_zwischenstand(max_alter_min)
    if erg is not None:
        return erg
    ergebnis = check_newspaper_logins()
    _login_check_speichern(ergebnis)
    return ergebnis


def _login_check_speichern(ergebnis: list) -> None:
    import time as _t
    try:
        with open(LOGIN_CHECK_CACHE, "w", encoding="utf-8") as fh:
            json.dump({"stand": _t.time(), "ergebnis": ergebnis}, fh, ensure_ascii=False)
    except Exception:
        pass


def login_check_verwerfen() -> None:
    """Zwischenspeicher wegwerfen — nach einem Login-Fenster oder auf Zuruf."""
    try:
        if os.path.exists(LOGIN_CHECK_CACHE):
            os.remove(LOGIN_CHECK_CACHE)
    except Exception:
        pass


LOGIN_ZIELE = {
    "feedly": FEEDLY_URL,
    "gea": "https://www.gea.de/login.html",
    "swp": "https://www.swp.de/",
}

# Anzeigename aus dem Login-Test -> Schluessel in LOGIN_ZIELE
LOGIN_ZIEL_NAMEN = {"Feedly": "feedly", "GEA": "gea", "SWP/Tagblatt": "swp"}


def alle_login_ziele() -> list:
    """Alle Anmelde-Ziele, die diese App braucht (fuer 'Fenster trotzdem oeffnen')."""
    return (["feedly"] if FEEDLY_AKTIV else []) + ["gea", "swp"]


def login_ziele_fuer(eintraege) -> list:
    """Anmelde-Ziele zu Eintraegen des Login-Tests (z. B. den fehlenden). Ein Eintrag
    kann ein eigenes "ziel" mitbringen (Schluessel oder URL), sonst gilt sein Name."""
    ziele = []
    for e in eintraege or []:
        z = e.get("ziel") or LOGIN_ZIEL_NAMEN.get(e.get("name"))
        if z and z not in ziele:
            ziele.append(z)
    return ziele


def _login_start_url(ziel: str) -> str:
    standard = "feedly" if FEEDLY_AKTIV else "gea"
    ziel = ziel or standard
    return LOGIN_ZIELE.get((ziel or "").lower(),
                           ziel if "://" in str(ziel) else LOGIN_ZIELE[standard])


def _login_seite_laden(page, start: str) -> None:
    # 14.09.: Florian haengt unterwegs am iPhone-Hotspot. Faellt der genau
    # beim Oeffnen kurz aus, stand bisher die Chromium-Dino-Seite da und
    # das Fenster war nutzlos — er hat dreimal vergeblich probiert.
    # Deshalb: mehrfach versuchen, mit Pausen.
    for versuch in range(6):
        try:
            page.goto(start, wait_until="domcontentloaded", timeout=30000)
            if "ERR_" not in (page.title() or ""):
                break
        except Exception:
            pass
        if versuch < 5:
            page.wait_for_timeout(4000)


def open_login_window(ziel="") -> None:
    """Oeffnet das sichtbare Anmeldefenster und wartet, bis Florian es schliesst.
    Passwoerter tippt er selbst — die App speichert und sieht keine Zugangsdaten.

    `ziel`: "feedly" | "gea" | "swp" oder eine komplette URL — oder eine LISTE davon
    (21.10.2026): dann bekommt jedes Ziel einen eigenen Tab im selben Fenster, und die
    Funktion kehrt erst zurueck, wenn ALLE Tabs/Fenster zu sind. Ohne Angabe: Feedly,
    seit der Umstellung auf Feedfunk (06.10.2026) GEA.
    """
    ziele = [ziel] if isinstance(ziel, str) else list(ziel or [""])
    starts = []
    for z in ziele:
        u = _login_start_url(z)
        if u not in starts:
            starts.append(u)
    p, ctx = _launch(headless=False)
    try:
        seiten = []
        for i, start in enumerate(starts):
            seite = _page(ctx) if i == 0 else ctx.new_page()
            seiten.append(seite)
            _login_seite_laden(seite, start)
        if len(seiten) > 1:
            try:
                seiten[0].bring_to_front()   # der erste Tab liegt oben
            except Exception:
                pass
        try:
            # 30.08.: timeout=0 hiess "ewig warten". Blieb das Fenster offen
            # (minimiert, vergessen), hielt Chromium das Profil dauerhaft belegt
            # und JEDER Feedly-Abruf scheiterte mit "Profil belegt" — bis zum
            # App-Neustart. 30 Minuten sind reichlich fuer eine Anmeldung.
            # Waehrend das Fenster offen ist, alle 3 s die Sitzung sichern —
            # beim Schliessen ist der Browser weg, dann kommt man nicht mehr dran.
            # 21.10.2026: Fertig ist erst, wenn KEIN Tab mehr offen ist (auch nicht
            # einer, den Florian selbst aufgemacht hat).
            frist = time.time() + 30 * 60
            while time.time() < frist:
                try:
                    offen = [pg for pg in ctx.pages if not pg.is_closed()]
                except Exception:
                    break   # Browser ist weg
                if not offen:
                    break
                try:
                    offen[0].wait_for_event("close", timeout=3000)
                except Exception:
                    pass
                _sitzung_sichern(ctx, erzwingen=True)
        except Exception:
            pass
    finally:
        try:
            _sitzung_sichern(ctx)
        except Exception:
            pass
        try:
            ctx.close()
        except Exception:
            pass
        try:
            p.stop()
        except Exception:
            pass
    login_check_verwerfen()


def fehlende_logins(headless: bool = True) -> tuple:
    """Prueft FRISCH (nie aus dem Zwischenspeicher), welche Anmeldungen fehlen.

    Rueckgabe: (ergebnis, fehlende). `ergebnis` ist die volle Liste des Login-Tests,
    `fehlende` nur die Eintraege mit ok == False. Der Zwischenspeicher wird mit dem
    frischen Ergebnis aktualisiert. Oeffnet KEIN sichtbares Fenster."""
    ergebnis = check_newspaper_logins(headless=headless)
    _login_check_speichern(ergebnis)
    return ergebnis, [e for e in ergebnis if e.get("ok") is False]


# ── Login-Test: echter Abo-Artikel ─────────────────────────────────────────
# 21.10.2026: Der Test meldete SWP "angemeldet", obwohl die Abo-Artikel schon als
# 350-Woerter-Anriss kamen ("Sie haben bereits ein Abo? Hier einloggen"). Grund: Die
# Kontoseite zeigte noch "Abmelden", und der Test hat sich darauf verlassen. Jetzt
# entscheidet NUR ein echter Abo-Artikel: kommt er mit Anmelde-Hinweis oder Blindtext,
# ist der Login weg; kommt er vollstaendig (ab VOLLTEXT_AB_WOERTERN Woerter, ohne
# Hinweis), gilt er als bewiesen. Abo-Artikel erkennt der Test an der Kennzeichnung
# der Karte auf der Listenseite und am Seitenkopf (isAccessibleForFree: false).
ABO_ARTIKEL_BEWEISE = 2   # so viele vollstaendig geladene Abo-Artikel genuegen
ABO_ARTIKEL_MAX = 8       # so viele Artikel werden hoechstens geladen
_NICHT_FREI_RE = re.compile(r'isAccessibleForFree"?\s*:\s*"?false', re.I)


def _kontoseite_zeichen(page, name: str):
    """Nur ZUSATZ-Hinweis: True = Kontoseite zeigt "Abmelden", False = zeigt nur
    Anmelden/Einloggen, None = keine Kontoseite bekannt oder nicht lesbar."""
    konto = KONTO_PROBEN.get(name)
    if not konto:
        return None
    try:
        page.goto(konto[0], wait_until="domcontentloaded", timeout=40000)
        page.wait_for_timeout(2500)
        seite = (page.inner_text("body") or "").lower()
        if konto[1] in seite:
            return True
        if "anmelden" in seite or "einloggen" in seite:
            return False
    except Exception:
        pass
    return None


def _zeitung_pruefen(page, name: str, start_url: str) -> dict:
    """Login-Test EINER Zeitung. Rueckgabe: {"name", "ok", "detail", "url", "ziel"?}."""
    eintrag = {"name": name, "ok": None, "detail": "", "url": ""}
    konto_zeichen = _kontoseite_zeichen(page, name)
    try:
        page.goto(start_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(1500)
        for label in ("Alle ablehnen", "Ablehnen", "Nur notwendige", "Reject all"):
            try:
                btn = page.locator(f"text={label}")
                if btn.count() and btn.first.is_visible():
                    btn.first.click(timeout=2500)
                    page.wait_for_timeout(600)
                    break
            except Exception:
                pass
        try:
            karten = page.evaluate(_FIND_ARTICLE_CARDS_JS) or []
        except Exception:
            karten = []
        if not karten:
            karten = [{"url": h, "bezahl": False}
                      for h in (page.evaluate(_FIND_ARTICLE_LINKS_JS) or [])]
        if not karten:
            eintrag["detail"] = "kein Artikel-Link auf der Startseite gefunden"
            return eintrag
        # Abo-Artikel zuerst: Freie Meldungen (Polizei, Vereine) kommen auch ohne Login
        # vollstaendig und beweisen nichts. Beim GEA liefern Plus-Artikel ohne gueltige
        # Sitzung Blindtext (11.09.), bei der SWP einen Anriss mit Anmelde-Hinweis.
        reihe = ([k for k in karten if k.get("bezahl")]
                 + [k for k in karten if not k.get("bezahl")])[:ABO_ARTIKEL_MAX]
        belege, unklar = [], 0
        for karte in reihe:
            href = karte["url"]
            eintrag["url"] = href
            try:
                text = _fetch_article_text(page, href)
                seite_html = page.content()
            except Exception:
                continue
            unten = text.lower()
            woerter = len(text.split())
            aufforderung = next((m for m in LOGIN_AUFFORDERUNG if m in unten), None)
            if aufforderung or "lorem ipsum dolor sit amet" in unten:
                eintrag["ok"] = False
                if aufforderung:
                    eintrag["detail"] = (f"NICHT angemeldet — Abo-Artikel nur als Anriss "
                                         f"({woerter} Wörter), „{aufforderung}“ im Text")
                else:
                    eintrag["detail"] = ("NICHT angemeldet — Blindtext statt Artikel "
                                         "(freie Artikel kommen trotzdem durch)")
                if konto_zeichen:
                    eintrag["detail"] += (" — die Kontoseite zeigt noch „Abmelden“, aber die "
                                          "Abo-Freischaltung ist abgelaufen")
                    # Dort steht der "Hier einloggen"-Link, der sie erneuert. Die
                    # Kontoseite allein wirkt angemeldet und fuehrt in die Irre.
                    if aufforderung:
                        eintrag["ziel"] = href
                belege = []
                break
            ist_abo = bool(karte.get("bezahl")) or bool(_NICHT_FREI_RE.search(seite_html))
            if not ist_abo:
                continue   # freie Meldung — sagt nichts ueber das Abo
            if woerter >= VOLLTEXT_AB_WOERTERN and not _detect_paywall_teaser(text):
                belege.append(woerter)
                if len(belege) >= ABO_ARTIKEL_BEWEISE:
                    break
            else:
                unklar += 1
        if eintrag["ok"] is False:
            return eintrag
        if belege:
            eintrag["ok"] = True
            eintrag["detail"] = (f"angemeldet — {len(belege)} Abo-Artikel vollständig geladen "
                                 f"(bis {max(belege)} Wörter)")
        elif konto_zeichen is False:
            eintrag["ok"] = False
            eintrag["detail"] = ("NICHT angemeldet (Kontoseite zeigt Anmelde-Formular, "
                                 "kein Abo-Artikel zur Gegenprobe)")
        elif unklar:
            eintrag["detail"] = (f"nicht eindeutig — {unklar} Abo-Artikel kamen kurz "
                                 f"(unter {VOLLTEXT_AB_WOERTERN} Wörter), aber ohne Anmelde-Hinweis")
        else:
            eintrag["detail"] = "nicht prüfbar — auf der Startseite war kein Abo-Artikel zum Testen"
    except Exception as exc:
        eintrag["detail"] = f"nicht prüfbar ({exc.__class__.__name__})"
    return eintrag


def check_newspaper_logins(headless: bool = True) -> list:
    """Prueft alle Anmeldungen: Feedly (nur wenn FEEDLY_AKTIV) UND die Zeitungen.

    Rueckgabe je Eintrag: {"name", "ok" (True/False/None), "detail", "url"}.
    ok=None heisst: Test nicht moeglich (Seite nicht ladbar o.ae.).
    """
    results = []
    p, ctx = _launch(headless=headless)
    try:
        page = _page(ctx)

        # 1) Feedly — ohne das laeuft gar nichts (14.08. von Florian vermisst).
        # 06.10.2026: Mit Feedfunk entfaellt dieser Teil (FEEDLY_AKTIV = False).
        if FEEDLY_AKTIV:
            feedly = {"name": "Feedly", "ok": None, "detail": "", "url": FEEDLY_URL}
            try:
                _open_feedly(page)
                zustand, detail = _login_state(page)
                if zustand == "ok":
                    feedly["ok"] = True
                    feedly["detail"] = "angemeldet"
                elif zustand == "anonym":
                    feedly["ok"] = False
                    feedly["detail"] = "nicht angemeldet — Merkliste nicht abrufbar"
                else:
                    feedly["detail"] = detail[:80]
            except Exception as exc:
                feedly["detail"] = f"nicht prüfbar ({exc.__class__.__name__})"
            results.append(feedly)

        for name, start_url in NEWSPAPER_PROBES:
            results.append(_zeitung_pruefen(page, name, start_url))
    finally:
        try:
            _sitzung_sichern(ctx)
        except Exception:
            pass
        try:
            ctx.close()
        except Exception:
            pass
        try:
            p.stop()
        except Exception:
            pass
    return results


# ── Offene Aufraeum-Liste ──────────────────────────────────────────────────
# Welche Artikel wurden geholt, aber noch nicht aus der Merkliste entfernt?
# Bewusst als DATEI, nicht im Streamlit-Sitzungsspeicher: ein App-Neustart oder
# ein geschlossener Browser-Tab wuerde die Liste sonst verlieren, und die
# Artikel blieben fuer immer in der Merkliste stehen.
PENDING_PATH = os.path.expanduser("~/.briefing_feedly_pending.json")


def load_pending() -> dict:
    try:
        with open(PENDING_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return {"user_id": data.get("user_id") or "",
                "entry_ids": [e for e in (data.get("entry_ids") or []) if e]}
    except Exception:
        return {"user_id": "", "entry_ids": []}


def add_pending(entry_ids, user_id: str = "") -> int:
    """Merkt geholte Artikel fuer das spaetere Aufraeumen vor. Gibt die Gesamtzahl zurueck."""
    current = load_pending()
    seen = set(current["entry_ids"])
    for entry_id in entry_ids or []:
        if entry_id and entry_id not in seen:
            seen.add(entry_id)
            current["entry_ids"].append(entry_id)
    if user_id:
        current["user_id"] = user_id
    try:
        with open(PENDING_PATH, "w", encoding="utf-8") as fh:
            json.dump(current, fh, ensure_ascii=False)
    except Exception as exc:
        print(f"TabClip/Feedly: Aufräum-Liste nicht speicherbar: {exc}", file=sys.stderr)
    return len(current["entry_ids"])


def remove_pending(entry_ids) -> None:
    """Traegt NUR die uebergebenen IDs aus der Vormerkliste aus.

    24.08.: clear_pending() loeschte die ganze Datei — kamen waehrend eines
    laufenden Briefings neue Artikel an, verschwanden deren Vormerkungen mit,
    obwohl sie in keinem Briefing waren. Jetzt bleibt Nachzuegler-Vormerkung
    erhalten und wird erst mit dem NAECHSTEN erfolgreichen Briefing abgeraeumt."""
    weg = set(entry_ids or [])
    if not weg:
        return
    daten = load_pending()
    rest = [e for e in daten["entry_ids"] if e not in weg]
    try:
        if rest:
            with open(PENDING_PATH, "w", encoding="utf-8") as fh:
                json.dump({"user_id": daten["user_id"], "entry_ids": rest}, fh)
        elif os.path.exists(PENDING_PATH):
            os.remove(PENDING_PATH)
    except Exception:
        pass


def clear_pending() -> None:
    try:
        if os.path.exists(PENDING_PATH):
            os.remove(PENDING_PATH)
    except Exception:
        pass


def to_blocks(items) -> str:
    """Formatiert Artikel als 'mmm'-getrennte Bloecke — wie TabClip sie liefert."""
    blocks = []
    for item in items:
        head = item["title"]
        meta = " · ".join(x for x in (item.get("feed"), _domain(item["url"])) if x)
        blocks.append(f"{head}\n{item['url']}\n\n{meta}\n\n{item['text']}".strip())
    return BLOCK_SEPARATOR.join(blocks)


def split_free_and_paywall(items):
    """Teilt in (frei, hinter Paywall) — nur fuer die Anzeige in der App."""
    free = [i for i in items if not _is_paywall_domain(i["url"])]
    walled = [i for i in items if _is_paywall_domain(i["url"])]
    return free, walled


# ── CLI ────────────────────────────────────────────────────────────────────

def _cli_login() -> int:
    print("Sichtbares Fenster öffnet sich. Bitte anmelden bei:")
    if FEEDLY_AKTIV:
        print("  · feedly.com")
    print("  · gea.de")
    print("  · swp.de / tagblatt.de")
    print("Danach das Fenster einfach schließen.\n")
    p, ctx = _launch(headless=False)
    try:
        page = _page(ctx)
        page.goto(FEEDLY_URL if FEEDLY_AKTIV else LOGIN_ZIELE["gea"],
                  wait_until="domcontentloaded", timeout=60000)
        print("Warte, bis du das Fenster schließt …")
        try:
            # 30.08.: timeout=0 hiess "ewig warten". Blieb das Fenster offen
            # (minimiert, vergessen), hielt Chromium das Profil dauerhaft belegt
            # und JEDER Feedly-Abruf scheiterte mit "Profil belegt" — bis zum
            # App-Neustart. 30 Minuten sind reichlich fuer eine Anmeldung.
            # Waehrend das Fenster offen ist, alle 3 s die Sitzung sichern —
            # beim Schliessen ist der Browser weg, dann kommt man nicht mehr dran.
            frist = time.time() + 30 * 60
            while time.time() < frist:
                try:
                    page.wait_for_event("close", timeout=3000)
                    break
                except Exception:
                    pass
                _sitzung_sichern(ctx, erzwingen=True)
        except Exception:
            pass
    finally:
        try:
            _sitzung_sichern(ctx)
        except Exception:
            pass
        try:
            ctx.close()
        except Exception:
            pass
        try:
            p.stop()
        except Exception:
            pass
    return 0


def _cli_status() -> int:
    p, ctx = _launch(headless=True)
    try:
        page = _page(ctx)
        _open_feedly(page)
        zustand, detail = _login_state(page)
        if zustand == "ok":
            print("✅ Bei Feedly angemeldet.")
            return 0
        if zustand == "netz":
            print(f"⚠️  Feedly gerade nicht erreichbar — {detail}")
            print("   (Das heißt NICHT, dass die Anmeldung weg ist.)")
            return 2
        print("❌ Nicht angemeldet — 'python3 feedly_fetch.py --login' ausführen.")
        return 1
    finally:
        try:
            _sitzung_sichern(ctx)
        except Exception:
            pass
        try:
            ctx.close()
        except Exception:
            pass
        try:
            p.stop()
        except Exception:
            pass


def _cli_list() -> int:
    p, ctx = _launch(headless=True)
    try:
        page = _page(ctx)
        _open_feedly(page)
        if not _logged_in_now(page):
            print("❌ Nicht angemeldet — erst '--login'.")
            return 1
        listing = list_saved(page)
        items = listing["items"]
        print(f"{len(items)} Artikel in der Merkliste:\n")
        for i, item in enumerate(items, 1):
            tag = "🔒" if _is_paywall_domain(item["url"]) else "🌐"
            print(f"{i:2}. {tag} {item['title'][:70]}")
            print(f"       {item['feed']} · {_domain(item['url'])}")
        return 0
    finally:
        try:
            _sitzung_sichern(ctx)
        except Exception:
            pass
        try:
            ctx.close()
        except Exception:
            pass
        try:
            p.stop()
        except Exception:
            pass


def _cli_fetch() -> int:
    result = fetch_all(progress=lambda m: print(f"  {m}", file=sys.stderr))
    ok, problems = result["ok"], result["problems"]
    if problems:
        print(f"\n⚠️  {len(problems)} Artikel unvollständig (bleiben in der Merkliste):",
              file=sys.stderr)
        for item in problems:
            print(f"   · {item['title'][:60]} — {item['problem']}", file=sys.stderr)
    print(to_blocks(ok))
    return 0


def main(argv) -> int:
    aktionen = {"--login": _cli_login, "--status": _cli_status,
                "--list": _cli_list, "--fetch": _cli_fetch}
    for flag, aktion in aktionen.items():
        if flag in argv:
            try:
                return aktion()
            except RuntimeError as exc:
                # Verständliche Meldung statt Python-Rückverfolgung.
                print(f"⚠️  {exc}", file=sys.stderr)
                return 2
    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
