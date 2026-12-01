"""Point-in-time customer features and product-acquisition labels (model v2).

One function, :func:`features_at`, builds what the model sees about a customer at a
date T. Training calls it for past dates over the whole book; the customer page and
the worklist call it for today with a list of ids. Same SQL, same columns - v1 built
the scoring row differently from the training row (the worklist scored every customer
with tenure 0), and that skew is what this module exists to remove.

Everything is read as of T and only from before T: balances and holdings from the T
snapshot, transactions from the 90 days ending at T. Nothing after T leaks in.

:func:`acquisitions` is the label: which product families a customer OPENED in
(T0, T1], read from the opening dates in the T1 snapshot. That asks the question the
bank cares about ("who is likely to take up X next") instead of v1's "who looks like
someone who already holds X".
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any, Iterable

from .. import activity as activity_shape
from . import catalog as C

WINDOW_DAYS = 90
_CHUNK = 2000


# --------------------------------------------------------------------------- dates
_SNAP_CACHE: dict[tuple[str, date], tuple[float, date | None]] = {}


def snapshot_date(gateway, table: str, on_or_before: date) -> date | None:
    """The newest eom_date in ``table`` on or before the given date (searching back 40
    days), so T can be any calendar day. Cached 30 minutes per (table, date): the
    customer page asks the same question on every view."""
    import time as _time
    key = (table, on_or_before)
    hit = _SNAP_CACHE.get(key)
    if hit and _time.monotonic() - hit[0] < 1800:
        return hit[1]
    d = _snapshot_date(gateway, table, on_or_before)
    _SNAP_CACHE[key] = (_time.monotonic(), d)
    return d


def _snapshot_date(gateway, table: str, on_or_before: date) -> date | None:
    lo = on_or_before - timedelta(days=40)
    rows = gateway._t.execute(
        f"SELECT max(eom_date) d FROM delta.gold_db.{table} "
        f"WHERE eom_date BETWEEN {gateway._date_lit(lo)} AND {gateway._date_lit(on_or_before)} "
        f"{gateway._range_part(lo, on_or_before)}")
    d = rows[0]['d'] if rows else None
    if d is None:
        return None
    return d if isinstance(d, date) else date.fromisoformat(str(d)[:10])


def _part(gateway, d: date, prefix: str = '') -> str:
    return f" AND {prefix}partition_year = {d.year} AND {prefix}partition_month = {d.month} "


def _ids_clause(col: str, ids: list[int] | None) -> str:
    if ids is None:
        return ''
    return f" AND {col} IN ({','.join(str(int(i)) for i in ids)}) "


def _chunks(ids: list[int] | None) -> Iterable[list[int] | None]:
    if ids is None:
        yield None
        return
    for i in range(0, len(ids), _CHUNK):
        yield ids[i:i + _CHUNK]


# --------------------------------------------------------------------------- features
def _family_case(alias: str, kind: str) -> str:
    cols = []
    for key, fam in C.FAMILIES.items():
        if fam['kind'] != kind:
            continue
        cols.append(f"MAX(CASE WHEN {alias}.pid IN ({C.codes_sql(fam['codes'])}) THEN 1 ELSE 0 END) h_{key}")
    return ', '.join(cols)


def _deposits(gateway, d: date, ids) -> dict[int, dict]:
    statuses = ','.join(f"'{s}'" for s in C.OPEN_DEPOSIT_STATUSES)
    sql = f"""
        WITH x AS (
          SELECT cust_id cid, CAST(id_product AS integer) pid, euro_book_bal bal,
                 last_trx_date ltd, status_ind st
          FROM delta.gold_db.eom_deposits
          WHERE eom_date = {gateway._date_lit(d)} {_part(gateway, d)}
            AND status_ind IN ({statuses}) {{ids}})
        SELECT CAST(cid AS BIGINT) cid, SUM(bal) dep_bal, count(*) n_dep,
               count_if(st = 'Active') n_dep_active,
               SUM(CASE WHEN pid IN ({C.codes_sql(C.CURRENT_CODES)}) THEN bal ELSE 0 END) cur_bal,
               SUM(CASE WHEN pid IN ({C.codes_sql(C.SAVINGS_CODES)}) THEN bal ELSE 0 END) sav_bal,
               SUM(CASE WHEN pid IN ({C.codes_sql(C.TERM_CODES)}) THEN bal ELSE 0 END) term_bal,
               CAST(MAX(ltd) AS varchar) last_trx,
               MAX(CASE WHEN pid IN ({C.codes_sql(C.WHIZZ_WALLET_CODES)}) THEN 1 ELSE 0 END) whizz_wallet,
               MAX(CASE WHEN pid IN ({C.codes_sql(C.STAFF_CODES)}) THEN 1 ELSE 0 END) staff,
               {_family_case('x', 'deposit')}
        FROM x GROUP BY 1"""
    out: dict[int, dict] = {}
    for chunk in _chunks(ids):
        for r in gateway._t.execute(sql.replace('{ids}', _ids_clause('cust_id', chunk))):
            out[int(r['cid'])] = r
    return out


def _loans(gateway, d: date, ids) -> dict[int, dict]:
    sql = f"""
        WITH x AS (
          SELECT cust_id cid, CAST(id_product AS integer) pid, lc_gross_total bal, overdue_days od
          FROM delta.gold_db.eom_loans
          WHERE eom_date = {gateway._date_lit(d)} {_part(gateway, d)}
            AND acc_status = '1' AND lc_gross_total <> 0 {{ids}})
        SELECT CAST(cid AS BIGINT) cid, SUM(bal) loan_bal, count(*) n_loans, MAX(od) max_overdue,
               MAX(CASE WHEN pid IN ({C.codes_sql(C.MOBILE_LOAN_CODES)}) THEN 1 ELSE 0 END) mobile_loan,
               MAX(CASE WHEN pid IN ({C.codes_sql(C.STAFF_CODES)}) THEN 1 ELSE 0 END) staff,
               {_family_case('x', 'loan')}
        FROM x GROUP BY 1"""
    out: dict[int, dict] = {}
    for chunk in _chunks(ids):
        for r in gateway._t.execute(sql.replace('{ids}', _ids_clause('cust_id', chunk))):
            out[int(r['cid'])] = r
    return out


def _customers(gateway, ids: list[int]) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for chunk in _chunks(ids):
        for r in gateway._t.execute(
                f"SELECT CAST(customer_id AS BIGINT) cid, cust_type, CAST(date_of_birth AS varchar) dob, "
                f"customer_segment seg, CAST(account_opening_date AS varchar) opened, "
                f"CASE WHEN employer IS NULL OR TRIM(employer) = '' THEN 0 ELSE 1 END has_employer "
                f"FROM delta.gold_db.dim_customer WHERE 1=1 {_ids_clause('customer_id', chunk)}"):
            out[int(r['cid'])] = r
    return out


def _activity(gateway, d: date, ids) -> dict[int, dict]:
    """Transaction counts and values by purpose over the 90 days ending at ``d`` (the
    same classification the activity rules use, c360/activity.py)."""
    from ..warehouse.trino.trino_gateway import _MOVEMENT_SQL
    lo = d - timedelta(days=WINDOW_DAYS - 1)
    cats = activity_shape.CATEGORIES
    cols = ', '.join(f"count_if(cat = '{c}') n_{c}, SUM(CASE WHEN cat = '{c}' THEN abs(amt) ELSE 0 END) v_{c}"
                     for c in cats)
    sql = f"""
        WITH t AS (
          SELECT customer_id cid, amt, {activity_shape.CATEGORY_SQL} cat FROM (
            SELECT customer_id, i_amount * {gateway._trx_fx} amt,
                   UPPER(TRIM(justific_descrption)) j, UPPER(TRIM(product_description)) p
            FROM delta.gold_db.fact_dep_trx_recording
            WHERE 1=1 {gateway._range_part(lo, d)}
              AND transaction_date BETWEEN {gateway._date_lit(lo)} AND {gateway._date_lit(d)}
              AND {_MOVEMENT_SQL} {{ids}}))
        SELECT CAST(cid AS BIGINT) cid, count(*) n_txn, {cols}
        FROM t GROUP BY 1"""
    out: dict[int, dict] = {}
    for chunk in _chunks(ids):
        for r in gateway._t.execute(sql.replace('{ids}', _ids_clause('customer_id', chunk))):
            out[int(r['cid'])] = r
    return out


def _f(v) -> float:
    try:
        return float(v) if v is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _log(v) -> float:
    return round(math.log1p(max(0.0, _f(v))), 4)


def _years(start, at: date) -> float | None:
    if not start:
        return None
    try:
        s = start if isinstance(start, date) else date.fromisoformat(str(start)[:10])
    except ValueError:
        return None
    y = (at - s).days / 365.25
    return round(y, 2) if 0 <= y < 120 else None


def _days(since, at: date) -> float:
    if not since:
        return 3650.0
    try:
        s = since if isinstance(since, date) else date.fromisoformat(str(since)[:10])
    except ValueError:
        return 3650.0
    return float(min(3650, max(0, (at - s).days)))


#: Numeric model inputs, in a fixed order (the manifest records it too). Gender is
#: deliberately not an input: it must not steer who is offered credit.
NUMERIC = (['log_dep_bal', 'log_cur_bal', 'log_sav_bal', 'log_term_bal', 'log_loan_bal',
            'n_dep', 'n_dep_active', 'n_loans', 'max_overdue', 'days_since_trx',
            'age', 'tenure_years', 'is_business',
            'whizz_wallet', 'mobile_loan', 'n_txn']
           + [f'n_{c}' for c in activity_shape.CATEGORIES]
           + [f'log_v_{c}' for c in activity_shape.CATEGORIES])
HOLDINGS = [f'h_{k}' for k in C.FAMILIES]
#: Not inputs, on purpose (leak found 2026-12-01): dim_customer holds TODAY's record,
#: not the record at T0. The employer field is filled at KYC when an account is
#: opened, and segments are re-assigned on opening (e.g. a Biashara account), so both
#: partly record the outcome. has_employer topped every family's importance before it
#: was removed. They are still read (eligibility, wording, the baseline).
CATEGORICAL: list[str] = []


def features_at(gateway, t: date, cust_ids: list[int] | None = None) -> list[dict[str, Any]]:
    """One feature row per customer holding an open account or loan at ``t``.
    ``cust_ids`` limits it to those customers (the serving path); None is the whole
    book (training). Staff and internal accounts are left out."""
    dd = snapshot_date(gateway, 'eom_deposits', t)
    ld = snapshot_date(gateway, 'eom_loans', t)
    if dd is None:
        return []
    ids = [int(i) for i in cust_ids] if cust_ids is not None else None
    dep = _deposits(gateway, dd, ids)
    loan = _loans(gateway, ld, ids) if ld is not None else {}
    pop = sorted(set(dep) | set(loan))
    if not pop:
        return []
    cust = _customers(gateway, pop)
    act = _activity(gateway, t, ids if ids is not None else None)

    rows = []
    for cid in pop:
        d, l, c, a = dep.get(cid, {}), loan.get(cid, {}), cust.get(cid, {}), act.get(cid, {})
        if _f(d.get('staff')) or _f(l.get('staff')):
            continue
        seg = ' '.join(str(c.get('seg') or 'Unsegmented').split()).upper()
        if seg == 'INTERNAL ACCOUNTS':
            continue
        row: dict[str, Any] = {
            'cust_id': cid,
            'log_dep_bal': _log(d.get('dep_bal')), 'log_cur_bal': _log(d.get('cur_bal')),
            'log_sav_bal': _log(d.get('sav_bal')), 'log_term_bal': _log(d.get('term_bal')),
            'log_loan_bal': _log(l.get('loan_bal')),
            'n_dep': _f(d.get('n_dep')), 'n_dep_active': _f(d.get('n_dep_active')),
            'n_loans': _f(l.get('n_loans')), 'max_overdue': _f(l.get('max_overdue')),
            'days_since_trx': _days(d.get('last_trx'), t),
            'age': _years(c.get('dob'), t), 'tenure_years': _years(c.get('opened'), t),
            'is_business': 1.0 if str(c.get('cust_type') or '').strip() == '2' else 0.0,
            'has_employer': _f(c.get('has_employer')),
            'whizz_wallet': _f(d.get('whizz_wallet')), 'mobile_loan': _f(l.get('mobile_loan')),
            'n_txn': _f(a.get('n_txn')),
            'segment': seg.title(),
        }
        for cat in activity_shape.CATEGORIES:
            row[f'n_{cat}'] = _f(a.get(f'n_{cat}'))
            row[f'log_v_{cat}'] = _log(a.get(f'v_{cat}'))
        for k, fam in C.FAMILIES.items():
            src = d if fam['kind'] == 'deposit' else l
            row[f'h_{k}'] = 1.0 if _f(src.get(f'h_{k}')) else 0.0
        rows.append(row)
    return rows


# --------------------------------------------------------------------------- labels
def acquisitions(gateway, t0: date, t1: date) -> dict[int, set[str]]:
    """Product families each customer opened in (t0, t1], from the t1 snapshots'
    opening dates. Closed-since deposit accounts count (the snapshot keeps them)."""
    dd = snapshot_date(gateway, 'eom_deposits', t1)
    ld = snapshot_date(gateway, 'eom_loans', t1)
    out: dict[int, set[str]] = {}

    def add(rows):
        for r in rows:
            fams = {k for k in C.FAMILIES if _f(r.get(f'h_{k}'))}
            if fams:
                out.setdefault(int(r['cid']), set()).update(fams)

    if dd is not None:
        add(gateway._t.execute(f"""
            WITH x AS (SELECT cust_id cid, CAST(id_product AS integer) pid
                       FROM delta.gold_db.eom_deposits
                       WHERE eom_date = {gateway._date_lit(dd)} {_part(gateway, dd)}
                         AND opening_date > {gateway._date_lit(t0)} AND opening_date <= {gateway._date_lit(t1)})
            SELECT CAST(cid AS BIGINT) cid, {_family_case('x', 'deposit')} FROM x GROUP BY 1"""))
    if ld is not None:
        add(gateway._t.execute(f"""
            WITH x AS (SELECT cust_id cid, CAST(id_product AS integer) pid
                       FROM delta.gold_db.eom_loans
                       WHERE eom_date = {gateway._date_lit(ld)} {_part(gateway, ld)}
                         AND acc_open_dt > {gateway._date_lit(t0)} AND acc_open_dt <= {gateway._date_lit(t1)})
            SELECT CAST(cid AS BIGINT) cid, {_family_case('x', 'loan')} FROM x GROUP BY 1"""))
    return out
