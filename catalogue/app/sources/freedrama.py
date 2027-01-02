"""FreeDrama, the aggregator that hosts several providers' catalogues.

Not an adapter on its own and deliberately absent from `registry.ADAPTERS`,
for the same reason `app/sources/reelfren.py` is not: FreeDrama is a
storefront, not a studio. Each provider it carries is one thin module that
binds a `FreeDramaProvider` to the module-level names the Source contract
expects -- see `app/sources/blinkdrama.py` and `app/sources/melolo.py`.

Site facts, measured 2027-01-01 with a plain HTTP client:

  * **No challenge.** Every page answers a plain client with HTTP 200 and real
    markup; there is no Cloudflare interstitial, so `USES_FLARESOLVERR` is
    False. `classify` still recognises one, so if that ever changes a blocked
    run reads as challenged instead of as an empty catalogue.
  * **`robots.txt` is `Allow: /` plus `Disallow: /api/, /media/, /u/, /c/`.**
    The site's own JSON API would be convenient and is out of bounds. Only
    the provider listing pages and the title watch pages are requested.
    AI-crawler user-agents get a `Crawl-delay: 5`; ours is not among them, and
    `RATE` is deliberately slower than the site needs anyway.
  * **Discovery is the provider listing**, `/en/categories/app/<provider>
    ?page=N`, 50 titles a page, with `total` in the payload. Its order is
    "popular", reseeded daily (`seed:"2027-01-02"`); `?sort=new` is ignored
    server-side (the "New" tab is served by `/api/`). So there is no
    newest-first view to stop early on: every run, FULL or INCREMENTAL, walks
    every page and dedupes. An INCREMENTAL run saves detail fetches, not
    listing requests. Should the seed roll over mid-walk, some titles can
    shift pages; the shortfall against `total` is logged and recorded in
    `state["listing_shortfall"]`, and the next run picks them up.
  * **The payload is SolidStart/seroval, not JSON.** Each page embeds
    `self.$R` assignments in a `<script>`: JS object literals with unquoted
    keys, `!0`/`!1` booleans, and `$R[n]` back-references for every repeated
    object. `parse_seroval` reads that literal grammar without evaluating
    anything; `hydrated` then follows SolidStart's own wiring
    (`_$HY.r["<query key>"]` -> deferred -> resolver call) to pick the one
    query result a parser wants, by name, never by shape or position.
  * **Identity is the full UUID.** Titles live at `/en/show/<slug>-<id8>`,
    where `<id8>` is the UUID's first eight hex digits. The slug is
    decoration: `/en/show/show-<id8>/1` 301s to the canonical URL. The bare
    UUID, and the bare id8, 404. So `external_id` is the payload's full
    `series.id`, the record's `url` is the canonical watch URL the payload
    names, and the watch template renders `show-{external_id:.8}` -- the
    shortest form the site itself redirects to the current slug.
  * **The watch page (`.../<slug>-<id8>/1`) carries everything.** Its
    `episodeSeries[...]` query resolves to `{series, provider, episodes,
    similar, shareUrl, ...}`. `provider.slug` names the namespace, and is
    checked: a page for another provider's title is rejected, not ingested
    under the wrong studio. `similar` is other titles and is never read.
  * **Episodes**: `ordinal`, `title` (usually ""), `durationS`, `lock` and a
    `still` on cdn.freedrama.ai. `lock` is `"free"` for exactly the first
    `freeEpisodes` rows and `"none"` after, so `is_free` is `lock == "free"`
    and `first_paid_episode` is the first ordinal that is not free.
  * **Language comes from the URL**, `/en/`, never from `series.languages`
    (subtitle tracks) or `originalLang` (the production's language).
  * No video or player URL is ever kept: not `posters.clip` (an mp4), not
    `openUrl` (a Telegram deep link), not `trailer`.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from html.parser import HTMLParser
from datetime import UTC, datetime
from typing import ClassVar
from urllib.parse import urlsplit

from app.fetch.types import RawDoc, Verdict
from app.sources.base import Ctx, EpisodeRecord, Mode, PersonCredit, Ref, SourceRecord

log = logging.getLogger(__name__)

BASE_URL = "https://freedrama.ai"
HOSTS = frozenset({"freedrama.ai", "www.freedrama.ai"})

#: Plain HTTP 200 everywhere; nothing to clear.
USES_FLARESOLVERR = False

#: Robots-disallowed, all four. `/api/` is the site's JSON API, `/media/` its
#: video, `/u/` and `/c/` user and collection pages.
FORBIDDEN_PATHS = ("/api/", "/media/", "/u/", "/c/")

#: Titles per listing page. A page whose upstream `results` holds fewer is the
#: last one -- counted before malformed or repeated rows are dropped.
PAGE_SIZE = 50
#: A ceiling on the walk, far above any provider measured (BlinkDrama: 186
#: pages), so a listing that never runs short cannot loop forever.
MAX_PAGES = 2000

#: `<slug>-<id8>`: the id8 is the last hyphen-separated part, lowercase hex.
#: The language segment is absent from the payload's own `path`.
_SHOW_PATH = re.compile(r"^(?:/([a-z]{2,3}(?:-[A-Za-z0-9]+)?))?/show/([^/]+)-([0-9a-f]{8})(?:/(\d+))?/?$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_LISTING_KEY = "categories-page["
#: The watch page names its query `episodeSeries`, the bare show page
#: `series`; both resolve to the same `{series, provider, ...}` shape.
_DETAIL_KEYS = ("episodeSeries[", "series[")


class NoStructuredData(RuntimeError):
    pass


class ProviderMismatch(NoStructuredData):
    """The page belongs to another provider's namespace. Quarantined, because
    ingesting it would file one studio's title under another."""

    def __init__(self, message: str, provider: str | None = None) -> None:
        super().__init__(message)
        #: The `provider.slug` the page actually names, when it names one.
        self.provider = provider


#: Every FreeDrama provider with an adapter of its own (see `registry.py`). Their
#: watch pages share one `/<lang>/show/` URL shape and one archive, so a reparse
#: of one of them meets the others' pages; see `FreeDramaProvider.owns_detail`.
SIBLING_PROVIDERS = frozenset({"blinkdrama", "melolo"})


class IdentityMismatch(NoStructuredData):
    """The page's full series UUID is not the one asked for. Two titles can share the
    eight-hex-digit prefix the site routes on; quarantined, never ingested as the other."""


class DetailUnavailable(RuntimeError):
    """A detail fetch did not return an OK response; quarantined, not parsed."""


class ListingUnavailable(RuntimeError):
    """A listing page could not be read: discovery is blind, not finished."""


class SerovalError(ValueError):
    """The text at this position is not a literal `parse_seroval` reads."""


# --- seroval -----------------------------------------------------------------
#
# seroval (what SolidStart serialises server state with) writes JavaScript,
# not JSON. The part carrying data is a literal grammar:
#
#     $R[5]={id:"…",free:!0,tags:$R[6]=[],category:$R[3]}
#
# i.e. objects with bare or quoted keys, arrays, double-quoted strings with JS
# escapes, numbers, `!0`/`!1`, `null`, `void 0`, and `$R[n]` either assigned
# inline (`$R[n]=<value>`) or referenced (`$R[n]`). Around that sit the parts
# that are code -- arrow functions, promise plumbing, resolver calls -- which
# are skipped rather than understood. Nothing is ever evaluated.


@dataclass(frozen=True)
class _Ref:
    index: int


_IDENT = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_NUMBER = re.compile(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_R_SLOT = re.compile(r"\$R\[(\d+)\]")
_WS = re.compile(r"\s*")
_SIMPLE_ESCAPES = {
    "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v",
    "0": "\0", '"': '"', "'": "'", "\\": "\\", "/": "/", "\n": "",
}


class _Reader:
    def __init__(self, text: str, table: dict[int, object]) -> None:
        self.text = text
        self.table = table

    def ws(self, pos: int) -> int:
        return _WS.match(self.text, pos).end()

    def value(self, pos: int) -> tuple[object, int]:
        text = self.text
        pos = self.ws(pos)
        if pos >= len(text):
            raise SerovalError("end of input")
        ch = text[pos]
        if ch == "{":
            return self.obj(pos)
        if ch == "[":
            return self.arr(pos)
        if ch in "\"'":
            return self.string(pos)
        if ch == "$":
            slot = _R_SLOT.match(text, pos)
            if not slot:
                raise SerovalError(f"unexpected {text[pos:pos + 12]!r}")
            index, end = int(slot.group(1)), slot.end()
            after = self.ws(end)
            if text.startswith("=", after) and not text.startswith("==", after):
                value, end = self.value(after + 1)
                self.table[index] = value
                return value, end
            if text.startswith("(", after) or text.startswith(".", after):
                raise SerovalError(f"$R[{index}] is code here, not data")
            return _Ref(index), end
        if text.startswith("!0", pos):
            return True, pos + 2
        if text.startswith("!1", pos):
            return False, pos + 2
        for word, literal in (("null", None), ("void 0", None), ("undefined", None),
                              ("true", True), ("false", False)):
            if text.startswith(word, pos) and not _ident_char(text, pos + len(word)):
                return literal, pos + len(word)
        if text.startswith("new Date(", pos):
            inner, end = self.string(self.ws(pos + len("new Date(")))
            end = self.ws(end)
            if not text.startswith(")", end):
                raise SerovalError("unterminated new Date(")
            return inner, end + 1
        number = _NUMBER.match(text, pos)
        if number and number.group():
            raw = number.group()
            value = float(raw) if any(c in raw for c in ".eE") else int(raw)
            return value, number.end()
        raise SerovalError(f"unexpected {text[pos:pos + 12]!r}")

    def obj(self, pos: int) -> tuple[dict, int]:
        text = self.text
        out: dict = {}
        pos = self.ws(pos + 1)
        if text.startswith("}", pos):
            return out, pos + 1
        while True:
            pos = self.ws(pos)
            if pos < len(text) and text[pos] in "\"'":
                key, pos = self.string(pos)
            else:
                ident = _IDENT.match(text, pos) or _NUMBER.match(text, pos)
                if not ident or not ident.group():
                    raise SerovalError(f"bad key at {text[pos:pos + 12]!r}")
                key, pos = ident.group(), ident.end()
            pos = self.ws(pos)
            if not text.startswith(":", pos):
                raise SerovalError(f"expected ':' after {key!r}")
            out[key], pos = self.value(pos + 1)
            pos = self.ws(pos)
            if text.startswith(",", pos):
                pos += 1
                continue
            if text.startswith("}", pos):
                return out, pos + 1
            raise SerovalError(f"expected ',' or '}}' in object at {text[pos:pos + 12]!r}")

    def arr(self, pos: int) -> tuple[list, int]:
        text = self.text
        out: list = []
        pos = self.ws(pos + 1)
        if text.startswith("]", pos):
            return out, pos + 1
        while True:
            pos = self.ws(pos)
            if text.startswith(",", pos):  # a hole: `[,1]`
                out.append(None)
                pos += 1
                continue
            if text.startswith("]", pos):  # trailing hole
                return out, pos + 1
            item, pos = self.value(pos)
            out.append(item)
            pos = self.ws(pos)
            if text.startswith(",", pos):
                pos += 1
                if text.startswith("]", self.ws(pos)):
                    return out, self.ws(pos) + 1
                continue
            if text.startswith("]", pos):
                return out, pos + 1
            raise SerovalError(f"expected ',' or ']' in array at {text[pos:pos + 12]!r}")

    def string(self, pos: int) -> tuple[str, int]:
        text = self.text
        quote = text[pos]
        out: list[str] = []
        i = pos + 1
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == quote:
                return "".join(out), i + 1
            if ch != "\\":
                out.append(ch)
                i += 1
                continue
            i += 1
            if i >= n:
                break
            esc = text[i]
            if esc == "x":
                out.append(chr(int(_hex(text, i + 1, 2), 16)))
                i += 3
            elif esc == "u":
                if text.startswith("{", i + 1):
                    close = text.find("}", i + 2)
                    if close < 0:
                        raise SerovalError("unterminated \\u{")
                    out.append(chr(int(_hex(text, i + 2, close - i - 2), 16)))
                    i = close + 1
                else:
                    code = int(_hex(text, i + 1, 4), 16)
                    i += 5
                    # A surrogate pair, as JS writes astral characters.
                    if 0xD800 <= code < 0xDC00 and text.startswith("\\u", i):
                        low = int(_hex(text, i + 2, 4), 16)
                        if 0xDC00 <= low < 0xE000:
                            code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                            i += 6
                    out.append(chr(code))
            else:
                out.append(_SIMPLE_ESCAPES.get(esc, esc))
                i += 1
        raise SerovalError("unterminated string")


def _hex(text: str, start: int, length: int) -> str:
    digits = text[start:start + length]
    if len(digits) != length or not length or any(c not in "0123456789abcdefABCDEF" for c in digits):
        raise SerovalError(f"bad escape {digits!r}")
    return digits


def _ident_char(text: str, pos: int) -> bool:
    return pos < len(text) and (text[pos].isalnum() or text[pos] in "_$")


def _skip_string(text: str, pos: int) -> int:
    """Past a JS string or template literal starting at `pos`, without decoding."""
    quote = text[pos]
    i = pos + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return i + 1
        i += 1
    return len(text)


def _resolve(table: dict[int, object]) -> None:
    """Replace every `_Ref` with the object it names, in place.

    In place, so a shared object stays ONE object (as it is in JS) and a cycle
    cannot recurse. A reference to a slot that was never assigned -- or was
    assigned by code this reader skips -- becomes None.
    """

    def target(ref: _Ref) -> object:
        seen: set[int] = set()
        value: object = ref
        while isinstance(value, _Ref):
            if value.index in seen:
                return None
            seen.add(value.index)
            value = table.get(value.index)
        return value

    for index, value in list(table.items()):
        if isinstance(value, _Ref):
            table[index] = target(value)

    stack = [v for v in table.values() if isinstance(v, (dict, list))]
    visited: set[int] = set()
    while stack:
        node = stack.pop()
        if id(node) in visited:
            continue
        visited.add(id(node))
        items = node.items() if isinstance(node, dict) else enumerate(node)
        for key, value in list(items):
            if isinstance(value, _Ref):
                value = target(value)
                node[key] = value
            if isinstance(value, (dict, list)) and id(value) not in visited:
                stack.append(value)


def parse_seroval(script: str) -> dict[int, object]:
    """The `$R` table a seroval script builds, with references resolved.

    Scans the script for `$R[n]=` assignments whose right-hand side is a
    literal, reading each (and every assignment nested inside it) with a
    small recursive-descent reader. An assignment whose right-hand side is
    code -- `$R[2]=() => {...}`, `$R[3]=($R[4]=$R[2]()).p` -- is skipped, and
    scanning resumes just past its `=`, so literals nested in code are still
    found. String literals are skipped as units, so a `$R[` inside a string
    (a synopsis, a hydration key) is never mistaken for an assignment.
    """
    table: dict[int, object] = {}
    reader = _Reader(script, table)
    pos, n = 0, len(script)
    while pos < n:
        ch = script[pos]
        if ch in "\"'`":
            pos = _skip_string(script, pos)
            continue
        if ch == "$" and script.startswith("$R[", pos):
            slot = _R_SLOT.match(script, pos)
            if slot:
                after = reader.ws(slot.end())
                if script.startswith("=", after) and not script.startswith("==", after):
                    try:
                        table[int(slot.group(1))], pos = reader.value(after + 1)
                    except (SerovalError, ValueError, OverflowError):
                        pos = after + 1
                    continue
                pos = slot.end()
                continue
        pos += 1
    _resolve(table)
    return table


#: `_$HY.r["<key>"]=$R[a]=($R[b]=$R[2]()).p` -- the key names a query, $R[b]
#: is the deferred its result is delivered through.
_HYDRATION = re.compile(
    r'_\$HY\.r\[("(?:[^"\\]|\\.)*")\]\s*=\s*\$R\[\d+\]\s*=\s*\(\s*\$R\[(\d+)\]\s*='
)
#: A resolver call, `(<deferred>, <value>)`: `$R[22]($R[10],$R[23]={...})`,
#: and the first one, which calls the resolver as it defines it.
_RESOLVE_CALL = re.compile(r"\(\s*\$R\[(\d+)\]\s*,\s*\$R\[(\d+)\]")


class _ScriptExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._in_script = False
        self._buf: list[str] = []
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            self._in_script = True
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_script:
            self.scripts.append("".join(self._buf))
            self._buf = []
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._buf.append(data)


def seroval_script(raw: RawDoc) -> str:
    """Every inline script that touches `$R`, concatenated in document order.

    SolidStart streams its state across several scripts that share one
    `self.$R` table, so they are read as one program.
    """
    parser = _ScriptExtractor()
    parser.feed(raw.body.decode("utf-8", "replace"))
    parser.close()
    return "\n;".join(s for s in parser.scripts if "$R[" in s)


def hydrated(raw: RawDoc) -> dict[str, object]:
    """Each SolidStart query on the page, by key, with its resolved result.

    `{'categories-page[0,{...}]': {...}, 'episodeSeries["slug-id8"]': {...}}`.
    A query whose result never arrived (still streaming, or resolved by code
    this reader skips) is absent.
    """
    script = seroval_script(raw)
    if not script:
        return {}
    table = parse_seroval(script)
    deferreds: dict[int, str] = {}
    for match in _HYDRATION.finditer(script):
        try:
            key = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        deferreds[int(match.group(2))] = key
    out: dict[str, object] = {}
    for match in _RESOLVE_CALL.finditer(script):
        key = deferreds.get(int(match.group(1)))
        if key is not None and key not in out and int(match.group(2)) in table:
            out[key] = table[int(match.group(2))]
    return out


def _query(queries: dict[str, object], prefixes: tuple[str, ...]) -> list[tuple[str, object]]:
    return [(k, v) for k, v in queries.items() if k.startswith(prefixes)]


# --- classification ----------------------------------------------------------


def _is_interstitial(body: bytes) -> bool:
    """A Cloudflare challenge page. None measured today; see the docstring."""
    if b"_cf_chl_opt" in body or b"<title>Just a moment" in body:
        return True
    return b"challenge-platform" in body and b"_$HY" not in body


def classify(doc: RawDoc) -> Verdict:
    """Status first, then whether the page carries the query a parser reads.

    Every page consumed is either a provider listing (`categories-page[...]`)
    or a watch page (`episodeSeries[...]`), and both announce themselves with
    a hydration key. A 200 with neither means the markup changed, which must
    stop the run rather than quietly yield nothing.
    """
    if doc.status == 404:
        return Verdict.NOT_FOUND
    if doc.status == 429:
        return Verdict.RATE_LIMITED
    if doc.status in (401, 403, 503):
        return Verdict.CHALLENGE
    if doc.status >= 400 or doc.status == 0:
        return Verdict.ERROR
    if not doc.body:
        return Verdict.EMPTY
    if _is_interstitial(doc.body):
        return Verdict.CHALLENGE
    body = doc.body
    if b'_$HY.r["' + _LISTING_KEY.encode() in body:
        return Verdict.OK
    if any(b'_$HY.r["' + key.encode() in body for key in _DETAIL_KEYS):
        return Verdict.OK
    return Verdict.EMPTY


# --- field helpers -----------------------------------------------------------


def _int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _text(value) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _https(value) -> str | None:
    """An https URL as published, else None -- never a relative or data URL."""
    text = _text(value)
    if not text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    return text if parts.scheme == "https" and parts.hostname else None


def _parse_dt(value) -> datetime | None:
    text = _text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _uuid(value) -> str | None:
    text = _text(value)
    return text.lower() if text and _UUID.match(text.lower()) else None


def show_path(url: str) -> tuple[str, str, str, int | None] | None:
    """`(lang, slug, id8, episode)` from a freedrama.ai title URL, else None.

    `lang` is "" for a language-less path (`/show/<slug>-<id8>`, as the
    payload writes it).

    `https://freedrama.ai/en/show/some-title-c53b8e59/1` ->
    `("en", "some-title", "c53b8e59", 1)`. Other hosts are refused; a bare
    path is accepted, as the payload's own `path` is one.
    """
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.hostname and parts.hostname.lower() not in HOSTS:
        return None
    match = _SHOW_PATH.match(parts.path)
    if not match:
        return None
    episode = int(match.group(4)) if match.group(4) else None
    return (match.group(1) or "").lower(), match.group(2), match.group(3), episode


def id8_from_url(url: str) -> str | None:
    found = show_path(url)
    return found[2] if found else None


# --- one provider ------------------------------------------------------------


@dataclass(frozen=True)
class FreeDramaProvider:
    """Everything provider-specific about one FreeDrama namespace."""

    #: The `/categories/app/<key>` segment and `provider.slug`, e.g. "melolo".
    key: str
    #: The one language catalogue this adapter ingests.
    lang: str = "en"
    uses_flaresolverr: ClassVar[bool] = USES_FLARESOLVERR

    # -- urls --

    @property
    def watch_url_template(self) -> str:
        """`/<lang>/show/show-<id8>/1`, built from the UUID alone.

        `{external_id:.8}` is str.format's precision spec: the first eight
        characters of the UUID, i.e. the id8 the site routes on. The slug in
        front is ignored by the site, which 301s to the current canonical
        slug, so this survives a retitle. The bare UUID form 404s.
        """
        return f"{BASE_URL}/{self.lang}/show/show-{{external_id:.8}}/1"

    def listing_url(self, page: int) -> str:
        return f"{BASE_URL}/{self.lang}/categories/app/{self.key}?page={page}"

    def detail_url(self, external_id: str) -> str:
        """The watch page for a title known only by id: the slug-free form,
        which the site redirects to the canonical one."""
        return watch_url_for(self.lang, external_id)

    @property
    def crawl_paths(self) -> tuple[str, ...]:
        """Representative paths for robots_check."""
        return (
            "/",
            f"/{self.lang}/categories/app/{self.key}?page=1",
            f"/{self.lang}/show/show-00000000/1",
        )

    def is_detail_url(self, url: str) -> bool:
        found = show_path(url)
        return bool(found and found[0] == self.lang)

    def is_listing_url(self, url: str) -> bool:
        """This provider's listing pages. They carry title, poster and episode
        count for 50 titles each, so reparse seeds records from them."""
        try:
            parts = urlsplit(url.strip())
        except ValueError:
            return False
        if parts.hostname and parts.hostname.lower() not in HOSTS:
            return False
        return parts.path.rstrip("/") == f"/{self.lang}/categories/app/{self.key}"

    def _lang_of(self, url: str) -> str:
        """The language the URL asked for. Only `self.lang` is ever requested,
        so anything else is a redirect this adapter did not ask for."""
        try:
            segment = urlsplit(url).path.split("/")[1].lower()
        except (ValueError, IndexError):
            segment = ""
        if segment != self.lang:
            raise NoStructuredData(f"{url} is not a /{self.lang}/ page")
        return segment

    # -- parsers --

    def listing_payload(self, raw: RawDoc) -> dict:
        """The `categories-page` query result, checked to be this provider's."""
        found = _query(hydrated(raw), (_LISTING_KEY,))
        if not found:
            raise NoStructuredData(f"no categories-page query at {raw.url}")
        for key, payload in found:
            try:
                args = json.loads(key[len(_LISTING_KEY) - 1:])
            except json.JSONDecodeError:
                args = None
            filters = args[1] if isinstance(args, list) and len(args) > 1 else None
            providers = filters.get("providers") if isinstance(filters, dict) else None
            if providers != [self.key]:
                raise ProviderMismatch(
                    f"listing at {raw.url} is filtered to {providers!r}, not [{self.key!r}]"
                )
            if isinstance(payload, dict) and isinstance(payload.get("results"), list):
                return payload
        raise NoStructuredData(f"categories-page query at {raw.url} has no results")

    def parse_listing(self, raw: RawDoc) -> list[SourceRecord]:
        """One record per listed title, in page order, deduplicated."""
        lang = self._lang_of(raw.url)
        records: list[SourceRecord] = []
        seen: set[str] = set()
        for item in self.listing_payload(raw).get("results") or []:
            if not isinstance(item, dict):
                continue
            record = self._series_record(item, lang)
            if record is None or record.external_id in seen:
                continue
            seen.add(record.external_id)
            records.append(record)
        return records

    def detail_payload(self, raw: RawDoc) -> dict:
        """The watch page's `{series, provider, episodes, ...}`, for the title
        the URL names and for this provider only."""
        found = show_path(raw.url)
        candidates = [
            payload for _key, payload in _query(hydrated(raw), _DETAIL_KEYS)
            if isinstance(payload, dict) and isinstance(payload.get("series"), dict)
        ]
        if not candidates:
            raise NoStructuredData(f"no series query at {raw.url}")
        if found:
            wanted = found[2]
            candidates = [
                p for p in candidates
                if str(p["series"].get("id") or "").lower().startswith(wanted)
            ]
            if not candidates:
                raise NoStructuredData(f"no series with id {wanted}… at {raw.url}")
        payload = candidates[0]
        provider = payload.get("provider")
        slug = provider.get("slug") if isinstance(provider, dict) else None
        if slug != self.key:
            raise ProviderMismatch(
                f"{raw.url} is a {slug or 'provider-less'} title, not {self.key}",
                provider=slug if isinstance(slug, str) else None,
            )
        return payload

    def owns_detail(self, raw: RawDoc) -> bool:
        """Whether an archived watch page is this provider's to reparse.

        False only for a page a sibling adapter owns: reparse skips it, where
        `parse_detail` would quarantine a perfectly good Melolo page as a
        BlinkDrama failure (and vice versa) on every run. Anything else --
        unreadable, provider-less, or naming a provider no adapter covers --
        is True, so `parse_detail` still judges and quarantines it. Live
        `fetch_detail` / `parse_detail` never consult this and stay strict.
        """
        try:
            self.detail_payload(raw)
        except ProviderMismatch as exc:
            return not (exc.provider in SIBLING_PROVIDERS and exc.provider != self.key)
        except Exception:  # noqa: BLE001 - parse_detail reports it properly
            return True
        return True

    def parse_detail(self, raw: RawDoc) -> SourceRecord:
        lang = self._lang_of(raw.url)
        payload = self.detail_payload(raw)
        record = self._series_record(payload["series"], lang)
        if record is None:
            raise NoStructuredData(f"series at {raw.url} has no usable id or path")
        record.episodes = self._episodes(payload.get("episodes"))
        # The rows are the better evidence: the first one that is not free.
        # Without a paid row, `freeEpisodes` (set above) stands, unless every
        # episode is listed and free, in which case nothing is paid.
        paid = [e.number for e in record.episodes if e.is_free is False and e.number]
        if paid:
            record.first_paid_episode = min(paid)
        elif record.episodes and all(e.is_free for e in record.episodes) and (
            len(record.episodes) >= (record.episode_count or 0)
        ):
            record.first_paid_episode = None
        return record

    def _series_record(self, series: dict, lang: str) -> SourceRecord | None:
        """A record from a `series` object -- a listing item or a watch page's.

        Both carry the same fields; the listing's synopsis, tags and cast are
        empty, and empty stays absent so it never blanks the detail's.
        """
        external_id = _uuid(series.get("id"))
        path = _text(series.get("path"))
        found = show_path(path) if path else None
        if not external_id or not found or found[2] != external_id[:8]:
            # No UUID, or a path that does not route to it: there is no URL
            # that is provably this title, so there is no record.
            return None
        record = SourceRecord(
            external_id=external_id,
            title=_text(series.get("title")) or "",
            url=f"{BASE_URL}/{lang}/show/{found[1]}-{found[2]}/1",
            lang=lang,
            synopsis=_text(series.get("synopsis")),
            episode_count=_int(series.get("episodeCount")),
            year=_year(series.get("releaseYear")),
        )
        posters = series.get("posters")
        if isinstance(posters, dict):
            record.poster_url = _https(posters.get("vertical"))

        free = _int(series.get("freeEpisodes"))
        if free is not None and record.episode_count and free < record.episode_count:
            record.first_paid_episode = free + 1

        tconst = re.search(r"\b(tt\d{7,})\b", str(series.get("imdbUrl") or ""))
        if tconst:
            record.imdb_tconst = tconst.group(1)

        record.tags = self._tags(series)
        record.cast = self._cast(series.get("cast"))
        return record

    def _tags(self, series: dict) -> list[tuple[str, str]]:
        """Category, tags and marks, each in its own namespace.

        `category` is also repeated inside `categories`; a pair is kept once.
        Names are what the site displays; slugs are not kept.
        """
        out: list[tuple[str, str]] = []
        categories = list(series.get("categories") or [])
        if isinstance(series.get("category"), dict):
            categories.insert(0, series["category"])
        groups = (
            (f"{self.key}.category", categories),
            (f"{self.key}.tag", series.get("tags") or []),
        )
        for namespace, items in groups:
            for item in items if isinstance(items, list) else []:
                name = _text(item.get("name")) if isinstance(item, dict) else None
                if name and (namespace, name) not in out:
                    out.append((namespace, name))
        for mark in series.get("marks") or []:
            value = _text(mark)
            if value and (f"{self.key}.mark", value) not in out:
                out.append((f"{self.key}.mark", value))
        return out

    @staticmethod
    def _cast(cast) -> list[PersonCredit]:
        """`[{name, role, kind}]`. No person id is published, so the key is
        the name -- the same fallback ReelShort uses for an actor without a
        profile URL."""
        out: list[PersonCredit] = []
        seen: set[tuple[str, str]] = set()
        for item in cast if isinstance(cast, list) else []:
            if not isinstance(item, dict):
                continue
            name = _text(item.get("name"))
            if not name:
                continue
            kind = (_text(item.get("kind")) or "actor").lower()
            role = "actor" if kind in ("actor", "actress", "cast") else kind
            if (name, role) in seen:
                continue
            seen.add((name, role))
            out.append(
                PersonCredit(
                    external_id=f"name:{name}",
                    name=name,
                    role=role,
                    billing_order=len(out),
                )
            )
        return out

    @staticmethod
    def _episodes(episodes) -> list[EpisodeRecord]:
        """One row per episode, keyed by the episode's own UUID."""
        out: list[EpisodeRecord] = []
        seen_ids: set[str] = set()
        seen_numbers: set[int] = set()
        for item in episodes if isinstance(episodes, list) else []:
            if not isinstance(item, dict):
                continue
            episode_id = _uuid(item.get("id"))
            number = _int(item.get("ordinal"))
            if not episode_id or episode_id in seen_ids:
                continue
            if number is not None and (number < 1 or number in seen_numbers):
                continue
            seen_ids.add(episode_id)
            if number is not None:
                seen_numbers.add(number)
            duration = _int(item.get("durationS"))
            lock = _text(item.get("lock"))
            out.append(
                EpisodeRecord(
                    external_id=episode_id,
                    number=number,
                    name=_text(item.get("title")),
                    duration_ms=duration * 1000 if duration and duration > 0 else None,
                    is_free=(lock == "free") if lock else None,
                    still_url=_https(item.get("still")),
                    published_at=_parse_dt(item.get("publishedAt")),
                )
            )
        return out

    # -- crawl --

    def _page(self, ctx: Ctx, page: int) -> tuple[list[SourceRecord], int | None, int]:
        """`(records, total, listed)`: `listed` is how many rows the upstream page
        held before any was dropped, which is what says whether it was full."""
        url = self.listing_url(page)
        result = ctx.fetcher.get(url, classify=classify)
        if not result.ok:
            # One unreadable page makes the walk partial. A partial catalogue
            # would look like a finished one, so fail instead.
            verdicts = dict(getattr(ctx.fetcher, "verdicts", {}) or {})
            raise ListingUnavailable(
                f"{url} answered {getattr(result, 'verdict', 'not ok')} (verdicts: {verdicts})"
            )
        try:
            payload = self.listing_payload(result.doc)
            records = self.parse_listing(result.doc)
        except NoStructuredData as exc:
            raise ListingUnavailable(f"{url}: {exc}") from exc
        return records, _int(payload.get("total")), len(payload.get("results") or [])

    def discover(self, ctx: Ctx, mode: Mode) -> Iterator[Ref]:
        """Every title on this provider's listing, page by page.

        The listing is popularity-ordered (see the module docstring), so there
        is nothing to stop early on: the walk ends at a short page, an empty
        one, or once `total` titles have been seen. A FULL run with
        `max_items` stops fetching as soon as it has that many. INCREMENTAL
        skips what `known_ids` says is fresh, then puts never-seen titles
        first and stale ones longest-unseen first. UUIDs carry no order, so
        there is no watermark: without `known_ids` nothing is known.
        """
        incremental = mode is Mode.INCREMENTAL
        known: set[str] = (getattr(ctx, "known_ids", None) or set()) if incremental else set()
        stale_order: dict[str, int] = getattr(ctx, "stale_order", None) or {}
        state = getattr(ctx, "state", None)

        refs: list[Ref] = []
        seen: set[str] = set()
        total: int | None = None
        for page in range(1, MAX_PAGES + 1):
            if ctx.cancelled():
                return
            records, page_total, listed = self._page(ctx, page)
            if total is None:
                total = page_total
                if isinstance(state, dict) and total is not None:
                    state["catalogue_estimate"] = total
            for record in records:
                if record.external_id not in seen:
                    seen.add(record.external_id)
                    refs.append(Ref(external_id=record.external_id, url=record.url))
            ctx.progress(len(seen), total, "listing")
            # The upstream row count, not the records kept: one malformed or
            # repeated row on a full page must not end the walk there.
            if listed < PAGE_SIZE:
                break
            if total is not None and page * PAGE_SIZE >= total:
                break
            if not incremental and ctx.max_items and len(refs) >= ctx.max_items:
                break
        else:
            log.warning("%s: listing still full after %d pages; stopped", self.key, MAX_PAGES)

        if not refs:
            # Page 1 loaded and listed nothing: the listing changed shape or
            # the provider vanished. Blind, not an empty catalogue.
            raise ListingUnavailable(f"{self.listing_url(1)} listed no {self.key} titles")

        capped = not incremental and ctx.max_items and len(refs) >= ctx.max_items
        if total is not None and len(seen) < total and not capped:
            log.warning("%s: listing walk saw %d of %d titles", self.key, len(seen), total)
            if isinstance(state, dict):
                state["listing_shortfall"] = total - len(seen)

        if incremental:
            pending = [ref for ref in refs if ref.external_id not in known]
            if isinstance(state, dict):
                state["skipped_known"] = state.get("skipped_known", 0) + len(refs) - len(pending)
            # Stable: never-seen (-1) first in listing order, then stale ones.
            pending.sort(key=lambda ref: stale_order.get(ref.external_id, -1))
            refs = pending

        yielded = 0
        for ref in refs:
            if ctx.cancelled():
                return
            if ctx.max_items and yielded >= ctx.max_items:
                break
            yielded += 1
            yield ref

    def fetch_detail(self, ctx: Ctx, ref: Ref) -> RawDoc:
        url = ref.url or self.detail_url(ref.external_id)
        result = ctx.fetcher.get(url, classify=classify)
        if not result.ok:
            # Only OK responses are archived, so a non-OK body is never parsed.
            raise DetailUnavailable(f"{url} answered {getattr(result, 'verdict', 'not ok')}")
        landed = show_path(result.doc.url)
        if landed is None or landed[2] != ref.external_id[:8] or landed[0] != self.lang:
            # A redirect to another title, or off the title pages entirely. A
            # retitle keeps the id8 and is fine.
            raise NoStructuredData(
                f"{url} landed on {result.doc.url}, not {self.key} {ref.external_id}"
            )
        wanted = _uuid(ref.external_id)
        if wanted:
            # The URL routes on the id8 only, so a landing check cannot tell two titles
            # sharing that prefix apart. The payload's full UUID can.
            series = self.detail_payload(result.doc)["series"]
            got = _uuid(series.get("id"))
            if got != wanted:
                raise IdentityMismatch(
                    f"{url} serves series {got or series.get('id')!r}, not {ref.external_id}"
                )
        return result.doc


def watch_url_for(lang: str, external_id: str) -> str:
    return f"{BASE_URL}/{lang}/show/show-{external_id[:8]}/1"


def _year(value) -> int | None:
    year = _int(value)
    return year if year and 1900 <= year <= 2100 else None

