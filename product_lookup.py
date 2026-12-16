"""Safe, review-only extraction of product fields from public product pages."""
import ipaddress
import json
import re
import socket
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urljoin
from urllib.request import (HTTPRedirectHandler, Request, build_opener,
                            HTTPHandler, HTTPSHandler)


MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 4


class ProductPageLookupError(ValueError):
    pass


def _validate_public_url(url):
    parsed = urlsplit((url or "").strip())
    try:
        port = parsed.port
    except ValueError:
        raise ProductPageLookupError("That product page link has an invalid port.")
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ProductPageLookupError("Enter a public product page link that starts with http:// or https://.")
    if parsed.username or parsed.password or port not in {None, 80, 443}:
        raise ProductPageLookupError("That product page link is not allowed.")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        raise ProductPageLookupError("That product page link is not public.")
    if host == "google.com" or host.startswith("google.") or ".google." in host:
        raise ProductPageLookupError("Paste the manufacturer or supplier product page, not the Google results page.")
    try:
        addresses = {ipaddress.ip_address(host)} if re.fullmatch(r"[0-9a-fA-F:.]+", host) else {
            ipaddress.ip_address(answer[4][0])
            for answer in socket.getaddrinfo(host, port or (443 if parsed.scheme == "https" else 80),
                                             type=socket.SOCK_STREAM)
        }
    except (OSError, ValueError):
        raise ProductPageLookupError("The product page host could not be reached.")
    if not addresses or any(not address.is_global for address in addresses):
        raise ProductPageLookupError("That product page must use a public internet address.")
    return parsed


class _PublicRedirects(HTTPRedirectHandler):
    def __init__(self):
        self.redirect_count = 0

    def redirect_request(self, request, fp, code, message, headers, new_url):
        self.redirect_count += 1
        if self.redirect_count > MAX_REDIRECTS:
            raise ProductPageLookupError("The product page redirected too many times.")
        _validate_public_url(urljoin(request.full_url, new_url))
        return super().redirect_request(request, fp, code, message, headers, new_url)


class _ProductHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.jsonld = []
        self.meta = {}
        self.title = []
        self._capture_jsonld = False
        self._capture_title = False
        self._script_parts = []

    def handle_starttag(self, tag, attrs):
        attributes = {key.lower(): value for key, value in attrs if key and value is not None}
        if tag.lower() == "meta":
            key = (attributes.get("property") or attributes.get("name") or "").strip().lower()
            content = (attributes.get("content") or "").strip()
            if key and content:
                self.meta.setdefault(key, content)
        elif tag.lower() == "script":
            self._capture_jsonld = "ld+json" in attributes.get("type", "").lower()
            self._script_parts = []
        elif tag.lower() == "title":
            self._capture_title = True

    def handle_endtag(self, tag):
        if tag.lower() == "script" and self._capture_jsonld:
            self.jsonld.append("".join(self._script_parts))
            self._script_parts = []
            self._capture_jsonld = False
        elif tag.lower() == "title":
            self._capture_title = False

    def handle_data(self, data):
        if self._capture_jsonld:
            self._script_parts.append(data)
        if self._capture_title:
            self.title.append(data)


def _product_nodes(value):
    if isinstance(value, list):
        for entry in value:
            yield from _product_nodes(entry)
    elif isinstance(value, dict):
        kinds = value.get("@type", [])
        if isinstance(kinds, str):
            kinds = [kinds]
        if any(str(kind).split("/")[-1].lower() in {"product", "productgroup", "individualproduct", "productmodel"}
               for kind in kinds):
            yield value
        for key in ("@graph", "mainEntity", "mainEntityOfPage", "hasVariant"):
            if key in value:
                yield from _product_nodes(value[key])


def _as_text(value):
    if isinstance(value, dict):
        return str(value.get("name") or value.get("value") or "").strip()
    if isinstance(value, list):
        return _as_text(value[0]) if value else ""
    return str(value or "").strip()


def _extract_product(nodes, meta, title, code):
    products = []
    for raw in nodes:
        for item in _product_nodes(raw):
            sku = _as_text(item.get("sku") or item.get("mpn"))
            gtin = _as_text(item.get("gtin14") or item.get("gtin13") or item.get("gtin12") or item.get("gtin8"))
            match = bool(code and code.casefold() in {sku.casefold(), gtin.casefold(),
                                                      _as_text(item.get("productID")).casefold()})
            brand = _as_text(item.get("brand") or item.get("manufacturer"))
            products.append({
                "name": _as_text(item.get("name")), "sku": sku, "barcode": gtin,
                "manufacturer": brand, "category": _as_text(item.get("category")),
                "description": _as_text(item.get("description")),
                "size": _as_text(item.get("size") or item.get("weight") or item.get("packageSize")),
                "code_match": match,
            })
    if products:
        product = next((item for item in products if item["code_match"]), products[0])
        if not product["name"]:
            product["name"] = title
        return product

    fallback_name = (meta.get("og:title") or meta.get("twitter:title") or title or "").strip()
    fallback_sku = (meta.get("product:retailer_item_id") or meta.get("sku") or "").strip()
    fallback_brand = (meta.get("product:brand") or meta.get("brand") or "").strip()
    fallback_description = (meta.get("og:description") or meta.get("description") or
                            meta.get("twitter:description") or "").strip()
    if not fallback_name and not fallback_description:
        raise ProductPageLookupError("That page did not publish readable product details. Try the manufacturer product page.")
    return {"name": fallback_name, "sku": fallback_sku, "barcode": "",
            "manufacturer": fallback_brand, "category": "", "description": fallback_description,
            "size": "", "code_match": False}


def fetch_product_page_draft(url, code=""):
    parsed = _validate_public_url(url)
    safe_url = parsed.geturl()
    redirects = _PublicRedirects()
    opener = build_opener(redirects, HTTPHandler(), HTTPSHandler())
    request = Request(safe_url, headers={
        "User-Agent": "MSU-NPRDC-StockCatalog/1.0 (product detail preview)",
        "Accept": "text/html,application/xhtml+xml;q=0.9",
    })
    try:
        with opener.open(request, timeout=8) as response:
            content_type = response.headers.get_content_type().lower()
            if content_type not in {"text/html", "application/xhtml+xml"}:
                raise ProductPageLookupError("That link does not point to an HTML product page.")
            payload = response.read(MAX_PAGE_BYTES + 1)
            final_url = response.geturl()
            charset = response.headers.get_content_charset() or "utf-8"
    except ProductPageLookupError:
        raise
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
        raise ProductPageLookupError("Could not read that product page. Check the link or enter the details manually.") from exc
    if len(payload) > MAX_PAGE_BYTES:
        raise ProductPageLookupError("That product page is too large to inspect safely.")
    try:
        html = payload.decode(charset, errors="replace")
    except LookupError:
        html = payload.decode("utf-8", errors="replace")
    parser = _ProductHTMLParser()
    parser.feed(html)
    nodes = []
    for script in parser.jsonld:
        try:
            nodes.append(json.loads(script))
        except (TypeError, ValueError):
            continue
    title = " ".join(" ".join(parser.title).split())
    product = _extract_product(nodes, parser.meta, title, (code or "").strip())
    product["source_url"] = final_url
    product["source_host"] = urlsplit(final_url).hostname or ""
    return product
