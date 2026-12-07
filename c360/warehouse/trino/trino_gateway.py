"""Live warehouse gateway (Trino / delta.gold_db).

Only the ``delta`` catalog is reachable from the app tier, so *everything live*
sources from ``delta.gold_db`` (verified 2026-07-23 — see the live-warehouse notes):
identity from ``dim_customer`` (the clean 1-row-per-customer master), value from
``eom_deposits`` / ``eom_loans`` aggregated at the last closed EOM date.

DUPLICATE SAFETY IS THE CORE INVARIANT HERE. ``eom_deposits`` / ``eom_loans`` hold
one row *per account* (a single customer can have 88 deposit accounts), so joining
raw fact rows fans out and inflates every figure. Every value query therefore
pre-aggregates each fact to exactly one row per customer (GROUP BY / scalar
subquery) *before* touching identity. This was validated against a real customer:
the naive join produced 176 rows and the safe query 1 row with matching sums.

Now wired live (all dedup-safe): identity + value, per-account lists, product
holdings (canonical flags mapped from real ``product_desc``), the deposit/loan and
disbursement balance series (grouped per EOM day), transaction-value trend / channel
mix / recent transactions (from the purpose-built ``rpt_c360_*`` summary tables), and
a *bounded* live portfolio sample for Level 1.

Whizz (KOCELA transactions + customers_whizz profile) and Properties (the property register, bridged by
national ID, deduped by unit_id) are now live too. Still deferred (raise
``LiveDataNotReady`` so the service degrades to an honest empty state rather than a wrong
number): Bancassurance and the true whole-book segment benchmark.
"""
from __future__ import annotations

import logging
import re as _re
import time
from datetime import date, timedelta
from typing import Any

from ... import activity as activity_shape
from ... import cashflow as cashflow_shape
from ... import peers as peers_shape
from ... import timeline as timeline_shape
from ... import credit_bureau as bureau_shape
from ... import customer_profile as profile_shape
from ... import facilities as facilities_shape
from ... import products as products_shape
from ... import brand
from ... import crm as crm_shape
from ... import property_register as prop_reg
from ... import lending as lending_shape
from ... import repayment as repayment_shape
from ... import alerts as alerts_shape
from ... import birthdays as birthdays_shape
from ... import digital_loans as digital_shape
from ... import retention as retention_derive
from ... import relationships as rel_shape
from .. import rm_balances as rm_bal
from .. import book_rules
from ... import insurance_register as ins_reg
from ... import risk as risk_derive
from ...rbac.staff import is_staff_from_fields
from ..connector import TrinoConnector

logger = logging.getLogger('c360')



def _match_note(phone_only: int, name_only: int) -> str | None:
    """Say which policies were reached by a weaker bridge, and why that matters.

    Never a silent fuzzy match. A phone can be shared by a family or a business, and
    a name match is only made when the name is unique on both sides - both are worth
    stating so an RM can sense-check before acting on them.
    """
    parts = []
    if phone_only:
        parts.append(f'{phone_only} matched by phone number rather than ID, so a shared '
                     f'handset could put another party on this page')
    if name_only:
        parts.append(f'{name_only} matched on a name that is unique in both systems, '
                     f'there being no ID or phone on either side to match on')
    if not parts:
        return None
    return 'Worth a check: ' + '; and '.join(parts) + '.'

def _date_sort_key(value) -> float:
    """ISO date to a sortable number; missing dates sort last."""
    if not value:
        return 0.0
    try:
        return float(str(value).replace('-', ''))
    except (TypeError, ValueError):
        return 0.0
from ..gateway import WarehouseGateway
from ..periods import ResolvedPeriod

_ENTRY_STATUS = {
    '0': 'Inactive', '1': 'Active', '2': 'Locked', '3': 'Closed',
    '4': 'Closed by bank', '5': 'Blocked', '6': 'Dormant',
}

# Canonical product universe the recommendation engine reasons over (same keys the
# mock uses, so the rules are identical in both modes). Live holdings are derived by
# mapping real ``product_desc`` strings onto these keys.
CANON_LABELS = {
    'deposit': 'Deposit Account', 'current': 'Current Account', 'savings': 'Savings Account',
    'mobile': 'Mobile Banking', 'mortgage': 'Mortgage', 'asset_finance': 'Asset Finance',
    'overdraft': 'Overdraft', 'ipf': 'Insurance Premium Finance', 'cash_cover': 'Cash Cover',
    'trade': 'Trade Finance', 'unsecured': 'Unsecured Loan',
}

# product_desc keyword -> canonical flag. Ordered: first match wins per side.
_DEPOSIT_KEYWORDS = (
    ('current', 'current'), ('transactional', 'current'),
    ('saving', 'savings'), ('fanaka', 'savings'), ('target', 'savings'),
    ('nyumba', 'savings'), ('bond', 'savings'), ('take on', 'savings'),
)
# Ordered, first-match-wins per description. The specific / least-ambiguous loan
# types are listed BEFORE the mortgage bucket, because HF's names overlap: a
# "hire purchase" or "motor vehicle purchase" is asset finance, not a mortgage,
# and must be caught first. A bare "purchase" is deliberately NOT a mortgage
# trigger — it appears in hire/asset/stock purchase too; mortgages are matched on
# genuinely property-specific terms ("mortgage", "owner occupier", "plot", …).
# Getting this wrong makes the recommendation panel claim "holds a mortgage" for
# a customer who has none, so keep mortgage terms unambiguous.
_LOAN_KEYWORDS = (
    ('insurance premium', 'ipf'), ('ipf', 'ipf'),
    ('hire purchase', 'asset_finance'), ('asset', 'asset_finance'),
    ('motor', 'asset_finance'), ('vehicle', 'asset_finance'), ('equipment', 'asset_finance'),
    ('lpo', 'trade'), ('trade', 'trade'), ('guarantee', 'trade'),
    ('overdraft', 'overdraft'),
    ('mortgage', 'mortgage'), ('owner occupier', 'mortgage'), ('home loan', 'mortgage'),
    ('housing', 'mortgage'), ('residential', 'mortgage'), ('plot', 'mortgage'),
    ('construction', 'mortgage'),
    ('personal', 'unsecured'), ('salary', 'unsecured'), ('check off', 'unsecured'),
    ('check-off', 'unsecured'), ('unsecured', 'unsecured'),
)

# --- transaction feed: fact_dep_trx_recording ---------------------------------
# The real per-customer transaction ledger (covers 200/200 sampled customers). The
# rpt_c360_* summaries were near-empty (0/200) — using them was why the trend/channel/
# recent charts showed "no data". Channel scoping is defined further down
# (_SYSTEM_CHANNELS_SQL, _MOVEMENT_SQL, _ENGAGEMENT_SQL).
# Friendly display names for the raw channel_description values (keyed upper-cased).
_CHANNEL_DISPLAY = {
    'KOCELA - SUBSCRIBER AND PAYMENT CHANNEL': 'Whizz / M-Pesa',
    'ON-LINE CHANNEL': 'Online',
    'MOBILE BANKING CHANNEL': 'Mobile',
    'INTERNET': 'Internet',
    'ATM': 'ATM',
    'MIPS CHEQUES': 'Cheque',
    'PROFITS GATEWAY': 'Branch',
}
# The ledger's own system channels. Real money moves on them - salary journal
# credits, standing orders, cheque clearing, incoming RTGS (KES 10.8B in Sep 2026) -
# so the transaction FEED shows them, labelled "System". Engagement measures (trend,
# channel mix, last activity) still leave them out: a standing order firing is not the
# customer choosing to bank. Verified 2026-10-01.
_SYSTEM_CHANNELS_SQL = "'BATCH','SAP FINANCE GL','DEFAULT'"
# The integration bus: M-Pesa deposits into accounts (313k in Sep 2026), till
# collections, PesaLink (KITS) and Whizz Pay. Customer-initiated, so it counts as
# engagement. Its mirror legs ("DEBIT FROM MOBILE BANKING" …) sit on internal accounts.
_ESB_CHANNELS_SQL = "'WSO2 - ENTERPRISE SERVICE BUS','ESB - ENTERPRISE SERVICE BUS'"
# A real money movement: the signed amount the account actually moved by. Zero on
# accruals, interest calculations, holds, arrears checks and statement requests -
# verified across Sep 2026 with no exceptions - and never null back to 2024.
_MOVEMENT_SQL = "o_final_acc_amount <> 0"
# Customer-initiated money movement: a real movement, not on a system channel.
_ENGAGEMENT_SQL = (f"{_MOVEMENT_SQL} AND UPPER(TRIM(channel_description)) "
                   f"NOT IN ({_SYSTEM_CHANNELS_SQL})")
# Channels that indicate the customer banks digitally (drives the mobile flag).
_DIGITAL_CHANNELS_SQL = (
    "'MOBILE BANKING CHANNEL','INTERNET','ON-LINE CHANNEL',"
    "'KOCELA - SUBSCRIBER AND PAYMENT CHANNEL'"
)
# Digital use: any row on a digital channel, or a real movement on the integration
# bus (M-Pesa deposits, PesaLink) - the bus also carries zero-value system checks.
_DIGITAL_USE_SQL = (f"(UPPER(TRIM(channel_description)) IN ({_DIGITAL_CHANNELS_SQL}) "
                    f"OR (UPPER(TRIM(channel_description)) IN ({_ESB_CHANNELS_SQL}) "
                    f"AND {_MOVEMENT_SQL}))")

# --- Whizz (KOCELA mobile-money) -----------------------------------------------
# Whizz activity is captured on the customer's bank account under the KOCELA channel
# (keyed by CBS customer_id, so no fragile id bridge). The Whizz *profile* lives in
# customers_whizz, joined via phone number to dim_customer.
_KOCELA_SQL = "UPPER(TRIM(channel_description)) = 'KOCELA - SUBSCRIBER AND PAYMENT CHANNEL'"
# Matched by substring, first hit wins — so 'PAY BILL' (which also contains
# 'ACCOUNT TO MPESA') must precede the bare 'ACCOUNT TO MPESA' send rule.
_WHIZZ_CATEGORY = {
    'PAY BILL': 'Pay Bill',
    'BUY GOOD': 'Buy Goods',
    'AIRTIME': 'Airtime',
    'CR FROM MOBILE BANKING': 'M-Pesa to account',
    'ACCOUNT TO MPESA': 'Send to M-Pesa',
}



# Core banking's currency id for the Kenya shilling (eom_deposits.id_currency,
# fact_dep_trx_recording.currency_id, eom_agreement.id_currency all share it).
_KES_CURRENCY_ID = 22


def _own_currency(code: Any, amount: Any) -> dict[str, Any]:
    """The account's own currency and amount, for a foreign-currency account only -
    every figure C360 shows or adds up is in KES; this is the line under it."""
    ccy = str(code or '').strip().upper()
    if not ccy or ccy == 'KES' or amount is None:
        return {}
    return {'account_currency': ccy, 'account_currency_amount': round(float(amount), 2)}


class LiveDataNotReady(RuntimeError):
    """Raised when a live query depends on a source/view not yet built."""


class TrinoWarehouse(WarehouseGateway):
    # The as-of snapshot is refreshed once the memo is older than this. The book only
    # changes daily, so this is not about freshness — it is a self-heal ceiling so a
    # snapshot that somehow slips past the degraded-read guard can never freeze for the
    # whole process life; it re-reads within the window instead.
    _WB_TTL_SECONDS = 1800  # 30 min

    def __init__(self, trino: TrinoConnector, postgres: TrinoConnector | None = None):
        self._t = trino
        self._pg = postgres
        # Resolved current-RM allocation schema (table + column names), introspected
        # once from the curated Postgres and memoised. None = not yet probed; the
        # sentinel _ALLOC_NONE = probed and unavailable (cached on a TTL so a down PG
        # is retried, not hammered). See _alloc_schema / get_current_rm.
        # client_no -> insurance-register name, filled as clients resolve. Receipts
        # are keyed by name rather than client number, so this is the hop between them.
        self._client_names = {}
        self._alloc_meta: dict[str, str] | None = None
        self._alloc_meta_at: float = 0.0
        self._as_of: date | None = None
        self._as_of_at: float = 0.0
        # Cached "does this source table hold ANY rows" probes (table -> (present, at)).
        # Lets a domain tell "this customer has none" apart from "the whole source is
        # empty/unreachable" without a COUNT on every request.
        self._src_probe: dict[str, tuple[bool, float]] = {}
        # As-of whole-book aggregates are period-independent and expensive, so they
        # are memoised (see _WB_TTL_SECONDS). Stored with the wall-clock time it was
        # built so the memo can expire.
        self._wb_asof: dict[str, Any] | None = None
        self._wb_asof_at: float = 0.0
        self._benchmarks: dict[str, float] | None = None
        self._internal_ids_cache: list[int] | None = None

    # --- anchors ---------------------------------------------------------
    # The as-of anchor pins EVERY figure in the app to the warehouse's most recent
    # AVAILABLE snapshot date. That is NOT simply bank_parameters.prev_trx_date: the
    # eom_deposits / eom_loans fact tables are loaded daily but lag the business date
    # (deposits by up to a day; both skip weekends/holidays). Pinning to the raw
    # business date silently returns 0 whenever that exact day has not posted yet — a
    # deposit-only customer then reads 'KES 0' while the balance is one day back. So we
    # resolve to the newest date present in BOTH fact tables, on or before the business
    # date, giving a single consistent non-empty snapshot. The gateway is one lru_cached
    # instance per worker, so this MUST expire: without a TTL a worker freezes on
    # whatever date it booted on and silently drifts stale as the warehouse rolls
    # forward daily. Re-read on the same 30-min cadence as the whole-book memo.
    _ASOF_TTL_SECONDS = 1800
    #: After a failed read, how long to keep the fallback before asking again.
    _ASOF_RETRY_SECONDS = 60

    def as_of_date(self) -> date:
        now = time.monotonic()
        if self._as_of is not None and (now - self._as_of_at) < self._ASOF_TTL_SECONDS:
            return self._as_of
        try:
            resolved = self._resolve_as_of()
        except Exception:
            # The warehouse was too busy to answer (on 2026-12-03 at 06:00 a one-row
            # bank_parameters read hit Trino's 60s limit during the overnight loads).
            # This date is read by almost every endpoint, so a failure here must not
            # become a 500: keep the last good date and try again in a minute.
            logger.warning('as-of date could not be read; using %s',
                           self._as_of or 'yesterday', exc_info=True)
            if self._as_of is None:
                self._as_of = date.today() - timedelta(days=1)
            self._as_of_at = now - self._ASOF_TTL_SECONDS + self._ASOF_RETRY_SECONDS
            return self._as_of
        if resolved is not None:
            self._as_of = resolved
            self._as_of_at = now
        elif self._as_of is None:
            # Nothing readable and no prior value → last resort. (A transient empty read
            # never clobbers a good cached date back to today().)
            self._as_of = date.today()
            self._as_of_at = now
        return self._as_of

    def _resolve_as_of(self) -> date | None:
        """The latest snapshot date the value tables actually hold, on or before the
        bank's business date. Deposits and loans can each lag the business date and skip
        non-working days, so we take the newest ``eom_date`` present in BOTH tables — the
        two figures are then a single, consistent, non-empty snapshot. The probe is
        bounded to a short recent window and partition-pruned so it stays cheap on the
        2.37B-row fact tables. Returns None only when nothing at all is readable (so the
        caller keeps any previously cached date rather than snapping to today())."""
        rows = self._t.execute(
            "SELECT prev_trx_date AS d, curr_trx_date AS c FROM delta.gold_db.bank_parameters LIMIT 1")
        raw_biz = rows[0]['d'] if rows and rows[0].get('d') else None
        if raw_biz is None:
            return None
        biz = self._closed_business_date(raw_biz, rows[0].get('c'))
        lo = biz - timedelta(days=10)   # covers a long weekend / public-holiday gap
        months = ','.join(str(m) for m in self._months_between(lo, biz))

        def _latest(table: str) -> date | None:
            r = self._t.execute(
                f"SELECT max(eom_date) AS d FROM delta.gold_db.{table} "
                f"WHERE eom_date <= DATE '{biz.isoformat()}' AND eom_date >= DATE '{lo.isoformat()}' "
                f"AND (partition_year * 100 + partition_month) IN ({months})")
            return r[0]['d'] if r and r[0].get('d') else None

        dep, loan = _latest('eom_deposits'), _latest('eom_loans')
        # Each table's own newest date, kept so a per-customer read can use the newest
        # data its table holds instead of waiting for the slower one (loans post a day
        # before deposits). The shared as-of below stays for whole-book figures.
        # 'business' stays the table's own value so Data health still shows a stale copy.
        self._source_dates = {'business': raw_biz, 'closed': biz, 'deposits': dep, 'loans': loan}
        if dep and loan:
            return min(dep, loan)          # newest date both tables share
        # One side unreadable in the window → use whichever we have, else the biz date.
        return dep or loan or biz

    # Postings dated after the "current" business day that it takes to say that day has
    # closed. A normal day posts hundreds of thousands; the first hour of a new day posts
    # thousands. The floor keeps a stray forward-dated entry from moving the date.
    _NEXT_DAY_MIN_POSTINGS = 1000

    def _closed_business_date(self, prev: date, curr: date | None) -> date:
        """The last business day core banking has closed.

        The warehouse copy of bank_parameters can lag core banking by a day: on
        2026-11-03 it still said prev 31 Oct / curr 2 Nov while core banking (production
        and DR) said prev 2 Nov / curr 3 Nov, and the ledger already held 3 Nov postings.
        Postings dated after ``curr`` exist only once core banking has moved past it, so
        when the ledger holds them, ``curr`` is closed and is the cap instead of ``prev``.
        Any doubt (no curr, a failed read, too few postings) keeps ``prev``."""
        if not curr or curr <= prev or curr > date.today():
            return prev
        nxt, today = curr + timedelta(days=1), date.today()
        if nxt > today:
            return prev
        try:
            r = self._t.execute(
                f"SELECT count(*) AS n FROM delta.gold_db.fact_dep_trx_recording "
                f"WHERE 1=1 {self._range_part(nxt, today)} "
                f"AND transaction_date BETWEEN {self._date_lit(nxt)} AND {self._date_lit(today)}")
            n = int(r[0]['n']) if r and r[0].get('n') is not None else 0
        except Exception:                                           # noqa: BLE001
            logger.warning('closed-day ledger probe failed; using bank_parameters.prev_trx_date', exc_info=True)
            return prev
        return curr if n >= self._NEXT_DAY_MIN_POSTINGS else prev

    def _as_of_lit(self) -> str:
        # Our own validated date value → safe to inline (enables partition pruning).
        return f"DATE '{self.as_of_date().isoformat()}'"

    def loan_as_of(self) -> date:
        """Newest eom_loans snapshot (on or before the business date). Per-customer loan
        reads use it, so lending is not held a day behind by the deposit table."""
        asof = self.as_of_date()
        d = (getattr(self, '_source_dates', None) or {}).get('loans')
        return d if d and d >= asof else asof

    def _loan_lit(self) -> str:
        return f"DATE '{self.loan_as_of().isoformat()}'"

    def _loan_part(self, alias: str = '') -> str:
        d = self.loan_as_of()
        return f" AND {alias}partition_year = {d.year} AND {alias}partition_month = {d.month} "

    _LEDGER_TTL_SECONDS = 1800

    def ledger_as_of(self) -> date:
        """Newest posting date in the transaction ledger. The ledger loads ahead of the
        balance snapshots (on 2026-10-01 it held today's postings while deposits stopped
        at 29 Sep), so transaction views run to here rather than to the balance as-of.
        Never earlier than the balance as-of; memoised like it."""
        now = time.monotonic()
        asof = self.as_of_date()
        cached = getattr(self, '_ledger_asof', None)
        if cached is not None and (now - getattr(self, '_ledger_asof_at', 0.0)) < self._LEDGER_TTL_SECONDS:
            return max(cached, asof)
        today = date.today()
        hi = max(today, asof)
        try:
            rows = self._t.execute(
                f"SELECT max(transaction_date) d FROM delta.gold_db.fact_dep_trx_recording "
                f"WHERE 1=1 {self._range_part(asof, hi)} "
                f"AND transaction_date BETWEEN {self._date_lit(asof)} AND {self._date_lit(hi)}")
            d = rows[0]['d'] if rows and rows[0].get('d') else None
        except Exception:
            d = None
        if d is not None:
            self._ledger_asof, self._ledger_asof_at = d, now
            return max(d, asof)
        return asof

    def _txn_end(self, end: date) -> date:
        """A period that runs to the balance as-of runs, for transactions, to the
        newest posting instead. An explicitly earlier end date is left alone."""
        return self.ledger_as_of() if end >= self.as_of_date() else end

    def source_freshness(self) -> dict[str, Any]:
        """The date each source is current to, for the page to state plainly."""
        asof = self.as_of_date()
        sd = getattr(self, '_source_dates', None) or {}
        def iso(d):
            return d.isoformat() if d else None
        return {'business_date': iso(sd.get('closed') or sd.get('business')), 'deposits': iso(sd.get('deposits') or asof),
                'loans': iso(self.loan_as_of()), 'transactions': iso(self.ledger_as_of())}

    _SRC_PROBE_TTL_SECONDS = 900  # 15 min

    def _source_has_rows(self, table: str) -> bool:
        """True iff ``table`` currently holds at least one row and is reachable.
        Cheap (LIMIT 1) and memoised on a short TTL. A domain uses this to distinguish
        'this customer genuinely has none' (return None) from 'the source is empty or
        unreachable' (raise LiveDataNotReady → the UI shows an honest 'couldn't load'
        state instead of a false 'nothing linked')."""
        now = time.monotonic()
        hit = self._src_probe.get(table)
        if hit is not None and (now - hit[1]) < self._SRC_PROBE_TTL_SECONDS:
            return hit[0]
        try:
            present = bool(self._t.execute(f"SELECT 1 FROM {table} LIMIT 1"))
        except Exception:
            present = False  # unreachable / missing table == not available
        self._src_probe[table] = (present, now)
        return present

    # --- data-health report (admin panel) --------------------------------
    # Curated list of the tables the app actually depends on. Huge fact tables use a
    # cheap presence check (never COUNT a 2.37B-row table); the small report/domain
    # tables carry an exact count so an emptied source is obvious at a glance.
    _HEALTH_CHECKS = [
        ('dim_customer', 'Identity master', 'Core banking', 'delta.gold_db.dim_customer', 'count'),
        ('eom_deposits', 'Deposit snapshots', 'Core banking', 'delta.gold_db.eom_deposits', 'presence'),
        ('eom_loans', 'Loan snapshots', 'Core banking', 'delta.gold_db.eom_loans', 'presence'),
        ('fact_dep_trx', 'Transactions', 'Core banking', 'delta.gold_db.fact_dep_trx_recording', 'presence'),
        ('customers_whizz', 'Whizz (digital)', 'Domains', 'delta.gold_db.customers_whizz', 'count'),
        ('rpt_property', 'Properties source', 'Domains', 'delta.gold_db.rpt_c360_customer_property', 'count'),
        ('hfdi_mortgage', 'Mortgage flags', 'Domains', 'delta.gold_db.hfdi_mortgage_data', 'count'),
        ('rpt_policies', 'Policy summary', 'Insurance', 'delta.gold_db.rpt_c360_customer_policies_summary', 'count'),
        # Added after the insurance work: the app now depends on all of these, and a
        # health page that lists eight tables while the app reads eighteen tells ops
        # the warehouse is fine when half of what a page needs has gone.
        ('hfbi_customers', 'Insurance client register', 'Insurance', 'delta.gold_db.hfbi_customer_data', 'count'),
        ('hfbi_receipts', 'Premium receipts', 'Insurance', 'delta.gold_db.hfbi_receipt_data', 'count'),
        ('hfbi_policies', 'Policy master', 'Insurance', 'delta.gold_db.hfbi_policy_data', 'count'),
        ('hfbi_claims', 'Insurance claims', 'Insurance', 'delta.gold_db.hfbi_claim_data', 'count'),
        ('hfdi_clients', 'Property client register', 'Domains', 'delta.gold_db.hfdi_client_data', 'count'),
        ('npl_accounts', 'NPL classifications', 'Credit', 'delta.gold_db.npl_accounts', 'count'),
        ('pre_npl_accounts', 'Watch list', 'Credit', 'delta.gold_db.pre_npl_accounts', 'count'),
        # Added 2026-10-01: every table the app reads is checked (the list had drifted
        # to 15 of 30). Unknown-size and large tables get the cheap presence probe.
        ('bank_parameters', 'Business date', 'Core banking', 'delta.gold_db.bank_parameters', 'presence'),
        ('w_dim_product', 'Product tree (account types)', 'Core banking', 'delta.gold_db.w_dim_product', 'presence'),
        ('eom_agreement', 'Loan agreements (facilities, mobile loans)', 'Core banking', 'delta.gold_db.eom_agreement', 'presence'),
        ('loan_account', 'Loan account history', 'Core banking', 'delta.gold_db.loan_account', 'presence'),
        ('deposit_account', 'Deposit account history', 'Core banking', 'delta.gold_db.deposit_account', 'presence'),
        ('customer_category', 'Customer categories (AML risk)', 'Customer profile', 'delta.gold_db.customer_category', 'presence'),
        ('generic_detail', 'Category labels', 'Customer profile', 'delta.gold_db.generic_detail', 'presence'),
        ('cust_card_info', 'Cards', 'Customer profile', 'delta.gold_db.cust_card_info', 'presence'),
        ('revenue_trend', 'Revenue per customer', 'Customer profile', 'delta.gold_db.rpt_ceo_all_revenue_trend', 'presence'),
        ('hfdi_payments', 'Property payment register', 'Domains', 'delta.gold_db.hfdi_payment_data', 'count'),
        ('hfdi_leads', 'Property sales leads', 'Domains', 'delta.gold_db.hfdi_lead_data', 'presence'),
        ('hfdi_followups', 'Property lead follow-ups', 'Domains', 'delta.gold_db.hfdi_lead_followup_data', 'presence'),
        ('collateral', 'Collateral', 'Credit', 'delta.gold_db.collateral', 'presence'),
        ('crb_summary', 'Credit bureau summary', 'Credit', 'delta.gold_db.score_card_review_tu_accounts_summary', 'presence'),
    ]

    # How far behind each source may fall before it is called stale. The core feeds
    # load every business day; the shared limit (C360_ALERT_DATA_STALE_DAYS) applies.
    # Property payments arrive with sales, not on a schedule, so they get a week.
    _PAYMENTS_STALE_DAYS = 7
    # Insurance receipts and policies had no date check. On 2026-11-09 the bulk load
    # ended 1 Sep 2026 (receipts) / 25 Aug (policies) and the live feed began 6 Nov,
    # so two months are missing and nothing said so. Like payments, a week.
    _INSURANCE_STALE_DAYS = 7

    # The curated reporting Postgres, checked separately because a failure there is a
    # different outage from a warehouse failure: the book page loses its allocation
    # and its balances while every Trino-backed page carries on working.
    _PG_HEALTH_CHECKS = [
        ('allocation_base', 'Allocation upload', 'Reporting Postgres', 'customer_allocation_base'),
        ('retail_allocation', 'RM allocation', 'Reporting Postgres', 'retail_allocated_portfolio'),
        ('dep_movement', 'Deposit balances', 'Reporting Postgres', 'daily_balance_movement'),
        ('loan_movement', 'Loan balances', 'Reporting Postgres', 'loan_daily_balance_movement'),
        ('relationship', 'Related-party register', 'Reporting Postgres', 'public.relationship'),
    ]

    def _run_pg_health_check(self, key, label, group, table):
        """Row count for one reporting-Postgres table.

        Reported as its own group rather than mixed in with the warehouse, because
        'Postgres is down' and 'the warehouse is down' break different pages and an
        ops person needs to tell them apart at a glance.
        """
        base = {'key': key, 'label': label, 'group': group, 'table': table.split('.')[-1]}
        if self._pg is None:
            return {**base, 'status': 'error', 'value': None, 'latency_ms': 0,
                    'detail': 'reporting Postgres is not configured'}
        t0 = time.monotonic()
        try:
            rows = self._pg.execute(f'SELECT COUNT(*) AS n FROM {table}')
            n = int(rows[0]['n']) if rows else 0
            return {**base, 'status': 'ok' if n > 0 else 'empty', 'value': n,
                    'latency_ms': round((time.monotonic() - t0) * 1000),
                    'detail': f'{n:,} rows' if n > 0 else 'table is empty - source data not loaded'}
        except Exception as e:
            return {**base, 'status': 'error', 'value': None,
                    'latency_ms': round((time.monotonic() - t0) * 1000),
                    'detail': f'{type(e).__name__}: {str(e)[:140]}'}

    def _run_health_check(self, key, label, group, table, mode):
        base = {'key': key, 'label': label, 'group': group, 'table': table.split('.')[-1]}
        t0 = time.monotonic()
        try:
            if mode == 'count':
                rows = self._t.execute(f"SELECT COUNT(*) n FROM {table}")
                n = int(rows[0]['n']) if rows else 0
                out = {**base, 'status': 'ok' if n > 0 else 'empty', 'value': n,
                       'detail': f'{n:,} rows' if n > 0 else 'table is empty — source data not loaded'}
            else:
                present = bool(self._t.execute(f"SELECT 1 FROM {table} LIMIT 1"))
                out = {**base, 'status': 'ok' if present else 'empty', 'value': 1 if present else 0,
                       'detail': 'reachable, has rows' if present else 'empty / no rows'}
            out['latency_ms'] = round((time.monotonic() - t0) * 1000)
            return out
        except Exception as e:
            return {**base, 'status': 'error', 'value': None,
                    'latency_ms': round((time.monotonic() - t0) * 1000),
                    'detail': f'{type(e).__name__}: {str(e)[:140]}'}

    def _check_connection(self) -> dict:
        """Warehouse reachability + authentication. This is checked FIRST, because when
        the connection or credentials fail every table check below would just repeat the
        same error — so we surface one clear row (and name an auth failure explicitly,
        the exact condition that took the app down when the Trino password expired)."""
        base = {'key': 'warehouse_conn', 'label': 'Warehouse connection', 'group': 'System', 'table': 'trino'}
        t0 = time.monotonic()
        try:
            self._t.execute('SELECT 1')
            return {**base, 'status': 'ok', 'value': 1, 'detail': 'connected and authenticated',
                    'latency_ms': round((time.monotonic() - t0) * 1000)}
        except Exception as e:
            msg = str(e)
            auth = '401' in msg or 'access denied' in msg.lower() or 'credential' in msg.lower()
            detail = ('authentication rejected — check the Trino service-account password (TRINO_USER / TRINO_PASSWORD)'
                      if auth else f'{type(e).__name__}: {msg[:140]}')
            return {**base, 'status': 'error', 'value': 0, 'detail': detail,
                    'latency_ms': round((time.monotonic() - t0) * 1000)}

    def _check_model(self) -> dict:
        """Recommendation-model health from the on-disk manifest (no warehouse needed):
        is a model trained, how many products, its mean quality, how many are calibrated,
        and how old it is — so silent model rot shows on the same page as data outages."""
        base = {'key': 'reco_model', 'label': 'Recommendation model', 'group': 'System', 'table': 'ml/models'}
        try:
            import json
            import os
            from pathlib import Path
            # Read the manifest path directly (mirrors ml.train.models_dir) so the check
            # never imports the LightGBM training stack just to read a JSON file.
            mdir = Path(os.environ.get('C360_ML_MODELS_DIR') or (Path(__file__).resolve().parents[2] / 'ml' / 'models'))
            mpath = mdir / 'manifest.json'
            if not mpath.exists():
                return {**base, 'status': 'empty', 'value': 0,
                        'detail': 'no model trained — recommendations use the rule engine'}
            manifest = json.loads(mpath.read_text())
            trained = {k: v for k, v in (manifest.get('products') or {}).items() if v.get('trained')}
            n = len(trained)
            precs = [v['precision_at_10pct'] for v in trained.values() if v.get('precision_at_10pct') is not None]
            mean_prec = round(sum(precs) / len(precs), 3) if precs else None
            calibrated = sum(1 for v in trained.values() if v.get('calibration'))
            age_days = round((time.time() - mpath.stat().st_mtime) / 86400)
            detail = (f'{n} products · mean top-decile precision {mean_prec} · '
                      f'{calibrated}/{n} calibrated · trained {age_days}d ago')
            status = 'ok'
            if n == 0:
                status, detail = 'empty', 'manifest present but no product model trained'
            elif age_days > 45:
                status, detail = 'stale', f'{detail} — retrain recommended'
            return {**base, 'status': status, 'value': n, 'detail': detail}
        except Exception as e:
            return {**base, 'status': 'error', 'value': None, 'detail': f'{type(e).__name__}: {str(e)[:140]}'}

    def _check_rm_allocation(self) -> dict:
        """Health of the curated Postgres (retail_allocated_portfolio) that supplies each
        customer's CURRENT RM. If it's down, the app silently falls back to the frozen
        onboarding officer — the 'shows an RM no longer managing them' report — so make
        that visible rather than silent."""
        base = {'key': 'rm_alloc', 'label': 'RM allocation (Postgres)', 'group': 'System',
                'table': 'retail_allocated_portfolio'}
        if self._pg is None:
            return {**base, 'status': 'empty', 'value': 0,
                    'detail': 'curated Postgres not configured — RMs show the onboarding officer'}
        t0 = time.monotonic()
        try:
            meta = self._alloc_schema()
            if not meta:
                return {**base, 'status': 'empty', 'value': 0,
                        'latency_ms': round((time.monotonic() - t0) * 1000),
                        'detail': 'no allocation table/columns resolved (Postgres unreachable or table absent)'}
            rows = self._pg.execute(f"SELECT COUNT(*) AS n FROM {meta['table']}")
            n = int(rows[0]['n']) if rows else 0
            base = {**base, 'table': meta['table'].split('.')[-1]}
            return {**base, 'status': 'ok' if n > 0 else 'empty', 'value': n,
                    'latency_ms': round((time.monotonic() - t0) * 1000),
                    'detail': f'{n:,} current allocations' if n > 0 else 'allocation table is empty'}
        except Exception as e:
            return {**base, 'status': 'error', 'value': None,
                    'latency_ms': round((time.monotonic() - t0) * 1000),
                    'detail': f'{type(e).__name__}: {str(e)[:140]}'}

    @staticmethod
    def _skipped_check(key, label, group, table, mode) -> dict:
        return {'key': key, 'label': label, 'group': group, 'table': table.split('.')[-1],
                'status': 'unknown', 'value': None, 'detail': 'not checked — warehouse connection is down'}

    _SLOW = object()      # a read that did not answer within the report's time budget

    @classmethod
    def _within(cls, fut, end: float | None):
        """``fut``'s result, or _SLOW if it is not done by ``end`` (monotonic)."""
        from concurrent.futures import TimeoutError as _Timeout
        try:
            return fut.result(timeout=None if end is None else max(0.0, end - time.monotonic()))
        except _Timeout:
            return cls._SLOW
        except Exception:                                           # noqa: BLE001
            return None             # the read failed: callers report "could not read"

    def _check_source_dates(self, limit: int, end: float | None = None,
                            futs: dict | None = None, start_only: bool = False):
        """(``start_only``: submit the reads and return their futures, so the caller
        can start them alongside its own and collect the rows later.)"""
        """The date each source is current to - one row per feed, so a feed that
        stops loading is named rather than hidden behind one as-of date. The ledger
        loads ahead of the balance snapshots (2026-10-01: transactions to 1 Oct,
        deposits to 29 Sep), so they are separate rows."""
        today = date.today()

        def row(key, label, table, when, stale_after):
            base = {'key': key, 'label': label, 'group': 'Freshness', 'table': table}
            if when is self._SLOW:
                return {**base, 'status': 'unknown', 'value': None, 'as_of': None, 'age_days': None,
                        'detail': 'no answer in time - the warehouse is slow; refresh shortly'}
            if when is None:
                return {**base, 'status': 'unknown', 'value': None, 'as_of': None, 'age_days': None,
                        'detail': 'could not read the latest date'}
            days = (today - when).days
            status = 'ok' if days <= stale_after else 'stale'
            plural = '' if days == 1 else 's'
            detail = f'current to {when.isoformat()} ({days} day{plural} behind)'
            if status != 'ok':
                detail += f', over the {stale_after}-day limit'
            return {**base, 'status': status, 'value': days, 'as_of': when.isoformat(),
                    'age_days': days, 'detail': detail}

        def safe(fn):
            try:
                return fn()
            except Exception:                                       # noqa: BLE001
                return None

        def payments_latest():
            r = self._t.execute(
                "SELECT max(CAST(timestamp AS bigint)) ts FROM delta.gold_db.hfdi_payment_data "
                "WHERE event_type IN ('CREATE', 'UPDATE') AND pay_state = 'COMPLETED'")
            ts = r[0].get('ts') if r else None
            if ts is None:
                return None
            from datetime import datetime as _dt
            from zoneinfo import ZoneInfo
            return _dt.fromtimestamp(int(ts), tz=ZoneInfo('Africa/Nairobi')).date()

        def revenue_latest():
            r = self._t.execute(
                "SELECT CAST(max(month_name) AS varchar) d FROM delta.gold_db.rpt_ceo_all_revenue_trend")
            d = self._safe_date(r[0].get('d')) if r else None
            return date.fromisoformat(d) if d else None

        def insurance_loaded(table):
            # The bulk migration (event_type NULL, to 1 Sep 2026 for receipts) has no
            # load time; the live feed (event_type INSERT, from 6 Nov 2026) stamps
            # processed_at. The feed's last load is what says whether it is running.
            r = self._t.execute(
                f"SELECT CAST(CAST(max(processed_at) AS date) AS varchar) d "
                f"FROM delta.gold_db.{table}")
            d = self._safe_date(r[0].get('d')) if r else None
            return date.fromisoformat(d) if d else None

        # The dates are read side by side (see health_report), each within the budget.
        # as_of_date() also fills in loan_as_of and the business date, so those two
        # are read only once it has answered.
        from ...services.parallel import HEALTH_POOL as POOL
        futs = dict(futs or {})
        if 'deposits' not in futs:
            futs['deposits'] = POOL.submit(safe, self.as_of_date)
        for k, fn in (('ledger', self.ledger_as_of), ('payments', payments_latest),
                      ('ins_r', lambda: insurance_loaded('hfbi_receipt_data')),
                      ('ins_p', lambda: insurance_loaded('hfbi_policy_data')),
                      ('revenue', revenue_latest)):
            if k not in futs:
                futs[k] = POOL.submit(safe, fn)
        if start_only:
            return futs
        got ={k: self._within(f, end) for k, f in futs.items()}
        asof_slow = got['deposits'] is self._SLOW
        sd = getattr(self, '_source_dates', None) or {}
        return [
            row('fresh_business', 'Business date', 'bank_parameters',
                self._SLOW if asof_slow else sd.get('business'), limit),
            row('fresh_deposits', 'Deposit balances', 'eom_deposits', got['deposits'], limit),
            row('fresh_loans', 'Loan balances', 'eom_loans',
                self._SLOW if asof_slow else safe(self.loan_as_of), limit),
            row('fresh_ledger', 'Transactions', 'fact_dep_trx_recording', got['ledger'], limit),
            row('fresh_payments', 'Property payments (latest)', 'hfdi_payment_data',
                got['payments'], self._PAYMENTS_STALE_DAYS),
            row('fresh_ins_receipts', 'Insurance receipts (last load)', 'hfbi_receipt_data',
                got['ins_r'], self._INSURANCE_STALE_DAYS),
            row('fresh_ins_policies', 'Insurance policies (last load)', 'hfbi_policy_data',
                got['ins_p'], self._INSURANCE_STALE_DAYS),
            row('fresh_revenue', 'Revenue per customer (latest day)', 'rpt_ceo_all_revenue_trend',
                got['revenue'], limit),
        ]

    def health_report(self, deadline_s: float | None = None):
        """``deadline_s`` bounds the wait (the admin page passes one, so it answers
        inside the request limit); a check still running then is reported as slow."""
        end = None if deadline_s is None else time.monotonic() + deadline_s
        # System group first: connection/auth, model, RM-allocation source. The model
        # check needs no warehouse, so it reports even during an outage.
        conn = self._check_connection()
        system = [conn, self._check_model(), self._check_rm_allocation()]

        if conn['status'] == 'error':
            # Can't reach/authenticate the warehouse — running the 8 table checks would
            # just repeat this error, so mark them not-checked and point at the real cause.
            # Postgres is a separate estate: the warehouse being unreachable says
            # nothing about it, so those checks still run and still report.
            checks = (system + [self._skipped_check(*spec) for spec in self._HEALTH_CHECKS]
                      + [self._run_pg_health_check(*spec) for spec in self._PG_HEALTH_CHECKS])
            freshness = {'as_of': None, 'days_behind': None, 'status': 'error',
                         'detail': 'warehouse unreachable — see System · Warehouse connection'}
            return {'data_mode': 'live', 'freshness': freshness, 'checks': checks}

        # Side by side, not one after another: ~35 reads in series took 159-368s on a
        # slow warehouse day (2026-11-09), past the 120s request limit, and the page
        # showed "Internal Server Error". In parallel it takes as long as the slowest.
        from ...services.parallel import HEALTH_POOL as POOL
        # The as-of date first: it is the slowest read (~30-40s uncached) and both the
        # freshness banner and the Freshness rows wait on it.
        asof_fut = POOL.submit(self.as_of_date)
        from django.conf import settings as _settings
        stale_limit = int(getattr(_settings, 'C360_ALERT_DATA_STALE_DAYS', 3))
        src_futs = self._check_source_dates(stale_limit, futs={'deposits': asof_fut}, start_only=True)
        t_futs =[POOL.submit(self._run_health_check, *spec) for spec in self._HEALTH_CHECKS]
        p_futs = [POOL.submit(self._run_pg_health_check, *spec) for spec in self._PG_HEALTH_CHECKS]
        def done(fut, spec):
            r = self._within(fut, end)
            if r is self._SLOW:
                return {'key': spec[0], 'label': spec[1], 'group': spec[2],
                        'table': spec[3].split('.')[-1], 'status': 'unknown', 'value': None,
                        'detail': 'no answer in time - the warehouse is slow; refresh shortly'}
            return r
        checks = (system + [done(f, s) for f, s in zip(t_futs, self._HEALTH_CHECKS)]
                  + [done(f, s) for f, s in zip(p_futs, self._PG_HEALTH_CHECKS)])
        try:
            asof = self._within(asof_fut, end)
            if asof is self._SLOW:
                raise TimeoutError('no answer in time - the warehouse is slow; refresh shortly')
            if asof is None:
                asof = self.as_of_date()        # re-raise the real error for the detail
            days = (date.today() - asof).days
            # ONE threshold, shared with the alert emails (c360.reports.alerts).
            # These were separately hard-coded and disagreed: the page called four
            # days healthy while the alert fired at three, so the dashboard showed
            # green at the same moment the mail said the data was stale.
            from django.conf import settings
            limit = int(getattr(settings, 'C360_ALERT_DATA_STALE_DAYS', 3))
            freshness = {'as_of': asof.isoformat(), 'days_behind': days,
                         'stale_after_days': limit,
                         'status': 'ok' if days <= limit else 'stale'}
        except Exception as e:
            freshness = {'as_of': None, 'days_behind': None, 'status': 'error',
                         'detail': f'{type(e).__name__}: {str(e)[:140]}'}
        checks += self._check_source_dates(stale_limit, end, src_futs)
        return {'data_mode': 'live', 'freshness': freshness, 'checks': checks}

    @staticmethod
    def _date_lit(d: date) -> str:
        # Period bounds come from our own resolver, never user text → safe to inline.
        return f"DATE '{d.isoformat()}'"

    # eom_deposits (2.37B rows) / eom_loans are partitioned by (partition_year,
    # partition_month). Filtering eom_date alone does NOT prune — adding the
    # partition columns cuts a single-customer scan from ~11s to ~0.6s. Every EOM
    # query below carries one of these predicates.
    def _asof_part(self) -> str:
        d = self.as_of_date()
        return f" AND partition_year = {d.year} AND partition_month = {d.month} "

    @staticmethod
    def _months_between(start: date, end: date) -> list[int]:
        y, m, out = start.year, start.month, []
        while (y, m) <= (end.year, end.month):
            out.append(y * 100 + m)
            m, y = (1, y + 1) if m == 12 else (m + 1, y)
        return out

    def _range_part(self, start: date, end: date) -> str:
        months = self._months_between(start, end) or [self.as_of_date().year * 100 + self.as_of_date().month]
        return f" AND (partition_year * 100 + partition_month) IN ({','.join(str(x) for x in months)}) "

    def _recent_window(self) -> tuple[date, date, str]:
        """The last ~2 months up to as-of, for the digital-activity 'mobile' flag."""
        asof = self.as_of_date()
        py, pm = (asof.year - 1, 12) if asof.month == 1 else (asof.year, asof.month - 1)
        start = date(py, pm, 1)
        return start, asof, self._range_part(start, asof)

    def _lookback_window(self, months: int = 24, floor: date | None = None) -> tuple[date, date, str]:
        """A wide lookback up to as-of for the 'recent transactions' feed, so a
        customer's latest activity always loads even if it was months ago. If
        ``floor`` (e.g. the selected period start) is earlier, it widens further."""
        asof = self.as_of_date()
        y, m = asof.year, asof.month
        total = (y * 12 + (m - 1)) - months
        start = date(total // 12, total % 12 + 1, 1)
        if floor and floor < start:
            start = date(floor.year, floor.month, 1)
        return start, asof, self._range_part(start, asof)

    @staticmethod
    def _channel_label(raw: Any) -> str | None:
        if not raw:
            return None
        key = str(raw).strip().upper()
        if key in ('BATCH', 'SAP FINANCE GL', 'WSO2 - ENTERPRISE SERVICE BUS',
                   'ESB - ENTERPRISE SERVICE BUS', 'DEFAULT', ''):
            return None
        return _CHANNEL_DISPLAY.get(key, str(raw).strip().title())

    @classmethod
    def _feed_channel(cls, raw: Any) -> str:
        """Channel label for the transaction feed, where system postings are shown."""
        key = str(raw or '').strip().upper()
        if key in ('BATCH', 'SAP FINANCE GL', 'DEFAULT', ''):
            return 'System'
        if key in ('WSO2 - ENTERPRISE SERVICE BUS', 'ESB - ENTERPRISE SERVICE BUS'):
            return 'M-Pesa, till & PesaLink'
        return cls._channel_label(raw) or 'Other'

    @staticmethod
    def _cid(cust_id: str) -> int | None:
        try:
            return int(str(cust_id).split('.')[0])
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _clean(value: Any) -> Any:
        """Trim CHAR-padded warehouse strings; keep non-strings as-is, '' → None."""
        if isinstance(value, str):
            v = value.strip()
            return v or None
        return value

    # System / migration "users" that populate created_emp_name for bulk-loaded or
    # channel-onboarded records — these are NOT relationship officers, so they must
    # not be shown as an RM (KOCELA alone accounts for ~900k records).
    _NON_OFFICER_TOKENS = ('KOCELA', 'SYSTEM', 'MIG_CIS', 'MIGRATION', 'DEFAULT', 'BATCH', 'ATM ')

    @classmethod
    def _officer_name(cls, raw: Any) -> str | None:
        """Resolve a real servicing-officer name from created_emp_name, filtering the
        system/migration users. Returns None when the record was created by a system
        user, so the header honestly shows the RM as unsourced rather than 'KOCELA USER'."""
        v = cls._clean(raw)
        if not v:
            return None
        u = v.upper()
        if any(tok in u for tok in cls._NON_OFFICER_TOKENS):
            return None
        # Collapse the double spaces the warehouse leaves between name parts.
        return ' '.join(v.split())

    @classmethod
    def _officer_id(cls, raw: Any) -> str | None:
        """The officer/staff id (created_emp_id), suppressed for system users."""
        v = cls._clean(raw)
        if not v:
            return None
        if any(tok in v.upper() for tok in cls._NON_OFFICER_TOKENS):
            return None
        return v

    # --- current RM allocation (curated Postgres) ------------------------
    # dim_customer only carries the ACCOUNT-OPENING officer (created_emp_name), frozen
    # at onboarding — so it is wrong once a customer is reassigned to a new RM (the
    # "shows an RM no longer managing them" report). The live current RM lives in the
    # curated Postgres (retail_allocated_portfolio), which core banking / Trino cannot
    # see. We introspect that table's columns at runtime — their exact names are not
    # fixed across environments and this box can't reach the DB to check — memoise the
    # resolution, and let PG_ALLOC_* env vars pin them if auto-detection guesses wrong.
    # ANY failure (no Postgres, unreachable, table/column not found, id mismatch) →
    # callers simply keep the onboarding officer, so this never breaks the page.
    # Column priorities lead with the CONFIRMED HF names (retail_allocated_portfolio:
    # cust_id / rm_name / sales_code — verified against the portfolio backend's queries),
    # then generic fallbacks for other environments. PG_ALLOC_* env vars still override.
    _ALLOC_TTL_SECONDS = 900
    _ALLOC_CUST_COLS = ('cust_id', 'customer_id', 'cust_cif', 'customer_no', 'customer_number',
                        'cif', 'cif_no', 'cif_number', 'client_id', 'customer_cif', 'cust_no')
    _ALLOC_CODE_COLS = ('sales_code', 'salescode', 'sales_cd', 'sc_code', 'rm_code', 'officer_code')
    _ALLOC_NAME_COLS = ('rm_name', 'relationship_manager_name', 'relationship_manager',
                        'officer_name', 'account_officer_name', 'account_officer', 'manager_name',
                        'staff_name', 'rm_full_name', 'rm')
    _ALLOC_DATE_COLS = ('allocated_date', 'allocation_date', 'alloc_date', 'as_of_date',
                        'snapshot_date', 'effective_date', 'updated_at', 'modified_date', 'date')

    @staticmethod
    def _alloc_env(key: str) -> str:
        import os
        return (os.environ.get(key) or '').strip()

    def _alloc_schema(self) -> dict[str, str] | None:
        """Resolve + memoise the allocation table and its columns from the curated
        Postgres. Returns {table, cust_col, name_col, code_col, date_col} or None when
        Postgres is absent/unreachable or no suitable table is found. Negative results
        are cached on a TTL so a down PG is retried, not hammered every request."""
        if self._pg is None:
            return None
        now = time.monotonic()
        if self._alloc_meta is not None and (now - self._alloc_meta_at) < self._ALLOC_TTL_SECONDS:
            return self._alloc_meta or None    # {} sentinel => probed, unavailable
        try:
            meta = self._probe_alloc_schema()
        except Exception:
            meta = None
        self._alloc_meta = meta or {}          # cache the negative result too (TTL-bounded)
        self._alloc_meta_at = now
        return meta

    def _probe_alloc_schema(self) -> dict[str, str] | None:
        table = self._alloc_env('PG_ALLOC_TABLE')   # explicit pin wins
        if not table:
            rows = self._pg.execute(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_name ILIKE %s "
                "ORDER BY (table_name ILIKE %s) DESC, table_name LIMIT 1",
                ('%allocat%', '%retail%allocat%'))
            if not rows:
                return None
            table = f"{rows[0]['table_schema']}.{rows[0]['table_name']}"
        tbl_only = table.split('.')[-1]
        cols = [str(r['column_name']).lower() for r in self._pg.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = %s", (tbl_only,))]
        if not cols:
            return None

        def pick(env_key: str, priority: tuple[str, ...]) -> str:
            pinned = self._alloc_env(env_key).lower()
            if pinned and pinned in cols:
                return pinned
            for cand in priority:                    # exact column name first
                if cand in cols:
                    return cand
            for cand in priority:                    # then a substring match
                for c in cols:
                    if cand in c:
                        return c
            return ''

        cust = pick('PG_ALLOC_CUST_COL', self._ALLOC_CUST_COLS)
        name = pick('PG_ALLOC_NAME_COL', self._ALLOC_NAME_COLS)
        code = pick('PG_ALLOC_CODE_COL', self._ALLOC_CODE_COLS)
        dcol = pick('PG_ALLOC_DATE_COL', self._ALLOC_DATE_COLS)
        if not cust or not (name or code):
            return None                              # can't map customer → RM; give up
        return {'table': table, 'cust_col': cust, 'name_col': name, 'code_col': code, 'date_col': dcol}

    def get_current_rm(self, cust_ids) -> dict[str, dict[str, Any]]:
        """Map each customer id → their CURRENT RM ``{'name','code'}`` from the curated
        Postgres allocation. Returns ``{}`` (callers then keep the onboarding officer)
        when the allocation is unavailable or none of the ids are allocated. Batched and
        never raises — a failure degrades to the onboarding officer, never an error."""
        ids = [str(c) for c in cust_ids if c is not None and str(c).strip()]
        if not ids:
            return {}
        meta = self._alloc_schema()
        if not meta:
            return {}
        try:
            cust, name, code, dcol = (meta['cust_col'], meta['name_col'],
                                      meta['code_col'], meta['date_col'])
            select = [f"TRIM(CAST({cust} AS text)) AS cid",
                      (f"{name} AS rm_name" if name else "NULL AS rm_name"),
                      (f"{code} AS sales_code" if code else "NULL AS sales_code")]
            order = f" ORDER BY {dcol} DESC NULLS LAST" if dcol else ""
            placeholders = ','.join(['%s'] * len(ids))
            rows = self._pg.execute(
                f"SELECT {', '.join(select)} FROM {meta['table']} "
                f"WHERE TRIM(CAST({cust} AS text)) IN ({placeholders}){order}", tuple(ids))
        except Exception:
            return {}
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            cid = str(r.get('cid') or '').strip()
            if not cid or cid in out:                # first row per customer wins (latest, if ordered)
                continue
            nm, cd = self._clean(r.get('rm_name')), self._clean(r.get('sales_code'))
            if nm or cd:
                out[cid] = {'name': nm, 'code': cd}
        return out

    def get_profitability(self, cust_id) -> dict[str, Any] | None:
        """Per-customer AUM + net contribution + NPL flag from the reporting Postgres
        ``customer_allocation_base`` (100% populated). Returns None when Postgres is
        absent/unreachable or the customer isn't in the allocation base. Never raises —
        callers then badge these figures 'not sourced' rather than showing a fake."""
        if self._pg is None:
            return None
        cid = str(cust_id).strip()
        if not cid:
            return None
        try:
            rows = self._pg.execute(
                "SELECT aum_cust_id, net_after_expense, npl, main_segment, "
                "rm_name_prev, rm_code_prev FROM customer_allocation_base "
                "WHERE TRIM(CAST(cust_id AS text)) = %s LIMIT 1", (cid,))
        except Exception:
            return None
        if not rows:
            return None
        r = rows[0]

        def _num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        return {
            'aum': _num(r.get('aum_cust_id')),
            'contribution': _num(r.get('net_after_expense')),   # net after expense = profitability
            'npl': bool(_num(r.get('npl')) or 0),
            'main_segment': self._clean(r.get('main_segment')),
            'prev_rm': self._clean(r.get('rm_name_prev')),      # previous RM (reassignment signal)
        }

    def get_book_summary(self, sales_code: str | None) -> dict[str, Any] | None:
        """An RM's book (or the whole book when ``sales_code`` is None) rolled up from the
        reporting Postgres ``customer_allocation_base``: headline totals, a segment
        breakdown and the top customers by AUM. Returns None when Postgres is absent/
        unreachable (the caller then shows an honest 'not available' state). Never raises."""
        if self._pg is None:
            return None
        where, params = '', ()
        if sales_code:
            where, params = 'WHERE rm_code = %s', (str(sales_code),)
        try:
            head = self._pg.execute(
                f"""SELECT COUNT(*) AS customers,
                           COALESCE(SUM(aum_cust_id), 0)       AS aum,
                           COALESCE(SUM(deposit), 0)           AS deposits,
                           COALESCE(SUM(loans), 0)             AS loans,
                           COALESCE(SUM(net_after_expense), 0) AS contribution,
                           COALESCE(SUM(CASE WHEN npl <> 0 THEN 1 ELSE 0 END), 0) AS npl_customers,
                           COALESCE(SUM(CASE WHEN npl <> 0 THEN aum_cust_id ELSE 0 END), 0) AS npl_aum
                    FROM customer_allocation_base {where}""", params)
            segs = self._pg.execute(
                f"""SELECT main_segment AS segment, COUNT(*) AS n,
                           COALESCE(SUM(aum_cust_id), 0) AS aum
                    FROM customer_allocation_base {where}
                    GROUP BY main_segment ORDER BY aum DESC""", params)
            top = self._pg.execute(
                f"""SELECT CAST(cust_id AS text) AS cust_id, customer_name, main_segment AS segment,
                           aum_cust_id AS aum, net_after_expense AS contribution, npl
                    FROM customer_allocation_base {where}
                    ORDER BY aum_cust_id DESC NULLS LAST LIMIT 10""", params)
            # Every customer id in the book, so the headline NPL count can be checked
            # against the live book rather than left disagreeing with the list below
            # it. Bounded on purpose - see _BOOK_VERIFY_LIMIT.
            members = self._pg.execute(
                f"""SELECT CAST(cust_id AS text) AS cust_id, aum_cust_id AS aum, npl
                    FROM customer_allocation_base {where}
                    LIMIT {self._BOOK_VERIFY_LIMIT + 1}""", params)
        except Exception:
            return None
        if not head:
            return None
        h = head[0]

        def _n(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0

        npl_live = self._verify_book_npl(members)
        live_totals = self._live_book_totals(members)
        # The RM Portfolio tool's own definition of the same three figures, so the
        # two screens can be reconciled instead of merely differing.
        portfolio_view = self.get_rm_balances(sales_code)
        portfolio_customers = self.get_rm_book_size(sales_code)
        return {
            'sales_code': sales_code,
            'whole_book': sales_code is None,
            'customers': int(h.get('customers') or 0),
            'aum': round(_n(h.get('aum'))),
            'deposits': round(_n(h.get('deposits'))),
            'loans': round(_n(h.get('loans'))),
            'contribution': round(_n(h.get('contribution'))),
            'npl_customers': (npl_live['customers'] if npl_live
                              else int(h.get('npl_customers') or 0)),
            'npl_aum': (npl_live['aum'] if npl_live else round(_n(h.get('npl_aum')))),
            # Where the two NPL figures came from, so the page never shows a
            # live-checked list under a snapshot-derived headline without saying so.
            'npl_source': 'live' if npl_live else 'snapshot',
            'npl_snapshot_customers': int(h.get('npl_customers') or 0),
            'npl_snapshot_aum': round(_n(h.get('npl_aum'))),
            # The same two figures read from the live book, so the page can show why
            # it differs from a tool that reads live instead of hiding the gap. None
            # when the book is too large to total on a page load, or Trino is down.
            'live': live_totals,
            # What the RM Portfolio tool would show for this same book. Present so a
            # relationship manager comparing the two screens sees one reconciliation
            # rather than two numbers and no explanation.
            'portfolio_view': (
                {**portfolio_view, 'customers': portfolio_customers}
                if portfolio_view else
                ({'customers': portfolio_customers} if portfolio_customers else None)),
            # customer_allocation_base records no load date (all 47 columns checked),
            # so the page must not imply it knows how current these figures are.
            'snapshot_dated': False,
            'segments': [{'segment': self._clean(s.get('segment')) or 'Unsegmented',
                          'customers': int(s.get('n') or 0), 'aum': round(_n(s.get('aum')))}
                         for s in segs],
            'top_customers': self._verify_against_live(
                [{'cust_id': str(t.get('cust_id') or '').strip(),
                  'name': self._clean(t.get('customer_name')),
                  'segment': self._clean(t.get('segment')),
                  'aum': round(_n(t.get('aum'))),
                  'contribution': round(_n(t.get('contribution'))),
                  'npl_snapshot': bool(_n(t.get('npl')) or 0)} for t in top]),
        }

    #: How many customers the book will live-check on a page load. An RM's book is a
    #: few hundred and one grouped query answers it; the whole-book view is the entire
    #: bank, so beyond this the upload's own NPL figure is kept and labelled as such
    #: rather than scanning the loan book synchronously.
    _BOOK_VERIFY_LIMIT = 800

    def _live_book_totals(self, members: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Deposits, loans and how many customers still hold anything, read live.

        Shown ALONGSIDE the upload's figures rather than replacing them. The upload
        owns AUM and net contribution - no other source has those columns - so
        swapping in live totals would leave a page mixing two vintages with no way to
        tell which was which. Two numbers with a stated difference is the honest
        version, and it is what lets an RM reconcile this page against the RM
        portfolio tool instead of filing a defect.
        """
        if not members or len(members) > self._BOOK_VERIFY_LIMIT:
            return None
        ids = [i for i in {self._cid(m.get('cust_id')) for m in members} if i is not None]
        if not ids:
            return None
        try:
            standing = self.live_loan_standing(ids)
            deposits = self.live_deposit_totals(ids)
        except Exception:
            logger.warning('book: live totals unavailable', exc_info=True)
            return None
        loans = sum(float(v.get('loans') or 0) for v in standing.values())
        dep = sum(deposits.values())
        # A customer counts as still on the book when they hold lending or carry any
        # deposit position, overdrawn included. Chandarana Supermarket, sitting at a
        # flat zero with no loans, is exactly who this leaves out.
        holding = {cid for cid in ids
                   if cid in standing or abs(deposits.get(cid, 0.0)) >= 1}
        return {
            'deposits': round(dep),
            'loans': round(loans),
            'customers': len(holding),
            'as_of': self.as_of_date().isoformat(),
        }

    def _pg_table_columns(self, table: str) -> set[str]:
        """The columns a reporting-Postgres table actually has, lower-cased.

        Asked of the catalogue rather than assumed: the balance-movement tables are
        NOT a uniform monthly series. 2026 is monthly, older periods are quarterly,
        so jun_25_bal exists and jul_25_bal does not. Naming a column that was never
        created fails the whole statement.
        """
        rows = self._pg.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = %s",
            (table,))
        return {str(r.get('column_name') or '').lower() for r in rows}

    def _movement_balance(self, table: str, sales_code: str) -> tuple[float, str | None]:
        """Latest trustworthy balance for an RM in one movement table."""
        columns = self._pg_table_columns(table)
        if not columns:
            return 0.0, None
        sql, _ = rm_bal.build_sql(table, columns,
                                  has_segment='customer_segment' in columns)
        if not sql:
            return 0.0, None
        params: list[Any] = [str(sales_code)]
        if 'customer_segment' in columns:
            params.append(list(rm_bal.EXCLUDED_SEGMENTS))
        rows = self._pg.execute(sql, tuple(params))
        if not rows:
            return 0.0, None
        return rm_bal.pick(dict(rows[0]), rm_bal.ladder(columns))

    def get_rm_balances(self, sales_code: str | None) -> dict[str, Any] | None:
        """An RM's deposit and loan position, defined as the RM Portfolio tool defines it.

        Customer 360 and that tool disagreed for the same relationship manager, and
        the RM was right to report it. The difference was definitional: balances key
        on the ACCOUNT's rm_code rather than on who the customer is allocated to, and
        they come from the movement tables rather than a customer-master aggregate on
        its own refresh cycle. See c360/warehouse/rm_balances.py.

        Returns None when Postgres is absent or the tables are not there, so the page
        keeps the allocation upload's figures and says they are unverified rather
        than reporting a zero position.
        """
        if self._pg is None or not sales_code:
            return None
        try:
            dep, dep_at = self._movement_balance('daily_balance_movement', sales_code)
            loan, loan_at = self._movement_balance('loan_daily_balance_movement', sales_code)
        except Exception:
            logger.warning('rm balances unavailable for %s', sales_code, exc_info=True)
            return None
        if dep_at is None and loan_at is None:
            return None
        return {
            'deposits': round(dep),
            'deposits_as_at': dep_at,
            'loans': round(loan),
            'loans_as_at': loan_at,
            'basis': 'Balance movement, by account RM code',
        }

    def get_rm_book_size(self, sales_code: str | None) -> int | None:
        """How many customers are allocated to this RM, counted as the RM Portfolio
        tool counts them: DISTINCT cust_id in retail_allocated_portfolio.

        Customer 360 counted customer_allocation_base instead, which is a different
        table with a different population - 191 against the portfolio tool's 220 for
        the same RM.
        """
        if self._pg is None or not sales_code:
            return None
        try:
            rows = self._pg.execute(
                "SELECT COUNT(DISTINCT cust_id) AS n FROM retail_allocated_portfolio "
                "WHERE TRIM(sales_code::text) = TRIM(%s) AND cust_id IS NOT NULL",
                (str(sales_code),))
        except Exception:
            logger.warning('rm book size unavailable for %s', sales_code, exc_info=True)
            return None
        return int(rows[0].get('n') or 0) if rows else None

    def _verify_book_npl(self, members: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Recount non-performing customers from the live loan book.

        Returns None when the check cannot or should not run (no member list, a book
        larger than the bound, or the warehouse unreachable), and the caller then
        keeps the upload's figure and marks it as the upload's.
        """
        if not members or len(members) > self._BOOK_VERIFY_LIMIT:
            return None
        by_id: dict[int, float] = {}
        for m in members:
            cid = self._cid(m.get('cust_id'))
            if cid is None:
                continue
            try:
                by_id[cid] = float(m.get('aum') or 0)
            except (TypeError, ValueError):
                by_id[cid] = 0.0
        if not by_id:
            return None
        try:
            standing = self.live_loan_standing(list(by_id))
        except Exception:
            logger.warning('book: live NPL recount failed', exc_info=True)
            return None
        npl_ids = [cid for cid, st in standing.items() if st['npl']]
        return {
            'customers': len(npl_ids),
            # AUM stays the upload's number, because only the upload has an AUM
            # column. What changes is WHICH customers it is summed over.
            'aum': round(sum(by_id.get(cid, 0.0) for cid in npl_ids)),
        }

    def live_loan_standing(self, cust_ids: list[int]) -> dict[int, dict[str, Any]]:
        """Where each customer's lending actually stands at the latest close.

        eom_loans is the only delinquency source that moves daily; npl_accounts is a
        monthly file and was three months behind when this was written. Classification
        is taken worst-first across the customer's accounts, so one Overdue facility
        makes the customer Overdue even when the rest are Normal.

        Returns {cust_id: {'status', 'npl', 'loans', 'accounts'}} for customers that
        have at least one loan row; a customer absent from the result has no live
        lending, which is NOT the same as performing and is why the caller checks
        deposits too before calling anyone closed.
        """
        ids = [i for i in {self._cid(c) for c in cust_ids} if i is not None]
        if not ids:
            return {}
        inlist = ','.join(str(i) for i in ids)
        d, p = self._loan_lit(), self._loan_part()
        rows = self._t.execute(
            f"SELECT cust_id, TRIM(loan_status_ind_name) status, count(*) accounts, "
            f"SUM(lc_gross_total) gross FROM delta.gold_db.eom_loans "
            f"WHERE eom_date = {d} {p} AND cust_id IN ({inlist}) GROUP BY cust_id, 2")
        # Worst classification wins. 'Normal' is the only performing value in the
        # live vocabulary (the others are 'Overdue' and 'Write Off').
        rank = {'NORMAL': 0, 'OVERDUE': 1, 'WRITE OFF': 2}
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            cid = self._cid(r.get('cust_id'))
            if cid is None:
                continue
            status = self._clean(r.get('status')) or 'Unclassified'
            entry = out.setdefault(cid, {'status': status, 'npl': False, 'loans': 0.0,
                                         'accounts': 0})
            entry['loans'] += float(r.get('gross') or 0)
            entry['accounts'] += int(r.get('accounts') or 0)
            if rank.get(status.upper(), 0) >= rank.get(str(entry['status']).upper(), 0):
                entry['status'] = status
        for entry in out.values():
            entry['npl'] = str(entry['status']).upper() in ('OVERDUE', 'WRITE OFF')
            entry['loans'] = round(entry['loans'])
        return out

    def live_deposit_totals(self, cust_ids: list[int]) -> dict[int, float]:
        """Deposit balance per customer at the latest close, for customers that have one."""
        ids = [i for i in {self._cid(c) for c in cust_ids} if i is not None]
        if not ids:
            return {}
        inlist = ','.join(str(i) for i in ids)
        d, p = self._as_of_lit(), self._asof_part()
        rows = self._t.execute(
            f"SELECT cust_id, SUM(euro_book_bal) bal, count(*) accounts "
            f"FROM delta.gold_db.eom_deposits WHERE eom_date = {d} {p} "
            f"AND cust_id IN ({inlist}) GROUP BY cust_id")
        return {self._cid(r['cust_id']): float(r.get('bal') or 0)
                for r in rows if self._cid(r.get('cust_id')) is not None}

    def _verify_against_live(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Reconcile snapshot rows against the live book, and say where they disagree.

        The snapshot is not overwritten quietly. Each row carries what the snapshot
        said, what the live book says, and a flag when the two differ - an RM who was
        shown a wrong badge yesterday needs to see that it was corrected, not just
        find a different answer today with no explanation.
        """
        if not rows:
            return rows
        ids = [r['cust_id'] for r in rows]
        try:
            standing = self.live_loan_standing(ids)
            deposits = self.live_deposit_totals(ids)
        except Exception:
            # Live check unavailable: fall back to the snapshot, but say so rather
            # than presenting an unverified flag as if it had been checked.
            logger.warning('book: live verification failed, falling back to snapshot',
                           exc_info=True)
            for r in rows:
                r['npl'] = r.pop('npl_snapshot', False)
                r['npl_source'] = 'snapshot'
                r['verified'] = False
            return rows

        out = []
        for r in rows:
            cid = self._cid(r['cust_id'])
            live = standing.get(cid)
            bal = deposits.get(cid)
            snap = r.pop('npl_snapshot', False)
            if live is not None:
                r['npl'] = live['npl']
                r['npl_source'] = 'live'
                r['live_status'] = live['status']
                r['live_loans'] = live['loans']
            else:
                # No live lending. That is not evidence of performing, so the badge
                # is dropped rather than flipped to a confident 'performing'.
                r['npl'] = False
                r['npl_source'] = 'no_live_lending'
                r['live_status'] = None
                r['live_loans'] = 0
            r['verified'] = True
            r['npl_was_snapshot'] = snap
            r['npl_corrected'] = bool(snap) != bool(r['npl'])
            r['live_deposits'] = round(bal) if bal is not None else None
            # Closed: nothing lent and no deposit balance left. Chandarana Supermarket
            # sat at the top of a book on KES 9.31M of snapshot AUM in exactly this
            # state, three months after the customer closed the account.
            r['closed'] = live is None and (bal is None or abs(bal) < 1)
            out.append(r)
        return out

    # 'INTERNAL ACCOUNTS' is the bank's own ledger/clearing/suspense estate (CBK
    # clearing, M-Pesa float, treasury margin, nostro) — NOT customers. They carry
    # huge volatile/negative balances that distort every portfolio aggregate, so they
    # are excluded from all book-level rollups and from customer discovery.
    _INTERNAL_SEGMENT = 'INTERNAL ACCOUNTS'

    def _internal_ids(self) -> list[int]:
        if self._internal_ids_cache is None:
            rows = self._t.execute(
                "SELECT CAST(customer_id AS BIGINT) id FROM delta.gold_db.dim_customer "
                "WHERE customer_segment = ?", (self._INTERNAL_SEGMENT,))
            self._internal_ids_cache = [int(r['id']) for r in rows if r.get('id') is not None]
        return self._internal_ids_cache

    def _not_internal_cid(self, col: str = 'cust_id') -> str:
        """SQL clause excluding internal accounts by id (for scans without a segment
        join). Empty when there are none."""
        ids = self._internal_ids()
        if not ids:
            return ''
        return f" AND {col} NOT IN ({','.join(str(i) for i in ids)}) "

    @staticmethod
    def _dep_book_filter(alias: str = '') -> str:
        """Deposit rows that count toward the book total (ETL: no DFS, no custodial)."""
        prods = ','.join(str(x) for x in book_rules.DEP_EXCLUDED_PRODUCTS)
        accs = ','.join(f"'{a}'" for a in book_rules.DEP_EXCLUDED_ACCOUNTS)
        # COALESCE: a NULL product or account must stay in (NOT IN on NULL drops the row).
        # Gold account_no carries a '-0' suffix ('4339973201-0'); the ETL's list does not,
        # so the suffix is dropped before matching. Matching the raw value excluded nothing.
        return (f" AND COALESCE(TRY_CAST({alias}id_product AS integer), -1) NOT IN ({prods}) "
                f" AND COALESCE(split_part(TRIM({alias}account_no), '-', 1), '') NOT IN ({accs}) ")

    @staticmethod
    def _cash_margin_join(day: date, alias: str = 'e') -> str:
        """LEFT JOIN adding the ETL's cash margins on ``day`` as ``cm.amt``."""
        m = book_rules.cash_margins_on(day)
        if not m:
            return f"LEFT JOIN (SELECT CAST(NULL AS varchar) acc, 0e0 amt) cm ON FALSE"
        rows = ','.join(f"('{a}', {v!r}e0)" for a, v in sorted(m.items()))
        # account_no is '9783906612-0' in gold; the ETL's margins are keyed without '-0'.
        return f"LEFT JOIN (VALUES {rows}) AS cm(acc, amt) ON cm.acc = split_part(TRIM({alias}.account_no), '-', 1)"

    @staticmethod
    def _loan_book_filter(alias: str = '') -> str:
        """Loan rows that count toward the book total (ETL: gross > 0, no auction shortfalls)."""
        ids = ','.join(str(i) for i in book_rules.LOAN_EXCLUDED_CUSTOMERS)
        return f" AND {alias}lc_gross_total > 0 AND {alias}cust_id NOT IN ({ids}) "

    @staticmethod
    def _seg_label(raw: Any) -> str:
        """Display label for a segment; 'UNKNOWN'/blank → 'Unsegmented' (these are
        real customers with no segment assigned, not a distinct real segment)."""
        v = (str(raw).strip() if raw is not None else '')
        if not v or v.upper() in ('UNKNOWN', 'NULL', 'NONE'):
            return 'Unsegmented'
        return v

    @staticmethod
    def _safe_date(value: Any) -> str | None:
        """Sanitise a date coming back as a string. Production has placeholder
        dates like '0000-12-30' (year 0) that break Python date mapping, so date
        columns are selected as varchar and cleaned here."""
        if not value:
            return None
        s = str(value).strip()
        if not s or s.startswith('0000') or s[:4] in {'0001', '1900', '9999'}:
            return None
        return s[:10]

    # dim_customer.cust_type is a coded field: 1 = a natural person, 2 = a
    # registered organisation (companies, churches, co-operatives, self-help
    # groups — where the bank's non-profit customers sit), 3 = correspondent /
    # internal ledger accounts. Anything else is left unlabelled rather than guessed.
    _CUST_TYPE_LABELS = {'1': 'Individual', '2': 'Organisation', '3': 'Correspondent / internal'}

    @classmethod
    def _cust_type_label(cls, raw: Any) -> str | None:
        return cls._CUST_TYPE_LABELS.get(str(raw).strip().split('.')[0]) if raw is not None else None

    @classmethod
    def _is_individual(cls, raw: Any) -> bool:
        return str(raw).strip().split('.')[0] == '1' if raw is not None else False

    @classmethod
    def _id_type(cls, issue_authority: Any, cust_type: Any) -> str | None:
        """Classify the identification document from the (free-text, misspelt)
        issuing authority. Registrar of Companies → the certificate-of-incorporation /
        business-registration number; Immigration → passport/alien ID; otherwise the
        Kenyan national ID. Organisations with a blank authority still read as a
        registration number, individuals as a national ID."""
        ia = (str(issue_authority).strip().upper() if issue_authority is not None else '')
        if not ia:
            if cls._is_individual(cust_type):
                return 'National ID'
            return 'Registration no.' if cls._cust_type_label(cust_type) == 'Organisation' else None
        if 'COMPAN' in ia or 'BUSINESS' in ia or ('REGISTRAR' in ia and 'PERSON' not in ia and 'BIRTH' not in ia):
            return 'Company registration'
        if 'IMMIGRATION' in ia or 'PASSPORT' in ia or 'ALIEN' in ia:
            return 'Passport / alien ID'
        if 'BIRTH' in ia:
            return 'Birth certificate'
        if 'DEFENCE' in ia or 'DEFENSE' in ia or 'MILITARY' in ia:
            return 'Military ID'
        return 'National ID'

    @classmethod
    def _gender(cls, raw: Any) -> str | None:
        v = cls._clean(raw)
        if not v:
            return None
        head = str(v).strip().upper()[0]
        return {'M': 'Male', 'F': 'Female'}.get(head, str(v).strip().title())

    # --- identity (dim_customer only → guaranteed one row) ---------------
    def get_customer(self, cust_id: str) -> dict[str, Any] | None:
        # An the property register id resolves against the property register instead of the bank's
        # customer master. Routing it here rather than in the view means the customer
        # page, the scope check and the staff sieve all work on these records
        # unchanged - and every OTHER gateway method still parses the id through
        # _cid(), which rejects it, so no bank figure can ever be attached to a
        # client who has no bank relationship.
        client_id_int = prop_reg.parse_id(cust_id)
        if client_id_int is not None:
            return self.get_property_client(client_id_int)
        # Same argument for the insurance register: its own namespace, so no bank
        # query can resolve one of its ids and attach somebody else's balances.
        ins_key = ins_reg.parse_id(cust_id)
        if ins_key is not None:
            return self.get_insurance_client(ins_key)
        cid = self._cid(cust_id)
        if cid is None:
            return None
        rows = self._t.execute(
            """
            SELECT CAST(customer_id AS BIGINT) AS id, full_name, customer_segment,
                   account_branch_name, account_branch_number,
                   fk_bankemployeeid, created_emp_id, created_emp_name,
                   primary_mobile_no, mobile_tel2, telephone_1, e_mail, address,
                   customer_id_no, issue_authority, cust_type, kra_pin_status,
                   sex, city_of_birth, employer,
                   CAST(date_of_birth AS varchar) AS date_of_birth,
                   CAST(account_opening_date AS varchar) AS account_opening_date,
                   CAST(cust_open_date AS varchar) AS cust_open_date,
                   cust_status
            FROM delta.gold_db.dim_customer
            WHERE customer_id = ?
            """,
            (cid,),
        )
        if not rows:
            return None
        r = rows[0]
        opened = self._safe_date(r.get('account_opening_date')) or self._safe_date(r.get('cust_open_date'))
        status = (r.get('cust_status') or '').strip().upper()
        id_no = self._clean(r.get('customer_id_no'))
        cust_type = r.get('cust_type')
        # RM: prefer the CURRENT allocation (retail_allocated_portfolio, curated
        # Postgres); fall back to the account-opening officer when the allocation is
        # unavailable or this customer isn't allocated. rm_source lets the header label
        # which one it is, so a fallback name is never passed off as the current RM.
        onboard_name = self._officer_name(r.get('created_emp_name'))
        onboard_code = self._officer_id(r.get('created_emp_id'))
        alloc = self.get_current_rm([r['id']]).get(str(r['id']))
        if alloc and (alloc.get('name') or alloc.get('code')):
            rm_name = alloc.get('name') or onboard_name
            sales_code = alloc.get('code') or onboard_code
            rm_source = 'allocation'
        else:
            rm_name, sales_code, rm_source = onboard_name, onboard_code, 'onboarding'
        return {
            'cust_id': str(r['id']),
            'name': self._clean(r.get('full_name')),
            'segment': self._seg_label(r.get('customer_segment')),
            'branch': self._clean(r.get('account_branch_name')),
            'rm_name': rm_name,
            'sales_code': sales_code,
            # 'allocation' = current RM from retail_allocated_portfolio; 'onboarding' =
            # the account-opening officer fallback (labelled honestly in the header).
            'rm_source': rm_source,
            'mobile': self._clean(r.get('primary_mobile_no')),
            'email': self._clean(r.get('e_mail')),
            'id_no': id_no,
            'active': status not in {'C', 'CLOSED', 'I', 'INACTIVE', 'D'},
            # HF-staff confidentiality (admin-only). Any of the signals in rbac/staff.py
            # marks the record; the query layer 404s it for non-admins.
            'is_staff': is_staff_from_fields(
                employer=r.get('employer'), segment=r.get('customer_segment'),
                bank_employee_id=r.get('fk_bankemployeeid')),
            # Risk feed exists (aml_customer.risk_class) but is blank in production,
            # so the eligibility gate correctly stays pending — do not fake it.
            'risk_class': None,
            'crb_status': None,
            'kyc_status': None,
            # Now genuinely sourced from dim_customer.account_opening_date.
            'relationship_since': opened,
            # Bio & identification (backlog item #1). Only fields that genuinely
            # apply are populated; DOB/gender/birthplace are individual-only, so an
            # organisation legitimately carries none (an honest N/A, not a bare '--').
            'bio': {
                'customer_type': self._cust_type_label(cust_type),
                'id_type': self._id_type(r.get('issue_authority'), cust_type),
                'id_no': id_no,
                'issuing_authority': self._clean(r.get('issue_authority')),
                'kra_pin_status': self._clean(r.get('kra_pin_status')),
                'date_of_birth': self._safe_date(r.get('date_of_birth')) if self._is_individual(cust_type) else None,
                'gender': self._gender(r.get('sex')) if self._is_individual(cust_type) else None,
                'city_of_birth': self._clean(r.get('city_of_birth')) if self._is_individual(cust_type) else None,
                'employer': self._clean(r.get('employer')),
                'address': self._clean(r.get('address')),
                'alt_phone': self._clean(r.get('mobile_tel2')) or self._clean(r.get('telephone_1')),
                'branch': self._clean(r.get('account_branch_name')),
                'account_open_date': opened,
            },
        }

    # --- value (pre-aggregated → dedup-safe) -----------------------------
    def get_relationship_value(self, cust_id: str) -> dict[str, Any]:
        cid = self._cid(cust_id)
        if cid is None:
            return {'relationship_value': 0, 'deposits': 0, 'loans': 0, 'revenue': 0}
        d, p = self._as_of_lit(), self._asof_part()
        ld, lp = self._loan_lit(), self._loan_part()
        rows = self._t.execute(
            f"""
            SELECT
              (SELECT COALESCE(SUM(euro_book_bal), 0) FROM delta.gold_db.eom_deposits
                 WHERE eom_date = {d} {p} AND cust_id = ?) AS deposits,
              (SELECT COALESCE(SUM(lc_gross_total), 0) FROM delta.gold_db.eom_loans
                 WHERE eom_date = {ld} {lp} AND cust_id = ?) AS loans
            """,
            (cid, cid),
        )
        deposits = float(rows[0]['deposits'] or 0)
        loans = float(rows[0]['loans'] or 0)
        return {
            'relationship_value': round(deposits + loans),
            'deposits': round(deposits),
            'loans': round(loans),
            'revenue': 0,  # not sourced from a single reconciled column yet
        }

    # --- per-account lists (one row per account, no fan-out) -------------
    def get_deposit_accounts(self, cust_id: str) -> list[dict[str, Any]]:
        cid = self._cid(cust_id)
        if cid is None:
            return []
        rows = self._t.execute(
            f"""
            SELECT account_no, product_desc, euro_book_bal, book_balance, currency, entry_status,
                   CAST(last_trx_date AS varchar) AS last_trx_date
            FROM delta.gold_db.eom_deposits
            WHERE eom_date = {self._as_of_lit()} {self._asof_part()} AND cust_id = ?
              AND euro_book_bal <> 0
            ORDER BY euro_book_bal DESC
            LIMIT 40
            """,
            (cid,),
        )
        out = []
        for r in rows:
            es = str(r.get('entry_status')).split('.')[0] if r.get('entry_status') is not None else ''
            out.append({
                'account_no': str(r.get('account_no') or '').strip(),
                'product': self._clean(r.get('product_desc')) or 'Deposit account',
                'balance': round(float(r.get('euro_book_bal') or 0)),
                'currency': 'KES',
                **_own_currency(r.get('currency'), r.get('book_balance')),
                'status': _ENTRY_STATUS.get(es, 'Active'),
                'last_transaction_date': self._safe_date(r.get('last_trx_date')),
            })
        return out

    def get_loan_accounts(self, cust_id: str) -> list[dict[str, Any]]:
        cid = self._cid(cust_id)
        if cid is None:
            return []
        rows = self._t.execute(
            f"""
            SELECT account_no, product_desc, lc_gross_total, gross_total, currency,
                   CAST(acc_open_dt AS varchar) AS acc_open_dt,
                   loan_status_ind_name, final_sub_class
            FROM delta.gold_db.eom_loans
            WHERE eom_date = {self._loan_lit()} {self._loan_part()} AND cust_id = ?
              AND lc_gross_total <> 0
            ORDER BY lc_gross_total DESC
            LIMIT 40
            """,
            (cid,),
        )
        return [{
            'account_no': str(r.get('account_no') or '').strip(),
            'product': self._clean(r.get('product_desc')) or 'Loan facility',
            'outstanding_balance': round(float(r.get('lc_gross_total') or 0)),
            'currency': 'KES',
            **_own_currency(r.get('currency'), r.get('gross_total')),
            'classification': self._clean(r.get('loan_status_ind_name')) or self._clean(r.get('final_sub_class')) or 'Performing',
            'opened': self._safe_date(r.get('acc_open_dt')),
        } for r in rows]

    # --- search (identity only; value is per-customer on the detail page) -
    def search_customers(self, query, *, sales_codes, limit=25, include_staff=True):
        raw = (query or '').strip()
        like = f"%{raw.lower()}%"
        # Identification-document search (backlog item #2): match the raw ID number
        # ignoring the punctuation the warehouse stores (spaces, dots, slashes — e.g.
        # 'BN/2016/447587', 'C.123502', national IDs). Only engaged for a reasonably
        # specific token (≥5 alphanumerics) so a short name query doesn't sweep in
        # every ID that happens to contain those characters.
        id_norm = _re.sub(r'[^A-Za-z0-9]', '', raw).upper()
        id_guard = id_norm if len(id_norm) >= 5 else ''
        id_like = f"%{id_norm}%"
        # Staff customers are admin-only; when excluding them, over-fetch so the filtered
        # page still fills to `limit` rather than showing a short list.
        fetch = int(limit) if include_staff else min(int(limit) * 4, 200)
        rows = self._t.execute(
            """
            SELECT CAST(customer_id AS BIGINT) AS id, full_name, customer_segment,
                   account_branch_name, created_emp_id, created_emp_name,
                   customer_id_no, issue_authority, cust_type, employer, fk_bankemployeeid
            FROM delta.gold_db.dim_customer
            WHERE full_name IS NOT NULL
              AND customer_segment <> 'INTERNAL ACCOUNTS'
              AND (LOWER(full_name) LIKE ?
                   OR CAST(CAST(customer_id AS BIGINT) AS varchar) LIKE ?
                   OR (? <> '' AND UPPER(REPLACE(REPLACE(REPLACE(TRIM(customer_id_no), ' ', ''), '.', ''), '/', '')) LIKE ?))
            LIMIT ?
            """,
            (like, like, id_guard, id_like, fetch),
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            staff = is_staff_from_fields(
                employer=r.get('employer'), segment=r.get('customer_segment'),
                bank_employee_id=r.get('fk_bankemployeeid'))
            if staff and not include_staff:
                continue
            out.append({
                'cust_id': str(r['id']), 'name': self._clean(r.get('full_name')),
                'segment': self._seg_label(r.get('customer_segment')), 'branch': self._clean(r.get('account_branch_name')),
                'sales_code': self._officer_id(r.get('created_emp_id')),
                'rm_name': self._officer_name(r.get('created_emp_name')),
                'id_no': self._clean(r.get('customer_id_no')),
                'id_type': self._id_type(r.get('issue_authority'), r.get('cust_type')),
                'customer_type': self._cust_type_label(r.get('cust_type')),
                'is_staff': staff,
            })
            if len(out) >= int(limit):
                break
        # Prefer the current RM allocation over the account-opening officer (one batched
        # lookup; a no-op when the Postgres allocation is unavailable).
        alloc = self.get_current_rm([row['cust_id'] for row in out])
        if alloc:
            for row in out:
                cur = alloc.get(row['cust_id'])
                if cur:
                    row['rm_name'] = cur.get('name') or row['rm_name']
                    row['sales_code'] = cur.get('code') or row['sales_code']
        return out

    # --- product holdings (canonical flags derived from real products) --------
    def get_product_holdings(self, cust_id):
        flags = {k: False for k in CANON_LABELS}
        cid = self._cid(cust_id)
        if cid is None:
            return {'flags': flags, 'product_map': dict(CANON_LABELS)}
        d, pp = self._as_of_lit(), self._asof_part()
        dep = self._t.execute(
            f"SELECT DISTINCT product_desc p FROM delta.gold_db.eom_deposits "
            f"WHERE eom_date={d} {pp} AND cust_id=?", (cid,))
        loan = self._t.execute(
            f"SELECT DISTINCT product_desc p FROM delta.gold_db.eom_loans "
            f"WHERE eom_date={self._loan_lit()} {self._loan_part()} AND cust_id=?", (cid,))
        for r in dep:
            self._apply_flags(flags, r.get('p'), _DEPOSIT_KEYWORDS, base='deposit')
        for r in loan:
            self._apply_flags(flags, r.get('p'), _LOAN_KEYWORDS, base=None)
        # Mobile-banking flag: any recent transaction on a digital channel.
        _, _, rp = self._recent_window()
        dig = self._t.execute(
            f"SELECT COUNT(*) n FROM delta.gold_db.fact_dep_trx_recording "
            f"WHERE customer_id=? {rp} "
            f"AND {_DIGITAL_USE_SQL}", (cid,))
        if dig and (dig[0].get('n') or 0) > 0:
            flags['mobile'] = True
        return {'flags': flags, 'product_map': dict(CANON_LABELS)}

    @staticmethod
    def _apply_flags(flags: dict, desc: Any, keywords, *, base: str | None) -> None:
        if base:
            flags[base] = True
        if not desc:
            return
        low = str(desc).lower()
        for needle, key in keywords:
            if needle in low:
                flags[key] = True
                return

    # --- per-customer balance series (grouped by EOM day → dedup-safe) --------
    def deposit_loan_series(self, cust_id, period):
        cid = self._cid(cust_id)
        if cid is None:
            return {'deposits': [], 'loans': []}
        lo, hi = self._date_lit(period.start), self._date_lit(period.end)
        rp = self._range_part(period.start, period.end)
        dep = self._t.execute(
            f"SELECT CAST(eom_date AS varchar) p, SUM(euro_book_bal) b "
            f"FROM delta.gold_db.eom_deposits "
            f"WHERE cust_id=? {rp} AND eom_date BETWEEN {lo} AND {hi} "
            f"GROUP BY eom_date ORDER BY eom_date", (cid,))
        loan = self._t.execute(
            f"SELECT CAST(eom_date AS varchar) p, SUM(lc_gross_total) b "
            f"FROM delta.gold_db.eom_loans "
            f"WHERE cust_id=? {rp} AND eom_date BETWEEN {lo} AND {hi} "
            f"GROUP BY eom_date ORDER BY eom_date", (cid,))
        return {
            'deposits': [{'period': self._safe_date(r['p']), 'balance': round(float(r['b'] or 0))}
                         for r in dep if self._safe_date(r['p'])],
            'loans': [{'period': self._safe_date(r['p']), 'balance': round(float(r['b'] or 0))}
                      for r in loan if self._safe_date(r['p'])],
        }

    def get_retention_signal(self, cust_id):
        """Silent-attrition early warning (see c360/retention.py). Compares the
        earliest vs latest deposit snapshot in the trailing ~quarter (one
        partition-pruned scan) → DERIVED retention flag. None when there isn't
        enough history, or the account had no positive balance to erode from."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        asof = self.as_of_date()
        start = asof - timedelta(days=95)
        lo, hi = self._date_lit(start), self._date_lit(asof)
        rp = self._range_part(start, asof)
        rows = self._t.execute(
            f"SELECT CAST(eom_date AS varchar) p, SUM(euro_book_bal) b "
            f"FROM delta.gold_db.eom_deposits "
            f"WHERE cust_id=? {rp} AND eom_date BETWEEN {lo} AND {hi} "
            f"GROUP BY eom_date ORDER BY eom_date", (cid,))
        pts = [(self._safe_date(r['p']), float(r['b'] or 0)) for r in rows]
        pts = [(d, b) for d, b in pts if d]
        if len(pts) < 2:
            return None
        sig = retention_derive.classify_retention(pts[0][1], pts[-1][1])
        if sig is None:
            return None
        sig['from'] = pts[0][0]
        sig['to'] = pts[-1][0]
        return sig

    def disbursement_vs_balance_series(self, cust_id, period):
        cid = self._cid(cust_id)
        if cid is None:
            return {'disbursed': [], 'balance': []}
        lo, hi = self._date_lit(period.start), self._date_lit(period.end)
        rp = self._range_part(period.start, period.end)
        rows = self._t.execute(
            f"SELECT CAST(eom_date AS varchar) p, SUM(tot_drawdown_amn * fixing_rate) d, SUM(lc_gross_total) b "
            f"FROM delta.gold_db.eom_loans "
            f"WHERE cust_id=? {rp} AND eom_date BETWEEN {lo} AND {hi} "
            f"GROUP BY eom_date ORDER BY eom_date", (cid,))
        disbursed, balance = [], []
        for r in rows:
            p = self._safe_date(r['p'])
            if not p:
                continue
            disbursed.append({'period': p, 'amount': round(float(r['d'] or 0))})
            balance.append({'period': p, 'amount': round(float(r['b'] or 0))})
        return {'disbursed': disbursed, 'balance': balance}

    # --- transaction activity trend (fact_dep_trx_recording, daily count) -----
    # Count of customer-facing transactions per day: dense, covers every customer,
    # runs right up to the as-of day. (The rpt_c360 trend table was empty for
    # ~all customers — that was the "no data" on this chart.)
    def transaction_series(self, cust_id, period):
        cid = self._cid(cust_id)
        if cid is None:
            return []
        end = self._txn_end(period.end)
        lo, hi = self._date_lit(period.start), self._date_lit(end)
        rp = self._range_part(period.start, end)
        rows = self._t.execute(
            f"SELECT CAST(transaction_date AS varchar) d, COUNT(*) n "
            f"FROM delta.gold_db.fact_dep_trx_recording "
            f"WHERE customer_id=? {rp} AND transaction_date BETWEEN {lo} AND {hi} "
            f"AND {_ENGAGEMENT_SQL} "
            f"GROUP BY CAST(transaction_date AS varchar) ORDER BY 1", (cid,))
        return [{'period': self._safe_date(r['d']), 'count': int(r['n'] or 0)}
                for r in rows if self._safe_date(r['d'])]

    def channel_usage(self, cust_id, period):
        cid = self._cid(cust_id)
        if cid is None:
            return []
        end = self._txn_end(period.end)
        lo, hi = self._date_lit(period.start), self._date_lit(end)
        rp = self._range_part(period.start, end)
        rows = self._t.execute(
            f"SELECT TRIM(channel_description) ch, COUNT(*) n "
            f"FROM delta.gold_db.fact_dep_trx_recording "
            f"WHERE customer_id=? {rp} AND transaction_date BETWEEN {lo} AND {hi} "
            f"AND {_ENGAGEMENT_SQL} "
            f"GROUP BY TRIM(channel_description)", (cid,))
        agg: dict[str, int] = {}
        for r in rows:
            label = self._feed_channel(r.get('ch'))
            if label:
                agg[label] = agg.get(label, 0) + int(r['n'] or 0)
        total = sum(agg.values())
        if total <= 0:
            return []
        ordered = sorted(agg.items(), key=lambda kv: kv[1], reverse=True)
        return [{'channel': name, 'share': round(n / total, 4)} for name, n in ordered]

    def recent_transactions(self, cust_id, *, period=None, limit=8, lookback_months=24,
                            engagement_only=False):
        """The customer's latest money movements, newest first, up to the newest posting
        in the ledger (which runs ahead of the balance snapshot).

        Every real movement is included, on every channel: salary journal credits,
        standing orders, cheque clearing and incoming RTGS are posted on the ledger's
        "system" channels, and leaving those out showed a salaried customer's account
        as nothing but M-Pesa sends. Amounts are SIGNED (money out is negative) and
        are what the account actually moved by, so an M-Pesa send includes its fee.

        Uses a wide (24-month) lookback so the feed always loads even for a customer
        whose last movement was months ago; a period widens it further.
        ``engagement_only`` keeps to customer-initiated movements - the
        recommendation engine's activity probe, which must not count standing orders."""
        cid = self._cid(cust_id)
        if cid is None:
            return []
        floor = getattr(period, 'start', None)
        start, _, _ = self._lookback_window(lookback_months, floor=floor)
        hi = self.ledger_as_of()
        scope = _ENGAGEMENT_SQL if engagement_only else _MOVEMENT_SQL

        def fetch(lo: date, top: date, n: int) -> list[dict]:
            return self._t.execute(
                f"SELECT CAST(transaction_date AS varchar) d, TRIM(justific_descrption) j, "
                f"channel_description ch, o_final_acc_amount * {self._trx_fx} amt, TRIM(product_description) prod "
                f"FROM delta.gold_db.fact_dep_trx_recording "
                f"WHERE customer_id=? {self._range_part(lo, top)} "
                f"AND transaction_date BETWEEN {self._date_lit(lo)} AND {self._date_lit(top)} "
                f"AND {scope} "
                f"ORDER BY transaction_date DESC, tun_internal_sn DESC LIMIT ?", (cid, int(n)))

        # Newest three months first; reach back further only when they do not fill the
        # feed. Same rows either way - the older read starts the day before the recent
        # one ends - but most customers never pay for the 24-month scan.
        recent_lo = max(start, self._lookback_window(3)[0])
        rows = fetch(recent_lo, hi, limit)
        if len(rows) < int(limit) and start < recent_lo:
            rows += fetch(start, recent_lo - timedelta(days=1), int(limit) - len(rows))
        out = []
        for r in rows:
            out.append({
                'date': self._safe_date(r.get('d')),
                'description': (self._clean(r.get('j')) or 'Transaction').title(),
                'account': (self._clean(r.get('prod')) or '').title() or None,
                'channel': self._feed_channel(r.get('ch')),
                'amount': round(float(r.get('amt') or 0)),
                'currency': 'KES',
            })
        return out

    def _months_ago(self, n: int) -> date:
        """First day of the month ``n`` months before the as-of month."""
        asof = self.as_of_date()
        total = asof.year * 12 + (asof.month - 1) - n
        return date(total // 12, total % 12 + 1, 1)

    # Descending, NON-overlapping lookback windows (months-before-as-of: older, newer),
    # scanned newest first. We stop at the first that holds a transaction, so a recently
    # active customer pays only a small partition-pruned scan and only a long-dormant one
    # reaches back a dozen years, never the whole 2.37B-row fact table.
    _LAST_TXN_WINDOWS = ((12, 0), (36, 12), (84, 36), (144, 84))

    def last_transaction_date(self, cust_id: str):
        """The customer's most recent CUSTOMER-FACING transaction date, all-time: the
        honest 'when was this account last active'. Uses the same table and channel /
        accrued-interest filters as ``recent_transactions`` so it agrees with the
        transaction history a user browses: an account can read 'Active' yet show nothing
        under a YTD filter because its last real transaction was years ago. Deliberately
        NOT ``eom_deposits.last_trx_date`` — that column moves with month-end interest /
        system postings and would report a misleadingly recent date.

        Cost varies (a recent customer is one cheap scan; a decade-dormant one walks the
        windows), so callers MUST treat it as a slow probe and keep it off the hot path.
        Returns None when nothing customer-facing is found within ~12 years."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        asof = self.ledger_as_of()
        for older, newer in self._LAST_TXN_WINDOWS:
            lo = self._months_ago(older)
            hi = asof if newer == 0 else self._months_ago(newer)
            rp = self._range_part(lo, hi)
            rows = self._t.execute(
                f"SELECT CAST(MAX(transaction_date) AS varchar) d "
                f"FROM delta.gold_db.fact_dep_trx_recording "
                f"WHERE customer_id=? {rp} "
                f"AND transaction_date BETWEEN {self._date_lit(lo)} AND {self._date_lit(hi)} "
                f"AND {_ENGAGEMENT_SQL}", (cid,))
            d = self._safe_date(rows[0]['d']) if rows else None
            if d:
                return d
        return None

    # --- bounded live portfolio sample (whole-book stays precompute, §6) ------
    def list_customers(self, *, sales_codes, include_staff: bool = True, sample: int = 200):
        """A bounded set of real loan-holding customers (meaningful value),
        aggregated dedup-safe — feeds the RM-scoped/mock overview fallback. Staff
        customers are dropped unless ``include_staff`` (admin-only)."""
        d, p = self._as_of_lit(), self._asof_part()
        id_rows = self._t.execute(
            f"SELECT DISTINCT cust_id FROM delta.gold_db.eom_loans "
            f"WHERE eom_date={d} {p} AND cust_id IS NOT NULL LIMIT {int(sample)}")
        ids = [self._cid(r['cust_id']) for r in id_rows]
        rows = self._aggregate_customers([i for i in ids if i is not None])
        return rows if include_staff else [r for r in rows if not r.get('is_staff')]

    def list_prospects(self, *, sample: int = 150):
        """Cross-sell *prospects* for the worklist: real customers in higher-value
        segments who currently hold only 1–2 deposit products, so they sit below
        their segment's product average and rule C has genuine gaps to surface."""
        d, p = self._as_of_lit(), self._asof_part()
        id_rows = self._t.execute(
            f"SELECT e.cust_id c FROM ("
            f"  SELECT cust_id, COUNT(DISTINCT product_desc) pc FROM delta.gold_db.eom_deposits "
            f"  WHERE eom_date={d} {p} GROUP BY cust_id HAVING COUNT(DISTINCT product_desc) BETWEEN 1 AND 2) e "
            f"JOIN delta.gold_db.dim_customer dc ON dc.customer_id=e.cust_id "
            f"WHERE dc.customer_segment IN ('PRIVATE','STANDARD','MEDIUM ENTERPRISES',"
            f"'SMALL ENTERPRISES','INSTITUTIONAL BANKING','PROJECT FINANCE','SCHEME') "
            f"LIMIT {int(sample)}", ())
        ids = [self._cid(r['c']) for r in id_rows]
        return self._aggregate_customers([i for i in ids if i is not None])

    def _aggregate_customers(self, ids: list[int]) -> list[dict]:
        """Batch dedup-safe aggregation (value / products / identity) for an id set."""
        if not ids:
            return []
        d, p = self._as_of_lit(), self._asof_part()
        inlist = ','.join(str(i) for i in ids)
        dep = {self._cid(r['c']): (float(r['v'] or 0), int(r['n'] or 0)) for r in self._t.execute(
            f"SELECT cust_id c, SUM(euro_book_bal) v, COUNT(DISTINCT product_desc) n "
            f"FROM delta.gold_db.eom_deposits WHERE eom_date={d} {p} AND cust_id IN ({inlist}) GROUP BY cust_id")}
        loan = {self._cid(r['c']): (float(r['v'] or 0), int(r['n'] or 0)) for r in self._t.execute(
            f"SELECT cust_id c, SUM(lc_gross_total) v, COUNT(DISTINCT product_desc) n "
            f"FROM delta.gold_db.eom_loans WHERE eom_date={d} {p} AND cust_id IN ({inlist}) GROUP BY cust_id")}
        idn = {self._cid(r['id']): r for r in self._t.execute(
            f"SELECT CAST(customer_id AS BIGINT) id, full_name, customer_segment, "
            f"account_branch_name, created_emp_id, created_emp_name, employer, fk_bankemployeeid "
            f"FROM delta.gold_db.dim_customer WHERE customer_id IN ({inlist})")}
        # Current RM for the whole batch in one lookup (empty when Postgres allocation
        # is unavailable → each row keeps its account-opening officer).
        alloc = self.get_current_rm(ids)
        out = []
        for i in ids:
            dv, dn = dep.get(i, (0.0, 0))
            lv, ln = loan.get(i, (0.0, 0))
            ident = idn.get(i, {})
            cur = alloc.get(str(i)) or {}
            out.append({
                'cust_id': str(i),
                'name': self._clean(ident.get('full_name')) or f'Customer {i}',
                'segment': self._seg_label(ident.get('customer_segment')),
                'branch': self._clean(ident.get('account_branch_name')),
                'sales_code': cur.get('code') or self._officer_id(ident.get('created_emp_id')),
                'rm_name': cur.get('name') or self._officer_name(ident.get('created_emp_name')),
                'value': round(dv + lv), 'deposits': round(dv), 'loans': round(lv),
                'products_held': dn + ln,
                'is_staff': is_staff_from_fields(
                    employer=ident.get('employer'), segment=ident.get('customer_segment'),
                    bank_employee_id=ident.get('fk_bankemployeeid')),
            })
        out.sort(key=lambda c: c['value'], reverse=True)
        return out

    def get_linked_parties(self, cust_id):
        """Other customer records belonging to the same legal person — matched on the
        national ID (``dim_customer.customer_id_no``). A person commonly holds several
        customer numbers (personal, joint, business signatory); this stitches them into
        one relationship. Returns None when the ID is blank/placeholder (can't link
        safely) or nothing else shares it. Members carry value/identity (dedup-safe via
        ``_aggregate_customers``) and an ``is_staff`` stamp so the caller's scope + the
        staff sieve can filter them."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        rows = self._t.execute(
            "SELECT TRIM(customer_id_no) nid FROM delta.gold_db.dim_customer WHERE customer_id=? LIMIT 1", (cid,))
        nid = (rows[0]['nid'] if rows else None) or ''
        if len(nid) < 5 or not any(ch.isdigit() for ch in nid) or nid.strip('0') == '':
            return None
        linked = self._t.execute(
            "SELECT CAST(customer_id AS BIGINT) id FROM delta.gold_db.dim_customer "
            "WHERE TRIM(customer_id_no) = ? AND customer_id <> ? "
            "AND customer_segment <> 'INTERNAL ACCOUNTS' "
            "ORDER BY customer_id LIMIT 12", (nid, cid))
        linked_ids = [int(r['id']) for r in linked if r['id'] is not None]
        if not linked_ids:
            return None
        prim = self._aggregate_customers([cid])
        return {
            'basis': 'National ID',
            'primary_value': prim[0]['value'] if prim else 0,
            'members': self._aggregate_customers(linked_ids),
        }

    def get_related_parties(self, cust_id):
        """Related parties from the curated Postgres ``public.relationship`` register.

        This is a real related-party table — 42k rows of
        ``origin_customer → related_customer`` with a ``relationship_type`` — and it
        answers what ``get_linked_parties`` cannot. That one matches the SAME legal
        person across several customer numbers (national ID); this one links two
        DIFFERENT parties and names the role between them: the directors and
        signatories of a company, the companies a person sits on.

        Notes from the live table, all verified rather than assumed:
        * ``relationship_type`` is space-padded ('DIRECTOR    ') → must be trimmed.
        * ``origin_customer`` / ``related_customer`` are varchar but 100% numeric
          (length 3-7), so they cast cleanly to ``dim_customer.customer_id``.
        * ``expiry_date`` is a varchar and blank on 42,096 of 42,263 rows; the 167
          that carry one are closed relationships and are excluded.
        * The register is DIRECTIONAL, so both columns are searched and the side the
          row was found on becomes the direction shown.

        Returns None when Postgres is not wired, the table is absent (this deployment
        may point at a different database), or the customer has no open relationship —
        the caller then simply shows nothing, exactly as it does today.
        """
        if self._pg is None:
            return None
        cid = self._cid(cust_id)
        if cid is None:
            return None
        key = str(cid)
        try:
            rows = self._pg.execute(
                """
                SELECT related_customer AS other, relationship_type AS rel,
                       'outbound' AS direction, comments, effective_from
                  FROM public.relationship
                 WHERE origin_customer = %s AND COALESCE(expiry_date, '') = ''
                UNION ALL
                SELECT origin_customer AS other, relationship_type AS rel,
                       'inbound' AS direction, comments, effective_from
                  FROM public.relationship
                 WHERE related_customer = %s AND COALESCE(expiry_date, '') = ''
                 LIMIT 60
                """,
                (key, key),
            )
        except Exception:
            # Absent table, wrong database, or Postgres down. A missing optional
            # source must never take the customer page with it.
            logger.warning('related-party lookup failed for %s', cust_id, exc_info=True)
            return None
        if not rows:
            return None

        seen: dict[int, dict] = {}
        for r in rows:
            other = self._cid(r.get('other'))
            if other is None or other == cid:
                continue
            rel = rel_shape.normalise(self._clean(r.get('rel')))
            # One row per counterparty: a pair can be registered under more than one
            # role (a director who also signs), and the panel should say so once.
            entry = seen.setdefault(other, {
                'cust_id': str(other), 'roles': [], 'direction': r.get('direction'),
            })
            if rel and rel not in entry['roles']:
                entry['roles'].append(rel)

        if not seen:
            return None
        # Which of those ids the customer master actually still holds. The register
        # outlives records: it can name a customer number that has since gone. Asked
        # first because `_aggregate_customers` names anything it is handed, falling
        # back to 'Customer <id>' — which would read as a resolved name and quietly
        # assert the record exists. An id we cannot resolve is carried with no name,
        # and the panel says so on its face.
        ids = list(seen)
        inlist = ','.join(str(i) for i in ids)
        present = {self._cid(r['id']) for r in self._t.execute(
            f"SELECT CAST(customer_id AS BIGINT) id FROM delta.gold_db.dim_customer "
            f"WHERE customer_id IN ({inlist})")}
        detail = {self._cid(d['cust_id']): d
                  for d in self._aggregate_customers([i for i in ids if i in present])}
        return rel_shape.shape([
            rel_shape.shape_member(entry, detail.get(other)) for other, entry in seen.items()
        ])

    # --- derived risk / KYC (computed from held data, no dedicated feed) ------
    def get_risk_profile(self, cust_id):
        """Compute KYC (identity completeness) + operational risk (loan performance
        + leverage) from data we already hold — the warehouse has no populated
        risk/KYC column. Two cheap queries: identity attributes and the customer's
        loan classifications; deposits/loans reuse the value snapshot."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        idr = self._t.execute(
            "SELECT customer_id_no, kra_pin_status, primary_mobile_no, e_mail, "
            "CAST(date_of_birth AS varchar) dob, address "
            "FROM delta.gold_db.dim_customer WHERE customer_id=? LIMIT 1", (cid,))
        if not idr:
            return None
        r = idr[0]
        identity = {
            'id_no': self._clean(r.get('customer_id_no')),
            'kra_pin_status': self._clean(r.get('kra_pin_status')),
            'mobile': self._clean(r.get('primary_mobile_no')),
            'email': self._clean(r.get('e_mail')),
            'date_of_birth': self._safe_date(r.get('dob')),
            'address': self._clean(r.get('address')),
        }
        # Loan classifications at the as-of snapshot (drives operational risk).
        d, p = self._loan_lit(), self._loan_part()
        lrows = self._t.execute(
            f"SELECT DISTINCT loan_status_ind_name s, final_sub_class f "
            f"FROM delta.gold_db.eom_loans WHERE eom_date={d} {p} AND cust_id=? "
            f"AND lc_gross_total <> 0", (cid,))
        statuses: list[str] = []
        for lr in lrows:
            statuses.append(self._clean(lr.get('s')) or '')
            statuses.append(self._clean(lr.get('f')) or '')
        val = self.get_relationship_value(cust_id)
        return risk_derive.derive_profile(
            identity, statuses, float(val['deposits']), float(val['loans']))

    def get_credit_bureau(self, cust_id):
        """Latest TransUnion (CRB) scorecard record for the customer, matched by
        national ID. The source table repeats each national ID many times, so we take
        the newest row by ``created_at`` (dedupe). Returns None when the customer has
        no numeric national ID or no bureau record; a ``no_hit`` record when they are on
        the bureau but have no scoreable history. Never raises — a probe failure lets the
        caller fall back to 'not sourced' rather than break the page.

        This is a real external feed but a POINT-IN-TIME pull (the load stopped ~Mar
        2026), so the shaped record carries ``as_of`` = the row's load date, which the
        UI shows as provenance. Shaping/sentinel logic lives in c360/credit_bureau.py."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        nrow = self._t.execute(
            "SELECT TRIM(customer_id_no) nid FROM delta.gold_db.dim_customer "
            "WHERE customer_id=? LIMIT 1", (cid,))
        nid = (nrow[0]['nid'] if nrow else None) or ''
        # The bureau key is a numeric national_id (bigint); a passport/alien id won't
        # match, so bail rather than mis-join. Guard blank/short ids too.
        if len(nid) < 5 or not nid.isdigit():
            return None
        rows = self._t.execute(
            "SELECT score, score_grade, probability, non_performing, arrears_90_days, "
            "max_arrears_last_6_months, number_of_enquiries, enquiries_90_days, "
            "CAST(created_at AS varchar) created "
            "FROM delta.gold_db.score_card_review_tu_accounts_summary "
            "WHERE national_id = ? ORDER BY created_at DESC LIMIT 1", (int(nid),))
        if not rows:
            return None
        r = rows[0]
        as_of = (self._clean(r.get('created')) or '')[:10] or None
        return bureau_shape.shape_bureau(r, as_of=as_of)

    def portfolio_trends(self, customers, period):
        """Real book / segment / top-mover history for the sample from the EOM
        balance snapshots — no simulation. Two partition-pruned scans (deposits +
        loans) over the sample id list serve all three: the book & segment series
        follow the selected period, and top movers are the per-customer value change
        from the first to the last snapshot in that period (so movers respond to the
        period slider too) — computed from the same fetched data, no extra scans."""
        ids = [self._cid(c['cust_id']) for c in customers]
        pairs = [(i, c) for i, c in zip(ids, customers) if i is not None]
        if not pairs:
            return None
        ids = [i for i, _ in pairs]
        seg_of = {i: (c.get('segment') or 'Unsegmented') for i, c in pairs}
        name_of = {i: c.get('name') for i, c in pairs}
        inlist = ','.join(str(i) for i in ids)
        lo, hi = self._date_lit(period.start), self._date_lit(period.end)
        rp = self._range_part(period.start, period.end)

        def eom(table, col):
            return self._t.execute(
                f"SELECT CAST(eom_date AS varchar) d, cust_id c, SUM({col}) v "
                f"FROM delta.gold_db.{table} "
                f"WHERE eom_date BETWEEN {lo} AND {hi} {rp} AND cust_id IN ({inlist}) "
                f"GROUP BY eom_date, cust_id", ())

        dep_rows = eom('eom_deposits', 'euro_book_bal')
        loan_rows = eom('eom_loans', 'lc_gross_total')

        # Aggregate to per-date book totals, per-(date, segment) value, and
        # per-(date, customer) value (the last drives movers, no extra query).
        book_dep: dict[str, float] = {}
        book_loan: dict[str, float] = {}
        seg_by_date: dict[str, dict[str, float]] = {}
        cust_by_date: dict[str, dict[int, float]] = {}
        for rows, bucket in ((dep_rows, book_dep), (loan_rows, book_loan)):
            for r in rows:
                d = self._safe_date(r['d'])
                if not d:
                    continue
                v = float(r['v'] or 0)
                cid = self._cid(r['c'])
                bucket[d] = bucket.get(d, 0.0) + v
                seg = seg_of.get(cid, 'Unsegmented')
                day = seg_by_date.setdefault(d, {})
                day[seg] = day.get(seg, 0.0) + v
                cday = cust_by_date.setdefault(d, {})
                cday[cid] = cday.get(cid, 0.0) + v

        dates = sorted(set(book_dep) | set(book_loan) | set(seg_by_date))
        if not dates:
            return None
        seg_names = sorted({s for day in seg_by_date.values() for s in day},
                           key=lambda s: -sum(day.get(s, 0) for day in seg_by_date.values()))
        book = {
            'deposits': [{'period': d, 'balance': round(book_dep.get(d, 0.0))} for d in dates],
            'loans': [{'period': d, 'balance': round(book_loan.get(d, 0.0))} for d in dates],
        }
        segments_data = [{'period': d, **{s: round(seg_by_date.get(d, {}).get(s, 0.0)) for s in seg_names}}
                         for d in dates]
        movers = self._movers_from(cust_by_date, dates, seg_of, name_of)
        return {'book': book, 'segments': seg_names, 'segments_data': segments_data, 'movers': movers}

    @staticmethod
    def _movers_from(cust_by_date, dates, seg_of, name_of, limit=6):
        """Top movers = per-customer value change from the first to the last snapshot
        in the fetched window (real, period-responsive, reuses the trend data)."""
        if len(dates) < 2:
            return []
        first, last = cust_by_date.get(dates[0], {}), cust_by_date.get(dates[-1], {})
        movers = []
        for cid in set(first) | set(last):
            prev, now = first.get(cid, 0.0), last.get(cid, 0.0)
            delta = now - prev
            if prev <= 0 and now <= 0:
                continue
            pct = (delta / prev) if prev > 0 else (1.0 if delta > 0 else 0.0)
            movers.append({
                'cust_id': str(cid), 'name': name_of.get(cid) or f'Customer {cid}',
                'segment': seg_of.get(cid, 'Unsegmented'),
                'value': round(now), 'delta_pct': round(pct, 3), 'delta_value': round(delta),
                'direction': 'up' if delta >= 0 else 'down',
            })
        movers.sort(key=lambda m: abs(m['delta_value']), reverse=True)
        return movers[:limit]

    # --- batch lookups (fast worklist: a few queries for the whole set) -------
    def batch_product_flags(self, cust_ids: list[str]) -> dict[str, dict]:
        """Canonical product flags for many customers in 3 queries (not 3 per
        customer) — feeds the cross-sell worklist without per-customer round-trips."""
        ids = [self._cid(c) for c in cust_ids]
        ids = [i for i in ids if i is not None]
        if not ids:
            return {}
        inlist = ','.join(str(i) for i in ids)
        d, p = self._as_of_lit(), self._asof_part()
        flags = {i: {k: False for k in CANON_LABELS} for i in ids}
        for r in self._t.execute(
            f"SELECT cust_id c, product_desc pd FROM delta.gold_db.eom_deposits "
            f"WHERE eom_date={d} {p} AND cust_id IN ({inlist}) GROUP BY cust_id, product_desc", ()):
            cid = self._cid(r['c'])
            if cid in flags:
                self._apply_flags(flags[cid], r.get('pd'), _DEPOSIT_KEYWORDS, base='deposit')
        for r in self._t.execute(
            f"SELECT cust_id c, product_desc pd FROM delta.gold_db.eom_loans "
            f"WHERE eom_date={d} {p} AND cust_id IN ({inlist}) GROUP BY cust_id, product_desc", ()):
            cid = self._cid(r['c'])
            if cid in flags:
                self._apply_flags(flags[cid], r.get('pd'), _LOAN_KEYWORDS, base=None)
        _, _, rp = self._recent_window()
        for r in self._t.execute(
            f"SELECT DISTINCT customer_id c FROM delta.gold_db.fact_dep_trx_recording "
            f"WHERE customer_id IN ({inlist}) {rp} "
            f"AND {_DIGITAL_USE_SQL}", ()):
            cid = self._cid(r['c'])
            if cid in flags:
                flags[cid]['mobile'] = True
        return {str(i): {'flags': flags[i], 'product_map': dict(CANON_LABELS)} for i in ids}

    def batch_risk_profiles(self, cust_ids: list[str], value_map: dict[str, tuple]) -> dict[str, dict]:
        """Derived risk/KYC for many customers in 2 queries. ``value_map`` supplies
        (deposits, loans) already fetched by the roster, so no per-customer value query."""
        ids = [self._cid(c) for c in cust_ids]
        ids = [i for i in ids if i is not None]
        if not ids:
            return {}
        inlist = ','.join(str(i) for i in ids)
        d, p = self._as_of_lit(), self._asof_part()
        idn = {self._cid(r['id']): r for r in self._t.execute(
            f"SELECT CAST(customer_id AS BIGINT) id, customer_id_no, kra_pin_status, "
            f"primary_mobile_no, e_mail, CAST(date_of_birth AS varchar) dob, address "
            f"FROM delta.gold_db.dim_customer WHERE customer_id IN ({inlist})", ())}
        lstat: dict[int, list] = {}
        for r in self._t.execute(
            f"SELECT cust_id c, loan_status_ind_name s, final_sub_class f "
            f"FROM delta.gold_db.eom_loans WHERE eom_date={d} {p} AND cust_id IN ({inlist}) "
            f"AND lc_gross_total <> 0", ()):
            cid = self._cid(r['c'])
            lstat.setdefault(cid, []).extend([self._clean(r.get('s')) or '', self._clean(r.get('f')) or ''])
        out = {}
        for i in ids:
            r = idn.get(i, {})
            identity = {
                'id_no': self._clean(r.get('customer_id_no')),
                'kra_pin_status': self._clean(r.get('kra_pin_status')),
                'mobile': self._clean(r.get('primary_mobile_no')),
                'email': self._clean(r.get('e_mail')),
                'date_of_birth': self._safe_date(r.get('dob')),
                'address': self._clean(r.get('address')),
            }
            dep, loan = value_map.get(str(i), (0.0, 0.0))
            out[str(i)] = risk_derive.derive_profile(identity, lstat.get(i, []), float(dep), float(loan))
        return out

    # --- whole-book portfolio (real aggregates, no sampling) ------------------
    def _whole_book_asof(self) -> dict[str, Any]:
        """Period-independent whole-book aggregates at the as-of date — segment mix,
        risk distribution, month-over-month movers and the per-segment product
        benchmark. Memoised because these scan the whole book and don't change within
        the day. All partition-pruned to the current month."""
        if self._wb_asof is not None and (time.time() - self._wb_asof_at) < self._WB_TTL_SECONDS:
            return self._wb_asof
        d, p = self._as_of_lit(), self._asof_part()

        # Book totals use the bank's own ETL definition (book_rules, copied from the
        # daily balance queries): deposits exclude DFS products and custodial accounts
        # and add the ETL's cash margins; loans count LC_GROSS_TOTAL > 0 and exclude
        # auction-shortfall customers. Loans read their own snapshot date. LEFT JOIN so
        # an account whose customer is missing from dim_customer still counts.
        dep_seg = self._t.execute(
            f"SELECT dc.customer_segment seg, COUNT(DISTINCT e.cust_id) n, "
            # Overdrawn accounts count as 0, not as negative deposits: the official deposit
            # report (daily_balance_movement.py replace_negative_with_zero) does the same.
            # Netting them understated the book by ~1.7B (66.8B against 68.99B, 19 Nov).
            f"SUM(GREATEST(e.euro_book_bal + COALESCE(cm.amt, 0), 0)) v "
            f"FROM delta.gold_db.eom_deposits e "
            f"LEFT JOIN delta.gold_db.dim_customer dc ON dc.customer_id = e.cust_id "
            f"{self._cash_margin_join(self.as_of_date())} "
            f"WHERE e.eom_date={d} {p.replace('partition_', 'e.partition_')} "
            f"{self._not_internal_cid('e.cust_id')} {self._dep_book_filter('e.')} "
            f"GROUP BY dc.customer_segment", ())
        loan_seg = self._t.execute(
            f"SELECT dc.customer_segment seg, COUNT(DISTINCT e.cust_id) n, SUM(e.lc_gross_total) v "
            f"FROM delta.gold_db.eom_loans e "
            f"LEFT JOIN delta.gold_db.dim_customer dc ON dc.customer_id = e.cust_id "
            f"WHERE e.eom_date={self._loan_lit()} {self._loan_part('e.')} "
            f"{self._not_internal_cid('e.cust_id')} {self._loan_book_filter('e.')} "
            f"GROUP BY dc.customer_segment", ())

        seg: dict[str, dict] = {}
        for r in dep_seg:
            s = self._seg_label(r.get('seg'))
            seg.setdefault(s, {'segment': s, 'customers': 0, 'value': 0, 'deposits': 0, 'loans': 0})
            seg[s]['deposits'] += round(float(r.get('v') or 0))
            seg[s]['customers'] += int(r.get('n') or 0)   # segments are disjoint → sum, no dup
        for r in loan_seg:
            s = self._seg_label(r.get('seg'))
            seg.setdefault(s, {'segment': s, 'customers': 0, 'value': 0, 'deposits': 0, 'loans': 0})
            seg[s]['loans'] += round(float(r.get('v') or 0))
        for s in seg.values():
            s['value'] = s['deposits'] + s['loans']
        segment_mix = sorted(seg.values(), key=lambda x: x['value'], reverse=True)

        # Product benchmark + overall avg products, per segment (drives rule C).
        prod = self._t.execute(
            f"SELECT dc.customer_segment seg, AVG(pc) avg_products, COUNT(*) custs FROM ("
            f"  SELECT cust_id, COUNT(DISTINCT product_desc) pc FROM delta.gold_db.eom_deposits "
            f"  WHERE eom_date={d} {p} GROUP BY cust_id) e "
            f"JOIN delta.gold_db.dim_customer dc ON dc.customer_id=e.cust_id "
            f"WHERE dc.customer_segment <> '{self._INTERNAL_SEGMENT}' "
            f"GROUP BY dc.customer_segment", ())
        benchmarks = {self._seg_label(r['seg']): round(float(r['avg_products'] or 0), 2)
                      for r in prod}
        tot_c = sum(int(r['custs'] or 0) for r in prod) or 1
        avg_products = round(sum(float(r['avg_products'] or 0) * int(r['custs'] or 0) for r in prod) / tot_c, 1)

        risk_rows = self._whole_book_risk(d, p)
        movers = self._whole_book_movers()

        ni = self._not_internal_cid()
        # Active customers = distinct customers holding at least one ACTIVE account
        # (entry_status = 1), vs the total on-file count — the "how much of the book is
        # live" KPI. Most of the book is closed/dormant (largely VIRTUAL wallets), so
        # this is a genuine portfolio-health signal, not a vanity total.
        act = self._t.execute(
            f"SELECT COUNT(DISTINCT cust_id) n FROM delta.gold_db.eom_deposits "
            f"WHERE eom_date={d} {p} {ni} AND TRY_CAST(entry_status AS integer) = 1", ())
        active_customers = int(act[0]['n'] or 0) if act else 0

        # Top deposit products by balance — "what actually holds the book" (cross-sell
        # headroom lives in the products a segment under-holds).
        tp = self._t.execute(
            f"SELECT product_desc pd, SUM(euro_book_bal) v, COUNT(DISTINCT cust_id) n "
            f"FROM delta.gold_db.eom_deposits WHERE eom_date={d} {p} {ni} AND euro_book_bal > 0 "
            f"GROUP BY product_desc ORDER BY 2 DESC LIMIT 8", ())
        top_products = [{'product': (self._clean(r.get('pd')) or 'Other').title(),
                         'value': round(float(r.get('v') or 0)),
                         'customers': int(r.get('n') or 0)} for r in tp]

        # Headline count = distinct customers with any holding (the risk population),
        # excluding internal accounts — so it matches the risk donut exactly and never
        # double-counts a deposit + loan customer.
        customers = sum(r['customers'] for r in risk_rows)
        deposits = sum(s['deposits'] for s in segment_mix)
        loans = sum(s['loans'] for s in segment_mix)

        # Refuse a partial read. eom_deposits is 2.37B rows; a transient timeout can
        # return the loan half of the book while the deposit scans come back empty, so
        # deposits/active/products collapse to 0 while loans stay populated — never a
        # real state for this book. Caching it would freeze silent live KES 0s
        # (provenance: never a silent dash). Raise instead: the caller falls back to
        # the labelled roster sample and the next request retries a clean read.
        if self._wb_degraded(customers, active_customers, deposits, loans):
            raise LiveDataNotReady(
                f'whole-book read looks partial — deposits={deposits:.0f}, loans={loans:.0f}, '
                f'active={active_customers}, customers={customers}; not caching')

        self._benchmarks = benchmarks
        self._wb_asof = {
            'customers': customers, 'active_customers': active_customers,
            'deposits': deposits, 'loans': loans,
            'avg_products': avg_products, 'segment_mix': segment_mix,
            'risk_rows': risk_rows, 'movers': movers, 'benchmarks': benchmarks,
            'top_products': top_products,
        }
        self._wb_asof_at = time.time()
        return self._wb_asof

    @staticmethod
    def _wb_degraded(customers: int, active_customers: int, deposits: float, loans: float) -> bool:
        """A whole-book snapshot is trustworthy only if both halves of the book came
        through together. If exactly one of deposits/loans is present the other scan
        failed; if holdings exist but the live population is empty the count scans
        failed. Both-zero is left to pass (ambiguous — genuinely-empty book or a bad
        as-of date, not our asymmetric partial-read signature)."""
        has_dep, has_loan = deposits > 0, loans > 0
        if has_dep != has_loan:
            return True
        if (has_dep or has_loan) and (customers <= 0 or active_customers <= 0):
            return True
        return False

    def _whole_book_risk(self, d, p) -> list[dict]:
        ni = self._not_internal_cid()
        rows = self._t.execute(
            f"SELECT bucket, COUNT(*) n FROM ("
            f" SELECT CASE "
            f"   WHEN COALESCE(l.loan,0) <= 0 AND COALESCE(dp.dep,0) <= 0 THEN 'Unclassified' "
            f"   WHEN COALESCE(l.loan,0) <= 0 THEN 'Low' "
            f"   WHEN l.loan / (GREATEST(COALESCE(dp.dep,0), 0) + 1) >= 8 AND l.loan >= 1000000 THEN 'High' "
            f"   WHEN l.loan / (GREATEST(COALESCE(dp.dep,0), 0) + 1) >= 3 THEN 'Medium' ELSE 'Low' END bucket "
            f" FROM (SELECT cust_id, SUM(euro_book_bal) dep FROM delta.gold_db.eom_deposits "
            f"       WHERE eom_date={d} {p} {ni} GROUP BY cust_id) dp "
            f" FULL OUTER JOIN (SELECT cust_id, SUM(lc_gross_total) loan FROM delta.gold_db.eom_loans "
            f"       WHERE eom_date={d} {p} {ni} GROUP BY cust_id) l ON dp.cust_id = l.cust_id"
            f") GROUP BY bucket", ())
        counts = {self._clean(r['bucket']): int(r['n'] or 0) for r in rows}
        return [{'class': c, 'customers': counts.get(c, 0)}
                for c in ('Low', 'Medium', 'High', 'Unclassified')]

    def _whole_book_movers(self, limit=6) -> list[dict]:
        """Whole-book top movers — largest value change between the previous month-end
        and the as-of snapshot (period-independent, so it's part of the cached bundle)."""
        asof = self.as_of_date()
        prev_me = date(asof.year, asof.month, 1)
        rp = self._range_part(prev_me, asof)
        ni = self._not_internal_cid()
        now, prev = self._date_lit(asof), self._date_lit(prev_me)
        rows = self._t.execute(
            f"SELECT cust_id, "
            f"  SUM(CASE WHEN eom_date={now} THEN v ELSE 0 END) - SUM(CASE WHEN eom_date={prev} THEN v ELSE 0 END) delta, "
            f"  SUM(CASE WHEN eom_date={now} THEN v ELSE 0 END) now_v FROM ("
            f"  SELECT cust_id, eom_date, euro_book_bal v FROM delta.gold_db.eom_deposits WHERE eom_date IN ({now},{prev}) {rp} {ni} "
            f"  UNION ALL SELECT cust_id, eom_date, lc_gross_total v FROM delta.gold_db.eom_loans WHERE eom_date IN ({now},{prev}) {rp} {ni} "
            f") GROUP BY cust_id "
            f"ORDER BY abs(SUM(CASE WHEN eom_date={now} THEN v ELSE 0 END) - SUM(CASE WHEN eom_date={prev} THEN v ELSE 0 END)) DESC "
            f"LIMIT {int(limit)}", ())
        ids = [self._cid(r['cust_id']) for r in rows if r.get('cust_id') is not None]
        ids = [i for i in ids if i is not None]
        idn = {}
        if ids:
            inlist = ','.join(str(i) for i in ids)
            idn = {self._cid(r['id']): r for r in self._t.execute(
                f"SELECT CAST(customer_id AS BIGINT) id, full_name, customer_segment "
                f"FROM delta.gold_db.dim_customer WHERE customer_id IN ({inlist})", ())}
        out = []
        for r in rows:
            cid = self._cid(r['cust_id'])
            now_v = float(r.get('now_v') or 0)
            delta = float(r.get('delta') or 0)
            prev_v = now_v - delta
            pct = (delta / prev_v) if prev_v > 0 else (1.0 if delta > 0 else 0.0)
            ident = idn.get(cid, {})
            out.append({
                'cust_id': str(cid), 'name': self._clean(ident.get('full_name')) or f'Customer {cid}',
                'segment': self._seg_label(ident.get('customer_segment')),
                'value': round(now_v), 'delta_pct': round(pct, 3), 'delta_value': round(delta),
                'direction': 'up' if delta >= 0 else 'down',
            })
        return out

    def portfolio_whole_book(self, period):
        """Real whole-book portfolio — no sampling. Headline / segment mix / risk /
        movers / benchmark come from the memoised as-of bundle; the book trend is a
        real per-day whole-book sum over the period; the per-segment value trend is
        interpolated between two real snapshots (period start & as-of) because the
        full per-day segment join exceeds the cluster memory limit."""
        base = self._whole_book_asof()
        lo, hi = self._date_lit(period.start), self._date_lit(period.end)
        rp = self._range_part(period.start, period.end)
        ni = self._not_internal_cid()

        bt_dep = self._t.execute(
            f"SELECT CAST(eom_date AS varchar) d, SUM(euro_book_bal) v FROM delta.gold_db.eom_deposits "
            f"WHERE eom_date BETWEEN {lo} AND {hi} {rp} {ni} GROUP BY eom_date ORDER BY eom_date", ())
        bt_loan = self._t.execute(
            f"SELECT CAST(eom_date AS varchar) d, SUM(lc_gross_total) v FROM delta.gold_db.eom_loans "
            f"WHERE eom_date BETWEEN {lo} AND {hi} {rp} {ni} GROUP BY eom_date ORDER BY eom_date", ())
        dep_by = {self._safe_date(r['d']): float(r['v'] or 0) for r in bt_dep if self._safe_date(r['d'])}
        loan_by = {self._safe_date(r['d']): float(r['v'] or 0) for r in bt_loan if self._safe_date(r['d'])}
        dates = sorted(set(dep_by) | set(loan_by))
        book = {
            'deposits': [{'period': dt, 'balance': round(dep_by.get(dt, 0.0))} for dt in dates],
            'loans': [{'period': dt, 'balance': round(loan_by.get(dt, 0.0))} for dt in dates],
        }

        # Segment value trend: interpolate each segment's share between the real
        # start-of-period and as-of shares, applied to the real per-day book total.
        seg_start = self._segment_values(period.start)
        seg_end = {s['segment']: s['value'] for s in base['segment_mix']}
        seg_names = [s['segment'] for s in base['segment_mix']]
        tot_start = sum(seg_start.values()) or 1.0
        tot_end = sum(seg_end.values()) or 1.0
        share_start = {s: seg_start.get(s, 0.0) / tot_start for s in seg_names}
        share_end = {s: seg_end.get(s, 0.0) / tot_end for s in seg_names}
        span = max((period.end - period.start).days, 1)
        segments_data = []
        for dt in dates:
            frac = min(max((date.fromisoformat(dt) - period.start).days / span, 0.0), 1.0)
            total = dep_by.get(dt, 0.0) + loan_by.get(dt, 0.0)
            row = {'period': dt}
            for s in seg_names:
                share = share_start[s] + frac * (share_end[s] - share_start[s])
                row[s] = round(total * share)
            segments_data.append(row)

        return {
            **{k: base[k] for k in ('customers', 'active_customers', 'deposits', 'loans',
                                    'avg_products', 'segment_mix', 'risk_rows', 'movers',
                                    'top_products')},
            'book_trend': book, 'segments': seg_names, 'segments_data': segments_data,
        }

    def _segment_values(self, on: date) -> dict[str, float]:
        """Per-segment total value (deposits + loans) at a single date — one join per
        table (cheap at a single date, unlike the full-period join)."""
        dd = self._date_lit(on)
        pp = self._asof_part() if on == self.as_of_date() else self._range_part(on, on)
        out: dict[str, float] = {}
        for table, col in (('eom_deposits', 'euro_book_bal'), ('eom_loans', 'lc_gross_total')):
            for r in self._t.execute(
                f"SELECT dc.customer_segment seg, SUM(e.{col}) v FROM delta.gold_db.{table} e "
                f"JOIN delta.gold_db.dim_customer dc ON dc.customer_id=e.cust_id "
                f"WHERE e.eom_date={dd} {pp} AND dc.customer_segment <> '{self._INTERNAL_SEGMENT}' "
                f"GROUP BY dc.customer_segment", ()):
                s = self._seg_label(r.get('seg'))
                out[s] = out.get(s, 0.0) + float(r.get('v') or 0)
        return out

    def segment_product_benchmark(self, segment):
        """Real per-segment average product count (whole-segment aggregate), so rule C
        fires against a true peer benchmark instead of abstaining. Memoised via the
        whole-book bundle. Raises LiveDataNotReady only if the aggregate can't run."""
        if self._benchmarks is None:
            self._whole_book_asof()
        seg = self._seg_label(segment)
        val = (self._benchmarks or {}).get(seg)
        if val is None:
            raise LiveDataNotReady('no benchmark for this segment')
        return val

    @staticmethod
    def _whizz_cat(j: Any) -> str:
        if not j:
            return 'Whizz transaction'
        u = str(j).strip().upper()
        for needle, label in _WHIZZ_CATEGORY.items():
            if needle in u:
                return label
        return str(j).strip().title()

    def get_whizz(self, cust_id, period):
        """Whizz domain from the customer's KOCELA transactions (cust_id-keyed) plus
        the customers_whizz profile (joined by phone). Returns None when there's no
        Whizz footprint at all → the service shows an honest empty state. Journal
        movements are excluded so the mix reflects real consumer Whizz usage."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        end = self._txn_end(period.end)
        lo, hi = self._date_lit(period.start), self._date_lit(end)
        rp = self._range_part(period.start, end)
        # Real money movements only. o_final_acc_amount is 0 exactly on non-movements;
        # without this, 'OVERDUE LOAN ACCOUNT(S) SNIFFING' checks (i_amount set, nothing
        # moved) were counted as Whizz transactions and listed as a service.
        # Each Whizz transaction is posted twice; the mirror leg sits on internal bank
        # accounts (verified 2026-10-01: no customer holds both legs of a pair), so a
        # customer's rows are their own side only and nothing is double counted.
        where = (f"FROM delta.gold_db.fact_dep_trx_recording WHERE customer_id=? {rp} "
                 f"AND transaction_date BETWEEN {lo} AND {hi} AND {_KOCELA_SQL} "
                 f"AND i_amount <> 0 AND {_MOVEMENT_SQL} "
                 f"AND UPPER(justific_descrption) NOT LIKE '%JOURNAL%'")
        # Signed amount: credit +, debit -, and a debit includes the charge, so on the
        # money-out side (debited amount - payment value) is what the customer paid in
        # charges. Linda (1218821): 9 sends of KES 470,000 debited KES 470,684.
        cats = self._t.execute(
            f"SELECT TRIM(justific_descrption) j, COUNT(*) n, SUM(i_amount * {self._trx_fx}) v, "
            f"SUM(CASE WHEN o_final_acc_amount > 0 THEN o_final_acc_amount * {self._trx_fx} ELSE 0 END) vin, "
            f"SUM(CASE WHEN o_final_acc_amount < 0 THEN -o_final_acc_amount * {self._trx_fx} ELSE 0 END) vout, "
            f"SUM(CASE WHEN o_final_acc_amount < 0 THEN i_amount * {self._trx_fx} ELSE 0 END) vout_principal {where} "
            f"GROUP BY TRIM(justific_descrption) ORDER BY v DESC", (cid,))
        txn_count = sum(int(r['n'] or 0) for r in cats)

        # No Whizz activity in the window → honest empty state (a registered-but-
        # dormant Whizz profile alone isn't worth a page of empty charts).
        if txn_count == 0:
            return None

        # Profile (best-effort; join by phone number — the reliable bridge key).
        prof = self._t.execute(
            "SELECT cust_status st, CAST(date_of_reg AS varchar) reg FROM delta.gold_db.customers_whizz "
            "WHERE CAST(phone_number AS varchar) = "
            "(SELECT TRIM(primary_mobile_no) FROM delta.gold_db.dim_customer WHERE customer_id=? LIMIT 1) "
            "LIMIT 1", (cid,))
        has_profile = bool(prof)

        # Two descriptions can map to one label (e.g. both M-Pesa deposit spellings), so
        # merge by label rather than listing the same service twice.
        merged: dict[str, dict[str, Any]] = {}
        for r in cats:
            label = self._whizz_cat(r['j'])
            m = merged.setdefault(label, {'label': label, 'count': 0, 'value': 0.0})
            m['count'] += int(r['n'] or 0)
            m['value'] += float(r['v'] or 0)
        categories = sorted(({**m, 'value': round(m['value'])} for m in merged.values()),
                            key=lambda c: c['value'], reverse=True)
        txn_value = sum(c['value'] for c in categories)
        money_in = round(sum(float(r['vin'] or 0) for r in cats))
        money_out = round(sum(float(r['vout'] or 0) for r in cats))
        # A row that IS a fee ('Processing Fee', posted beside an RTGS) is a charge in
        # full; on every other debit the charge is what was taken above the payment.
        charges = round(sum(
            float(r['vout'] or 0) if _re.search(r'FEE|CHARGE', str(r['j'] or '').upper())
            else float(r['vout'] or 0) - float(r['vout_principal'] or 0) for r in cats))
        activity = self._t.execute(
            f"SELECT CAST(transaction_date AS varchar) d, COUNT(*) n, SUM(i_amount * {self._trx_fx}) v, "
            f"SUM(CASE WHEN o_final_acc_amount > 0 THEN o_final_acc_amount * {self._trx_fx} ELSE 0 END) vin, "
            f"SUM(CASE WHEN o_final_acc_amount < 0 THEN -o_final_acc_amount * {self._trx_fx} ELSE 0 END) vout {where} "
            f"GROUP BY CAST(transaction_date AS varchar) ORDER BY 1", (cid,))
        activity_pts = [{'period': self._safe_date(r['d']), 'count': int(r['n'] or 0),
                         'value': round(float(r['v'] or 0)),
                         'in': round(float(r['vin'] or 0)), 'out': round(float(r['vout'] or 0))}
                        for r in activity if self._safe_date(r['d'])]
        # Signed, so the table reads money in and out like the statement does.
        recent = self._t.execute(
            f"SELECT CAST(transaction_date AS varchar) d, TRIM(justific_descrption) j, "
            f"o_final_acc_amount * {self._trx_fx} amt {where} "
            f"ORDER BY transaction_date DESC, tun_internal_sn DESC LIMIT 50", (cid,))
        recent_rows = [{'date': self._safe_date(r['d']), 'description': self._whizz_cat(r['j']),
                        'amount': round(float(r['amt'] or 0)), 'currency': 'KES'} for r in recent]

        if has_profile:
            status = 'Active' if str(prof[0].get('st')).split('.')[0] == '1' else 'Registered'
            since = self._safe_date(prof[0].get('reg'))
        else:
            status, since = 'Transacting', None
        return {
            'status': status,
            'registered_since': since,
            'txn_count': txn_count,
            'txn_value': txn_value,
            'money_in': money_in,
            'money_out': money_out,
            'charges': max(charges, 0),
            'from': period.start.isoformat(), 'to': end.isoformat(),
            'services_used': len(categories),
            'activity': activity_pts,
            'categories': categories,
            'recent': recent_rows,
        }

    def get_properties(self, cust_id):
        """Property units held by a bank customer. Bridged by national ID
        (dim_customer.customer_id_no = hfdi client_idno), sourced from the pre-built
        rpt_c360_customer_property table. That table is event-sourced and repeats
        each unit many times, so we DEDUPE by unit_id (GROUP BY) before summing —
        rpt_c360_property_value's own totals are inflated by that duplication and are
        NOT trusted. Returns None when the customer owns no the property register unit."""
        # An the property register client owns their units directly - no national-ID bridge needed,
        # and none available for the 78% who are not bank customers. The property
        # table keys on client_id, so this is the exact path rather than the
        # best-effort one the bank side has to use.
        client_id_int = prop_reg.parse_id(cust_id)
        if client_id_int is not None:
            return self._properties_for_units(self._property_units_by_client(client_id_int))
        cid = self._cid(cust_id)
        if cid is None:
            return None
        nid_rows = self._t.execute(
            "SELECT TRIM(customer_id_no) nid, primary_mobile_no mobile, mobile_tel2 alt "
            "FROM delta.gold_db.dim_customer WHERE customer_id=? LIMIT 1", (cid,))
        if not nid_rows:
            return None
        nid = nid_rows[0].get('nid') or ''
        # Guard against blank/placeholder national IDs matching many property clients.
        if len(nid) < 5 or not any(ch.isdigit() for ch in nid):
            nid = ''
        units = self._t.execute(
            "SELECT cp.unit_id, MAX(TRIM(cp.project_name)) project, MAX(TRIM(cp.unit_name)) unit, "
            "MAX(TRY_CAST(cp.unit_value AS double)) value, MAX(cp.perc_paid) paid "
            "FROM delta.gold_db.rpt_c360_customer_property cp "
            "WHERE TRIM(cp.client_idno) = ? AND cp.unit_id IS NOT NULL "
            "GROUP BY cp.unit_id", (nid,)) if nid else []
        matched_by = 'national ID'
        if not units:
            # Second bridge, the same one the insurance panel uses: the phone on the
            # property client record. On 2026-10-08 it reached 80 owners with a bank
            # account that the ID alone did not (the ID is missing or typed
            # differently on one side). Said on the panel as a phone match.
            phone_key = (self._phone_key(nid_rows[0].get('mobile'))
                         or self._phone_key(nid_rows[0].get('alt')))
            if phone_key:
                units = self._t.execute(
                    "SELECT cp.unit_id, MAX(TRIM(cp.project_name)) project, MAX(TRIM(cp.unit_name)) unit, "
                    "MAX(TRY_CAST(cp.unit_value AS double)) value, MAX(cp.perc_paid) paid "
                    "FROM delta.gold_db.rpt_c360_customer_property cp "
                    "WHERE cp.unit_id IS NOT NULL AND cp.client_id IN ("
                    "  SELECT c.client_id FROM delta.gold_db.hfdi_client_data c "
                    f"  WHERE {self._sql_phone_key('c.client_phone')} = ?) "
                    "GROUP BY cp.unit_id", (phone_key,))
                matched_by = 'phone'
        if not units:
            # No units for this national ID. Before saying "no properties", make sure the
            # source itself is populated — an empty/unreachable property table must surface
            # as "couldn't load", not as a false "this customer owns nothing".
            if not self._source_has_rows('delta.gold_db.rpt_c360_customer_property'):
                raise LiveDataNotReady('property source (rpt_c360_customer_property) is empty or unreachable')
            return None
        return self._properties_for_units(units, matched_by=matched_by)

    def _property_units_by_client(self, client_id: int) -> list[dict[str, Any]]:
        """Units owned by one property-register client, deduped by unit_id.

        rpt_c360_customer_property repeats each unit many times (it is event-sourced),
        so this GROUPs before anything sums - the same reason the bank-side query
        does, and the reason rpt_c360_property_value's own totals are not trusted.
        """
        return self._t.execute(
            "SELECT cp.unit_id, MAX(TRIM(cp.project_name)) project, MAX(TRIM(cp.unit_name)) unit, "
            "MAX(TRY_CAST(cp.unit_value AS double)) value, MAX(cp.perc_paid) paid "
            "FROM delta.gold_db.rpt_c360_customer_property cp "
            "WHERE cp.client_id = ? AND cp.unit_id IS NOT NULL "
            "GROUP BY cp.unit_id", (float(client_id),))

    def _properties_for_units(self, units: list[dict[str, Any]], *,
                              matched_by: str | None = None) -> dict[str, Any] | None:
        """Shape deduped unit rows into the properties payload, flagging mortgages and
        units the register also lists under another client."""
        if not units:
            return None
        unit_ids = [int(u['unit_id']) for u in units if u['unit_id'] is not None]
        mortgaged: set[int] = set()
        owners: dict[int, int] = {}
        if unit_ids:
            inlist = ','.join(str(i) for i in unit_ids)
            mrows = self._t.execute(
                f"SELECT DISTINCT unit_id FROM delta.gold_db.hfdi_mortgage_data WHERE unit_id IN ({inlist})")
            mortgaged = {int(r['unit_id']) for r in mrows if r['unit_id'] is not None}
            # 385 of 9,774 units are listed under more than one client (2026-10-08),
            # and the register cannot say which is current: none of those links is
            # marked deleted, and the unit table's own holder never matches. So such a
            # unit is shown, and said to be shared, rather than silently counted as
            # wholly this customer's.
            orows = self._t.execute(
                "SELECT CAST(unit_id AS bigint) u, count(DISTINCT client_id) n "
                f"FROM delta.gold_db.rpt_c360_customer_property WHERE unit_id IN ({inlist}) GROUP BY 1")
            owners = {int(r['u']): int(r['n'] or 0) for r in orows if r.get('u') is not None}
        try:
            pay = self._property_payments(unit_ids)
        except Exception:
            logger.warning('property payments lookup failed', exc_info=True)
            pay = None
        properties = []
        for u in units:
            uid = int(u['unit_id'])
            # 22 units carry a value of 0 in the register: that is a value not stated,
            # not a property worth nothing.
            value = round(float(u['value'])) if u['value'] and float(u['value']) > 0 else None
            row = {
                'unit_id': uid,
                'unit': self._clean(u['unit']) or f'Unit {uid}',
                'project': self._clean(u['project']) or 'Property',
                'value': value,
                'mortgage': uid in mortgaged,
            }
            if matched_by:
                row['matched_by'] = matched_by
            others = owners.get(uid, 1) - 1
            if others > 0:
                row['shared'] = f"{others} other client{'s' if others > 1 else ''}"
            got = (pay or {}).get('by_unit', {}).get(uid)
            if got and got['count']:
                row['paid'] = got['paid']
                row['outstanding'] = max(value - got['paid'], 0) if value else None
                row['paid_pct'] = round(min(max(got['paid'] / value, 0.0), 1.0), 3) if value else None
                row['last_payment'] = got['last']
                row['payments'] = got['count']
            else:
                # rpt_c360_customer_property.perc_paid is 0 on 9,686 of 9,708 units
                # (checked 2026-10-01), so it is never used: with no payment on record
                # the honest answer is "not known", not "0% paid".
                row['paid_pct'] = None
            properties.append(row)
        properties.sort(key=lambda p: p['value'] or 0, reverse=True)
        return {'properties': properties,
                'payments': (pay or {}).get('payments', []),
                'payments_available': pay is not None,
                'payments_from': (pay or {}).get('first')}

    def _property_payments(self, unit_ids: list[int]) -> dict[str, Any]:
        """What has actually been paid on these units, from the property payment register.

        Two generations of rows, both validated 2026-10-01:
        * the original register (event_type NULL): dates are text, day first, as
          'dd-mm-yyyy' or 'd/m/yy' (read month-first, 530 would fall in the future;
          day-first, none). A move of money between two holdings of the same unit is a
          debit and a credit on one receipt, so a unit's total is credits MINUS debits:
          counted that way 29 of 2,634 units exceed 105% of their value; counting
          credits alone, 353 did.
        * the new system (event_type 'CREATE', pay_state 'COMPLETED', from 7 Sep 2026):
          no payment_date, so the date is the epoch `timestamp`. No receipt overlaps the
          old register; reversed and archived rows are excluded. A payment completed
          after it was created arrives only as an UPDATE row (checked 2026-11-09: 36
          receipts, KES 3.97M, 14 Oct - 5 Nov, none with a CREATE row), so UPDATE rows
          in COMPLETED count too - once per receipt and unit, never twice.
        """
        from zoneinfo import ZoneInfo
        from datetime import datetime as _dt

        ids = sorted({int(u) for u in unit_ids if u})
        if not ids:
            return {'by_unit': {}, 'payments': [], 'first': None}
        inlist = ','.join(str(i) for i in ids)
        old = self._t.execute(
            "SELECT DISTINCT receipt_no, CAST(unit_id AS bigint) u, holding_id, "
            "credited_amount c, debited_amount d, TRIM(payment_date) pd, TRIM(payment_mode) m "
            "FROM delta.gold_db.hfdi_payment_data "
            f"WHERE event_type IS NULL AND receipt_no IS NOT NULL AND unit_id IN ({inlist})")
        new = self._t.execute(
            "SELECT DISTINCT receipt_no, CAST(unit_id AS bigint) u, credited_amount c, "
            "TRIM(timestamp) ts, TRIM(payment_mode) m "
            "FROM delta.gold_db.hfdi_payment_data "
            f"WHERE event_type IN ('CREATE', 'UPDATE') AND pay_state = 'COMPLETED' "
            f"AND unit_id IN ({inlist})")

        def old_date(s: Any) -> str | None:
            for fmt in ('%d-%m-%Y', '%d/%m/%y'):
                try:
                    return _dt.strptime(str(s).strip(), fmt).date().isoformat()
                except (TypeError, ValueError):
                    continue
            return None

        nairobi = ZoneInfo('Africa/Nairobi')
        # One line per receipt and unit, netted, so a holding transfer (debit + credit
        # on one receipt) nets to nothing instead of reading as a payment.
        lines: dict[tuple[str, int], dict[str, Any]] = {}
        for r in old:
            key = (str(r['receipt_no']), int(r['u']))
            ln = lines.setdefault(key, {'unit_id': key[1], 'amount': 0.0, 'date': None, 'mode': None})
            ln['amount'] += float(r['c'] or 0) - float(r['d'] or 0)
            ln['date'] = ln['date'] or old_date(r['pd'])
            ln['mode'] = ln['mode'] or self._clean(r['m'])
        for r in new:
            key = ('new:' + str(r['receipt_no']), int(r['u']))
            if key in lines:        # CREATE and UPDATE rows of one completed payment
                continue
            try:
                when = _dt.fromtimestamp(int(str(r['ts'])), tz=nairobi).date().isoformat()
            except (TypeError, ValueError, OverflowError, OSError):
                when = None
            ln = lines.setdefault(key, {'unit_id': key[1], 'amount': 0.0, 'date': when, 'mode': self._clean(r['m'])})
            ln['amount'] += float(r['c'] or 0)

        by_unit: dict[int, dict[str, Any]] = {}
        payments = []
        for ln in lines.values():
            amt = round(ln['amount'])
            u = by_unit.setdefault(ln['unit_id'], {'paid': 0, 'count': 0, 'last': None})
            u['paid'] += amt
            if amt == 0:
                continue
            u['count'] += 1
            if ln['date'] and (u['last'] is None or ln['date'] > u['last']):
                u['last'] = ln['date']
            payments.append({'unit_id': ln['unit_id'], 'date': ln['date'], 'amount': amt,
                             'mode': (ln['mode'] or 'Not stated').replace('_', ' ').title()
                             .replace('Mpesa', 'M-Pesa').replace('Eft', 'EFT').replace('Rtgs', 'RTGS')})
        payments.sort(key=lambda p: p['date'] or '', reverse=True)
        dated = [p['date'] for p in payments if p['date']]
        return {'by_unit': by_unit, 'payments': payments, 'first': min(dated) if dated else None}

    # --- the property register property clients (their own universe, see c360/property_register.py) --------

    _REGISTER_SELECT = (
        "SELECT client_id, TRIM(client_name) client_name, TRIM(client_idno) client_idno, "
        "TRIM(client_phone) client_phone, TRIM(client_email) client_email, "
        "TRIM(client_pin) client_pin FROM delta.gold_db.hfdi_client_data "
    )

    def _hfdi_units_summary(self, client_ids: list[int]) -> dict[int, dict[str, Any]]:
        """Unit count, total value and payment progress per client, deduped by unit."""
        if not client_ids:
            return {}
        inlist = ','.join(str(float(i)) for i in client_ids)
        rows = self._t.execute(
            "SELECT client_id, count(*) units, SUM(value) units_value, AVG(paid) paid_pct, "
            "ARRAY_AGG(DISTINCT project) projects FROM ("
            "  SELECT cp.client_id, cp.unit_id, MAX(TRY_CAST(cp.unit_value AS double)) value, "
            "         MAX(cp.perc_paid) paid, MAX(TRIM(cp.project_name)) project "
            "    FROM delta.gold_db.rpt_c360_customer_property cp "
            f"   WHERE cp.client_id IN ({inlist}) AND cp.unit_id IS NOT NULL "
            "   GROUP BY cp.client_id, cp.unit_id) u GROUP BY client_id")
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            paid = r.get('paid_pct')
            out[int(float(r['client_id']))] = {
                'units': int(r.get('units') or 0),
                'units_value': float(r.get('units_value') or 0),
                'paid_pct': round(min(max(float(paid), 0.0), 1.0), 3) if paid is not None else None,
                'projects': sorted(p for p in (r.get('projects') or []) if p),
            }
        return out

    def _hfdi_bank_matches(self, idnos: list[str]) -> dict[str, dict[str, Any]]:
        """Which of these property-register national IDs belong to a bank customer too.

        Matched on the normalised id (punctuation stripped, upper-cased) because the
        two systems punctuate registration numbers differently. That normalisation is
        worth two extra clients out of 3,429 - the gap is real, not cosmetic - but it
        costs nothing and removes a class of false 'not a customer'.
        """
        clean = [i for i in {(i or '').strip() for i in idnos} if len(i) >= 5]
        if not clean:
            return {}
        quoted = ','.join("'" + i.replace("'", "''") + "'" for i in clean)
        rows = self._t.execute(
            "SELECT CAST(customer_id AS BIGINT) id, TRIM(customer_id_no) idno, "
            "customer_segment, employer, fk_bankemployeeid "
            f"FROM delta.gold_db.dim_customer WHERE TRIM(customer_id_no) IN ({quoted})")
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            key = prop_reg.normalise_idno(r.get('idno'))
            if not key or key in out:
                continue
            out[key] = {
                'cust_id': str(r['id']),
                'is_staff': is_staff_from_fields(
                    employer=r.get('employer'), segment=r.get('customer_segment'),
                    bank_employee_id=r.get('fk_bankemployeeid')),
            }
        return out

    def _hfdi_decorate(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Attach unit totals and the bank bridge to raw register rows."""
        if not rows:
            return []
        ids = [int(float(r['client_id'])) for r in rows if r.get('client_id') is not None]
        units = self._hfdi_units_summary(ids)
        banked = self._hfdi_bank_matches([r.get('client_idno') for r in rows])
        out = []
        for r in rows:
            cid = int(float(r['client_id']))
            key = prop_reg.normalise_idno(r.get('client_idno'))
            out.append(prop_reg.shape_client(r, units=units.get(cid), bank=banked.get(key)))
        return out

    def search_property_clients(self, query: str, *, limit: int = 50,
                                unbanked_only: bool = False) -> list[dict[str, Any]]:
        """Search the property register by name, national ID or client number.

        `unbanked_only` narrows to the clients with no bank record - the acquisition
        list, and the reason this universe was opened up at all. It is applied AFTER
        the bank bridge is resolved, so it reflects the same match the row displays.
        """
        raw = (query or '').strip()
        like = f'%{raw.lower()}%'
        id_norm = prop_reg.normalise_idno(raw)
        id_guard = id_norm if len(id_norm) >= 5 else ''
        # Over-fetch when a filter runs after the query, so the page still fills.
        fetch = min(int(limit) * 4, 400) if unbanked_only else int(limit)
        if raw:
            rows = self._t.execute(
                self._REGISTER_SELECT +
                "WHERE client_name IS NOT NULL AND ("
                "  lower(TRIM(client_name)) LIKE ? "
                "  OR CAST(CAST(client_id AS BIGINT) AS varchar) = ? "
                "  OR (? <> '' AND UPPER(REGEXP_REPLACE(TRIM(client_idno), '[^A-Za-z0-9]', '')) LIKE ?)) "
                "LIMIT ?", (like, raw, id_guard, f'%{id_norm}%', fetch))
        else:
            rows = self._t.execute(
                self._REGISTER_SELECT + "WHERE client_name IS NOT NULL LIMIT ?", (fetch,))
        out = self._hfdi_decorate(rows)
        if unbanked_only:
            out = [c for c in out if not c['property_client']['bank_cust_id']]
        # Biggest holdings first: this is a sales list, not a directory.
        out.sort(key=lambda c: (-(c['property_client']['units_value'] or 0), c['name'] or ''))
        return out[:int(limit)]

    def get_property_client(self, client_id: int) -> dict[str, Any] | None:
        rows = self._t.execute(self._REGISTER_SELECT + "WHERE client_id = ? LIMIT 1",
                               (float(client_id),))
        if not rows:
            return None
        return self._hfdi_decorate(rows)[0]

    def property_client_coverage(self) -> dict[str, Any] | None:
        """How much of the property register the bank actually holds a relationship with.

        This is the number that justifies the page existing, so it is measured, not
        asserted - and it is measured over the register itself rather than over the
        property table, because a client with no unit yet is still a client. Cached
        for an hour: it is a full scan of both sides and it moves daily at most.
        """
        from django.core.cache import cache  # local: keeps the gateway import-light

        cached = cache.get('c360:hfdi:coverage')
        if cached is not None:
            return cached
        try:
            # Both sides are reduced to DISTINCT id sets BEFORE the join. A national
            # id can appear on several dim_customer rows, and joining the raw table
            # fans each client out into as many rows as it matched - which is how a
            # 4,843-client register first reported 8,300 clients here. Units are a
            # separate scalar for the same reason.
            rows = self._t.execute(
                "WITH h AS (SELECT DISTINCT client_id, TRIM(client_idno) idno "
                "             FROM delta.gold_db.hfdi_client_data WHERE client_name IS NOT NULL), "
                "     d AS (SELECT DISTINCT TRIM(customer_id_no) idno "
                "             FROM delta.gold_db.dim_customer "
                "            WHERE TRIM(COALESCE(customer_id_no, '')) <> '') "
                "SELECT count(*) total, "
                "       count(CASE WHEN d.idno IS NOT NULL THEN 1 END) banked, "
                "       count(CASE WHEN o.client_id IS NOT NULL THEN 1 END) owners, "
                "       (SELECT count(DISTINCT unit_id) "
                "          FROM delta.gold_db.rpt_c360_customer_property "
                "         WHERE unit_id IS NOT NULL) units "
                "  FROM h LEFT JOIN d ON d.idno = h.idno "
                "  LEFT JOIN (SELECT DISTINCT client_id FROM delta.gold_db.rpt_c360_customer_property "
                "              WHERE unit_id IS NOT NULL) o ON o.client_id = h.client_id")
        except Exception:
            logger.warning('%s coverage query failed', brand.PROPERTY, exc_info=True)
            return None
        if not rows:
            return None
        r = rows[0]
        total = int(r.get('total') or 0)
        banked = int(r.get('banked') or 0)
        out = {
            'total': total,
            'banked': banked,
            'unbanked': max(total - banked, 0),
            'owners': int(r.get('owners') or 0),
            'units': int(r.get('units') or 0),
            'note': prop_reg.coverage_note(total, banked),
        }
        cache.set('c360:hfdi:coverage', out, 3600)
        return out

    #: Digits kept when comparing two phone numbers. Nine is a Kenyan subscriber
    #: number without its country or trunk prefix, so +254 7xx, 254 7xx and 07xx all
    #: reduce to the same key.
    _PHONE_KEY_DIGITS = 9

    @classmethod
    def _phone_key(cls, value) -> str:
        """Last nine digits of a phone number, or '' when there aren't nine."""
        digits = _re.sub(r'[^0-9]', '', str(value or ''))
        return digits[-cls._PHONE_KEY_DIGITS:] if len(digits) >= cls._PHONE_KEY_DIGITS else ''

    @classmethod
    def _sql_name_key(cls, column: str) -> str:
        """``_name_key`` in Trino, so both sides of a join reduce identically.

        No capture groups: every run of non-alphanumerics becomes one space and the
        ends are padded, which makes a plain REPLACE of ' LIMITED ' with ' LTD ' a
        word-boundary fold. LIMITEDACCESS keeps its spelling because there is no space
        inside it. This mirrors the Python side, which splits on non-alphanumerics and
        maps whole words, so the two cannot drift apart.
        """
        expr = (f"CONCAT(' ', REGEXP_REPLACE(UPPER(COALESCE({column}, '')), "
                f"'[^A-Z0-9]+', ' '), ' ')")
        for word, repl in cls._NAME_SYNONYMS.items():
            replacement = f" {repl} " if repl else ' '
            expr = f"REPLACE({expr}, ' {word} ', '{replacement}')"
        return f"REGEXP_REPLACE({expr}, '[^A-Z0-9]', '')"

    @staticmethod
    def _sql_phone_key(column: str) -> str:
        """The same reduction, in Trino, so both sides of a join agree."""
        digits = f"REGEXP_REPLACE({column}, '[^0-9]', '')"
        return (f"CASE WHEN LENGTH({digits}) >= 9 "
                f"THEN SUBSTR({digits}, LENGTH({digits}) - 8) ELSE '' END")

    def _insurance_clients(self, nid: str, phone_key: str) -> dict[str, str]:
        """HFBI client numbers belonging to this bank customer, and how each matched.

        Returns {client_no: 'national ID' | 'phone'}. The ID match is preferred when a
        client is reachable both ways, because it is the stronger claim.
        """
        clauses, params = [], []
        if nid:
            clauses.append('TRIM(h.idno) = ?')
            params.append(nid)
        if phone_key:
            clauses.append(f'{self._sql_phone_key("h.phone")} = ?')
            params.append(phone_key)
        if not clauses:
            return {}
        rows = self._t.execute(
            "SELECT DISTINCT TRIM(h.client_no) client_no, TRIM(h.idno) idno, h.phone, "
            "TRIM(h.name) name "
            "FROM delta.gold_db.hfbi_customer_data h "
            f"WHERE TRIM(COALESCE(h.client_no, '')) <> '' AND ({' OR '.join(clauses)})",
            tuple(params))
        out: dict[str, str] = {}
        for r in rows:
            client_no = self._clean(r.get('client_no'))
            if not client_no:
                continue
            by_id = bool(nid) and (self._clean(r.get('idno')) or '') == nid
            # An ID match outranks a phone match for the same client.
            if by_id or client_no not in out:
                out[client_no] = 'national ID' if by_id else 'phone'
            name = self._clean(r.get('name'))
            if name:
                self._client_names[client_no] = name
        return out

    #: A normalised name shorter than this is not distinctive enough to bridge on,
    #: however unique it happens to be in today's data.
    _NAME_BRIDGE_MIN_CHARS = 6

    #: client_no -> the insurance register's spelling of that client's name, filled in
    #: as clients are resolved. Receipts are keyed by name, not by client number, so
    #: this is how a client resolved by ID or phone can then be found in the receipts.
    _client_names: dict[str, str]

    #: Words that mean the same thing in a company name. Folded BEFORE the key is
    #: built, and applied to both sides of every comparison, so 'Rajaa Stones Limited'
    #: and 'RAJAA STONES LTD' reduce to one key. Systemic rather than cosmetic:
    #: receipts end in LTD 1,669 times and LIMITED 1,636.
    _NAME_SYNONYMS = {
        'LIMITED': 'LTD',
        'COMPANY': 'CO',
        'INCORPORATED': 'INC',
        'CORPORATION': 'CORP',
        'AND': '',
    }

    @classmethod
    def _name_key(cls, value) -> str:
        """A comparable key for a party name.

        'Rajaa Stones Limited' and 'RAJAA STONES LTD' both become 'RAJAASTONESLTD'.
        Word-level folding first, then punctuation and case are dropped, so a synonym
        is only replaced when it IS a word rather than part of one.
        """
        words = _re.split(r'[^A-Za-z0-9]+', str(value or '').upper())
        folded = [cls._NAME_SYNONYMS.get(w, w) for w in words if w]
        return ''.join(folded)

    def _insurance_client_by_name(self, full_name: str) -> str | None:
        """The insurance client whose name matches this customer's, when that name
        can only mean one party.

        Returns None unless the normalised name appears exactly once in the insurance
        register AND exactly once in the bank's customer master. Either duplicate
        makes the match a guess, and a guess is not worth putting someone else's
        policies on a customer's page.
        """
        key = self._name_key(full_name)
        if len(key) < self._NAME_BRIDGE_MIN_CHARS:
            return None
        norm_h = self._sql_name_key('name')
        hrows = self._t.execute(
            f"SELECT count(*) n, MIN(TRIM(client_no)) client_no, MIN(TRIM(name)) name "
            f"FROM delta.gold_db.hfbi_customer_data WHERE {norm_h} = ?", (key,))
        if not hrows or int(hrows[0].get('n') or 0) != 1:
            return None
        client_no = self._clean(hrows[0].get('client_no'))
        if not client_no:
            return None
        # Remember the register's spelling: receipts are keyed by name, not by client
        # number, so without this a client resolved here has no way into them.
        name = self._clean(hrows[0].get('name'))
        if name:
            self._client_names[client_no] = name
        norm_d = self._sql_name_key('full_name')
        drows = self._t.execute(
            f"SELECT count(*) n FROM delta.gold_db.dim_customer WHERE {norm_d} = ?", (key,))
        if not drows or int(drows[0].get('n') or 0) != 1:
            # The name means more than one bank customer, so it cannot identify this
            # one. SUSAN WANJIKU KARIUKI (five records) lands here.
            return None
        return client_no

    def _insurance_receipts(self, names: list[str]) -> dict[str, Any] | None:
        """Premium receipts for these client names, and the risknotes they paid against.

        receipt_client is a free-text NAME, so this matches on the normalised form.
        That is the same trade the rest of the insurance bridging makes, and it is
        made here on a name we already resolved through a stronger bridge rather than
        on the customer's own name, so it does not widen the blast radius.
        """
        keys = [k for k in {self._name_key(n) for n in names if n}
                if len(k) >= self._NAME_BRIDGE_MIN_CHARS]
        if not keys:
            return None
        placeholders = ','.join(['?'] * len(keys))
        norm = self._sql_name_key('receipt_client')
        # The amount is the premium paid; its sign is only the posting era. Every
        # receipt is a "premium payment" credited to Trade Debtors; the 2025 postings
        # are negative (24,689 of 24,693) and the 2026 ones positive (4,112 of 4,116),
        # and no receipt is reversed by another (checked 2026-10-07: of 2,651 receipt
        # numbers that repeat, none nets to zero - 2,639 are one payment split across
        # several risknotes). So the premium paid is the absolute amount. Rows are
        # deduplicated first: 3 receipts are loaded twice, identically.
        # receipt_date is NULL on every row, and receipt_created_at is the load time
        # (the 2025 book was migrated in bulk on 27 May 2025), so no date is given.
        rows = self._t.execute(
            f"SELECT count(*) receipts, SUM(ABS(TRY_CAST(amt AS double))) paid, "
            f"ARRAY_AGG(DISTINCT rn) risknotes FROM ("
            f" SELECT DISTINCT CAST(receipt_receipt_no AS varchar) no, "
            f"        TRIM(COALESCE(receipt_risknote_no, '')) rn, receipt_amount amt, "
            f"        TRIM(receipt_client) client "
            f" FROM delta.gold_db.hfbi_receipt_data WHERE {norm} IN ({placeholders}))",
            tuple(keys))
        if not rows or not int(rows[0].get('receipts') or 0):
            return None
        r = rows[0]
        risknotes = sorted({n for n in (r.get('risknotes') or []) if n})
        return {
            'receipts': int(r.get('receipts') or 0),
            'risknotes': risknotes,
            'amount_paid': round(float(r.get('paid') or 0)),
            'amounts_available': True,
            # Stated so the panel never implies it is withholding a date it has.
            'dates_available': False,
        }

    # --- the insurance-client universe (see c360/insurance_register.py) -----

    _INS_SELECT = (
        "SELECT TRIM(client_no) client_no, TRIM(name) name, TRIM(idno) idno, "
        "TRIM(phone) phone, TRIM(email) email, TRIM(pin) pin, TRIM(branch) branch, "
        "TRIM(occupation) occupation, TRIM(risk_manager) risk_manager, "
        "TRIM(sales_person) sales_person, TRIM(gender) gender, TRIM(address) address "
        "FROM delta.gold_db.hfbi_customer_data "
    )

    def _ins_policy_totals(self, client_nos: list[str]) -> dict[str, dict[str, Any]]:
        """Policy count, active count and money per insurance client.

        Deduped on the natural key rather than the policy number, for the same reason
        get_bancassurance is: policy_policy_no is blank on 98% of rows.

        ``premium`` and ``sum_insured`` are for policies IN FORCE: the summary repeats a
        policy at every annual renewal, so summing every row added expired years
        together. ``premium_all`` keeps the lifetime figure, named as such.
        """
        if not client_nos:
            return {}
        marks = ','.join(['?'] * len(client_nos))
        rows = self._t.execute(
            "SELECT client_no, count(*) total, "
            "count(CASE WHEN status = 'active' THEN 1 END) active, "
            "SUM(CASE WHEN status = 'active' THEN premium ELSE 0 END) premium, "
            "SUM(premium) premium_all, "
            "SUM(CASE WHEN status = 'active' THEN insured ELSE 0 END) insured FROM ("
            "  SELECT TRIM(s.policy_client_no) client_no, TRIM(s.product) product, "
            "         TRIM(s.policy_start_date) sd, TRIM(s.policy_end_date) ed, "
            "         COALESCE(s.policy_sum_insured, 0) insured, "
            "         MAX(LOWER(TRIM(s.status))) status, "
            "         MAX(s.policy_total_premium) premium "
            "    FROM delta.gold_db.rpt_c360_customer_policies_summary s "
            f"   WHERE TRIM(s.policy_client_no) IN ({marks}) "
            "   GROUP BY 1,2,3,4,5) p GROUP BY client_no", tuple(client_nos))
        return {self._clean(r['client_no']): {
            'total': int(r.get('total') or 0), 'active': int(r.get('active') or 0),
            'premium': float(r.get('premium') or 0), 'premium_all': float(r.get('premium_all') or 0),
            'sum_insured': float(r.get('insured') or 0),
        } for r in rows if self._clean(r.get('client_no'))}

    def _ins_receipt_counts(self, names: list[str]) -> dict[str, int]:
        """Premium receipts per client, keyed by normalised name."""
        keys = [k for k in {self._name_key(n) for n in names if n} if k]
        if not keys:
            return {}
        marks = ','.join(['?'] * len(keys))
        norm = self._sql_name_key('receipt_client')
        rows = self._t.execute(
            f"SELECT {norm} k, count(*) n FROM delta.gold_db.hfbi_receipt_data "
            f"WHERE {norm} IN ({marks}) GROUP BY 1", tuple(keys))
        return {str(r['k']): int(r.get('n') or 0) for r in rows if r.get('k')}

    def _ins_bank_matches(self, rows: list[dict]) -> dict[str, dict[str, Any]]:
        """Which of these insurance clients also bank with us, by national ID.

        ID ONLY, deliberately. An IN-list on a phone key computed from
        primary_mobile_no cannot use table statistics, so it scans the whole customer
        master once per page render - which is what made this page time out and take
        the gunicorn worker with it. On a list, the national ID answers the question
        the column is asking; the single-customer page keeps the fuller ID-or-phone
        bridge, where it is one lookup rather than fifty.

        The name bridge is not used here either. On one page it is a last resort with
        a uniqueness guard; across a list it would be a thousand guesses, and a wrong
        one attaches a stranger's bank record to a row.
        """
        idnos = sorted({(r.get('idno') or '').strip() for r in rows
                        if (r.get('idno') or '').strip()})
        if not idnos:
            return {}
        marks = ','.join(['?'] * len(idnos))
        drows = self._t.execute(
            "SELECT CAST(customer_id AS BIGINT) id, TRIM(customer_id_no) idno, "
            "customer_segment, employer, fk_bankemployeeid "
            f"FROM delta.gold_db.dim_customer WHERE TRIM(customer_id_no) IN ({marks})",
            tuple(idnos))
        by_id: dict[str, dict[str, Any]] = {}
        for r in drows:
            idno = self._clean(r.get('idno'))
            if not idno or idno in by_id:
                continue
            by_id[idno] = {
                'cust_id': str(r['id']),
                'is_staff': is_staff_from_fields(
                    employer=r.get('employer'), segment=r.get('customer_segment'),
                    bank_employee_id=r.get('fk_bankemployeeid')),
            }
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            match = by_id.get((r.get('idno') or '').strip())
            if match:
                out[self._clean(r.get('client_no')) or ''] = match
        return out

    def _ins_decorate(self, rows: list[dict]) -> list[dict[str, Any]]:
        if not rows:
            return []
        client_nos = [self._clean(r.get('client_no')) for r in rows]
        client_nos = [c for c in client_nos if c]
        policies = self._ins_policy_totals(client_nos)
        receipts = self._ins_receipt_counts([r.get('name') for r in rows])
        banked = self._ins_bank_matches(rows)
        out = []
        for r in rows:
            cn = self._clean(r.get('client_no')) or ''
            out.append(ins_reg.shape_client(
                r, policies=policies.get(cn), bank=banked.get(cn),
                receipts={'receipts': receipts.get(self._name_key(r.get('name')))},
                name_key=self._name_key(r.get('name'))))
        return out

    def _receipt_only_clients(self, query: str, limit: int) -> list[dict[str, Any]]:
        """Clients who appear ONLY in the premium receipts.

        About 454 of the 6,392 names in the receipts have no row on the register.
        Michael Njau Kimani is one of them, with 29 receipts and no client record, and
        he has now come back 'missing' twice. Excluding this group would make that
        three times.
        """
        raw = (query or '').strip()
        if not raw:
            return []
        norm = self._sql_name_key('receipt_client')
        reg = self._sql_name_key('name')
        words_sql, words = self._ins_words_sql('r.receipt_client', raw)
        if not words:
            return []
        rows = self._t.execute(
            f"SELECT MAX(TRIM(r.receipt_client)) name, {norm} k, count(*) n "
            "FROM delta.gold_db.hfbi_receipt_data r "
            f"WHERE {words_sql} AND {norm} NOT IN "
            f"(SELECT {reg} FROM delta.gold_db.hfbi_customer_data) "
            f"GROUP BY {norm} LIMIT ?", (*words, int(limit)))
        out = []
        for r in rows:
            out.append(ins_reg.shape_client(
                {'name': self._clean(r.get('name'))},
                receipts={'receipts': int(r.get('n') or 0)},
                name_key=str(r.get('k') or '')))
        return out

    #: Most words a name search is split into; more adds nothing but SQL.
    _INS_MAX_WORDS = 6

    @classmethod
    def _ins_words_sql(cls, column: str, raw: str) -> tuple[str, list[str]]:
        """Every word of the query must appear in the name, in any order.

        A whole-string LIKE missed most of the register: 15,500 of 17,000 names have
        three or more words, so "first last" never matched "FIRST MIDDLE LAST" -
        tested on 20 three-word names, all 20 were missed (2026-12-01). Names are
        compared with punctuation and repeated spaces folded to one space (229 names
        carry a double space). A word may be the start or any part of a name word, so
        a partial spelling still finds the client.
        """
        words = [w for w in _re.split(r'[^A-Za-z0-9]+', str(raw or '').upper()) if w]
        words = words[:cls._INS_MAX_WORDS]
        if not words:
            return '', []
        norm = f"REGEXP_REPLACE(UPPER(COALESCE({column}, '')), '[^A-Z0-9]+', ' ')"
        sql = ' AND '.join([f"{norm} LIKE ?"] * len(words))
        return f'({sql})', [f'%{w}%' for w in words]

    def _ins_policy_only_clients(self, keys: list[str]) -> list[dict[str, Any]]:
        """Policy holders whose client number is not on the register.

        114 client numbers carry policies (52 of them active) but have no register row,
        so neither the list nor the client page could reach them. The policy feed holds
        no name or ID for them, so they are shown by client number and found by it.
        """
        keys = sorted({str(k).strip().upper() for k in keys if str(k or '').strip()})
        if not keys:
            return []
        marks = ','.join(['?'] * len(keys))
        rows = self._t.execute(
            "SELECT DISTINCT UPPER(TRIM(policy_client_no)) client_no "
            "FROM delta.gold_db.rpt_c360_customer_policies_summary "
            f"WHERE UPPER(TRIM(policy_client_no)) IN ({marks}) "
            "AND UPPER(TRIM(policy_client_no)) NOT IN "
            "(SELECT UPPER(TRIM(client_no)) FROM delta.gold_db.hfbi_customer_data "
            " WHERE client_no IS NOT NULL)", tuple(keys))
        found = [self._clean(r.get('client_no')) for r in rows]
        found = [c for c in found if c]
        if not found:
            return []
        policies = self._ins_policy_totals(found)
        return [ins_reg.shape_client({'client_no': c}, policies=policies.get(c))
                for c in found]

    def _ins_top_client_nos(self, n: int) -> list[str]:
        """Client numbers with the most premium in force, for the unsearched list.

        Without this the list was the first N rows the engine returned, sorted
        afterwards - so the biggest clients were usually not on it at all.
        """
        rows = self._t.execute(
            "SELECT client_no, SUM(premium) p FROM ("
            "  SELECT UPPER(TRIM(s.policy_client_no)) client_no, TRIM(s.product) product, "
            "         TRIM(s.policy_start_date) sd, TRIM(s.policy_end_date) ed, "
            "         MAX(s.policy_total_premium) premium "
            "    FROM delta.gold_db.rpt_c360_customer_policies_summary s "
            "   WHERE LOWER(TRIM(s.status)) = 'active' "
            "   GROUP BY 1,2,3,4) x GROUP BY 1 ORDER BY 2 DESC LIMIT ?", (int(n),))
        return [c for c in (self._clean(r.get('client_no')) for r in rows) if c]

    def search_insurance_clients(self, query: str, *, limit: int = 50,
                                 unbanked_only: bool = False) -> list[dict[str, Any]]:
        raw = (query or '').strip()
        fetch = min(int(limit) * 4, 400) if unbanked_only else int(limit)
        if raw:
            words_sql, words = self._ins_words_sql('name', raw)
            conds = ["UPPER(TRIM(client_no)) = ?", "TRIM(COALESCE(idno,'')) = ?"]
            params: list[Any] = [raw.upper(), raw]
            if words:
                conds.insert(0, words_sql)
                params = [*words, *params]
            rows = self._t.execute(
                self._INS_SELECT +
                f"WHERE name IS NOT NULL AND ({' OR '.join(conds)}) LIMIT ?",
                (*params, fetch))
            out = self._ins_decorate(rows)
            # A client number that holds policies but is not on the register.
            if not any((c['insurance'].get('client_no') or '').upper() == raw.upper()
                       for c in out):
                out.extend(self._ins_policy_only_clients([raw]))
            # Only searched, never listed wholesale: without a client_no there is no
            # stable way to page them.
            out.extend(self._receipt_only_clients(raw, max(10, int(limit) // 4)))
        else:
            top = self._ins_top_client_nos(fetch)
            rows = []
            if top:
                marks = ','.join(['?'] * len(top))
                rows = self._t.execute(
                    self._INS_SELECT +
                    f"WHERE name IS NOT NULL AND UPPER(TRIM(client_no)) IN ({marks})",
                    tuple(top))
            seen = {(self._clean(r.get('client_no')) or '').upper() for r in rows}
            if len(rows) < fetch:
                rows = list(rows) + [r for r in self._t.execute(
                    self._INS_SELECT + "WHERE name IS NOT NULL LIMIT ?", (fetch,))
                    if (self._clean(r.get('client_no')) or '').upper() not in seen]
            out = self._ins_decorate(rows[:fetch])
            out.extend(self._ins_policy_only_clients([c for c in top if c.upper() not in seen]))
        if unbanked_only:
            out = [c for c in out if not c['insurance']['bank_cust_id']]
        # Premium in force first (current relationships), then lifetime premium, so a
        # large lapsed client - a win-back call - ranks above a small one.
        out.sort(key=lambda c: (-(c['insurance']['premium'] or 0),
                                -(c['insurance'].get('premium_all') or 0),
                                -(c['insurance']['receipts'] or 0), c['name'] or ''))
        return out[:int(limit)]

    def get_insurance_client(self, key: str) -> dict[str, Any] | None:
        """One insurance client by client_no, or by normalised name when the register
        never got them."""
        rows = self._t.execute(self._INS_SELECT + "WHERE UPPER(TRIM(client_no)) = ? LIMIT 1",
                               (str(key).upper(),))
        if rows:
            return self._ins_decorate(rows)[0]
        policy_only = self._ins_policy_only_clients([key])
        if policy_only:
            return policy_only[0]
        norm = self._sql_name_key('receipt_client')
        rrows = self._t.execute(
            f"SELECT MAX(TRIM(receipt_client)) name, count(*) n "
            f"FROM delta.gold_db.hfbi_receipt_data WHERE {norm} = ?", (str(key).upper(),))
        if not rrows or not int(rrows[0].get('n') or 0):
            return None
        return ins_reg.shape_client(
            {'name': self._clean(rrows[0].get('name'))},
            receipts={'receipts': int(rrows[0].get('n') or 0)},
            name_key=str(key).upper())

    def insurance_client_coverage(self) -> dict[str, Any] | None:
        """Register size, how many also bank with us, and how many exist only as
        receipts.

        Each part is a separate bounded query and each is allowed to fail on its own.
        An earlier version asked one question that joined every insurance client to
        every bank customer on a computed phone key; it outran the worker timeout and
        took the page down. Coverage is a sentence at the top of a list - it must
        never be the reason the list does not render.
        """
        from django.core.cache import cache

        cached = cache.get('c360:ins:coverage')
        if cached is not None:
            return cached

        try:
            rows = self._t.execute(
                "SELECT count(DISTINCT TRIM(client_no)) n "
                "FROM delta.gold_db.hfbi_customer_data WHERE name IS NOT NULL")
            total = int(rows[0].get('n') or 0) if rows else 0
        except Exception:
            logger.warning('insurance coverage: register count failed', exc_info=True)
            return None
        if not total:
            return None

        receipts_only = self._ins_receipts_only_count()
        banked = self._ins_banked_by_id()
        receipts_reach = self._ins_receipt_reach()

        if banked is None:
            note = (f'{total:,} clients on the insurance register.'
                    + (f' {receipts_only:,} more appear only in the premium receipts, '
                       f'with no client record at all.' if receipts_only else ''))
        else:
            note = ins_reg.coverage_note(total, banked, receipts_only or 0)
            # Say what the number means. It is the ID bridge alone, because the
            # phone half cannot be run across the whole register on a page load.
            note += ' Matched on national ID; a client sharing only a phone number is not counted.'

        if receipts_reach is not None and total:
            note += (f' Premium receipts are on file for {receipts_reach:,} of them; '
                     f'the receipts feed does not cover the rest.')
        out = {
            'total': total,
            'banked': banked,
            'unbanked': (max(total - banked, 0) if banked is not None else None),
            'receipts_only': receipts_only or 0,
            'receipts_reach': receipts_reach,
            'note': note,
        }
        cache.set('c360:ins:coverage', out, 3600)
        return out

    def _ins_receipt_reach(self) -> int | None:
        """Register clients the premium-receipts feed actually has a row for.

        7,757 of 16,952 at the last measurement. Stated on the page because without
        it a blank receipts column reads as "this client has never paid" rather than
        "the feed stops short of them".
        """
        try:
            rows = self._t.execute(
                f"WITH r AS (SELECT DISTINCT {self._sql_name_key('receipt_client')} k "
                "             FROM delta.gold_db.hfbi_receipt_data "
                "            WHERE TRIM(COALESCE(receipt_client, '')) <> '') "
                f"SELECT count(*) n FROM (SELECT DISTINCT {self._sql_name_key('name')} k "
                "   FROM delta.gold_db.hfbi_customer_data WHERE name IS NOT NULL) h "
                "JOIN r ON r.k = h.k")
        except Exception:
            logger.warning('insurance coverage: receipt reach failed', exc_info=True)
            return None
        return int(rows[0].get('n') or 0) if rows else None

    def _ins_receipts_only_count(self) -> int | None:
        """Names in the premium receipts with no row on the register."""
        try:
            rec = self._sql_name_key('receipt_client')
            reg = self._sql_name_key('name')
            rows = self._t.execute(
                "SELECT count(*) n FROM ("
                f"  SELECT DISTINCT {rec} k FROM delta.gold_db.hfbi_receipt_data "
                "   WHERE TRIM(COALESCE(receipt_client, '')) <> '') x "
                f"WHERE x.k NOT IN (SELECT {reg} FROM delta.gold_db.hfbi_customer_data "
                "                    WHERE name IS NOT NULL)")
        except Exception:
            logger.warning('insurance coverage: receipts-only count failed', exc_info=True)
            return None
        return int(rows[0].get('n') or 0) if rows else None

    def _ins_banked_by_id(self) -> int | None:
        """Insurance clients whose national ID is also a bank customer's.

        An equality join between two DISTINCT id sets, which the engine can hash. The
        phone half of the bridge is deliberately absent: computing a phone key on both
        sides of 1.1 million rows is a scan, and it is what made this page time out.
        """
        try:
            rows = self._t.execute(
                "WITH h AS (SELECT DISTINCT TRIM(idno) idno "
                "             FROM delta.gold_db.hfbi_customer_data "
                "            WHERE name IS NOT NULL AND LENGTH(TRIM(COALESCE(idno, ''))) >= 5), "
                "     d AS (SELECT DISTINCT TRIM(customer_id_no) idno "
                "             FROM delta.gold_db.dim_customer "
                "            WHERE LENGTH(TRIM(COALESCE(customer_id_no, ''))) >= 5) "
                "SELECT count(*) n FROM h JOIN d ON d.idno = h.idno")
        except Exception:
            logger.warning('insurance coverage: banked count failed', exc_info=True)
            return None
        return int(rows[0].get('n') or 0) if rows else None

    def _safe_claims(self, risknotes: list[str]) -> dict[str, Any] | None:
        """Claims, or nothing. A rare-event probe must never take the panel down."""
        try:
            return self._insurance_claims(risknotes)
        except Exception:
            logger.warning('insurance claims lookup failed', exc_info=True)
            return None

    def _bancassurance_for_client(self, key: str) -> dict[str, Any] | None:
        """Policies for an insurance client, addressed by their own client number.

        The bank-side path has to bridge - national ID, phone, then a unique name -
        because it starts from a customer and has to find the insurance record. This
        one starts from the insurance record, so it just reads it.

        ``key`` is a client_no, or a normalised name for one of the ~454 clients who
        exist only in the premium receipts. Those have no policy to show and the
        caller says so with the receipts that prove the relationship.
        """
        rows = self._t.execute(
            "SELECT TRIM(s.policy_client_no) client_no, TRIM(s.product) product, "
            "TRIM(s.policy_start_date) start_dt, TRIM(s.policy_end_date) end_dt, "
            "COALESCE(s.policy_sum_insured, 0) insured, "
            "MAX(TRIM(COALESCE(s.policy_policy_no, ''))) pol, "
            "MAX(s.status) status, MAX(s.policy_total_premium) premium "
            "FROM delta.gold_db.rpt_c360_customer_policies_summary s "
            "WHERE UPPER(TRIM(s.policy_client_no)) = ? "
            "GROUP BY TRIM(s.policy_client_no), TRIM(s.product), "
            "TRIM(s.policy_start_date), TRIM(s.policy_end_date), "
            "COALESCE(s.policy_sum_insured, 0)", (str(key).upper(),))

        # Receipts, found by the register's spelling of this client's name.
        receipts = None
        try:
            nrows = self._t.execute(
                self._INS_SELECT + "WHERE UPPER(TRIM(client_no)) = ? LIMIT 1",
                (str(key).upper(),))
            name = self._clean(nrows[0].get('name')) if nrows else None
            if name:
                receipts = self._insurance_receipts([name])
            elif not rows:
                # Receipt-only client: the key IS the normalised name.
                rc = self._t.execute(
                    f"SELECT count(*) n, ARRAY_AGG(DISTINCT TRIM(COALESCE(receipt_risknote_no, ''))) rn "
                    f"FROM delta.gold_db.hfbi_receipt_data "
                    f"WHERE {self._sql_name_key('receipt_client')} = ?", (str(key).upper(),))
                if rc and int(rc[0].get('n') or 0):
                    receipts = {'receipts': int(rc[0]['n']),
                                'risknotes': sorted({x for x in (rc[0].get('rn') or []) if x}),
                                'amounts_available': False, 'dates_available': False}
        except Exception:
            logger.warning('insurance receipts lookup failed for %s', key, exc_info=True)

        if not rows:
            if receipts:
                return {
                    'policies': [], 'active': 0, 'expired': 0, 'unnumbered': 0,
                    'phone_matched': 0, 'name_matched': 0, 'receipts': receipts,
                    'claims': self._safe_claims(receipts.get('risknotes') or []),
                    'match_note': (
                        f"No policy record survives in the warehouse for this client, but "
                        f"{receipts['receipts']} premium receipts do. The policy detail is "
                        f'missing from the insurance extract, not from the relationship.'),
                }
            return None

        policies = []
        for r, cv in self._with_cover(rows):
            status = (self._clean(r.get('status')) or 'unknown').title()
            policies.append({
                'policy': self._clean(r.get('pol')),
                'product': self._clean(r.get('product')) or cv.get('cover') or 'Insurance policy',
                'cover_class': cv.get('cover_class'),
                'insurer': cv.get('insurer'),
                'premium': round(float(r.get('premium') or 0)),
                'sum_insured': round(float(r.get('insured') or 0)),
                'status': status,
                'start': self._safe_date(r.get('start_dt')),
                'end': self._safe_date(r.get('end_dt')),
                # Their own record: no bridge was needed and none is claimed.
                'matched_by': 'client number',
            })
        policies.sort(key=lambda p: (p['status'].lower() != 'active',
                                     -_date_sort_key(p['end']), -p['premium']))
        return {
            'policies': policies,
            'active': sum(1 for p in policies if p['status'].lower() == 'active'),
            'expired': sum(1 for p in policies if p['status'].lower() != 'active'),
            'unnumbered': sum(1 for p in policies if not p['policy']),
            'phone_matched': 0,
            'name_matched': 0,
            'receipts': receipts,
            'claims': self._safe_claims((receipts or {}).get('risknotes') or []),
            'match_note': None,
        }

    def _policy_cover(self, rows: list[dict[str, Any]]) -> dict[tuple, dict[str, Any]]:
        """Insurance class, sub-class and insurer for policy-summary rows.

        The summary's `product` is blank on every row, but hfbi_policy_data names the
        class on all of its well-formed rows (checked 2026-10-01: 58,485 of 58,500 have
        a real start date; the other 15 carry spilled document JSON and are skipped).
        A summary row is the policy-data row with the same client, start, end and sum
        insured: on that key 53,480 groups have one class and 108 have two or three,
        which are shown together rather than guessed between. Falls back to client +
        start + end when the sum insured differs. Best effort: {} on any failure.
        """
        clients = sorted({self._clean(r.get('client_no')) for r in rows if self._clean(r.get('client_no'))})
        if not clients:
            return {}
        marks = ','.join(['?'] * len(clients))
        data = self._t.execute(
            "SELECT TRIM(policy_client_no) c, TRIM(policy_start_date) s, TRIM(policy_end_date) e, "
            "COALESCE(policy_sum_insured, 0) si, TRIM(policy_class) cls, "
            "TRIM(policy_sub_class) sub, TRIM(policy_insurer) ins "
            "FROM delta.gold_db.hfbi_policy_data "
            "WHERE regexp_like(TRIM(policy_start_date), '^[0-9]{4}-[0-9]{2}-[0-9]{2}') "
            f"AND TRIM(policy_client_no) IN ({marks})", tuple(clients))
        full: dict[tuple, dict[str, set]] = {}
        loose: dict[tuple, dict[str, set]] = {}
        for d in data:
            k3 = (d['c'], d['s'], d['e'])
            k4 = k3 + (round(float(d['si'] or 0), 2),)
            for bucket, k in ((full, k4), (loose, k3)):
                b = bucket.setdefault(k, {'cls': set(), 'sub': set(), 'ins': set()})
                if self._clean(d['cls']):
                    b['cls'].add(d['cls'].strip())
                # Sub-class carries stray numbers ('0', '1350000', 'Commercial 0'), so
                # only a plain wording is kept.
                sub = self._clean(d['sub'])
                if sub and _re.fullmatch(r"[A-Za-z][A-Za-z &/()'-]*", sub):
                    b['sub'].add(sub)
                if self._clean(d['ins']):
                    b['ins'].add(d['ins'].strip())

        def label(b: dict[str, set]) -> dict[str, Any] | None:
            if not b['cls']:
                return None
            classes = sorted(b['cls'])
            cover = ' + '.join(classes)
            if len(classes) == 1 and len(b['sub']) == 1:
                cover = f"{classes[0]} · {next(iter(b['sub']))}"
            ins = sorted(b['ins'])
            insurer = ins[0] if len(ins) == 1 else (' / '.join(ins) if ins else None)
            if insurer and insurer.isupper():
                insurer = insurer.capitalize()
            return {'cover': cover, 'cover_class': classes[0] if len(classes) == 1 else 'Several classes',
                    'insurer': insurer}

        out: dict[tuple, dict[str, Any]] = {}
        for r in rows:
            k3 = (self._clean(r.get('client_no')), self._clean(r.get('start_dt')), self._clean(r.get('end_dt')))
            k4 = k3 + (round(float(r.get('insured') or 0), 2),)
            got = label(full[k4]) if k4 in full else (label(loose[k3]) if k3 in loose else None)
            if got:
                out[k4] = got
        return out

    def _with_cover(self, rows: list[dict[str, Any]]):
        """(row, cover) pairs; cover is {} when the class could not be read."""
        try:
            cover = self._policy_cover(rows)
        except Exception:
            logger.warning('policy class lookup failed', exc_info=True)
            cover = {}
        for r in rows:
            k = (self._clean(r.get('client_no')), self._clean(r.get('start_dt')), self._clean(r.get('end_dt')),
                 round(float(r.get('insured') or 0), 2))
            yield r, cover.get(k, {})

    def _insurance_claims(self, risknotes: list[str]) -> dict[str, Any] | None:
        """Claims registered against this client's risknotes.

        Claims are rare - 223 across the whole book - and that is the point. A
        customer who has claimed is in a different conversation from one who has not,
        and the worst version of this page is one that lets an RM walk into a renewal
        without knowing there is an open claim.

        No money total: 181 of the 223 carry no estimated loss, so a sum would
        describe a fifth of them and be read as all of them.
        """
        notes = [n for n in dict.fromkeys(risknotes) if n][:60]
        if not notes:
            return None
        marks = ','.join(['?'] * len(notes))
        rows = self._t.execute(
            "SELECT TRIM(claim_status) status, count(*) n, "
            "MAX(TRIM(claim_incident_date)) latest_incident "
            "FROM delta.gold_db.hfbi_claim_data "
            f"WHERE TRIM(claim_risknote_no) IN ({marks}) GROUP BY 1", tuple(notes))
        if not rows:
            return None
        by_status = {}
        total = 0
        latest = None
        for r in rows:
            label = (self._clean(r.get('status')) or 'Unknown').title()
            n = int(r.get('n') or 0)
            by_status[label] = by_status.get(label, 0) + n
            total += n
            inc = self._safe_date(r.get('latest_incident'))
            if inc and (latest is None or str(inc) > str(latest)):
                latest = inc
        if not total:
            return None
        return {
            'total': total,
            'by_status': by_status,
            'latest_incident': latest,
            # Stated so the panel never implies it is withholding a figure it has.
            'amounts_available': False,
        }

    def get_bancassurance(self, cust_id, period):
        """Insurance policies held by a bank customer.

        Bridged three ways, because the one bridge this used to rely on is empty far
        more often than it is populated:

        1. ``policy_client_no`` -> ``hfbi_customer_data.client_no``, reached from the
           customer's national ID. The register carries identifiers the policy
           summary does not.
        2. The same, reached by phone, which recovers clients whose register row has
           no national ID - 76% of policy rows have none.
        3. The policy summary's own ``idno``, kept so nothing that used to resolve
           stops resolving.

        Every policy says which bridge found it. A phone match is indicative rather
        than confirmed: a shared handset can put two people on one number, and the
        panel must not present that as a certainty.

        Deduped by policy number (the summary repeats a policy). ``period`` is unused:
        a policy book is a current holdings snapshot, not a windowed activity feed.
        """
        # An insurance client IS the insurance record. There is nothing to bridge to,
        # so the id resolves straight to their policies. Without this the namespace
        # guard below (an int() cast that correctly rejects INS-) made their own page
        # report "no policies" while the list beside it showed the policy.
        ins_key = ins_reg.parse_id(cust_id)
        if ins_key is not None:
            return self._bancassurance_for_client(ins_key)

        cid = self._cid(cust_id)
        if cid is None:
            return None
        idrows = self._t.execute(
            "SELECT TRIM(customer_id_no) nid, primary_mobile_no mobile, mobile_tel2 alt, "
            "TRIM(full_name) full_name "
            "FROM delta.gold_db.dim_customer WHERE customer_id=? LIMIT 1", (cid,))
        if not idrows:
            return None
        row = idrows[0]
        nid = (self._clean(row.get('nid')) or '')
        # Same guard as before: a blank or placeholder id would match many clients.
        if len(nid) < 5 or nid.upper() == 'NULL' or not any(ch.isdigit() for ch in nid):
            nid = ''
        phone_key = self._phone_key(row.get('mobile')) or self._phone_key(row.get('alt'))

        try:
            clients = self._insurance_clients(nid, phone_key) if (nid or phone_key) else {}
        except Exception:
            logger.warning('bancassurance: client lookup failed for %s', cust_id, exc_info=True)
            clients = {}

        # Last resort, and only when the stronger bridges found nothing: a name that
        # is unique on both sides. Rajaa Stones Limited has no national ID and no
        # phone on either side, so this is the only link that exists for them.
        if not clients:
            try:
                by_name = self._insurance_client_by_name(row.get('full_name'))
            except Exception:
                logger.warning('bancassurance: name lookup failed for %s', cust_id, exc_info=True)
                by_name = None
            if by_name:
                clients = {by_name: 'name'}

        if not clients and not nid:
            return None

        clauses, params = [], []
        if clients:
            placeholders = ','.join(['?'] * len(clients))
            clauses.append(f'TRIM(s.policy_client_no) IN ({placeholders})')
            params.extend(clients)
        if nid:
            clauses.append('TRIM(s.idno) = ?')
            params.append(nid)
        if not clauses:
            return None

        # Deduped on the natural key, NOT on the policy number. policy_policy_no is
        # blank on 98% of rows (57,188 of 58,504), so filtering or grouping by it
        # discards almost the whole book - which is precisely why a customer with four
        # annual renewals on file was shown nothing at all.
        # Premium receipts for the clients we resolved. This is the most complete
        # record of an insurance relationship the warehouse holds: 5,956 register
        # clients have no policy row at all, and 31,975 receipts do.
        receipts = None
        try:
            names = [self._client_names.get(c) for c in clients]
            receipts = self._insurance_receipts([n for n in names if n])
        except Exception:
            logger.warning('bancassurance: receipt lookup failed for %s', cust_id, exc_info=True)

        # Every receipt carries a risknote, and the policy table is keyed by the same
        # risknote - which reaches policies policy_client_no cannot. Bounded, because
        # a long-standing client can have dozens.
        risknotes = (receipts or {}).get('risknotes') or []
        if risknotes:
            marks = ','.join(['?'] * len(risknotes[:60]))
            clauses.append(
                "TRIM(s.policy_client_no) IN (SELECT DISTINCT TRIM(pd.policy_client_no) "
                "FROM delta.gold_db.hfbi_policy_data pd "
                f"WHERE TRIM(pd.policy_risknote_no) IN ({marks}))")
            params.extend(risknotes[:60])

        rows = self._t.execute(
            "SELECT TRIM(s.policy_client_no) client_no, TRIM(s.product) product, "
            "TRIM(s.policy_start_date) start_dt, TRIM(s.policy_end_date) end_dt, "
            "COALESCE(s.policy_sum_insured, 0) insured, "
            "MAX(TRIM(COALESCE(s.policy_policy_no, ''))) pol, "
            "MAX(s.status) status, MAX(s.policy_total_premium) premium, "
            "MAX(TRIM(COALESCE(s.idno, ''))) idno "
            "FROM delta.gold_db.rpt_c360_customer_policies_summary s "
            f"WHERE ({' OR '.join(clauses)}) "
            "GROUP BY TRIM(s.policy_client_no), TRIM(s.product), "
            "TRIM(s.policy_start_date), TRIM(s.policy_end_date), "
            "COALESCE(s.policy_sum_insured, 0)", tuple(params))
        if not rows:
            # No policy survived the extract - but premium receipts prove the
            # relationship exists, and telling an RM "no policies" while the customer
            # has paid 29 premiums is worse than saying what we actually know.
            if receipts:
                return {
                    'policies': [],
                    'active': 0,
                    'expired': 0,
                    'unnumbered': 0,
                    'phone_matched': 0,
                    'name_matched': 0,
                    'receipts': receipts,
                    'claims': self._safe_claims(receipts.get('risknotes') or []),
                    'match_note': (
                        'No policy record survives in the warehouse for this customer, but '
                        f"{receipts['receipts']} premium receipts do, for KES "
                        f"{receipts.get('amount_paid', 0):,} paid. Which policy they paid for, "
                        'and whether it is still in force, is missing from the insurance '
                        'extract, not from the relationship.'),
                }
            # Distinguish a genuinely policy-free customer from an empty or
            # unreachable source (see get_properties).
            if not self._source_has_rows('delta.gold_db.rpt_c360_customer_policies_summary'):
                raise LiveDataNotReady(
                    'bancassurance source (rpt_c360_customer_policies_summary) is empty '
                    'or unreachable')
            return None

        policies = []
        for r, cv in self._with_cover(rows):
            client_no = self._clean(r.get('client_no'))
            # The summary's own id is the strongest claim; otherwise credit whichever
            # bridge found the client.
            if nid and (self._clean(r.get('idno')) or '') == nid:
                matched_by = 'national ID'
            else:
                matched_by = clients.get(client_no or '', 'national ID')
            status = (self._clean(r.get('status')) or 'unknown').title()
            policies.append({
                # Shown when the feed carries one (1,316 rows of 58,504 do). Null
                # otherwise, so the panel can say the number is missing rather than
                # print a placeholder that looks like a reference.
                'policy': self._clean(r.get('pol')),
                # product is blank on every summary row; the class comes from the
                # policy feed (_policy_cover), and only failing that a description.
                'product': self._clean(r.get('product')) or cv.get('cover') or 'Insurance policy',
                'cover_class': cv.get('cover_class'),
                'insurer': cv.get('insurer'),
                'premium': round(float(r.get('premium') or 0)),
                'sum_insured': round(float(r.get('insured') or 0)),
                'status': status,
                'start': self._safe_date(r.get('start_dt')),
                'end': self._safe_date(r.get('end_dt')),
                'matched_by': matched_by,
            })
        # Active first, then newest, then by premium. Most of the book is expired
        # (55,093 of 58,504 rows), so premium alone buries what is actually in force,
        # and a customer with four annual renewals should read newest-first.
        policies.sort(key=lambda p: (p['status'].lower() != 'active',
                                     -_date_sort_key(p['end']), -p['premium']))
        phone_only = sum(1 for p in policies if p['matched_by'] == 'phone')
        name_only = sum(1 for p in policies if p['matched_by'] == 'name')
        return {
            'policies': policies,
            'active': sum(1 for p in policies if p['status'].lower() == 'active'),
            # Said out loud: a book that is entirely expired is a retention
            # conversation, and it should not look like an empty panel.
            'expired': sum(1 for p in policies if p['status'].lower() != 'active'),
            'unnumbered': sum(1 for p in policies if not p['policy']),
            # Never a silent fuzzy match: when any policy was reached only by phone,
            # the panel says so and says how many.
            'phone_matched': phone_only,
            'name_matched': name_only,
            # Premiums actually paid, which is a harder fact than a policy record and
            # often the only one that survived.
            'receipts': receipts,
            # Rare and high-salience: an open claim changes the conversation.
            'claims': self._safe_claims((receipts or {}).get('risknotes') or []),
            'match_note': _match_note(phone_only, name_only),
        }

    def get_property_leads(self, cust_id):
        """Property-sales CRM (property-register leads + follow-ups) for a bank customer, matched by
        PHONE — the lead export carries no customer/national id, so this is the only
        bridge and it is fuzzy (the caller tags it 'matched by phone'). Only resolves for
        the ~5.8k leads whose phone is also a bank customer's. Returns None when the
        customer's mobile is blank/short or matches no lead. Summarised (furthest stage +
        follow-up engagement), not a raw event dump — the source dates/campaigns are
        unreliably null. Never raises: a probe failure just yields no panel."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        mrow = self._t.execute(
            "SELECT regexp_replace(TRIM(primary_mobile_no),'[^0-9]','') p "
            "FROM delta.gold_db.dim_customer WHERE customer_id=? LIMIT 1", (cid,))
        phone = (mrow[0]['p'] if mrow else None) or ''
        # A full 9-digit subscriber number is required — a blank/short phone would
        # over-match every lead with a blank phone (the customer-2 false-match trap).
        if len(phone) < 9:
            return None
        last9 = phone[-9:]
        leads = self._t.execute(
            "SELECT lead_id, MAX(TRIM(lead_state)) state "
            "FROM delta.gold_db.hfdi_lead_data "
            "WHERE phone IS NOT NULL AND length(regexp_replace(CAST(phone AS varchar),'[^0-9]','')) >= 9 "
            "AND substr(regexp_replace(CAST(phone AS varchar),'[^0-9]',''), "
            "  length(regexp_replace(CAST(phone AS varchar),'[^0-9]',''))-8) = ? "
            "GROUP BY lead_id", (last9,))
        if not leads:
            return None
        states = [self._clean(l.get('state')) for l in leads]
        lead_ids = [int(l['lead_id']) for l in leads if l.get('lead_id') is not None]
        n_fup, ok_fup = 0, 0
        if lead_ids:
            inlist = ','.join(str(i) for i in lead_ids)
            frow = self._t.execute(
                "SELECT COUNT(*) n, "
                "SUM(CASE WHEN upper(TRIM(followup_success)) IN ('SUCCESSFUL','YES') THEN 1 ELSE 0 END) ok "
                f"FROM delta.gold_db.hfdi_lead_followup_data WHERE lead_id IN ({inlist})")
            if frow:
                n_fup = int(frow[0].get('n') or 0)
                ok_fup = int(frow[0].get('ok') or 0)
        return crm_shape.shape_property_leads(states, n_fup, ok_fup)

    def get_insurance_crm(self, cust_id):
        """Insurance CRM profile (HFBI customer record) for a bank customer, bridged by
        national ID (dim_customer.customer_id_no = hfbi_customer_data.idno) — a clean,
        exact join. The HFBI *leads* table is empty, so this is the servicing view:
        insurance RM/agent, occupation, branch. Returns None when the customer has no
        HFBI record or it carries nothing worth showing. Never raises."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        nid_rows = self._t.execute(
            "SELECT TRIM(customer_id_no) nid FROM delta.gold_db.dim_customer WHERE customer_id=? LIMIT 1", (cid,))
        nid = (nid_rows[0]['nid'] if nid_rows else None) or ''
        if len(nid) < 5 or nid.upper() == 'NULL' or not any(ch.isdigit() for ch in nid):
            return None
        rows = self._t.execute(
            "SELECT MAX(TRIM(risk_manager)) risk_manager, MAX(TRIM(sales_person)) sales_person, "
            "MAX(TRIM(occupation)) occupation, MAX(TRIM(branch)) branch, MAX(TRIM(location)) location "
            "FROM delta.gold_db.hfbi_customer_data WHERE TRIM(idno) = ?", (nid,))
        if not rows:
            return None
        return crm_shape.shape_insurance_crm(rows[0])

    def get_lending_health(self, cust_id):
        """Credit standing (NPL / watch classification + IFRS impairment) and collateral
        held, for the header 'Credit standing & collateral' panel. Delinquency joins
        npl_accounts / pre_npl_accounts on the numeric prefix of their suffixed cust_id
        (e.g. '1125644-8' -> 1125644 = dim_customer.customer_id). Collateral joins the
        clean customer_id; its rows repeat, so we report distinct TYPES held (values are
        blank upstream). Returns None when the customer has neither. Never raises.
        Display-only — this does NOT feed the recommendation risk gate."""
        cid = self._cid(cust_id)
        if cid is None:
            return None

        # Delinquency: the customer's classified NPL accounts (worst wins) + watch list.
        npl = self._t.execute(
            "SELECT TRIM(classification) classification, ifrs_impairement impairment, "
            "CAST(month AS varchar) month FROM delta.gold_db.npl_accounts "
            "WHERE TRY_CAST(SPLIT_PART(cust_id,'-',1) AS BIGINT) = ?", (cid,))
        on_watch = False
        if not npl:
            wrows = self._t.execute(
                "SELECT COUNT(*) n FROM delta.gold_db.pre_npl_accounts "
                "WHERE TRY_CAST(SPLIT_PART(cust_id,'-',1) AS BIGINT) = ? "
                "AND UPPER(TRIM(classification)) = 'WATCH'", (cid,))
            on_watch = bool(wrows and int(wrows[0].get('n') or 0) > 0)
        month = None
        npl_rows = []
        for r in npl:
            npl_rows.append({'classification': self._clean(r.get('classification')),
                             'impairment': r.get('impairment')})
            month = month or self._clean(r.get('month'))
        delinquency = lending_shape.shape_delinquency(npl_rows, on_watch, month)

        # Collateral: distinct types held (rows repeat, so DISTINCT-count per type).
        crows = self._t.execute(
            "SELECT TRIM(collateral_type) collateral_type, COUNT(*) count "
            "FROM delta.gold_db.collateral WHERE customer_id = ? "
            "AND collateral_type IS NOT NULL AND TRIM(collateral_type) <> '' "
            "GROUP BY TRIM(collateral_type)", (cid,))
        collateral = lending_shape.shape_collateral(
            [{'type': r.get('collateral_type'), 'count': r.get('count')} for r in crows])

        if not delinquency and not collateral:
            return None
        return {'delinquency': delinquency, 'collateral': collateral}

    # --- product mix (the bank's official product tree) -----------------------
    def get_product_mix(self, cust_id):
        """Accounts held at the latest close, grouped by the core-banking product tree
        (``w_dim_product``) into current / savings / fixed deposit / … and loan types.
        See c360/products.py for why the tree, not keywords, and for the three places
        the tree needs correcting. None for a non-bank id."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        d, pp = self._as_of_lit(), self._asof_part()
        dep = self._t.execute(
            f"SELECT TRIM(p.tree_level_2) l2, TRIM(e.product_desc) product, "
            f"TRIM(e.account_no) account_no, e.euro_book_bal balance, e.entry_status, "
            f"e.currency ccy, e.book_balance own, "
            f"CAST(e.expiry_date AS varchar) expiry, CAST(e.opening_date AS varchar) opened "
            f"FROM delta.gold_db.eom_deposits e "
            f"LEFT JOIN delta.gold_db.w_dim_product p ON p.product_code = e.id_product "
            f"WHERE e.eom_date = {d} {pp.replace('partition_', 'e.partition_')} "
            f"AND e.cust_id = ? AND e.euro_book_bal <> 0", (cid,))
        loan = self._t.execute(
            f"SELECT TRIM(p.tree_level_2) l2, TRIM(e.product_desc) product, "
            f"TRIM(e.account_no) account_no, e.lc_gross_total balance, "
            f"e.currency ccy, e.gross_total own, "
            f"TRIM(e.loan_status_ind_name) status, CAST(e.acc_open_dt AS varchar) opened "
            f"FROM delta.gold_db.eom_loans e "
            f"LEFT JOIN delta.gold_db.w_dim_product p ON p.product_code = e.id_product "
            f"WHERE e.eom_date = {self._loan_lit()} {self._loan_part('e.')} "
            f"AND e.cust_id = ? AND e.lc_gross_total <> 0", (cid,))
        dep_rows = [{'level2': r.get('l2'), 'product': r.get('product'),
                     'balance': float(r.get('balance') or 0)} for r in dep]
        loan_rows = [{'level2': r.get('l2'), 'product': r.get('product'),
                      'balance': float(r.get('balance') or 0)} for r in loan]
        mix = products_shape.summarise(dep_rows, loan_rows)
        accounts = []
        for r in dep:
            cat = products_shape.deposit_category(r.get('l2'), r.get('product'))
            if not cat:
                continue
            es = str(r.get('entry_status')).split('.')[0] if r.get('entry_status') is not None else ''
            accounts.append({'category': cat[1], 'product': self._clean(r.get('product')),
                             'account_no': self._clean(r.get('account_no')),
                             'balance': round(float(r.get('balance') or 0)),
                             **_own_currency(r.get('ccy'), r.get('own')),
                             'status': _ENTRY_STATUS.get(es, 'Active'), 'side': 'deposit',
                             'opened': self._safe_date(r.get('opened')),
                             # Only a term or call deposit matures; other accounts carry
                             # placeholder expiry dates that mean nothing.
                             'maturity': (self._safe_date(r.get('expiry'))
                                          if cat[0] in ('term_deposit', 'call_deposit') else None)})
        for r in loan:
            cat = products_shape.loan_category(r.get('l2'))
            if not cat:
                continue
            accounts.append({'category': cat[1], 'product': self._clean(r.get('product')),
                             'account_no': self._clean(r.get('account_no')),
                             'balance': round(float(r.get('balance') or 0)),
                             **_own_currency(r.get('ccy'), r.get('own')),
                             'status': self._clean(r.get('status')) or 'Active', 'side': 'loan',
                             'opened': self._safe_date(r.get('opened'))})
        mix['accounts'] = accounts
        mix['liquid_balance'] = sum(g['balance'] for g in mix['deposits']
                                    if g['key'] in ('current', 'current_fcy', 'savings', 'notice'))
        mix['as_of'] = self.as_of_date().isoformat()
        mix['loans_as_of'] = self.loan_as_of().isoformat()
        return mix

    # --- credit facilities + mobile-loan history (eom_agreement) ---------------
    _AGR_TTL_SECONDS = 1800

    # --- foreign currency -----------------------------------------------------
    # Core banking keeps each account's amounts in the account's own currency. Adding
    # a USD balance to a KES one as if both were shillings understated a USD 1.05M call
    # deposit (customer 72336) as KES 1.05M instead of KES 135.5M, so every amount is
    # valued in KES: balances from the KES columns core banking already carries
    # (euro_book_bal, lc_gross_total), everything else at core banking's own rate.
    _FX_TTL_SECONDS = 1800

    def _fx_rates(self) -> dict[int, float]:
        """KES per unit of each currency at the as-of close, by core-banking currency id."""
        now = time.monotonic()
        cached = getattr(self, '_fx', None)
        if cached is not None and (now - getattr(self, '_fx_at', 0.0)) < self._FX_TTL_SECONDS:
            return cached
        rows = self._t.execute(
            f"SELECT CAST(id_currency AS integer) i, max(fixing_rate) r "
            f"FROM delta.gold_db.eom_deposits WHERE eom_date = {self._as_of_lit()} {self._asof_part()} "
            f"AND fixing_rate > 0 GROUP BY 1")
        rates = {int(r['i']): float(r['r']) for r in rows if r.get('i') is not None and r.get('r')}
        rates[_KES_CURRENCY_ID] = 1.0
        self._fx, self._fx_at = rates, now
        return rates

    def _fx_case(self, col: str) -> str:
        """SQL: KES per unit of the currency id in ``col``; NULL for a currency with no
        rate, so an amount that cannot be valued is left out rather than miscounted."""
        whens = ' '.join(f'WHEN {i} THEN {r!r}' for i, r in sorted(self._fx_rates().items()))
        return f"(CASE CAST({col} AS integer) {whens} END)"

    @property
    def _trx_fx(self) -> str:
        """SQL: KES per unit of a transaction's amount. The ledger carries the day's rate
        on the row; the few foreign rows without one (67 of ~48,800 in Sep 2026) take
        the as-of rate."""
        return (f"(CASE WHEN currency_id = {_KES_CURRENCY_ID} THEN 1 "
                f"WHEN o_fixing_rate > 0 THEN o_fixing_rate ELSE {self._fx_case('currency_id')} END)")

    def _agreement_as_of(self) -> date | None:
        """Newest ``eom_agreement`` snapshot on or before the app's as-of date. The table
        is not partitioned, so the probe is bounded to a 10-day window and memoised."""
        now = time.monotonic()
        cached = getattr(self, '_agr_asof', None)
        if cached is not None and (now - getattr(self, '_agr_asof_at', 0.0)) < self._AGR_TTL_SECONDS:
            return cached
        asof = self.loan_as_of()   # agreements are read beside the loan book
        rows = self._t.execute(
            f"SELECT max(eom_date) d FROM delta.gold_db.eom_agreement "
            f"WHERE eom_date <= {self._date_lit(asof)} "
            f"AND eom_date >= {self._date_lit(asof - timedelta(days=10))}")
        d = rows[0]['d'] if rows and rows[0].get('d') else None
        if d is not None:
            self._agr_asof, self._agr_asof_at = d, now
        return d

    def get_facilities(self, cust_id):
        """Sanctioned facilities vs outstanding, and the mobile-loan history. See
        c360/facilities.py for why a mobile loan's agreement amount is NOT a limit."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        agr_date = self._agreement_as_of()
        if agr_date is None:
            raise LiveDataNotReady('eom_agreement has no recent snapshot')
        agr = self._t.execute(
            f"SELECT TRIM(a.account_number) agr, TRIM(p.description) typ, a.agr_limit * {self._fx_case('a.id_currency')} lim, "
            f"CAST(a.agr_issue_dt AS varchar) issued "
            f"FROM delta.gold_db.eom_agreement a "
            f"LEFT JOIN delta.gold_db.w_dim_product p ON p.product_code = a.fk_agreement_tyfk "
            f"WHERE a.eom_date = {self._date_lit(agr_date)} AND a.cust_id = ?", (cid,))
        if not agr:
            return None
        outs = self._t.execute(
            f"SELECT TRIM(CAST(agreement_number AS varchar)) agr, SUM(lc_gross_total) o "
            f"FROM delta.gold_db.eom_loans "
            f"WHERE eom_date = {self._loan_lit()} {self._loan_part()} AND cust_id = ? "
            f"GROUP BY 1", (cid,))
        by_agr = {r.get('agr'): float(r.get('o') or 0) for r in outs}
        rows = [{'agreement': r.get('agr'), 'type': r.get('typ'),
                 'limit': float(r.get('lim') or 0), 'issued': self._safe_date(r.get('issued')),
                 'outstanding': by_agr.get(r.get('agr'), 0.0)} for r in agr]
        out = facilities_shape.summarise(rows)
        if not out['facilities'] and not out['mobile']:
            return None
        out['as_of'] = agr_date.isoformat()
        active = {f['agreement'] for f in out['facilities'] if f.get('active')}
        if active:
            try:
                out['history'] = self._facility_history(cid, active)
            except Exception:
                out['history'] = None     # the table above still stands without it
        return out

    def _facility_history(self, cid: int, agreements: set) -> dict[str, list[dict]]:
        """Outstanding per active facility at each month's last snapshot, 12 months."""
        hi = self.loan_as_of()
        lo = self._months_ago(11)
        rows = self._t.execute(
            f"SELECT CAST(eom_date AS varchar) d, TRIM(CAST(agreement_number AS varchar)) agr, "
            f"SUM(lc_gross_total) o FROM delta.gold_db.eom_loans "
            f"WHERE cust_id = ? {self._range_part(lo, hi)} "
            f"AND eom_date BETWEEN {self._date_lit(lo)} AND {self._date_lit(hi)} GROUP BY 1, 2",
            (cid,))
        last: dict[tuple[str, str], tuple[str, float]] = {}
        for r in rows:
            agr, d = r.get('agr'), self._safe_date(r.get('d'))
            if agr not in agreements or not d:
                continue
            key = (agr, d[:7])
            if key not in last or d > last[key][0]:
                last[key] = (d, float(r.get('o') or 0))
        out: dict[str, list[dict]] = {}
        for (agr, month), (d, o) in sorted(last.items(), key=lambda kv: kv[0][1]):
            out.setdefault(agr, []).append({'period': f'{month}-01', 'date': d, 'outstanding': round(o)})
        return out

    # --- 90-day transaction activity (the activity cross-sell input) -----------
    def get_activity(self, cust_id):
        """{category: {count, value}} over the last 90 days to the as-of date, classified
        by transaction purpose (c360/activity.py). Customer-facing channels only."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        hi = self.ledger_as_of()
        lo = hi - timedelta(days=activity_shape.WINDOW_DAYS - 1)
        # Classified by purpose alone, on every channel: M-Pesa deposits ride the
        # integration bus and salary can arrive as a system journal credit.
        rows = self._t.execute(
            f"SELECT cat, COUNT(*) n, SUM(amt) v FROM ("
            f" SELECT amt, {activity_shape.CATEGORY_SQL} cat FROM ("
            f"  SELECT i_amount * {self._trx_fx} amt, UPPER(TRIM(justific_descrption)) j, "
            f"         UPPER(TRIM(product_description)) p "
            f"  FROM delta.gold_db.fact_dep_trx_recording "
            f"  WHERE customer_id = ? {self._range_part(lo, hi)} "
            f"  AND transaction_date BETWEEN {self._date_lit(lo)} AND {self._date_lit(hi)} "
            f"  AND {_MOVEMENT_SQL})) "
            f"WHERE cat IS NOT NULL GROUP BY cat", (cid,))
        profile = activity_shape.profile_from_rows(rows)
        salary_days: list[int] = []
        if profile['salary']['count'] + profile['salary_acct']['count'] > 0:
            # The calendar days salary landed on, so an RM can time the call.
            drows = self._t.execute(
                f"SELECT day(transaction_date) d FROM ("
                f" SELECT transaction_date, {activity_shape.CATEGORY_SQL} cat FROM ("
                f"  SELECT transaction_date, UPPER(TRIM(justific_descrption)) j, "
                f"         UPPER(TRIM(product_description)) p "
                f"  FROM delta.gold_db.fact_dep_trx_recording "
                f"  WHERE customer_id = ? {self._range_part(lo, hi)} "
                f"  AND transaction_date BETWEEN {self._date_lit(lo)} AND {self._date_lit(hi)} "
                f"  AND {_MOVEMENT_SQL})) WHERE cat IN ('salary', 'salary_acct')", (cid,))
            salary_days = sorted(int(r['d']) for r in drows if r.get('d') is not None)
        return {'from': lo.isoformat(), 'to': hi.isoformat(), 'profile': profile,
                'salary_days': salary_days}

    # --- category register (AML risk, income band, …) + cards -----------------
    def get_customer_profile(self, cust_id):
        cid = self._cid(cust_id)
        if cid is None:
            return None
        cats = self._t.execute(
            "SELECT TRIM(c.fk_categorycategor) cat, TRIM(g.description) val "
            "FROM delta.gold_db.customer_category c "
            "LEFT JOIN delta.gold_db.generic_detail g "
            "  ON g.fk_generic_headpar = c.fk_generic_detafk AND g.serial_num = c.fk_generic_detaser "
            "WHERE c.fk_customercust_id = ?", (cid,))
        prof = profile_shape.from_categories(cats)
        cards = self._t.execute(
            "SELECT TRIM(entry_status_description) st, COUNT(*) n "
            "FROM delta.gold_db.cust_card_info WHERE fk_customercust_id = ? GROUP BY 1", (cid,))
        by = {str(r.get('st') or ''): int(r.get('n') or 0) for r in cards}
        prof['cards'] = {'active': by.get('Active', 0), 'blocked': by.get('Blocked', 0)}
        prof['aml_tone'] = profile_shape.aml_tone(prof.get('aml_risk'))
        return prof

    def has_active_card(self, cust_id) -> bool | None:
        cid = self._cid(cust_id)
        if cid is None:
            return None
        rows = self._t.execute(
            "SELECT COUNT(*) n FROM delta.gold_db.cust_card_info "
            "WHERE fk_customercust_id = ? AND TRIM(entry_status_description) = 'Active'", (cid,))
        return bool(rows and int(rows[0].get('n') or 0) > 0)

    # --- revenue earned from the customer ------------------------------------
    # Read from the reporting Postgres ``revenue`` table, the figures Finance reconciles.
    # Gold rpt_ceo_all_revenue_trend disagreed with it on 2026-11-20: Sep/Oct 2026
    # interest income, NFI and Oct interest expense were 11.6M-33.8M higher in gold, and
    # gold carries no negative NFI entries. Only Sep interest expense matched (sign
    # flipped). Gold is kept as the fallback for when Postgres is absent or down.
    _PG_REV_CATEGORIES = {'interest_income': 'Interest_Income', 'nfi': 'NFI',
                          'interest_expenses': 'Interest_Expenses'}

    def _revenue_from_pg(self, cid: int):
        year = self.as_of_date().year
        rows = self._pg.execute(
            "SELECT EXTRACT(MONTH FROM trx_date)::int AS m, LOWER(TRIM(income_category)) AS c, "
            "SUM(sum_dc) AS v FROM revenue WHERE cust_id = %s AND trx_date >= %s AND trx_date < %s "
            "GROUP BY 1, 2", (str(cid), date(year, 1, 1), date(year + 1, 1, 1)))
        out = []
        for r in rows:
            cat = self._PG_REV_CATEGORIES.get(str(r.get('c') or ''))
            if cat is None:
                continue
            v = float(r.get('v') or 0)
            # Postgres books interest expense as a negative; the profile shape takes it
            # as a positive amount the bank paid and subtracts it.
            out.append({'month': r.get('m'), 'category': cat,
                        'value': -v if cat == 'Interest_Expenses' else v})
        if not out:
            return None
        return profile_shape.revenue(out, year=year, loaded_through=self._revenue_loaded_through())

    def get_revenue(self, cust_id):
        cid = self._cid(cust_id)
        if cid is None:
            return None
        if self._pg is not None:
            try:
                return self._revenue_from_pg(cid)
            except Exception:                                  # noqa: BLE001
                logger.warning('revenue: reporting Postgres read failed, using gold', exc_info=True)
        rows = self._t.execute(
            "SELECT month_no m, YEAR(MAX(month_name)) y, TRIM(income_category) c, SUM(revenue) v "
            "FROM delta.gold_db.rpt_ceo_all_revenue_trend WHERE cust_cif = ? "
            "GROUP BY month_no, TRIM(income_category)", (cid,))
        if not rows:
            return None
        years = {int(r['y']) for r in rows if r.get('y') is not None}
        year = max(years) if years else self.as_of_date().year
        return profile_shape.revenue(
            [{'month': r.get('m'), 'category': r.get('c'), 'value': r.get('v')}
             for r in rows if r.get('y') is None or int(r['y']) == year], year=year,
            loaded_through=self._revenue_loaded_through())

    # --- digital (Whizz) loans, every programme (c360/digital_loans.py) -------
    _PROGRAMME_TTL_SECONDS = 24 * 3600

    def _digital_programmes(self) -> dict[int, str]:
        """Programme id -> product name, read from the loans on today's book (memoised
        a day). 1:1 on 2026-11-02; a programme with no loan on the book is unnamed."""
        now = time.monotonic()
        hit = getattr(self, '_dig_progs', None)
        if hit is not None and now - hit[0] < self._PROGRAMME_TTL_SECONDS:
            return hit[1]
        rows = self._t.execute(
            f"SELECT CAST(i.loans_program_id AS integer) p, TRIM(e.product_desc) d, count(*) n "
            f"FROM delta.gold_db.lns_instant_loans i JOIN delta.gold_db.eom_loans e "
            f"ON split_part(TRIM(e.account_no), '-', 1) = TRIM(i.loan_account) "
            f"WHERE e.eom_date = {self._loan_lit()} {self._loan_part('e.')} GROUP BY 1, 2")
        best: dict[int, tuple[int, str]] = {}
        for r in rows:
            p, n = r.get('p'), int(r.get('n') or 0)
            if p is not None and (int(p) not in best or n > best[int(p)][0]):
                best[int(p)] = (n, r.get('d'))
        names = {p: d for p, (_, d) in best.items()}
        self._dig_progs = (now, names)
        return names

    def get_digital_loans(self, cust_id):
        cid = self._cid(cust_id)
        if cid is None:
            return None
        rows = self._t.execute(
            "SELECT TRIM(loan_account) acc, CAST(acc_open_dt AS varchar) od, CAST(acc_exp_dt AS varchar) ed, "
            "instant_loan_amount amt, loan_commission fee, CAST(loans_program_id AS integer) p "
            "FROM delta.gold_db.lns_instant_loans WHERE cust_id = ?", (cid,))
        if not rows:
            return None
        try:
            names = self._digital_programmes()
        except Exception:                                      # noqa: BLE001
            names = {}                                         # loans still listed, by programme number
        return digital_shape.build(
            [{'account_no': r.get('acc'), 'opened': self._safe_date(r.get('od')), 'due': self._safe_date(r.get('ed')),
              'amount': r.get('amt'), 'fee': r.get('fee'), 'programme': r.get('p')} for r in rows],
            names, as_of=self.as_of_date().isoformat())

    _REVENUE_TTL_SECONDS = 1800

    def _revenue_loaded_through(self) -> str | None:
        """Latest date in the revenue table (memoised), so the trend only compares
        complete months. None when it cannot be read; the trend is then left out."""
        now = time.monotonic()
        hit = getattr(self, '_rev_through', None)
        if hit is not None and now - hit[0] < self._REVENUE_TTL_SECONDS:
            return hit[1]
        try:
            if self._pg is not None:
                rows = self._pg.execute("SELECT CAST(max(trx_date) AS varchar) AS d FROM revenue")
            else:
                rows = self._t.execute(
                    "SELECT CAST(max(month_name) AS varchar) d FROM delta.gold_db.rpt_ceo_all_revenue_trend")
            d = self._safe_date(rows[0].get('d')) if rows else None
        except Exception:                                      # noqa: BLE001
            return None
        self._rev_through = (now, d)
        return d

    # --- whole-book activity prospects (management worklist) ------------------
    def activity_prospects(self, limit_per_rule: int = 40) -> dict[str, Any]:
        """Customers across the whole book whose last 90 days of transactions trigger an
        activity rule (c360/activity.py), with the evidence. One scan of 90 days of the
        transaction ledger + one as-of holdings scan; the caller caches it."""
        hi = self.ledger_as_of()
        lo = hi - timedelta(days=activity_shape.WINDOW_DAYS - 1)
        d, pp = self._as_of_lit(), self._asof_part()
        ep = pp.replace('partition_', 'e.partition_')
        agr_date = self._agreement_as_of()
        if agr_date is None:
            raise LiveDataNotReady('eom_agreement has no recent snapshot')
        cat_sql = activity_shape.CATEGORY_SQL
        cols = ', '.join(
            f"SUM(CASE WHEN cat = '{c}' THEN 1 ELSE 0 END) n_{c}, "
            f"SUM(CASE WHEN cat = '{c}' THEN amt ELSE 0 END) v_{c}"
            for c in activity_shape.CATEGORIES)
        rows = self._t.execute(f"""
            WITH t AS (
              SELECT customer_id cid, amt, {cat_sql} cat FROM (
                SELECT customer_id, i_amount * {self._trx_fx} amt, UPPER(TRIM(justific_descrption)) j,
                       UPPER(TRIM(product_description)) p
                FROM delta.gold_db.fact_dep_trx_recording
                WHERE 1=1 {self._range_part(lo, hi)}
                  AND transaction_date BETWEEN {self._date_lit(lo)} AND {self._date_lit(hi)}
                  AND {_MOVEMENT_SQL})),
            a AS (SELECT cid, {cols} FROM t WHERE cat IS NOT NULL GROUP BY cid),
            h AS (
              SELECT e.cust_id cid,
                SUM(CASE WHEN TRIM(p.tree_level_2) IN ('CURRENT ACCOUNT','SAVINGS ACCOUNT','NOTICE ACCOUNT','OVERDRAFT')
                          AND UPPER(TRIM(e.product_desc)) <> 'VIRTUAL ACCOUNT MOBILE' THEN e.euro_book_bal ELSE 0 END) liquid,
                MAX(CASE WHEN TRIM(p.tree_level_2) = 'TERM DEPOSIT ACCOUNT' THEN 1 ELSE 0 END) h_term_deposit,
                MAX(CASE WHEN TRIM(p.tree_level_2) = 'CALL ACCOUNT' THEN 1 ELSE 0 END) h_call_deposit,
                MAX(CASE WHEN TRIM(p.tree_level_2) = 'SAVINGS ACCOUNT' THEN 1 ELSE 0 END) h_savings,
                MAX(CASE WHEN TRIM(p.tree_level_2) = 'NOTICE ACCOUNT' THEN 1 ELSE 0 END) h_notice
              FROM delta.gold_db.eom_deposits e
              JOIN delta.gold_db.w_dim_product p ON p.product_code = e.id_product
              WHERE e.eom_date = {d} {ep} AND e.euro_book_bal <> 0 GROUP BY 1),
            l AS (
              SELECT e.cust_id cid,
                MAX(CASE WHEN TRIM(p.tree_level_2) = 'CONSUMER LOANS' THEN 1 ELSE 0 END) h_consumer,
                MAX(CASE WHEN TRIM(p.tree_level_2) = 'VUNA HELA' THEN 1 ELSE 0 END) h_vuna_hela,
                MAX(CASE WHEN TRIM(p.tree_level_2) = 'MOBILE LOANS' THEN 1 ELSE 0 END) h_mobile_loan,
                MAX(CASE WHEN TRIM(p.tree_level_2) = 'HIDDEN ACCOUNT' THEN 1 ELSE 0 END) h_overdraft,
                MAX(CASE WHEN TRIM(p.tree_level_2) = 'WORKING CAPITAL' THEN 1 ELSE 0 END) h_working_capital
              FROM delta.gold_db.eom_loans e
              JOIN delta.gold_db.w_dim_product p ON p.product_code = e.id_product
              WHERE e.eom_date = {self._loan_lit()} {self._loan_part('e.')} AND e.lc_gross_total <> 0 GROUP BY 1),
            k AS (SELECT DISTINCT fk_customercust_id cid FROM delta.gold_db.cust_card_info
                  WHERE TRIM(entry_status_description) = 'Active'),
            m AS (SELECT DISTINCT ag.cust_id cid FROM delta.gold_db.eom_agreement ag
                  JOIN delta.gold_db.w_dim_product pa ON pa.product_code = ag.fk_agreement_tyfk
                  WHERE ag.eom_date = {self._date_lit(agr_date)}
                    AND (UPPER(pa.description) LIKE '%MOBILE LOAN%' OR UPPER(TRIM(pa.description)) LIKE 'WHIZZ%')
                    AND ag.agr_issue_dt >= {self._date_lit(hi - timedelta(days=activity_shape.MOBILE_RECENT_DAYS))})
            SELECT CAST(a.cid AS BIGINT) customer_number, dc.full_name, dc.customer_segment, dc.account_branch_name,
                   dc.employer, dc.fk_bankemployeeid, dc.cust_type, a.*,
                   COALESCE(h.liquid, 0) liquid,
                   COALESCE(h.h_term_deposit, 0) h_term_deposit, COALESCE(h.h_call_deposit, 0) h_call_deposit,
                   COALESCE(h.h_savings, 0) h_savings, COALESCE(h.h_notice, 0) h_notice,
                   COALESCE(l.h_consumer, 0) h_consumer, COALESCE(l.h_vuna_hela, 0) h_vuna_hela,
                   COALESCE(l.h_mobile_loan, 0) h_mobile_loan, COALESCE(l.h_overdraft, 0) h_overdraft,
                   COALESCE(l.h_working_capital, 0) h_working_capital,
                   CASE WHEN k.cid IS NULL THEN 0 ELSE 1 END has_card,
                   CASE WHEN m.cid IS NULL THEN 0 ELSE 1 END recent_mobile
            FROM a
            JOIN delta.gold_db.dim_customer dc ON dc.customer_id = a.cid
            LEFT JOIN h ON h.cid = a.cid
            LEFT JOIN l ON l.cid = a.cid
            LEFT JOIN k ON k.cid = a.cid
            LEFT JOIN m ON m.cid = a.cid
            WHERE dc.customer_segment <> 'INTERNAL ACCOUNTS'
              AND (a.n_salary >= {activity_shape.SALARY_MIN}
                   OR COALESCE(h.liquid, 0) >= {activity_shape.IDLE_LIQUID_MIN}
                   OR a.n_payments_out + a.n_cheque_in >= {activity_shape.BUSINESS_PAYMENTS_MIN}
                   OR a.n_mpesa_out >= {activity_shape.MPESA_OUT_MIN}
                   OR a.n_cash_in + a.n_cash_out >= {activity_shape.CASH_MIN}
                   OR a.n_cash_out >= {activity_shape.CASH_OUT_NO_CARD_MIN}
                   OR a.n_salary_acct BETWEEN {activity_shape.SALARY_MIN} AND {activity_shape.SALARY_ACCT_MAX})
        """)
        held_cols = ('term_deposit', 'call_deposit', 'savings', 'notice', 'consumer',
                     'vuna_hela', 'mobile_loan', 'overdraft', 'working_capital')
        by_rule: dict[str, list[dict]] = {}
        for r in rows:
            if is_staff_from_fields(employer=r.get('employer'), segment=r.get('customer_segment'),
                                    bank_employee_id=r.get('fk_bankemployeeid')):
                continue   # HF staff are admin-only; never on a management call list
            prof = activity_shape.empty_profile()
            for c in activity_shape.CATEGORIES:
                prof[c] = {'count': int(r.get(f'n_{c}') or 0), 'value': round(float(r.get(f'v_{c}') or 0))}
            held = {k for k in held_cols if int(r.get(f'h_{k}') or 0)}
            if int(r.get('recent_mobile') or 0):
                held.add('mobile_loan')
            liquid = float(r.get('liquid') or 0)
            ctype = r.get('cust_type')
            for opp in activity_shape.opportunities(
                    prof, held=held, liquid_balance=liquid, has_active_card=bool(r.get('has_card')),
                    individual=(None if ctype is None else self._is_individual(ctype)),
                    segment=self._clean(r.get('customer_segment'))):
                by_rule.setdefault(opp['rule_id'], []).append({
                    'cust_id': str(r['customer_number']), 'name': self._clean(r.get('full_name')),
                    'segment': self._seg_label(r.get('customer_segment')),
                    'branch': self._clean(r.get('account_branch_name')),
                    'liquid_balance': round(liquid), 'strength': self._opp_strength(opp['rule_id'], prof, liquid),
                    **{k: opp[k] for k in ('rule_id', 'product', 'product_name', 'domain',
                                           'reason', 'reason_short', 'evidence')},
                })
        # Breakdowns over EVERY matched customer, not just the rows kept for the list.
        branch_counts: dict[str, dict[str, int]] = {}
        all_ids: dict[str, list[str]] = {}
        for rule_id, items in by_rule.items():
            for x in items:
                b = branch_counts.setdefault(x['branch'] or 'No branch', {})
                b[rule_id] = b.get(rule_id, 0) + 1
                all_ids.setdefault(x['cust_id'], []).append(rule_id)
        rules = []
        keep: list[dict] = []
        for rule_id in sorted(by_rule):
            items = sorted(by_rule[rule_id], key=lambda x: x['strength'], reverse=True)
            rules.append({'rule_id': rule_id, 'product_name': items[0]['product_name'],
                          'reason_short': items[0]['reason_short'], 'customers': len(items)})
            keep.extend(items[:limit_per_rule])
        alloc = self._current_rm_chunked(list(all_ids))
        for x in keep:
            cur = alloc.get(x['cust_id']) if alloc else None
            x['rm_name'] = (cur or {}).get('name')
        rm_counts: dict[str, dict[str, int]] = {}
        for cid_, rids in all_ids.items():
            name = ((alloc.get(cid_) or {}).get('name')) if alloc else None
            if not name:
                continue
            row = rm_counts.setdefault(name, {})
            for rid in rids:
                row[rid] = row.get(rid, 0) + 1

        def ranked(d: dict[str, dict[str, int]], top: int) -> list[dict]:
            return sorted(({'name': k, 'total': sum(v.values()), 'by_rule': v} for k, v in d.items()),
                          key=lambda x: x['total'], reverse=True)[:top]

        return {'from': lo.isoformat(), 'to': hi.isoformat(), 'rules': rules, 'results': keep,
                'by_branch': ranked(branch_counts, 15),
                # Empty when the RM allocation is unavailable - never guessed.
                'by_rm': ranked(rm_counts, 15)}

    @staticmethod
    def _opp_strength(rule_id: str, prof: dict, liquid: float) -> float:
        """How strongly a customer shows the behaviour behind a rule, for ordering the
        call list within that rule (bigger salary, bigger idle balance, …)."""
        if rule_id in ('T1', 'T2'):
            # The same evidence the rule used: salary postings when there are enough of
            # them, otherwise the about-monthly credits into a salary account.
            if prof['salary']['count'] >= activity_shape.SALARY_MIN:
                return prof['salary']['value']
            return prof['salary_acct']['value']
        if rule_id == 'T3':
            return liquid
        if rule_id == 'T4':
            return prof['payments_out']['value'] + prof['cheque_in']['value']
        if rule_id == 'T5':
            return prof['mpesa_out']['value']
        if rule_id == 'T6':
            return prof['cash_in']['count'] + prof['cash_out']['count']
        if rule_id == 'T7':
            return prof['cash_out']['value']
        return 0.0

    # --- money in / money out by month (signed ledger amounts) -----------------
    def get_cash_flow(self, cust_id, months: int = 12):
        """Twelve months of money in and out, by month and by source (c360/cashflow.py),
        running to the newest posting. None when nothing moved."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        hi = self.ledger_as_of()
        total = hi.year * 12 + (hi.month - 1) - (int(months) - 1)
        lo = date(total // 12, total % 12 + 1, 1)
        rows = self._t.execute(
            f"SELECT CAST(date_trunc('month', transaction_date) AS varchar) month, grp, "
            f"SUM(CASE WHEN a > 0 THEN a ELSE 0 END) inflow, "
            f"SUM(CASE WHEN a < 0 THEN -a ELSE 0 END) outflow, "
            f"SUM(CASE WHEN a > 0 THEN 1 ELSE 0 END) n_in, SUM(CASE WHEN a < 0 THEN 1 ELSE 0 END) n_out "
            f"FROM (SELECT transaction_date, a, {cashflow_shape.GROUP_SQL} grp FROM ("
            f"  SELECT transaction_date, o_final_acc_amount * {self._trx_fx} a, UPPER(TRIM(justific_descrption)) j, "
            f"         UPPER(TRIM(product_description)) p "
            f"  FROM delta.gold_db.fact_dep_trx_recording "
            f"  WHERE customer_id = ? {self._range_part(lo, hi)} "
            f"  AND transaction_date BETWEEN {self._date_lit(lo)} AND {self._date_lit(hi)} "
            f"  AND {_MOVEMENT_SQL})) "
            f"GROUP BY 1, 2", (cid,))
        out = cashflow_shape.shape(rows, cashflow_shape.month_starts(lo, hi))
        if out is None:
            return None
        out['from'], out['to'] = lo.isoformat(), hi.isoformat()
        return out

    # --- loans in detail: instalments, arrears, maturity, how they are paid ----
    def get_loan_details(self, cust_id):
        """Each live loan with its instalment, next due date, days overdue, maturity and
        rate - and, where a standing order of exactly the instalment amount ran in the
        last four months, the account that pays it. None when there is no live loan."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        rows = self._t.execute(
            f"SELECT TRIM(p.tree_level_2) l2, TRIM(e.product_desc) product, TRIM(e.account_no) acc, "
            f"e.lc_gross_total bal, e.currency ccy, e.gross_total own, e.installment_amount * e.fixing_rate inst, e.installment_amount inst_own, CAST(e.install_next_dt AS varchar) next_dt, "
            f"e.overdue_days od, e.ov_balance * e.fixing_rate ov, CAST(e.acc_exp_dt AS varchar) matures, "
            f"e.remaining_months rem, e.total_months tot, e.final_interest rate, "
            f"TRIM(e.loan_status_ind_name) st "
            f"FROM delta.gold_db.eom_loans e "
            f"LEFT JOIN delta.gold_db.w_dim_product p ON p.product_code = e.id_product "
            f"WHERE e.eom_date = {self._loan_lit()} {self._loan_part('e.')} "
            f"AND e.cust_id = ? AND e.lc_gross_total <> 0 ORDER BY e.lc_gross_total DESC", (cid,))
        if not rows:
            return None
        hi = self.ledger_as_of()
        lo = self._months_ago(4)
        sos = self._t.execute(
            f"SELECT CAST(transaction_date AS varchar) d, o_final_acc_amount a, "
            f"TRIM(product_description) prod "
            f"FROM delta.gold_db.fact_dep_trx_recording "
            f"WHERE customer_id = ? {self._range_part(lo, hi)} "
            f"AND transaction_date BETWEEN {self._date_lit(lo)} AND {self._date_lit(hi)} "
            f"AND UPPER(TRIM(justific_descrption)) = 'STANDING ORDER PAYMENT' AND {_MOVEMENT_SQL}",
            (cid,))
        out = []
        for r in rows:
            inst = round(float(r.get('inst') or 0), 2)
            inst_own = round(float(r.get('inst_own') or 0), 2)
            paid = [s for s in sos if inst_own > 0 and abs(abs(float(s.get('a') or 0)) - inst_own) <= 1.0]
            paid_by = None
            if paid:
                days = sorted({int(str(s['d'])[8:10]) for s in paid if s.get('d')})
                acct = (self._clean(paid[0].get('prod')) or '').title() or None
                paid_by = {'account': acct, 'days': days,
                           'last': max(str(s['d'])[:10] for s in paid if s.get('d'))}
            od = int(float(r.get('od') or 0))
            matures = self._safe_date(r.get('matures'))
            cat = products_shape.loan_category(r.get('l2'))
            out.append({
                'product': (self._clean(r.get('product')) or '').title(),
                'type': cat[1] if cat else None,
                'account_no': self._clean(r.get('acc')),
                'balance': round(float(r.get('bal') or 0)),
                **_own_currency(r.get('ccy'), r.get('own')),
                'instalment': round(inst) if inst else None,
                'next_due': self._safe_date(r.get('next_dt')),
                'days_overdue': od,
                'arrears': round(float(r.get('ov') or 0)) if od > 0 else 0,
                'matures': matures if matures and matures[:4] < '2100' else None,
                'months_left': int(float(r.get('rem') or 0)) or None,
                'term_months': int(float(r.get('tot') or 0)) or None,
                'rate': float(r['rate']) if r.get('rate') is not None else None,
                'status': self._clean(r.get('st')),
                'paid_by_standing_order': paid_by,
            })
        return {'loans': out, 'as_of': self.loan_as_of().isoformat()}

    # --- repayment track record: every loan's daily book rows, 12 months ---------
    def get_repayment_history(self, cust_id, months: int = 12):
        """How each loan was paid over the last ``months``: payments, late instalments
        and overlapping loans (c360/repayment.py). Closed loans included. None when the
        customer had no loan on the book in the window."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        hi = self.loan_as_of()
        lo = self._months_ago(months - 1)
        # book_balance, not lc_gross_total: the latter dropped to 0 for one day on a live
        # loan (8851, 14 Sep 2026) and came back, which read as a full repayment.
        rows = self._t.execute(
            f"SELECT CAST(e.acc_sn AS bigint) k, TRIM(e.account_no) acc, TRIM(e.product_desc) product, "
            f"CAST(e.eom_date AS varchar) d, e.book_balance * e.fixing_rate bal, e.ov_balance * e.fixing_rate ov, "
            f"e.overdue_days od, e.drawdown_fst_amn * e.fixing_rate amt "
            f"FROM delta.gold_db.eom_loans e "
            f"WHERE e.cust_id = ? {self._range_part(lo, hi)} "
            f"AND e.eom_date BETWEEN {self._date_lit(lo)} AND {self._date_lit(hi)}", (cid,))
        if not rows:
            return None
        reg = self._t.execute(
            "SELECT CAST(acc_sn AS bigint) k, CAST(acc_open_dt AS varchar) opened, "
            "CAST(acc_exp_dt AS varchar) matures, TRIM(account_type_account_status) status, "
            "CAST(last_trx_date AS varchar) last_trx, TRIM(loan_product_name) product "
            "FROM delta.gold_db.loan_account WHERE customer_id = ?", (cid,))
        return repayment_shape.build(
            [{'key': f"{r.get('k')}|{r.get('product')}", 'account_no': r.get('acc'), 'product': r.get('product'),
              'd': r.get('d'), 'bal': r.get('bal'), 'ov': r.get('ov'), 'od': r.get('od'),
              'amount': r.get('amt')} for r in rows],
            # acc_sn is a serial per product, so the product name makes it unique.
            {f"{r.get('k')}|{r.get('product')}": r for r in reg},
            start=lo.isoformat(), end=hi.isoformat())

    # --- relationship timeline (full registers, closed accounts included) -------
    def get_timeline(self, cust_id):
        cid = self._cid(cust_id)
        if cid is None:
            return None
        ident = self._t.execute(
            "SELECT CAST(account_opening_date AS varchar) a, CAST(cust_open_date AS varchar) c, "
            "TRIM(primary_mobile_no) m FROM delta.gold_db.dim_customer WHERE customer_id = ? LIMIT 1",
            (cid,))
        if not ident:
            return None
        joined = self._safe_date(ident[0].get('a')) or self._safe_date(ident[0].get('c'))
        deps = self._t.execute(
            "SELECT TRIM(product_name) product, CAST(opening_date AS varchar) opened, "
            "CAST(closing_date AS varchar) closed, entry_status status "
            "FROM delta.gold_db.deposit_account WHERE customer_id = ?", (cid,))
        loans = self._t.execute(
            "SELECT TRIM(loan_product_name) product, CAST(acc_open_dt AS varchar) opened, "
            "CAST(acc_exp_dt AS varchar) matures, account_status status, "
            "drawdown_first_amount first_dd, acc_limit_amn lim, total_drawdown_amount total_dd "
            "FROM delta.gold_db.loan_account WHERE customer_id = ?", (cid,))
        whizz = None
        mobile = ident[0].get('m')
        if mobile:
            w = self._t.execute(
                "SELECT CAST(min(date_of_reg) AS varchar) d FROM delta.gold_db.customers_whizz "
                "WHERE CAST(phone_number AS varchar) = ?", (str(mobile),))
            whizz = self._safe_date(w[0].get('d')) if w else None
        return timeline_shape.build(
            joined=joined,
            deposits=[{'product': d.get('product'), 'opened': self._safe_date(d.get('opened')),
                       'closed': self._safe_date(d.get('closed')), 'status': d.get('status')}
                      for d in deps],
            # The facility's sanctioned limit (KES 9M for 1218821's mortgage, as her cash
            # flow shows), not the first drawdown (610,080 - construction loans draw in
            # stages) nor the total drawn (re-draws push it past the limit). A mobile loan
            # is one drawdown, so its first drawdown is the amount approved.
            loans=[{'product': l.get('product'), 'opened': self._safe_date(l.get('opened')),
                    'matures': self._safe_date(l.get('matures')), 'status': l.get('status'),
                    'amount': (l.get('first_dd') if 'MOBILE' in str(l.get('product') or '').upper()
                               else (l.get('lim') if float(l.get('lim') or 0) > 0 else l.get('total_dd')))}
                   for l in loans],
            whizz_registered=whizz)

    # --- customer vs segment peers ---------------------------------------------
    _PEER_TTL_SECONDS = 6 * 3600

    def _segment_distributions(self) -> dict[str, dict[str, Any]]:
        """99 percentile points per measure per segment, whole book, cached 6 hours."""
        now = time.monotonic()
        memo = getattr(self, '_peer_memo', None)
        if memo is not None and (now - getattr(self, '_peer_memo_at', 0.0)) < self._PEER_TTL_SECONDS:
            return memo
        d, dp = self._as_of_lit(), self._asof_part().replace('partition_', 'e.partition_')
        pts = ', '.join(f'{i / 100:.2f}' for i in range(1, 100))
        internal = "'DUMMY','NOSTRO FCY','VOSTRO A/CS','HIDDEN ACCOUNT'"
        year = self.as_of_date().year
        rows = self._t.execute(f"""
            WITH dep AS (
              SELECT e.cust_id c, SUM(e.euro_book_bal) dep,
                     COUNT(DISTINCT CASE WHEN TRIM(p.tree_level_2) IN ({internal}) THEN NULL
                                         WHEN TRIM(p.tree_level_2) = 'CURRENT ACCOUNT'
                                              AND UPPER(TRIM(e.product_desc)) = 'VIRTUAL ACCOUNT MOBILE' THEN 'WALLET'
                                         ELSE TRIM(p.tree_level_2) END) k
              FROM delta.gold_db.eom_deposits e
              LEFT JOIN delta.gold_db.w_dim_product p ON p.product_code = e.id_product
              WHERE e.eom_date = {d} {dp} AND e.euro_book_bal <> 0 GROUP BY 1),
            lo AS (
              SELECT e.cust_id c, SUM(e.lc_gross_total) loans, COUNT(DISTINCT TRIM(p.tree_level_2)) k
              FROM delta.gold_db.eom_loans e
              LEFT JOIN delta.gold_db.w_dim_product p ON p.product_code = e.id_product
              WHERE e.eom_date = {self._loan_lit()} {self._loan_part('e.')} AND e.lc_gross_total <> 0 GROUP BY 1),
            rv AS (
              SELECT cust_cif c, SUM(CASE WHEN TRIM(income_category) = 'Interest_Expenses'
                                          THEN -revenue ELSE revenue END) rev
              FROM delta.gold_db.rpt_ceo_all_revenue_trend WHERE YEAR(month_name) = {year} GROUP BY 1),
            base AS (
              SELECT dc.customer_segment seg, COALESCE(dep.dep, 0) dep, COALESCE(lo.loans, 0) loans,
                     COALESCE(dep.k, 0) + COALESCE(lo.k, 0) products, COALESCE(rv.rev, 0) rev
              FROM dep FULL OUTER JOIN lo ON lo.c = dep.c
              JOIN delta.gold_db.dim_customer dc ON dc.customer_id = COALESCE(dep.c, lo.c)
              LEFT JOIN rv ON rv.c = COALESCE(dep.c, lo.c)
              WHERE dc.customer_segment <> 'INTERNAL ACCOUNTS')
            SELECT seg, COUNT(*) n,
                   approx_percentile(CAST(dep AS double), ARRAY[{pts}]) p_dep,
                   approx_percentile(CAST(loans AS double), ARRAY[{pts}]) p_loans,
                   approx_percentile(CAST(products AS double), ARRAY[{pts}]) p_products,
                   approx_percentile(CAST(rev AS double), ARRAY[{pts}]) p_rev
            FROM base GROUP BY seg""")
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            label = self._seg_label(r.get('seg'))
            cur = {'customers': int(r.get('n') or 0), 'deposits': list(r.get('p_dep') or []),
                   'loans': list(r.get('p_loans') or []), 'products': list(r.get('p_products') or []),
                   'revenue': list(r.get('p_rev') or [])}
            if label in out and cur['customers'] <= out[label]['customers']:
                continue      # two raw segments can share a label; keep the larger
            out[label] = cur
        if out:
            self._peer_memo, self._peer_memo_at = out, now
        return out

    def get_peer_position(self, cust_id, segment):
        cid = self._cid(cust_id)
        if cid is None or not segment:
            return None
        dist = self._segment_distributions().get(segment)
        if not dist or dist['customers'] < 20:
            return None
        val = self.get_relationship_value(cust_id)
        mix = self.get_product_mix(cust_id) or {}
        rev = self.get_revenue(cust_id) or {}
        mine = {'deposits': val.get('deposits') or 0, 'loans': val.get('loans') or 0,
                'products': len(mix.get('held_keys') or []),
                'revenue': ((rev.get('totals') or {}).get('net') or 0)
                           if rev.get('year') == self.as_of_date().year else 0}
        out = peers_shape.position(mine, dist)
        out['segment'] = segment
        return out

    # --- full statement for a date range ----------------------------------------
    def get_statement(self, cust_id, start, end, limit: int = 500):
        """Every money movement between two dates, newest first, with totals in and out
        over the WHOLE range (not just the rows returned)."""
        cid = self._cid(cust_id)
        if cid is None:
            return None
        end = min(end, self.ledger_as_of())
        if start > end:
            start = end
        rp = self._range_part(start, end)
        where = (f"FROM delta.gold_db.fact_dep_trx_recording WHERE customer_id = ? {rp} "
                 f"AND transaction_date BETWEEN {self._date_lit(start)} AND {self._date_lit(end)} "
                 f"AND {_MOVEMENT_SQL}")
        rows = self._t.execute(
            f"SELECT CAST(transaction_date AS varchar) d, TRIM(justific_descrption) j, "
            f"channel_description ch, o_final_acc_amount * {self._trx_fx} amt, TRIM(product_description) prod {where} "
            f"ORDER BY transaction_date DESC, tun_internal_sn DESC LIMIT ?", (cid, int(limit)))
        tot = self._t.execute(
            f"SELECT COUNT(*) n, SUM(CASE WHEN o_final_acc_amount > 0 THEN o_final_acc_amount * {self._trx_fx} ELSE 0 END) i, "
            f"SUM(CASE WHEN o_final_acc_amount < 0 THEN -o_final_acc_amount * {self._trx_fx} ELSE 0 END) o {where}", (cid,))
        t = tot[0] if tot else {}
        return {
            'from': start.isoformat(), 'to': end.isoformat(),
            'total_count': int(t.get('n') or 0),
            'total_in': round(float(t.get('i') or 0)), 'total_out': round(float(t.get('o') or 0)),
            'rows': [{'date': self._safe_date(r.get('d')),
                      'description': (self._clean(r.get('j')) or 'Transaction').title(),
                      'account': (self._clean(r.get('prod')) or '').title() or None,
                      'channel': self._feed_channel(r.get('ch')),
                      'amount': round(float(r.get('amt') or 0)), 'currency': 'KES'} for r in rows],
        }

    # --- fixed deposits maturing soon (management retention list) --------------
    def td_maturities(self, days: int = 30, limit: int = 300):
        d, dp = self._as_of_lit(), self._asof_part().replace('partition_', 'e.partition_')
        asof = self.as_of_date()
        until = asof + timedelta(days=int(days))
        rows = self._t.execute(f"""
            SELECT CAST(e.cust_id AS BIGINT) cid, TRIM(e.account_no) acc, TRIM(e.product_desc) prod,
                   e.euro_book_bal bal, CAST(e.expiry_date AS varchar) ex,
                   dc.full_name, dc.customer_segment, dc.account_branch_name, dc.employer, dc.fk_bankemployeeid
            FROM delta.gold_db.eom_deposits e
            JOIN delta.gold_db.w_dim_product p ON p.product_code = e.id_product
            JOIN delta.gold_db.dim_customer dc ON dc.customer_id = e.cust_id
            WHERE e.eom_date = {d} {dp} AND e.euro_book_bal > 0
              AND TRIM(p.tree_level_2) IN ('TERM DEPOSIT ACCOUNT', 'CALL ACCOUNT')
              AND dc.customer_segment <> 'INTERNAL ACCOUNTS'""")
        upcoming, past_n, past_v = [], 0, 0.0
        for r in rows:
            if is_staff_from_fields(employer=r.get('employer'), segment=r.get('customer_segment'),
                                    bank_employee_id=r.get('fk_bankemployeeid')):
                continue
            ex = self._safe_date(r.get('ex'))
            if not ex:
                continue
            bal = float(r.get('bal') or 0)
            if ex < asof.isoformat():
                past_n += 1
                past_v += bal
                continue
            if ex > until.isoformat():
                continue
            upcoming.append({'cust_id': str(r['cid']), 'name': self._clean(r.get('full_name')),
                             'segment': self._seg_label(r.get('customer_segment')),
                             'branch': self._clean(r.get('account_branch_name')),
                             'account_no': self._clean(r.get('acc')),
                             'product': (self._clean(r.get('prod')) or '').title(),
                             'balance': round(bal), 'matures': ex,
                             'days_left': (date.fromisoformat(ex) - asof).days})
        upcoming.sort(key=lambda x: (x['matures'], -x['balance']))
        weeks = {}
        for u in upcoming:
            w = u['days_left'] // 7
            b = weeks.setdefault(w, {'count': 0, 'value': 0.0})
            b['count'] += 1
            b['value'] += u['balance']
        shown = upcoming[:int(limit)]
        alloc = self._current_rm_chunked([u['cust_id'] for u in shown])
        for u in shown:
            u['rm_name'] = (alloc.get(u['cust_id']) or {}).get('name')
        return {
            'as_of': asof.isoformat(), 'until': until.isoformat(), 'days': int(days),
            'count': len(upcoming), 'value': round(sum(u['balance'] for u in upcoming)),
            'by_week': [{'week': w + 1, 'label': f'Days {w * 7} to {min(w * 7 + 6, int(days))}',
                         'count': int(v['count']), 'value': round(v['value'])}
                        for w, v in sorted(weeks.items())],
            'past_due_count': past_n, 'past_due_value': round(past_v),
            'results': shown,
        }

    # --- RM alerts: new arrears, sharp deposit falls, maturities (c360/alerts.py) ---
    def get_alert_feed(self):
        """Book-wide rows for the three alert events, staff and internal accounts
        dropped, each customer stamped with their current RM. Three partition-pruned
        scans, each under a second on 2026-11-02."""
        L, A = self.loan_as_of(), self.as_of_date()
        who = ("dc.full_name, dc.customer_segment, dc.account_branch_name, "
               "dc.employer, dc.fk_bankemployeeid")
        arrears = self._t.execute(f"""
            SELECT CAST(e.cust_id AS BIGINT) cid, TRIM(e.account_no) acc, TRIM(e.product_desc) prod,
                   e.overdue_days od, e.ov_balance * e.fixing_rate ov, e.book_balance * e.fixing_rate bal, {who}
            FROM delta.gold_db.eom_loans e
            JOIN delta.gold_db.dim_customer dc ON dc.customer_id = e.cust_id
            WHERE e.eom_date = {self._date_lit(L)} {self._loan_part('e.')}
              AND e.overdue_days BETWEEN 1 AND {alerts_shape.ARREARS_MAX_DAYS}
              AND dc.customer_segment <> 'INTERNAL ACCOUNTS'""")
        # The deposit snapshot nearest to 30 days back (a weekend has none).
        prev = A - timedelta(days=alerts_shape.DROP_WINDOW_DAYS)
        lo = prev - timedelta(days=7)
        got = self._t.execute(
            f"SELECT CAST(max(eom_date) AS varchar) d FROM delta.gold_db.eom_deposits "
            f"WHERE eom_date BETWEEN {self._date_lit(lo)} AND {self._date_lit(prev)} {self._range_part(lo, prev)}")
        before_on = self._safe_date(got[0].get('d')) if got else None
        drops = []
        if before_on:
            b = date.fromisoformat(before_on)
            drops = self._t.execute(f"""
                WITH a AS (SELECT cust_id, SUM(euro_book_bal) v FROM delta.gold_db.eom_deposits
                           WHERE eom_date = {self._date_lit(b)} {self._range_part(b, b)} GROUP BY 1),
                     n AS (SELECT cust_id, SUM(euro_book_bal) v FROM delta.gold_db.eom_deposits
                           WHERE eom_date = {self._as_of_lit()} {self._asof_part()} GROUP BY 1)
                SELECT CAST(a.cust_id AS BIGINT) cid, a.v before, COALESCE(n.v, 0) after, {who}
                FROM a LEFT JOIN n ON n.cust_id = a.cust_id
                JOIN delta.gold_db.dim_customer dc ON dc.customer_id = a.cust_id
                WHERE a.v >= {alerts_shape.DROP_MIN_BEFORE}
                  AND COALESCE(n.v, 0) <= a.v * {alerts_shape.DROP_MIN_SHARE}
                  AND dc.customer_segment <> 'INTERNAL ACCOUNTS'""")

        def keep(r):
            return not is_staff_from_fields(employer=r.get('employer'), segment=r.get('customer_segment'),
                                            bank_employee_id=r.get('fk_bankemployeeid'))

        def ident(r):
            return {'cust_id': str(r['cid']), 'name': self._clean(r.get('full_name')),
                    'segment': self._seg_label(r.get('customer_segment')),
                    'branch': self._clean(r.get('account_branch_name'))}

        arrears = [{**ident(r), 'account_no': self._clean(r.get('acc')), 'product': self._clean(r.get('prod')),
                    'od': int(r.get('od') or 0), 'overdue': float(r.get('ov') or 0),
                    'balance': float(r.get('bal') or 0)} for r in arrears if keep(r)]
        drops = [{**ident(r), 'before': float(r.get('before') or 0), 'after': float(r.get('after') or 0),
                  'before_on': before_on} for r in drops if keep(r)]
        mat = (self.td_maturities(alerts_shape.MATURITY_DAYS, limit=100_000) or {}).get('results') or []
        ids = list(dict.fromkeys(r['cust_id'] for r in arrears + drops + mat))
        # Same RM rule as every other screen (_aggregate_customers): the current
        # allocation, else the account-opening officer, so an RM's alerts are exactly
        # the customers C360 already shows as theirs.
        rm = self._current_rm_chunked(ids)
        missing = [i for i in ids if not (rm.get(i) or {}).get('code')]
        for i in range(0, len(missing), 1000):
            chunk = ','.join(str(int(c)) for c in missing[i:i + 1000])
            for r in self._t.execute(
                    f"SELECT CAST(customer_id AS BIGINT) id, created_emp_id, created_emp_name "
                    f"FROM delta.gold_db.dim_customer WHERE customer_id IN ({chunk})"):
                code = self._officer_id(r.get('created_emp_id'))
                if code:
                    rm[str(r['id'])] = {'code': code, 'name': self._officer_name(r.get('created_emp_name'))}
        return {'loan_as_of': L.isoformat(), 'deposit_as_of': A.isoformat(),
                'arrears': arrears, 'drops': drops, 'maturities': mat, 'rm': rm}

    # --- Upcoming birthdays: customers and relatives who are customers (c360/birthdays.py) ---
    def get_birthday_feed(self, today):
        """Book-wide: every individual customer whose birthday falls in the next
        ``birthdays.WINDOW_DAYS`` days, and every family link (gold_db.relationship)
        whose relative has one, each book customer stamped with their current RM by
        the alerts rule. Staff customers are dropped on both sides of a link."""
        days = birthdays_shape.WINDOW_DAYS
        mds = ','.join(f"'{m}'" for m in birthdays_shape.window_month_days(today, days))
        who = ("CAST(customer_id AS BIGINT) cid, full_name, customer_segment, account_branch_name, "
               "employer, fk_bankemployeeid, created_emp_id, created_emp_name, cust_type, "
               "CAST(date_of_birth AS varchar) dob")
        rows = self._t.execute(f"""
            SELECT {who} FROM delta.gold_db.dim_customer
            WHERE substr(CAST(date_of_birth AS varchar), 6, 5) IN ({mds})
              AND CAST(date_of_birth AS varchar) BETWEEN '{birthdays_shape.EARLIEST_BIRTH_YEAR}-01-01'
                                                     AND '{today.isoformat()}'
              AND COALESCE(customer_segment, '') <> 'INTERNAL ACCOUNTS'""")

        def staff(r):
            return is_staff_from_fields(employer=r.get('employer'), segment=r.get('customer_segment'),
                                        bank_employee_id=r.get('fk_bankemployeeid'))

        def ident(r):
            return {'cust_id': str(r['cid']), 'name': self._clean(r.get('full_name')),
                    'segment': self._seg_label(r.get('customer_segment')),
                    'branch': self._clean(r.get('account_branch_name'))}

        born = {str(r['cid']): r for r in rows
                if self._is_individual(r.get('cust_type')) and not staff(r)}
        families = ','.join(f"'{t}'" for t in birthdays_shape.FAMILY_LINKS)
        links = self._t.execute(f"""
            SELECT CAST(fkcust_has_as_firs AS BIGINT) a, CAST(fkcust_has_as_seco AS BIGINT) b,
                   UPPER(TRIM(fk_relationshiptyp)) t
            FROM delta.gold_db.relationship
            WHERE UPPER(TRIM(fk_relationshiptyp)) IN ({families})
              AND (expiry_date IS NULL
                   OR substr(CAST(expiry_date AS varchar), 1, 10) < '1900-01-01'
                   OR substr(CAST(expiry_date AS varchar), 1, 10) >= '{today.isoformat()}')""")
        pairs = []                                   # (book customer, relative with a birthday, link)
        for r in links:
            a, b = str(r.get('a')), str(r.get('b'))
            if a in born:
                pairs.append((b, a, r.get('t')))
            if b in born:
                pairs.append((a, b, r.get('t')))
        # The book side of a link need not have a birthday itself, so read it separately.
        book = {cid: r for cid, r in born.items()}
        need = list(dict.fromkeys(p[0] for p in pairs if p[0] not in book))
        for i in range(0, len(need), 1000):
            chunk = ','.join(str(int(c)) for c in need[i:i + 1000])
            for r in self._t.execute(f"SELECT {who} FROM delta.gold_db.dim_customer WHERE customer_id IN ({chunk})"):
                book[str(r['cid'])] = r
        relatives = []
        for cust, rel, link in pairs:
            r = book.get(cust)
            if r is None or staff(r):
                continue
            relatives.append({**ident(r), 'relative_id': rel,
                              'relative_name': self._clean(born[rel].get('full_name')),
                              'relative_dob': born[rel].get('dob'), 'link': link})
        customers = [{**ident(r), 'dob': r.get('dob')} for r in born.values()]
        ids = list(dict.fromkeys([c['cust_id'] for c in customers] + [r['cust_id'] for r in relatives]))
        rm = self._current_rm_chunked(ids)
        for cid in ids:                              # else the account-opening officer, as the alerts do
            if (rm.get(cid) or {}).get('code'):
                continue
            r = book.get(cid) or {}
            code = self._officer_id(r.get('created_emp_id'))
            if code:
                rm[cid] = {'code': code, 'name': self._officer_name(r.get('created_emp_name'))}
        return {'customers': customers, 'relatives': relatives, 'rm': rm}

    def _current_rm_chunked(self, ids, size: int = 2000):
        out = {}
        uniq = list(dict.fromkeys(str(i) for i in ids if i))
        for i in range(0, len(uniq), size):
            out.update(self.get_current_rm(uniq[i:i + size]) or {})
        return out
