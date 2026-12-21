"""Unit tests for MicrostructureDetector, mainly that signals have no look-ahead."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pandas as pd
import pytest

from crypto_quant.execution.live_engine import LiveSignalEngine
from crypto_quant.quant_models.gex_risk_manager import GexRiskManager
from crypto_quant.quant_models.smc_detectors import MicrostructureDetector
from crypto_quant.quant_models.super_confluence import ConfluenceVerdict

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

    def test_cutoff_inside_signal_cluster(
        self, detector: MicrostructureDetector, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        full = _tick_frame(seed=5)

        # Raw (not deduplicated) signal rows, to find clusters longer than one tick.
        with monkeypatch.context() as m:
            m.setattr(detector, "_deduplicate_signals", lambda df, positions: df)
            raw = detector.detect_cvd_divergence(full)
        positions = (raw["timestamp_ms"] // 100).to_numpy()
        labels = raw["signal"].to_numpy()
        continues = (np.diff(positions) == 1) & (labels[1:] == labels[:-1])
        cutoffs = positions[1:][continues][:5]
        assert len(cutoffs) > 0, "fixture should contain multi-tick clusters"

        for cutoff in cutoffs:
            cutoff_ms = int(full["timestamp_ms"].iloc[cutoff])
            past_only = _signals_before(detector, full.iloc[:cutoff], cutoff_ms)
            with_future = _signals_before(detector, full, cutoff_ms)
            pd.testing.assert_frame_equal(past_only, with_future)


class TestIndexHandling:
    def test_same_signals_for_datetime_and_gapped_index(self, detector: MicrostructureDetector) -> None:
        df = _tick_frame(seed=6, n=1_500)
        expected = detector.detect_cvd_divergence(df)[_COMPARED_COLUMNS]

        by_datetime = detector.detect_cvd_divergence(df.set_index(pd.DatetimeIndex(df["dt"])))[_COMPARED_COLUMNS]
        gapped = detector.detect_cvd_divergence(df.set_index(df.index * 7 + 3))[_COMPARED_COLUMNS]

        assert not expected.empty
        pd.testing.assert_frame_equal(expected, by_datetime)
        pd.testing.assert_frame_equal(expected, gapped)

    def test_dedup_uses_positions_not_index_labels(self, detector: MicrostructureDetector) -> None:
        rows = {"cvd_delta": [-5.0, -9.0, -7.0], "signal": ["BULLISH_ABSORPTION"] * 3}
        gapped_labels = pd.DataFrame(rows, index=[10, 11, 20])
        datetime_labels = pd.DataFrame(rows, index=pd.date_range("2026-01-01", periods=3, freq="100ms"))

        # Adjacent positions form one cluster even though the labels jump from 11 to 20.
        assert detector._deduplicate_signals(gapped_labels, np.array([10, 11, 12])).index.tolist() == [10]
        # A gap in positions starts a new cluster.
        assert detector._deduplicate_signals(gapped_labels, np.array([10, 11, 20])).index.tolist() == [10, 20]
        kept = detector._deduplicate_signals(datetime_labels, np.array([4, 5, 9]))
        assert kept.index.tolist() == [datetime_labels.index[0], datetime_labels.index[2]]

    def test_unsorted_timestamps_raise(self, detector: MicrostructureDetector) -> None:
        df = _tick_frame(seed=7, n=300)
        shuffled = df.iloc[::-1]

        with pytest.raises(ValueError, match="non-decreasing"):
            detector.detect_cvd_divergence(shuffled)


class TestLiveParity:
    async def test_live_engine_matches_batch_detection(self) -> None:
        detector = MicrostructureDetector()
        df = _tick_frame(seed=8, n=1_500)

        execution = MagicMock()
        execution.has_open_position = False
        execution.is_on_cooldown.return_value = False
        execution.update_tick = AsyncMock()
        confluence = MagicMock()
        confluence.evaluate.return_value = ConfluenceVerdict(
            allowed=False, vwap_ok=False, gex_ok=False, nearest_strike=None, gex_value=0.0
        )
        engine = LiveSignalEngine(
            detector=detector,
            gex_manager=GexRiskManager(gex_map={}),
            confluence=confluence,
            execution_engine=execution,
        )

        for row in df.itertuples(index=False):
            engine.process_tick(int(row.timestamp_ms), float(row.price), float(row.cvd), float(row.ofi))

        live = [(c.kwargs["signal_type"], c.kwargs["price"]) for c in confluence.evaluate.call_args_list]
        batch = detector.detect_cvd_divergence(df)
        batch = batch[batch["timestamp_ms"] >= df["timestamp_ms"].iloc[detector.min_history_ticks - 1]]
        expected = list(zip(batch["signal"], batch["price"], strict=True))

        assert len(engine._window) == engine._window.maxlen, "stream should be longer than the live window"
        assert expected, "fixture should produce signals after warm-up"
        assert live == expected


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

        kept = detector._deduplicate_signals(cluster, np.array([10, 11, 12, 13]))

        assert kept.index.tolist() == [10, 13]
