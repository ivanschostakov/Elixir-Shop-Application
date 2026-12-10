from types import SimpleNamespace

from src.app.services.order_review_copy import display_review


def test_legacy_alert_without_evidence_does_not_claim_a_bank_failure():
    alert = SimpleNamespace(code="handoff_failed_sbp", title_ru="Оплата СБП требует сверки",
                            message="Последний счёт: 3442149574. Предыдущие: нет.")
    title, text = display_review(alert, 0)
    assert title == "Причина остановки оплаты не записана"
    assert "3442149574" in text
    assert "Новый счёт пока не выставляйте." in text


def test_amount_difference_preserves_figures_and_bonus_warning():
    alert = SimpleNamespace(code="manager_payment_reconciliation", title_ru="Сверить оплату через менеджера",
                            message="Сумма заказа МойСклада 20431.70 ₽ отличается от суммы приложения до списания "
                                    "19431.70 ₽. На документах отмечено списание бонусов. "
                                    "Не выставляйте повторный счёт до сверки.")
    title, text = display_review(alert, 0)
    assert title == "В приложении и МойСкладе разные суммы"
    assert "20 431,70 ₽" in text and "19 431,70 ₽" in text and "1 000,00 ₽" in text
    assert "Не списывайте их снова" in text


def test_integration_error_does_not_show_raw_diagnostics():
    alert = SimpleNamespace(code="integration_run_failed", title_ru="Сбой фоновой операции",
                            message="app.reconcile_manager_payment: Client error '403' for url 'https://api.moysklad.ru/'")
    title, text = display_review(alert, 0)
    assert title == "МойСклад отказал в доступе"
    assert "https://" not in text and "403" not in text
    assert "техподдержке" in text
