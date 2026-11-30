import re
from typing import Literal
from urllib.parse import urlsplit


def amocrm_record_url(
    base_url: str | None, entity: Literal["contacts", "leads"], record_id: int | None,
) -> str | None:
    if record_id is None or record_id <= 0:
        return None
    try:
        origin = urlsplit((base_url or "").strip())
        host = origin.hostname or ""
    except ValueError:
        return None
    if origin.scheme != "https" or origin.netloc.lower() != host or not re.fullmatch(r"[a-z0-9-]+\.amocrm\.ru", host):
        return None
    return f"https://{host}/{entity}/detail/{record_id}"
