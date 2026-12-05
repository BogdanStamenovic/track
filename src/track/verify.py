"""Decides, from a listing's own page, whether it exists and can be bought now.

A scout's job is to find candidates, and it finds them in search results: a
snippet, a price that a category page once showed, a URL the search engine
remembered. None of that says the item is on offer today. Measured on the 690
distinct URLs track had stored as listings by 2026-12-05: 182 answered 404 or
410, 47 were category pages, 45 of 54 konovo.rs product pages declared
OutOfStock, and of the first six finds for a new assignment not one was a live
in-stock item page. This module is the check that was missing.

It is deliberately deterministic -- a plain HTTP fetch and a reading of the
page's own markup, no model in the loop -- so it is free to run on every
finding of every run, and so a verdict can be traced to the line of HTML that
produced it.

Six states, and the difference between them is the point:

  live          the item's own page loaded and shows it on offer now
  unavailable   the item exists but cannot be bought now: out of stock, sold,
                reserved, being procured, pre-order or order-only
  gone          the ad or product no longer exists (404/410, deleted, expired,
                redirected to the homepage or up to its category)
  not_listing   a search, category or catalogue page, never one item
  blocked       the site refused us (403, 429, a captcha). Says nothing about
                the listing -- see BLOCK POLICY below
  unknown       the page loaded but did not say, or the fetch failed

BLOCK POLICY: a refusal is a real stop. The request identifies itself as track
with an honest User-Agent and is made once; there is no retry with a browser
User-Agent, no header spoofing, no proxy. A blocked listing is reported as
unverified, never as live and never as gone.
"""

from __future__ import annotations

import gzip
import json
import re
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit

STATES = ("live", "unavailable", "gone", "not_listing", "blocked", "unknown")

# States after which a listing must not be reported as on offer, and the
# reason it is retired under. `blocked` and `unknown` are absent on purpose:
# they are a statement about this check, not about the listing.
DEAD_STATES = frozenset({"unavailable", "gone", "not_listing"})

USER_AGENT = "track-listing-check/1.0 (+https://github.com/BogdanStamenovic/track)"
FETCH_TIMEOUT = 20
MAX_BYTES = 4_000_000
MAX_WORKERS = 8


@dataclass(frozen=True, slots=True)
class Verdict:
    url: str
    state: str
    note: str
    price: float | None = None
    currency: str | None = None


@dataclass(frozen=True, slots=True)
class Page:
    """What one fetch returned. `status` is None when no HTTP answer came back."""

    url: str
    status: int | None
    final_url: str
    html: str
    error: str | None = None


Fetcher = Callable[[str], Page]


# -- URL shape ---------------------------------------------------------------

_SEARCH_PARAMS = frozenset(
    {"q", "query", "search", "keywords", "keyword", "k", "pretraga", "term", "text", "s", "_nkw"}
)
_INDEX_SEGMENTS = frozenset(
    {
        "pretraga",
        "search",
        "sch",
        "kategorija",
        "kategorija-proizvoda",  # WooCommerce category base, Serbian
        "product-category",  # WooCommerce category base
        "kategorije",
        "category",
        "categories",
        "katalog",
        "catalog",
        "proizvodi",  # MikroPrinc: /proizvodi/x is a category, /proizvod/x a product
        "aukcije",  # Limundo category listings
        "collections",
        "b",  # eBay browse pages
    }
)

# Sites whose item URLs have a recognisable id. A URL on one of these hosts
# without it is an index page whatever its path looks like. Checked against
# every URL of these sites in the corpus.
_ITEM_PATTERNS: dict[str, re.Pattern[str]] = {
    "kupujemprodajem.com": re.compile(r"/oglas/\d+"),
    "halooglasi.com": re.compile(r"/\d{9,}(?:/|$)"),
    "limundo.com": re.compile(r"/kupovina/.+/\d{6,}(?:/|$)"),
    "ebay.": re.compile(r"/itm/"),
    "aliexpress.": re.compile(r"/item/\d+"),
    "amazon.": re.compile(r"/(?:dp|gp/product)/"),
}


def _host(url: str) -> str:
    return urlsplit(url).netloc.lower().removeprefix("www.")


def _item_pattern(host: str) -> re.Pattern[str] | None:
    for marker, pattern in _ITEM_PATTERNS.items():
        if host == marker or host.endswith("." + marker) or (marker.endswith(".") and marker in host):
            return pattern
    return None


def index_reason(url: str) -> str | None:
    """Why this URL is a search or category page, or None if it may be an item.

    A false "may be an item" is cheap -- the page itself is read next, and a
    category page carries many products. A false "index" is not, because it
    drops a real listing without fetching it, so the rules here are only the
    unambiguous ones.
    """
    parts = urlsplit(url)
    path = parts.path.lower()
    host = _host(url)
    if path.rstrip("/") in {"", "/sr", "/en", "/rs"} and not parts.query:
        return "the URL is the site's front page"
    params = {k.lower() for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
    if params & _SEARCH_PARAMS:
        return "the URL is a search query"
    segments = {seg for seg in path.split("/") if seg}
    if segments & _INDEX_SEGMENTS:
        return f"the URL is a {min(segments & _INDEX_SEGMENTS)} page"
    pattern = _item_pattern(host)
    if pattern is not None and not pattern.search(parts.path):
        return f"{host} item URLs carry an id and this one does not"
    return None


# -- fetching ----------------------------------------------------------------


def fetch(url: str, *, timeout: int = FETCH_TIMEOUT) -> Page:
    """One honest GET. Never raises: a failure is a Page with an error."""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "sr,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(MAX_BYTES)
            encoding = response.headers.get("Content-Encoding", "")
            charset = response.headers.get_content_charset() or "utf-8"
            return Page(url, response.status, response.geturl(), _decode(body, encoding, charset))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(MAX_BYTES) if exc.fp else b""
        except OSError:
            body = b""
        encoding = exc.headers.get("Content-Encoding", "") if exc.headers else ""
        return Page(url, exc.code, exc.geturl() or url, _decode(body, encoding, "utf-8"))
    except Exception as exc:  # noqa: BLE001 -- network boundary: any failure is "unknown"
        return Page(url, None, url, "", error=f"{type(exc).__name__}: {exc}"[:200])


def _decode(body: bytes, encoding: str, charset: str) -> str:
    try:
        if "gzip" in encoding:
            body = gzip.decompress(body)
        elif "deflate" in encoding:
            body = zlib.decompress(body)
    except (OSError, zlib.error):
        pass
    return body.decode(charset, errors="replace")


# -- reading a page ----------------------------------------------------------

_LD_RE = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_MICRO_AVAIL_RE = re.compile(
    r"<[^>]*itemprop\s*=\s*[\"']availability[\"'][^>]*>", re.IGNORECASE
)
_MICRO_PRODUCT_RE = re.compile(r"itemtype\s*=\s*[\"']https?://schema\.org/Product[\"']", re.IGNORECASE)

_LIVE_AVAILABILITY = {"instock", "instoreonly", "onlineonly", "limitedavailability"}
_GONE_AVAILABILITY = {"discontinued"}
_UNAVAILABLE_AVAILABILITY = {
    "outofstock": "out of stock",
    "soldout": "sold out",
    "preorder": "pre-order only",
    "presale": "pre-sale only",
    "backorder": "back-order: not in stock, order-only",
    "madetoorder": "made to order",
}


def _availability_token(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip().rstrip("/").rsplit("/", 1)[-1].lower()


def _walk_ld(node: Any) -> Iterable[dict[str, Any]]:
    if isinstance(node, list):
        for item in node:
            yield from _walk_ld(item)
    elif isinstance(node, dict):
        yield node
        for key in ("@graph", "mainEntity", "itemListElement", "item"):
            if key in node:
                yield from _walk_ld(node[key])


def _types(node: dict[str, Any]) -> set[str]:
    raw = node.get("@type")
    values = raw if isinstance(raw, list) else [raw]
    return {str(v).lower() for v in values if v}


@dataclass(frozen=True, slots=True)
class _Product:
    availability: tuple[str, ...]
    price: float | None
    currency: str | None


def _ld_products(html: str) -> tuple[list[_Product], int]:
    """Products declared in JSON-LD, and how many ItemList entries there were."""
    products: list[_Product] = []
    list_items = 0
    for block in _LD_RE.findall(html):
        try:
            data = json.loads(unescape(block.strip()) if "&quot;" in block else block.strip())
        except (json.JSONDecodeError, ValueError):
            continue
        for node in _walk_ld(data):
            types = _types(node)
            if "itemlist" in types:
                elements = node.get("itemListElement")
                if isinstance(elements, list):
                    list_items += len(elements)
            if "product" not in types and "vehicle" not in types:
                continue
            offers = node.get("offers")
            offer_list = offers if isinstance(offers, list) else [offers] if offers else []
            avail: list[str] = []
            price: float | None = None
            currency: str | None = None
            for offer in offer_list:
                if not isinstance(offer, dict):
                    continue
                token = _availability_token(offer.get("availability"))
                if token:
                    avail.append(token)
                if price is None:
                    price = _number(offer.get("price") or offer.get("lowPrice"))
                    currency = _text(offer.get("priceCurrency"))
            products.append(_Product(tuple(avail), price, currency))
    return products, list_items


def _number(value: Any) -> float | None:
    try:
        number = float(str(value).replace(",", "")) if value not in (None, "") else None
    except ValueError:
        return None
    return number if number is not None and number > 0 else None


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _microdata_main(html: str, page_url: str) -> tuple[str | None, int]:
    """The microdata block describing *this* page's product, and how many there are.

    monitor.rs puts microdata on the item and on twelve "related products"
    under it, and its category pages carry the same markup for every card, so
    counting blocks cannot tell the two apart. Two questions can:

    * does a block's own `itemprop="url"` name the page being read? Then it
      is the main item, wherever it sits.
    * does the page link to three or more URLs *below* its own path? A
      category at /graficke-karte links to /graficke-karte/<item>; an item
      page's related products are its siblings, never its children. If not,
      the first block is the item and the rest are related products.
    """
    starts = [m.start() for m in _MICRO_PRODUCT_RE.finditer(html)]
    if not starts:
        return None, 0
    want = _basis(page_url)
    segments = [
        html[start : starts[i + 1] if i + 1 < len(starts) else len(html)]
        for i, start in enumerate(starts)
    ]
    for segment in segments:
        for match in re.finditer(r"<[^>]*itemprop\s*=\s*[\"']url[\"'][^>]*>", segment[:20000], re.IGNORECASE):
            href = re.search(r"(?:content|href)\s*=\s*[\"']([^\"']+)[\"']", match.group(0), re.IGNORECASE)
            if href and _basis(urljoin(page_url, unescape(href.group(1)))) == want:
                return segment, len(starts)
    if len(starts) >= 3 and _child_links(html, page_url) >= 3:
        return None, len(starts)
    return segments[0], len(starts)


def _child_links(html: str, page_url: str) -> int:
    base = _basis(page_url) + "/"
    children = set()
    for href in re.findall(r"href\s*=\s*[\"']([^\"'#]+)[\"']", html, re.IGNORECASE):
        target = _basis(urljoin(page_url, unescape(href)))
        if target.startswith(base) and len(target) > len(base):
            children.add(target)
    return len(children)


def _basis(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.netloc.lower().removeprefix('www.')}{parts.path.lower().rstrip('/')}"


_WOO_STOCK_RE = re.compile(
    r"<p[^>]*class\s*=\s*[\"'][^\"']*\bstock\b[^\"']*\b(out-of-stock|available-on-backorder|in-stock)\b",
    re.IGNORECASE,
)


def _microdata_availability(html: str) -> list[str]:
    tokens = []
    for tag in _MICRO_AVAIL_RE.findall(html):
        for attr in ("content", "href"):
            match = re.search(attr + r"\s*=\s*[\"']([^\"']+)[\"']", tag, re.IGNORECASE)
            token = _availability_token(match.group(1)) if match else None
            if token and (token in _LIVE_AVAILABILITY or token in _UNAVAILABLE_AVAILABILITY
                          or token in _GONE_AVAILABILITY):
                tokens.append(token)
                break
    return tokens


class _VisibleText(HTMLParser):
    """Text a person would see: no scripts, styles, or display:none subtrees.

    The hidden-subtree part is load-bearing. MikroPrinc renders a "Nema na
    stanju" (out of stock) button on every product page and hides it with
    `style="display: none"` while the item is in stock; reading it as text
    would declare every in-stock item out of stock.
    """

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
    _VOID = frozenset(
        {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
         "param", "source", "track", "wbr"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_tag: str | None = None
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._VOID:
            return
        if self._skip_tag is not None:
            if tag == self._skip_tag:
                self._skip_depth += 1
            return
        attr = {k.lower(): (v or "") for k, v in attrs}
        style = attr.get("style", "").replace(" ", "").lower()
        if (
            tag in self._SKIP_TAGS
            or "hidden" in attr
            or "display:none" in style
            or "visibility:hidden" in style
            or attr.get("aria-hidden") == "true"
        ):
            self._skip_tag, self._skip_depth = tag, 1

    def handle_endtag(self, tag: str) -> None:
        if self._skip_tag is not None and tag == self._skip_tag:
            self._skip_depth -= 1
            if self._skip_depth == 0:
                self._skip_tag = None

    def handle_data(self, data: str) -> None:
        if self._skip_tag is None:
            self.parts.append(data)


def visible_text(html: str) -> str:
    parser = _VisibleText()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001, S110 -- malformed markup keeps what was read so far
        pass
    return " ".join(" ".join(parser.parts).split())


# Phrases that, in the visible text of an item page, settle the question.
# Serbian first because that is the market; matched case-insensitively.
# "Nema na stanju" is listed before "na stanju" for the obvious reason.
_GONE_PHRASES = (
    "oglas nije pronađen",
    "oglas nije pronadjen",
    "oglas je obrisan",
    "oglas je istekao",
    "oglas više nije aktivan",
    "oglas vise nije aktivan",
    "proizvod nije pronađen",
    "proizvod više nije dostupan",
    "proizvod vise nije dostupan",
    "više nije u ponudi",
    "vise nije u ponudi",
    "stranica nije pronađena",
    "this listing has ended",
    "this item is no longer available",
    "no longer available",
    "page not found",
)
_UNAVAILABLE_PHRASES = (
    ("nema na stanju", "out of stock"),
    ("nema na zalihama", "out of stock"),
    ("nije na lageru", "not in stock"),
    ("trenutno nije dostupan", "not currently available"),
    ("trenutno nije dostupno", "not currently available"),
    ("trenutno nedostupno", "not currently available"),
    ("trenutno nedostupan", "not currently available"),
    ("u nabavci", "being procured, not in stock"),
    ("po porudžbini", "order-only"),
    ("po porudzbini", "order-only"),
    ("avansno plaćanje", "advance payment, order-only"),
    ("rasprodato", "sold out"),
    ("prodat na aukciji", "sold at auction"),
    ("prodato", "sold"),
    ("rezervisano", "reserved"),
    ("out of stock", "out of stock"),
    ("sold out", "sold out"),
    ("currently unavailable", "currently unavailable"),
    ("temporarily out of stock", "out of stock"),
    ("availability: eta", "ships after a lead time, not in stock"),
)
_LIVE_PHRASES = (
    "na stanju",
    "odmah dostupno",
    "dostupno odmah",
    "dodaj u korpu",
    "in stock",
    "add to cart",
    "add to basket",
    "buy it now",
)
_CAPTCHA_MARKERS = (
    "captcha",
    "robot check",
    "are you a robot",
    "not a robot",
    "just a moment",
    "attention required",
    "access denied",
    "pardon our interruption",
)


def _title(html: str) -> str:
    match = _TITLE_RE.search(html)
    return " ".join(unescape(match.group(1)).split()) if match else ""


def _redirect_verdict(page: Page) -> str | None:
    """Did the site send us somewhere other than the item? Then it is gone.

    Two shapes, both seen: MikroPrinc answers a removed product with its
    front page, Halo Oglasi with the ad's category plus `?referrer=oglas`.
    """
    before, after = urlsplit(page.url), urlsplit(page.final_url)
    if _host(page.url) != _host(page.final_url) and after.netloc:
        return None  # a cross-site redirect is a different question
    old = before.path.rstrip("/")
    new = after.path.rstrip("/")
    if old == new:
        return None
    if new in {"", "/sr", "/en", "/rs"}:
        return "the item URL redirects to the site's front page"
    if old.startswith(new + "/"):
        return "the item URL redirects up to its category"
    if "aukcijanijenadjena" in new.lower():
        return "Limundo: auction not found"
    return None


def _site_verdict(page: Page, html: str, text: str) -> tuple[str, str] | None:
    """Sites whose own markup answers the question better than the generic rules."""
    host = _host(page.final_url or page.url)
    low = html.lower()
    if host.endswith("limundo.com"):
        if "aukcijanijenadjena" in (page.final_url or "").lower() or "je arhivirana" in text.lower():
            return "gone", "Limundo: the auction is archived or not found"
        if re.search(r"predmet_ponisten\s*=\s*\"1\"", html):
            return "gone", "Limundo: the auction was cancelled"
        if re.search(r"predmet_prodat\s*=\s*\"1\"", html):
            return "unavailable", "Limundo: sold"
        if re.search(r"predmet_prodat\s*=\s*\"0\"", html):
            return "live", "Limundo: auction active, not sold"
    if host.endswith("halooglasi.com") and (
        "referrer=oglas" in (page.final_url or "") or "oglas nije pronađen" in text.lower()
    ):
        return "gone", "Halo Oglasi: ad not found or deleted"
    if host.endswith("kupujemprodajem.com"):
        if re.search(r'"deletedAdInfo"\s*:\s*\{\s*"', html):
            return "gone", "KupujemProdajem: the ad was deleted"
        if _title(html).lower().startswith("oglas - kupujemprodajem"):
            # The ad page served with no ad in it: expired or deactivated.
            # 10 of 10 such pages in the corpus were labelled gone.
            return "gone", "KupujemProdajem: the ad page is empty (expired or deactivated)"
    if ".amazon." in "." + host:
        match = re.search(r'id="availability"(.{0,1500})', html, re.DOTALL)
        if match:
            snippet = visible_text("<div " + match.group(1)).lower()
            if "currently unavailable" in snippet or "out of stock" in snippet:
                return "unavailable", "Amazon: currently unavailable"
            if "in stock" in snippet:
                return "live", "Amazon: in stock"
    if "aukcijanijenadjena" in low and host.endswith("limundo.com"):
        return "gone", "Limundo: auction not found"
    return None


def assess(page: Page) -> Verdict:
    """The verdict on one fetched page. Pure: no I/O, so it is testable."""
    url = page.url

    def verdict(state: str, note: str, price: float | None = None,
                currency: str | None = None) -> Verdict:
        return Verdict(url, state, note, price, currency)

    if page.status is None:
        return verdict("unknown", f"fetch failed: {page.error or 'no response'}")
    if page.status in (404, 410):
        return verdict("gone", f"HTTP {page.status}: the page no longer exists")
    if page.status in (401, 403, 407, 429, 451):
        return verdict("blocked", f"HTTP {page.status}: the site refused the request")
    if page.status >= 400:
        return verdict("unknown", f"HTTP {page.status}")

    html = page.html
    title = _title(html)
    low_title = title.lower()
    if any(marker in low_title for marker in _CAPTCHA_MARKERS) or (
        len(html) < 20_000 and "captcha" in html.lower()
    ):
        return verdict("blocked", "the site answered with a bot check")

    redirect = _redirect_verdict(page)
    if redirect:
        return verdict("gone", redirect)
    final_index = index_reason(page.final_url) if page.final_url != page.url else None
    if final_index:
        return verdict("gone", f"redirected to an index page ({final_index})")

    text = visible_text(html)
    site = _site_verdict(page, html, text)
    products, list_items = _ld_products(html)
    micro_main, micro_products = _microdata_main(html, page.final_url or url)

    if site and site[0] in ("gone", "unavailable"):
        return verdict(*site)
    title_gone = _first(title, _GONE_PHRASES) or (
        re.search(r"\b(?:greška|error)\s*(?:404|410)\b", title, re.IGNORECASE) and "an error page"
    )
    if title_gone:
        return verdict("gone", f"the page title says {title_gone!r}")

    # A page describing three or more products is a category page, however
    # its URL is spelled -- monitor.rs serves one at /graficke-karte with
    # microdata for twenty -- unless one of them is this page's own item.
    if (len(products) >= 3 or micro_products >= 3) and micro_main is None and len(products) != 1:
        return verdict("not_listing", "the page lists several products, not one")
    if list_items >= 3 and not products and micro_main is None:
        return verdict("not_listing", "the page is an item list")

    main = products[0] if products else None
    tokens = list(main.availability) if main else []
    if not tokens and micro_main is not None:
        tokens = _microdata_availability(micro_main)[:1]
    if not tokens and micro_products == 0:
        tokens = _microdata_availability(html)[:1]
    woo = _WOO_STOCK_RE.search(html)
    if woo and not any(t in _UNAVAILABLE_AVAILABILITY for t in tokens):
        # WooCommerce prints the item's own stock line as <p class="stock ...">
        # even when its JSON-LD offer omits availability (konovo.rs does).
        kind = woo.group(1).lower()
        if kind == "out-of-stock":
            return verdict("unavailable", "out of stock (shop stock line)", 
                           main.price if main else None, main.currency if main else None)
        if kind == "available-on-backorder":
            return verdict("unavailable", "back-order only (shop stock line)",
                           main.price if main else None, main.currency if main else None)
    price = main.price if main else None
    currency = main.currency if main else None

    if tokens:
        if any(t in _LIVE_AVAILABILITY for t in tokens):
            gone_phrase = _first(text, _GONE_PHRASES)
            if gone_phrase:
                return verdict("gone", f'page says "{gone_phrase}"')
            return verdict("live", f"schema.org availability: {tokens[0]}", price, currency)
        for t in tokens:
            if t in _UNAVAILABLE_AVAILABILITY:
                return verdict("unavailable", _UNAVAILABLE_AVAILABILITY[t], price, currency)
            if t in _GONE_AVAILABILITY:
                return verdict("gone", "discontinued", price, currency)

    if site:
        return verdict(*site, price=price, currency=currency)

    low = text.lower()
    gone_phrase = _first(low, _GONE_PHRASES)
    if gone_phrase:
        return verdict("gone", f'page says "{gone_phrase}"')
    for phrase, meaning in _UNAVAILABLE_PHRASES:
        if _has_phrase(low, phrase):
            return verdict("unavailable", f'page says "{phrase}": {meaning}', price, currency)
    if main is not None:
        # A single declared product with no stock statement: a classified ad,
        # which is on offer for as long as the page serves it.
        return verdict("live", "item page declares one product and nothing against it",
                       price, currency)
    live_phrase = _first(low, _LIVE_PHRASES)
    if live_phrase and _looks_like_one_item(page, html):
        return verdict("live", f'page says "{live_phrase}"', price, currency)
    if live_phrase:
        # An AliExpress search page titles its cards "In Stock RADXA ZERO
        # 3W ..." -- stock words on a page that is not one item prove
        # nothing, and one such page was headlined as a find on 2026-12-05.
        return verdict("unknown", f'page says "{live_phrase}" but is not recognisably one item')
    return verdict("unknown", f"page loaded ({title[:60] or 'untitled'}) but says nothing about stock")


_CART_FORM_RE = re.compile(
    r"<form[^>]*class\s*=\s*[\"'][^\"']*\bcart\b|name\s*=\s*[\"']add-to-cart[\"']"
    r"|id\s*=\s*[\"']add-to-cart-button[\"']",
    re.IGNORECASE,
)
_OG_PRODUCT_RE = re.compile(
    r"<meta[^>]*(?:property\s*=\s*[\"']og:type[\"'][^>]*content\s*=\s*[\"'][^\"']*product"
    r"|content\s*=\s*[\"'][^\"']*product[^\"']*[\"'][^>]*property\s*=\s*[\"']og:type)",
    re.IGNORECASE,
)


def _looks_like_one_item(page: Page, html: str) -> bool:
    """Evidence, beyond stock words, that the page is a single item.

    Any one suffices: the site's known item-URL shape, an `og:type` of
    product, or the shop's own add-to-cart form for one item. Every page in
    the corpus that was rightly read live from its text alone had one.
    """
    url = page.final_url or page.url
    pattern = _item_pattern(_host(url))
    if pattern is not None and pattern.search(urlsplit(url).path):
        return True
    return bool(_OG_PRODUCT_RE.search(html) or _CART_FORM_RE.search(html))


def _has_phrase(low: str, phrase: str) -> bool:
    if phrase == "na stanju":
        return bool(re.search(r"(?<!nema )na stanju", low))
    return re.search(r"(?<![\w])" + re.escape(phrase) + r"(?![\w])", low) is not None


def _first(text: str, phrases: Iterable[str]) -> str | None:
    low = text.lower()
    for phrase in phrases:
        if _has_phrase(low, phrase):
            return phrase
    return None


def verify(url: str, *, fetcher: Fetcher = fetch) -> Verdict:
    reason = index_reason(url)
    if reason:
        return Verdict(url, "not_listing", reason)
    return assess(fetcher(url))


def verify_many(
    urls: Iterable[str],
    *,
    fetcher: Fetcher | None = None,
    max_workers: int = MAX_WORKERS,
    deadline: float | None = None,
) -> dict[str, Verdict]:
    """Verify each distinct URL once, in parallel. Never raises per URL.

    `deadline` bounds the whole batch in seconds. A URL not answered by then
    is "unknown" -- the run has a wall-clock ceiling that a scheduler kills it
    at (engine.WORST_CASE_RUN_SECONDS), and one slow site must not use it up.
    """
    unique = list(dict.fromkeys(u for u in urls if u))
    if not unique:
        return {}
    fetcher = fetcher or fetch

    def one(url: str) -> Verdict:
        try:
            return verify(url, fetcher=fetcher)
        except Exception as exc:  # noqa: BLE001 -- a parser bug costs one verdict, not the run
            return Verdict(url, "unknown", f"check crashed: {type(exc).__name__}: {exc}"[:200])

    pool = ThreadPoolExecutor(max_workers=min(max_workers, len(unique)))
    futures = {pool.submit(one, url): url for url in unique}
    done, _pending = wait(futures, timeout=deadline)
    pool.shutdown(wait=False, cancel_futures=True)
    results = {futures[f]: f.result() for f in done}
    return {
        url: results.get(url) or Verdict(url, "unknown", "not checked before the deadline")
        for url in unique
    }
