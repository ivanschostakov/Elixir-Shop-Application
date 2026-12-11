"""One calculation for basket, draft, checkout and the admin preview."""
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from html import escape
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from src.app.services.catalog_merchandising import catalog_unit_price
from src.app.services.platform_availability import is_ios_request, mobile_shop_request
from src.app.services.stock_visibility import get_stock_visibility_policy
from src.database.limits import PRODUCT_NAME_MAX_LENGTH
from src.database.models import CheckoutPromotion, CheckoutPromotionUse, Order, OrderItem, Product, ProductByCategory, Variant
from .checkout_promotion_rules import PromotionRules


def mobile_promotions(headers):
    return mobile_shop_request(headers) or is_ios_request(headers)


def money(value):
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def proportion(total, weights):
    """Allocate exact kopecks by largest remainder, with stable SKU tie-breaking."""
    kopecks = int(money(total) * 100)
    units = {key: int(money(amount) * 100) for key, amount in weights.items() if amount > 0}
    scale = sum(units.values())
    if not kopecks or not scale:
        return {}
    kopecks = min(kopecks, scale)
    base = {key: divmod(kopecks * amount, scale) for key, amount in units.items()}
    result = {key: value[0] for key, value in base.items()}
    remaining = kopecks - sum(result.values())
    for key in sorted(base, key=lambda key: (-base[key][1], key))[:remaining]:
        result[key] += 1
    return {key: Decimal(amount) / 100 for key, amount in result.items()}


@dataclass(frozen=True)
class Line:
    variant: Variant
    quantity: int
    unit_price: Decimal

    @property
    def subtotal(self):
        return self.unit_price * self.quantity

    def matches(self, target):
        if target.kind == "variant":
            return self.variant.id == target.id
        if target.kind == "product":
            return self.variant.product_id == target.id
        return any(link.category_id == target.id for link in self.variant.product.products_by_category)


@dataclass
class AppliedPromotion:
    id: int
    title: str
    rules: PromotionRules
    matched: dict[int, Line]
    gift: Line | None = None


@dataclass
class PromotionPlan:
    lines: dict[int, Line] = field(default_factory=dict)
    applied: list[AppliedPromotion] = field(default_factory=list)
    buyer_key: str = ""

    @property
    def gifts(self):
        return [entry.gift for entry in self.applied if entry.gift]

    def delivery(self, amount):
        original = money(amount)
        reductions = [original if entry.rules.shipping == "free" else (entry.rules.shipping_amount or Decimal(0))
                      for entry in self.applied]
        return max(Decimal(0), original - max(reductions, default=Decimal(0)))

    def shipping_items(self, items):
        gifts = self.gifts
        if not gifts:
            return items
        quantities = Counter()
        for item in items:
            quantities[item.variant_id] += item.quantity
        for gift in gifts:
            quantities[gift.variant.id] += gift.quantity
        return [SimpleNamespace(variant_id=variant_id, quantity=quantity) for variant_id, quantity in quantities.items()]

    def gift_order_items(self, *, user_id, order_id):
        return [OrderItem(user_id=user_id, order_id=order_id, **vars(item))
                for item in self.gift_snapshots()]

    def gift_snapshots(self):
        return [SimpleNamespace(product_id=g.variant.product_id, variant_id=g.variant.id,
            product_name=f"Подарок: {g.variant.product.name}"[:PRODUCT_NAME_MAX_LENGTH], product_sku=g.variant.product.sku,
            variant_name=g.variant.name, variant_sku=g.variant.sku, quantity=g.quantity,
            unit_price=Decimal(0), line_total=Decimal(0), is_promotion_gift=True) for g in self.gifts]

    def catalog_sources(self, existing):
        return {**existing, **{g.variant.id: (g.variant.price, g.variant.product) for g in self.gifts}}

    def merchandise_discounts(self, net_by_variant):
        net = dict(net_by_variant)
        history = []
        for entry in self.applied:
            reward = entry.rules.discount
            if not reward:
                continue
            if reward.kind == "bundle":
                weights = {}
                allocated_qty = Counter()
                for target in sorted(entry.rules.targets, key=lambda t: t.kind != "variant"):
                    remaining = target.quantity
                    choices = [(key, line) for key, line in entry.matched.items() if line.matches(target)]
                    for key, line in sorted(choices, key=lambda pair: (net[pair[0]] / pair[1].quantity, pair[0])):
                        take = min(remaining, line.quantity - allocated_qty[key])
                        allocated_qty[key] += take
                        weights[key] = money(net[key] * allocated_qty[key] / line.quantity)
                        remaining -= take
                        if not remaining:
                            break
                    if remaining:
                        weights.clear()
                        break
                amount = max(Decimal(0), sum(weights.values()) - reward.value)
            else:
                ids = net.keys() if reward.scope == "cart" else entry.matched.keys()
                weights = {key: net[key] for key in ids if key not in entry.rules.excluded_variant_ids
                           and self.lines[key].variant.product_id not in entry.rules.excluded_product_ids}
                amount = (sum(weights.values()) * reward.value / 100 if reward.kind == "percent" else reward.value)
            reductions = proportion(amount, weights)
            actual = sum(reductions.values())
            if actual > 0:
                history.append((entry, actual))
                for key, reduction in reductions.items():
                    net[key] -= reduction
        return net, history

    def snapshot(self, original_delivery):
        return {"carrier_delivery_rubles": str(money(original_delivery)), "applications": [{
            "id": entry.id, "title": entry.title,
            "gift_variant_id": entry.gift.variant.id if entry.gift else None,
            "gift_quantity": entry.gift.quantity if entry.gift else 0,
            "bonus": entry.rules.bonus.model_dump(mode="json") if entry.rules.bonus else None,
        } for entry in self.applied]}

    def bonus_for(self, entry, resolved, *, cash_goods):
        bonus = entry.rules.bonus
        if not bonus:
            return 0
        if bonus.kind == "amount":
            amount = bonus.value
        elif not cash_goods:
            return 0
        else:
            priced = resolved.get("priced_items") or []
            net = {row["variant_id"]: Decimal(row["line_total"]) for row in priced} or {
                key: line.subtotal for key, line in self.lines.items()}
            cash_by_line = proportion(cash_goods, net)
            amount = sum(cash_by_line.get(key, 0) for key in entry.matched) * bonus.value / 100
        return min(int(amount), bonus.limit or 1_000_000)

    def record_use(self, db, order_id, resolved, *, cash_goods):
        for entry in self.applied:
            db.add(CheckoutPromotionUse(promotion_id=entry.id, order_id=order_id, buyer_key=self.buyer_key,
                gift_quantity=entry.gift.quantity if entry.gift else 0,
                bonus_rubles=self.bonus_for(entry, resolved, cash_goods=cash_goods)))


def match_cart(rules, lines, *, address=None, returning=False, program=None):
    if rules.audience == "first" and returning or rules.audience == "returning" and not returning:
        return {}
    if rules.program is not None and rules.program != program:
        return {}
    for allowed, field_name in ((rules.countries, "country_code"), (rules.cities, "city"),
                                (rules.delivery_providers, "provider"), (rules.delivery_modes, "mode")):
        value = str(getattr(address, field_name, None) or "").strip().casefold()
        if field_name == "mode" and value == "office":
            value = "pickup"
        if allowed and value not in {x.casefold() for x in allowed}:
            return {}
    available = {key: line for key, line in lines.items() if key not in rules.excluded_variant_ids
                 and line.variant.product_id not in rules.excluded_product_ids}
    matched = {}
    for target in rules.targets:
        group = {key: line for key, line in available.items() if line.matches(target)}
        if sum(line.quantity for line in group.values()) >= target.quantity:
            matched.update(group)
        elif rules.match == "all":
            return {}
    if not rules.targets:
        matched = available
    if (sum(line.quantity for line in matched.values()) < rules.min_quantity
            or sum(line.subtotal for line in matched.values()) < rules.min_matched
            or sum(line.subtotal for line in lines.values()) < rules.min_cart):
        return {}
    return matched


def active_campaigns(now):
    return select(CheckoutPromotion).where(
        CheckoutPromotion.enabled.is_(True),
        or_(CheckoutPromotion.starts_at.is_(None), CheckoutPromotion.starts_at <= now),
        or_(CheckoutPromotion.ends_at.is_(None), CheckoutPromotion.ends_at > now),
    ).order_by(CheckoutPromotion.priority.desc(), CheckoutPromotion.id)


async def calculate_promotions(db, items, *, address=None, user=None, currency="RUB", enabled=True, lock=False, preview=None):
    plan = PromotionPlan()
    if not enabled or not items or currency != "RUB":
        return plan
    statement = active_campaigns(datetime.now(timezone.utc))
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    records = [preview] if preview else (await db.scalars(statement)).all()
    if not records:
        return plan
    definitions = [(row, PromotionRules.model_validate(row.rules)) for row in records]
    quantities = Counter()
    for item in items:
        quantities[item.variant_id] += item.quantity
    gift_products = {rules.gift.product_id for _, rules in definitions if rules.gift and rules.gift.product_id}
    gift_variants = {rules.gift.variant_id for _, rules in definitions if rules.gift and rules.gift.variant_id}
    variants = (await db.scalars(select(Variant).where(or_(Variant.id.in_(quantities.keys() | gift_variants), Variant.product_id.in_(gift_products))).options(
        selectinload(Variant.product).selectinload(Product.products_by_category).selectinload(ProductByCategory.category)
    ))).all()
    by_id = {v.id: v for v in variants}
    if not quantities.keys() <= by_id.keys():
        return plan
    plan.lines = {vid: Line(by_id[vid], qty, catalog_unit_price(by_id[vid].price, by_id[vid].product))
                  for vid, qty in quantities.items()}
    buyer_id = user.id if user else None
    counterparty = getattr(user, "moysklad_counterparty_id", None)
    plan.buyer_key = f"ms:{counterparty}" if counterparty else f"app:{buyer_id}"
    returning = False
    if buyer_id and any(rules.audience != "any" for _, rules in definitions):
        from src.database.models import User
        order_query = select(Order.id).where(Order.is_paid.is_(True), Order.is_canceled.is_(False),
                                            Order.payment_status != "refunded")
        order_query = order_query.join(User).where(User.moysklad_counterparty_id == counterparty) if counterparty else order_query.where(Order.user_id == buyer_id)
        returning = await db.scalar(order_query.limit(1)) is not None
    program = None
    if counterparty and any(rules.program is not None for _, rules in definitions):
        from .benefits.settlement import get_account_settlement
        account = await get_account_settlement(counterparty)
        if account.status == "fresh":
            program = account.loyalty_program
    policy = await get_stock_visibility_policy(db) if gift_products or gift_variants else None
    for record, rules in definitions:
        if plan.applied and (not rules.stack or not plan.applied[0].rules.stack):
            continue
        if not buyer_id and (rules.audience != "any" or rules.per_buyer_limit or rules.bonus) and not preview:
            continue
        if rules.bonus and not preview:
            from config import LOYALTY_USE_SETTLEMENT_BALANCE, MOY_SKLAD_BONUS_PAYMENT_TEMPLATE_ID
            if not LOYALTY_USE_SETTLEMENT_BALANCE or not MOY_SKLAD_BONUS_PAYMENT_TEMPLATE_ID or not counterparty:
                continue
        matched = match_cart(rules, plan.lines, address=address, returning=returning, program=program)
        if not matched:
            continue
        used_gifts = 0
        buyer_limit = 1 if rules.audience == "first" else rules.per_buyer_limit
        if not preview and (rules.use_limit or buyer_limit or (rules.gift and rules.gift.budget)):
            uses = CheckoutPromotionUse
            uses_query = select(func.count(), func.count().filter(uses.buyer_key == plan.buyer_key),
                                func.coalesce(func.sum(uses.gift_quantity), 0)).join(Order, Order.id == uses.order_id).where(
                uses.promotion_id == record.id, Order.is_canceled.is_(False), Order.payment_status != "refunded")
            used, buyer_uses, used_gifts = (await db.execute(uses_query)).one()
            if (rules.use_limit and used >= rules.use_limit) or (buyer_limit and buyer_uses >= buyer_limit):
                continue
        gift = None
        if rules.gift:
            rule = rules.gift
            multiplier = sum(line.quantity for line in matched.values()) // rule.per_quantity if rule.per_quantity else 1
            quantity = min(rule.quantity * multiplier, rule.limit)
            if not quantity or (rule.budget and used_gifts + quantity > rule.budget):
                continue
            candidates = [v for v in variants if (v.id == rule.variant_id or v.product_id == rule.product_id) and not v.archived
                and not v.product.archived and v.price > 0 and quantities[v.id] + quantity
                + sum(g.quantity for g in plan.gifts if g.variant.id == v.id) <= policy.visible_stock(v.stock, v.product)]
            variant = min(candidates, key=lambda v: (v.price, v.id), default=None)
            if not variant:
                continue
            gift = Line(variant, quantity, Decimal(0))
        plan.applied.append(AppliedPromotion(record.id, record.title, rules, matched, gift))
        if not rules.stack:
            break
    return plan


async def product_promotion_description(db, product, description):
    variants = [Line(variant, 1, Decimal(0)) for variant in product.variants if not variant.archived]
    records = (await db.scalars(active_campaigns(datetime.now(timezone.utc)))).all()
    blocks = []
    for row in records:
        rules = PromotionRules.model_validate(row.rules)
        if row.public_text and any(line.variant.id not in rules.excluded_variant_ids
            and line.variant.product_id not in rules.excluded_product_ids and (
                not rules.targets or any(line.matches(t) for t in rules.targets)) for line in variants):
            blocks.append(f"<p><strong>{escape(row.title)}</strong><br />{escape(row.public_text)}</p>")
    return "".join(blocks) + (description or "") if blocks else description


async def lock_promotion_use(db, plan, items, *, address, user, currency, carrier_delivery):
    if not plan.applied:
        return
    current = await calculate_promotions(db, items, address=address, user=user, currency=currency, lock=True)
    if (current.snapshot(carrier_delivery) != plan.snapshot(carrier_delivery)
            or [(x.rules, x.matched.keys()) for x in current.applied] != [(x.rules, x.matched.keys()) for x in plan.applied]):
        raise HTTPException(409, "Условия акции изменились. Обновите корзину перед оформлением.")
