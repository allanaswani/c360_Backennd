"""The birthday section of the morning alert email (rm_alerts.build): each RM's upcoming
birthdays in their own book (c360/birthdays.py), their customers' own and those of
relatives who are customers. The alerts cron runs on weekdays only, so the email looks
EMAIL_DAYS ahead and a weekend birthday is seen on the Friday before.
"""
from __future__ import annotations

from typing import Any

from . import render

EMAIL_DAYS = 7

_COLS = [{'key': 'when', 'label': 'Birthday', 'type': 'text'},
         {'key': 'customer', 'label': 'Customer', 'type': 'text'},
         {'key': 'who', 'label': 'Whose birthday', 'type': 'text'},
         {'key': 'turns', 'label': 'Turns', 'type': 'num'}]


def _when(a: dict) -> str:
    left = a['days_left']
    tail = 'today' if left == 0 else 'tomorrow' if left == 1 else f'in {left} days'
    return f"{a['date']} ({tail})"


def _who(a: dict) -> str:
    if a['kind'] == 'customer':
        return 'The customer'
    return f"{a.get('relative_name') or 'Relative'} ({a.get('relationship')}), customer {a.get('relative_id')}"


def section(items: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """(HTML blocks, text lines) for one RM's birthdays; empty when there are none."""
    if not items:
        return [], []
    blocks = [render.heading(f'Birthdays in the next {EMAIL_DAYS} days', f'{len(items)}'),
              render.table(_COLS, [{'when': _when(a), 'customer': f"{a['name'] or ''} ({a['cust_id']})",
                                    'who': _who(a), 'turns': a['turns']} for a in items], limit=50)]
    lines = [f'Birthdays in the next {EMAIL_DAYS} days ({len(items)})']
    lines += [f"  {_when(a)}  {a['name'] or ''} ({a['cust_id']})  {_who(a)} turns {a['turns']}" for a in items]
    lines.append('')
    return blocks, lines
