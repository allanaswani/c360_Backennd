"""Train next-best-product model v2 (acquisition model) from the live warehouse.

    python manage.py train_nbp_v2 [--cache DIR]

Builds seven whole-book snapshots (six training windows + the out-of-time test window,
about 2-3 minutes each) and trains one model per product family. --cache keeps the
snapshots so a re-run only retrains. Prints each family's out-of-time metrics against
the segment baseline. See c360/ml/train_v2.py.
"""
from __future__ import annotations

import time
from pathlib import Path

import pandas as pd
from django.core.management.base import BaseCommand, CommandError

from c360.ml import train_v2 as T
from c360.warehouse.factory import data_mode, get_gateway


class Command(BaseCommand):
    help = 'Train the v2 next-best-product (acquisition) models from the live warehouse.'

    def add_arguments(self, parser):
        parser.add_argument('--cache', default=None, help='Directory to cache window snapshots in.')

    def handle(self, *args, **opts):
        if data_mode() != 'live':
            raise CommandError('train_nbp_v2 needs live mode (C360_DATA_MODE=live).')
        gw = get_gateway()
        cache = Path(opts['cache']) if opts['cache'] else None
        frames = []
        for t0 in T.TRAIN_T0:
            t = time.time()
            df = T.window_frame(gw, t0, cache_dir=cache, sample=True)
            frames.append(df)
            self.stdout.write(f'  window {t0}: {len(df):,} rows in {time.time() - t:.0f}s')
        t = time.time()
        test = T.window_frame(gw, T.TEST_T0, cache_dir=cache, sample=False)
        self.stdout.write(f'  test window {T.TEST_T0}: {len(test):,} rows in {time.time() - t:.0f}s')

        manifest = T.train(pd.concat(frames, ignore_index=True), test)
        from c360.ml.model_v2 import reset_model_cache
        reset_model_cache()

        self.stdout.write(self.style.SUCCESS(f"\n{manifest['n_trained']} families trained. "
                                             f"Out-of-time test window {manifest['test_window']}:"))
        self.stdout.write(f"{'family':18} {'pos tr/te':>11} {'AUC':>6} {'base':>6} {'PR-AUC':>7} "
                          f"{'lift@5%':>8} {'base@5%':>8} {'P@1%':>6}")
        for k, m in manifest['families'].items():
            if not m['trained']:
                self.stdout.write(f"{k:18} {m['train_positives']:>5}/{m['test_positives']:<5} skipped: {m['reason']}")
                continue
            x = m['metrics']
            self.stdout.write(f"{k:18} {m['train_positives']:>5}/{m['test_positives']:<5} {x['auc']:>6.3f} "
                              f"{x['baseline_auc']:>6.3f} {x['pr_auc']:>7.4f} {x['lift_at_5pct']:>8.1f} "
                              f"{x['baseline_lift_at_5pct']:>8.1f} {x['precision_at_1pct']:>6.3f}")
