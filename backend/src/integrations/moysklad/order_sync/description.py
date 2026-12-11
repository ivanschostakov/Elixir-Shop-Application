from decimal import Decimal
from src.database.models import Order, User
from src.normalize import extract_dict, optional_str
from src.integrations.moysklad.settlement_checkout import order_settlement, money as settlement_money
from .address import _decimal_or_zero
from .positions import discount_explanation, has_catalog_markdown


def _build_order_description(order: Order) -> str:
    comment = optional_str(order.comment)
    subtotal = Decimal(order.basket_subtotal)
    delivery = Decimal(order.delivery_total)
    total = Decimal(order.grand_total)
    settlement = order_settlement(order)
    base_label = "после скидок каталога, до скидок заказа" if has_catalog_markdown(order.checkout_snapshot or {}) else "до скидок"
    if settlement:
        gross = settlement_money(settlement["gross_rubles"])
        lines = [order.order_code, f"Товары {base_label}: {subtotal:.2f}",
            f"Скидка на товары: {subtotal + delivery - gross:.2f}",
            f"Стоимость заказа с доставкой: {gross:.2f}", f"Доставка: {delivery:.2f}"]
        if balance := (order.checkout_snapshot or {}).get("direct_balance_checkout"):
            lines.extend((f"Списание с баланса к подтверждению: {balance['spend_rubles']} ₽",
                          f"К оплате по СБП: {balance['cash_rubles']} ₽"))
        else:
            lines.append("Клиент выбрал оплату с баланса. Точная сумма к оплате определяется связанным счётом МойСклад.")
        lines.append("Не создавать повторное списание или дополнительный входящий платёж на сумму баланса.")
    else: lines = [order.order_code, f"Товары {base_label}: {subtotal:.2f}", f"Скидки и бонусы: {subtotal + delivery - total:.2f}", f"Товары после скидок: {total - delivery:.2f}", f"Доставка (отдельное поле): {delivery:.2f}", f"Итого к оплате в приложении: {total:.2f}"]
    for item in order.items: lines.append(f"{item.product_name}: {item.quantity} x {Decimal(item.unit_price):.2f} ({base_label})")
    benefits = extract_dict(extract_dict(order.checkout_snapshot).get("benefits"))
    promotion = extract_dict(extract_dict(order.checkout_snapshot).get("checkout_promotions"))
    for row in promotion.get("applications") or []:
        lines.append(f"Акция приложения: {row['title']}")
    if promotion and _decimal_or_zero(promotion.get("carrier_delivery_rubles")) != delivery:
        lines.append(f"Доставка по акции: для покупателя {delivery:.2f} ₽, тариф {_decimal_or_zero(promotion['carrier_delivery_rubles']):.2f} ₽.")
    for application in benefits.get("applications") or []:
        application = extract_dict(application)
        amount = _decimal_or_zero(application.get("discount_amount"))
        if amount <= 0: continue
        if application.get("source_kind") == "moysklad_settlement": continue
        if application.get("source_kind") == "checkout_promotion":
            lines.append(f"Скидка по акции приложения: -{amount:.2f} ₽")
            continue
        if application.get("source_kind") == "app_welcome":
            lines.append(f"Приветственные бонусы приложения: -{amount:.2f} ₽ (скидка на товары, не списание с баланса МС)")
            continue
        label = "Бонусы" if application.get("source_kind") == "moysklad_bonus" else f"Промокод {application.get('code') or ''}".strip()
        lines.append(f"{label}: -{amount:.2f}")
    if explanation := discount_explanation(order): lines.append(explanation)
    if comment: lines.append(comment)
    return "\n".join(lines)


def _build_customerorder_description(order: Order, user: User) -> str:
    from src.app.services.orders.recipients import is_profile_recipient

    description = _build_order_description(order)
    recipient = order.recipient
    if recipient is None or is_profile_recipient(recipient, user):
        return description
    name = " ".join(f"{recipient.surname} {recipient.name}".split())
    phone = " ".join((recipient.phone or "").split())
    details = ", ".join(part for part in (name, phone) if part)
    return f"{description}\nПолучатель: {details}" if details else description
