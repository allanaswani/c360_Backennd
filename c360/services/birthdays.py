"""Upcoming birthdays for the My book panel (rules in c360/birthdays.py).

Read book-wide once an hour and cached, like the alerts; each caller then sees the
part in their own book.
"""
from __future__ import annotations

from typing import Any

from django.utils import timezone

from .. import birthdays as rules
from ..warehouse.factory import data_mode
from ..warehouse.gateway import WarehouseGateway
from . import portfolio_cache

TTL_SECONDS = 3600
WHOLE_BOOK_SHOWN = 2000


def _build(gateway: WarehouseGateway, today) -> dict[str, Any]:
    feed = gateway.get_birthday_feed(today)
    if not feed:
        return {'available': False,
                'detail': 'Birthdays need the live warehouse, which is not available in preview mode.'}
    items = rules.build(customers=feed['customers'], relatives=feed['relatives'], today=today)
    rm = feed.get('rm') or {}
    for a in items:
        cur = rm.get(a['cust_id']) or {}
        a['rm_code'], a['rm_name'] = cur.get('code'), cur.get('name')
    return {'available': True, 'today': today.isoformat(), 'window_days': rules.WINDOW_DAYS, 'items': items}


def book_birthdays(gateway: WarehouseGateway) -> tuple[dict[str, Any], dict]:
    today = timezone.localdate()
    key = f'birthdays:{data_mode()}:{today.isoformat()}'
    return portfolio_cache.get_or_build(key, lambda: _build(gateway, today), ttl=TTL_SECONDS)


def in_book(payload: dict[str, Any], sales_codes: list[str] | None, days: int) -> dict[str, Any]:
    if not payload.get('available'):
        return payload
    items = [a for a in rules.for_codes(payload['items'], sales_codes) if a['days_left'] <= days]
    total = len(items)
    whole = sales_codes is None
    shown = items[:WHOLE_BOOK_SHOWN] if whole else items
    return {**{k: v for k, v in payload.items() if k != 'items'}, 'items': shown, 'days': days,
            'total': total, 'customers': sum(1 for a in items if a['kind'] == 'customer'),
            'family': sum(1 for a in items if a['kind'] == 'family'),
            'whole_book': whole, 'truncated': len(shown) < total}
