from decimal import Decimal, ROUND_HALF_UP
from types import SimpleNamespace
from typing import Any
from uuid import UUID
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from src.database.models import Order, Product, Variant
from src.integrations.moysklad.client import MoySkladClient, moysklad_money
from src.integrations.moysklad.rows import synthetic_variant_id
from src.integrations.moysklad.settlement_checkout import order_settlement, money as settlement_money


async def _load_assortment_refs(session: AsyncSession, *, variant_ids: list[int]) -> dict[int, tuple[str, UUID]]:
    if not variant_ids: return {}
    stmt = select(Variant.id, Variant.system_id, Product.system_id) .join(Product, Product.id == Variant.product_id) .where(Variant.id.in_(variant_ids))

    rows = (await session.execute(stmt)).all()
    refs: dict[int, tuple[str, UUID]] = {}
    for variant_id, variant_system_id, product_system_id in rows:
        if variant_system_id is not None and product_system_id is not None and variant_system_id == synthetic_variant_id(product_system_id):
            refs[int(variant_id)] = ("product", product_system_id)
            continue
        if variant_system_id is not None:
            refs[int(variant_id)] = ("variant", variant_system_id)
            continue

        if product_system_id is not None: refs[int(variant_id)] = ("product", product_system_id)
    return refs


def welcome_discount_kopecks(snapshot: dict[str, Any]) -> int:
    benefits = snapshot.get("benefits") or {}
    return sum(moysklad_money(Decimal(row["discount_amount"])) for row in benefits.get("applications", [])
               if row.get("source_kind") == "app_welcome")


def _goods_amounts(order, items):
    v2 = (order.checkout_snapshot or {}).get("ms_position_pricing_version") == 2
    line_amounts = [moysklad_money(Decimal(item.line_total)) for item in items]
    subtotal = sum(line_amounts)
    settlement = order_settlement(order)
    gross = settlement_money(settlement["gross_rubles"]) if settlement else Decimal(order.grand_total)
    target = moysklad_money(gross - Decimal(order.delivery_total))
    if subtotal != moysklad_money(Decimal(order.basket_subtotal)) or not 0 <= target <= subtotal: raise ValueError("Order totals are inconsistent; MoySklad sync requires manual review")
    benefits = (order.checkout_snapshot or {}).get("benefits") or {}
    welcome = welcome_discount_kopecks(order.checkout_snapshot or {})
    if v2 and not settlement and any(
        row.get("source_kind") == "moysklad_settlement" and Decimal(str(row.get("discount_amount") or 0)) != 0
        for row in benefits.get("applications", [])
    ):
        raise ValueError("Cannot include a settlement balance in merchandise prices")
    target += welcome  # First reconstruct the goods after ordinary discounts.
    if target > subtotal:
        raise ValueError("Welcome discount does not match the goods total")
    priced_items = benefits.get("priced_items") or []
    if priced_items:
        priced_by_id = {row["variant_id"]: row for row in priced_items}
        charged_items = [item for item in items if not getattr(item, "is_promotion_gift", False)]
        if len(priced_by_id) != len(charged_items) or any(
            item.variant_id not in priced_by_id or priced_by_id[item.variant_id]["quantity"] != item.quantity
            for item in charged_items):
            raise ValueError("Priced order items do not match the exported order")
        allocated = [0 if getattr(item, "is_promotion_gift", False) else
                     moysklad_money(Decimal(priced_by_id[item.variant_id]["line_total"])) for item in items]
        if sum(allocated) != target:
            raise ValueError("Priced item amounts do not match the order total")
    elif not subtotal: allocated = [0] * len(line_amounts)
    else:
        excluded = set(benefits.get("discount_excluded_product_ids") or [])
        fixed = [amount if getattr(item, "product_id", None) in excluded else 0 for item, amount in zip(items, line_amounts)]
        weights = [amount if not fixed_amount else 0 for amount, fixed_amount in zip(line_amounts, fixed)]
        eligible_subtotal = sum(weights)
        eligible_target = target - sum(fixed)
        if eligible_target < 0 or (eligible_target and not eligible_subtotal):
            raise ValueError("Discount affects excluded products")
        # Allocate whole kopecks, then distribute the rounding remainder deterministically.
        allocated = [amount * eligible_target // eligible_subtotal if eligible_subtotal else 0 for amount in weights]
        remainder_order = sorted(range(len(weights)), key=lambda i: (-(weights[i] * eligible_target % eligible_subtotal),
                                 items[i].variant_id if v2 else i)) if eligible_subtotal else []
        for index in remainder_order[:eligible_target - sum(allocated)]: allocated[index] += 1
        allocated = [amount + fixed_amount for amount, fixed_amount in zip(allocated, fixed)]

    ordinary = allocated
    if welcome:
        if welcome * 2 > target or sum(allocated) != target:
            raise ValueError("Welcome discount exceeds the goods limit")
        payable = target - welcome
        rounded = [line * payable // target for line in allocated]
        by_remainder = sorted(range(len(allocated)), key=lambda i: (-(allocated[i] * payable % target),
                              items[i].variant_id if v2 else i))
        for i in by_remainder[:payable - sum(rounded)]:
            rounded[i] += 1
        allocated = rounded

    return ordinary, allocated


def _percent(base, net):
    if not 0 <= net <= base:
        raise ValueError("Discount outside catalog price")
    return ((Decimal(100) * (base - net) / base).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
            if base else Decimal(0))


def _matches_kopecks(unit, count, net, rate):
    # The same rate must work with both per-unit and per-line rounding.
    raw = unit * (1 - rate / Decimal(100))
    return (raw.quantize(Decimal(1), rounding=ROUND_HALF_UP) == net
            and (count * raw).quantize(Decimal(1), rounding=ROUND_HALF_UP) == count * net)


def _catalog_rows(order, items, ordinary, allocated):
    benefits = order.checkout_snapshot.get("benefits") or {}
    ordinary_options = [o for o in benefits.get("applications", []) if o.get("source_kind") not in
                        {"app_welcome", "moysklad_settlement"} and Decimal(str(o.get("discount_amount") or 0)) > 0]
    program = (Decimal(str(ordinary_options[0]["discount_percent"])) if len(ordinary_options) == 1
               and ordinary_options[0].get("discount_percent") is not None else None)
    excluded = set(benefits.get("discount_excluded_product_ids") or [])
    catalog = {r["featureId"]: r for r in (order.checkout_snapshot.get("checkout_data") or {}).get("items", [])}
    for item, before, after in zip(items, ordinary, allocated, strict=True):
        shop_unit = moysklad_money(Decimal(str(item.unit_price)))
        row = catalog.get(item.variant_id, {})
        unit = moysklad_money(Decimal(str(row.get("catalog_price", item.unit_price))))
        catalog_rate = Decimal(str(row.get("catalog_discount_percent", 0)))
        qty = int(item.quantity)
        if getattr(item, "is_promotion_gift", False):
            if qty <= 0 or before or after or shop_unit or item.line_total or unit <= 0:
                raise ValueError("Promotion gift pricing differs from checkout")
            yield item, unit, qty, Decimal(100), Decimal(0), Decimal(100), 0
            continue
        base = shop_unit * qty
        if (qty <= 0 or base != moysklad_money(Decimal(str(item.line_total))) or not 0 <= after <= before <= base
                or not 0 <= catalog_rate <= 100 or not _matches_kopecks(unit, 1, shop_unit, catalog_rate)):
            raise ValueError("Catalog price or allocated discount differs from checkout")
        nominal = (program if program is not None and item.product_id not in excluded else _percent(base, before))
        combined = 100 - (100-catalog_rate) * (100-nominal) / 100
        lo, extra = divmod(after, qty)
        for count, net in ((qty-extra, lo), (extra, lo+1)):
            if not count:
                continue
            effective = (combined if before == after and combined == combined.quantize(Decimal("0.00000001"))
                         and _matches_kopecks(unit, count, net, combined)
                         else _percent(unit, net))
            if not _matches_kopecks(unit, count, net, effective):
                raise ValueError("Catalog discount cannot represent exact checkout kopecks")
            yield item, unit, count, nominal, catalog_rate, effective, before-after


def has_catalog_markdown(snapshot):
    return snapshot.get("ms_position_pricing_version") == 2 and any(
        Decimal(str(r.get("catalog_discount_percent", 0)))
        for r in (snapshot.get("checkout_data") or {}).get("items", [])
    )


def discount_explanation(order):
    snapshot = order.checkout_snapshot or {}
    if snapshot.get("ms_position_pricing_version") != 2:
        return ""
    raw_items = (snapshot.get("checkout_data") or {}).get("items", [])
    if not (snapshot.get("benefits") or {}).get("applications") and not has_catalog_markdown(snapshot) and not snapshot.get("checkout_promotions"):
        return ""
    # A lead can be created before the ORM order-items relationship is loaded.
    items = [SimpleNamespace(product_id=row["id"], variant_id=row["featureId"], product_name=row["name"],
                             variant_name=row.get("feature_name"), unit_price=Decimal(str(row["price"])),
                             quantity=row["qty"], line_total=Decimal(str(row["subtotal"])),
                             is_promotion_gift=row.get("promotion_gift", False))
             for row in raw_items]
    ordinary, allocated = _goods_amounts(order, items)
    details = {}
    def pct(rate):
        return format(rate.normalize(), "f").replace(".", ",")

    for item, _, count, nominal, catalog_rate, effective, welcome in _catalog_rows(order, items, ordinary, allocated):
        if nominal == effective and not welcome and not catalog_rate and not item.is_promotion_gift:
            continue
        label = item.product_name
        if item.variant_name and item.variant_name != label:
            label += f" ({item.variant_name})"
        rates = details.setdefault((item.variant_id, label, nominal, catalog_rate, welcome), [])
        rates.append(f"{pct(effective)}%" if count == item.quantity else f"{pct(effective)}% × {count} шт.")
    if not details:
        return ""
    lines = [
        f"{label}: " + (f"скидка каталога {pct(catalog_rate)}%, " if catalog_rate else "")
        + f"скидка по условиям заказа до приветственных {pct(nominal)}%, в МС {' / '.join(rates)}"
        + (f" (приветственные {Decimal(welcome)/100:.2f} ₽)." if welcome else ".")
        for (_, label, nominal, catalog_rate, welcome), rates in details.items()
    ]
    welcome_total = sum(ordinary) - sum(allocated)
    if welcome_total:
        lines.insert(0, f"Приветственные бонусы: {Decimal(welcome_total)/100:.2f} ₽ уже включены в скидки товаров.")
    lines.append("Скидки на доставку не входят в скидки товаров. Баланс МС в эти проценты не входит." if snapshot.get("checkout_promotions")
                 else "Доставка без скидки. Баланс МС в эти проценты не входит.")
    return "\n".join(lines)


def _build_customerorder_positions(*, moysklad_client: MoySkladClient, assortment_refs: dict[int, tuple[str, UUID]], order: Order) -> tuple[list[dict[str, Any]], list[int]]:
    positions: list[dict[str, Any]] = []
    missing_variant_ids = [int(item.variant_id) for item in order.items if int(item.variant_id) not in assortment_refs]
    if missing_variant_ids: return positions, missing_variant_ids
    ordinary, allocated = _goods_amounts(order, order.items)
    if (order.checkout_snapshot or {}).get("ms_position_pricing_version") == 2:
        for item, unit, count, _, _, rate, _ in _catalog_rows(order, order.items, ordinary, allocated):
            kind, aid = assortment_refs[int(item.variant_id)]
            positions.append(moysklad_client.build_customerorder_position(assortment_entity_type=kind,
                assortment_id=aid, quantity=count, unit_price=Decimal(unit) / 100, discount=rate))
        return positions, []

    for item, line_total in zip(order.items, allocated):
        quantity = int(item.quantity)
        if quantity <= 0 or quantity != item.quantity: raise ValueError("Invalid order item quantity")
        assortment_ref = assortment_refs[int(item.variant_id)]
        entity_type, entity_id = assortment_ref
        unit_minor, extra_units = divmod(line_total, quantity)
        for count, price in [(quantity - extra_units, unit_minor), (extra_units, unit_minor + 1)]:
            if not count: continue
            positions.append(moysklad_client.build_customerorder_position(assortment_entity_type=entity_type, assortment_id=entity_id, quantity=count, unit_price=Decimal(price) / 100, discount=Decimal("0.00"),))
    return positions, missing_variant_ids
