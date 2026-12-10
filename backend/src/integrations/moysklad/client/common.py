import logging
from config import MOY_SKLAD_BALANCE_CONSENT_ATTRIBUTE_ID, MOY_SKLAD_BALANCE_AMOUNT_ATTRIBUTE_ID, MOY_SKLAD_BASE_URL
from config import MOY_SKLAD_ORDER_RECIPIENT_NAME_ATTRIBUTE_ID, MOY_SKLAD_ORDER_RECIPIENT_PHONE_ATTRIBUTE_ID
from src.normalize import coerce_uuid, optional_str


logger = logging.getLogger(__name__)


MOY_SKLAD_API_BASE_URL = (optional_str(MOY_SKLAD_BASE_URL) or "https://api.moysklad.ru/api/remap/1.2").rstrip("/")


CUSTOMER_ORDER_ATTR_IDS: dict[str, str] = {
    "payment_method": "a47a457d-13e4-11f1-0a80-15c80013f10c",
    "delivery_method": "a47a4700-13e4-11f1-0a80-15c80013f10d",
    "promo_code": "a47a48ae-13e4-11f1-0a80-15c80013f10f",
    "delivery_cost": "a47a4973-13e4-11f1-0a80-15c80013f110",
    "responsible": "a47a4a52-13e4-11f1-0a80-15c80013f111",
    "counterparty_group": "a47a4b57-13e4-11f1-0a80-15c80013f112",
    "deal_link": "a0194a8b-13e7-11f1-0a80-11510020f72d",
    "created_by_widget": "a031e3b6-13e7-11f1-0a80-11510020f734",
    "client_waybill_link": "c559d1f5-537f-11f1-0a80-1b730010ddf0",
    "tracking_number": "c559d4c6-537f-11f1-0a80-1b730010ddf1",
    "site_order_link": "c559d71a-537f-11f1-0a80-1b730010ddf2",
    "delivery_tracking": "6dfc7b81-55c3-11f1-0a80-08cf000a4f89",
    "welcome_discount_rubles": "24db8361-ee8e-11f1-0a80-0c5700052815",
}


CUSTOMER_ORDER_CUSTOMENTITY_ATTR_KEYS = frozenset(("payment_method", "delivery_method", "responsible", "counterparty_group"))

if consent_attribute_id := coerce_uuid(MOY_SKLAD_BALANCE_CONSENT_ATTRIBUTE_ID):
    CUSTOMER_ORDER_ATTR_IDS["balance_consent"] = str(consent_attribute_id)
if amount_attribute_id := coerce_uuid(MOY_SKLAD_BALANCE_AMOUNT_ATTRIBUTE_ID):
    CUSTOMER_ORDER_ATTR_IDS["balance_amount_kopecks"] = str(amount_attribute_id)

for key, configured_id in (("recipient_name", MOY_SKLAD_ORDER_RECIPIENT_NAME_ATTRIBUTE_ID),
                           ("recipient_phone", MOY_SKLAD_ORDER_RECIPIENT_PHONE_ATTRIBUTE_ID)):
    if (attribute_id := coerce_uuid(configured_id)) and str(attribute_id) not in CUSTOMER_ORDER_ATTR_IDS.values():
        CUSTOMER_ORDER_ATTR_IDS[key] = str(attribute_id)
