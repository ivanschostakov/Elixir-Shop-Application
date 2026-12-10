"""Manager-facing instructions, separate from payment and integration errors."""

from decimal import Decimal, InvalidOperation
import re


def rubles(value):
    try:
        amount = Decimal(str(value))
        if amount.is_finite():
            return f"{amount:,.2f}".replace(",", " ").replace(".", ",") + " ₽"
    except InvalidOperation:
        pass
    return None


def identity_copy(field, count):
    field = (field or "").casefold()
    where = "по почте" if field in {"email", "почте"} else "по телефону" if field in {"phone", "телефону"} else "по контактам"
    if field == "email и телефону" and count == 1:
        return ("Почта и телефон указывают на разные данные",
                "Сравните почту и телефон в профиле и в карточке МойСклада. Уточните у клиента, какой телефон верный.")
    if count > 1:
        return (f"Найдено несколько карточек {where}",
                "Откройте связанные карточки. Сравните имя, телефон и почту. Не привязывайте заказ наугад.")
    return ("Не удалось подтвердить карточку покупателя",
            "Сравните имя, почту и телефон клиента с карточкой в МойСкладе. "
            "Когда подтвердите карточку, продолжите тот же заказ.")


def sbp_copy(reason, invoice_id=None, previous=(), *, expected=None, actual=None):
    expected, actual = rubles(expected), rubles(actual)
    if reason == "provider_unavailable":
        title = "IntellectMoney не подтвердил, прошла ли оплата"
        detail = "Откройте счёт в IntellectMoney и проверьте его состояние."
    elif reason == "invoice_unconfirmed":
        title = "Не получили номер счёта от IntellectMoney"
        detail = "Найдите счёт в IntellectMoney по номеру заказа."
    elif reason == "hold":
        title = "Банк удержал деньги, но не подтвердил оплату"
        detail = "Проверьте, списал банк деньги или снял удержание."
    elif reason == "partial":
        title = "Клиент оплатил только часть заказа"
        detail = (f"Поступило {actual} из {expected}. " if expected and actual else "")
        detail += "Проверьте остаток в IntellectMoney. Не просите клиента заплатить всю сумму снова."
    elif reason == "amount_mismatch" and expected and actual:
        title = "Сумма счёта СБП отличается от суммы заказа"
        detail = f"В заказе {expected}, в счёте {actual}. Не отправляйте эту ссылку клиенту до проверки."
    elif reason == "invoice_identity":
        title = "Не удалось подтвердить, что счёт СБП относится к заказу"
        detail = "Проверьте номер заказа, магазин и валюту в IntellectMoney."
    elif reason == "document":
        title = "Счёт СБП и документы МойСклада не сошлись"
        detail = "Откройте заказ в МойСкладе. Проверьте покупателя, сумму счёта и списание бонусов."
    elif reason == "expiry_unconfirmed":
        title = "Срок оплаты прошёл, но банк не подтвердил закрытие счёта"
        detail = "Проверьте, была ли оплата и можно ли ещё оплатить по этой ссылке."
    elif reason == "qr_unconfirmed":
        title = "Счёт открыт, но QR не удалось подтвердить"
        detail = "Проверьте существующий счёт в IntellectMoney. Не отправляйте другую ссылку."
    else:
        title = "Причина остановки оплаты не записана"
        detail = "Проверьте счёт в IntellectMoney. Если причина не видна, передайте номер заказа техподдержке."
    if invoice_id:
        detail += f" Счёт №{invoice_id}."
    if previous:
        detail += " Старые счета: " + ", ".join(previous) + "."
    if reason not in {"partial", "amount_mismatch", "qr_unconfirmed"}:
        detail += " Новый счёт пока не выставляйте."
    return title, detail


_LEGACY_INVOICE = re.compile(r"Последний счёт:? (?:№)?([^.;\s]+)")
_LEGACY_IDENTITY = re.compile(r"Проверьте совпадения по (.+?)\.")


def display_review(alert, candidate_count):
    title, message = alert.title_ru, alert.message
    if alert.code in {"counterparty_identity_review", "counterparty_order_review"}:
        if title in {"Нужна сверка карточки МойСклад", "Сверить покупателя в МойСкладе"}:
            match = _LEGACY_IDENTITY.search(message)
            return identity_copy(match[1] if match else None, candidate_count)
        if " Карточки МойСклада: " in message:
            return title, message.split(" Карточки МойСклада: ", 1)[0]
    elif alert.code == "handoff_failed_sbp":
        if title in {"Оплата СБП требует сверки", "Заказ передаётся менеджеру после СБП"}:
            match = _LEGACY_INVOICE.search(message)
            previous = re.search(r"Предыдущие: ([0-9, ]+)\.", message)
            return sbp_copy("document" if "выявила расхождение" in message else "unknown",
                            match[1] if match and match[1].isdecimal() else None,
                            previous[1].split(", ") if previous else ())
    elif alert.code == "sbp_archived_status" and title == "Поступило обновление старого счёта СБП":
        return ("Банк прислал новое сообщение по старому счёту",
                message.replace("Сверьте старый счёт", "Проверьте старый счёт")
                .replace("с текущим платежом.", "и текущую оплату. Не выставляйте новый счёт."))
    elif alert.code == "manager_payment_reconciliation":
        if title == "Сверить оплату через менеджера":
            return manager_payment_copy(message)
    elif alert.code == "integration_run_failed":
        operation, _, error = message.partition(": ")
        lower = error.casefold()
        if "403" in lower and "moysklad" in lower:
            return ("МойСклад отказал в доступе",
                    "Автоматическая проверка остановилась. Передайте номер заказа техподдержке. "
                    "Не выставляйте новый счёт до проверки.")
        if operation in {"app.sync_amgroup_lead", "amocrm.sync_amgroup_lead"}:
            if "points to another accounting document" in lower:
                return ("Сделка amoCRM ссылается на другой заказ или счёт",
                        "Откройте сделку и проверьте ссылку на МойСклад. Не создавайте ещё одну сделку.")
            return ("Не удалось связать заказ со сделкой в amoCRM",
                    "Найдите сделку по номеру заказа МойСклада. Если она есть, привяжите её и не создавайте вторую.")
        if "карточки клиента" in lower:
            return identity_copy(None, 0)
        if "сверить счёт с мойсклад" in lower:
            return ("Не подтвердились данные счёта МойСклада",
                    "Проверьте, к какому заказу относится счёт и совпадает ли сумма. Новый счёт пока не выставляйте.")
        if operation == "app.reconcile_manager_payment":
            return ("Не удалось проверить платёж через менеджера",
                    "Передайте номер заказа техподдержке. Пока деньги не проверены, не просите клиента платить снова.")
        return ("Не удалось закончить оформление",
                "Передайте номер заказа техподдержке. Пока причина не ясна, не создавайте новый заказ или счёт.")
    return title, message


def manager_payment_copy(detail):
    detail = detail.removesuffix(" Не выставляйте повторный счёт до сверки.")
    if "Сумма заказа МойСклада" in detail:
        amounts = re.search(r"МойСклада ([0-9.]+) ₽ .*списания ([0-9.]+) ₽", detail)
        if amounts:
            remote, app = map(Decimal, amounts.groups())
            body = (f"До списания бонусов: в приложении {rubles(app)}, в МойСкладе {rubles(remote)}. "
                    f"Разница {rubles(abs(remote - app))}. Проверьте цены, скидки и доставку.")
            if "отмечено списание бонусов" in detail:
                body += " В МойСкладе также отмечено списание бонусов. Не списывайте их снова."
            return "В приложении и МойСкладе разные суммы", body + " Пока не отправляйте счёт."
    if "отмечено списание бонусов" in detail:
        return ("В МойСкладе уже отмечено списание бонусов",
                detail.replace("Сверьте баланс, не списывая его повторно.",
                               "Проверьте, сколько бонусов списали. Второй раз их не списывайте."))
    if "один однозначно связанный счёт" in detail:
        return ("Неясно, какой счёт относится к заказу",
                "Проверьте связанные счета в МойСкладе. Не создавайте ещё один, пока не проверите существующие.")
    if "не проведён или не совпадает" in detail:
        return ("Не удалось подтвердить входящий платёж",
                "Откройте платёж в МойСкладе. Проверьте, проведён ли он, к какому счёту привязан и на какую сумму.")
    return detail.split(". ", 1)[0].rstrip("."), " ".join(filter(None, (
        detail, "Новый счёт пока не выставляйте.",
    )))
