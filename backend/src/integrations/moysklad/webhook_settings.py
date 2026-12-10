import re

import config
from src.normalize import coerce_uuid


FULFILLMENT_ENTITIES = frozenset({"demand", "salesreturn", "paymentout", "cashout"})


def direct_key_digest():
    digest = config.ORDER_SYNC_MS_DIRECT_KEY_SHA256 or ""
    return digest if re.fullmatch(r"[a-f0-9]{64}", digest) else None


def webhook_account():
    if len(config.ORDER_SYNC_MS_WEBHOOK_SECRET or "") >= 32 or direct_key_digest():
        return coerce_uuid(config.ORDER_SYNC_MS_ACCOUNT_ID)
    return None
