"""The warehouse gateway — Customer 360's semantic data-access boundary.

Rather than sprinkling SQL through views, every query the app needs is a named
method here. Two implementations satisfy this interface:

* ``MockWarehouse``  — seeded, in-process preview data (default).
* ``TrinoWarehouse`` — the real repositories; each method holds the documented
  SQL against the verified tables from architecture §7A, executed through the
  injected ``TrinoConnector``. Not run until credentials land.

Swapping between them is the whole point of the seam: services and API never know
which one they hold, so wiring live data touches zero frontend code and no service
logic. Records are plain dicts (already snake_cased / normalised) so the naming
inconsistency across the estate — ``CUST_ID`` / ``cust_cif`` / ``customer_id`` —
is absorbed here and never leaks to the client.
"""
from __future__ import annotations

import abc
from datetime import date
from typing import Any

from .periods import ResolvedPeriod


class WarehouseGateway(abc.ABC):
    # --- anchors ---------------------------------------------------------
    @abc.abstractmethod
    def as_of_date(self) -> date:
        """Last closed business date (``bank_parameters.PREV_TRX_DATE``)."""

    # --- identity & scope ------------------------------------------------
    @abc.abstractmethod
    def get_customer(self, cust_id: str) -> dict[str, Any] | None:
        """Identity + allocation + risk/KYC placeholders for one customer. Every record
        carries ``is_staff`` — True when the customer is an HF employee (see
        ``rbac/staff.py``); the query layer hides those from non-admins."""

    @abc.abstractmethod
    def search_customers(
        self, query: str, *, sales_codes: list[str] | None, limit: int = 25,
        include_staff: bool = True,
    ) -> list[dict[str, Any]]:
        """Customer table bridge into Level 2, RBAC-scoped by ``sales_codes``. When
        ``include_staff`` is False, HF-staff customers are excluded (admin-only)."""

    @abc.abstractmethod
    def list_customers(
        self, *, sales_codes: list[str] | None, include_staff: bool = True
    ) -> list[dict[str, Any]]:
        """All customers visible to the caller — feeds the cross-sell worklist. Excludes
        HF-staff customers unless ``include_staff`` is True. Rows carry ``is_staff``."""

    # --- core-banking holdings & value ----------------------------------
    @abc.abstractmethod
    def get_product_holdings(self, cust_id: str) -> dict[str, Any]:
        """Per-product boolean flags + product_map (rec-engine gap input)."""

    @abc.abstractmethod
    def get_relationship_value(self, cust_id: str) -> dict[str, Any]:
        """Snapshot deposits / loans / revenue / relationship value."""

    @abc.abstractmethod
    def get_deposit_accounts(self, cust_id: str) -> list[dict[str, Any]]:
        ...

    @abc.abstractmethod
    def get_loan_accounts(self, cust_id: str) -> list[dict[str, Any]]:
        ...

    # --- time series (long-format; unpivoted server-side) ---------------
    @abc.abstractmethod
    def deposit_loan_series(self, cust_id: str, period: ResolvedPeriod) -> dict[str, list[dict]]:
        """Deposit & loan balance over the period → {'deposits': [...], 'loans': [...]}"""

    @abc.abstractmethod
    def disbursement_vs_balance_series(self, cust_id: str, period: ResolvedPeriod) -> dict[str, list[dict]]:
        ...

    @abc.abstractmethod
    def transaction_series(self, cust_id: str, period: ResolvedPeriod) -> list[dict[str, Any]]:
        ...

    @abc.abstractmethod
    def channel_usage(self, cust_id: str, period: ResolvedPeriod) -> list[dict[str, Any]]:
        ...

    @abc.abstractmethod
    def recent_transactions(self, cust_id: str, *, period: ResolvedPeriod | None = None,
                            limit: int = 8, lookback_months: int = 24,
                            engagement_only: bool = False) -> list[dict[str, Any]]:
        """Latest customer-facing transactions — a wide lookback so a customer's most
        recent activity always loads even if it was months ago (never a blank feed).
        ``lookback_months`` may be reduced for a light activity probe."""

    # --- whole-book portfolio (real aggregates, no sampling) ------------
    @abc.abstractmethod
    def portfolio_whole_book(self, period: ResolvedPeriod) -> dict[str, Any] | None:
        """Real whole-book Level-1 aggregates (headline totals, segment mix, risk
        distribution, book & segment trends, top movers) — no sampling. Returns None
        when a whole-book scan isn't available (mock mode) so the caller falls back to
        the bounded-sample path."""

    # --- portfolio trends (real month-end history where available) ------
    @abc.abstractmethod
    def portfolio_trends(self, customers: list[dict[str, Any]], period: ResolvedPeriod) -> dict[str, Any] | None:
        """Real book / segment / movers history for the given sample, from month-end
        (EOM) snapshots. Returns None when a real series can't be built (e.g. mock
        mode) so the caller falls back to its simulated preview. Shape:
        ``{'book': {'deposits':[...], 'loans':[...]}, 'segments': [names],
           'segments_data': [{period, <seg>:v, …}], 'movers': [ {…} ]}``."""

    # --- derived risk / KYC ---------------------------------------------
    @abc.abstractmethod
    def get_risk_profile(self, cust_id: str) -> dict[str, Any] | None:
        """Derived KYC + operational risk for one customer, computed from held
        identity attributes and loan performance (see ``c360.risk``). Shape:
        ``{'kyc': {status, score, checks, note}, 'risk': {class, score, factors, note}}``.
        Returns None for an unknown customer."""

    # --- benchmark (rule C) ---------------------------------------------
    @abc.abstractmethod
    def segment_product_benchmark(self, segment: str) -> float:
        """Average number of products held by customers in this segment."""

    # --- non-core domains (preview until pipelines land) ----------------
    # Verified source systems exist (Kocela MySQL, the property register CRM, insurance_policies)
    # but aren't yet piped into the warehouse, so the mock returns preview data
    # and the live gateway raises until the pipeline is built. Each returns None
    # when the customer has no holding in that domain (→ honest empty state).
    @abc.abstractmethod
    def get_whizz(self, cust_id: str, period: ResolvedPeriod) -> dict[str, Any] | None:
        ...

    @abc.abstractmethod
    def get_properties(self, cust_id: str) -> dict[str, Any] | None:
        ...

    @abc.abstractmethod
    def get_bancassurance(self, cust_id: str, period: ResolvedPeriod) -> dict[str, Any] | None:
        ...

    # --- external credit bureau (TransUnion CRB scorecard) --------------------
    # Default: no bureau record. A live gateway overrides this to return the customer's
    # LATEST deduped bureau record (matched by national ID) from the TransUnion
    # scorecard table — a point-in-time pull, so callers surface the pull date and never
    # present it as live. Returns None when the customer has no bureau record at all;
    # returns a record with ``no_hit=True`` when they are on the bureau but have no
    # scoreable history (a real 'thin file' answer). See c360/credit_bureau.py.
    def get_credit_bureau(self, cust_id: str) -> dict[str, Any] | None:
        return None

    # --- subsidiary CRM (property sales leads / insurance CRM) ----------------
    # Default: nothing. Live gateways override these. Property leads (the property register) are matched
    # by PHONE (the only bridge the lead export carries) — fuzzy, and only for the
    # minority of leads whose phone is a bank customer's. Insurance CRM (HFBI) is the
    # customer record, bridged cleanly by national ID (the HFBI *leads* table is empty).
    # Each returns None when the customer has no matching CRM record. See c360/crm.py.
    def get_property_leads(self, cust_id: str) -> dict[str, Any] | None:
        return None

    def get_insurance_crm(self, cust_id: str) -> dict[str, Any] | None:
        return None

    # --- lending health (delinquency + collateral) ----------------------------
    # Default: nothing. Live gateways override this to return {'delinquency':…,
    # 'collateral':…} — the bank's NPL/watch classification + IFRS impairment, and the
    # collateral types securing the customer's lending. None when neither applies.
    # See c360/lending.py. Display-only; does NOT feed the risk gate (that's the
    # deliberate 'critical' step, kept separate).
    def get_lending_health(self, cust_id: str) -> dict[str, Any] | None:
        return None

    # --- retention / silent-attrition early warning (optional capability) -----
    # Default: not computed. A gateway that holds a deposit-balance history overrides
    # this to return {'flag','trend_pct','note','from','to'} (see c360/retention.py).
    def get_retention_signal(self, cust_id: str) -> dict[str, Any] | None:
        return None

    # --- last customer-facing transaction (optional capability) ---------------
    # Default: not computed. A live gateway overrides this to return the customer's most
    # recent customer-facing transaction date (all-time), so an 'Active' account that
    # hasn't really transacted in years is exposed. A potentially slow probe — kept off
    # the header's hot path and served by its own endpoint. Returns None when unknown.
    def last_transaction_date(self, cust_id: str) -> date | None:
        return None

    # --- linked parties / same-person records (optional capability) -----------
    # Default: not computed. A live gateway overrides this to return
    # {'basis','primary_value','members':[...]} — customer records sharing this
    # customer's national ID (see the trino gateway).
    def get_linked_parties(self, cust_id: str) -> dict[str, Any] | None:
        return None

    # --- related parties (optional capability) --------------------------------
    # Default: not computed. The live gateway overrides this to read the curated
    # Postgres `public.relationship` table — a genuine related-party register
    # (DIRECTOR / SIGNATORY / GUARANTOR / PARENT_CHILD …) linking two DIFFERENT
    # customers, which the lakehouse has no equivalent for. Returns
    # {'count', 'members': [...]} or None.
    def get_related_parties(self, cust_id: str) -> dict[str, Any] | None:
        return None

    # --- the property register property clients (optional capability) --------------------------
    # The group's property arm keeps its own client register, and most of its buyers
    # never opened a bank account - so they are absent from dim_customer and, until
    # now, from Customer 360 entirely. These three read that register directly. A
    # gateway without it simply has no property-client universe: the list is empty,
    # no client resolves, and the page says so. See c360/property_register.py.
    def search_property_clients(self, query: str, *, limit: int = 50,
                                unbanked_only: bool = False) -> list[dict[str, Any]]:
        return []

    def get_property_client(self, client_id: int) -> dict[str, Any] | None:
        return None

    # --- live loan classification (optional capability) ----------------------
    # Where a customer's lending actually stands at the latest close, read from the
    # daily loan book rather than a periodic upload. {cust_id: {...}} for customers
    # with live lending; a customer absent from the result has none, which is NOT the
    # same as performing. Default: unknown, and callers fall back to whatever flag
    # they have while labelling it unverified.
    def live_loan_standing(self, cust_ids) -> dict[int, dict[str, Any]]:
        return {}

    # {'total', 'banked', 'unbanked', 'units'} - the real counts behind the coverage
    # line on the list page, or None when the register is unavailable.
    def property_client_coverage(self) -> dict[str, Any] | None:
        return None

    # --- insurance clients (optional capability) ------------------------------
    # The insurance arm's own client register, plus the clients who appear only in
    # its premium receipts. Same argument as the property register: the group has a
    # relationship with these people and the bank's customer master does not know
    # them. See c360/insurance_register.py.
    def search_insurance_clients(self, query: str, *, limit: int = 50,
                                 unbanked_only: bool = False) -> list[dict[str, Any]]:
        return []

    def get_insurance_client(self, key: str) -> dict[str, Any] | None:
        return None

    def insurance_client_coverage(self) -> dict[str, Any] | None:
        return None

    # --- current RM allocation (optional capability) --------------------------
    # Default: none known (callers keep the account-opening officer). The live gateway
    # overrides this to read the CURRENT customer→RM allocation from the curated
    # Postgres (retail_allocated_portfolio), returning {cust_id: {'name','code'}}.
    def get_current_rm(self, cust_ids) -> dict[str, dict[str, Any]]:
        return {}

    # --- profitability / AUM (optional capability) ----------------------------
    # Default: not available (callers badge AUM/profitability 'not sourced'). The live
    # gateway overrides this to read AUM + net contribution + NPL from the curated
    # Postgres (customer_allocation_base): {'aum','contribution','npl','main_segment','prev_rm'}.
    def get_profitability(self, cust_id) -> dict[str, Any] | None:
        return None

    # --- RM book summary (optional capability) --------------------------------
    # Default: not available. The live gateway overrides this to roll up an RM's book
    # (or the whole book) from the curated Postgres customer_allocation_base.
    def get_book_summary(self, sales_code: str | None) -> dict[str, Any] | None:
        return None

    # --- customer insights (optional capabilities; live gateway overrides) ----
    # Each returns None when the source is not available to this gateway, which the
    # insights service reports as "not available" - never as an empty holding.
    def get_product_mix(self, cust_id) -> dict[str, Any] | None:
        """Accounts held grouped by the official product tree (c360/products.py)."""
        return None

    def get_facilities(self, cust_id) -> dict[str, Any] | None:
        """Sanctioned facilities vs outstanding + mobile-loan history (c360/facilities.py)."""
        return None

    def get_activity(self, cust_id) -> dict[str, Any] | None:
        """90-day transaction activity by purpose (c360/activity.py)."""
        return None

    def get_customer_profile(self, cust_id) -> dict[str, Any] | None:
        """AML risk, income band, profession … + cards (c360/customer_profile.py)."""
        return None

    def has_active_card(self, cust_id) -> bool | None:
        return None

    def get_revenue(self, cust_id) -> dict[str, Any] | None:
        """Monthly revenue earned from the customer this year."""
        return None

    def activity_prospects(self, limit_per_rule: int = 40) -> dict[str, Any] | None:
        """Whole-book activity cross-sell call list, or None when unavailable."""
        return None

    def get_cash_flow(self, cust_id, months: int = 12) -> dict[str, Any] | None:
        """Money in / out by month and source (c360/cashflow.py)."""
        return None

    def get_loan_details(self, cust_id) -> dict[str, Any] | None:
        """Instalments, arrears, maturity and standing-order payment per live loan."""
        return None

    def get_repayment_history(self, cust_id, months: int = 12) -> dict[str, Any] | None:
        """How each loan was repaid over the window (c360/repayment.py)."""
        return None

    def get_digital_loans(self, cust_id) -> dict[str, Any] | None:
        """Every Whizz / digital loan, all programmes (c360/digital_loans.py)."""
        return None

    def get_alert_feed(self) -> dict[str, Any] | None:
        """Book-wide rows for the RM alerts (c360/alerts.py); None when not wired."""
        return None

    def get_birthday_feed(self, today) -> dict[str, Any] | None:
        """Book-wide upcoming birthdays, customers and their customer relatives
        (c360/birthdays.py); None when not wired."""
        return None

    def get_timeline(self, cust_id) -> dict[str, Any] | None:
        """The relationship over time (c360/timeline.py)."""
        return None

    def get_peer_position(self, cust_id, segment) -> dict[str, Any] | None:
        """The customer against their segment (c360/peers.py)."""
        return None

    def get_statement(self, cust_id, start, end, limit: int = 500) -> dict[str, Any] | None:
        """Every money movement in a date range, with totals over the whole range."""
        return None

    def td_maturities(self, days: int = 30, limit: int = 300) -> dict[str, Any] | None:
        """Fixed and call deposits maturing soon, whole book."""
        return None

    # --- data-health report (admin panel; live gateways override) -------------
    def health_report(self, deadline_s: float | None = None) -> dict[str, Any]:
        return {'data_mode': 'mock', 'freshness': None, 'checks': [],
                'note': 'Preview (mock) data — connect the live warehouse '
                        '(C360_DATA_MODE=live) to see source health.'}
