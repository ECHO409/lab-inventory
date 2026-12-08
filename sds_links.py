from urllib.parse import quote_plus


def _normalized_name(name):
    return " ".join(str(name or "").strip().split())


def find_sds_url(name):
    """Build a Fisher Scientific catalog search for the exact inventory item."""
    clean_name = _normalized_name(name)
    if not clean_name:
        clean_name = "laboratory chemical"
    query = quote_plus(clean_name)
    return f"https://www.fishersci.com/us/en/catalog/search/products?keyword={query}"
