"""Train next-best-product model v2: who is likely to OPEN each product next.

What changed from v1 and why (audit 2026-12-01):

* Label. v1 learned "does this customer already hold P" (ownership look-alike) with
  the loan balance as a feature, so for loan products the label was nearly readable
  from the inputs - its 0.99 AUCs measured that, not foresight. v2 learns "did a
  customer who did NOT hold P at T0 open P within the next 182 days".
* Features. v1: balances, segment, tenure, product flags. v2 adds age, customer type,
  dormancy, arrears, Whizz use and 90 days of transaction behaviour (salary, M-Pesa,
  cash, cheques, cards...), all read as of T0 (c360/ml/snapshot.py).
* Evaluation. v1: a random 80/20 split of one snapshot, calibrated and scored on the
  same holdout. v2: train on six past windows whose labels all end by the test T0;
  test out-of-time on the latest complete window, split by customer into a
  calibration half and a reporting half. Every metric is compared with a baseline
  (the base rate within segment and customer type), so "good" means "better than
  just knowing the segment".
* Serving. The same snapshot code builds the scoring row, so there is no train/serve
  skew (v1 scored the worklist with tenure 0).

Artifacts: ``c360/ml/models_v2/<family>.txt`` + ``manifest.json``.
"""
from __future__ import annotations

import json
import logging
import os
import zlib
from datetime import date, timedelta
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score

from . import catalog as C
from . import snapshot as S

logger = logging.getLogger(__name__)

VERSION = 'nbp-v2'
HORIZON_DAYS = 182
#: Feature dates T0. Training windows' labels all end on or before the test T0.
TRAIN_T0 = [date(2025, 1, 24), date(2025, 3, 24), date(2025, 5, 24), date(2025, 7, 24),
            date(2025, 9, 24), date(2025, 11, 24)]
TEST_T0 = date(2026, 5, 23)
#: Customers with no acquisition are sampled at this rate in TRAINING windows only
#: (the test window is never sampled). Weights restore the proportions.
NEG_SAMPLE = 0.25
MIN_TRAIN_POS = 150
MIN_TEST_POS = 25

_DEFAULT_DIR = Path(__file__).resolve().parent / 'models_v2'


def models_dir() -> Path:
    return Path(os.environ.get('C360_ML_V2_DIR') or _DEFAULT_DIR)


def manifest_path() -> Path:
    return models_dir() / 'manifest.json'


# --------------------------------------------------------------------------- data
def window_frame(gateway, t0: date, *, cache_dir: Path | None = None, sample: bool = True,
                 seed: int = 7) -> pd.DataFrame:
    """Features at t0 plus y_<family> labels for the next HORIZON_DAYS. Cached as a
    pickle per t0 (a whole-book snapshot is ~2-3 minutes of warehouse time)."""
    t1 = t0 + timedelta(days=HORIZON_DAYS)
    cache = cache_dir / f'win_{t0.isoformat()}_{int(sample)}.pkl' if cache_dir else None
    if cache and cache.exists():
        return pd.read_pickle(cache)
    rows = S.features_at(gateway, t0)
    acq = S.acquisitions(gateway, t0, t1)
    df = pd.DataFrame(rows)
    for k in C.FAMILIES:
        opened = df['cust_id'].map(lambda c, k=k: 1 if k in acq.get(int(c), ()) else 0)
        df[f'y_{k}'] = ((opened == 1) & (df[f'h_{k}'] == 0)).astype('int8')
    df['window'] = t0.isoformat()
    df['w'] = 1.0
    if sample:
        any_pos = df[[f'y_{k}' for k in C.FAMILIES]].sum(axis=1) > 0
        rng = np.random.default_rng(seed + t0.toordinal())
        keep = any_pos | (rng.random(len(df)) < NEG_SAMPLE)
        df = df[keep].copy()
        df.loc[~any_pos[keep], 'w'] = 1.0 / NEG_SAMPLE
    for c in S.NUMERIC + S.HOLDINGS:
        df[c] = pd.to_numeric(df[c], errors='coerce').astype('float32')
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        df.to_pickle(cache)
    return df


def eligible_mask(df: pd.DataFrame, key: str) -> pd.Series:
    """Who a family may be offered to: not already holding it, the right customer type,
    adults only for adult products (unknown age is allowed through)."""
    fam = C.FAMILIES[key]
    m = df[f'h_{key}'] == 0
    if fam['who'] == 'individual':
        m &= df['is_business'] == 0
    if fam['adult']:
        m &= df['age'].isna() | (df['age'] >= 18)
    return m


def feature_columns(key: str) -> list[str]:
    return S.NUMERIC + [h for h in S.HOLDINGS if h != f'h_{key}'] + S.CATEGORICAL


# --------------------------------------------------------------------------- metrics
def _top_precision(y: np.ndarray, s: np.ndarray, frac: float) -> float:
    k = max(1, int(len(y) * frac))
    return float(y[np.argsort(-s)[:k]].mean())


def _baseline_scores(train: pd.DataFrame, test: pd.DataFrame, y: str) -> np.ndarray:
    """Base rate within (segment, customer type) learned on train: what you would
    know without a model."""
    grp = train.groupby(['segment', 'is_business'], observed=True)
    rates = (grp.apply(lambda g: np.average(g[y], weights=g['w']), include_groups=False)
             .rename('r').reset_index())
    merged = test[['segment', 'is_business']].merge(rates, how='left', on=['segment', 'is_business'])
    overall = float(np.average(train[y], weights=train['w']))
    return merged['r'].fillna(overall).to_numpy()


def _calibration(score: np.ndarray, y: np.ndarray, max_points: int = 40) -> dict | None:
    if len(y) < 200 or y.sum() < 5:
        return None
    iso = IsotonicRegression(out_of_bounds='clip', y_min=0.0, y_max=1.0).fit(score, y)
    xs, ys = np.asarray(iso.X_thresholds_, float), np.asarray(iso.y_thresholds_, float)
    if xs.size > max_points:
        idx = np.unique(np.linspace(0, xs.size - 1, max_points).round().astype(int))
        xs, ys = xs[idx], ys[idx]
    return {'x': [round(float(v), 7) for v in xs], 'y': [round(float(v), 6) for v in ys]}


def _apply_cal(score: np.ndarray, cal: dict | None) -> np.ndarray:
    if not cal:
        return score
    return np.interp(score, cal['x'], cal['y'])


# --------------------------------------------------------------------------- train
def train(train_df: pd.DataFrame, test_df: pd.DataFrame, *, seed: int = 42) -> dict:
    mdir = models_dir()
    mdir.mkdir(parents=True, exist_ok=True)
    for old in mdir.glob('*.txt'):
        old.unlink()

    segs = sorted(set(train_df['segment'].astype(str)) | set(test_df['segment'].astype(str)) | {'Unsegmented'})
    for df in (train_df, test_df):
        df['segment'] = pd.Categorical(df['segment'].astype(str), categories=segs)
    # Customer-level split of the test window: one half calibrates, the other reports.
    half = test_df['cust_id'].map(lambda c: zlib.crc32(str(int(c)).encode()) % 2).to_numpy()

    meta: dict[str, dict] = {}
    for key, fam in C.FAMILIES.items():
        y = f'y_{key}'
        tr = train_df[eligible_mask(train_df, key)]
        te = test_df[eligible_mask(test_df, key)]
        te_half = half[eligible_mask(test_df, key).to_numpy()]
        cal_set, rep_set = te[te_half == 0], te[te_half == 1]
        n_tr, n_te = int(tr[y].sum()), int(te[y].sum())
        info = {'label': fam['label'], 'url': fam['url'], 'train_positives': n_tr,
                'test_positives': n_te, 'trained': False}
        if n_tr < MIN_TRAIN_POS or n_te < MIN_TEST_POS:
            info['reason'] = (f'too few acquisitions to learn from ({n_tr} in training, '
                              f'{n_te} in the test window)')
            meta[key] = info
            logger.info('skip %s: %s', key, info['reason'])
            continue

        cols = feature_columns(key)
        rng = np.random.default_rng(seed)
        es = rng.random(len(tr)) < 0.1      # early-stopping slice of the training windows
        params = dict(objective='binary', learning_rate=0.03, num_leaves=31, min_child_samples=80,
                      feature_fraction=0.8, bagging_fraction=0.8, bagging_freq=1, lambda_l2=2.0,
                      verbose=-1, seed=seed, num_threads=4, max_bin=127)
        dtr = lgb.Dataset(tr.loc[~es, cols], tr.loc[~es, y], weight=tr.loc[~es, 'w'],
                          categorical_feature=S.CATEGORICAL)
        dva = lgb.Dataset(tr.loc[es, cols], tr.loc[es, y], weight=tr.loc[es, 'w'],
                          categorical_feature=S.CATEGORICAL, reference=dtr)
        booster = lgb.train(params, dtr, num_boost_round=1500, valid_sets=[dva],
                            callbacks=[lgb.early_stopping(60, verbose=False)])

        cal = _calibration(booster.predict(cal_set[cols], num_iteration=booster.best_iteration),
                           cal_set[y].to_numpy())
        raw = booster.predict(rep_set[cols], num_iteration=booster.best_iteration)
        p = _apply_cal(raw, cal)
        yt = rep_set[y].to_numpy()
        base_rate = float(yt.mean())
        base_s = _baseline_scores(tr, rep_set, y)
        metrics = {
            'auc': round(float(roc_auc_score(yt, raw)), 4),
            'pr_auc': round(float(average_precision_score(yt, raw)), 4),
            'base_rate': round(base_rate, 6),
            'precision_at_1pct': round(_top_precision(yt, raw, 0.01), 4),
            'precision_at_5pct': round(_top_precision(yt, raw, 0.05), 4),
            'lift_at_1pct': round(_top_precision(yt, raw, 0.01) / base_rate, 2) if base_rate else None,
            'lift_at_5pct': round(_top_precision(yt, raw, 0.05) / base_rate, 2) if base_rate else None,
            'brier': round(float(brier_score_loss(yt, p)), 6),
            'baseline_auc': round(float(roc_auc_score(yt, base_s)), 4),
            'baseline_lift_at_5pct': round(_top_precision(yt, base_s, 0.05) / base_rate, 2) if base_rate else None,
            'report_rows': int(len(yt)), 'report_positives': int(yt.sum()),
        }
        gain = booster.feature_importance('gain')
        top = sorted(zip(cols, gain), key=lambda kv: kv[1], reverse=True)[:8]
        booster.save_model(str(mdir / f'{key}.txt'), num_iteration=booster.best_iteration)
        info.update({'trained': True, 'features': cols, 'categorical': S.CATEGORICAL,
                     'calibration': cal, 'metrics': metrics, 'iterations': int(booster.best_iteration),
                     'top_features': [k for k, _ in top]})
        meta[key] = info
        logger.info('%s: AUC %.3f (baseline %.3f) lift@5%% %.1f pos=%d/%d', key, metrics['auc'],
                    metrics['baseline_auc'], metrics['lift_at_5pct'] or 0, n_tr, n_te)

    manifest = {
        'version': VERSION,
        'horizon_days': HORIZON_DAYS,
        'train_windows': sorted(train_df['window'].unique().tolist()),
        'test_window': str(test_df['window'].iloc[0]) if len(test_df) else None,
        'train_rows': int(len(train_df)), 'test_rows': int(len(test_df)),
        'segments': segs,
        'numeric': S.NUMERIC, 'holdings': S.HOLDINGS, 'categorical': S.CATEGORICAL,
        'families': meta,
        'n_trained': sum(1 for v in meta.values() if v['trained']),
    }
    manifest_path().write_text(json.dumps(manifest, indent=2))
    return manifest
