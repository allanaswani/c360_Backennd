"""Upcoming birthdays in an RM's book: the customer's own, and those of relatives who
are themselves customers (RM/sales meeting, Dec 2026: "sometimes they wish them on
wrong birthday dates").

Source facts, checked on the lake on 7 Dec 2026:

* ``gold_db.dim_customer.date_of_birth`` is a DATE. It agrees with
  ``gold_db.aml_customer.birthdate`` for 1,138,087 customers, with no day offset.
  Placeholder values (``0000-12-30``, years before 1910, future dates) are dropped.
* ``gold_db.relationship`` links two customers. The family types are PARENT_CHILD,
  SON, HUSBAND_WIFE, SIBLINGS, GUARDIAN, GRANDPARENT and NEXT_OF_KIN, about 1,450
  links. The column ORDER is not a reliable direction: in PARENT_CHILD the first
  customer is the older one 726 times and the younger 145 times. So the labels below
  name the link both ways ("parent or child") rather than guessing "mother of".
  ``expiry_date`` is the placeholder ``0000-12-29`` on 1,445 links (open-ended); every
  real expiry date is in the future.

Only relatives who are customers can be shown: a relative recorded only as a name
has no date of birth in the lake.

Pure: no SQL, so the rules run live and in tests alike.
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from typing import Any

WINDOW_DAYS = 14
EARLIEST_BIRTH_YEAR = 1910

FAMILY_LINKS = {
    'PARENT_CHILD': 'parent or child',
    'SON': 'son or parent',
    'HUSBAND_WIFE': 'spouse',
    'SIBLINGS': 'sibling',
    'GUARDIAN': 'guardian or ward',
    'GRANDPARENT': 'grandparent or grandchild',
    'NEXT_OF_KIN': 'next of kin',
}


def valid_dob(raw: Any, today: date) -> date | None:
    """The date of birth, or None for a placeholder / impossible value."""
    try:
        d = date.fromisoformat(str(raw)[:10])
    except (TypeError, ValueError):
        return None
    if d.year < EARLIEST_BIRTH_YEAR or d > today:
        return None
    return d


def _on(year: int, dob: date) -> date:
    # 29 February is kept on 28 February in a year that has no 29th.
    if dob.month == 2 and dob.day == 29 and not calendar.isleap(year):
        return date(year, 2, 28)
    return date(year, dob.month, dob.day)


def next_birthday(dob: date, today: date) -> date:
    nxt = _on(today.year, dob)
    return nxt if nxt >= today else _on(today.year + 1, dob)


def window_month_days(today: date, days: int = WINDOW_DAYS) -> list[str]:
    """Every 'MM-DD' from today to today + days, for the warehouse filter. A window
    that holds 28 Feb in a non-leap year also holds '02-29', whose birthday is kept
    on the 28th."""
    out = []
    for i in range(days + 1):
        d = today + timedelta(days=i)
        out.append(d.strftime('%m-%d'))
        if d.month == 2 and d.day == 28 and not calendar.isleap(d.year):
            out.append('02-29')
    return out


def _when(days_left: int) -> str:
    if days_left == 0:
        return 'today'
    if days_left == 1:
        return 'tomorrow'
    return f'in {days_left} days'


def build(*, customers: list[dict], relatives: list[dict], today: date,
          days: int = WINDOW_DAYS) -> list[dict[str, Any]]:
    """``customers``: {cust_id, name, segment, branch, dob} for book customers.
    ``relatives``: {cust_id, name, segment, branch (the BOOK customer), relative_id,
    relative_name, relative_dob, link (relationship type)}.
    Returns one item per birthday in the window, soonest first."""
    out: list[dict[str, Any]] = []
    for r in customers or []:
        dob = valid_dob(r.get('dob'), today)
        if not dob:
            continue
        on = next_birthday(dob, today)
        left = (on - today).days
        if left > days:
            continue
        age = on.year - dob.year
        out.append({'kind': 'customer', 'cust_id': str(r['cust_id']), 'name': r.get('name'),
                    'segment': r.get('segment'), 'branch': r.get('branch'),
                    'date': on.isoformat(), 'days_left': left, 'turns': age,
                    'date_of_birth': dob.isoformat(),
                    'relative_id': None, 'relative_name': None, 'relationship': None,
                    'title': f'Birthday {_when(left)}: turns {age} on {on:%d %b}'})
    for r in relatives or []:
        dob = valid_dob(r.get('relative_dob'), today)
        link = FAMILY_LINKS.get(str(r.get('link') or '').strip().upper())
        if not dob or not link or str(r.get('relative_id')) == str(r.get('cust_id')):
            continue
        on = next_birthday(dob, today)
        left = (on - today).days
        if left > days:
            continue
        age = on.year - dob.year
        out.append({'kind': 'family', 'cust_id': str(r['cust_id']), 'name': r.get('name'),
                    'segment': r.get('segment'), 'branch': r.get('branch'),
                    'date': on.isoformat(), 'days_left': left, 'turns': age,
                    'date_of_birth': dob.isoformat(),
                    'relative_id': str(r.get('relative_id')), 'relative_name': r.get('relative_name'),
                    'relationship': link,
                    'title': (f"{r.get('relative_name') or 'Relative'} ({link}): birthday {_when(left)}, "
                              f'turns {age} on {on:%d %b}')})
    # One line per (book customer, person, kind): the same pair can be linked twice.
    seen, unique = set(), []
    for a in sorted(out, key=lambda a: (a['days_left'], a['kind'] != 'customer', a.get('name') or '')):
        key = (a['cust_id'], a['relative_id'], a['kind'])
        if key in seen:
            continue
        seen.add(key)
        unique.append(a)
    return unique


def for_codes(items: list[dict], sales_codes: list[str] | None) -> list[dict]:
    """The birthdays in a book. ``None`` is the whole book (management)."""
    if sales_codes is None:
        return list(items)
    codes = {str(c).strip() for c in sales_codes}
    return [a for a in items if a.get('rm_code') and str(a['rm_code']).strip() in codes]
