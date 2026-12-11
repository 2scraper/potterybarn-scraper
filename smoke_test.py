#!/usr/bin/env python3
"""potterybarn-scraper — the offline suite.

One file of plain functions with fixtures cut from real captures (see
fixtures/README.md). `tests/test_smoke.py` wraps it as one pytest test.

It passes with NO engine library installed: every engine import is guarded
and records a skip, and the engines import their driver at MODULE level
(asserted below), so "skipped" really means "absent".

    python3 smoke_test.py
"""

from __future__ import annotations

import argparse
import ast
import base64
import dataclasses
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from typing import List
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")
sys.path.insert(0, HERE)

import output_writer as W  # noqa: E402
import product_parser as P  # noqa: E402

PASSES: List[str] = []
FAILURES: List[str] = []
SKIPS: List[str] = []


def check(name, condition, detail=""):
    if condition:
        PASSES.append(name)
        print("PASS %s" % name)
    else:
        FAILURES.append("%s %s" % (name, detail))
        print("FAIL %s %s" % (name, detail))


def eq(name, got, want):
    check(name, got == want, "(got %r, want %r)" % (got, want))


def fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return handle.read()


# The developer's real .env sits next to this file. The suite must never read
# it: with POTTERYBARN_PROXY and POTTERYBARN_CDP_ENDPOINT set there, 17
# proxy-budget and pre-check checks failed on a dev machine while CI (no
# .env) was green, and load_env() then left the values in os.environ for
# every later test (measured 2026-11-24). `isolate_from_dotenv()` points
# env_config at a file that does not exist, drops the credential variables
# from the environment, and arms an audit hook that turns any open() of the
# real file into a PermissionError -- so a future test that reaches it by
# another route fails loudly instead of passing on one machine only.
REAL_DOTENV = os.path.realpath(os.path.join(HERE, ".env"))
_DOTENV_GUARD = {"armed": False}


def _dotenv_guard(event, args):
    if not _DOTENV_GUARD["armed"] or event != "open" or not args:
        return
    target = args[0]
    if not isinstance(target, (str, bytes, os.PathLike)):
        return  # an fd
    try:
        path = os.path.realpath(os.fsdecode(target))
    except (TypeError, ValueError):
        return
    if path == REAL_DOTENV:
        raise PermissionError("the offline suite must not read the real .env (%s)" % path)


def isolate_from_dotenv():
    import env_config
    env_config.DEFAULT_ENV_PATH = Path(tempfile.gettempdir()) / (
        "potterybarn-suite-no-dotenv-%d" % os.getpid()) / ".env"   # never created
    for name in env_config.ENV_KEYS:
        os.environ.pop(name, None)
    if not _DOTENV_GUARD["armed"]:
        sys.addaudithook(_dotenv_guard)
        _DOTENV_GUARD["armed"] = True


def test_suite_never_reads_the_real_dotenv():
    import env_config
    check("env_config's default .env is not the repo's during the suite",
          os.path.realpath(env_config.DEFAULT_ENV_PATH) != REAL_DOTENV)
    eq("...and it does not exist, so load_env() finds nothing", env_config.load_env(), None)
    check("no credential variable reaches the suite from the caller's environment",
          not any(os.environ.get(k) for k in env_config.ENV_KEYS))
    try:
        open(REAL_DOTENV).close()
        raised = None
    except PermissionError:
        raised = "guard"
    except OSError:
        raised = "not guarded (the file is merely absent)"
    eq("opening the real .env is refused by the guard, present or not", raised, "guard")


def quiet(fn, *a, **kw):
    """Run `fn` with stdout/stderr captured; return (result, captured text)."""
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(out):
        result = fn(*a, **kw)
    return result, out.getvalue()


SHIPPED_PY = sorted(f for f in os.listdir(HERE) if f.endswith(".py")) + \
    ["tools/" + f for f in sorted(os.listdir(os.path.join(HERE, "tools"))) if f.endswith(".py")]
ENGINES = ("playwright_scraper", "puppeteer_scraper", "selenium_scraper")


# ---------------------------------------------------------------------------
# Page states
# ---------------------------------------------------------------------------

def test_page_states():
    eq("state: simple product page", P.detect_page_state(fixture("product_delaney.html"), status=200), "product")
    eq("state: guided product page", P.detect_page_state(fixture("product_york_guided.html"), status=200), "product")
    eq("state: leaf listing", P.detect_page_state(fixture("listing_sofa.html"), status=200), "listing")
    eq("state: hub", P.detect_page_state(fixture("hub_furniture.html"), status=200), "hub")
    eq("state: branded 403 with status", P.detect_page_state(fixture("blocked_403_1326.html"), status=403), "blocked")
    eq("state: branded 403 with NO status (selenium, pyppeteer)",
       P.detect_page_state(fixture("blocked_403_1326.html")), "blocked")
    eq("state: a redirect to the UK store is a refusal, whatever the body",
       P.detect_page_state(fixture("product_delaney.html"), status=200,
                           url="https://www.potterybarn.co.uk/"), "geo_redirect")
    eq("state: an EMPTY document is our plumbing, not the site (selenium, stripped proxy credential)",
       P.detect_page_state("<html><head></head><body></body></html>"), "transport_error")
    eq("state: ...but an empty body under a 403 is still the site refusing",
       P.detect_page_state("", status=403), "blocked")
    eq("state: a short page with no state is not a served page",
       P.detect_page_state("<html><body>hello</body></html>", status=200), "blocked")
    # The 2Captcha Scraper API answered 200 with a 137 KB prerendered page and
    # no state for two product URLs (2026-09-24). Big, 200, and not a product.
    eq("state: a large 200 with no state is empty, never product",
       P.detect_page_state("<html>" + "x" * 20000 + "</html>", status=200), "empty")


def test_extension_strip_is_load_bearing():
    """The Scraping Browser's OWN 403 page, as captured 2026-09-24, carries the
    auto-solve extension's hunter scripts, and they mention cf-turnstile —
    which IS in CAPTCHA_MARKERS. Without the strip the refusal reads as a
    captcha and goes to the paid solver."""
    html = fixture("blocked_403_scraping_browser.html")
    check("SB 403 fixture really carries the extension scripts", "chrome-extension://" in html)
    check("...and the injected text names cf-turnstile", "cf-turnstile" in html.lower())
    eq("with the strip it is a refusal", P.detect_page_state(html, status=403), "blocked")
    with mock.patch.object(P, "strip_extension_scripts", lambda t: t):
        eq("without the strip it would be misread as a captcha", P.detect_page_state(html), "captcha")


def test_sitekey_in_config_does_not_trigger_the_solver():
    import captcha_solver
    html = fixture("product_delaney.html")
    check("the fixture really carries the form's sitekey in its config",
          "6LcLh0EaAAAAAOQaeOFfqYnYj75R9o0CMqurqCdY" in html)
    check("...and no rendered widget is found on it", captcha_solver.detect_rendered_widget(html) is None)
    eq("...and the page classifies as a product, not a captcha",
       P.detect_page_state(html, status=200), "product")
    widget = '<div class="g-recaptcha" data-sitekey="6LcLh0EaAAAAAOQaeOFfqYnYj75R9o0CMqurqCdY"></div>'
    eq("a rendered checkbox is typed v2, not v3",
       captcha_solver.detect_rendered_widget(widget).kind, "recaptcha_v2")
    eq("an invisible widget is typed v2-invisible",
       captcha_solver.detect_rendered_widget(widget.replace("></div>", ' data-size="invisible"></div>')).kind,
       "recaptcha_v2_invisible")
    check("the solver entry point the bridge calls EXISTS",
          callable(getattr(captcha_solver, "solve_on_page", None)))

    class NoInject:
        name = "stub"
    with mock.patch.object(captcha_solver, "solve_recaptcha") as paid:
        result = captcha_solver.solve_on_page(NoInject(), widget, url="u", api_key="k")
    check("an engine that cannot inject is never charged", result is False and not paid.called)


# ---------------------------------------------------------------------------
# Product pages -> SKU rows
# ---------------------------------------------------------------------------

def test_simple_product_values():
    rows, facts = P.parse_product(fixture("product_delaney.html"),
                                  url="https://www.potterybarn.com/products/delaney-marble-end-table/")
    eq("delaney: 4 SKUs", len(rows), 4)
    eq("delaney: inline subsets", facts["subsets_source"], "inline")
    check("delaney: sku count closes", facts["sku_check"]["closes"], facts["sku_check"])
    by = {r.sku: r for r in rows}
    r = by.get("2235076")
    check("delaney: SKU 2235076 present", r is not None)
    if r:
        eq("delaney 2235076 price (selling)", r.price, 349.0)
        eq("delaney 2235076 original (regular)", r.original_price, 449.0)
        eq("delaney 2235076 discount computed", r.discount_pct, 22.27)
        eq("delaney 2235076 currency from the page", r.currency, "USD")
        eq("delaney 2235076 availability", r.availability, "ON_HAND")
        eq("delaney 2235076 options", r.options, {"Finish": "Bronze & Banswara Marble",
                                                 "Quantity": "Individual"})
        eq("delaney 2235076 title unescaped", r.title, 'Delaney 14" Marble End Table, Bronze')
        eq("delaney 2235076 product_id", r.product_id, "delaney-marble-end-table")
        eq("delaney 2235076 hierarchy", r.category_hierarchy, ["Furniture", "End & Side Tables"])
        eq("delaney 2235076 image", r.image_url,
           "https://assets.pbimgs.com/pbimgs/rk/images/dp/wcm/202629/0220/img68c.jpg")
        eq("delaney 2235076 price_source", r.price_source, "pdp-state")
    eq("delaney: the four real (selling, regular) pairs",
       sorted((r.price, r.original_price) for r in rows),
       [(349.0, 449.0), (349.0, 499.0), (698.0, 898.0), (698.0, 998.0)])
    back = [r for r in rows if r.availability == "BACK_ORDERED"]
    eq("delaney: two SKUs back-ordered, each with its date",
       sorted((r.sku, r.back_ordered_date) for r in back),
       [("4647188", "2026-11-23"), ("5641851", "2026-11-23")])


def test_guided_product_is_read_from_the_compressed_value():
    html = fixture("product_york_guided.html")
    details = P.product_details(P.initial_state(html))
    eq("york: inline subsets are EMPTY in the served page", details.get("subsets"), [])
    check("york: the compressed value is present", len(details["subsetsCompressedValue"]) > 100000)
    rows, facts = P.parse_product(html)
    eq("york: 1,367 SKUs decoded", len(rows), 1367)
    eq("york: 93 of them NLA", facts["sku_check"]["nla"], 93)
    eq("york: skuCount stated 1,274", facts["sku_check"]["sku_count_stated"], 1274)
    eq("york: displayable-or-not-NLA counts 1,274", facts["sku_check"]["counted"], 1274)
    check("york: the count closes", facts["sku_check"]["closes"])
    eq("york: source", facts["subsets_source"], "compressed")
    selling = [r.price for r in rows if r.availability != "NLA"]
    eq("york: min over non-NLA SKUs == the page's aggregate low", min(selling),
       facts["aggregate_low_selling"])
    eq("york: max over non-NLA SKUs == the page's aggregate high", max(selling),
       facts["aggregate_high_selling"])
    eq("york: every row carries the compressed price_source",
       {r.price_source for r in rows}, {"pdp-compressed"})
    eq("york: no duplicate SKU", len({r.sku for r in rows}), len(rows))
    check("york: every SKU has an availability", all(r.availability for r in rows))
    first = next(r for r in rows if r.sku == "1632")
    eq("york 1632 options",
       first.options.get("Furniture Size"), 'Sofa 81"')
    eq("york 1632 price", first.price, 2999.0)
    check("york 1632 width parsed as a number", first.width_in == 81.0, first.width_in)


def test_a_partial_decode_fails_the_count_check():
    html = fixture("product_york_guided.html")
    rows, facts = P.parse_product(html)
    details = P.product_details(P.initial_state(html))
    raw = [s for sub in P.subsets_of(details)[0] for s in sub["definitions"]["skus"].values()]
    check_result = P.sku_count_check(raw[:-10], details)
    check("10 SKUs short no longer closes", check_result["closes"] is False)
    check("the full list does close", facts["sku_check"]["closes"])


def test_sku_count_rule_counts_a_displayable_nla_sku():
    """Measured 2026-10-01 on `colton-object-white`: one SKU, NLA, still
    displayable, skuCount 1. "rows - NLA" said 0 and called a complete page
    incomplete."""
    sku = {"availability": {"displayable": True}, "inventory": {"availability": "NLA"}}
    gone = {"availability": {"displayable": False}, "inventory": {"availability": "NLA"}}
    live = {"availability": {"displayable": False}, "inventory": {"availability": "ON_HAND"}}
    eq("displayable NLA counts", P.counted_sku(sku), True)
    eq("non-displayable NLA does not", P.counted_sku(gone), False)
    eq("a live SKU counts even if not displayable", P.counted_sku(live), True)
    eq("colton's shape closes", P.sku_count_check([sku], {"skuCount": 1})["closes"], True)


def test_brotli_missing_is_loud_not_empty():
    html = fixture("product_york_guided.html")
    with mock.patch.object(P, "brotli", None):
        try:
            P.parse_product(html)
            raised = False
        except P.DecodeError:
            raised = True
    check("without brotli a guided page RAISES rather than returning 0 rows", raised)
    with mock.patch.object(P, "brotli", None):
        rows, _ = P.parse_product(fixture("product_delaney.html"))
    eq("...while a simple page still parses without it", len(rows), 4)


def test_state_scanner_is_string_aware():
    html = '<script>window.__INITIAL_STATE__={"a":"} { \\" }","b":{"c":1}};</script>'
    eq("braces and escaped quotes inside strings", P.initial_state(html), {"a": '} { " }', "b": {"c": 1}})
    eq("no state -> None", P.initial_state("<html></html>"), None)
    eq("truncated state -> None", P.initial_state('<script>window.__INITIAL_STATE__={"a":1'), None)


def test_ui_state_is_not_a_product_fact():
    state = {"product": {"isSidePanelDrawerOpen": True, "productDetails": {}}}
    eq("a productDetails with no groupId is not a product", P.product_details(state), None)


# ---------------------------------------------------------------------------
# Listing API -> Product rows
# ---------------------------------------------------------------------------

def test_listing_values():
    payload = json.loads(fixture("browse_sofa_p1.json"))
    rows = P.parse_browse_response(payload, currency="USD", category="furniture/sofa")
    eq("browse: 6 results in the trimmed fixture", len(rows), 6)
    eq("browse: total_num_results", P.browse_total(payload), 434)
    eq("browse: group", P.browse_group(payload),
       {"group_id": "sofa", "display_name": "Sofas", "count": 434, "parents": ["All", "Furniture"]})
    york = rows[0]
    eq("york row: sku is the product slug", york.sku, "york-slope-arm-deep-slipcovered-sofa-collection")
    eq("york row: not a sub-group", york.sub_group_id, None)
    eq("york row: product_id equals it", york.product_id, york.sku)
    eq("york row: leader_sku kept apart", york.leader_sku, "865462")
    check("york row: leader_sku never stands in for sku", york.leader_sku != york.sku)
    eq("york row: price is lowestPrice, in dollars", york.price, 1679.0)
    eq("york row: price_max is highestPrice", york.price_max, 4199.0)
    eq("york row: currency", york.currency, "USD")
    eq("york row: url", york.url,
       "https://www.potterybarn.com/products/york-slope-arm-deep-slipcovered-sofa-collection/")
    eq("york row: title unescaped", york.title, 'York Slope Arm Deep Seat Slipcovered Sofa (60"-108")')
    eq("york row: price_source", york.price_source, "constructor-browse")
    eq("york row: row_index", york.row_index, 0)
    check("no listing row has an original at or below its price",
          all(r.original_price is None or r.original_price > r.price for r in rows))


def test_sub_group_results():
    """15 of 144 results over three categories are a SLICE of a product."""
    import http_scraper
    payload = json.loads(fixture("browse_dining_benches_subgroups.json"))
    rows = P.parse_browse_response(payload, currency="USD")
    a, b, plain = rows
    eq("slice 1: sku is the slice's own id", a.sku, "aldon-dining-bench-SPAF-finish-russet-oak-wood-finish")
    eq("slice 1: product_id is the URL PATH's slug", a.product_id, "aldon-dining-bench")
    eq("slice 1: sub_group_id names the slice", a.sub_group_id, a.sku)
    eq("slice 2: the same product", b.product_id, "aldon-dining-bench")
    check("two slices, two distinct row keys", a.sku != b.sku)
    eq("a plain product has no sub_group_id", plain.sub_group_id, None)
    eq("a plain product: sku == product_id", plain.sku, plain.product_id)
    tmp = tempfile.mkdtemp()
    listing = os.path.join(tmp, "l.json")
    W.write_json(rows, listing)
    args = http_scraper.parse_args(["--from-listing", listing])
    eq("--from-listing fetches each product page ONCE, without ?subGroupId",
       http_scraper.targets_from_args(args),
       ["https://www.potterybarn.com/products/aldon-dining-bench/",
        "https://www.potterybarn.com/products/woodbury-fully-slipcovered-banquette/"])


def test_listing_matches_its_own_product_page():
    """Two reports of one fact: the API's range for York and York's PDP."""
    payload = json.loads(fixture("browse_sofa_p1.json"))
    york = P.parse_browse_response(payload, currency="USD")[0]
    _, facts = P.parse_product(fixture("product_york_guided.html"))
    eq("API lowestPrice == PDP aggregate lowSellingPrice", york.price, facts["aggregate_low_selling"])
    eq("API highestPrice == PDP aggregate highSellingPrice", york.price_max, facts["aggregate_high_selling"])


def test_currency_is_never_invented():
    payload = json.loads(fixture("browse_sofa_p1.json"))
    rows = P.parse_browse_response(payload, currency=None)
    check("no stated currency -> None on every row", all(r.currency is None for r in rows))
    row = P.product_from_result({"data": {"id": "x", "lowestPrice": None}}, currency="USD")
    eq("no price -> no currency either", row.currency, None)
    eq("the fallback key's currency is a MEASURED fact, recorded per key",
       P.KNOWN_KEY_CURRENCY, {P.FALLBACK_CONSTRUCTOR_KEY: "USD"})


def test_hostile_result_shapes():
    eq("a result with no data", P.product_from_result({"value": "x"}, currency="USD"), None)
    eq("a result with no id", P.product_from_result({"data": {"lowestPrice": 5}}, currency="USD"), None)
    eq("a non-dict result", P.product_from_result("x", currency="USD"), None)
    eq("an empty payload", P.parse_browse_response({}, currency="USD"), [])
    eq("a bool total is not a count", P.browse_total({"response": {"total_num_results": True}}), None)


def test_listing_context():
    eq("leaf context", P.listing_context(fixture("listing_sofa.html")),
       {"group_id": "sofa", "key": "key_w3v8XC1kGR9REv46", "currency": "USD"})
    eq("hub has no group id", P.listing_context(fixture("hub_furniture.html"))["group_id"], None)


# ---------------------------------------------------------------------------
# URLs and robots
# ---------------------------------------------------------------------------

def test_url_helpers():
    eq("slug", P.slug_from_url("https://www.potterybarn.com/products/delaney-marble-end-table/"),
       "delaney-marble-end-table")
    eq("a slug ending in digits is kept whole",
       P.slug_from_url("https://www.potterybarn.com/products/open-box-cline-swivel-counter-stool-14341192/"),
       "open-box-cline-swivel-counter-stool-14341192")
    eq("a category is not a product", P.slug_from_url("https://www.potterybarn.com/shop/furniture/sofa/"), None)
    eq("category label", P.category_from_url("https://www.potterybarn.com/shop/furniture/sofa/"),
       "furniture/sofa")
    eq("browse url", P.browse_url("sofa"), "https://ac.cnstrc.com/browse/group_id/sofa")
    ok, reason = P.supported_host("https://www.potterybarn.co.uk/products/x/")
    check("the UK store is refused WITH the reason", not ok and "separate storefront" in reason, reason)
    ok, reason = P.supported_host("https://example.com/")
    check("another host is refused", not ok and "not a www.potterybarn.com URL" in reason)


def test_robots_snapshot():
    base = "https://www.potterybarn.com"
    cases = {
        "/products/delaney-marble-end-table/": True,
        "/shop/furniture/sofa/": True,
        "/shop/furniture/sofa/?N=4294967": False,
        "/shop/a+b+c/": False,
        "/shop/apartment-sofas/": False,
        "/shop/furniture/apartment-furniture/": True,
        "/checkout/": False,
        "/products/x/quicklook": False,
        "/llms.txt": True,
    }
    for path, want in cases.items():
        eq("robots %s" % path, P.robots_allows(base + path), want)
    eq("the embedded snapshot IS robots.snapshot.txt",
       P.ROBOTS_SNAPSHOT_TEXT, open(os.path.join(HERE, "robots.snapshot.txt")).read())
    eq("an empty rule set fails CLOSED", P.robots_allows(base + "/products/x/", robots_text=""), False)


# ---------------------------------------------------------------------------
# Output contract
# ---------------------------------------------------------------------------

def test_schema_prefix_and_exit_codes():
    prefix = list(W.FAMILY_PREFIX)
    eq("Product carries the family prefix in order",
       [f.name for f in dataclasses.fields(W.Product)][:len(prefix)], prefix)
    eq("SkuRow carries the same prefix, byte-identical",
       [f.name for f in dataclasses.fields(W.SkuRow)][:len(prefix)], prefix)
    check("both carry product_id", "product_id" in {f.name for f in dataclasses.fields(W.Product)}
          and "product_id" in {f.name for f in dataclasses.fields(W.SkuRow)})
    eq("row class by mode", (W.ROW_CLASS_BY_MODE["category"], W.ROW_CLASS_BY_MODE["product"]),
       (W.Product, W.SkuRow))
    eq("exit codes", (W.EXIT_BLOCKED, W.EXIT_NO_PRODUCTS, W.EXIT_REMOTE_API_ERROR, W.EXIT_PARTIAL),
       (3, 4, 5, 6))
    removed = {"rating", "review_count", "description"}
    check("no always-null rating/review/description column",
          not removed & ({f.name for f in dataclasses.fields(W.Product)}
                         | {f.name for f in dataclasses.fields(W.SkuRow)}))


def _run(rows, **kw):
    tmp = tempfile.mkdtemp()
    out = os.path.join(tmp, "o")
    args = dict(blocked=False, stop_reason="completed", pages_requested=1,
                pages_completed=1, start_url="s", final_url="f", mode="category")
    args.update(kw)
    rc, _ = quiet(W.finish_run, rows, out, "both", False, **args)
    return rc, out


def test_finish_run_exit_codes():
    row = W.Product(sku="a", product_id="a")
    rc, out = _run([row])
    eq("complete -> 0", rc, 0)
    rc, out = _run([], blocked=True, stop_reason="blocked", pages_completed=0)
    eq("blocked, nothing -> 3", rc, 3)
    check("a blocked run writes no dataset", not os.path.exists(out + ".json"))
    check("...but always writes the attempt sidecar", os.path.exists(out + W.ATTEMPT_META_SUFFIX))
    rc, _ = _run([], stop_reason="transport_error", pages_completed=0, transport_error=True)
    eq("our plumbing failed, nothing -> 5, never 3", rc, 5)
    rc, _ = _run([], stop_reason="completed", pages_completed=0)
    eq("nothing found -> 4", rc, 4)
    rc, _ = _run([row], stop_reason="blocked", pages_requested=3)
    eq("some rows then stopped -> 6", rc, 6)
    rc, out = _run([W.SkuRow(sku="1", product_id="p", options={"A": "b | c"})], mode="product")
    meta = json.load(open(out + ".meta.json"))
    eq("sidecar records the mode", meta["mode"], "product")
    eq("sidecar records the row class", meta["row_class"], "SkuRow")
    header = open(out + ".csv").readline().strip().split(",")
    eq("SKU CSV header is SkuRow's fields", header, [f.name for f in dataclasses.fields(W.SkuRow)])
    csv_text = open(out + ".csv").read()
    check("a dict cell is JSON, so ' | ' inside a value cannot corrupt it",
          '"{""A"": ""b | c""}"' in csv_text, csv_text[-80:])


def test_empty_result_does_not_overwrite():
    tmp = tempfile.mkdtemp()
    out = os.path.join(tmp, "o")
    quiet(W.save, [W.Product(sku="a")], out, "json")
    before = open(out + ".json").read()
    rc, _ = quiet(W.save, [], out, "json")
    eq("zero rows -> 4", rc, 4)
    eq("...and yesterday's file is untouched", open(out + ".json").read(), before)
    quiet(W.save, [], out, "csv", allow_empty=True)
    eq("an empty CSV still has its header", open(out + ".csv").read().splitlines()[0].split(",")[0],
       "source")


def test_dedupe():
    seen = set()
    first = W.dedupe_by_sku([W.Product(sku="a"), W.Product(sku="b")], seen)
    second = W.dedupe_by_sku([W.Product(sku="b"), W.Product(sku=None), W.Product(sku="c")], seen)
    eq("page 2 keeps only new ids and the keyless row", [r.sku for r in second], [None, "c"])
    eq("page 1 intact", [r.sku for r in first], ["a", "b"])


def test_diff_runs_fails_closed_without_sidecars():
    """Audit, 2026-10-01: a Product file and a SkuRow file with no .meta.json
    were compared, '12 added, 24 removed', exit 0."""
    import diff_runs
    tmp = tempfile.mkdtemp()
    a, b = os.path.join(tmp, "a.json"), os.path.join(tmp, "b.json")
    json.dump(json.load(open(os.path.join(HERE, "sample_output.json"))), open(a, "w"))
    json.dump(json.load(open(os.path.join(HERE, "sample_skus.json"))), open(b, "w"))
    with mock.patch.object(sys, "argv", ["diff_runs.py", "--old", a, "--new", b]):
        rc, text = quiet(diff_runs.main)
    eq("no sidecars -> refused, exit 2", rc, 2)
    check("...and says why", "no readable .meta.json" in text)
    meta = {"status": "complete", "mode": "category", "source": "potterybarn.com",
            "schema_version": "x", "scope": {"group_id": "sofa", "currency": "USD"}}
    json.dump(meta, open(os.path.join(tmp, "a.meta.json"), "w"))
    json.dump(dict(meta, scope={"group_id": "dining-benches", "currency": "USD"}),
              open(os.path.join(tmp, "b.meta.json"), "w"))
    ok, text = quiet(diff_runs._check_comparable, argparse.Namespace(old=a, new=b))
    check("two different listing groups are refused", ok is False and "group_id" in text)
    json.dump(dict(meta, schema_version="y"), open(os.path.join(tmp, "b.meta.json"), "w"))
    ok, text = quiet(diff_runs._check_comparable, argparse.Namespace(old=a, new=b))
    check("two different row schemas are refused", ok is False and "row schemas" in text)


def test_diff_runs_refuses_mixed_modes():
    import diff_runs
    tmp = tempfile.mkdtemp()
    paths = []
    for name, mode in (("old", "category"), ("new", "product")):
        path = os.path.join(tmp, name + ".json")
        json.dump([], open(path, "w"))
        json.dump({"status": "complete", "mode": mode}, open(os.path.join(tmp, name + ".meta.json"), "w"))
        paths.append(path)
    ok, _ = quiet(diff_runs._check_comparable, argparse.Namespace(old=paths[0], new=paths[1]))
    check("a listing run and a SKU run are not compared", ok is False)
    result = diff_runs.diff_rows(
        [{"sku": "1", "availability": "ON_HAND", "price": 5}],
        [{"sku": "1", "availability": "BACK_ORDERED", "price": 5}],
        diff_runs.TRACKED_FIELDS_BY_MODE["product"])
    eq("a SKU going on back-order is a change", len(result["changed"]), 1)


# ---------------------------------------------------------------------------
# Listing API client
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, status, payload, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _browse_payload(ids, total):
    return {"response": {"total_num_results": total, "groups": [],
                         "results": [{"data": {"id": i, "lowestPrice": 10, "highestPrice": 20}}
                                     for i in ids]}}


class _FakeSession:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def get(self, url, params=None, **kw):
        self.calls.append(params["page"])
        return self.pages[params["page"] - 1] if params["page"] <= len(self.pages) \
            else _Resp(200, _browse_payload([], 3))


def _api_args(**kw):
    import api_scraper
    args = api_scraper.parse_args(["--group-id", "g", "--delay", "0", "--retry-delay", "0"])
    for k, v in kw.items():
        setattr(args, k, v)
    return args


def test_api_classifier_and_rate_limit():
    import api_scraper
    eq("429 -> rate_limited", api_scraper.classify_api(429, None, None), "rate_limited")
    eq("503 -> our problem, not a block", api_scraper.classify_api(503, None, None), "transport_error")
    eq("no status -> transport_error", api_scraper.classify_api(None, None, "boom"), "transport_error")
    # This used to pin "empty", and `empty` on a later page let the run end as
    # complete with exit 0. A 200 that is not the browse shape is a failed
    # page; any other 4xx is the API refusing the request.
    eq("200 without a response -> unexpected_response",
       api_scraper.classify_api(200, {"x": 1}, None), "unexpected_response")
    eq("200 that is not JSON -> unexpected_response",
       api_scraper.classify_api(200, None, None), "unexpected_response")
    eq("400 -> rejected, not empty and not blocked", api_scraper.classify_api(400, None, None), "rejected")
    import page_flow
    for state in ("rejected", "unexpected_response"):
        check("%s is in the state policy: not retried, not blocked" % state,
              state in page_flow.STATE_POLICY and not page_flow.should_retry(state)
              and not page_flow.counts_as_blocked(state))
    eq("200 with a response -> api", api_scraper.classify_api(200, {"response": {}}, None), "api")
    eq("plenty left -> no pause", api_scraper.rate_limit_pause({"x-ratelimit-remaining": "150"}), 0.0)
    eq("low -> a slower pace", api_scraper.rate_limit_pause(
        {"x-ratelimit-remaining": "3", "x-ratelimit-reset": "1030"}, now=1000.0),
       api_scraper.RATE_LIMIT_LOW_PACE)
    eq("zero is NOT a wait-for-reset: the API kept answering 200 past zero",
       api_scraper.rate_limit_pause(
           {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "99999"}, now=1000.0),
       api_scraper.RATE_LIMIT_LOW_PACE)


def test_api_pagination_terminates_on_data():
    import api_scraper
    pages = [_Resp(200, _browse_payload(["a", "b"], 3)), _Resp(200, _browse_payload(["c"], 3)),
             _Resp(200, _browse_payload(["c"], 3))]
    fake = _FakeSession(pages)
    with mock.patch.object(api_scraper.requests, "Session", lambda: fake):
        (rows, facts), _ = quiet(api_scraper.scrape, _api_args(all_pages=True))
    eq("three distinct products", [r.sku for r in rows], ["a", "b", "c"])
    eq("stopped on the page that added nothing new", fake.calls, [1, 2, 3])
    check("arithmetic checked after the run", facts.get("arithmetic_closes") is True, facts)
    # A total that says "more" must NOT keep the run going past an empty page.
    fake = _FakeSession([_Resp(200, _browse_payload(["a"], 999))])
    with mock.patch.object(api_scraper.requests, "Session", lambda: fake):
        (rows, facts), _ = quiet(api_scraper.scrape, _api_args(all_pages=True))
    eq("total_num_results never extends a sweep past an empty page: one sweep "
       "plus one recovery sweep, two calls each", fake.calls, [1, 2, 1, 2])
    check("...and the mismatch is recorded, not hidden", facts.get("arithmetic_closes") is False)
    eq("...and the run is not called complete",
       api_scraper._stop_reason(_api_args(all_pages=True), facts), "listing_incomplete")


class _SortingSession:
    """Relevance order repeats 'b' and never returns 'd'; price order is whole."""

    def __init__(self):
        self.calls = []

    def get(self, url, params=None, **kw):
        self.calls.append((params.get("sort_by"), params["page"]))
        if params.get("sort_by") == "lowestPrice":
            pages = [["d", "c"], ["b", "a"]]
        else:
            pages = [["a", "b"], ["b", "c"]]
        ids = pages[params["page"] - 1] if params["page"] <= len(pages) else []
        return _Resp(200, _browse_payload(ids, 4))


def test_api_recovers_what_an_unstable_order_skipped():
    """Measured 2026-09-24: one sweep of `sofa` returned 434 results but only
    415 distinct products, so 19 were never returned."""
    import api_scraper
    fake = _SortingSession()
    with mock.patch.object(api_scraper.requests, "Session", lambda: fake):
        (rows, facts), _ = quiet(api_scraper.scrape, _api_args(all_pages=True))
    eq("the second, price-sorted sweep recovered the missing product",
       sorted(r.sku for r in rows), ["a", "b", "c", "d"])
    eq("recorded in the sidecar", facts["second_sweep_recovered"], 1)
    check("the recovery sweep ran past pages holding only known products",
          ("lowestPrice", 2) in fake.calls)
    eq("the arithmetic now closes", facts["arithmetic_closes"], True)

    class StillShort(_SortingSession):
        def get(self, url, params=None, **kw):
            self.calls.append((params.get("sort_by"), params["page"]))
            ids = [["a", "b"], ["b", "c"]][params["page"] - 1] if params["page"] <= 2 else []
            return _Resp(200, _browse_payload(ids, 4))
    with mock.patch.object(api_scraper.requests, "Session", lambda: StillShort()):
        (rows, facts), _ = quiet(api_scraper.scrape, _api_args(all_pages=True))
    eq("a listing KNOWN to be short is not complete",
       api_scraper._stop_reason(_api_args(all_pages=True), facts), "listing_incomplete")


def test_a_capped_listing_is_never_complete():
    """Audit, 2026-10-01: --all-pages --max-products 10 wrote 10 of 433 as
    `complete`, and still ran the recovery sweep."""
    import api_scraper
    fake = _FakeSession([_Resp(200, _browse_payload(["a", "b", "c"], 433))])
    with mock.patch.object(api_scraper.requests, "Session", lambda: fake):
        (rows, facts), _ = quiet(api_scraper.scrape, _api_args(all_pages=True, max_products=2))
    eq("capped at 2", [r.sku for r in rows], ["a", "b"])
    eq("no recovery sweep after a deliberate cap", fake.calls, [1])
    eq("stop reason", api_scraper._stop_reason(_api_args(all_pages=True, max_products=2), facts),
       "max_products_reached")
    check("...which is not a complete stop reason",
          "max_products_reached" not in W.COMPLETE_STOP_REASONS)
    tmp = tempfile.mkdtemp()
    with mock.patch.object(api_scraper.requests, "Session",
                           lambda: _FakeSession([_Resp(200, _browse_payload(["a", "b", "c"], 433))])):
        rc, _ = quiet(api_scraper.main, ["--group-id", "g", "--all-pages", "--max-products", "2",
                                         "--delay", "0", "--out", tmp + "/o"])
    meta = json.load(open(tmp + "/o.meta.json"))
    eq("a capped run is partial, exit 6", (rc, meta["status"]), (6, "partial"))
    eq("...and its scope says it is not the full catalog",
       (meta["scope"]["max_products"], meta["scope"]["is_full_catalog"]), (2, False))


def test_a_sku_count_mismatch_is_not_complete():
    import http_scraper
    html = fixture("product_delaney.html").replace('"skuCount":4', '"skuCount":5')
    check("fixture edited", '"skuCount":5' in html)

    class S:
        def get(self, url, **kw):
            return http_scraper._Response(200, html, url)
    tmp = tempfile.mkdtemp()
    url = "https://www.potterybarn.com/products/delaney-marble-end-table/"
    with mock.patch.object(http_scraper, "build_session", lambda *a, **k: S()):
        rc, _ = quiet(http_scraper.main, ["--url", url, "--out", tmp + "/a", "--format", "json"])
        meta = json.load(open(tmp + "/a.meta.json"))
        eq("4 read, 5 stated -> partial, exit 6", (rc, meta["status"], meta["stop_reason"]),
           (6, "partial", "sku_count_mismatch"))
        eq("...the rows are still kept", meta["products"], 4)
        rc, _ = quiet(http_scraper.main, ["--url", url, "--out", tmp + "/b", "--format", "json",
                                          "--accept-count-mismatch"])
    eq("--accept-count-mismatch -> complete", rc, 0)


def test_a_partial_listing_is_not_compared_with_the_total():
    """Canary, 2026-09-26: --pages 3, one product repeated on page 2, 71 rows,
    and the first version warned 'collected 71 products but the API reports
    434' about a listing nobody had asked for in full."""
    import api_scraper
    pages = [_Resp(200, _browse_payload(["a", "b"], 434)), _Resp(200, _browse_payload(["b", "c"], 434))]
    fake = _FakeSession(pages)
    with mock.patch.object(api_scraper.requests, "Session", lambda: fake):
        (rows, facts), text = quiet(api_scraper.scrape, _api_args(pages=2))
    eq("three distinct products kept", [r.sku for r in rows], ["a", "b", "c"])
    eq("four results seen, one of them a repeat", (facts["results_seen"], facts["repeated_results"]), (4, 1))
    check("no arithmetic against the total on a partial listing", "arithmetic_closes" not in facts)
    check("no claim that products are missing from the category", "API reports" not in text)
    check("the repeat is reported", "repeated a product" in text)
    eq("still a complete run of what was asked", api_scraper._stop_reason(_api_args(pages=2), facts), "completed")
    eq("the listing was not read to its end", facts["listing_exhausted"], False)


def test_api_429_is_a_refusal_not_an_empty_listing():
    import api_scraper
    fake = _FakeSession([_Resp(429, None)] * 5)
    with mock.patch.object(api_scraper.requests, "Session", lambda: fake), \
            mock.patch.object(api_scraper.time, "sleep", lambda s: None):
        (rows, facts), _ = quiet(api_scraper.scrape, _api_args())
    check("429 marks the run blocked", facts["blocked"] and not facts["transport_error"])
    eq("retried, bounded", len(fake.calls), 3)
    eq("stop reason", api_scraper._stop_reason(_api_args(), facts), "blocked")


def test_api_key_never_printed():
    import api_scraper
    eq("the key is redacted from free text",
       api_scraper._redact("GET https://ac.cnstrc.com/x?key=key_abc123&page=1", "key_abc123"),
       "GET https://ac.cnstrc.com/x?key=key_***&page=1")


def test_url_guess_is_labelled():
    import api_scraper
    args = _api_args(group_id=None, url="https://www.potterybarn.com/shop/furniture/sofa/")
    args.proxy = None
    args.proxy_file = None
    (ctx), text = quiet(api_scraper.resolve_listing, args, lambda m: None)
    eq("guessed group id", ctx["group_id"], "sofa")
    eq("...and labelled as a guess", ctx["group_id_source"], "url-guess")
    check("...and said out loud", "guessing" in text)
    eq("fallback key labelled", ctx["key_source"], "fallback")
    eq("its currency comes from the measured key table", ctx["currency_source"], "known-key")


# ---------------------------------------------------------------------------
# The HTTP transport
# ---------------------------------------------------------------------------

def _completed(stdout, rc=0, stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


def test_curl_keeps_the_proxy_off_argv():
    import http_scraper
    seen = {}

    def fake_run(command, input=None, **kw):
        seen["argv"], seen["stdin"] = command, input
        return _completed("<html></html>\n200 100 0 200 13 https://www.potterybarn.com/ ")
    with mock.patch.object(http_scraper.subprocess, "run", fake_run):
        http_scraper.CurlSession("http://user1234:pass5678@gw.example:1").get(
            "https://www.potterybarn.com/")
    check("no password in argv", not any("pass5678" in a for a in seen["argv"]))
    check("the proxy went in on stdin", "pass5678" in seen["stdin"])
    check("--config - is used", "--config" in seen["argv"] and "-" in seen["argv"])
    check("curl does NOT follow redirects itself", "--location" not in seen["argv"])
    check("the measured header set is sent", any(a.startswith("sec-fetch-mode: navigate")
                                                 for a in seen["argv"]))


def test_curl_never_follows_a_redirect_off_the_store():
    import http_scraper
    calls = []

    def fake_run(command, input=None, **kw):
        calls.append(command[-1])
        return _completed("\n302 100 0 200 0 %s https://www.potterybarn.co.uk/" % command[-1])
    with mock.patch.object(http_scraper.subprocess, "run", fake_run):
        response = http_scraper.CurlSession(None).get("https://www.potterybarn.com/robots.txt")
    eq("one request, the UK store never fetched", len(calls), 1)
    eq("the redirect target is reported", response.url, "https://www.potterybarn.co.uk/")
    eq("...and classifies as a refusal", P.detect_page_state(response.text, status=response.status_code,
                                                             url=response.url), "geo_redirect")
    calls.clear()
    replies = iter(["\n301 100 0 200 0 https://www.potterybarn.com/shop/furniture/sofas/ https://www.potterybarn.com/shop/furniture/",
                    "<html></html>\n200 100 0 200 13 https://www.potterybarn.com/shop/furniture/ "])
    with mock.patch.object(http_scraper.subprocess, "run", lambda c, input=None, **k: (calls.append(c[-1]), _completed(next(replies)))[1]):
        response = http_scraper.CurlSession(None).get("https://www.potterybarn.com/shop/furniture/sofas/")
    eq("an on-store redirect IS followed, and the landing URL kept",
       (len(calls), response.url), (2, "https://www.potterybarn.com/shop/furniture/"))


def test_a_proxy_407_is_not_a_site_block():
    import http_scraper
    with mock.patch.object(http_scraper.subprocess, "run",
                           lambda c, input=None, **k: _completed("", rc=56, stderr="CONNECT tunnel failed, response 407")):
        try:
            http_scraper.CurlSession("http://a:b@h:1").get("https://www.potterybarn.com/")
            kind = None
        except http_scraper.ProxyAuthError:
            kind = "proxy"
    eq("407 raises ProxyAuthError", kind, "proxy")
    tmp = tempfile.mkdtemp()
    out = os.path.join(tmp, "run")
    with mock.patch.object(http_scraper, "scrape", side_effect=http_scraper.ProxyAuthError("407")):
        rc, _ = quiet(http_scraper.main, ["--url", "https://www.potterybarn.com/products/x/",
                                          "--out", out])
    eq("...and the run exits 5, not 3", rc, 5)
    # The canary reads the attempt sidecar; a 407 run without one crashed it
    # with FileNotFoundError and no annotation (2026-10-20).
    attempt = out + W.ATTEMPT_META_SUFFIX
    meta = json.load(open(attempt)) if os.path.exists(attempt) else {}
    eq("...and records the 407 in the attempt sidecar",
       (meta.get("status"), meta.get("stop_reason"), meta.get("start_url"), meta.get("data_updated")),
       ("failed", "proxy_auth_failed", "https://www.potterybarn.com/products/x/", False))
    eq("...without writing data or the dataset sidecar",
       sorted(os.listdir(tmp)), ["run" + W.ATTEMPT_META_SUFFIX])
    import api_scraper
    out = os.path.join(tmp, "listing")
    with mock.patch.object(api_scraper, "scrape", side_effect=http_scraper.ProxyAuthError("407")):
        rc, _ = quiet(api_scraper.main, ["--group-id", "g", "--out", out])
    attempt = out + W.ATTEMPT_META_SUFFIX
    meta = json.load(open(attempt)) if os.path.exists(attempt) else {}
    eq("api_scraper: a 407 exits 5 and records it in the attempt sidecar",
       (rc, meta.get("status"), meta.get("stop_reason")), (5, "failed", "proxy_auth_failed"))


def test_fetch_rotates_on_a_refusal_not_on_a_timeout():
    import http_scraper

    class S:
        def __init__(self, answers):
            self.answers = answers

        def get(self, url, **kw):
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
    refused = http_scraper._Response(403, fixture("blocked_403_1326.html"), "https://www.potterybarn.com/p")
    good = http_scraper._Response(200, fixture("product_delaney.html"), "https://www.potterybarn.com/p")
    rotations = []
    second = S([good])
    result, used = http_scraper.fetch(S([refused]), "u", 5, retries=2, retry_delay=0,
                                      rotate=lambda: (rotations.append(1), (second, "exit2"))[1])
    eq("a 403 rotated once and then succeeded", (len(rotations), result.state, used is second),
       (1, "product", True))
    rotations.clear()
    result, _ = http_scraper.fetch(S([RuntimeError("timed out"), good]), "u", 5, retries=2,
                                   retry_delay=0, rotate=lambda: rotations.append(1))
    eq("a timeout retried the SAME exit", (len(rotations), result.state), (0, "product"))


def test_fetch_does_not_rotate_after_its_last_attempt():
    """A rotation after the final attempt minted an exit that never sent a
    request, and the sidecar's `exit` then named THAT exit as the one that
    was refused (measured 2026-11-24: retries=2 sent 3 requests, minted 3
    sessions, and `exit` pointed at the third, unused one)."""
    import http_scraper

    refused = http_scraper._Response(403, fixture("blocked_403_1326.html"), "https://www.potterybarn.com/p")
    used, minted = [], []

    class S:
        def __init__(self, name):
            self.name = name

        def get(self, url, **kw):
            used.append(self.name)
            return refused

    def rotate():
        minted.append("exit%d" % (len(minted) + 1))
        return S(minted[-1]), minted[-1]

    result, session = http_scraper.fetch(S("exit0"), "u", 5, retries=2, retry_delay=0,
                                         rotate=rotate)
    eq("3 attempts went out on 3 exits", used, ["exit0", "exit1", "exit2"])
    eq("...and only 2 rotations were made, none after the last attempt", minted, ["exit1", "exit2"])
    eq("...the result names the exit that was actually refused",
       (result.state, result.exit_used, session.name), ("blocked", "exit2", "exit2"))


def test_proxy_rotate_per_page_takes_a_fresh_exit_per_product():
    """`--proxy-rotate per-page` was accepted by all three CLIs and read by
    nothing (`ProxyPool.rotates_per_page()` had no caller). Found 2026-11-26
    after a 48-product batch (run `746c97ee08e5`) spent the run-wide
    --proxy-block-retries budget by product 10 and fetched products 11-48
    from the refused exit. Live 2026-11-26 20:10 (run `32d49c199a14`):
    15 products, 15 distinct sessions — the mechanism works; the site was
    refusing every exit that evening, so it bought no rows."""
    import http_scraper as H
    import api_scraper
    import browser_bridge
    import proxy_pool

    good = fixture("product_delaney.html")
    built = []

    class S:
        def get(self, url, **kw):
            return H._Response(200, good, url)

    def fake_build(proxy, *a, **k):
        built.append(proxy)
        return S()
    gateway = "http://user:pass@na.proxy.2captcha.com:2334"
    urls = ["https://www.potterybarn.com/products/delaney-marble-end-table-%d/" % i
            for i in range(3)]
    argv = sum((["--url", u] for u in urls), []) + ["--proxy", gateway, "--delay", "0"]
    tmp = tempfile.mkdtemp()
    with mock.patch.object(H, "build_session", fake_build), \
            mock.patch.object(H, "announce_curl", lambda s: None):
        (rows, facts), _ = quiet(H.scrape, H.parse_args(argv + ["--proxy-rotate", "per-page",
                                                                "--out", tmp + "/a"]))
    eq("per-page on a gateway: one session per product", len(built), 3)
    eq("...each one a different session", len(set(built)), 3)
    eq("...counted apart from the refusal budget",
       (facts.get("page_rotations"), facts["rotations"]), (2, 0))
    check("...and the credential never reaches the facts",
          "pass" not in json.dumps(facts))
    built.clear()
    with mock.patch.object(H, "build_session", fake_build), \
            mock.patch.object(H, "announce_curl", lambda s: None):
        (rows, facts), _ = quiet(H.scrape, H.parse_args(argv + ["--out", tmp + "/b"]))
    eq("per-run (the default) keeps one exit for the run", len(built), 1)
    check("...and reports no per-page rotations", "page_rotations" not in facts)

    built.clear()
    plain = "http://user:pass@203.0.113.7:8080"
    argv = sum((["--url", u] for u in urls[:2]), []) + ["--proxy", plain, "--delay", "0",
                                                         "--proxy-rotate", "per-page"]
    with mock.patch.object(H, "build_session", fake_build), \
            mock.patch.object(H, "announce_curl", lambda s: None):
        (rows, facts), text = quiet(H.scrape, H.parse_args(argv + ["--out", tmp + "/c"]))
    eq("one plain exit: nothing to rotate to, one session", len(built), 1)
    check("...and that is said out loud, not silent", "nothing to rotate to" in text)

    args = argparse.Namespace(proxy=gateway, proxy_file=None, proxy_rotate="per-page",
                              proxy_sessions=None, proxy_shuffle=False)
    check("a single --proxy keeps the mode it was given",
          proxy_pool.from_args(args).rotates_per_page())

    def refused(fn, *a):
        try:
            quiet(fn, *a)
        except SystemExit as exc:
            return exc.code
        return None
    eq("api_scraper refuses per-page with exit 2 instead of ignoring it",
       refused(api_scraper.parse_args, ["--group-id", "g", "--proxy-rotate", "per-page"]), 2)
    eq("the browser engines refuse per-page with exit 2 instead of ignoring it",
       refused(browser_bridge.parse_args, browser_bridge.build_parser("t"),
               ["--url", urls[0], "--proxy-rotate", "per-page"]), 2)


def test_an_empty_product_page_names_the_likely_cause():
    """A made-up slug over the Scraping Browser came back HTTP 200 with no
    product state (2026-11-26, run `8481328e15a9`) and exited 5 with nothing
    pointing at the URL. Exit 5 stays; the message now names the cause."""
    import http_scraper as H
    served = "<html><head><title>Pottery Barn</title></head><body>%s</body></html>" % ("x" * 9000)
    eq("fixture classifies as empty", P.detect_page_state(served, status=200), "empty")

    class S:
        def get(self, url, **kw):
            return H._Response(200, served, url)
    tmp = tempfile.mkdtemp()
    with mock.patch.object(H, "build_session", lambda *a, **k: S()):
        rc, text = quiet(H.main, ["--url", "https://www.potterybarn.com/products/xyz-nope/",
                                  "--out", tmp + "/a"])
    eq("an empty product page still exits 5", rc, 5)
    check("...and the message points at the URL", "check the URL is a live product" in text)


def test_curl_tls_backend_is_read_and_a_refused_one_warned():
    """Measured 2026-11-24 on macOS, same exits, same headers: /usr/bin/curl
    (LibreSSL) got the 403 page on 6 of 6 exits, Homebrew curl (OpenSSL) got
    the product page. Both lines below are verbatim `curl --version` output."""
    import http_scraper as H
    system = ("curl 8.7.1 (x86_64-apple-darwin26.0) libcurl/8.7.1 (SecureTransport) "
              "LibreSSL/3.3.6 zlib/1.2.12 nghttp2/1.69.0")
    brew = ("curl 8.0.1 (x86_64-apple-darwin22.3.0) libcurl/8.0.1 (SecureTransport) "
            "OpenSSL/1.1.1t zlib/1.2.12 brotli/1.0.9 zstd/1.5.5 libidn2/2.3.4 "
            "libssh2/1.10.0 nghttp2/1.52.0 librtmp/2.3")
    linux = "curl 8.5.0 (x86_64-pc-linux-gnu) libcurl/8.5.0 OpenSSL/3.0.13 zlib/1.3"
    eq("system curl: the DEFAULT backend is LibreSSL, not the parenthesised one",
       H.parse_curl_version(system), {"version": "8.7.1", "tls": "LibreSSL/3.3.6"})
    eq("Homebrew curl: OpenSSL", H.parse_curl_version(brew)["tls"], "OpenSSL/1.1.1t")
    eq("Linux curl: OpenSSL", H.parse_curl_version(linux)["tls"], "OpenSSL/3.0.13")
    eq("garbage parses to nothing, never raises", H.parse_curl_version(""),
       {"version": None, "tls": None})
    check("LibreSSL is warned about", H.tls_warning({"path": "/usr/bin/curl",
                                                     "tls": "LibreSSL/3.3.6"}) is not None)
    check("...and the warning names the fix", "POTTERYBARN_CURL" in H.tls_warning(
        {"path": "/usr/bin/curl", "tls": "LibreSSL/3.3.6"}))
    check("a bare SecureTransport default is warned about too",
          H.tls_warning({"path": "c", "tls": "SecureTransport"}) is not None)
    check("OpenSSL is not", H.tls_warning({"path": "c", "tls": "OpenSSL/3.0.13"}) is None)
    check("an unreadable version is not (unmeasured, so no claim)",
          H.tls_warning({"path": "c", "tls": None}) is None)


def test_curl_path_reaches_the_command_line_and_a_bad_one_is_usage():
    import http_scraper as H
    seen = []

    def fake_run(command, **kw):
        seen.append(command[0])
        return mock.Mock(returncode=0, stdout="<html></html>\n200 0 0 0 0 https://www.potterybarn.com/ ",
                         stderr="")
    session = H.build_session(None, "curl", sys.executable)  # any real executable
    with mock.patch.object(H.subprocess, "run", fake_run):
        session.get("https://www.potterybarn.com/")
    check("--curl-path is the binary that runs",
          len(seen) == 1 and os.path.samefile(seen[0], sys.executable))
    try:
        H.build_session(None, "curl", "/nonexistent/curl")
        raised = None
    except SystemExit as exc:
        raised = type(exc)
    eq("a missing --curl-path is UsageError (exit 2), not a crash", raised,
       H.output_writer.UsageError)
    args = H.parse_args(["--url", "https://www.potterybarn.com/products/x/",
                         "--curl-path", "/x/curl"])
    eq("http_scraper takes --curl-path", args.curl_path, "/x/curl")
    import api_scraper
    eq("...and so does api_scraper, which reads the category page through curl",
       api_scraper.parse_args(["--group-id", "sofa", "--curl-path", "/x/curl"]).curl_path,
       "/x/curl")
    check("POTTERYBARN_CURL fills --curl-path",
          __import__("env_config").ENV_KEYS["POTTERYBARN_CURL"] == "curl_path")


def test_sidecar_records_which_curl_ran():
    import http_scraper as H
    session = H.CurlSession(None, "/opt/x/curl")
    with mock.patch.object(H, "curl_info", return_value={"path": "/opt/x/curl",
                                                         "version": "8.7.1",
                                                         "tls": "LibreSSL/3.3.6"}):
        err = io.StringIO()
        with redirect_stderr(err):
            facts = H.announce_curl(session)
    eq("the sidecar gets path, version and TLS", facts,
       {"path": "/opt/x/curl", "version": "8.7.1", "tls": "LibreSSL/3.3.6"})
    check("...and a refused stack is said out loud, not only with --verbose",
          "LibreSSL" in err.getvalue())
    eq("the requests client records no curl", H.announce_curl(object()), None)


def test_default_client_is_the_measured_one():
    import http_scraper
    with mock.patch.object(http_scraper, "CURL_AVAILABLE", True):
        eq("curl where present", http_scraper.default_http_client(), "curl")
    with mock.patch.object(http_scraper, "CURL_AVAILABLE", False):
        eq("requests only when curl is absent", http_scraper.default_http_client(), "requests")


def test_bad_usage_exits_2_not_1():
    """`raise SystemExit("refusing ...")` exits 1, the CRASH code (measured
    2026-10-01 on a potterybarn.co.uk URL). Every refusal of a URL is 2."""
    import api_scraper
    import browser_bridge
    import http_scraper
    cases = [
        ("http_scraper, UK store", lambda: http_scraper.main(["--url", "https://www.potterybarn.co.uk/products/x/"])),
        ("http_scraper, a category", lambda: http_scraper.main(["--url", "https://www.potterybarn.com/shop/furniture/sofa/"])),
        ("api_scraper, a product URL", lambda: api_scraper.main(["--url", "https://www.potterybarn.com/products/x/"])),
        ("api_scraper, nothing to fetch", lambda: api_scraper.main([])),
        ("bridge, UK store", lambda: browser_bridge.run(
            _bridge_args(["--url", "https://www.potterybarn.co.uk/products/x/"]), StubDriver([]))),
        ("bridge, a department hub", lambda: browser_bridge.run(
            _bridge_args(["--mode", "category", "--url", "https://www.potterybarn.com/shop/furniture/"]),
            StubDriver([]))),
    ]
    for name, call in cases:
        try:
            _, _ = quiet(call)
            code = 0
        except SystemExit as exc:
            code = exc.code
        eq("%s -> exit 2" % name, code, 2)


def test_a_department_url_is_never_guessed_into_a_broad_group():
    """--no-page on /shop/furniture/ guessed `furniture`: 8,278 results headed
    by a curtain rod, reported as a complete listing (2026-10-01)."""
    import api_scraper
    eq("department path", P.is_department_path("https://www.potterybarn.com/shop/furniture/"), True)
    eq("leaf path", P.is_department_path("https://www.potterybarn.com/shop/furniture/sofa/"), False)
    rc, _ = quiet(api_scraper.main, ["--url", "https://www.potterybarn.com/shop/furniture/", "--no-page"])
    eq("api_scraper on a department URL with no page read -> exit 4 (hub)", rc, 4)


def test_http_scraper_refuses_what_it_should():
    import http_scraper
    eq("a category URL is refused, pointing at api_scraper",
       "api_scraper.py" in (http_scraper.validate_target("https://www.potterybarn.com/shop/furniture/sofa/") or ""), True)
    # `Disallow: */apartment-` reaches product slugs too.
    check("a robots-disallowed product URL is refused",
          "robots" in (http_scraper.validate_target("https://www.potterybarn.com/products/apartment-sofa/") or "x"))
    eq("a product page is accepted",
       http_scraper.validate_target("https://www.potterybarn.com/products/delaney-marble-end-table/"), None)


def test_http_scraper_end_to_end_with_a_decode_failure():
    """A guided page that cannot be decoded is a failed page, not 0 rows of success."""
    import http_scraper
    york = http_scraper._Response(200, fixture("product_york_guided.html"),
                                  "https://www.potterybarn.com/products/york/")
    delaney = http_scraper._Response(200, fixture("product_delaney.html"),
                                     "https://www.potterybarn.com/products/delaney/")

    class S:
        answers = [york, delaney]

        def get(self, url, **kw):
            return self.answers.pop(0)
    tmp = tempfile.mkdtemp()
    with mock.patch.object(http_scraper, "build_session", lambda *a, **k: S()), \
            mock.patch.object(P, "brotli", None):
        rc, _ = quiet(http_scraper.main, [
            "--url", "https://www.potterybarn.com/products/york/",
            "--url", "https://www.potterybarn.com/products/delaney/",
            "--delay", "0", "--out", os.path.join(tmp, "o"), "--format", "json"])
    meta = json.load(open(os.path.join(tmp, "o.meta.json")))
    eq("partial, exit 6", (rc, meta["status"], meta["pages_failed"]), (6, "partial", [1]))
    eq("the simple page's 4 SKUs were kept", meta["products"], 4)


# ---------------------------------------------------------------------------
# Browser bridge, with a stub driver
# ---------------------------------------------------------------------------

class StubDriver:
    name = "stub"

    def __init__(self, documents, statuses=None, fail=None):
        self.documents = list(documents)
        self.statuses = list(statuses or [200] * len(documents))
        self.current = ""
        self.fail = fail
        self.over_cdp = True
        self.started = self.stopped = 0

    def start(self):
        self.started += 1

    def navigate(self, url):
        if self.fail:
            raise self.fail
        self.current = self.documents.pop(0)
        return self.statuses.pop(0)

    def content(self):
        return self.current

    def sleep(self, ms):
        pass

    def stop(self):
        self.stopped += 1


def _bridge_args(argv):
    import browser_bridge
    return browser_bridge.parse_args(browser_bridge.build_parser("t"), argv)


def test_bridge_product_and_refusal():
    import browser_bridge
    tmp = tempfile.mkdtemp()
    url = "https://www.potterybarn.com/products/delaney-marble-end-table/"
    driver = StubDriver([fixture("product_delaney.html")])
    rc, _ = quiet(browser_bridge.run, _bridge_args(["--url", url, "--out", tmp + "/a"]), driver)
    eq("a product page -> exit 0, 4 SKUs", (rc, json.load(open(tmp + "/a.meta.json"))["products"]), (0, 4))
    eq("started once, stopped once", (driver.started, driver.stopped), (1, 1))
    driver = StubDriver([fixture("blocked_403_scraping_browser.html")], [403])
    rc, _ = quiet(browser_bridge.run, _bridge_args(["--url", url, "--out", tmp + "/b"]), driver)
    eq("the branded 403 over CDP -> exit 3", rc, 3)
    driver = StubDriver([], fail=TimeoutError("Page.goto: Timeout 45000ms exceeded"))
    rc, _ = quiet(browser_bridge.run, _bridge_args(["--url", url, "--out", tmp + "/c"]), driver)
    eq("a navigation timeout -> exit 5, not 3", rc, 5)
    driver = StubDriver(["<html><head></head><body></body></html>"], [None])
    rc, _ = quiet(browser_bridge.run, _bridge_args(["--url", url, "--out", tmp + "/d"]), driver)
    eq("an empty document (the proxy refused) -> exit 5, not 3", rc, 5)
    eq("...and the connection is still closed", driver.stopped, 1)


class HydratedDriver(StubDriver):
    """What the Scraping Browser really showed on 2026-10-01: a served body
    that IS the product page, and a DOM from which the state <script> is gone."""

    def __init__(self, body, live_state=None, with_body=True):
        super().__init__(["<html><head><title>Delaney</title></head><body><div id=app>"
                          + "x" * 9000 + "</div></body></html>"])
        self._body, self._live, self._with_body = body, live_state, with_body

    def __getattr__(self, name):
        if name == "response_body" and self._with_body:
            return lambda: self._body
        if name == "state_json" and self._live is not None:
            return lambda: self._live
        raise AttributeError(name)


def test_bridge_reads_a_hydrated_product_page():
    import browser_bridge
    url = "https://www.potterybarn.com/products/delaney-marble-end-table/"
    body = fixture("product_delaney.html")
    eq("the hydrated DOM alone reads as empty", P.detect_page_state(HydratedDriver(body).documents[0]), "empty")
    tmp = tempfile.mkdtemp()
    rc, _ = quiet(browser_bridge.run, _bridge_args(["--url", url, "--out", tmp + "/a"]), HydratedDriver(body))
    meta = json.load(open(tmp + "/a.meta.json"))
    eq("the served body is read: exit 0, 4 SKUs", (rc, meta["products"]), (0, 4))
    eq("...and the sidecar says where the state came from",
       meta["transport_facts"]["state_source"], "response-body")
    live = json.dumps(P.initial_state(body))
    rc, _ = quiet(browser_bridge.run, _bridge_args(["--url", url, "--out", tmp + "/b"]),
                  HydratedDriver(body, live_state=live, with_body=False))
    meta = json.load(open(tmp + "/b.meta.json"))
    eq("no response object (selenium): the live JS state is read",
       (rc, meta["products"], meta["transport_facts"]["state_source"]), (0, 4, "window-state"))


def test_bridge_category_reads_the_api_through_the_browser():
    import browser_bridge
    payload = json.loads(fixture("browse_sofa_p1.json"))
    doc = "<html><head></head><body><pre>%s</pre></body></html>" % (
        json.dumps(payload).replace("&", "&amp;").replace("<", "&lt;"))
    # The empty page states a total the six rows already cover. It used to
    # state 434, which a real response could not: page 2 lies inside 434
    # results, so an empty page 2 under that total is a parsing failure.
    empty = "<html><body><pre>%s</pre></body></html>" % json.dumps(_browse_payload([], 6))
    tmp = tempfile.mkdtemp()
    driver = StubDriver([doc, empty])
    rc, _ = quiet(browser_bridge.run, _bridge_args(
        ["--mode", "category", "--group-id", "sofa", "--pages", "3", "--delay", "0",
         "--out", tmp + "/a"]), driver)
    rows = json.load(open(tmp + "/a.json"))
    eq("the browser path yields the API's rows", (rc, len(rows), rows[0]["price"]), (0, 6, 1679.0))
    eq("json from a <pre> document", browser_bridge.json_from_document(doc)["response"]["total_num_results"], 434)


# ---------------------------------------------------------------------------
# Credentials and secrets
# ---------------------------------------------------------------------------

def test_masking_is_global():
    import proxy_pool
    text = "a ws://u1:p1@h:1 b http://u2:p2@h:2 c"
    masked = proxy_pool.mask_text(text)
    check("every credential masked", "p1" not in masked and "p2" not in masked, masked)
    check("hosts kept", "@h:1" in masked and "@h:2" in masked)


def test_rucaptcha_gateway_mints_sessions():
    import proxy_pool
    url = "http://login-zone-custom-region-us:secret@eu.proxy.rucaptcha.com:2334"
    check("the rucaptcha host is a 2Captcha gateway", proxy_pool.is_2captcha_gateway(url))
    minted = proxy_pool.mint_sessions(url, 3)
    eq("three distinct sessions", len({m for m in minted}), 3)
    check("the region is kept", all("-region-us" in m for m in minted))


def test_smart_quotes_in_dotenv_are_warned_about_by_key_never_by_value():
    """TextEdit types “ ” for ". Only ASCII quotes are stripped, so the value
    keeps the curly ones; the loader must say so without printing it."""
    import env_config
    secret = "http://SECRET-LOGIN:SECRET-PASS@proxy.example:8080"
    names = ("POTTERYBARN_SQ_A", "POTTERYBARN_SQ_B", "POTTERYBARN_SQ_C", "POTTERYBARN_SQ_D")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, ".env")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("# a comment with “quotes” is not a value\n"
                         "POTTERYBARN_SQ_A=\u201c%s\u201d\n"       # TextEdit double
                         "POTTERYBARN_SQ_B=\u2018abc\u2019\n"     # TextEdit single
                         "POTTERYBARN_SQ_C=\"plain\"\n"
                         "POTTERYBARN_SQ_D='plain'\n" % secret)
        eq("both typographic lines are found, by key and line",
           env_config.smart_quoted_keys(path), {"POTTERYBARN_SQ_A": [2], "POTTERYBARN_SQ_B": [3]})
        warned = []
        saved = {k: os.environ.pop(k, None) for k in names}
        try:
            with mock.patch.object(env_config.logger, "warning",
                                   lambda fmt, *a: warned.append(fmt % a)):
                env_config.load_env(path)
            loaded = os.environ.get("POTTERYBARN_SQ_A")
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
    eq("load_env warns once per affected key", len(warned), 2)
    check("...naming the key and the line", "POTTERYBARN_SQ_A" in warned[0] and "line 2" in warned[0])
    check("...and never the value", not any("SECRET" in w for w in warned))
    eq("the value itself is loaded as before (warned, not rewritten)",
       loaded, "\u201c%s\u201d" % secret)
    eq("ASCII quotes and comments are not reported",
       env_config.smart_quoted_keys(os.path.join(HERE, ".env.example")), {})


def test_env_keys_and_example():
    import env_config
    eq("ENV_KEYS", set(env_config.ENV_KEYS),
       {"TWOCAPTCHA_KEY", "POTTERYBARN_PROXY", "POTTERYBARN_CDP_ENDPOINT", "POTTERYBARN_URL",
        "POTTERYBARN_CURL"})
    # A name may be documented commented out (`# POTTERYBARN_URL=`): it is
    # an optional default, and shipping it live let it hijack typed flags.
    documented = set(re.findall(r"^(?:# )?([A-Z][A-Z0-9_]+)=", open(os.path.join(HERE, ".env.example")).read(), re.M))
    eq(".env.example documents exactly what is read", documented, set(env_config.ENV_KEYS))
    check(".env.example holds no value", all(v == "" for v in re.findall(
        r"^[A-Z][A-Z0-9_]+=(.*)$", open(os.path.join(HERE, ".env.example")).read(), re.M)))


def test_gitignore_covers_every_env_variant():
    lines = open(os.path.join(HERE, ".gitignore")).read().splitlines()
    for needed in (".env", ".env.*", "!.env.example", "*.bak", "proxylist*.txt"):
        check(".gitignore has %s" % needed, needed in lines)


def test_the_scanner_catches_the_file_that_actually_leaked():
    sys.path.insert(0, os.path.join(HERE, "tools"))
    import scan_secrets as S
    leaked = ("TWOCAPTCHA_KEY=" + "ab" * 16 + "\n"
              "POTTERYBARN_PROXY=http://abcdefgh1-zone-custom-region-us:Zq8xLm2Pq7@eu.proxy.rucaptcha.com:2334\n")
    check("a .env backup is refused by NAME", S.scan_text(".env.user-endpoint.bak", ""))
    check("a *.bak is refused by suffix", S.scan_text("notes.bak", ""))
    check("the contents are refused on their own", len(S.scan_text("anything.txt", leaked)) >= 2)
    check(".env.example is allowed", not S.scan_text(".env.example", open(os.path.join(HERE, ".env.example")).read()))
    check("a documented template is not a finding",
          not S.scan_text("README.md", "ws://{login}-zone-scraping_browser-country-us:{password}@cb.2captcha.com:9222"))
    # The Browser API endpoint as the dashboard gives it has no -zone-
    # segment. A login in that shape must still be caught on its own, with
    # no URL around it to trip the credentialled-URL rule.
    dash = S.scan_text("notes.txt", "POTTERYBARN_CDP_LOGIN=bc9876fedcba-country-us"
                                    "-pid-pdeadbeef\n")
    check("caught: a Scraping Browser login in the dashboard's shape (no -zone-)",
          any("Scraping Browser" in f for f in dash))
    check("a dashboard-shaped template is not a finding",
          not S.scan_text("README.md", "ws://{login}-country-us-pid-{profileId}:{password}@cb.2captcha.com:9222"))
    # .env.example shows the endpoint in that shape too, not a -zone- one.
    with open(os.path.join(HERE, ".env.example"), encoding="utf-8") as handle:
        shown = re.findall(r"ws://\{login\}[^\s\"'`]*", handle.read())
    check(".env.example shows the Browser API endpoint as the dashboard gives it (no -zone-)",
          bool(shown) and all(re.fullmatch(r"ws://\{login\}-country-[a-z]{2}-pid-\{profileId\}:"
                                           r"\{password\}@cb\.2captcha\.com:9222", u)
                              for u in shown), repr(shown))


def test_scanner_range_splits_and_fails_closed():
    sys.path.insert(0, os.path.join(HERE, "tools"))
    import scan_secrets as S
    seen = {}

    def fake_git(*args):
        seen.setdefault("calls", []).append(args)
        return ""
    with mock.patch.object(S, "_git", fake_git):
        quiet(S.scan_range, "abc123 --not --remotes")
    eq("the pre-push range reaches rev-list as separate arguments",
       seen["calls"][0], ("rev-list", "abc123", "--not", "--remotes"))
    with mock.patch.object(S.subprocess, "run", lambda *a, **k: _completed("", rc=128, stderr="fatal")):
        rc, _ = quiet(S.main, ["--range", "nope"])
    eq("a git failure is a FAILED scan, never 'clean'", rc, 1)


def test_hooks_are_versioned_and_wired():
    for hook, scope in (("pre-commit", "--staged"), ("pre-push", "--range")):
        text = open(os.path.join(HERE, ".githooks", hook)).read()
        check("%s delegates to scan_secrets.py %s" % (hook, scope),
              "tools/scan_secrets.py" in text and scope in text)
    check("install_hooks uses core.hooksPath",
          "core.hooksPath .githooks" in open(os.path.join(HERE, "tools", "install_hooks.sh")).read())
    workflow = open(os.path.join(HERE, ".github", "workflows", "tests.yml")).read()
    check("CI runs the SAME scanner, not a second implementation",
          "tools/scan_secrets.py" in workflow)


def test_no_json_version_preflight():
    """`GET /json/version` takes the Scraping Browser profile lock itself."""
    offenders = []
    for name in SHIPPED_PY:
        if name == "smoke_test.py":
            continue
        tree = ast.parse(open(os.path.join(HERE, name)).read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and any(
                    isinstance(a, ast.Constant) and a.value == "/json/version" for a in node.args):
                offenders.append(name)
    eq("no code requests /json/version", offenders, [])


def test_fixtures_carry_no_session_material():
    # Token SHAPES, not bare words: "csrf" alone matched four letters that
    # occur by chance inside the guided fixture's 117 KB base64 SKU blob.
    patterns = [r"_abck=", r"bm_sz=", r"akamai-grn", r'"sessionId"', r"csrf[_-]?token",
                r"[0-9a-f]{8}-[0-9a-f]{4}-[1-9a-f][0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}"]
    for name in os.listdir(FIXTURES):
        text = open(os.path.join(FIXTURES, name), encoding="utf-8", errors="replace").read()
        hits = [p for p in patterns if re.search(p, text, re.I)]
        eq("fixture %s carries no session material" % name, hits, [])


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------

def test_navigation_does_not_wait_for_the_page_to_render():
    """A navigation timeout can hold the Scraping Browser profile for 28+
    minutes; `domcontentloaded` timed out in 3 of 20 instrumented runs and
    `commit` in 0 of 10 (2026-10-01)."""
    text = open(os.path.join(HERE, "playwright_scraper.py")).read()
    check("playwright navigates on commit", 'wait_until="commit"' in text)
    check("...and never on load or domcontentloaded",
          'wait_until="load"' not in text and 'wait_until="domcontentloaded"' not in text)
    check("selenium returns at DOMContentLoaded, not load",
          'page_load_strategy = "eager"' in open(os.path.join(HERE, "selenium_scraper.py")).read())


def test_every_console_script_resolves():
    """The browser script on a base install died with ModuleNotFoundError on
    --help (audit, 2026-10-01). Every script must point at a function that
    exists, and the browser one must exit 2 with a hint when Playwright is
    absent."""
    import importlib
    import browser_bridge
    text = open(os.path.join(HERE, "pyproject.toml")).read()
    scripts = re.findall(r'^([a-z-]+) = "([a-z_]+):([a-z_]+)"$', text, re.M)
    check("four console scripts declared", len(scripts) == 4, scripts)
    for name, module, func in scripts:
        if module in ENGINES:
            check("%s does not import an engine directly" % name, False, module)
            continue
        check("%s -> %s:%s exists" % (name, module, func),
              callable(getattr(importlib.import_module(module), func, None)))
    real_import = __import__

    def no_playwright(name, *a, **k):
        if name == "playwright_scraper":
            raise ImportError("No module named 'playwright'")
        return real_import(name, *a, **k)
    with mock.patch("builtins.__import__", no_playwright):
        rc, text = quiet(browser_bridge.playwright_main, ["--help"])
    eq("potterybarn-browser without Playwright -> exit 2", rc, 2)
    check("...and says what to install", "potterybarn-scraper[playwright]" in text)


def test_engines_import_their_driver_at_module_level():
    drivers = {"playwright_scraper": "playwright", "puppeteer_scraper": "pyppeteer",
               "selenium_scraper": "selenium"}
    for module, lib in drivers.items():
        tree = ast.parse(open(os.path.join(HERE, module + ".py")).read())
        top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        names = [(n.module or "") if isinstance(n, ast.ImportFrom) else n.names[0].name for n in top]
        check("%s imports %s at module level" % (module, lib), any(x.split(".")[0] == lib for x in names))


def test_no_javascript_crosses_the_bridge():
    text = open(os.path.join(HERE, "browser_bridge.py")).read()
    code = "\n".join(line for line in text.splitlines() if not line.strip().startswith("#"))
    check("the bridge evaluates no JavaScript", "evaluate(" not in code and "execute_script" not in code)
    for module in ENGINES:
        check("%s implements inject_token" % module,
              "def inject_token" in open(os.path.join(HERE, module + ".py")).read())


def test_engines_load_or_skip():
    for module in ENGINES:
        try:
            __import__(module)
        except ImportError as exc:
            SKIPS.append("%s (%s)" % (module, exc))
            print("SKIP %s — engine absent" % module)
            continue
        check("%s imports" % module, True)


def test_selenium_refuses_cdp():
    try:
        import selenium_scraper
    except ImportError:
        SKIPS.append("selenium_scraper (refuses-cdp check)")
        return
    args = _bridge_args(["--url", "https://www.potterybarn.com/products/x/"])
    args.cdp_endpoint = "ws://u:p@h:1"
    try:
        selenium_scraper.SeleniumDriver(args).start()
        refused = False
    except Exception as exc:  # noqa: BLE001
        refused = "cannot use --cdp-endpoint" in str(exc)
    check("selenium refuses --cdp-endpoint", refused)


# ---------------------------------------------------------------------------
# Whole-repo checks
# ---------------------------------------------------------------------------

def test_unresolved_names():
    """compileall proves a file PARSES; this proves its names RESOLVE."""
    import builtins
    for name in SHIPPED_PY:
        tree = ast.parse(open(os.path.join(HERE, name)).read())
        bound = set(dir(builtins)) | {"__file__", "__name__"}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(node.name)
            elif isinstance(node, ast.arg):
                bound.add(node.arg)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    bound.add((alias.asname or alias.name).split(".")[0])
            elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                bound.add(node.id)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                bound.add(node.name)
        unresolved = sorted({n.id for n in ast.walk(tree) if isinstance(n, ast.Name)
                             and isinstance(n.ctx, ast.Load) and n.id not in bound})
        eq("names resolve in %s" % name, unresolved, [])


def _local_imports(module, seen):
    path = os.path.join(HERE, module + ".py")
    if module in seen or not os.path.exists(path):
        return
    seen.add(module)
    for node in ast.walk(ast.parse(open(path).read())):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _local_imports(alias.name.split(".")[0], seen)
        elif isinstance(node, ast.ImportFrom) and node.module:
            _local_imports(node.module.split(".")[0], seen)


def test_dockerfile_copies_every_module_the_entrypoints_import():
    text = open(os.path.join(HERE, "Dockerfile")).read()
    copied = set(re.findall(r"([a-z_]+)\.py", text.split("ENTRYPOINT")[0]))
    needed = set()
    for entry in ("api_scraper", "http_scraper", "playwright_scraper", "catalog_walk", "diff_runs"):
        _local_imports(entry, needed)
    eq("nothing the entrypoints import is missing from the image", sorted(needed - copied), [])
    check("the image never copies .env", not re.search(r"COPY[^\n]*\.env", text))


def test_sample_output_matches_the_schema():
    for name, cls in (("sample_output.json", W.Product), ("sample_skus.json", W.SkuRow)):
        path = os.path.join(HERE, name)
        if not os.path.exists(path):
            check("%s exists" % name, False)
            continue
        rows = json.load(open(path))
        eq("%s columns are %s's" % (name, cls.__name__), list(rows[0].keys()),
           [f.name for f in dataclasses.fields(cls)])
        check("%s is non-trivial" % name, len(rows) >= 5)
    header = open(os.path.join(HERE, "sample_output.csv")).readline().strip().split(",")
    eq("sample_output.csv header", header, [f.name for f in dataclasses.fields(W.Product)])


# Assembled from pieces, so this file can be scanned for them like any other
# shipped file instead of being exempt from its own check.
BANNED = ("cloud" + " browser", "anti" + "detect", "gate." + "2prx.com",
          "ANTI" + "DETECT_LOCAL_API")
SIBLING_DRIFT = ("HOMEDEPOT_", "homedepot_products", "__APOLLO_STATE__", "Nao=", "bershka",
                 "inditex", "transfermarkt", "sephora", "Miter Saws", "WOMEN / SALE",
                 # The review prompt carried another repo's domain until the
                 # 2026-10-01 audit: Player/Transfer rows, prices in EUR, a
                 # "tokopedia lesson", a page_url() this repo does not have.
                 "player", "transfer list", "tokopedia", "in eur", "page_url(",
                 # An internal operator document; a public file must not cite it.
                 "claude" + ".md")

# Citations of internal documents the public cannot open. A public file states
# its rule in its own words instead.
PRIVATE_CITATIONS = ("claude" + ".md", "claude_" + "2scraper", "2scraper_" + "repo_rules",
                     "playbook " + "\u00a7", "template " + "\u00a7", "family " + "notes")
_SECTION_REF = re.compile("\u00a7" + r"\s*\d")


_TEXT_SUFFIXES = (".py", ".md", ".txt", ".yml", ".toml", ".example", ".sh")


def _shipped_text_files():
    """The files that SHIP: what git tracks, when this is a checkout.

    The first version walked the disk, so in a checkout that held a
    `.claude/worktrees/...` copy of the repo it checked that copy too — and
    the copy's own smoke_test.py, which carries the banned phrases on purpose,
    failed 14 checks that had nothing to do with what ships. Outside git (an
    unpacked sdist), fall back to a walk that skips hidden directories and
    virtualenvs.
    """
    try:
        listed = subprocess.run(["git", "ls-files"], cwd=HERE, capture_output=True,
                                text=True, timeout=30)
        if listed.returncode == 0 and listed.stdout.strip():
            return [f for f in listed.stdout.splitlines()
                    if f.endswith(_TEXT_SUFFIXES) or os.path.basename(f) == "Dockerfile"]
    except (OSError, subprocess.SubprocessError):
        pass
    out = []
    for root, dirs, files in os.walk(HERE):
        dirs[:] = [d for d in dirs if not d.startswith(".") or d == ".github"]
        dirs[:] = [d for d in dirs if d not in ("__pycache__", "fixtures", "live", "venv", "env")
                   and not d.endswith(".egg-info")]
        for f in files:
            if f.endswith(_TEXT_SUFFIXES) or f == "Dockerfile":
                out.append(os.path.relpath(os.path.join(root, f), HERE))
    return out


def private_citations(text):
    """Every private citation in `text`: a named internal document, or a bare
    section sign with a number (an RFC's own section reference is fine)."""
    low = text.lower()
    found = [p for p in PRIVATE_CITATIONS if p in low]
    for match in _SECTION_REF.finditer(text):
        if not re.search(r"RFC\s*\d+\s*$", text[max(0, match.start() - 12):match.start()]):
            found.append(text[max(0, match.start() - 20):match.end() + 4])
    return found


def test_no_private_citations():
    files = _shipped_text_files()
    check("the citation scan covers the suite file itself", "smoke_test.py" in files)
    check("the citation scan covers the changelog", "CHANGELOG.md" in files)
    for rel in files:
        hits = private_citations(open(os.path.join(HERE, rel), encoding="utf-8").read())
        check("%s cites no private document" % rel, not hits, hits[:3])
    check("the citation guard fires on a planted citation",
          private_citations("see the " + "playbook " + "\u00a7" + "17") and
          private_citations("(" + "\u00a7" + "19 of x)"))
    check("...and leaves an RFC section alone", not private_citations("RFC 9309 " + "\u00a7" + "2.2.2"))


_RELATED_SECTION = re.compile(r"^## Related scrapers[ \t]*\n.*?(?=^## |\Z)", re.M | re.S)


def _without_related_section(text):
    """The README's `## Related scrapers` section, up to the next `## `
    heading, links to and describes OTHER repositories by name; the drift
    check is about this repository's own text, so only that section is cut."""
    return _RELATED_SECTION.sub("", text)


def test_banned_wordings_and_sibling_drift():
    for rel in _shipped_text_files():
        text = open(os.path.join(HERE, rel), encoding="utf-8").read()
        low = text.lower()
        for phrase in BANNED:
            check("%s avoids %r" % (rel, phrase), phrase.lower() not in low)
        if rel == "smoke_test.py":
            # It names the sibling words it hunts for.
            continue
        if rel == "README.md":
            low = _without_related_section(text).lower()
        for phrase in SIBLING_DRIFT:
            check("%s carries no sibling text %r" % (rel, phrase), phrase.lower() not in low)
    sample = ("## Usage\nx\n## Related scrapers\n\n- [A](u) - " + SIBLING_DRIFT[0] +
              "\n\n## Legal\n" + SIBLING_DRIFT[1] + "\n")
    cut = _without_related_section(sample)
    check("the drift check cuts only the Related section",
          SIBLING_DRIFT[0] not in cut and SIBLING_DRIFT[1] in cut and "## Legal" in cut
          and "## Usage" in cut)


# ---------------------------------------------------------------------------
# Audit 2026-10-14: run status, exit codes, file modes, CSV, env, scanner
# ---------------------------------------------------------------------------

def _api_main(pages, argv):
    import api_scraper
    tmp = tempfile.mkdtemp()
    fake = _FakeSession(pages)
    with mock.patch.object(api_scraper.requests, "Session", lambda: fake), \
            mock.patch.object(api_scraper.time, "sleep", lambda s: None):
        rc, _ = quiet(api_scraper.main, ["--group-id", "g", "--delay", "0", "--retry-delay", "0",
                                         "--out", tmp + "/o", "--format", "json"] + argv)
    meta = json.load(open(tmp + "/o" + W.ATTEMPT_META_SUFFIX))
    return rc, meta


def test_api_a_later_failed_page_is_not_complete():
    """Audit 2026-10-14: page 2 answering HTTP 400 ended the run `complete`,
    exit 0, with pages_failed=[2] in the same sidecar."""
    page1 = _Resp(200, json.loads(fixture("browse_sofa_p1.json")))
    for name, page2 in (("HTTP 400", _Resp(400, None)), ("a 200 that is not JSON", _Resp(200, None)),
                        ("a 200 of another shape", _Resp(200, {"error": "x"}))):
        rc, meta = _api_main([page1, page2], ["--pages", "3"])
        eq("api: page 2 is %s -> partial, exit 6, not complete" % name,
           (rc, meta["status"], meta["stop_reason"], meta["pages_failed"]),
           (6, "partial", "page_failed", [2]))
    rc, meta = _api_main([_Resp(400, None)], ["--pages", "3"])
    eq("api: page 1 is a 400 -> nothing obtained, exit 5", (rc, meta["status"]), (5, "failed"))


def test_api_stated_rows_that_parse_to_none_are_a_parser_failure():
    """Audit 2026-10-14: a response stating 434 results whose `results` key
    had moved parsed to 0 rows and exited 4, "nothing listed"."""
    moved = json.loads(fixture("browse_sofa_p1.json"))
    moved["response"]["items"] = moved["response"].pop("results")
    rc, meta = _api_main([_Resp(200, moved)], ["--pages", "3"])
    eq("api: 434 stated, 0 parsed on page 1 -> exit 5, parser_found_nothing",
       (rc, meta["stop_reason"]), (5, "parser_found_nothing"))
    page1 = _Resp(200, json.loads(fixture("browse_sofa_p1.json")))
    rc, meta = _api_main([page1, _Resp(200, moved)], ["--pages", "3"])
    eq("api: the same on page 2 -> partial, exit 6",
       (rc, meta["status"], meta["stop_reason"]), (6, "partial", "parser_found_nothing"))
    rc, meta = _api_main([_Resp(200, _browse_payload([], 0))], ["--pages", "3"])
    eq("api: a listing that states 0 results is a genuine empty -> exit 4", rc, 4)


def test_bridge_stated_rows_that_parse_to_none():
    import browser_bridge
    payload = json.loads(fixture("browse_sofa_p1.json"))
    payload["response"]["items"] = payload["response"].pop("results")
    doc = "<html><body><pre>%s</pre></body></html>" % json.dumps(payload).replace("&", "&amp;").replace("<", "&lt;")
    tmp = tempfile.mkdtemp()
    rc, _ = quiet(browser_bridge.run, _bridge_args(
        ["--mode", "category", "--group-id", "sofa", "--pages", "2", "--delay", "0",
         "--out", tmp + "/a"]), StubDriver([doc]))
    meta = json.load(open(tmp + "/a" + W.ATTEMPT_META_SUFFIX))
    eq("bridge: 434 stated, 0 parsed -> exit 5, parser_found_nothing",
       (rc, meta["stop_reason"]), (5, "parser_found_nothing"))


def test_zero_rows_exit_4_only_for_a_genuine_empty():
    for reason in ("incomplete", "page_failed", "parser_found_nothing", "a_reason_added_later"):
        rc, _ = _run([], stop_reason=reason, pages_completed=0)
        eq("0 rows, stop %s -> 5 (content never obtained), not 4" % reason, rc, 5)
    for reason in W.COMPLETE_STOP_REASONS:
        rc, _ = _run([], stop_reason=reason, pages_completed=1)
        eq("0 rows, stop %s -> 4" % reason, rc, 4)


def test_http_served_page_without_state_is_not_an_empty_catalogue():
    import http_scraper
    page = http_scraper._Response(200, "<html><head><title>Pottery Barn</title></head><body>"
                                  + "x" * 9000 + "</body></html>",
                                  "https://www.potterybarn.com/products/delaney/")

    class S:
        def get(self, url, **kw):
            return page
    tmp = tempfile.mkdtemp()
    with mock.patch.object(http_scraper, "build_session", lambda *a, **k: S()):
        rc, _ = quiet(http_scraper.main, ["--url", "https://www.potterybarn.com/products/delaney/",
                                          "--delay", "0", "--retries", "0",
                                          "--out", tmp + "/o", "--format", "json"])
    eq("http: a served page with no product state, 0 rows -> exit 5, not 4", rc, 5)


def test_http_unparsed_product_page_records_its_shape():
    """Canary 2026-10-20: a product URL served 536 KB (HTTP 200) through the
    proxy, classified `empty`, and the sidecar said only that. The shape of
    such a page (key names, never values) now reaches transport_facts, and
    the canary dumps the HTML."""
    import http_scraper
    shape = P.page_shape(fixture("product_delaney.html"))
    eq("page_shape: a parseable product page", (shape["has_state_anchor"], shape["state_parsed"],
                                                 "groupId" in (shape["details_keys"] or [])), (True, True, True))
    # The same page with its productDetails node renamed: a state-shape change.
    moved = fixture("product_delaney.html").replace('"productDetails"', '"productDetailsV2"')
    check("fixture edited", '"productDetailsV2"' in moved and '"productDetails"' not in moved)
    moved = moved.replace("</body>", "<div>" + "x" * 9000 + "</div></body>")
    url = "https://www.potterybarn.com/products/delaney-marble-end-table/"

    class S:
        def get(self, target, **kw):
            return http_scraper._Response(200, moved, target)
    tmp = tempfile.mkdtemp()
    with mock.patch.object(http_scraper, "build_session", lambda *a, **k: S()):
        rc, _ = quiet(http_scraper.main, ["--url", url, "--delay", "0", "--retries", "0",
                                          "--out", tmp + "/o", "--format", "json",
                                          "--dump-html", tmp + "/o.html"])
    meta = json.load(open(tmp + "/o.latest_attempt.meta.json"))
    pages = meta["transport_facts"].get("unparsed_pages") or [{}]
    eq("a served product URL with a moved productDetails -> exit 5", rc, 5)
    eq("...its shape is in the sidecar",
       (pages[0].get("page"), pages[0].get("state"), pages[0].get("status"), pages[0].get("state_parsed"),
        pages[0].get("details_keys"), "product" in (pages[0].get("state_keys") or [])),
       (1, "empty", 200, True, None, True))
    check("...with key names only, no values", '"Delaney' not in json.dumps(pages))
    check("...and --dump-html kept the page", os.path.getsize(tmp + "/o_p1.html") == len(moved))


def _mode(path):
    import stat
    return stat.S_IMODE(os.stat(path).st_mode)


def test_outputs_honour_the_umask_and_keep_an_existing_mode():
    """Audit 2026-10-14: mkstemp's 0600 survived os.replace, so every output
    and sidecar was owner-only."""
    row = W.Product(sku="a", product_id="a")
    for umask, want in ((0o022, 0o644), (0o002, 0o664), (0o077, 0o600)):
        old = os.umask(umask)
        try:
            rc, out = _run([row])
        finally:
            os.umask(old)
        eq("umask %03o: json, csv and sidecar are %03o" % (umask, want),
           [_mode(out + ext) for ext in (".json", ".csv", ".meta.json")], [want] * 3)
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "o.json")
    open(path, "w").close()
    os.chmod(path, 0o664)
    old = os.umask(0o022)
    try:
        W.write_json([row], path)
    finally:
        os.umask(old)
    eq("an existing 0664 file keeps its mode under umask 022", _mode(path), 0o664)
    check("...and no temp file is left beside it", os.listdir(tmp) == ["o.json"], os.listdir(tmp))


def test_csv_cells_that_a_spreadsheet_would_execute_are_escaped():
    row = W.Product(sku="=1+1", product_id="p", title="=HYPERLINK(\"http://x\",\"y\")",
                    flags=["@SUM(A1)", "ok"], category="-x", price=-5.0, price_max=3.0)
    rc, out = _run([row])
    import csv as csv_mod
    cells = next(csv_mod.DictReader(open(out + ".csv", newline="")))
    eq("formula-shaped strings get a leading apostrophe in CSV",
       (cells["sku"], cells["title"][:3], cells["flags"], cells["category"]),
       ("'=1+1", "'=H", "'@SUM(A1) | ok", "'-x"))
    eq("a negative NUMBER stays a number", cells["price"], "-5.0")
    data = json.load(open(out + ".json"))[0]
    eq("JSON keeps the site's bytes", (data["sku"], data["flags"]), ("=1+1", ["@SUM(A1)", "ok"]))
    meta = json.load(open(out + ".meta.json"))
    eq("the sidecar declares how many cells were escaped", meta["csv_cells_escaped"], 4)
    for lead in ("+", "\t", "\r", "\n"):
        eq("a cell starting %r is escaped" % lead, W._csv_cell(lead + "x"), ("'" + lead + "x", True))


def test_env_url_does_not_hijack_a_typed_group_id():
    """Audit 2026-10-14: POTTERYBARN_URL holding a product page (what the
    browser engines use it for) made `api_scraper.py --group-id sofa` exit 2."""
    import api_scraper
    product = "https://www.potterybarn.com/products/delaney-marble-end-table/"
    category = "https://www.potterybarn.com/shop/furniture/sofa/"
    with mock.patch.dict(os.environ, {"POTTERYBARN_URL": product}):
        args, _ = quiet(api_scraper.parse_args, ["--group-id", "sofa"])
        eq("--group-id with a product URL in the environment: no URL taken", args.url, None)
        args, text = quiet(api_scraper.parse_args, [])
        eq("no flags, a product URL in the environment: ignored, and said so",
           (args.url, "ignoring POTTERYBARN_URL" in text), (None, True))
    with mock.patch.dict(os.environ, {"POTTERYBARN_URL": category}):
        args, _ = quiet(api_scraper.parse_args, [])
        eq("no flags, a category URL in the environment: used", (args.url, args.url_source),
           (category, "env"))
        args, _ = quiet(api_scraper.parse_args, ["--group-id", "sofa"])
        eq("...but never over a typed --group-id", args.url, None)
    try:
        quiet(api_scraper.main, ["--url", product])
        code = 0
    except SystemExit as exc:
        code = exc.code
    eq("a TYPED product URL is still refused with exit 2", code, 2)


def test_worktree_scan_reads_untracked_files_and_skips_virtualenvs():
    sys.path.insert(0, os.path.join(HERE, "tools"))
    import scan_secrets as S
    repo = tempfile.mkdtemp()
    here = os.getcwd()
    key = "TWOCAPTCHA_KEY=" + "ab" * 16 + "\n"
    try:
        os.chdir(repo)
        if subprocess.run(["git", "init", "-q"], capture_output=True).returncode != 0:
            check("git is available for the worktree scan check", False)
            return
        rc, text = quiet(S.main, ["--worktree"])
        eq("an empty tree is a FAILED scan, never 'clean'", rc, 1)
        open(".gitignore", "w").write(".env\n.env.*\n!.env.example\n")
        open("a.py", "w").write("x = 1\n")
        subprocess.run(["git", "add", ".gitignore", "a.py"], check=True)
        rc, text = quiet(S.main, ["--worktree"])
        eq("a clean tree is clean, and says how many files it read",
           (rc, "scanned 2 file(s)" in text), (0, True))
        open("new.py", "w").write(key)
        rc, _ = quiet(S.main, ["--worktree"])
        eq("an UNTRACKED file with a key is caught", rc, 1)
        os.remove("new.py")
        open(".env.bak", "w").write(key)
        rc, _ = quiet(S.main, ["--worktree"])
        eq("an ignored .env backup holding a key is caught", rc, 1)
        os.remove(".env.bak")
        open(".env", "w").write(key)
        rc, _ = quiet(S.main, ["--worktree"])
        eq("the ignored working .env itself is not a finding", rc, 0)
        os.makedirs("myenv/lib")
        open("myenv/pyvenv.cfg", "w").write("home = /usr\n")
        open("myenv/lib/vendored.py", "w").write("# " + "a" * 32 + "\n")
        rc, _ = quiet(S.main, ["--worktree"])
        eq("a virtualenv under any name is skipped by its pyvenv.cfg", rc, 0)
    finally:
        os.chdir(here)
        shutil.rmtree(repo, ignore_errors=True)


def test_gitignore_covers_capture_kinds():
    for path, ignored in (("x.page3", True), ("dump.html", True), ("out/a.json", True),
                          ("tmp/a.txt", True), ("dumps/a", True),
                          ("fixtures/new.html", False), (".github/x.yml", False),
                          ("tests/x.py", False), (".env.example", False)):
        res = subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=HERE,
                             capture_output=True)
        if res.returncode == 128:
            check("git check-ignore available", False, res.stderr)
            return
        eq(".gitignore: %s %s" % (path, "ignored" if ignored else "kept"), res.returncode == 0, ignored)


# ---------------------------------------------------------------------------
# Traffic savers: the proxy pre-check and media blocking
# ---------------------------------------------------------------------------

def _status_proxy(status):
    """A local stand-in for a proxy gateway that answers every request,
    CONNECT included, with `status`. Returns (server, port, hits)."""
    import http.server
    import socketserver
    import threading
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _answer(self):
            hits.append((self.command, self.path))
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Proxy-Authenticate", 'Basic realm="stub"')
            self.end_headers()
        do_CONNECT = do_GET = do_HEAD = _answer

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1], hits


def test_proxy_precheck_stops_before_the_browser():
    import browser_bridge
    import proxy_pool
    url = "https://www.potterybarn.com/products/delaney-marble-end-table/"
    for status, words in ((407, "refused the credential"), (402, "balance exhausted")):
        server, port, hits = _status_proxy(status)
        try:
            tmp = tempfile.mkdtemp()
            driver = StubDriver([fixture("product_delaney.html")])
            driver.over_cdp = False
            proxy = "http://user:S3cretPw@127.0.0.1:%d" % port
            rc, text = quiet(browser_bridge.run, _bridge_args(
                ["--url", url, "--out", tmp + "/run", "--proxy", proxy]), driver)
        finally:
            server.shutdown()
            server.server_close()
        eq("pre-check: a proxy %d exits 5" % status, rc, 5)
        eq("pre-check: ...before the browser is started (%d)" % status, driver.started, 0)
        eq("pre-check: ...after ONE request, for robots.txt (%d)" % status,
           hits, [("CONNECT", "www.potterybarn.com:443")])
        check("pre-check: ...says why (%d)" % status, words in text and "POTTERYBARN_PROXY" in text,
              text[-300:])
        check("pre-check: ...and never prints the credential (%d)" % status,
              "S3cretPw" not in text)
        meta_path = tmp + "/run" + W.ATTEMPT_META_SUFFIX
        meta = json.load(open(meta_path)) if os.path.exists(meta_path) else {}
        eq("pre-check: ...attempt sidecar failed/proxy_auth_failed (%d)" % status,
           (meta.get("status"), meta.get("stop_reason"), meta.get("data_updated")),
           ("failed", "proxy_auth_failed", False))
        eq("pre-check: ...and no data or dataset sidecar (%d)" % status,
           sorted(os.listdir(tmp)), ["run" + W.ATTEMPT_META_SUFFIX])
    # Not a gateway verdict: a site 403 through the tunnel, or no proxy at
    # all, keeps the run going exactly as before.
    server, port, hits = _status_proxy(403)
    try:
        got = proxy_pool.precheck_proxy("http://u:p@127.0.0.1:%d" % port,
                                        "https://www.potterybarn.com/robots.txt", 5)
    finally:
        server.shutdown()
        server.server_close()
    eq("pre-check: a 403 is not a proxy failure", got, None)
    eq("pre-check: an unreachable proxy is not a proxy failure (transport keeps its path)",
       proxy_pool.precheck_proxy("http://u:p@127.0.0.1:1", "https://x.invalid/robots.txt", 3), None)
    eq("pre-check: no proxy, no request", proxy_pool.precheck_proxy(None, "https://x/robots.txt"), None)
    eq("pre-check: robots.txt of the start URL",
       proxy_pool.robots_url("https://www.potterybarn.com/products/x/?a=1"),
       "https://www.potterybarn.com/robots.txt")
    driver = StubDriver([fixture("product_delaney.html")])
    with mock.patch.object(proxy_pool, "precheck_proxy",
                           side_effect=AssertionError("pre-check over CDP")):
        rc, _ = quiet(browser_bridge.run, _bridge_args(
            ["--url", url, "--out", tempfile.mkdtemp() + "/c",
             "--cdp-endpoint", "ws://127.0.0.1:1"]), driver)
    eq("pre-check: never run over CDP (the remote browser brings its own exit)", rc, 0)


def test_http_paths_treat_a_402_like_a_407():
    import http_scraper
    with mock.patch.object(http_scraper.subprocess, "run",
                           lambda c, input=None, **k: _completed("", rc=56, stderr="CONNECT tunnel failed, response 402")):
        try:
            http_scraper.CurlSession("http://a:b@h:1").get("https://www.potterybarn.com/")
            status = None
        except http_scraper.ProxyAuthError as exc:
            status = exc.status
    eq("curl: a CONNECT 402 raises ProxyAuthError(402)", status, 402)
    tmp = tempfile.mkdtemp()
    with mock.patch.object(http_scraper, "scrape", side_effect=http_scraper.ProxyAuthError(status=402)):
        rc, text = quiet(http_scraper.main, ["--url", "https://www.potterybarn.com/products/x/",
                                             "--out", tmp + "/r"])
    eq("http_scraper: a 402 exits 5", rc, 5)
    check("http_scraper: ...and says the balance is exhausted", "balance exhausted" in text, text[-200:])
    import catalog_walk
    server, port, _ = _status_proxy(407)
    try:
        with mock.patch.dict(os.environ, {"POTTERYBARN_PROXY": "http://u:S3cretPw@127.0.0.1:%d" % port}):
            rc, text = quiet(catalog_walk.main, ["categories", "--via-proxy", "--timeout", "5"])
    finally:
        server.shutdown()
        server.server_close()
    eq("catalog_walk: a proxy 407 exits 5, not 3", rc, 5)
    check("catalog_walk: ...without printing the credential",
          "S3cretPw" not in text and "refused the credential" in text, text[-200:])


def test_media_blocking_policy():
    import proxy_pool
    ns = argparse.Namespace
    eq("media: blocked behind a local proxy",
       proxy_pool.should_block_media(ns(load_media=False), proxy_in_use=True), True)
    eq("media: --load-media keeps it",
       proxy_pool.should_block_media(ns(load_media=True), proxy_in_use=True), False)
    eq("media: no proxy, nothing metered, nothing blocked",
       proxy_pool.should_block_media(ns(load_media=False), proxy_in_use=False), False)
    eq("media: never over CDP",
       proxy_pool.should_block_media(ns(load_media=False), proxy_in_use=True, over_cdp=True), False)
    eq("media: the hidden test switch forces it without a proxy",
       proxy_pool.should_block_media(ns(load_media=False, force_block_media=True), proxy_in_use=False), True)

    class Route:
        def __init__(self, kind):
            self.request = ns(resource_type=kind)
            self.done = None

        def abort(self, reason=None):
            self.done = ("abort", reason)

        def continue_(self):
            self.done = ("continue",)
    for kind, want in (("image", "abort"), ("media", "abort"), ("font", "abort"),
                       ("document", "continue"), ("script", "continue"),
                       ("xhr", "continue"), ("fetch", "continue"), ("stylesheet", "continue")):
        route = Route(kind)
        proxy_pool.playwright_media_route(route)
        eq("media: playwright %s -> %s" % (kind, want), route.done[0], want)

    class Sel:
        def __init__(self):
            self.sent = []

        def execute_cdp_cmd(self, cmd, params):
            self.sent.append((cmd, params))
    sel = Sel()
    proxy_pool.selenium_block_media(sel)
    blocked = dict(sel.sent).get("Network.setBlockedURLs", {}).get("urls", [])
    check("media: selenium blocks images, video and fonts by URL",
          all(p in blocked for p in ("*.jpg", "*.webp?*", "*.mp4", "*.woff2")) and
          not any(p.startswith("*.js") or p.startswith("*.css") for p in blocked), blocked)

    import asyncio

    class Client:
        def __init__(self):
            self.sent, self.handlers = [], {}

        def on(self, name, fn):
            self.handlers[name] = fn

        async def send(self, cmd, params=None):
            self.sent.append((cmd, params))

    client = Client()

    async def create():
        return client
    page = ns(target=ns(createCDPSession=create))
    loop = asyncio.new_event_loop()
    try:
        async def drive():
            await proxy_pool.pyppeteer_block_media(page)
            client.handlers["Fetch.requestPaused"]({"requestId": "r1", "resourceType": "Image"})
            await asyncio.sleep(0)
        loop.run_until_complete(drive())
    finally:
        loop.close()
    patterns = dict(client.sent)["Fetch.enable"]["patterns"]
    eq("media: pyppeteer pauses only images, media and fonts",
       sorted(p["resourceType"] for p in patterns), ["Font", "Image", "Media"])
    eq("media: ...and fails what it paused",
       client.sent[-1], ("Fetch.failRequest", {"requestId": "r1", "errorReason": "BlockedByClient"}))
    # Every local-browser engine must consult the policy. A source check,
    # because the suite runs without a browser binary.
    for module, call in (("playwright_scraper", "playwright_media_route"),
                         ("selenium_scraper", "selenium_block_media"),
                         ("puppeteer_scraper", "pyppeteer_block_media")):
        source = open(os.path.join(HERE, module + ".py"), encoding="utf-8").read()
        check("media: %s applies the policy" % module,
              "should_block_media(" in source and call in source)
    args = _bridge_args(["--url", "https://www.potterybarn.com/products/x/"])
    eq("media: --load-media is off by default", args.load_media, False)
    check("media: --load-media is documented in --help, the test switch is not",
          "--load-media" in browser_bridge_help() and "--force-block-media" not in browser_bridge_help())


# ---------------------------------------------------------------------------
# Proxy traffic meter and --proxy-budget-mb (proxy_meter.py; its byte counts
# against a stub proxy in real browsers are in tests/test_proxy_meter.py)
# ---------------------------------------------------------------------------

def _sidecars(prefix):
    out = []
    for suffix in (".meta.json", W.ATTEMPT_META_SUFFIX):
        path = prefix + suffix
        out.append(json.load(open(path)) if os.path.exists(path) else None)
    return out


def test_proxy_budget_http_scraper():
    import http_scraper
    import proxy_meter
    html = fixture("product_delaney.html")
    blocked = fixture("blocked_403_1326.html")

    def run(page, argv, cost, targets=3):
        class S:
            calls = 0

            def get(self, url, **kw):
                S.calls += 1
                proxy_meter.current().add(cost)
                return http_scraper._Response(*page(url))
        tmp = tempfile.mkdtemp()
        urls = os.path.join(tmp, "urls.txt")
        open(urls, "w").write("".join("https://www.potterybarn.com/products/delaney-%d/\n" % i
                                      for i in range(targets)))
        try:
            with mock.patch.object(http_scraper, "build_session", lambda *a, **k: S()), \
                    mock.patch.object(http_scraper.time, "sleep", lambda s: None):
                rc, text = quiet(http_scraper.main, ["--urls-file", urls, "--out", tmp + "/o", "--format", "json",
                                                     "--retries", "2", "--retry-delay", "0", "--delay", "0"] + argv)
        finally:
            proxy_meter.start(None, active=False)
        return rc, S.calls, text, _sidecars(tmp + "/o")
    proxied = ["--proxy", "http://127.0.0.1:9"]
    rc, calls, text, (meta, attempt) = run(lambda u: (200, html, u), proxied + ["--proxy-budget-mb", "5"], 6_000_000)
    eq("proxy budget (http): rows, then the budget -> exit 6, one product fetched", (rc, calls), (6, 1))
    eq("proxy budget (http): ...stop_reason and the three sidecar keys",
       (meta["stop_reason"], meta["proxy_bytes"], meta["proxy_budget_bytes"], meta["proxy_budget_exceeded"]),
       ("proxy_budget_exceeded", 6_000_000, 5_000_000, True))
    eq("proxy budget (http): ...the attempt sidecar agrees; unattempted targets recorded",
       (attempt["proxy_budget_exceeded"], attempt["transport_facts"].get("unattempted_pages")), (True, [2, 3]))
    eq("proxy budget (http): ...one summary line", text.count("Proxy traffic: 6.0 MB of 5 MB budget"), 1)
    # A refusal that would be retried on another exit is not asked again, and no rows -> 5 (never 3).
    rc, calls, text, (meta, attempt) = run(lambda u: (403, blocked, u), proxied + ["--proxy-budget-mb", "1"], 2_000_000)
    eq("proxy budget (http): spent on a refused page -> exit 5, no retry, nothing written",
       (rc, calls, meta, attempt["stop_reason"], attempt["data_updated"]), (5, 1, None, "proxy_budget_exceeded", False))
    rc, calls, text, (meta, attempt) = run(lambda u: (200, html, u), ["--proxy-budget-mb", "0.001"], 10 ** 9)
    eq("proxy budget (http): no proxy -> nothing metered, nothing stopped, no summary line",
       (meta["proxy_bytes"], meta["proxy_budget_bytes"], meta["proxy_budget_exceeded"], calls, "Proxy traffic" in text),
       (None, None, False, 3, False))
    rc, calls, text, (meta, attempt) = run(lambda u: (200, html, u), proxied + ["--proxy-budget-mb", "0"], 10 ** 9)
    eq("proxy budget (http): 0 is unlimited", (meta["proxy_budget_exceeded"], meta["proxy_budget_bytes"], calls),
       (False, None, 3))


def test_proxy_budget_http_retry_loop():
    import http_scraper
    import proxy_meter

    class Dying:
        calls = 0

        def get(self, url, **k):
            Dying.calls += 1
            proxy_meter.current().add(2_000_000)
            raise ConnectionError("reset")
    try:
        proxy_meter.start(1, active=True)
        with mock.patch.object(http_scraper.time, "sleep", lambda s: None):
            result, _ = http_scraper.fetch(Dying(), "https://www.potterybarn.com/products/x/", 5, retries=3,
                                           retry_delay=0)
    finally:
        proxy_meter.start(None, active=False)
    eq("proxy budget (http retry loop): no retry once the budget is spent", Dying.calls, 1)


def test_proxy_meter_counts_curl_and_requests():
    import http_scraper
    import proxy_meter
    try:
        meter = proxy_meter.start(10, active=True)
        with mock.patch.object(http_scraper.subprocess, "run",
                               lambda *a, **k: _completed("<html></html>\n200 120 7 300 13 https://www.potterybarn.com/ ")):
            response = http_scraper.CurlSession("http://a:b@h:1").get("https://www.potterybarn.com/")
            eq("curl: the status and URL still parse", (response.status_code, response.url),
               (200, "https://www.potterybarn.com/"))
            eq("curl: size_request + size_upload + size_header + size_download are counted", meter.bytes, 440)
            http_scraper.CurlSession(None).get("https://www.potterybarn.com/")
            eq("curl: a session with no proxy adds nothing", meter.bytes, 440)
        with mock.patch.object(http_scraper.subprocess, "run",
                               lambda *a, **k: _completed("\n000 90 0 115 0 https://www.potterybarn.com/ ", rc=56,
                                                          stderr="CONNECT tunnel failed, response 403")):
            try:
                http_scraper.CurlSession("http://a:b@h:1").get("https://www.potterybarn.com/")
            except http_scraper.CurlError:
                pass
        eq("curl: a failed exchange still counts what curl reports", meter.bytes, 440 + 205)
    finally:
        proxy_meter.start(None, active=False)
    sys.path.insert(0, os.path.join(HERE, "tests"))
    from test_proxy_meter import PAGES, StubProxy
    import time as _time
    stub = StubProxy()
    try:
        for client in ("requests", "curl") if http_scraper.CURL_AVAILABLE else ("requests",):
            meter = proxy_meter.start(0, active=True)
            stub.per_path.clear()
            session = http_scraper.build_session(stub.url, client)
            for path in PAGES:
                session.get("http://meter.test" + path, timeout=10, allow_redirects=False)
            _time.sleep(0.2)
            truth = stub.site_bytes()
            check("%s: a proxied session counts what crossed the stub proxy (within 5%%: %d vs %d)"
                  % (client, meter.bytes, truth), truth > 100_000 and abs(meter.bytes - truth) / truth < 0.05)
    finally:
        stub.close()
        proxy_meter.start(None, active=False)


def test_proxy_budget_api_scraper():
    import api_scraper
    import http_scraper
    import proxy_meter
    page1 = _Resp(200, json.loads(fixture("browse_sofa_p1.json")))

    class Counting(_FakeSession):
        def get(self, url, params=None, **kw):
            if kw.get("proxies"):
                proxy_meter.current().add(6_000_000)
            return super().get(url, params=params, **kw)

    def run(argv):
        fake = Counting([page1, page1, page1])
        tmp = tempfile.mkdtemp()
        try:
            with mock.patch.object(api_scraper.requests, "Session", lambda: fake), \
                    mock.patch.object(api_scraper.time, "sleep", lambda s: None), \
                    mock.patch.object(proxy_meter.ProxyMeter, "count_requests_response", lambda self, r: None):
                rc, text = quiet(api_scraper.main, ["--group-id", "g", "--delay", "0", "--retry-delay", "0",
                                                    "--out", tmp + "/o", "--format", "json", "--pages", "3"] + argv)
        finally:
            proxy_meter.start(None, active=False)
        return rc, fake.calls, text, _sidecars(tmp + "/o")
    rc, calls, text, (meta, attempt) = run(["--api-via-proxy", "--proxy", "http://127.0.0.1:9",
                                            "--proxy-budget-mb", "5"])
    eq("proxy budget (api, --api-via-proxy): one page then the budget -> exit 6", (rc, calls), (6, [1]))
    eq("proxy budget (api): ...sidecar", (meta["stop_reason"], meta["proxy_budget_exceeded"], meta["proxy_bytes"]),
       ("proxy_budget_exceeded", True, 6_000_000))
    check("proxy budget (api): ...summary line", "Proxy traffic: 6.0 MB of 5 MB budget" in text, text[-300:])
    rc, calls, text, (meta, attempt) = run(["--proxy", "http://127.0.0.1:9", "--proxy-budget-mb", "0.001"])
    eq("proxy budget (api): the API alone goes direct -> not metered, not stopped",
       (meta["proxy_bytes"], meta["proxy_budget_exceeded"], "Proxy traffic" in text), (None, False, False))
    # The category page through the proxy is metered, and a spent budget stops the API sweep too.
    with mock.patch.object(api_scraper, "read_listing_page",
                           lambda args, pool, log: (proxy_meter.current().add(2_000_000),
                                                    {"state": "listing", "final_url": args.url,
                                                     "context": {"group_id": "sofa", "key": None,
                                                                 "currency": None}})[1]):
        rc, calls, text, (meta, attempt) = run(["--url", "https://www.potterybarn.com/shop/furniture/sofa/",
                                                "--proxy", "http://127.0.0.1:9", "--proxy-budget-mb", "1"])
    eq("proxy budget (api): spent on the category page -> no API page, exit 5", (rc, calls), (5, []))
    eq("proxy budget (api): ...attempt sidecar", (attempt["stop_reason"], attempt["proxy_bytes"]),
       ("proxy_budget_exceeded", 2_000_000))


def test_proxy_budget_browser_bridge():
    import browser_bridge
    import proxy_meter
    import proxy_pool
    payload = json.loads(fixture("browse_sofa_p1.json"))
    doc = "<html><head></head><body><pre>%s</pre></body></html>" % (
        json.dumps(payload).replace("&", "&amp;").replace("<", "&lt;"))
    other = json.loads(fixture("browse_sofa_p1.json"))
    for r in other["response"]["results"]:
        r["data"]["id"] = r["data"]["id"] + "-2"
    doc2 = "<html><head></head><body><pre>%s</pre></body></html>" % (
        json.dumps(other).replace("&", "&amp;").replace("<", "&lt;"))

    class Metered(StubDriver):
        cost = 5000

        def navigate(self, url):
            proxy_meter.current().add(self.cost)
            return super().navigate(url)

    def run(documents, argv, statuses=None):
        driver = Metered(documents, statuses)
        tmp = tempfile.mkdtemp()
        try:
            with mock.patch.object(proxy_pool, "precheck_proxy", lambda *a, **k: None):
                rc, text = quiet(browser_bridge.run, _bridge_args(
                    ["--mode", "category", "--group-id", "sofa", "--pages", "3", "--delay", "0",
                     "--out", tmp + "/a"] + argv), driver)
        finally:
            proxy_meter.start(None, active=False)
        return rc, driver, text, _sidecars(tmp + "/a")
    rc, driver, text, (meta, attempt) = run([doc, doc2, doc2], ["--proxy", "http://127.0.0.1:9",
                                                                "--proxy-budget-mb", "0.001"])
    eq("proxy budget (browser): one page then the budget -> exit 6, no second page", (rc, len(driver.documents)), (6, 2))
    eq("proxy budget (browser): ...sidecar", (meta["stop_reason"], meta["proxy_bytes"], meta["proxy_budget_exceeded"]),
       ("proxy_budget_exceeded", 5000, True))
    check("proxy budget (browser): ...summary line", "Proxy traffic: 0.0 MB of 0.001 MB budget" in text, text[-300:])
    rc, driver, text, (meta, attempt) = run([fixture("blocked_403_scraping_browser.html")],
                                            ["--proxy", "http://127.0.0.1:9", "--proxy-budget-mb", "0.001"], [403])
    eq("proxy budget (browser): a refused page after the budget is 5, not 3",
       (rc, attempt["stop_reason"]), (5, "proxy_budget_exceeded"))
    rc, driver, text, (meta, attempt) = run([doc, doc2, doc2], ["--cdp-endpoint", "ws://127.0.0.1:1",
                                                                "--proxy-budget-mb", "0.001"])
    eq("proxy budget (browser): over CDP nothing is metered", (meta["proxy_bytes"], "Proxy traffic" in text),
       (None, False))


def test_proxy_budget_finish_precedence():
    import proxy_meter
    try:
        for rows, blocked, reason, want in (([W.Product(sku="1")], True, "blocked", 6), ([], True, "blocked", 5),
                                            ([W.Product(sku="1")], False, "completed", 6), ([], False, "completed", 5)):
            proxy_meter.start(0.001, active=True)
            proxy_meter.current().add(5000)
            tmp = tempfile.mkdtemp()
            rc, _ = quiet(W.finish_run, rows, tmp + "/o", "json", False, blocked=blocked, stop_reason=reason,
                          pages_requested=2, pages_completed=1, start_url="u", final_url="u")
            _, attempt = _sidecars(tmp + "/o")
            eq("proxy budget: finish_run over %s/%d rows -> %d" % (reason, len(rows), want),
               (rc, attempt["stop_reason"], attempt["proxy_budget_exceeded"]), (want, "proxy_budget_exceeded", True))
    finally:
        proxy_meter.start(None, active=False)


def test_proxy_budget_catalog_walk():
    import catalog_walk
    import proxy_meter
    index = b"<sitemapindex><sitemap><loc>https://www.potterybarn.com/a.xml</loc></sitemap>" \
            b"<sitemap><loc>https://www.potterybarn.com/b.xml</loc></sitemap></sitemapindex>"
    files = b"<urlset><url><loc>https://www.potterybarn.com/shop/furniture/sofa/</loc></url></urlset>"
    asked = []

    class Session:
        def __init__(self):
            self.headers, self.proxies, self.hooks = {}, {}, {"response": []}

        def get(self, url, **k):
            asked.append(url)
            proxy_meter.current().add(3_000_000)
            r = mock.MagicMock(status_code=200, content=index if url == catalog_walk.SHOP_INDEX else files)
            return r
    import requests as _requests
    try:
        with mock.patch.object(_requests, "Session", Session):
            env = {"POTTERYBARN_PROXY": "http://127.0.0.1:9"}
            with mock.patch.dict(os.environ, env):
                rc, text = quiet(catalog_walk.main, ["categories", "--via-proxy", "--proxy-budget-mb", "5"])
            eq("catalog_walk: the budget stops the walk, targets kept -> 6, no file after it", (rc, len(asked)), (6, 2))
            check("catalog_walk: ...prints the summary line", "Proxy traffic: 6.0 MB of 5 MB budget" in text, text[-300:])
            asked.clear()
            rc, text = quiet(catalog_walk.main, ["categories", "--proxy-budget-mb", "0.001"])
            check("catalog_walk: no proxy, no budget", rc == 0 and len(asked) == 3 and "Proxy traffic" not in text,
                  (rc, asked, text[-200:]))
    finally:
        proxy_meter.start(None, active=False)


def test_proxy_budget_flag_everywhere():
    import api_scraper
    import browser_bridge
    import catalog_walk
    import http_scraper
    parsers = {
        "browser engines": lambda argv: browser_bridge.build_parser("t").parse_args(["--url", "u"] + argv),
        "http_scraper": lambda argv: http_scraper.parse_args(["--url", "https://www.potterybarn.com/products/x/"] + argv),
        "api_scraper": lambda argv: api_scraper.parse_args(["--group-id", "g"] + argv),
        "catalog_walk": lambda argv: catalog_walk.main(["categories"] + argv),
    }
    for name, parse in parsers.items():
        if name != "catalog_walk":
            eq("--proxy-budget-mb defaults to 10 (%s)" % name, parse([]).proxy_budget_mb, 10)
        for bad in ("-1", "lots"):
            try:
                rc, text = quiet(parse, ["--proxy-budget-mb", bad])
            except SystemExit as exc:
                rc = exc.code
            eq("--proxy-budget-mb %s is a usage error (%s)" % (bad, name), rc, 2)
    check("browser engines document --proxy-budget-mb", "--proxy-budget-mb" in browser_bridge_help())
    for name in ("browser_bridge", "http_scraper", "api_scraper", "catalog_walk"):
        source = open(os.path.join(HERE, name + ".py"), encoding="utf-8").read()
        check("%s starts the run's meter" % name, "proxy_meter.start(" in source)


def test_proxy_meter_wiring_per_engine():
    """Each engine attaches the meter only to a LOCAL browser behind a proxy."""
    import browser_bridge
    import proxy_meter
    try:
        import playwright_scraper
    except ImportError:
        playwright_scraper = None
        SKIPS.append("meter wiring (playwright absent)")
    if playwright_scraper is not None:
        class Ctx:
            def __init__(self):
                self.events, self.routes = [], []

            def on(self, name, fn):
                self.events.append(name)

            def route(self, pattern, fn):
                self.routes.append(fn)

            def new_page(self):
                return mock.MagicMock()

        class PW:
            def __init__(self):
                self.ctx = Ctx()
                self.chromium = self

            def start(self):
                return self

            def launch(self, **kw):
                return self

            def new_context(self, **kw):
                return self.ctx

        for argv, want_events, want_routes in (([], True, 2), (["--proxy-budget-mb", "0"], True, 1),
                                               (["--load-media"], True, 1), (None, False, 0)):
            pw = PW()
            args = browser_bridge.build_parser("t").parse_args(["--group-id", "g"] + (argv or []))
            args.proxy = None if argv is None else "http://127.0.0.1:9"
            args.proxy_file = None
            proxy_meter.start(args.proxy_budget_mb, active=argv is not None)
            with mock.patch.object(playwright_scraper, "sync_playwright", lambda: pw):
                playwright_scraper.PlaywrightDriver(args).start()
            eq("meter wiring (playwright %r): events, routes" % argv,
               (sorted(set(pw.ctx.events)) == ["requestfailed", "requestfinished"], len(pw.ctx.routes)),
               (want_events, want_routes))
            if want_routes == 2:
                check("meter wiring (playwright): the budget route is registered last (asked first)",
                      pw.ctx.routes[-1] == proxy_meter.current().playwright_budget_route)
    try:
        import selenium_scraper
    except ImportError:
        selenium_scraper = None
        SKIPS.append("meter wiring (selenium absent)")
    if selenium_scraper is not None:
        for proxied in (True, False):
            class Driver:
                def __init__(self, *a, options=None, **k):
                    self.options = options

                def set_page_load_timeout(self, t):
                    pass

                def execute_cdp_cmd(self, *a):
                    pass

                def get_log(self, kind):
                    return []
            args = browser_bridge.build_parser("t").parse_args(["--group-id", "g"])
            args.proxy, args.proxy_file, args.cdp_endpoint = ("http://127.0.0.1:9" if proxied else None), None, None
            proxy_meter.start(10, active=proxied)
            with mock.patch.object(selenium_scraper.webdriver, "Chrome", Driver):
                d = selenium_scraper.SeleniumDriver(args)
                d.start()
            caps = d._driver.options.to_capabilities().get("goog:loggingPrefs", {})
            eq("meter wiring (selenium, proxy=%s): performance log + tee" % proxied,
               (caps.get("performance") == "ALL", hasattr(d._driver, "_proxy_meter_poll")), (proxied, proxied))
    source = open(os.path.join(HERE, "puppeteer_scraper.py"), encoding="utf-8").read()
    check("meter wiring: puppeteer_scraper attaches the CDP counter behind a local proxy only",
          "attach_pyppeteer(self._page)" in source and "if pool:" in source.split("attach_pyppeteer")[0][-200:])
    proxy_meter.start(None, active=False)


def test_canary_reports_proxy_traffic():
    if not os.path.isdir(os.path.join(HERE, ".github")):
        SKIPS.append("canary (no .github in this tree)")
        return
    text = open(os.path.join(HERE, ".github", "workflows", "canary.yml"), encoding="utf-8").read()
    joined = text.replace("\\\n", " ")
    product = [line for line in joined.splitlines() if "http_scraper.py" in line and "--out" in line]
    check("canary: the proxied product run passes --proxy-budget-mb 10",
          product and all("--proxy-budget-mb 10" in line for line in product), product)
    head, _, rest = text.partition("- name: Proxy traffic")
    step = rest.split("- name:", 1)[0]
    check("canary: a 'Proxy traffic' step follows the proxied product run",
          bool(rest) and "- name: Product page — live" in head and "always()" in step
          and 'python3 .github/proxy_traffic_summary.py canary_product "live (product)" 10' in step, step)
    script = os.path.join(HERE, ".github", "proxy_traffic_summary.py")
    with tempfile.TemporaryDirectory() as tmp:
        summary = os.path.join(tmp, "summary.md")
        env = dict(os.environ, GITHUB_STEP_SUMMARY=summary)

        def summarise(meta=None, attempt=None):
            for suffix, data in ((".meta.json", meta), (".latest_attempt.meta.json", attempt)):
                path = os.path.join(tmp, "canary_product" + suffix)
                if os.path.exists(path):
                    os.unlink(path)
                if data is not None:
                    open(path, "w").write(json.dumps(data))
            proc = subprocess.run([sys.executable, script, "canary_product", "live (product)", "10"], cwd=tmp,
                                  env=env, capture_output=True, text=True, timeout=60)
            last = open(summary).read().splitlines()[-1] if os.path.exists(summary) else ""
            return proc, last
        proc, last = summarise(None, {"proxy_bytes": 4_321_000, "proxy_budget_exceeded": False, "finished_at": "2"})
        eq("canary summary: the line", (proc.returncode, last), (0, "**live (product)**: proxy traffic 4.3 MB of 10 MB"))
        proc, last = summarise(None, {"proxy_bytes": 10_200_000, "proxy_budget_exceeded": True, "finished_at": "3"})
        check("canary summary: budget exceeded -> red with the ::error:: line",
              proc.returncode == 1 and "::error::stopped: proxy budget 10 MB exceeded" in proc.stdout, proc.stdout)
        # This repo writes ISO-8601 finished_at: the newer sidecar wins, and a
        # sidecar without one is ordered, not a TypeError.
        proc, last = summarise({"proxy_bytes": 1, "proxy_budget_exceeded": False,
                                "finished_at": "2026-10-21T08:00:00+00:00"},
                               {"proxy_bytes": 10_200_000, "proxy_budget_exceeded": True,
                                "finished_at": "2026-10-21T09:00:00+00:00"})
        check("canary summary: ISO finished_at -> the newer sidecar is the run's", proc.returncode == 1, proc.stderr)
        proc, last = summarise({"proxy_bytes": 1, "proxy_budget_exceeded": False},
                               {"proxy_bytes": 2_000_000, "proxy_budget_exceeded": False,
                                "finished_at": "2026-10-21T09:00:00Z"})
        check("canary summary: a missing finished_at beside an ISO one does not crash",
              proc.returncode == 0 and last == "**%s**: proxy traffic 2.0 MB of 10 MB" % 'live (product)', (proc.stderr, last))
        proc, last = summarise()
        check("canary summary: no sidecar is reported, not a crash", proc.returncode == 0 and "not recorded" in last)


# ---------------------------------------------------------------------------
# 2Captcha fingerprint (Playwright, local browser only)
# ---------------------------------------------------------------------------

def _fp_fixture():
    with open(os.path.join(FIXTURES, "fingerprint_chromium.json"), encoding="utf-8") as fh:
        return json.load(fh)


def test_fingerprint_fields_come_from_where_a_real_response_keeps_them():
    """Read off a real response: the docs' abridged examples put the UA at
    userAgent.value and WebGL at webgl.vendor, and a real response has
    neither — a client written from the examples applies nothing."""
    import fingerprint_client as F
    fp = _fp_fixture()
    eq("fingerprint: every applied field is found in a real response", F.missing_fields(fp), [])
    kw = F.playwright_context_kwargs(fp)
    eq("fingerprint: user agent from userAgent.userAgent", kw.get("user_agent"),
       fp["userAgent"]["userAgent"])
    eq("fingerprint: the response's own locale, not one built from the country",
       kw.get("locale"), "de-DE")
    eq("fingerprint: timezone from intl.timeZone", kw.get("timezone_id"), "Europe/Berlin")
    eq("fingerprint: screen", kw.get("screen"), {"width": 1366, "height": 768})
    eq("fingerprint: the viewport is the stated outer window, not the screen",
       kw.get("viewport"), {"width": 1366, "height": 648})
    eq("fingerprint: device scale factor", kw.get("device_scale_factor"), 1.25)
    script = F.playwright_init_script(fp)
    check("fingerprint: WebGL vendor from glParameters[37445]",
          json.dumps(fp["webgl"]["glParameters"]["37445"]) in script)
    check("fingerprint: WebGL renderer from glParameters[37446]",
          json.dumps(fp["webgl"]["glParameters"]["37446"]) in script)
    o = F.user_agent_override(fp)
    check("fingerprint: client hints are built", o is not None)
    eq("fingerprint: the override carries the same UA", o["userAgent"], fp["userAgent"]["userAgent"])
    eq("fingerprint: hint brands", [b["brand"] for b in o["userAgentMetadata"]["brands"]],
       ["Not;A=Brand", "Chromium", "Google Chrome"])
    eq("fingerprint: hint platform", o["userAgentMetadata"]["platform"], "Windows")
    eq("fingerprint: hint full version", o["userAgentMetadata"]["fullVersion"], "150.0.7871.47")
    eq("fingerprint: Accept-Language from intl.languages", o["acceptLanguage"], "de-DE,de,en-US,en")
    eq("fingerprint: navigator.platform", o["platform"], "Win32")
    eq("fingerprint: no hints without hint metadata",
       F.user_agent_override({"userAgent": {"userAgent": "Mozilla/5.0 x"}}), None)
    # The read-back comparison: equal values pass, a changed one is named.
    seen = {"userAgent": kw["user_agent"], "platform": "Win32", "language": "de-DE",
            "timeZone": "Europe/Berlin", "hardwareConcurrency": 20, "deviceMemory": 16,
            "uaDataPlatform": "Windows", "screen": [1366, 768],
            "uaDataBrands": ["Not;A=Brand/8", "Chromium/150", "Google Chrome/150"]}
    eq("fingerprint: a page reporting the fingerprint has no mismatch",
       F.readback_mismatches(fp, seen), [])
    seen["uaDataBrands"] = ["Chromium/156"]
    mism = F.readback_mismatches(fp, seen)
    check("fingerprint: real client hints under a fingerprint UA are a mismatch",
          len(mism) == 1 and mism[0].startswith("uaDataBrands"), "(got %r)" % mism)


class _FakeFpResp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


def test_fingerprint_refusal_is_named_and_never_cached_or_leaked():
    """HOME is pointed at an empty directory, so a fingerprint cached by an
    earlier real run cannot answer instead of the refusal under test."""
    import fingerprint_client as F
    import requests
    key = "0123456789abcdef" * 2
    calls = []
    saved_get, saved_home = F.requests.get, os.environ.get("HOME")
    with tempfile.TemporaryDirectory() as home:
        os.environ["HOME"] = home
        try:
            def refuse(url, params=None, timeout=None):
                calls.append(params)
                return _FakeFpResp(403, {"errorId": 2002, "errorCode": "ERROR_FINGERPRINT_PLAN_REQUIRED",
                                         "errorDescription": "No active fingerprint plan is assigned to this account."})
            F.requests.get = refuse
            check("fingerprint: the cache lives under the CURRENT home", F.default_cache_dir().startswith(home))
            try:
                F.get_fingerprint(key, tags="Windows", country="us")
                check("fingerprint: a 403 raises", False)
            except F.FingerprintError as exc:
                check("fingerprint: the refusal names the API's error code",
                      "ERROR_FINGERPRINT_PLAN_REQUIRED" in str(exc), "(got %r)" % str(exc))
                check("fingerprint: the refusal never carries the key", key not in str(exc))
            eq("fingerprint: the request went out (no cache answered)", len(calls), 1)
            eq("fingerprint: one tag and the country were sent",
               (calls[0].get("tags"), calls[0].get("country")), ("Windows", "us"))
            check("fingerprint: nothing was cached from a refusal", not os.path.exists(F.default_cache_dir()))

            def explode(url, params=None, timeout=None):
                raise requests.ConnectionError("HTTPSConnectionPool: /fingerprint/random?format=chromium&key=%s" % key)
            F.requests.get = explode
            try:
                F.get_fingerprint(key, cache_dir=None)
            except F.FingerprintError as exc:
                check("fingerprint: a connection error is redacted", key not in str(exc) and "key=***" in str(exc))
            try:
                F.get_fingerprint(key, tags="Windows,Chrome", cache_dir=None)
                check("fingerprint: a tag list is refused before it is billed", False)
            except F.FingerprintError:
                check("fingerprint: a tag list is refused before it is billed", True)

            F.requests.get = lambda url, params=None, timeout=None: _FakeFpResp(200, _fp_fixture())
            fp = F.get_fingerprint(key, tags="Windows", country="de")
            F.requests.get = explode
            again = F.get_fingerprint(key, tags="Windows", country="de")
            eq("fingerprint: a second run with the same flags is served from the cache",
               again.get("id"), fp.get("id"))
            F.requests.get = lambda url, params=None, timeout=None: _FakeFpResp(200, {"id": 1})
            try:
                F.get_fingerprint(key, cache_dir=None)
                check("fingerprint: a 200 with no user agent is an error", False)
            except F.FingerprintError:
                check("fingerprint: a 200 with no user agent is an error", True)
        finally:
            F.requests.get = saved_get
            if saved_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved_home


def test_fingerprint_flags_never_stack_on_the_scraping_browser():
    import browser_bridge
    import env_config
    import fingerprint_client as F
    saved = {k: os.environ.get(k) for k in env_config.ENV_KEYS}
    for k in env_config.ENV_KEYS:
        os.environ[k] = ""
    cdp = "ws://" + "EXAMPLE-LOGIN" + ":" + "EXAMPLE-PASS" + "@cb.2captcha.com:9222"
    proxy = "http://" + "EXAMPLE-LOGIN" + ":" + "EXAMPLE-PASS" + "@proxy.example:8080"
    url = ["--url", "https://www.potterybarn.com/products/delaney-marble-end-table/"]
    key = ["--twocaptcha-key", "EXAMPLE-KEY"]

    def parser():
        p = browser_bridge.build_parser("x")
        F.add_arguments(p)
        return p
    try:
        a, _ = quiet(browser_bridge.parse_args, parser(), url + ["--fingerprint"] + key)
        check("--fingerprint parses", a.fingerprint and a.cdp_endpoint is None)
        eq("--fp-tags defaults to one tag", a.fp_tags, "Windows")
        for argv, why in ((["--fingerprint", "--cdp-endpoint", cdp] + key, "a typed --cdp-endpoint"),
                          (["--fingerprint"], "no TWOCAPTCHA_KEY")):
            try:
                quiet(browser_bridge.parse_args, parser(), url + argv)
                check("--fingerprint refused with %s" % why, False)
            except SystemExit as exc:
                eq("--fingerprint refused with %s (exit 2)" % why, exc.code, 2)
        os.environ["POTTERYBARN_CDP_ENDPOINT"] = cdp
        os.environ["POTTERYBARN_PROXY"] = proxy
        b, _ = quiet(browser_bridge.parse_args, parser(), url + ["--fingerprint"] + key)
        eq("--fingerprint: an endpoint from the environment is dropped for the run", b.cdp_endpoint, None)
        eq("...before the proxy check, so the local browser keeps the proxy", b.proxy, proxy)
        c, _ = quiet(browser_bridge.parse_args, parser(), url)
        eq("without --fingerprint the environment's endpoint is used", c.cdp_endpoint, cdp)
        os.environ["POTTERYBARN_CDP_ENDPOINT"] = ""
        os.environ["POTTERYBARN_PROXY"] = ""
        try:
            quiet(browser_bridge.parse_args, browser_bridge.build_parser("x"),
                  url + ["--fingerprint"] + key)
            check("an engine without the flags refuses --fingerprint", False)
        except SystemExit as exc:
            eq("an engine without the flags refuses --fingerprint (exit 2)", exc.code, 2)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_fingerprint_facts_reach_the_run_metadata():
    import browser_bridge
    doc = "<html><body><pre>%s</pre></body></html>" % json.dumps(_browse_payload([], 0))
    drv = StubDriver([doc])
    drv.fingerprint_facts = {"id": 5573997, "client_hints": True, "mismatches": []}
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "o")
        quiet(browser_bridge.run, _bridge_args(
            ["--mode", "category", "--group-id", "sofa", "--pages", "1", "--delay", "0",
             "--allow-empty", "--out", out]), drv)
        with open(out + ".meta.json", encoding="utf-8") as fh:
            meta = json.load(fh)
    eq("the fingerprint applied is recorded in the run metadata",
       (meta.get("transport_facts") or {}).get("fingerprint", {}).get("id"), 5573997)


def test_fingerprint_is_applied_to_a_real_local_chromium():
    """Launches the installed Chromium with the fixture fingerprint against
    a loopback server, and reads back what the page and the request headers
    report. Skipped where Playwright or its Chromium is not installed."""
    try:
        import playwright_scraper
        from playwright.sync_api import sync_playwright  # noqa: F401
    except Exception:
        SKIPS.append("fingerprint on a real Chromium (playwright absent)")
        return
    import http.server
    import threading
    import browser_bridge
    import fingerprint_client as F
    seen_headers = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_headers.update({k.lower(): v for k, v in self.headers.items()})
            body = b"<html><body>ok</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            # Ask for the full hint set, as a site that uses them would.
            self.send_header("Accept-CH", "Sec-CH-UA-Platform-Version, Sec-CH-UA-Full-Version-List")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/" % srv.server_port
    fp = _fp_fixture()
    p = browser_bridge.build_parser("x")
    F.add_arguments(p)
    # parse_args of argparse itself: no .env is read into this test.
    args = p.parse_args(["--fingerprint", "--twocaptcha-key", "unused", "--fp-country", "de",
                         "--solve-captcha", "never", "--timeout", "30"])
    drv = playwright_scraper.PlaywrightDriver(args)
    saved_get = F.get_fingerprint
    F.get_fingerprint = lambda *a, **k: fp
    try:
        try:
            quiet(drv.start)
        except Exception as exc:  # noqa: BLE001
            SKIPS.append("fingerprint on a real Chromium (cannot launch: %s)"
                         % str(exc).splitlines()[0][:80])
            return
        drv.navigate(url)
        drv.navigate(url)   # the second request carries the hints asked for by Accept-CH
        facts = drv.fingerprint_facts
        eq("live: the page reports every checked fingerprint field", facts["mismatches"], [])
        check("live: client hints were set", facts["client_hints"])
        eq("live: User-Agent header", seen_headers.get("user-agent"), fp["userAgent"]["userAgent"])
        check("live: Sec-CH-UA names the fingerprint's Chrome",
              '"Google Chrome";v="150"' in seen_headers.get("sec-ch-ua", ""), "(got %r)" % seen_headers.get("sec-ch-ua"))
        eq("live: Sec-CH-UA-Platform", seen_headers.get("sec-ch-ua-platform"), '"Windows"')
        check("live: Accept-Language from the fingerprint",
              seen_headers.get("accept-language", "").startswith("de-DE"), "(got %r)" % seen_headers.get("accept-language"))
        gl = drv._page.evaluate("""() => { const c = document.createElement('canvas').getContext('webgl');
            return c ? c.getParameter(37446) : null; }""")
        check("live: WebGL renderer string (or no WebGL in this headless build)",
              gl in (None, fp["webgl"]["glParameters"]["37446"]), "(got %r)" % gl)
    finally:
        F.get_fingerprint = saved_get
        quiet(drv.stop)
        srv.shutdown()


def browser_bridge_help():
    import browser_bridge
    return browser_bridge.build_parser("t").format_help()


def main():
    isolate_from_dotenv()
    tests = [v for k, v in sorted(globals().items(), key=lambda kv: 0) if k.startswith("test_") and callable(v)]
    for test in tests:
        try:
            test()
        except Exception as exc:  # noqa: BLE001
            import traceback
            FAILURES.append("%s raised %s: %s" % (test.__name__, type(exc).__name__, exc))
            print("FAIL %s raised" % test.__name__)
            traceback.print_exc()
    print("\n%d passed, %d failed, %d skipped" % (len(PASSES), len(FAILURES), len(SKIPS)))
    for skip in SKIPS:
        print("  skipped: %s" % skip)
    for failure in FAILURES:
        print("  FAILED: %s" % failure)
    if os.environ.get("EXPECT_NO_SKIPS_FOR"):
        wanted = os.environ["EXPECT_NO_SKIPS_FOR"]
        if any(s.startswith(wanted) for s in SKIPS):
            print("  FAILED: %s was expected to be installed and was skipped" % wanted)
            return 1
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
