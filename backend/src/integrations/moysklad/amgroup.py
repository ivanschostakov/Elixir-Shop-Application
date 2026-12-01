import re
from urllib.parse import urlsplit

import config
from fastapi import HTTPException

from .client.common import CUSTOMER_ORDER_ATTR_IDS


def uses_amgroup(order):
    return (getattr(order, "checkout_snapshot", None) or {}).get("crm_order_owner") == "amgroup"


def linked_lead_id(customer_order):
    values = [row.get("value") for row in customer_order.get("attributes") or []
              if row.get("id") == CUSTOMER_ORDER_ATTR_IDS["deal_link"] and row.get("value") not in (None, "")]
    if not values:
        return None
    if len(values) != 1 or not isinstance(values[0], str):
        raise HTTPException(409, "Ambiguous amoCRM link on the MoySklad order")
    try:
        link = urlsplit(values[0].strip())
        base = urlsplit(config.AMOCRM_BASE_URL)
        match = re.fullmatch(r"/leads/detail/([1-9][0-9]{0,18})/?", link.path)
        if (link.scheme == "https" and link.hostname and link.hostname == base.hostname
                and (link.port if link.port is not None else 443) == (base.port if base.port is not None else 443)
                and link.username is None and link.password is None
                and match and int(match[1]) <= 2**63 - 1):
            return int(match[1])
    except ValueError:
        pass
    raise HTTPException(409, "Invalid amoCRM link on the MoySklad order")
