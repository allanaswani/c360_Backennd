"""API views — the thin HTTP surface over the services and engine.

Every view resolves the caller's scope first (RBAC at the query layer), then reads
through the gateway. No business logic here; views orchestrate and serialise.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from ..rbac.scoping import customer_visible, resolve_scope, staff_hidden
from ..recommendations.engine import recommend_for_customer, worklist_across_customers
from ..services.customer import (build_customer_header, build_linked_parties,
                                 build_related_parties, build_value_summary,
                                 relationship_summary)
from ..services.domains import DOMAIN_BUILDERS
from ..services.hfcb import build_hfcb_domain
from ..services.overview import build_customer_overview
from ..services.portfolio import build_portfolio_overview
from ..services import alerts as alerts_service
from ..services import birthdays as birthdays_service
from .. import birthdays as birthdays_rules
from ..services import (portfolio_cache, tabcache, property_clients as pc_service,
                        insurance_clients as ic_service)
from .. import property_register as prop_reg
from .. import brand
from .. import assistant
from ..warehouse.factory import data_mode, get_gateway
from ..warehouse.periods import PRESETS, resolve_period

logger = logging.getLogger(__name__)

def _period_from_request(request: Request, gateway):
    return resolve_period(
        request.query_params.get('period'),
        as_of=gateway.as_of_date(),
        start=request.query_params.get('start'),
        end=request.query_params.get('end'),
    )


def _not_found():
    return Response({'error': {'status': 404, 'detail': 'Customer not found.'}},
                    status=status.HTTP_404_NOT_FOUND)


def _resolve_or_hide(gateway, scope, cust_id):
    """Fetch a customer, treating out-of-reach records as not-found. Returns the raw
    record, or a 404 Response when the customer is unknown OR is an HF-staff account the
    caller may not see. Staff records return 404 (not 403) so their existence is never
    confirmed to a non-admin snooping by id."""
    # One customer open calls five endpoints at once and each resolved the customer
    # again: five identical customer-master reads, 7-13 s each on a busy warehouse
    # (2026-11-16). Kept with the tab payloads (same day, same 30 minutes); the
    # access checks below still run on every request. A copy, so no caller edits
    # the shared record.
    import copy
    raw = tabcache.get_or_build(tabcache.key('raw', cust_id, gateway.as_of_date()),
                                lambda: gateway.get_customer(cust_id))
    raw = copy.deepcopy(raw)
    if raw is None or staff_hidden(scope, raw):
        return None, _not_found()
    return raw, None


#: Longest the bootstrap call waits on any one warehouse read.
META_WAIT_S = 4.0


class MetaView(APIView):
    """Bootstrap payload — data mode, as-of date, presets, resolved scope.
    Stays open (the sign-in screen reads it before a session exists)."""

    permission_classes = [AllowAny]

    def get(self, request: Request):
        gateway = get_gateway()
        scope = resolve_scope(request)
        # Every page's top bar waits on this call, so it must answer in seconds even
        # when the warehouse is congested (2026-12-03: the nav links and the data pill
        # vanished while freshness reads queued behind the overnight loads). Each
        # warehouse read is time-boxed; a slow one is left out, never waited on.
        from concurrent.futures import TimeoutError as _Timeout
        from datetime import date as _date, timedelta as _td
        from ..services.parallel import POOL
        fresh = getattr(gateway, 'source_freshness', None)
        as_of_f = POOL.submit(gateway.as_of_date)
        fresh_f = POOL.submit(fresh) if fresh else None
        try:
            as_of = as_of_f.result(timeout=META_WAIT_S)
        except (_Timeout, Exception):
            as_of = getattr(gateway, '_as_of', None) or (_date.today() - _td(days=1))
        try:
            freshness = fresh_f.result(timeout=META_WAIT_S) if fresh_f else None
        except (_Timeout, Exception):
            freshness = None
        from .. import deployment
        return Response({
            'data_mode': data_mode(),
            'as_of': as_of.isoformat(),
            'freshness': freshness,
            # Which code is answering: lets the portfolio's service probe (and anyone
            # with curl) see that a server is still running an old backend.
            'build': deployment.build_info(),
            'period_presets': list(PRESETS),
            'scope': {
                'role': scope.role,
                'whole_book': scope.is_whole_book,
                'can_view_portfolio': scope.can_view_portfolio(),
            },
            'provenance_legend': {
                'live': 'Live data, from queries running today.',
                'preview': 'Preview data, simulated until the source series is built.',
                'to_source': 'Not yet sourced, pending a warehouse feed.',
            },
        })


class CustomerListView(APIView):
    """Searchable, scoped customer table — the bridge into Level 2."""

    def get(self, request: Request):
        gateway = get_gateway()
        scope = resolve_scope(request)
        rows = gateway.search_customers(
            request.query_params.get('q', ''),
            sales_codes=scope.sales_codes,
            limit=int(request.query_params.get('limit', 25)),
            include_staff=scope.is_superuser,   # staff customers are superuser-only
        )
        return Response({'count': len(rows), 'results': rows})


class InsuranceClientListView(APIView):
    """The insurance arm's client register, plus the clients who appear only in its
    premium receipts.

    Separate from /customers/ for the same reason /property-clients/ is: a different
    universe, most of whom hold no bank record. See c360/insurance_register.py.
    """

    def get(self, request: Request):
        gateway = get_gateway()
        scope = resolve_scope(request)
        if not ic_service.visible_to(scope):
            return Response(
                {'error': {'status': 403, 'detail': 'The insurance-client register is '
                                                    'available to the management and '
                                                    'insurance views.'}},
                status=status.HTTP_403_FORBIDDEN)
        unbanked = (request.query_params.get('unbanked') or '').strip().lower() in ('1', 'true', 'yes')
        return Response(ic_service.build_list(
            gateway, scope,
            query=request.query_params.get('q', ''),
            limit=min(int(request.query_params.get('limit', 50)), 200),
            unbanked_only=unbanked,
        ))


class PropertyClientListView(APIView):
    """The property-client register - the group's property buyers.

    Separate from /customers/ because it is a separate universe: these people are in
    the property register's register, not the bank's customer master, and most of them hold no bank
    record at all. See c360/property_register.py for why they were invisible until now.
    """

    def get(self, request: Request):
        gateway = get_gateway()
        scope = resolve_scope(request)
        if not pc_service.visible_to(scope):
            return Response(
                {'error': {'status': 403, 'detail': 'The property-client register is '
                                                    f'available to the management and '
                                                    f'{brand.PROPERTY} views.'}},
                status=status.HTTP_403_FORBIDDEN)
        unbanked = (request.query_params.get('unbanked') or '').strip().lower() in ('1', 'true', 'yes')
        return Response(pc_service.build_list(
            gateway, scope,
            query=request.query_params.get('q', ''),
            limit=min(int(request.query_params.get('limit', 50)), 200),
            unbanked_only=unbanked,
        ))


class _PartialDetail(Exception):
    """Carries a customer payload that is missing a part, past the tab cache."""

    def __init__(self, payload: dict):
        super().__init__('partial customer detail')
        self.payload = payload


class CustomerDetailView(APIView):
    """Level 2 landing payload — header + cross-domain value summary."""

    def get(self, request: Request, cust_id: str):
        gateway = get_gateway()
        scope = resolve_scope(request)
        raw, hidden = _resolve_or_hide(gateway, scope, cust_id)
        if hidden:
            return hidden
        if not customer_visible(scope, raw):
            # A property client is in NOBODY's book, so "outside your book" would be
            # a misleading reason to refuse it - it implies another RM holds it.
            if raw.get('property_client'):
                detail = (f'Not allocated to a book. Property clients are visible to '
                          f'the management and {brand.PROPERTY} views.')
            elif raw.get('insurance'):
                detail = ('Not allocated to a book. Insurance clients are visible to '
                          'the management and insurance views.')
            else:
                detail = 'Outside your book.'
            return Response({'error': {'status': 403, 'detail': detail}},
                            status=status.HTTP_403_FORBIDDEN)
        def build():
            header = build_customer_header(gateway, cust_id, raw)
            if header is None:
                return None
            try:
                value_summary = build_value_summary(gateway, cust_id)
            except Exception as exc:                                  # noqa: BLE001
                # A congested warehouse times this read out (EXCEEDED_TIME_LIMIT,
                # 10-12 Nov 2026) and the whole page used to fail with a 500. The
                # header already answered, so show it and mark the value missing.
                # Not cached: the next open tries again.
                logger.warning('value summary for %s failed: %s', cust_id, exc)
                header['summary'] = None
                raise _PartialDetail({'header': header, 'value_summary': None,
                                      'unavailable': ['value_summary']})
            # One plain-language line for the top of the page — composed from the facts
            # already assembled above, so it's testable and never invents a figure.
            header['summary'] = relationship_summary(header, value_summary)
            return {'header': header, 'value_summary': value_summary}

        try:
            payload = tabcache.get_or_build(tabcache.key('detail', cust_id, gateway.as_of_date()), build)
        except _PartialDetail as partial:
            return Response(partial.payload)
        if payload is None:
            return _not_found()
        return Response(payload)


class LinkedPartiesView(APIView):
    """Same-person linked records (shared national ID), scoped to what the caller may
    see. Returns 404 for an unknown/staff-hidden primary; an empty body when nothing
    linked is visible."""

    def get(self, request: Request, cust_id: str):
        gateway = get_gateway()
        scope = resolve_scope(request)
        raw, hidden = _resolve_or_hide(gateway, scope, cust_id)
        if hidden:
            return hidden
        if not customer_visible(scope, raw):
            return Response({'error': {'status': 403, 'detail': 'Outside your book.'}},
                            status=status.HTTP_403_FORBIDDEN)
        linked = build_linked_parties(gateway, scope, cust_id)
        # The related-party register rides along on the same call: both answer
        # "who else is connected to this customer", the page shows them together,
        # and a second round trip for a rail panel is not worth it.
        related = build_related_parties(gateway, scope, cust_id)
        return Response({
            **(linked or {'count': 0, 'members': []}),
            'related': related,
        })


class CustomerLastTransactionView(APIView):
    """When the account LAST actually transacted (customer-facing), all-time. Its own
    endpoint because the probe can be slow for a long-dormant customer, so it must not
    block the header. Scoped + staff-sieved like every other customer read. Returns a
    provenance-stamped metric: an ISO date, or null when nothing customer-facing is on
    record — genuinely 'none', not 'unsourced'."""

    def get(self, request: Request, cust_id: str):
        from ..warehouse.provenance import live
        gateway = get_gateway()
        scope = resolve_scope(request)
        raw, hidden = _resolve_or_hide(gateway, scope, cust_id)
        if hidden:
            return hidden
        if not customer_visible(scope, raw):
            return Response({'error': {'status': 403, 'detail': 'Outside your book.'}},
                            status=status.HTTP_403_FORBIDDEN)
        d = tabcache.get_or_build(tabcache.key('last_txn', cust_id, gateway.as_of_date()),
                                  lambda: gateway.last_transaction_date(cust_id) or '')
        iso = d.isoformat() if hasattr(d, 'isoformat') else (str(d)[:10] if d else None)
        return Response({
            'last_transaction': live(
                iso, unit='date',
                note=(None if iso else 'No customer-facing transaction found on record (looked back ~12 years).'),
            ).to_dict(),
        })


class CustomerOverviewView(APIView):
    """Level 2 — cross-domain overview (value-by-domain, relationship trend)."""

    def get(self, request: Request, cust_id: str):
        gateway = get_gateway()
        scope = resolve_scope(request)
        raw, hidden = _resolve_or_hide(gateway, scope, cust_id)
        if hidden:
            return hidden
        if not customer_visible(scope, raw):
            return Response({'error': {'status': 403, 'detail': 'Outside your book.'}},
                            status=status.HTTP_403_FORBIDDEN)
        period = _period_from_request(request, gateway)
        return Response(tabcache.get_or_build(
            tabcache.key('overview', cust_id, gateway.as_of_date(), period),
            lambda: build_customer_overview(gateway, cust_id, period, raw)))


class HFCBDomainView(APIView):
    """Level 3 — HFCB core-banking domain, period-filtered."""

    def get(self, request: Request, cust_id: str):
        gateway = get_gateway()
        scope = resolve_scope(request)
        raw, hidden = _resolve_or_hide(gateway, scope, cust_id)
        if hidden:
            return hidden
        if not customer_visible(scope, raw):
            return Response({'error': {'status': 403, 'detail': 'Outside your book.'}},
                            status=status.HTTP_403_FORBIDDEN)
        period = _period_from_request(request, gateway)
        return Response(tabcache.get_or_build(
            tabcache.key('hfcb', cust_id, gateway.as_of_date(), period),
            lambda: build_hfcb_domain(gateway, cust_id, period, raw)))


class DomainView(APIView):
    """Level 3 — a non-core domain (whizz / properties / bancassurance), period-filtered."""

    def get(self, request: Request, cust_id: str, domain: str):
        builder = DOMAIN_BUILDERS.get(domain)
        if builder is None:
            return Response({'error': {'status': 404, 'detail': f'Unknown domain: {domain}'}},
                            status=status.HTTP_404_NOT_FOUND)
        gateway = get_gateway()
        scope = resolve_scope(request)
        raw, hidden = _resolve_or_hide(gateway, scope, cust_id)
        if hidden:
            return hidden
        if not customer_visible(scope, raw):
            return Response({'error': {'status': 403, 'detail': 'Outside your book.'}},
                            status=status.HTTP_403_FORBIDDEN)
        period = _period_from_request(request, gateway)
        payload = tabcache.get_or_build(
            tabcache.key(f'domain:{domain}', cust_id, gateway.as_of_date(), period),
            lambda: builder(gateway, cust_id, period))
        return Response(payload)


class CustomerInsightsView(APIView):
    """What the customer holds (by the official product tree), owes against sanctioned
    limits, earns the bank, and does - plus the opportunities their transactions point
    to. Each block carries its own status (live / none / unavailable) so one slow or
    empty source never blanks the others. See services/insights.py."""

    def get(self, request: Request, cust_id: str):
        from ..services.insights import build_customer_insights
        gateway = get_gateway()
        scope = resolve_scope(request)
        raw, hidden = _resolve_or_hide(gateway, scope, cust_id)
        if hidden:
            return hidden
        if not customer_visible(scope, raw):
            return Response({'error': {'status': 403, 'detail': 'Outside your book.'}},
                            status=status.HTTP_403_FORBIDDEN)
        return Response(build_customer_insights(gateway, cust_id, raw))


class CustomerRelationshipView(APIView):
    """Overview-tab relationship view: timeline of the relationship and the customer
    against their segment peers. See services/relationship.py."""

    def get(self, request: Request, cust_id: str):
        from ..services.relationship import build_relationship
        gateway = get_gateway()
        scope = resolve_scope(request)
        raw, hidden = _resolve_or_hide(gateway, scope, cust_id)
        if hidden:
            return hidden
        if not customer_visible(scope, raw):
            return Response({'error': {'status': 403, 'detail': 'Outside your book.'}},
                            status=status.HTTP_403_FORBIDDEN)
        return Response(tabcache.get_or_build(
            tabcache.key('relationship', cust_id, gateway.as_of_date()),
            lambda: build_relationship(gateway, cust_id, raw)))


class CustomerStatementView(APIView):
    """Every money movement in a date range (default: the last 90 days to the newest
    posting), with totals in and out over the whole range. ?from=&to=&limit= (max 366
    days, 2000 rows)."""

    def get(self, request: Request, cust_id: str):
        from datetime import date as _date
        gateway = get_gateway()
        scope = resolve_scope(request)
        raw, hidden = _resolve_or_hide(gateway, scope, cust_id)
        if hidden:
            return hidden
        if not customer_visible(scope, raw):
            return Response({'error': {'status': 403, 'detail': 'Outside your book.'}},
                            status=status.HTTP_403_FORBIDDEN)
        ledger = getattr(gateway, 'ledger_as_of', gateway.as_of_date)()
        try:
            end = _date.fromisoformat(request.query_params.get('to') or ledger.isoformat())
            start = _date.fromisoformat(request.query_params.get('from')
                                        or (end - timedelta(days=89)).isoformat())
            limit = max(1, min(2000, int(request.query_params.get('limit', 500))))
        except ValueError:
            return Response({'error': {'status': 400, 'detail': 'from / to must be YYYY-MM-DD.'}},
                            status=status.HTTP_400_BAD_REQUEST)
        if start > end:
            start, end = end, start
        if (end - start).days > 366:
            start = end - timedelta(days=366)
        try:
            out = gateway.get_statement(cust_id, start, end, limit)
        except Exception:
            return Response({'unavailable': True, 'rows': [],
                             'detail': 'The transaction ledger could not be read just now.'})
        return Response(out or {'rows': [], 'total_count': 0, 'total_in': 0, 'total_out': 0,
                                 'from': start.isoformat(), 'to': end.isoformat()})


class RecommendationsView(APIView):
    """Next Best Product — Level 2 per-customer panel."""

    def get(self, request: Request, cust_id: str):
        gateway = get_gateway()
        scope = resolve_scope(request)
        raw, hidden = _resolve_or_hide(gateway, scope, cust_id)
        if hidden:
            return hidden
        if not customer_visible(scope, raw):
            return Response({'error': {'status': 403, 'detail': 'Outside your book.'}},
                            status=status.HTTP_403_FORBIDDEN)
        limit = int(request.query_params.get('limit', 3))
        return Response(tabcache.get_or_build(
            tabcache.key(f'recs:{limit}', cust_id, gateway.as_of_date()),
            lambda: recommend_for_customer(gateway, cust_id, limit=limit, customer=raw).to_dict()))


class CustomerAskView(APIView):
    """Ask C360 (c360/assistant.py). GET says whether it is switched on; POST
    {question} answers from this customer's record. Same scope check as the 360."""

    def get(self, request: Request, cust_id: str):
        return Response({'enabled': assistant.enabled()})

    def post(self, request: Request, cust_id: str):
        if not assistant.enabled():
            return Response({'enabled': False, 'error': 'Ask C360 is not switched on for this bank yet.'})
        gateway = get_gateway()
        scope = resolve_scope(request)
        raw, hidden = _resolve_or_hide(gateway, scope, cust_id)
        if hidden:
            return hidden
        if not customer_visible(scope, raw):
            return Response({'error': {'status': 403, 'detail': 'Outside your book.'}},
                            status=status.HTTP_403_FORBIDDEN)
        from ..services.insights import build_customer_insights
        insights = build_customer_insights(gateway, cust_id, raw)
        out = assistant.ask(raw, insights, str((request.data or {}).get('question') or ''))
        return Response({'enabled': True, 'as_of': insights.get('as_of'), **out})


class CustomerPitchBriefView(APIView):
    """Pitch brief (c360/advisor.py): Claude orders this customer's recommendations,
    says why and how to open, from the same cached recommendations the panel shows.
    POST only - it runs when an RM asks. Same switch and scope check as Ask C360."""

    def post(self, request: Request, cust_id: str):
        from .. import advisor
        if not advisor.enabled():
            return Response({'enabled': False, 'error': 'The pitch brief is not switched on for this bank yet.'})
        gateway = get_gateway()
        scope = resolve_scope(request)
        raw, hidden = _resolve_or_hide(gateway, scope, cust_id)
        if hidden:
            return hidden
        if not customer_visible(scope, raw):
            return Response({'error': {'status': 403, 'detail': 'Outside your book.'}},
                            status=status.HTTP_403_FORBIDDEN)
        recs = tabcache.get_or_build(
            tabcache.key('recs:3', cust_id, gateway.as_of_date()),
            lambda: recommend_for_customer(gateway, cust_id, limit=3, customer=raw).to_dict())
        from ..services.insights import build_customer_insights
        insights = build_customer_insights(gateway, cust_id, raw)
        return Response({'enabled': True, **advisor.brief(raw, insights, recs)})


class PortfolioOverviewView(APIView):
    """Level 1 — portfolio overview. Served through the precompute cache so the
    whole-book aggregation never runs live on every request (architecture §6)."""

    def get(self, request: Request):
        gateway = get_gateway()
        scope = resolve_scope(request)
        if scope.role == 'rm' and not scope.sales_codes:
            return Response({'error': {'status': 403, 'detail': 'No book allocated to this user.'}},
                            status=status.HTTP_403_FORBIDDEN)
        period = _period_from_request(request, gateway)
        # Keyed by the warehouse date, so a new day's load is a new entry; within a day the
        # figures only move with RM re-allocations, so half an hour is fresh enough.
        key = (f'overview:{portfolio_cache.scope_key(scope.sales_codes)}:{period.token}:{period.start}:{period.end}:'
               f'{data_mode()}:{gateway.as_of_date().isoformat()}')
        payload, cache_meta = portfolio_cache.get_or_build(
            key, lambda: build_portfolio_overview(gateway, scope.sales_codes, period), ttl=1800
        )
        return Response({**payload, 'scope': {**payload['scope'], 'role': scope.role}, 'cache': cache_meta})


class WorklistView(APIView):
    """Level 1 cross-sell worklist — recommendation output ranked across the book."""

    def get(self, request: Request):
        gateway = get_gateway()
        scope = resolve_scope(request)
        # Whole-book portfolio access is tighter than a single 360.
        if not scope.can_view_portfolio() and scope.sales_codes is None:
            return Response({'error': {'status': 403, 'detail': 'Portfolio view requires management access.'}},
                            status=status.HTTP_403_FORBIDDEN)
        # Live mode re-queries per customer, so cap the pass to the top of the book;
        # cache it like the portfolio overview so it is computed once, not per request.
        # The worklist batches holdings + risk (a few queries for the whole roster),
        # so it no longer needs a tight per-customer cap; 60 gives a rich call list
        # while keeping the batch query sizes and the cached payload sensible.
        max_customers = 60 if data_mode() == 'live' else None
        # Staff customers are superuser-only, so the cache key is per-lens (superuser vs
        # not) to avoid a superuser's staff-inclusive worklist being served to a manager.
        key = (f'worklist:{portfolio_cache.scope_key(scope.sales_codes)}:{data_mode()}:{"s" if scope.is_superuser else "n"}:'
               f'{gateway.as_of_date().isoformat()}')
        rows = portfolio_cache.get_or_build(
            key,
            lambda: worklist_across_customers(
                gateway, sales_codes=scope.sales_codes, max_customers=max_customers,
                include_staff=scope.is_superuser),
            ttl=1800,
        )[0]
        return Response({'count': len(rows), 'results': rows})


class ActivityProspectsView(APIView):
    """Level 1 activity cross-sell call list - customers across the whole book whose
    last 90 days of transactions point to a product they do not hold, with the evidence.
    Whole-book, so management only (an RM sees the same opportunities per customer on
    the customer page). Cached for six hours: it scans 90 days of the ledger."""

    def get(self, request: Request):
        scope = resolve_scope(request)
        if not scope.can_view_portfolio():
            return Response({'error': {'status': 403, 'detail': 'The activity call list requires management access.'}},
                            status=status.HTTP_403_FORBIDDEN)
        gateway = get_gateway()
        key = f'activity-prospects:{data_mode()}:{gateway.as_of_date().isoformat()}'
        try:
            # A failed scan raises out of get_or_build before anything is stored, so the
            # next request retries rather than serving a cached failure for six hours.
            payload, cache_meta = portfolio_cache.get_or_build(
                key, lambda: gateway.activity_prospects() or {'rules': [], 'results': [], 'unavailable': True},
                ttl=6 * 3600)
        except Exception:                                   # noqa: BLE001
            return Response({'rules': [], 'results': [], 'unavailable': True,
                             'detail': 'The transaction ledger could not be read just now. Try again shortly.'})
        return Response({**payload, 'cache': cache_meta})


class MaturitiesView(APIView):
    """Fixed and call deposits maturing in the next ?days (default 30, max 90), whole
    book - the retention call list. Management only; cached six hours."""

    def get(self, request: Request):
        scope = resolve_scope(request)
        if not scope.can_view_portfolio():
            return Response({'error': {'status': 403, 'detail': 'The maturity list requires management access.'}},
                            status=status.HTTP_403_FORBIDDEN)
        try:
            days = max(1, min(90, int(request.query_params.get('days', 30))))
        except ValueError:
            days = 30
        gateway = get_gateway()
        key = f'maturities:{data_mode()}:{gateway.as_of_date().isoformat()}:{days}'
        try:
            payload, cache_meta = portfolio_cache.get_or_build(
                key, lambda: gateway.td_maturities(days) or {'results': [], 'unavailable': True},
                ttl=6 * 3600)
        except Exception:                                   # noqa: BLE001
            return Response({'results': [], 'unavailable': True,
                             'detail': 'The deposit book could not be read just now.'})
        return Response({**payload, 'cache': cache_meta})


class AlertsView(APIView):
    """New arrears, sharp deposit falls and maturities in the caller's own book, the
    same lens as My book: the profile's sales code, or the whole book for management
    without one. (A signed-in RM can open any 360, so the view scope is not the book.)
    Read book-wide once an hour; see c360/alerts.py."""

    def get(self, request: Request):
        scope = resolve_scope(request)
        sales_code = _acting_sales_code(request)
        whole = scope.can_view_portfolio() and not sales_code
        if not whole and not sales_code:
            return Response({'available': False,
                             'detail': 'No sales code on your profile yet. Ask an admin to set one so your alerts can load.'})
        codes = None if whole else [c.strip() for c in sales_code.split(',') if c.strip()]
        try:
            payload, cache_meta = alerts_service.book_alerts(get_gateway())
        except Exception:                                   # noqa: BLE001
            return Response({'available': False,
                             'detail': 'The loan and deposit books could not be read just now. Try again shortly.'})
        return Response({**alerts_service.in_book(payload, codes), 'cache': cache_meta})


class BirthdaysView(APIView):
    """Upcoming birthdays in the caller's own book: customers, and relatives who are
    themselves customers (gold_db.relationship). Same lens as the alerts. ?days=1..14,
    default 14. Read book-wide once an hour; see c360/birthdays.py."""

    def get(self, request: Request):
        scope = resolve_scope(request)
        sales_code = _acting_sales_code(request)
        whole = scope.can_view_portfolio() and not sales_code
        if not whole and not sales_code:
            return Response({'available': False,
                             'detail': 'No sales code on your profile yet. Ask an admin to set one so your birthdays can load.'})
        codes = None if whole else [c.strip() for c in sales_code.split(',') if c.strip()]
        try:
            days = max(0, min(birthdays_rules.WINDOW_DAYS, int(request.query_params.get('days', birthdays_rules.WINDOW_DAYS))))
        except (TypeError, ValueError):
            days = birthdays_rules.WINDOW_DAYS
        try:
            payload, cache_meta = birthdays_service.book_birthdays(get_gateway())
        except Exception:                                   # noqa: BLE001
            logger.warning('birthdays feed failed', exc_info=True)
            return Response({'available': False,
                             'detail': 'Customer birthdays could not be read just now. Try again shortly.'})
        return Response({**birthdays_service.in_book(payload, codes, days), 'cache': cache_meta})


def _acting_sales_code(request) -> str | None:
    """The signed-in user's own sales code (their book). Falls back to the dev header
    used for header-driven RBAC when there's no authenticated profile."""
    user = getattr(request, 'user', None)
    if user is not None and getattr(user, 'is_authenticated', False):
        code = getattr(getattr(user, 'profile', None), 'sales_code', None)
        if code:
            return str(code)
    raw = request.headers.get('X-C360-Sales-Codes', '') or ''
    first = raw.split(',')[0].strip()
    return first or None


class BookSummaryView(APIView):
    """The caller's own book (or the whole book, for management) — headline totals,
    segment mix and top customers by AUM. Sourced from the reporting Postgres; returns
    an honest ``available: false`` when that feed isn't wired (mock / Postgres down)."""

    def get(self, request: Request):
        scope = resolve_scope(request)
        sales_code = _acting_sales_code(request)
        whole = scope.can_view_portfolio() and not sales_code
        if not whole and not sales_code:
            return Response({'available': False,
                             'detail': 'No sales code on your profile yet. Ask an admin to set one so your book can load.'})
        summary = get_gateway().get_book_summary(None if whole else sales_code)
        if not summary:
            return Response({'available': False,
                             'detail': 'Book analytics need the live reporting warehouse, which is not available in preview mode.'})
        return Response({'available': True, **summary})


_HEALTH_CAPTURE_MIN_GAP = timedelta(minutes=10)   # don't write a row on every refresh
_HEALTH_HISTORY_LIMIT = 60                        # points charted on the trend graphs


def _capture_health_snapshot(report: dict) -> None:
    """Store one health snapshot, throttled, so the admin page accrues a time series.
    Live mode only; never lets a persistence hiccup break the health view."""
    if report.get('data_mode') != 'live':
        return
    from ..models import HealthSnapshot
    try:
        last = HealthSnapshot.objects.first()   # newest (Meta ordering -captured_at)
        if last and (timezone.now() - last.captured_at) < _HEALTH_CAPTURE_MIN_GAP:
            return
        days = (report.get('freshness') or {}).get('days_behind')
        HealthSnapshot.objects.create(days_behind=days, payload=report)
    except Exception:
        pass


# A source whose row count falls by at least this fraction versus the previous snapshot
# is flagged — a partial or failed pipeline load, which zero-checks alone would miss.
_HEALTH_DROP_FRACTION = 0.30


def _last_snapshot_values() -> dict:
    """{check_key: value} from the most recent stored snapshot, for drop detection."""
    from ..models import HealthSnapshot
    try:
        last = HealthSnapshot.objects.first()   # newest (Meta ordering -captured_at)
    except Exception:
        return {}
    if not last:
        return {}
    return {c.get('key'): c.get('value') for c in (last.payload.get('checks') or [])}


def _annotate_drops(report: dict, prior: dict) -> None:
    """Compare each check's value to the previous snapshot; attach a delta and downgrade
    a healthy source to 'warn' when its row count has dropped sharply (a partial load)."""
    for c in report.get('checks') or []:
        # Only row counts can "drop". A Freshness value is days behind and a Service
        # value an error count (falling is good news); a Deployment value is a flag.
        if c.get('group') in ('Freshness', 'Deployment', 'Service'):
            continue
        prev, cur = prior.get(c.get('key')), c.get('value')
        if not isinstance(prev, (int, float)) or not isinstance(cur, (int, float)) or prev <= 0:
            continue
        change = (cur - prev) / prev
        c['delta_pct'] = round(change * 100, 1)
        if change <= -_HEALTH_DROP_FRACTION and c.get('status') == 'ok':
            c['status'] = 'warn'
            c['detail'] = f"{c.get('detail', '')}, down {abs(round(change * 100))}% from {int(prev):,}"


def _health_history() -> list[dict]:
    """Recent snapshots in chronological order, compacted for charting: freshness and,
    per source, its value / status / latency at each capture."""
    from ..models import HealthSnapshot
    try:
        snaps = list(HealthSnapshot.objects.all()[:_HEALTH_HISTORY_LIMIT])
    except Exception:
        return []
    out = []
    for sn in reversed(snaps):   # oldest → newest for a left-to-right line
        checks = {c.get('key'): {'value': c.get('value'), 'status': c.get('status'),
                                 'latency_ms': c.get('latency_ms')}
                  for c in (sn.payload.get('checks') or [])}
        out.append({'at': sn.captured_at.isoformat(), 'days_behind': sn.days_behind, 'checks': checks})
    return out


class DataHealthView(APIView):
    """Admin-only live-warehouse health — freshness, table reachability and row counts.
    Surfaces the exact conditions that have silently broken the app before (a frozen
    as-of date, an emptied source table) so ops sees them before a user does."""

    def get(self, request: Request):
        scope = resolve_scope(request)
        if not scope.is_admin:
            return Response({'error': {'status': 403, 'detail': 'Data health is admin-only.'}},
                            status=status.HTTP_403_FORBIDDEN)
        # ~35 warehouse reads. On a congested day (2026-11-09) they took 83-189s and
        # the page died at the 120s request limit. So: a time budget well inside that
        # limit (a check still running shows as slow), and the result kept 5 minutes,
        # refreshed in the background, so most opens are instant. A copy is used
        # because the steps below edit the report.
        import copy
        cached, _ = portfolio_cache.get_or_build(
            f'health:{data_mode()}', lambda: get_gateway().health_report(deadline_s=75), ttl=300)
        report = copy.deepcopy(cached)
        # Deployment checks need no warehouse, so they report even in an outage.
        from .. import deployment
        report['checks'] = deployment.checks() + list(report.get('checks') or [])
        report['build'] = deployment.build_info()
        report['data_mode'] = data_mode()
        report['generated_at'] = timezone.now().isoformat()
        # Read the previous snapshot's values BEFORE capturing this one, so the drop
        # alarm compares against the prior check, not the row we're about to write.
        prior = _last_snapshot_values()
        # Persist a throttled snapshot (raw, pre-annotation) so the page can chart trends.
        _capture_health_snapshot(report)
        _annotate_drops(report, prior)
        report['history'] = _health_history()
        return Response(report)
