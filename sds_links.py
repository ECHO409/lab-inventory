def _normalized_name(name):
    return " ".join(str(name or "").strip().split())


def find_sds_url(name):
    """No generated vendor URL is reliable; require an uploaded official PDF."""
    return None
