"""Unit tests for MicrostructureDetector, mainly that signals have no look-ahead."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from crypto_quant.quant_models.smc_detectors import MicrostructureDetector

_N_TICKS: int = 3_000
_CUTOFF: int = 2_000
_COMPARED_COLUMNS: list[str] = ["timestamp_ms", "price", "cvd", "ofi_smooth", "price_delta", "cvd_delta", "signal"]


def _tick_frame(seed: int, n: int = _N_TICKS) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    timestamps = np.arange(n, dtype=np.int64) * 100
    return pd.DataFrame(
        {
            "timestamp_ms": timestamps,
            "dt": pd.to_datetime(timestamps, unit="ms", utc=True),
            "price": 65_000.0 + np.cumsum(rng.normal(0.0, 1.0, n)),
            "cvd": np.cumsum(rng.standard_t(df=3, size=n)),
            "ofi": rng.normal(0.0, 1.0, n),
        }
    )


@pytest.fixture
def detector() -> MicrostructureDetector:
    return MicrostructureDetector(ofi_smooth_window=10, divergence_window=50, cvd_z_threshold=1.5)


def _signals_before(detector: MicrostructureDetector, df: pd.DataFrame, cutoff_ms: int) -> pd.DataFrame:
    signals = detector.detect_cvd_divergence(df)
    return signals.loc[signals["timestamp_ms"] < cutoff_ms, _COMPARED_COLUMNS].reset_index(drop=True)


class TestCausality:
    def test_appending_future_rows_keeps_past_signals(self, detector: MicrostructureDetector) -> None:
        full = _tick_frame(seed=1)
        cutoff_ms = int(full["timestamp_ms"].iloc[_CUTOFF])

        past_only = _signals_before(detector, full.iloc[:_CUTOFF], cutoff_ms)
        with_future = _signals_before(detector, full, cutoff_ms)

        assert not past_only.empty, "fixture should produce signals, otherwise the test proves nothing"
        pd.testing.assert_frame_equal(past_only, with_future)

    def test_changing_future_rows_keeps_past_signals(self, detector: MicrostructureDetector) -> None:
        original = _tick_frame(seed=2)
        cutoff_ms = int(original["timestamp_ms"].iloc[_CUTOFF])

        changed = original.copy()
        future = changed.index >= _CUTOFF
        changed.loc[future, "cvd"] = changed.loc[future, "cvd"] * 50.0 - 1_000.0
        changed.loc[future, "price"] = changed.loc[future, "price"] + 500.0
        changed.loc[future, "ofi"] = -changed.loc[future, "ofi"]

        before = _signals_before(detector, original, cutoff_ms)
        after = _signals_before(detector, changed, cutoff_ms)

        assert not before.empty
        pd.testing.assert_frame_equal(before, after)


class TestEdgeCases:
    def test_flat_series_gives_no_signals(self, detector: MicrostructureDetector) -> None:
        df = _tick_frame(seed=3, n=500)
        df["price"] = 65_000.0
        df["cvd"] = 0.0

        assert detector.detect_cvd_divergence(df).empty

    def test_too_short_for_trailing_std_gives_no_signals(self, detector: MicrostructureDetector) -> None:
        # diff(50) leaves 10 deltas; after shift(1) at most 9 are behind any row, below min_periods=10.
        df = _tick_frame(seed=4, n=60)

        assert detector.detect_cvd_divergence(df).empty

    def test_cluster_keeps_first_row(self, detector: MicrostructureDetector) -> None:
        cluster = pd.DataFrame(
            {"cvd_delta": [-5.0, -9.0, -7.0, 4.0], "signal": ["BULLISH_ABSORPTION"] * 3 + ["BEARISH_ABSORPTION"]},
            index=[10, 11, 12, 13],
        )

        kept = detector._deduplicate_signals(cluster)

        assert kept.index.tolist() == [10, 13]
