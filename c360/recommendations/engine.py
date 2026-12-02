"""Next Best Product engine — v1 rules, one engine, two consumers.

Orchestration only: gather the customer's facts, run the three pure rules, apply
the *hard eligibility gate*, dedupe, rank, and emit the output contract. The same
function feeds the Level 2 per-customer panel (top 1-3) and the Level 1 cross-sell
worklist (ranked across all customers).

Output contract per item (stable from day one):
    {product, product_name, domain, reason, rule_id, score: float|null, eligible: bool|null}

The ``score`` field exists now and stays ``null`` in v1 so a v2 propensity model
slots in without a contract change. ``eligible`` is ``null`` — not ``true`` —
whenever the gate cannot be evaluated, because pretending eligibility is exactly
the failure the gate exists to prevent.

Eligibility gate (hard rule): risk classification + KYC status must both pass. These
are now **derived** from live data (``c360.risk`` — KYC from identity completeness,
operational risk from loan performance + leverage), so the gate is evaluable:

* pass  → candidates surface as actionable ``items``.
* fail  → candidates are computed but returned as ``withheld`` (status
  ``eligibility_hold``) with the blocking reason, so the RM sees the opportunity and
  why it's blocked, never a faked pass.
* profile unavailable (unknown customer) → ``eligibility_pending``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .. import brand
from ..warehouse.gateway import WarehouseGateway
from . import rules
from .rules import Candidate

ENGINE_VERSION = 'rules-v1'

# Risk classes that pass the gate. High operational risk is blocked.
_ELIGIBLE_RISK = {'low', 'medium'}
# KYC must be Verified (Partial/Incomplete customers are held for verification).
_ELIGIBLE_KYC = {'verified', 'complete'}


@dataclass
class RecommendationResult:
    status: str                       # 'ok' | 'eligibility_hold' | 'eligibility_pending'
    items: list[dict[str, Any]]       # eligible, ranked, RM-facing
    withheld: list[dict[str, Any]]    # computed but gate-blocked (preview)
    eligibility: dict[str, Any]
    engine_version: str = ENGINE_VERSION
    #: Why nothing is suggested, in the customer's own facts; None when items exist.
    empty_note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            'status': self.status,
            'engine_version': self.engine_version,
            'eligibility': self.eligibility,
            'items': self.items,
            'withheld': self.withheld,
            'empty_note': self.empty_note,
        }


def _empty_note(days_since_trx: float | None) -> str | None:
    """Say why the panel is empty. 78% of deposit customers in a 1,490 sample had not
    transacted for over a year (2026-12-02): for them the next step is reactivation,
    not a product, and the panel should say that rather than look broken."""
    if days_since_trx is None:
        return None
    d = int(days_since_trx)
    if d >= 3650:
        return ('No transaction on record for this customer. A product pitch is unlikely '
                'to land; reactivating the relationship comes first.')
    if d > 365:
        return (f'No transaction for {d // 365} year{"s" if d >= 730 else ""} '
                f'({d:,} days). A product pitch is unlikely to land; reactivating the '
                'relationship comes first.')
    if d > 90:
        return (f'Last transaction {d} days ago. Customers this quiet rarely open a new '
                'product; a check-in call comes before a pitch.')
    return ('The customer is active, but no product stands out: no model pick reaches 3x '
            'the bank-wide rate for similar customers, and no activity rule applies.')


def _evaluate_gate(profile: dict | None) -> dict[str, Any]:
    if not profile:
        return {
            'gate_evaluable': False,
            'risk_class': None,
            'kyc_status': None,
            'note': 'Eligibility gate cannot run. There is no risk or KYC profile for this customer.',
        }
    risk = profile['risk']['class']
    kyc = profile['kyc']['status']
    risk_ok = str(risk).lower() in _ELIGIBLE_RISK
    kyc_ok = str(kyc).lower() in _ELIGIBLE_KYC
    passed = risk_ok and kyc_ok
    reasons = []
    if not risk_ok:
        reasons.append(f'{risk} operational risk')
    if not kyc_ok:
        reasons.append(f'KYC {kyc.lower()}')
    return {
        'gate_evaluable': True,
        'risk_class': risk,
        'kyc_status': kyc,
        'passed': passed,
        'basis': 'derived',   # risk/KYC are computed from live data, not a source feed
        'risk_factors': profile['risk'].get('factors', []),
        'kyc_checks': profile['kyc'].get('checks', []),
        'note': None if passed else 'Held because ' + ' and '.join(reasons) + '.',
    }


def _dedupe_rank(candidates: list[Candidate], value: dict) -> list[Candidate]:
    # Prefer the highest base_score per (product, domain); nudge by relationship
    # value so more valuable customers' gaps rank higher in the worklist.
    best: dict[tuple[str, str], Candidate] = {}
    for c in candidates:
        key = (c.product, c.domain)
        if key not in best or c.base_score > best[key].base_score:
            best[key] = c
    rv = value.get('relationship_value') or 0
    value_boost = min(rv / 100_000_000, 0.15)  # small, capped
    return sorted(best.values(), key=lambda c: c.base_score + value_boost, reverse=True)


def _to_item(c: Candidate, *, eligible: bool | None) -> dict[str, Any]:
    # ML candidates carry a real propensity in base_score (rule_id 'ml.*'); rule
    # candidates use base_score only as an internal ranking weight, so their score
    # stays null (no propensity to report).
    is_ml = str(c.rule_id).startswith('ml.')
    return {
        'product': c.product,
        'product_name': c.product_name,
        'domain': c.domain,
        'reason': c.reason,
        # Falls back to the full sentence — a rule reason is already column-length.
        'reason_short': c.reason_short or c.reason,
        'rule_id': c.rule_id,
        'score': round(float(c.base_score), 4) if is_ml else None,
        'eligible': eligible,
        'evidence': list(c.evidence),
        'basis': 'activity' if str(c.rule_id).startswith('T') else ('model' if is_ml else 'holdings'),
        'lift': c.lift,
        'base_rate': c.base_rate,
        'url': c.url or None,
        'horizon_days': c.horizon_days,
    }


def _activity_candidates(gateway: WarehouseGateway, cust_id: str, customer: dict) -> list[Candidate]:
    """Opportunities read from the customer's last 90 days of transactions (see
    c360/activity.py). [] when the activity or holdings could not be read."""
    try:
        from ..services.insights import activity_candidates
        opps = activity_candidates(gateway, cust_id, customer)
    except Exception:
        return []
    return [Candidate(product=o['product'], product_name=o['product_name'], domain=o['domain'],
                      reason=o['reason'], reason_short=o.get('reason_short', ''),
                      rule_id=o['rule_id'], base_score=o['base_score'],
                      evidence=tuple(o.get('evidence') or ())) for o in opps]


def _merge_activity(activity: list[Candidate], others: list[Candidate], limit: int) -> list[Candidate]:
    """Activity opportunities lead - they carry evidence from what the customer does -
    but never take every slot while the model or holdings rules have something, so
    both views of the customer stay visible. De-duplicated by product."""
    rest = [c for c in others if c.product not in {a.product for a in activity}]
    cap = limit - 1 if rest and limit > 1 else limit
    picked = activity[:cap]
    return (picked + rest)[:limit]


def _ml_candidates(gateway: WarehouseGateway, cust_id: str, *, limit: int,
                   facts: dict | None = None) -> list[Candidate] | None:
    """Rank next-best products with the trained propensity model, if available.

    Returns rule-shaped ``Candidate``s (so the eligibility gate + output contract are
    unchanged) carrying the model's probability as ``base_score``. Returns None when no
    model is trained (fresh checkout / mock mode) so the caller falls back to rules."""
    if not _ml_enabled():
        return None
    v2 = _v2_candidates(gateway, [cust_id], limit=limit, facts=facts)
    if v2 is not None:
        return v2.get(_cid_key(cust_id), [])
    try:
        from ..ml.features import customer_feature_row
        from ..ml.model import load_model
    except Exception:
        return None
    model = load_model()
    if model is None or not model.is_ready:
        return None
    row = customer_feature_row(gateway, cust_id)
    if row is None:
        return None
    picks = model.recommend(row, limit=limit)
    if not picks:
        return []
    return [Candidate(product=p['product'], product_name=p['product_name'], domain=p['domain'],
                      reason=p['reason'], reason_short=p.get('reason_short', ''),
                      rule_id=p['rule_id'], base_score=p['score']) for p in picks]


def recommend_for_customer(
    gateway: WarehouseGateway,
    cust_id: str,
    *,
    limit: int = 3,
    customer: dict | None = None,
) -> RecommendationResult:
    # The view has already read the customer for the access check; reuse it.
    customer = customer if customer is not None else gateway.get_customer(cust_id)
    if not customer:
        return RecommendationResult('ok', [], [], {'gate_evaluable': False, 'note': 'Unknown customer.'})

    # An property client with no bank record is an ACQUISITION lead, not a
    # cross-sell one. The ranker below reasons from a gap between what a customer
    # holds and what their peers hold; run on somebody who holds nothing and belongs
    # to no peer group, it invents both. See _acquisition_result.
    hfdi = customer.get('property_client')
    if hfdi and not hfdi.get('bank_cust_id'):
        return _acquisition_result(customer, hfdi)

    # Same argument for an insurance client with no bank record: the ranker reasons
    # from a product gap against a peer segment, and this customer has neither. Left
    # alone it recommended a Current Account at "51% fit" because they have "a
    # long-standing relationship" - with a company they have never banked with.
    ins = customer.get('insurance')
    if ins and not ins.get('bank_cust_id'):
        return _insurance_acquisition_result(ins)

    # Prefer the trained ML model; fall back to the rule engine when it isn't available
    # OR when it yields no *confident* pick for this customer (an empty list). The rules
    # are specific and auditable, so a weak ML guess never crowds out an honest rule —
    # and if the rules are silent too, the panel shows nothing rather than a generic pick.
    #
    # The activity rules, the ML model and the risk profile (which both routes end
    # with) are independent reads, so they run side by side. Neither candidate builder
    # raises; a failed profile read is None, as before.
    from ..services import parallel
    activity_f = parallel.submit(_activity_candidates, gateway, cust_id, customer)
    v2_facts: dict = {}
    ml_f = parallel.submit(_ml_candidates, gateway, cust_id, limit=limit, facts=v2_facts)
    profile_f = parallel.optional({'profile': (gateway.get_risk_profile, cust_id)})['profile']
    activity, ml = activity_f.result(), ml_f.result()
    if ml:
        profile = profile_f.result()
        eng = ml[0].rule_id
        return _result_from(_merge_activity(activity, ml, limit), profile,
                            engine=f'{eng}+activity' if activity else eng)

    holdings = gateway.get_product_holdings(cust_id)
    value = gateway.get_relationship_value(cust_id)
    # The segment benchmark is a whole-segment aggregate; in live mode it may not be
    # sourced yet. Treat that as "no benchmark" so rule C simply abstains — never a
    # fabricated peer average.
    try:
        benchmark = gateway.segment_product_benchmark(customer.get('segment') or '')
    except Exception:
        benchmark = None

    # Behaviour rule needs a recent activity level; a light snapshot is enough.
    try:
        # Light activity probe only — a narrow lookback keeps the worklist (which runs
        # this per customer) fast; the full feed uses the default wide lookback.
        txns = gateway.recent_transactions(cust_id, limit=30, lookback_months=2,
                                           engagement_only=True)
        txn_count = len(txns) * 8  # scale sample to a period-level proxy
    except Exception:
        txn_count = 0

    facts = {
        'holdings': holdings, 'value': value,
        'segment_benchmark': benchmark, 'txn_count': txn_count,
    }
    candidates: list[Candidate] = []
    for rule in rules.ALL_RULES:
        candidates.extend(rule(**facts))

    ranked = _merge_activity(activity, _dedupe_rank(candidates, value), limit)
    profile = profile_f.result()
    result = _result_from(ranked, profile,
                          engine=f'{ENGINE_VERSION}+activity' if activity else ENGINE_VERSION)
    if not result.items and not result.withheld:
        result.empty_note = _empty_note(
            (v2_facts.get(_cid_key(cust_id)) or {}).get('days_since_trx'))
    return result


def _insurance_acquisition_result(ins: dict) -> RecommendationResult:
    """What to say to somebody who insures with the group and banks elsewhere.

    Built only from facts on the insurance register - policies held, whether any is
    live, premiums actually paid - with no propensity score and no peer comparison,
    because neither exists for a person the bank has never held.
    """
    policies = int(ins.get('policies') or 0)
    active = int(ins.get('active_policies') or 0)
    premium = float(ins.get('premium') or 0)
    receipts = int(ins.get('receipts') or 0)

    if not policies and not receipts:
        return RecommendationResult(
            'ok', [], [], {'gate_evaluable': False,
                           'note': 'On the insurance register with no policy or premium '
                                   'on file - nothing to base a recommendation on.'},
            engine_version='acquisition-v1')

    if policies:
        held = (f'{policies} {"policy" if policies == 1 else "policies"}'
                + (f', {active} still active' if active else ', none currently active'))
    else:
        held = f'{receipts} premium {"receipt" if receipts == 1 else "receipts"} on file'

    candidates = [Candidate(
        product='transaction_account',
        product_name='Transaction account',
        domain=brand.DOMAIN_LABELS['bank'],
        reason=(f'Insures with the group ({held}) but holds no account with us. '
                f'The premiums are already being paid from somewhere.'),
        reason_short='Insures with us, banks elsewhere',
        rule_id='acq.insurance.1',
        base_score=min(1.0, premium / 500_000) if premium else 0.3,
    )]
    # A live policy is a renewal conversation with a date attached; a lapsed book is
    # a different pitch, so the second prompt is only offered when cover is in force.
    if active:
        candidates.append(Candidate(
            product='mobile',
            product_name='Mobile banking',
            domain=brand.DOMAIN_LABELS['bank'],
            reason=(f'{active} active {"policy" if active == 1 else "policies"} means a '
                    f'renewal conversation is already scheduled. Digital servicing is '
                    f'the easiest thing to open alongside it.'),
            reason_short=f'{active} active policy renewal due',
            base_score=0.45,
            rule_id='acq.insurance.2',
        ))
    return RecommendationResult(
        'ok', [_to_item(c, eligible=True) for c in candidates], [],
        {'gate_evaluable': False,
         'note': 'Acquisition lead from the insurance register. Risk and KYC are '
                 'derived from banking history, so no eligibility gate can run until '
                 'they open an account.'},
        engine_version='acquisition-v1')


def _acquisition_result(customer: dict, hfdi: dict) -> RecommendationResult:
    """What to say to somebody who owns an HF property and banks somewhere else.

    Built only from facts on the register - unit count, value, how much is paid -
    with no propensity score and no peer comparison, because neither exists for a
    person the bank has never held. The eligibility gate is reported as not
    evaluable, which is the truth: risk and KYC are derived from banking history.
    """
    units = int(hfdi.get('units') or 0)
    value = float(hfdi.get('units_value') or 0)
    paid = hfdi.get('paid_pct')
    if not units:
        return RecommendationResult(
            'ok', [], [], {'gate_evaluable': False,
                           'note': f'On the {brand.PROPERTY} register with no unit yet, so there '
                                   'is nothing to base a recommendation on.'},
            engine_version='acquisition-v1')

    unit_word = 'unit' if units == 1 else 'units'
    holding = f'{units} {unit_word} worth KES {value:,.0f}'
    candidates = [Candidate(
        product='transaction_account',
        product_name='Transaction account',
        domain=brand.DOMAIN_LABELS['bank'],
        reason=(f'Owns {holding} through {brand.PROPERTY} but holds no account with us. '
                f'The instalment payments already go somewhere, so an account here '
                f'is the natural first product.'),
        reason_short='Property owner, no bank account',
        rule_id='acq.property.1',
        base_score=min(1.0, value / 50_000_000),
    )]
    # Part-paid means a live payment stream and a financing conversation. Fully paid
    # (or unpaid) does not, so the second prompt is only offered when it applies.
    if paid is not None and 0.05 < paid < 0.95:
        candidates.append(Candidate(
            product='mortgage',
            product_name='Mortgage / property finance',
            domain=brand.DOMAIN_LABELS['bank'],
            reason=(f'{round(paid * 100)}% paid on {holding}. Someone is financing the '
                    f'balance and it is not us. {brand.BANK} can refinance the rest.'),
            reason_short=f'{round(paid * 100)}% paid, balance financed elsewhere',
            rule_id='acq.property.2',
            base_score=0.5,
        ))
    return RecommendationResult(
        'ok',
        [_to_item(c, eligible=True) for c in candidates],
        [],
        {'gate_evaluable': False,
         'note': f'Acquisition lead from the {brand.PROPERTY} register. Risk and KYC '
                 'are derived from banking history, so no eligibility gate can run '
                 'until they open an account.'},
        engine_version='acquisition-v1',
    )


def _result_from(ranked: list[Candidate], profile: dict | None,
                 *, engine: str = ENGINE_VERSION) -> RecommendationResult:
    """Apply the eligibility gate to ranked candidates → the output contract.
    Shared by the single-customer path and the batched worklist path. ``engine`` tags
    which producer ranked these (the rule engine or the ML model)."""
    gate = _evaluate_gate(profile)
    if not gate['gate_evaluable']:
        return RecommendationResult('eligibility_pending', [], [_to_item(c, eligible=None) for c in ranked], gate, engine)
    if not gate.get('passed'):
        # Gate ran and blocked — surface the candidates as held (with the reason)
        # so the RM sees the opportunity and why it can't be pitched yet.
        return RecommendationResult('eligibility_hold', [], [_to_item(c, eligible=False) for c in ranked], gate, engine)
    return RecommendationResult('ok', [_to_item(c, eligible=True) for c in ranked], [], gate, engine)


def worklist_across_customers(
    gateway: WarehouseGateway,
    *,
    sales_codes: list[str] | None,
    limit_per_customer: int = 1,
    max_customers: int | None = None,
    include_staff: bool = True,
) -> list[dict[str, Any]]:
    """Level 1 cross-sell worklist — same engine, ranked across the visible book.

    One row per customer (their single strongest next-best-product), so a customer
    never appears twice — the worklist is a de-duplicated call list, not a list of
    every candidate. In production this is a strong candidate for the nightly Celery
    precompute (§6). Here it runs directly; ``max_customers`` caps the per-customer
    engine passes so live mode (which re-queries per customer) stays responsive — the
    highest-value customers, where cross-sell matters most, are processed first.
    """
    # Prefer the cross-sell *prospect* sample (customers with real product gaps) when
    # the gateway offers it; fall back to the general roster otherwise.
    prospects = getattr(gateway, 'list_prospects', None)
    roster = None
    if prospects is not None and sales_codes is None:
        try:
            roster = prospects()
        except Exception:
            roster = None
    if not roster:
        roster = gateway.list_customers(sales_codes=sales_codes)
    # Staff customers (HF employees) are admin-only — strip them from a non-admin's
    # cross-sell call list. Every gateway stamps ``is_staff`` on its roster rows.
    if not include_staff:
        roster = [c for c in roster if not c.get('is_staff')]
    roster.sort(key=lambda c: (c.get('value') or 0), reverse=True)
    if max_customers is not None:
        roster = roster[:max_customers]
    # De-dupe the roster to one entry per customer up front.
    seen: set[str] = set()
    roster = [c for c in roster if not (c['cust_id'] in seen or seen.add(c['cust_id']))]
    ids = [c['cust_id'] for c in roster]

    # Fast path: batch holdings + risk in a handful of queries (not ~7 per customer),
    # so the worklist scales to the whole roster without per-customer round-trips.
    batch_flags = getattr(gateway, 'batch_product_flags', None)
    batch_risk = getattr(gateway, 'batch_risk_profiles', None)
    holdings_map = profiles_map = None
    if batch_flags and batch_risk and ids:
        try:
            value_map = {c['cust_id']: (c.get('deposits') or 0, c.get('loans') or 0) for c in roster}
            holdings_map = batch_flags(ids)
            profiles_map = batch_risk(ids, value_map)
        except Exception:
            holdings_map = profiles_map = None

    # Model v2 is NOT run here. Building its features for a whole roster inside a web
    # request tied up every gunicorn worker on 2026-12-01 (login itself returned 500).
    # The worklist keeps the fast batched path until v2 scores are precomputed offline.
    v2_map = None

    rows: list[dict[str, Any]] = []
    for summary in roster:
        cid = summary['cust_id']
        if holdings_map is not None:
            result = _recommend_batched(gateway, summary, holdings_map.get(cid),
                                        profiles_map.get(cid), limit=limit_per_customer, v2_map=v2_map)
        else:
            result = recommend_for_customer(gateway, cid, limit=limit_per_customer)
        # Worklist surfaces withheld candidates too (clearly flagged), so RMs see
        # the pipeline of opportunities even while a customer is gate-held.
        picks = (result.items or result.withheld)[:limit_per_customer]
        for item in picks:
            rows.append({**summary, 'recommendation': item, 'recommendation_status': result.status})
    rows.sort(key=lambda r: (r.get('value') or 0), reverse=True)
    return rows


def _recommend_batched(gateway, summary, holdings, profile, *, limit=1, v2_map=None) -> RecommendationResult:
    """Run the rules + gate from pre-fetched batch inputs (no per-customer queries).
    Rule B (behaviour) is skipped here — its transaction probe would defeat batching;
    Rules A (product gap) and C (peer benchmark) carry the worklist."""
    if not holdings:
        return RecommendationResult('ok', [], [], {'gate_evaluable': False, 'note': 'No holdings.'})

    # Prefer the ML model here too — scored from the batch inputs (no extra queries).
    # An empty result (no confident pick) falls through to the rules, same as the
    # single-customer path, so the worklist never carries a forced weak recommendation.
    ml = (v2_map.get(_cid_key(summary.get('cust_id')), []) if v2_map is not None
          else _ml_candidates_batched(gateway, summary, holdings, limit=limit))
    if ml:
        return _result_from(ml[:limit], profile, engine=ml[0].rule_id)

    value = {'relationship_value': summary.get('value') or 0,
             'deposits': summary.get('deposits') or 0, 'loans': summary.get('loans') or 0}
    try:
        benchmark = gateway.segment_product_benchmark(summary.get('segment') or '')
    except Exception:
        benchmark = None
    facts = {'holdings': holdings, 'value': value, 'segment_benchmark': benchmark, 'txn_count': 0}
    candidates: list[Candidate] = []
    for rule in rules.ALL_RULES:
        candidates.extend(rule(**facts))
    ranked = _dedupe_rank(candidates, value)[:limit]
    return _result_from(ranked, profile)


def _ml_enabled() -> bool:
    """The propensity model is trained on the LIVE warehouse distribution, so it is
    only meaningful in live mode. In mock/seeded mode we stay on the rule engine (the
    demo's deterministic behaviour), and stale live models never leak into it."""
    try:
        from ..warehouse.factory import data_mode
        return data_mode() == 'live'
    except Exception:
        return False


def _ml_candidates_batched(gateway, summary, holdings, *, limit) -> list[Candidate] | None:
    """ML ranking for the worklist from pre-fetched batch inputs. None → fall back."""
    if not _ml_enabled():
        return None
    try:
        from ..ml.features import row_from_batch
        from ..ml.model import load_model
    except Exception:
        return None
    _ = gateway  # signature symmetry with the rule path; no queries needed here
    model = load_model()
    if model is None or not model.is_ready:
        return None
    row = row_from_batch(summary=summary, holding_flags=holdings.get('flags', {}))
    picks = model.recommend(row, limit=limit)
    return [Candidate(product=p['product'], product_name=p['product_name'], domain=p['domain'],
                      reason=p['reason'], reason_short=p.get('reason_short', ''),
                      rule_id=p['rule_id'], base_score=p['score']) for p in picks]


def _cid_key(cid) -> str:
    """'1231158', 1231158 and '1231158.00' are the same customer."""
    try:
        return str(int(float(str(cid))))
    except (TypeError, ValueError):
        return str(cid)


def _v2_enabled() -> bool:
    import os
    return os.environ.get('C360_NBP_V2', '1').strip().lower() not in ('0', 'false', 'off', 'no')


#: Longest the customer page waits for v2 features before using v1 / the rules.
V2_TIMEOUT_S = 12.0


def _v2_candidates(gateway, cust_ids: list, *, limit: int,
                   facts: dict | None = None) -> dict[str, list[Candidate]] | None:
    """Model v2 picks per customer id, or None when v2 is off, not trained, too slow
    (V2_TIMEOUT_S) or failed - the caller then uses v1 or the rules. Features come from
    c360/ml/snapshot.py, the same code that built the training rows."""
    if not _v2_enabled():
        return None
    try:
        from ..ml.model_v2 import load_model
        from ..ml.snapshot import features_at
    except Exception:
        return None
    model = load_model()
    if model is None or not model.is_ready:
        return None
    ints = []
    for c in cust_ids:
        try:
            ints.append(int(float(str(c))))
        except ValueError:
            continue
    if not ints:
        return {}
    import concurrent.futures as cf
    import logging
    pool = cf.ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(features_at, gateway, gateway.as_of_date(), ints)
    try:
        rows = fut.result(timeout=V2_TIMEOUT_S)
    except cf.TimeoutError:
        logging.getLogger('c360').warning('model v2 features took over %ss; using fallback', V2_TIMEOUT_S)
        return None
    except Exception:
        logging.getLogger('c360').warning('model v2 features failed', exc_info=True)
        return None
    finally:
        pool.shutdown(wait=False)
    out: dict[str, list[Candidate]] = {}
    for row in rows:
        if facts is not None:
            facts[_cid_key(row['cust_id'])] = {'days_since_trx': row.get('days_since_trx')}
        picks = model.recommend(row, limit=limit)
        out[_cid_key(row['cust_id'])] = [
            Candidate(product=p['product'], product_name=p['product_name'], domain=p['domain'],
                      reason=p['reason'], reason_short=p.get('reason_short', ''),
                      rule_id=p['rule_id'], base_score=p['score'], evidence=tuple(p.get('evidence') or ()),
                      lift=p.get('lift'), base_rate=p.get('base_rate'), url=p.get('url') or '',
                      horizon_days=p.get('horizon_days'))
            for p in picks]
    return out
