"""Co se dá vyčíst z hlavičky souboru: zvuk, titulky a rozlišení.

Zdroje často o zvuku nic neřeknou: HellSpy ho v rozhraní vůbec nemá a u souborů
z fulltextu bývá jen to, co si někdo napsal do názvu. Údaj ale leží přímo
v souboru a servery WebShare, Sosáče i HellSpy umí vydat jen jeho výřez
(`Range`), takže stačí stáhnout začátek a rozebrat hlavičku.

Umí tři kontejnery, jiné se tiše přeskočí:

* **Matroska** – stopy jsou hned na začátku, jeden dotaz stačí.
* **AVI** – totéž, jen se v RIFF hledá `strh`/`strf` (u obrazu i FourCC kodeku).
* **MP4** – popis stop (`moov`) bývá až na konci souboru, pak se dotahuje
  druhým dotazem na jeho konec. Z celého `moov` se přitom pozná i zvuk uložený
  daleko od obrazu (`far_audio`), se kterým se přehrávání po síti seká.

Kodek obrazu jde do výsledku `probe()` jako `vcodec` (HEVC, AVC, AV1…), Dolby Vision
jako `dv` (`{"profile", "compat"}`) a HDR jako `hdr` (`PQ` = HDR10/HDR10+, `HLG`).

Výstup je řetězec ve tvaru, který čte `streams.parse_stream`, tedy
`Zvuk: CZ 5.1 EN 2.0`. Jazyky se překládají na dvoupísmenné kódy; co se přeložit
nedá, se zahodí, ať se do popisku nedostane šum.
"""
import bisect
import struct
import urllib.parse
import urllib.request

from keepalive import available as _keepalive_available, fetch as _keepalive_fetch
from safe_redirect import OPENER as _SAFE_OPENER

HEAD = 128 * 1024      # začátek souboru: na Matrosku i AVI bohatě stačí
# `moov` u MP4 se dotahuje po oknech; skoro vždy stačí to první
MOOV_WINDOWS = (512 * 1024, 2 * 1024 * 1024, 6 * 1024 * 1024)
# zvuk dál od obrazu (ve stejném čase filmu) přehrávač nestihne číst jedním spojením
FAR_AUDIO = 32 * 1024 * 1024
TIMEOUT = 20
UA = "Mozilla/5.0 (compatible; Nokturno/1.0)"

# ISO 639-2/B i /T na dvoupísmenné kódy, které používá zbytek doplňku
LANGS = {
    "cze": "CZ", "ces": "CZ", "cz": "CZ", "cs": "CZ",
    "slo": "SK", "slk": "SK", "sk": "SK",
    "eng": "EN", "en": "EN",
    "ger": "DE", "deu": "DE", "de": "DE",
    "pol": "PL", "pl": "PL",
    "hun": "HU", "hu": "HU",
    "rus": "RU", "ru": "RU",
    "fre": "FR", "fra": "FR", "fr": "FR",
    "spa": "ES", "es": "ES",
    "ita": "IT", "it": "IT",
    "jpn": "JP", "ja": "JP",
    "kor": "KR", "ko": "KR",
    "chi": "CN", "zho": "CN", "zh": "CN", "cmn": "CN", "yue": "CN",
    "ukr": "UA", "uk": "UA",      # ne „UK“: to streams.LANG_ALIASES čte jako angličtinu
    "dut": "NL", "nld": "NL", "nl": "NL",
    "swe": "SE", "sv": "SE",
    "nor": "NO", "nob": "NO", "nno": "NO", "no": "NO", "nb": "NO", "nn": "NO",
    "dan": "DK", "da": "DK",
    "fin": "FI", "fi": "FI",
    "por": "PT", "pt": "PT",
    "tur": "TR", "tr": "TR",
    "rum": "RO", "ron": "RO", "ro": "RO",
    "bul": "BG", "bg": "BG",
    "gre": "GR", "ell": "GR", "el": "GR",
}
# kodek obrazu: MKV CodecID přesně, MP4/AVI FourCC malými písmeny
VIDEO_CODECS = {}
for _name, _ids in (
    ("HEVC", ("V_MPEGH/ISO/HEVC", "hvc1", "hev1", "dvh1", "dvhe", "hevc", "h265", "x265")),
    ("AVC", ("V_MPEG4/ISO/AVC", "avc1", "avc3", "dva1", "dvav", "h264", "x264", "davc")),
    ("AV1", ("V_AV1", "av01", "dav1")),
    ("VP9", ("V_VP9", "vp09")),
    ("VP8", ("V_VP8",)),
    ("MPEG-4", ("V_MPEG4/ISO/ASP", "V_MPEG4/ISO/SP", "V_MPEG4/ISO/AP", "mp4v", "xvid", "divx", "dx50",
                "div3", "fmp4", "3iv2")),
    ("MPEG-2", ("V_MPEG2", "mpg2")),
    ("MPEG-1", ("V_MPEG1",)),
):
    for _id in _ids:
        VIDEO_CODECS[_id.lower()] = _name


def video_codec_name(raw):
    """CodecID / FourCC obrazu na zkratku do popisku; neznámý kodek → prázdný řetězec (nevypisuje se nic)."""
    return VIDEO_CODECS.get(str(raw or "").strip().lower(), "")


# počet kanálů → zápis, na který je zvyklý zbytek doplňku
CHANNELS = {1: "1.0", 2: "2.0", 3: "2.1", 6: "5.1", 7: "6.1", 8: "7.1"}
# AC-3: skutečné rozložení kanálů je v `dac3`, ne v hlavičce stopy (tam bývá 2)
ACMOD = {0: 2, 1: 1, 2: 2, 3: 3, 4: 3, 5: 4, 6: 4, 7: 5}


def split_headers(url):
    """`adresa|Hlavička=hodnota&…` (tvar, kterým Kodi předává hlavičky) → (adresa, hlavičky).
    Vlastní úložiště tak nese heslo i do čtení hlavičky souboru."""
    base, sep, extra = str(url).partition("|")
    return (base, dict(urllib.parse.parse_qsl(extra))) if sep else (url, {})


def fetch(url, start=None, end=None, length=HEAD, opener=None):
    """Výřez souboru. Bez `start` se bere začátek, se záporným `start` konec."""
    data, _total = fetch_sized(url, start, end, length, opener)
    return data


def fetch_sized(url, start=None, end=None, length=HEAD, opener=None):
    """Jako `fetch`, ale vrátí i celkovou velikost souboru, když ji server
    poslal v `Content-Range` — u zdrojů bez vlastního údaje o velikosti
    (Sosáč) je jinak jediný způsob, jak se k ní vůbec dostat."""
    if start is None:
        rng, want = f"bytes=0-{length - 1}", length
    elif start < 0:
        rng, want = f"bytes=-{-start}", -start
    else:
        last = end if end is not None else start + length - 1
        rng, want = f"bytes={start}-{last}", last - start + 1
    url, extra = split_headers(url)
    hdrs = {"Range": rng, "User-Agent": UA, **extra}
    if opener is None and _keepalive_available():
        # znovu použité spojení na host (lib/keepalive.py), jinak by každý výřez
        # stál nové TCP + TLS
        status, data, rh = _keepalive_fetch(url, hdrs, TIMEOUT, want)
        content_range = rh.get("Content-Range", "")
    else:
        req = urllib.request.Request(url, headers=hdrs)
        # bez vlastního openeru přes ten, který při přesměrování na cizí host nepošle
        # Authorization/Cookie z odkazu za svislítkem (lib/safe_redirect.py)
        opened = opener.urlopen(req, timeout=TIMEOUT) if opener else _SAFE_OPENER.open(req, timeout=TIMEOUT)
        with opened as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            # číst jen výřez: server, který Range neumí, pošle celý soubor se stavem 200
            # a `read()` bez limitu by tahal desítky GB do paměti (ARM box s 2 GB)
            data = resp.read(want + 1)
            content_range = resp.headers.get("Content-Range", "")
    if status != 206 and len(data) > want:
        # bez výřezu nemá odpověď smysl — u „konce souboru" by to byl začátek
        return b"", 0
    tail = content_range.rsplit("/", 1)[-1] if "/" in content_range else ""
    return data[:want], (int(tail) if tail.isdigit() else 0)


# --- Matroska ---------------------------------------------------------------

def _ebml_num(buf, i, strip_marker=True):
    b = buf[i]
    size, mask = 1, 0x80
    while size <= 8 and not (b & mask):
        mask >>= 1
        size += 1
    if size > 8:
        raise ValueError("špatná délka EBML")
    val = (b & (mask - 1)) if strip_marker else b
    for k in range(1, size):
        val = (val << 8) | buf[i + k]
    return val, i + size, size


def _ebml_id(buf, i):
    b = buf[i]
    size, mask = 1, 0x80
    while size <= 4 and not (b & mask):
        mask >>= 1
        size += 1
    val = 0
    for k in range(size):
        val = (val << 8) | buf[i + k]
    return val, i + size


# Segment, Tracks, TrackEntry, Audio, Video, Colour, BlockAdditionMapping
MKV_MASTER = {0x18538067, 0x1654AE6B, 0xAE, 0xE1, 0xE0, 0x55B0, 0x41E4}
# BlockAddIDType konfigurace Dolby Vision: dvcC, dvvC, dvwC
MKV_DV_TYPES = {0x64766343, 0x64767643, 0x64767743}
TRANSFER_HDR = {16: "PQ", 18: "HLG"}   # TransferCharacteristics: PQ = HDR10/HDR10+, HLG


def _dv_record(data):
    """DOVIDecoderConfigurationRecord → `{"profile", "compat"}`; příliš krátký záznam → None."""
    if len(data) < 5:
        return None
    return {"profile": (struct.unpack(">H", data[2:4])[0] >> 9) & 0x7F, "compat": data[4] >> 4}


def _mkv_info_fill(buf, i, end, info):
    """TimecodeScale a Duration ze Segment>Info — délka souboru v sekundách
    je `Duration * TimecodeScale / 1e9` (výchozí TimecodeScale je 1 ms)."""
    while i < end - 2:
        try:
            eid, j = _ebml_id(buf, i)
            size, k, width = _ebml_num(buf, j)
        except (IndexError, ValueError):
            return
        if size == (1 << (7 * width)) - 1:
            size = end - k
        stop = min(k + size, end)
        data = buf[k:stop]
        if eid == 0x2AD7B1 and data:
            info["scale"] = int.from_bytes(data, "big") or info["scale"]
        elif eid == 0x4489:
            if len(data) == 4:
                info["duration"] = struct.unpack(">f", data)[0]
            elif len(data) == 8:
                info["duration"] = struct.unpack(">d", data)[0]
        i = stop


def _mkv_walk(buf, i, end, out, info=None):
    while i < end - 2:
        try:
            eid, j = _ebml_id(buf, i)
            size, k, width = _ebml_num(buf, j)
        except (IndexError, ValueError):
            return
        if size == (1 << (7 * width)) - 1:        # neznámá délka
            size = end - k
        stop = min(k + size, end)
        if eid in MKV_MASTER:
            if eid == 0xAE:
                out.append({})
            elif eid == 0x41E4 and out:
                out[-1].pop("_bamt", None)
                out[-1].pop("_bame", None)
            _mkv_walk(buf, k, stop, out, info)
        elif eid == 0x1549A966 and info is not None:   # Info — mimo strom stop, netýká se aktuální track
            _mkv_info_fill(buf, k, stop, info)
        elif out:
            data, cur = buf[k:stop], out[-1]
            if eid == 0x83 and data:
                cur["type"] = data[-1]                       # 2 = zvuk, 17 = titulky
            elif eid == 0x86:
                cur["codec"] = data.split(b"\0")[0].decode("ascii", "ignore")
            elif eid == 0x22B59C:
                cur["lang"] = data.split(b"\0")[0].decode("ascii", "ignore")
            elif eid == 0x22B59D:
                cur["bcp47"] = data.split(b"\0")[0].decode("ascii", "ignore")
            elif eid == 0x9F and data:
                cur["channels"] = int.from_bytes(data, "big")
            elif eid == 0xB0 and data:
                cur["width"] = int.from_bytes(data, "big")
            elif eid == 0xBA and data:
                cur["height"] = int.from_bytes(data, "big")
            elif eid == 0x53B8 and data:
                cur["stereo"] = int.from_bytes(data, "big")   # StereoMode: 0 = 2D, jinak 3D (SBS, OU…)
            elif eid == 0x55BA and data:
                cur["transfer"] = int.from_bytes(data, "big")
            elif eid in (0x41E7, 0x41ED) and data:
                # typ i data mapování mohou přijít v kterémkoli pořadí
                cur["_bamt" if eid == 0x41E7 else "_bame"] = int.from_bytes(data, "big") if eid == 0x41E7 else data
                if cur.get("_bamt") in MKV_DV_TYPES and cur.get("_bame"):
                    cur["dv"] = _dv_record(cur["_bame"]) or cur.get("dv")
        i = stop
    return


def _from_mkv(head):
    tracks, info = [], {"scale": 1_000_000, "duration": 0.0}
    _mkv_walk(head, 0, len(head), tracks, info)
    for t in tracks:
        # LanguageBCP47 („en-US") má podle specifikace přednost před Language a bez obou
        # platí výchozí „eng". MKVToolNix angličtinu do Language nezapisuje, takže anglická
        # stopa nesla jen „en" v BCP47 a ukazovala se bez jazyka (stremio.cz, 2026-09-20)
        t["lang"] = t.pop("bcp47", "").split("-")[0] or t.get("lang") or "eng"
    return tracks, (info["duration"] * info["scale"] / 1_000_000_000 if info["duration"] else 0)


# --- AVI --------------------------------------------------------------------

def _from_avi(head):
    """RIFF: v `hdrl` je pro každou stopu `strh` (druh) a `strf` (formát),
    délka celého souboru v hlavním `avih` (počet snímků krát jejich délka).

    U obrazu je `strf` hlavička BITMAPINFOHEADER, kde za velikostí struktury
    leží šířka a výška; u zvuku WAVEFORMATEX s počtem kanálů.
    """
    tracks, i, end, duration = [], 12, len(head), 0
    while i + 8 <= end:
        tag, size = head[i:i + 4], struct.unpack("<I", head[i + 4:i + 8])[0]
        body = i + 8
        if tag == b"LIST":
            i = body + 4                       # do seznamu se vstupuje
            continue
        if tag == b"avih" and size >= 20:
            micro_per_frame, total_frames = struct.unpack("<II", head[body:body + 4] + head[body + 16:body + 20])
            if micro_per_frame and total_frames:
                duration = micro_per_frame * total_frames / 1_000_000
        elif tag == b"strh" and size >= 8:
            tracks.append({"type": 2 if head[body:body + 4] == b"auds" else 1})
        elif tag == b"strf" and tracks and size >= 4:
            if tracks[-1].get("type") == 2:
                tracks[-1]["channels"] = struct.unpack("<H", head[body + 2:body + 4])[0]
            elif size >= 12:
                tracks[-1]["width"] = struct.unpack("<i", head[body + 4:body + 8])[0]
                tracks[-1]["height"] = abs(struct.unpack("<i", head[body + 8:body + 12])[0])
                if size >= 20:   # FourCC kodeku (biCompression)
                    fourcc = head[body + 16:body + 20].decode("ascii", "ignore").strip("\x00 ")
                    if fourcc:
                        tracks[-1]["codec"] = fourcc
        i = body + size + (size & 1)
    return tracks, duration


# --- MP4 --------------------------------------------------------------------

def _mp4_boxes(buf, i, end):
    while i + 8 <= end:
        size = struct.unpack(">I", buf[i:i + 4])[0]
        kind = buf[i + 4:i + 8]
        if size == 1 and i + 16 <= end:        # 64bitová délka
            size = struct.unpack(">Q", buf[i + 8:i + 16])[0]
            body = i + 16
        else:
            body = i + 8
        if size == 0:
            size = end - i
        if size < 8:
            return
        yield kind, body, min(i + size, end)
        i += size


def _mp4_lang(packed):
    """mdhd: tři pětibitová písmena posunutá o 0x60."""
    return "".join(chr(((packed >> shift) & 0x1F) + 0x60) for shift in (10, 5, 0))


def _mp4_sample_entry(buf, start, end, track):
    """Záznam stopy v `stsd`. U zvuku počet kanálů, u obrazu rozlišení.

    Zvuk: počet kanálů leží 24 bajtů za hlavičkou bloku, ale u AC-3 tam bývá 2
    i u 5.1 — pravda je až v `dac3`/`dec3`. Obraz: šířka a výška na témže místě.
    """
    for kind, body, stop in _mp4_boxes(buf, start, end):
        track["codec"] = kind.decode("ascii", "ignore")
        if track.get("type") == 1:
            if body + 28 <= stop:
                track["width"] = struct.unpack(">H", buf[body + 24:body + 26])[0]
                track["height"] = struct.unpack(">H", buf[body + 26:body + 28])[0]
            if kind in (b"dvh1", b"dvhe", b"dva1", b"dvav"):   # DV i bez dvcC, profil neznáme
                track["dv"] = {"profile": None, "compat": None}
            for sub, sbody, sstop in _mp4_boxes(buf, body + 78, stop):   # za 78 bajty polí sample entry
                if sub in (b"dvcC", b"dvvC", b"dvwC"):
                    track["dv"] = _dv_record(buf[sbody:sstop]) or track.get("dv")
                elif sub == b"colr" and sbody + 8 <= sstop and buf[sbody:sbody + 4] == b"nclx":
                    track["transfer"] = struct.unpack(">H", buf[sbody + 6:sbody + 8])[0]
            break
        if body + 20 <= stop:
            track["channels"] = struct.unpack(">H", buf[body + 16:body + 18])[0]
        for sub, sbody, sstop in _mp4_boxes(buf, body + 28, stop):
            if sub in (b"dac3", b"dec3") and sbody < sstop:
                bits = int.from_bytes(buf[sbody:sbody + 3], "big")
                acmod, lfe = (bits >> 11) & 0x07, (bits >> 10) & 0x01
                track["channels"] = ACMOD.get(acmod, 2) + lfe
        break


def _mp4_mvhd(buf, body, stop):
    """`mvhd`: fullbox header (verze+příznaky), pak časy a jako poslední
    dvojice timescale/duration — u verze 1 jsou pole 8bajtová."""
    if body >= stop:
        return 0
    version = buf[body]
    try:
        if version == 0 and body + 20 <= stop:
            timescale, duration = struct.unpack(">II", buf[body + 12:body + 20])
        elif version == 1 and body + 32 <= stop:
            timescale = struct.unpack(">I", buf[body + 20:body + 24])[0]
            duration = struct.unpack(">Q", buf[body + 24:body + 32])[0]
        else:
            return 0
    except struct.error:
        return 0
    return duration / timescale if timescale else 0


def _from_mp4(buf):
    tracks, duration = [], [0]   # v seznamu, aby do něj šlo psát z vnořené walk()

    def trak(start, end):
        cur = {}
        for kind, body, stop in _mp4_boxes(buf, start, end):
            if kind == b"mdia":
                for k2, b2, s2 in _mp4_boxes(buf, body, stop):
                    if k2 == b"mdhd" and b2 + 24 <= s2:
                        off = b2 + (20 if buf[b2] == 0 else 32)
                        if off + 2 <= s2:
                            cur["lang"] = _mp4_lang(struct.unpack(">H", buf[off:off + 2])[0])
                    elif k2 == b"hdlr" and b2 + 12 <= s2:
                        handler = buf[b2 + 8:b2 + 12]
                        cur["type"] = {b"soun": 2, b"vide": 1}.get(handler, 17
                                       if handler in (b"sbtl", b"text", b"subt") else 0)
                    elif k2 == b"minf":
                        for k3, b3, s3 in _mp4_boxes(buf, b2, s2):
                            if k3 != b"stbl":
                                continue
                            for k4, b4, s4 in _mp4_boxes(buf, b3, s3):
                                if k4 == b"stsd" and b4 + 8 <= s4:
                                    _mp4_sample_entry(buf, b4 + 8, s4, cur)
        if cur:
            tracks.append(cur)

    def walk(start, end):
        for kind, body, stop in _mp4_boxes(buf, start, end):
            if kind == b"moov":
                walk(body, stop)
            elif kind == b"mvhd":
                duration[0] = _mp4_mvhd(buf, body, stop) or duration[0]
            elif kind == b"trak":
                trak(body, stop)

    walk(0, len(buf))
    return tracks, duration[0]


def _mp4_chunks(buf, start, end):
    """Tabulky jedné stopy → (druh z `hdlr`, začátky chunků v sekundách, jejich pozice v souboru).
    Stopa jiného druhu než obraz a zvuk vrací prázdné seznamy. Vadné tabulky vyhodí výjimku."""
    tables = {}

    def walk(i, j):
        for kind, body, stop in _mp4_boxes(buf, i, j):
            if kind in (b"mdia", b"minf", b"stbl"):
                walk(body, stop)
            elif kind == b"hdlr":
                # v QuickTime je `hdlr` ve stopě dvakrát (mdia i minf), platí první
                tables.setdefault(kind, buf[body + 8:body + 12])
            else:
                tables[kind] = (body, stop)

    def table(kind, fmt):
        body, stop = tables[kind]
        count = struct.unpack(">I", buf[body + 4:body + 8])[0]
        width = struct.calcsize(">" + fmt)
        if body + 8 + count * width > stop:
            raise ValueError("tabulka MP4 je delší než blok")
        return [struct.unpack_from(">" + fmt, buf, body + 8 + k * width) for k in range(count)]

    walk(start, end)
    handler = tables.get(b"hdlr")
    if handler not in (b"vide", b"soun"):
        return handler, [], []
    body = tables[b"mdhd"][0]
    timescale = struct.unpack_from(">I", buf, body + (12 if buf[body] == 0 else 20))[0]
    offsets = [o for o, in (table(b"stco", "I") if b"stco" in tables else table(b"co64", "Q"))]
    per_chunk = table(b"stsc", "III")
    durations = iter(table(b"stts", "II"))
    times, ticks, run = [], 0, 0
    left, delta = next(durations)
    for chunk in range(1, len(offsets) + 1):
        if run + 1 < len(per_chunk) and per_chunk[run + 1][0] <= chunk:
            run += 1
        times.append(ticks / timescale)
        samples = per_chunk[run][1]
        while samples:
            step = min(samples, left)
            ticks += step * delta
            samples -= step
            left -= step
            if not left:
                left, delta = next(durations, (1 << 60, 0))
    return handler, times, offsets


def _mp4_far_audio(moov):
    """Leží zvuk v souboru daleko od obrazu, který se hraje ve stejnou chvíli?

    `moov` je celý blok. Porovnává se jen podle času (pořadí chunků obou stop si neodpovídá),
    u první obrazové a první zvukové stopy v pěti místech filmu. Cokoli chybějícího nebo
    nesmyslného = False."""
    try:
        tracks = {}
        for kind, body, stop in _mp4_boxes(moov, 0, len(moov)):
            if kind != b"moov":
                continue
            for sub, sbody, sstop in _mp4_boxes(moov, body, stop):
                if sub == b"trak":
                    handler, times, offsets = _mp4_chunks(moov, sbody, sstop)
                    tracks.setdefault(handler, (times, offsets))
        (video_t, video_o), (audio_t, audio_o) = tracks[b"vide"], tracks[b"soun"]
        worst = 0
        for part in (0.1, 0.3, 0.5, 0.7, 0.9):
            when = video_t[-1] * part
            worst = max(worst, abs(video_o[bisect.bisect_right(video_t, when) - 1]
                                   - audio_o[bisect.bisect_right(audio_t, when) - 1]))
        return worst > FAR_AUDIO
    except Exception:  # noqa: BLE001 – poškozená nebo neúplná tabulka
        return False


def _mp4_remote(url, head, opener=None):
    """Stopy z MP4, kde `moov` leží až za daty → (stopy, délka, zvuk daleko od obrazu).

    Výřez z konce souboru nestačí: `moov` má u dlouhého filmu klidně pár
    megabajtů, takže by v něm byl jen jeho ocas. Pozice se proto počítá z řetězu
    bloků — hlavička dá délku `mdat` a podle ní se skáče dál. Samotný `moov` se
    pak dotahuje po oknech a přestane se, jakmile se najde zvuk; popis stop leží
    na jeho začátku, obsáhlé tabulky vzorků až za ním. Na `far_audio` jsou potřeba
    i ty, takže se u `moov` do velikosti největšího okna dotáhne i zbytek.
    """
    pos, buf, base = 0, head, 0
    for _hop in range(16):
        if not (base <= pos and pos + 16 <= base + len(buf)):
            try:
                buf = fetch(url, start=pos, length=4096, opener=opener)
            except Exception:  # noqa: BLE001
                return [], 0, False
            base = pos
            if len(buf) < 16:
                return [], 0, False
        i = pos - base
        size = struct.unpack(">I", buf[i:i + 4])[0]
        kind, header = buf[i + 4:i + 8], 8
        if size == 1:
            size = struct.unpack(">Q", buf[i + 8:i + 16])[0]
            header = 16
        if size < header:
            return [], 0, False
        if kind == b"moov":
            for window in MOOV_WINDOWS:
                want = min(size, window)
                try:
                    body = fetch(url, start=pos, end=pos + want - 1, opener=opener)
                except Exception:  # noqa: BLE001
                    return [], 0, False
                tracks, duration = _from_mp4(body)
                # mvhd bývá na začátku moov, takže délku má i první, nejmenší okno —
                # ta se tedy nezahazuje, i když se pro zvuk musí sáhnout po dalším
                found = any(t.get("type") == 2 for t in tracks)
                if found or want >= size:
                    far = False
                    if found and size <= MOOV_WINDOWS[-1]:
                        try:
                            if want < size:
                                body += fetch(url, start=pos + want, end=pos + size - 1, opener=opener)
                            far = len(body) >= size and _mp4_far_audio(body)
                        except Exception:  # noqa: BLE001 – stopy už máme, jen se nepozná `far_audio`
                            pass
                    return tracks, duration, far
            return [], 0, False
        pos += size
    return [], 0, False


# --- dohromady --------------------------------------------------------------

CODECS = {
    "A_AC3": "AC-3", "AC-3": "AC-3", "ac-3": "AC-3",
    "A_EAC3": "EAC3", "ec-3": "EAC3",
    "A_DTS": "DTS", "A_DTS/EXPRESS": "DTS", "A_DTS/LOSSLESS": "DTS-HD",
    "A_TRUEHD": "TrueHD", "A_MLP": "TrueHD",
    "A_AAC": "AAC", "mp4a": "AAC", "A_OPUS": "Opus", "A_VORBIS": "Vorbis",
    "A_FLAC": "FLAC", "A_MP3": "MP3", "A_MPEG/L3": "MP3", "A_PCM/INT/LIT": "PCM",
}


def codec_name(raw):
    """Zkratka kodeku pro popisek. Neznámý se vrátí, jak přišel, jen bez prefixu."""
    raw = str(raw or "")
    if raw in CODECS:
        return CODECS[raw]
    name = raw.split("/")[0]
    # bez str.removeprefix — to je Python 3.9+, Kodi 20 na Androidu a Windows má 3.8 a tady
    # uvnitř try/except by AttributeError tiše vypnul čtení hlaviček úplně (audit 2026-09-14)
    return (name[2:] if name.startswith(("A_", "V_")) else name) or ""


def probe(url, opener=None):
    """Co se o souboru dá zjistit z jeho hlavičky.

    Vrací `{"audio": [...], "subs": [jazyky], "height": int}`; prázdné hodnoty
    tam, kde se nic zjistit nedá. Nikdy nevyhodí výjimku — když to nejde, vrátí
    prázdno a doplněk se chová jako dřív. Nešlo-li se na soubor vůbec dostat
    (síť, server bez Range, vypršelý odkaz) nebo neposlal nic, výsledek nese
    navíc `unreachable=True` — na rozdíl od nerozpoznaného kontejneru nebo
    poškozené hlavičky, kde se soubor stáhnout dá, jen mu nerozumíme.
    `far_audio=True` = MP4 se zvukem daleko od obrazu (zkoumá se jen s `moov` mimo začátek).
    """
    empty = {"audio": [], "subs": [], "width": 0, "height": 0, "duration": 0, "size": 0}
    try:
        head, total_size = fetch_sized(url, length=HEAD, opener=opener)
    except Exception:  # noqa: BLE001 – síť, server bez Range, vypršelý odkaz
        return dict(empty, unreachable=True)
    if not head:
        return dict(empty, unreachable=True)
    is_avi = far = False
    try:
        if head[:4] == b"\x1a\x45\xdf\xa3":
            tracks, duration = _from_mkv(head)
        elif head[:4] == b"RIFF":
            is_avi = True
            tracks, duration = _from_avi(head)
        elif head[4:8] == b"ftyp":
            tracks, duration = _from_mp4(head)
            if not any(t.get("type") == 2 for t in tracks):
                tracks, duration, far = _mp4_remote(url, head, opener)
        else:
            return empty
    except Exception:  # noqa: BLE001 – poškozená nebo neúplná hlavička
        return empty
    audio = [{"lang": LANGS.get((t.get("lang") or "").lower(), ""),
              "channels": CHANNELS.get(int(t.get("channels") or 0), ""),
              "codec": codec_name(t.get("codec"))}
             for t in tracks if t.get("type") == 2]
    subs, seen = [], set()
    for t in tracks:
        code = LANGS.get((t.get("lang") or "").lower(), "")
        if t.get("type") == 17 and code and code not in seen:
            seen.add(code)
            subs.append(code)
    video = [t for t in tracks if t.get("type") == 1]
    width = max((int(t.get("width") or 0) for t in video), default=0)
    height = max((int(t.get("height") or 0) for t in video), default=0)
    out = {"audio": audio, "subs": subs, "width": width, "height": height,
           "duration": duration, "size": total_size}
    vcodec = next((c for c in (video_codec_name(t.get("codec")) for t in video) if c), "")
    if vcodec:
        out["vcodec"] = vcodec
    dv = next((t["dv"] for t in video if t.get("dv")), None)
    if dv:
        out["dv"] = dv
    hdr = next((TRANSFER_HDR[t["transfer"]] for t in video if t.get("transfer") in TRANSFER_HDR), "")
    if hdr:
        out["hdr"] = hdr
    if any(t.get("stereo") for t in video):
        out["stereo3d"] = True
    if is_avi:
        out["avi"] = True
    if far:
        out["far_audio"] = True
    return out


def quality_from_size(width, height=0):
    """Rozlišení z hlavičky na označení kvality, jaké používá zbytek doplňku.

    Rozhoduje šířka, ne výška: širokoúhlý film bývá 1920×800 a podle výšky by
    vyšel jako HD, i když je to plnohodnotné Full HD.
    """
    for limit, name in ((3000, "4K"), (2400, "2K"), (1700, "Full HD"), (1200, "HD")):
        if width >= limit:
            return name
    if width:
        return "SD"
    for limit, name in ((1700, "4K"), (1300, "2K"), (900, "Full HD"), (600, "HD")):
        if height >= limit:
            return name
    return "SD" if height else ""


def describe(info):
    """`Zvuk: CZ 5.1 EN 7.1 | Tit.: CZ` — tvar, ze kterého čte `streams.parse_stream`.

    Stopa bez rozpoznaného jazyka se neztrácí: připíše se jen jejím počtem
    kanálů. Originální zvuk bývá netagovaný a často je to zrovna ta nejlepší
    stopa v souboru, takže by bylo škoda ji zamlčet.
    """
    parts, seen, loose = [], set(), []
    for t in info.get("audio") or []:
        code, chans = t.get("lang"), t.get("channels")
        if code:
            if code in seen:
                continue
            seen.add(code)
            parts.append(f"{code} {chans}" if chans else code)
        elif chans and chans not in loose:
            loose.append(chans)
    parts += [c for c in loose if not any(c in p for p in parts)]
    out = []
    if parts:
        out.append("Zvuk: " + " ".join(parts))
    if info.get("subs"):
        out.append("Tit.: " + " ".join(info["subs"]))
    return " | ".join(out)
