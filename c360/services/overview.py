"""Level 2 — Customer overview service.

The landing view for a single customer: where their relationship value sits across
domains, whether they're becoming more or less valuable over time, and per-domain
snapshots that drill into Level 3. The recommendation panel (the other Level 2 piece)
has its own endpoint.

Provenance is honest: HFCB value is LIVE (core-banking snapshot); the other domains'
contributions are PREVIEW (computed from preview domain data, cross-domain roll-up
not yet reconciled to a golden record); the relationship trend is PREVIEW (per-customer
history is a "must build", derived here from the movement-based balance series).
"""
from __future__ import annotations

from .. import brand
from typing import Any

from ..warehouse.factory import data_mode
from ..warehouse.gateway import WarehouseGateway
from ..warehouse.periods import ResolvedPeriod
from ..warehouse.provenance import Provenance, live
from . import parallel

LIVE = Provenance.LIVE.value
PREVIEW = Provenance.PREVIEW.value


def build_customer_overview(gateway: WarehouseGateway, cust_id: str, period: ResolvedPeriod,
                            customer: dict[str, Any] | None = None) -> dict[str, Any] | None:
    # The view has already read the customer for the access check; reuse it.
    customer = customer if customer is not None else gateway.get_customer(cust_id)
    if not customer:
        return None

    # Independent reads, side by side. The value and the trend are required (their
    # errors still fail the tab, as before); the three domains may each fail alone.
    value_f = parallel.submit(gateway.get_relationship_value, cust_id)
    dl_f = parallel.submit(gateway.deposit_loan_series, cust_id, period)
    domains = parallel.gather(parallel.optional({
        'whizz': (gateway.get_whizz, cust_id, period),
        'props': (gateway.get_properties, cust_id),
        'banc': (gateway.get_bancassurance, cust_id, period),
    }))
    value = value_f.result()
    rel_value = value['relationship_value']
    whizz, props, banc = domains['whizz'], domains['props'], domains['banc']

    # ---- value-by-domain slices ----------------------------------------
    slices = [{'domain': brand.DOMAIN_LABELS['bank'], 'value': rel_value, 'status': LIVE}]
    snapshots = [{
        'domain': 'HFCB', 'tab': 'hfcb', 'status': LIVE,
        'label': 'Relationship value', 'value': rel_value,
        'sub': f"{_m(value['deposits'])} deposits · {_m(value['loans'])} loans",
    }]

    if whizz:
        wv = whizz.get('txn_value') or 0
        wst = LIVE if data_mode() == 'live' else PREVIEW
        # Not a donut slice: money moved through Whizz is a flow, and adding it to
        # balances tripled one customer's "total" over what they actually held (2026-11-30).
        snapshots.append({'domain': 'Whizz', 'tab': 'whizz', 'status': wst,
                          'label': 'Whizz value moved', 'value': wv,
                          'sub': f"{whizz.get('txn_count', 0)} transactions this period"})
    else:
        snapshots.append(_empty_snapshot('Whizz', 'whizz', 'No Whizz activity'))

    if props:
        pv = sum(p['value'] or 0 for p in props['properties'])
        pst = LIVE if data_mode() == 'live' else PREVIEW
        slices.append({'domain': 'Properties', 'value': pv, 'status': pst})
        snapshots.append({'domain': 'Properties', 'tab': 'properties', 'status': pst,
                          'label': 'Property value', 'value': pv,
                          'sub': f"{len(props['properties'])} propert{'y' if len(props['properties']) == 1 else 'ies'}"})
    else:
        snapshots.append(_empty_snapshot('Properties', 'properties', 'No linked properties'))

    if banc and banc.get('policies'):
        # Premium IN FORCE, like the header and the Bancassurance tab. Summing every
        # row added each expired annual renewal and called the total "annual premium".
        pols = banc['policies']
        active = [p for p in pols if str(p.get('status', '')).lower() == 'active']
        bv = sum(p['premium'] for p in active)
        bst = LIVE if data_mode() == 'live' else PREVIEW
        # Annual premium is what they pay, not what they hold - kept off the donut.
        snapshots.append({'domain': 'Bancassurance', 'tab': 'bancassurance', 'status': bst,
                          'label': 'Annual premium in force', 'value': bv,
                          'sub': (f"{len(active)} active of {len(pols)} polic{'y' if len(pols) == 1 else 'ies'}"
                                  if active else
                                  f"none active of {len(pols)} polic{'y' if len(pols) == 1 else 'ies'}")})
    elif banc and (banc.get('receipts') or {}).get('amounts_available'):
        # Premiums paid, with no policy record behind them: what is known, said as
        # such, and kept out of the value mix (it is not a holding).
        rc = banc['receipts']
        snapshots.append({'domain': 'Bancassurance', 'tab': 'bancassurance',
                          'status': LIVE if data_mode() == 'live' else PREVIEW,
                          'label': 'Premiums paid', 'value': rc.get('amount_paid'),
                          'sub': f"{rc['receipts']} receipt{'' if rc['receipts'] == 1 else 's'}, no policy record"})
    else:
        snapshots.append(_empty_snapshot('Bancassurance', 'bancassurance', 'No policies'))

    # ---- relationship trend, split into deposits vs loans ----
    # Real EOM day-grouped balances in live mode; simulated in mock.
    dl = dl_f.result()
    trend = _split_trend(dl)
    trend_live = data_mode() == 'live'
    trend_status = LIVE if trend_live else PREVIEW
    trend_note = (None if trend_live else
                  'Per-customer trend, shown as preview. Derived from the balance movement series until history is materialised.')

    return {
        'cust_id': cust_id,
        'period': period.to_dict(),
        'relationship_value': live(rel_value, unit='KES').to_dict(),
        'value_by_domain': {
            'question': "Where does this customer's relationship value actually sit?",
            'note': ('Holdings only: bank balances and property value. Whizz money moved and '
                     'insurance premiums are flows, shown on their own cards, not added here.'),
            'slices': slices,
        },
        'relationship_trend': {
            'question': 'Is this customer becoming more or less valuable over time?',
            'status': trend_status,
            'note': trend_note,
            'split': ['deposits', 'loans'],   # stacked: total height = deposits + loans
            'series': trend,
        },
        'domain_snapshots': snapshots,
    }


def _split_trend(dl: dict[str, list[dict]]) -> list[dict]:
    """Long-format rows carrying deposits and loans per period, so the frontend can
    stack them (total = relationship value proxy) or read the split."""
    rows: dict[str, dict] = {}
    for p in dl.get('deposits', []):
        rows.setdefault(p['period'], {'period': p['period'], 'deposits': 0, 'loans': 0})['deposits'] = round(p['balance'])
    for p in dl.get('loans', []):
        rows.setdefault(p['period'], {'period': p['period'], 'deposits': 0, 'loans': 0})['loans'] = round(p['balance'])
    return [rows[k] for k in sorted(rows)]


def _empty_snapshot(domain: str, tab: str, reason: str) -> dict:
    return {'domain': domain, 'tab': tab, 'status': 'to_source', 'label': reason, 'value': None, 'sub': ''}


def _m(v: int | float | None) -> str:
    if not v:
        return 'KES 0'
    if abs(v) >= 1_000_000:
        return f'KES {v / 1_000_000:.1f}M'
    return f'KES {v / 1_000:.0f}K'
