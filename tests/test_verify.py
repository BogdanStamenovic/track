"""verify.py: what a listing's own page says about whether it can be bought.

The fixtures are cut down from real pages fetched on 2026-12-05, keeping
the markup each rule actually reads and nothing else. Every rule here exists
because a page like this was being reported as a live find.
"""

from __future__ import annotations

import pytest

from track import verify
from track.verify import Page, assess, index_reason, verify_many, visible_text


def _page(html: str, url: str = "https://shop.rs/proizvod/x", status: int = 200,
          final: str | None = None) -> Page:
    return Page(url, status, final or url, html)


def _ld(availability: str, price: str = "4000", currency: str = "RSD") -> str:
    return (
        '<script type="application/ld+json">{"@context":"https://schema.org","@type":"Product",'
        f'"name":"Raspberry Pi Zero 2 W","offers":{{"@type":"Offer","price":"{price}",'
        f'"priceCurrency":"{currency}","availability":"https://schema.org/{availability}"}}}}'
        "</script>"
    )


# -- URL shape: never a listing, whatever the page says ---------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://www.kupujemprodajem.com/pretraga?keywords=rtx+3090",
        "https://www.tme.eu/rs/en/katalog/raspberry-pi-minicomputers_118304/",
        "https://www.mikroprinc.com/sr/proizvodi/raspberrypi",
        "https://www.halooglasi.com/racunari/memorije/beograd",
        "https://www.limundo.com/Racunari-i-oprema/Komponente/Memorije/aukcije/p887",
        "https://www.ebay.com/sch/i.html?_nkw=pi+zero",
        "https://konovo.rs/kategorija-proizvoda/laptopovi/",
        "https://www.amazon.com/s?k=pi+zero",
        "https://es.aliexpress.com/w/wholesale-radxa-zero.html",
        "https://www.mikroprinc.com/sr",
    ],
)
def test_search_and_category_urls_are_not_listings(url: str) -> None:
    assert index_reason(url) is not None


@pytest.mark.parametrize(
    "url",
    [
        "https://www.kupujemprodajem.com/kompjuteri-desktop/serveri/hp-dl380/oglas/159281903",
        "https://www.halooglasi.com/racunari/memorije/32gb-ddr4-sk-hynix/5425644264680",
        "https://www.limundo.com/kupovina/Racunari-i-oprema/Memorije/SK-hynix-2x16GB/160950763",
        "https://www.mikroprinc.com/sr/proizvod/raspberrypi-zero-wh",
        "https://olimex.com/Products/RaspberryPi/RPi-ZERO-2W",
        "https://www.aliexpress.com/item/1005006112345678.html",
        # WordPress serves a product by id on the front page; the query makes it one.
        "https://elektroleum.rs/?p=8753",
    ],
)
def test_item_urls_are_not_mistaken_for_index_pages(url: str) -> None:
    assert index_reason(url) is None


# -- HTTP and redirects ------------------------------------------------------


@pytest.mark.parametrize("status", [404, 410])
def test_a_missing_page_is_gone(status: int) -> None:
    """KupujemProdajem answers a deleted ad with 410 -- 175 of them in the corpus."""
    assert assess(_page("", status=status)).state == "gone"


@pytest.mark.parametrize("status", [403, 429])
def test_a_refusal_is_blocked_not_gone(status: int) -> None:
    assert assess(_page("<html>denied</html>", status=status)).state == "blocked"


def test_a_failed_fetch_is_unknown() -> None:
    page = Page("https://x.rs/p/1", None, "https://x.rs/p/1", "", error="timed out")
    assert assess(page).state == "unknown"


def test_a_bot_check_page_is_blocked() -> None:
    page = _page("<html><head><title>Just a moment...</title></head></html>")
    assert assess(page).state == "blocked"


def test_a_product_that_redirects_to_the_front_page_is_gone() -> None:
    """MikroPrinc raspberrypi-zero-wh, reported as a find on 2026-12-05."""
    page = _page(
        "<html><title>MikroPrinc</title><body>Dobrodošli</body></html>",
        url="https://www.mikroprinc.com/sr/proizvod/raspberrypi-zero-wh",
        final="https://www.mikroprinc.com/sr",
    )
    assert assess(page).state == "gone"


def test_a_halo_oglasi_ad_redirected_to_its_category_is_gone() -> None:
    page = _page(
        "<title>Grafičke karte | Halo oglasi</title><div>Nažalost, oglas nije pronađen.</div>",
        url="https://www.halooglasi.com/racunari/graficke-karte/rtx-3090/5425636947233",
        final="https://www.halooglasi.com/racunari/graficke-karte?referrer=oglas",
    )
    assert assess(page).state == "gone"


def test_a_limundo_auction_that_was_not_found_is_gone() -> None:
    url = "https://www.limundo.com/kupovina/Tehnika/Raspberry-Pi-mikro-racunar/91323781"
    page = _page(
        '<h1>Aukcija "Raspberry Pi mikro racunar" je arhivirana</h1>',
        url=url,
        final=url + "/AukcijaNijeNadjena",
    )
    assert assess(page).state == "gone"


# -- structured data ---------------------------------------------------------


def test_schema_in_stock_is_live_with_the_pages_price() -> None:
    verdict = assess(_page(_ld("InStock", price="32000")))
    assert verdict.state == "live"
    assert (verdict.price, verdict.currency) == (32000.0, "RSD")


@pytest.mark.parametrize("availability", ["OutOfStock", "SoldOut", "PreOrder", "BackOrder"])
def test_schema_says_it_cannot_be_bought_now(availability: str) -> None:
    """Elektroleum's Zero 2 W declares BackOrder: order-only, 10-15 days."""
    assert assess(_page(_ld(availability))).state == "unavailable"


def test_microdata_availability_is_read_off_the_item_not_a_neighbour() -> None:
    """Olimex: the item is out of stock; "In Stock" next to it is another product."""
    html = (
        '<div itemscope itemtype="http://schema.org/Product"><h1>RPi-ZERO-2W</h1>'
        '<b class="red" itemprop="availability" content="http://schema.org/OutOfStock">'
        "Out of stock</b></div><div><b>In Stock</b> RPi-PICO</div>"
    )
    assert assess(_page(html, url="https://olimex.com/Products/RaspberryPi/RPi-ZERO-2W")).state \
        == "unavailable"


def test_woocommerce_stock_line_counts_when_json_ld_omits_availability() -> None:
    """konovo.rs: an Offer with no availability, and "Nema na zalihama" on the page."""
    html = (
        '<script type="application/ld+json">{"@type":"Product","name":"HP Victus",'
        '"offers":{"@type":"Offer","price":"99000","priceCurrency":"RSD"}}</script>'
        '<p class="stock out-of-stock wd-style-bordered"><span>Nema na zalihama</span></p>'
    )
    assert assess(_page(html)).state == "unavailable"


def _monitor_card(slug: str, availability: str) -> str:
    return (
        '<article itemscope itemtype="http://schema.org/Product">'
        f'<a href="graficke-karte/{slug}" itemprop="url">{slug}</a>'
        f'<link itemprop="availability" href="http://schema.org/{availability}" /></article>'
    )


def test_a_page_of_product_cards_is_a_category() -> None:
    """monitor.rs/graficke-karte: twenty microdata products, all children of the page."""
    html = "".join(_monitor_card(f"Card-{i}", "InStock") for i in range(5))
    page = _page(html, url="https://www.monitor.rs/graficke-karte")
    assert assess(page).state == "not_listing"


def test_an_item_page_with_related_products_is_the_item() -> None:
    """monitor.rs item pages carry the item's microdata plus twelve related ones."""
    main = (
        '<section itemscope itemtype="http://schema.org/Product">'
        '<a href="uploads_static/x.png" itemprop="url">img</a>'
        '<link itemprop="availability" href="http://schema.org/OutOfStock" /></section>'
    )
    html = main + "".join(_monitor_card(f"Other-{i}", "InStock") for i in range(5))
    page = _page(html, url="https://www.monitor.rs/graficke-karte/MSI-RTX-3090-SUPRIM-X-24G")
    assert assess(page).state == "unavailable"


# -- site rules and visible text ---------------------------------------------


def test_limundo_sold_flag() -> None:
    url = "https://www.limundo.com/kupovina/Racunari/Memorije/SK-hynix-2x16GB/160950763"
    html = '<p><strong> Prodat na aukciji! </strong></p><script>const predmet_prodat = "1";</script>'
    assert assess(_page(html, url=url)).state == "unavailable"


def test_kupujemprodajem_empty_ad_shell_is_gone() -> None:
    url = "https://www.kupujemprodajem.com/kompjuteri-desktop/serveri/ddr4/oglas/196262361"
    html = "<title>Oglas - KupujemProdajem</title><body>Sve kategorije Postavite oglas</body>"
    assert assess(_page(html, url=url)).state == "gone"


def test_a_live_ad_with_a_deleted_info_placeholder_is_still_live() -> None:
    """Every KP page carries `"deletedAdInfo":{}`; only a filled one means deleted."""
    url = "https://www.kupujemprodajem.com/kompjuteri-desktop/serveri/hp/oglas/159281903"
    html = _ld("InStock", "32000") + '<script>{"deletedAdInfo":{},"x":1}</script>'
    assert assess(_page(html, url=url)).state == "live"


@pytest.mark.parametrize(
    "phrase",
    ["Nema na stanju", "Artikal je u nabavci", "Po porudžbini, rok isporuke na upit",
     "Žao nam je, predmet više nije u ponudi"],
)
def test_serbian_stock_phrases_in_visible_text(phrase: str) -> None:
    html = f"<h1>Raspberry Pi Zero 2 W</h1><div>4.000 RSD</div><p>{phrase}</p>"
    assert assess(_page(html)).state in {"unavailable", "gone"}


def test_hidden_out_of_stock_button_does_not_count() -> None:
    """MikroPrinc ships a hidden "Nema na stanju" button on in-stock items."""
    html = (
        '<meta property="og:type" content="product" />'
        "<h1>Raspberry Pi Zero 2 W</h1><div>Na stanju</div>"
        '<a class="btn" style="display: none;">Nema na stanju</a>'
    )
    assert assess(_page(html)).state == "live"
    assert "Nema na stanju" not in visible_text(html)


def test_stock_words_on_a_page_that_is_not_one_item_prove_nothing() -> None:
    """An AliExpress search page, card titled "In Stock RADXA ZERO 3W ...",
    was headlined as a confirmed find on the first live run."""
    html = "<h3>In Stock RADXA ZERO 3W Development Board 4GB</h3><h3>Radxa Zero 3E</h3>"
    page = _page(html, url="https://shop.example/w/radxa-zero.html")
    assert assess(page).state == "unknown"


def test_stock_words_count_with_the_shops_own_cart_form() -> None:
    html = (
        "<h1>Dell Latitude 7280</h1><p>Dodaj u korpu</p>"
        '<form class="cart" action="/product/dell-latitude-7280/"></form>'
    )
    assert assess(_page(html, url="https://polovnilaptopovi.rs/product/dell-latitude-7280/")) \
        .state == "live"


def test_a_page_that_says_nothing_is_unknown_not_live() -> None:
    assert assess(_page("<h1>Raspberry Pi Zero 2 W</h1><p>Specifikacije</p>")).state \
        == "unknown"


# -- batches -----------------------------------------------------------------


def test_verify_many_checks_each_url_once_and_never_raises() -> None:
    calls: list[str] = []

    def fetcher(url: str) -> Page:
        calls.append(url)
        if url.endswith("boom"):
            raise RuntimeError("parser exploded")
        return _page(_ld("InStock"), url=url)

    out = verify_many(
        ["https://a.rs/p/1", "https://a.rs/p/1", "https://a.rs/p/boom",
         "https://a.rs/pretraga?q=pi"],
        fetcher=fetcher,
    )

    assert out["https://a.rs/p/1"].state == "live"
    assert out["https://a.rs/p/boom"].state == "unknown"
    assert out["https://a.rs/pretraga?q=pi"].state == "not_listing"
    assert sorted(calls) == ["https://a.rs/p/1", "https://a.rs/p/boom"]  # no fetch for a search


def test_verify_many_gives_up_at_the_deadline() -> None:
    import threading

    release = threading.Event()

    def slow(url: str) -> Page:
        release.wait(5)
        return _page(_ld("InStock"), url=url)

    try:
        out = verify_many(["https://slow.rs/p/1"], fetcher=slow, deadline=0.1)
    finally:
        release.set()
    assert out["https://slow.rs/p/1"].state == "unknown"


def test_the_request_identifies_itself_honestly() -> None:
    """BLOCK POLICY: one honest request; no browser disguise to get past a wall."""
    assert verify.USER_AGENT.startswith("track-")
    assert "Mozilla" not in verify.USER_AGENT
