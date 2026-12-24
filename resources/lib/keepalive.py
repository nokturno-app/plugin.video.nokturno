"""Znovu použitá spojení pro čtení hlaviček souborů.

`mediainfo.probe()` čte u jednoho titulu desítky malých výřezů (`Range`) ze stejných
serverů. `urllib` na každý dotaz naváže nové spojení (TCP + TLS), takže zdroj vidí
desítky handshaků místo jednoho. Tady drží fond nečinných spojení na trojici
(schéma, host, port) a dotazy je berou jedno po druhém. Hlavičku `Host` skládá
`http.client` sám (bez přihlašovacích údajů z adresy, s hranatými závorkami u IPv6).

Přesměrování se sleduje ručně a přihlašovací hlavičky (`Authorization`, `Cookie`)
se při přesměrování na jiný host zahazují, stejně jako v `safe_redirect.py`.

Druhé použití: `urlopen()` je náhrada `urllib.request.urlopen` pro nezávislá volání API
(hledání ve zdrojích, TMDB, Cinemeta, Wikidata) — těch je u jednoho titulu desítky na pár
hostů a každé znovu platilo TCP + TLS handshake. Je **vypnutá**, dokud ji vstupní bod
produktu nezapne (`enable()`): testy, které podstrkují `urllib.request.urlopen`, tak dál
fungují a nic nejde omylem po síti. Vypnutá, s proxy, s jiným schématem než http(s)
a po přesměrování volá obyčejné `urllib.request.urlopen`.
"""
import gc
import http.client
import io
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_IDLE = 4          # nečinných spojení na host
IDLE_TTL = 20         # starší spojení server nejspíš už zavřel
MAX_REDIRECTS = 5
CITLIVE = ("authorization", "cookie", "proxy-authorization")

MAX_BODY = 32 * 1024 * 1024   # větší odpověď API se bere jako chyba, ne jako data do paměti

_LOCK = threading.Lock()
_IDLE = {}            # (schéma, host, port) → [(spojení, čas vrácení)]
_BUSY = set()         # spojení, na kterých právě běží dotaz (pro `abort_all`)
_ABORTS = 0           # počet `abort_all`; přerušený dotaz se nezkouší znovu na novém spojení
_ENABLED = False


def enable(on=True):
    """Zapnout (nebo vypnout) obecné `urlopen()` přes fond spojení."""
    global _ENABLED
    _ENABLED = bool(on)


def available():
    """Pool se nepoužije, když je nastavená proxy (`http.client` ji nezná)."""
    return not urllib.request.getproxies()


def _take(key):
    now = time.time()
    with _LOCK:
        lst = _IDLE.get(key) or []
        while lst:
            conn, ts = lst.pop()
            if now - ts <= IDLE_TTL:
                return conn
            conn.close()
    return None


def abort_all():
    """Přeruší všechny rozběhnuté dotazy a zavře nečinná spojení. Vrací počet přerušených.

    Volá ho plugin po svém konci: vlákno čekající na odpověď (čtení TLS, `ssl.py`) by jinak
    doběhlo až na vlastní timeout, Kodi po 5 s zabije interpret s běžícím vláknem a to je
    SIGSEGV v `PyEval_ReleaseThread` (obývák 2026-11-17). `shutdown` probudí `recv` i v cizím
    vlákně, dotaz skončí `OSError` → `URLError` a vlákno doběhne hned."""
    global _ABORTS
    with _LOCK:
        _ABORTS += 1
        busy = list(_BUSY)
        idle = [conn for lst in _IDLE.values() for conn, _ts in lst]
        _IDLE.clear()
    for conn in idle:
        conn.close()
    for conn in busy:
        sock = conn.sock
        if sock is None:
            continue
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass              # už zavřené nebo nespojené
    return len(busy)


def abort_sockets():
    """Přeruší všechna spojení tohoto interpretu, i ta mimo fond. Vrací jejich počet.

    `abort_all()` zná jen vlastní spojení. Luna, CZtor, FastShare, Sledujteto a úložiště jdou
    přes obyčejné `urllib` a vlákno, které čeká na nedostupnou adresu, by drželo konec Kodi až
    do timeoutu (20 s). `shutdown` probudí i vlákno, které spojení teprve navazuje.
    Jen pro konec pluginu: třída `socket.socket` je v každém interpretu Kodi jiná, takže se
    cizích doplňků nedotkne, ale všechna spojení toho našeho po volání nejdou použít."""
    count = 0
    for obj in gc.get_objects():
        if not issubclass(type(obj), socket.socket):
            continue
        try:
            socket.socket.shutdown(obj, socket.SHUT_RDWR)
            count += 1
        except OSError:
            pass              # už zavřené nebo nespojené
    return count


def drain(grace, limit):
    """Hostitel se vypíná: ostatním vláknům interpretu nechá `grace` s na doběhnutí, pak jim
    přeruší spojení a počká nejvýš do `limit` s. Vrací vlákna, která běží i potom.

    Kodi čeká na každé vlákno doplňku. Android přitom 10 s po zavření okna celý proces zmrazí
    a nedokončené vypnutí zůstane viset, dokud se Kodi znovu neotevře (Office 2026-12-24)."""
    me = threading.current_thread()

    def alive():
        return [t for t in threading.enumerate()
                if t is not me and t is not threading.main_thread() and t.is_alive()]

    def wait(until):
        for t in alive():
            t.join(max(0.0, until - time.monotonic()))

    start = time.monotonic()
    wait(start + grace)
    while alive() and time.monotonic() < start + limit:
        abort_all()           # i zákaz opakovat dotaz na novém spojení
        abort_sockets()       # opakovaně: klient si po chybě může otevřít nové spojení
        wait(min(start + limit, time.monotonic() + 0.25))
    return alive()


def _give(key, conn):
    with _LOCK:
        lst = _IDLE.setdefault(key, [])
        if len(lst) < MAX_IDLE:
            lst.append((conn, time.time()))
            return
    conn.close()


_CTX = None


def _ssl_context():
    """Jeden SSL kontext na proces. `HTTPSConnection` bez něj si staví nový při každém spojení
    (načtení systémových certifikátů, desítky ms) — `urllib` si ho drží v handleru, tady musíme sami."""
    global _CTX
    if _CTX is None:
        ctx = ssl.create_default_context()
        try:
            ctx.set_alpn_protocols(["http/1.1"])
        except (NotImplementedError, AttributeError):
            pass
        _CTX = ctx
    return _CTX


def _new(scheme, host, port, timeout):
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=_ssl_context())
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _once(url, headers, timeout, want, method="GET", body=None, retry=True):
    """Jeden dotaz → (status, data, hlavičky, Location nebo None). `retry`: zavřené nečinné
    spojení zkusit znovu na novém (u POST jen když je volání bezpečné zopakovat)."""
    parts = urllib.parse.urlsplit(url)
    key = (parts.scheme, parts.hostname, parts.port)
    path = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
    aborts = _ABORTS
    for attempt in (0, 1):
        conn = _take(key) if attempt == 0 else None
        reused = conn is not None
        if conn is None:
            conn = _new(*key, timeout)
        with _LOCK:
            _BUSY.add(conn)
        try:
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)   # nečinné spojení si pamatuje timeout předchozího dotazu
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read(want + 1)
            # spojení jde znovu použít jen když je odpověď přečtená celá
            keep = resp.isclosed() and not resp.will_close
            result = (resp.status, data, resp.headers, resp.headers.get("Location"))
        except socket.timeout:
            conn.close()
            raise
        except (http.client.RemoteDisconnected, http.client.BadStatusLine,
                ConnectionError, TimeoutError, OSError):
            conn.close()
            if reused and retry and aborts == _ABORTS:
                continue          # spojení zatím zavřel server → zkusit na novém
            raise
        except Exception:
            conn.close()
            raise
        finally:
            with _LOCK:
                _BUSY.discard(conn)
        if keep:
            _give(key, conn)
        else:
            conn.close()
        return result


def fetch(url, headers, timeout, want):
    """GET s hlavičkami → (status, data, hlavičky); max `want` bajtů těla.
    Chyba spojení nebo HTTP stav ≥ 400 vyhodí stejnou výjimku jako `urllib`."""
    base_host = urllib.parse.urlsplit(url).hostname
    for _ in range(MAX_REDIRECTS + 1):
        status, data, hdrs, loc = _once(url, headers, timeout, want)
        if status in (301, 302, 303, 307, 308) and loc:
            nxt = urllib.parse.urljoin(url, loc)
            if urllib.parse.urlsplit(nxt).hostname != urllib.parse.urlsplit(url).hostname:
                headers = {k: v for k, v in headers.items() if k.lower() not in CITLIVE}
            url = nxt
            continue
        if status >= 400:
            raise urllib.error.HTTPError(url, status, "", hdrs, None)
        return status, data, hdrs
    raise urllib.error.URLError("příliš mnoho přesměrování")


class Response:
    """Přečtená odpověď se stejným rozhraním, jaké od `urlopen` čeká zbytek jádra."""

    def __init__(self, url, status, headers, data):
        self.url = url
        self.status = self.code = status
        self.headers = headers
        self._body = io.BytesIO(data)

    def read(self, n=-1):
        return self._body.read(n)

    def getcode(self):
        return self.status

    def geturl(self):
        return self.url

    def info(self):
        return self.headers

    def close(self):
        self._body.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def urlopen(req, timeout=None, idempotent=True):
    """Jako `urllib.request.urlopen(req, timeout)`, ale přes fond spojení.

    Chyby jsou ty, které vyhazuje urllib: `HTTPError` (s tělem) pro stav ≥ 400, `URLError` pro
    chybu spojení. Přesměrování a vše, co fond nezvládá, jde přes obyčejné `urlopen`.
    `idempotent=False`: POST se po zavřeném nečinném spojení nezkouší znovu."""
    if not isinstance(req, urllib.request.Request):
        req = urllib.request.Request(req)
    if not (_ENABLED and req.type in ("http", "https") and available()):
        return _plain(req, timeout)
    headers = {k: v for k, v in req.header_items()}
    body = req.data
    if body is not None and not any(k.lower() == "content-type" for k in headers):
        headers["Content-type"] = "application/x-www-form-urlencoded"
    url = req.full_url
    try:
        status, data, hdrs, _loc = _once(url, headers, timeout, MAX_BODY, req.get_method(), body, idempotent)
    except (OSError, http.client.HTTPException) as err:   # HTTPException není podtřída OSError
        raise urllib.error.URLError(err) from err
    if status in (301, 302, 303, 307, 308):
        return _plain(req, timeout)
    if len(data) > MAX_BODY:
        raise urllib.error.URLError("odpověď je příliš velká")
    if status >= 400:
        raise urllib.error.HTTPError(url, status, http.client.responses.get(status, ""), hdrs, io.BytesIO(data))
    return Response(url, status, hdrs, data)


def _plain(req, timeout):
    return urllib.request.urlopen(req) if timeout is None else urllib.request.urlopen(req, timeout=timeout)
