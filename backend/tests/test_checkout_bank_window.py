import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.app.services.orders import checkout_deadline as deadline, payments


def test_started_bank_request_cannot_hold_the_order_past_deadline():
    async def check():
        clock = deadline.freeze(deadline.now() - deadline.QR_WAIT_LIMIT + timedelta(milliseconds=40))
        order = SimpleNamespace(checkout_snapshot={deadline.CLOCK: clock})
        canceled = asyncio.Event()
        async def stalled():
            try:
                await asyncio.Event().wait()
            finally:
                canceled.set()
        with pytest.raises(deadline.DeadlineExpired):
            await asyncio.wait_for(payments._opening_bank_call(order, stalled), 1)
        assert canceled.is_set()
        second = AsyncMock()
        with pytest.raises(deadline.DeadlineExpired):
            await payments._opening_bank_call(order, second)
        second.assert_not_called()
    asyncio.run(check())
