"""Smart Money Concept (SMC) microstructure signal detectors.

Operates on the merged BBO + Trade DataFrame produced by the research data
pipeline.  All computations use vectorised pandas operations — no Python-level
row iteration — to preserve performance at tick-level data volumes.

Absorption / Divergence logic
------------------------------
``cvd_std`` and ``price_std`` below are trailing rolling standard deviations
computed only from ticks before the current one, so a signal on row ``i``
never depends on rows after ``i``.

BULLISH_ABSORPTION
    CVD delta  < -z_threshold * cvd_std  (heavy aggressive sell flow)
    Price delta > -price_tolerance * price_std  (price holds / barely falls)
    ofi_smooth > 0.0                            (passive limit buying present)
    Interpretation: limit-order buyers absorb the sell flow; price is sticky
    at support while CVD dives and the smoothed OFI confirms passive bid-side
    support — a bullish leading indicator.

BEARISH_ABSORPTION
    CVD delta  > +z_threshold * cvd_std  (heavy aggressive buy flow)
    Price delta < +price_tolerance * price_std  (price holds / barely rises)
    ofi_smooth < 0.0                            (passive limit selling present)
    Interpretation: limit-order sellers absorb the buy flow; price fails to
    follow CVD while the smoothed OFI confirms passive ask-side resistance —
    a bearish leading indicator.
"""

from __future__ import annotations

import time
from typing import Final

import pandas as pd

_BULLISH_LABEL: Final[str] = "BULLISH_ABSORPTION"
_BEARISH_LABEL: Final[str] = "BEARISH_ABSORPTION"


class MicrostructureDetector:
    """Detect Smart Money absorption patterns in merged tick DataFrames.

    Responsibilities:
    - Smooth noisy raw OFI via a configurable rolling mean window.
    - Detect CVD / Price divergences where passive limit orders absorb taker flow.
    - Collapse consecutive same-type signal clusters to their first row.

    All public methods accept and return DataFrames.  The class itself is
    stateless beyond the configuration parameters set at construction time,
    making instances reusable across multiple DataFrames.
    """

    def __init__(
        self,
        ofi_smooth_window: int = 50,
        divergence_window: int = 100,
        cvd_z_threshold: float = 2.0,
        price_tolerance: float = 0.5,
    ) -> None:
        """Construct the detector with configurable window and threshold values.

        Parameters
        ----------
        ofi_smooth_window:
            Rolling mean window for OFI smoothing in ticks.
            At 100 ms cadence, 50 ticks = 5 seconds of averaging.
        divergence_window:
            Look-back window in ticks for computing CVD and price deltas.
            100 ticks = 10 seconds of context at 100 ms cadence.
        cvd_z_threshold:
            Minimum z-score magnitude that a CVD delta must exceed to qualify
            as a divergence signal.  2.0 catches the outer ~5 % of moves.
        price_tolerance:
            Maximum price delta z-score magnitude allowed for a signal to be
            counted as divergence.  0.5 means price must stay within half a
            standard deviation of its mean change.
        """
        self._ofi_smooth_window: int = ofi_smooth_window
        self._divergence_window: int = divergence_window
        self._cvd_z_threshold: float = cvd_z_threshold
        self._price_tolerance: float = price_tolerance

    def smooth_ofi(self, df: pd.DataFrame) -> pd.DataFrame:
        """Return a copy of *df* with an ``ofi_smooth`` column appended.

        Applies a causal rolling mean (``min_periods=1``) to the raw ``ofi``
        column to filter tick-to-tick jitter.  Only past and current ticks are
        used, so there is no look-ahead.
        """
        result: pd.DataFrame = df.copy()
        result["ofi_smooth"] = result["ofi"].rolling(window=self._ofi_smooth_window, min_periods=1).mean()
        return result

    def detect_cvd_divergence(self, df: pd.DataFrame) -> pd.DataFrame:
        """Scan the merged tick frame for CVD / Price divergence anomalies.

        The full vectorised pipeline:

        1. Compute ``price_delta`` and ``cvd_delta`` as ``Series.diff(window)``
           — O(n) with no Python iteration.
        2. Z-score-normalise each delta against the trailing rolling std of
           the previous ``divergence_window`` deltas, so thresholds adapt to
           the recent volatility regime without using future ticks.
        3. Apply boolean masks to identify bullish and bearish absorption rows.
        4. Tag each detected row with its signal label.
        5. Deduplicate consecutive same-type clusters (see
           :meth:`_deduplicate_signals`) so each absorption event appears once.

        If ``ofi_smooth`` is absent from *df*, :meth:`smooth_ofi` is called
        automatically before scanning.

        Returns a DataFrame containing only the flagged signal rows.  Columns:
        ``timestamp_ms``, ``dt``, ``price``, ``cvd``, ``ofi_smooth``,
        ``price_delta``, ``cvd_delta``, ``signal``, ``signal_ts``.  Rows without
        enough history or with a zero trailing std never produce a signal.

        ``signal_ts`` is a ``time.perf_counter()`` monotonic stamp taken at the
        moment absorption signals are materialised — the start of the live
        latency stack (signal → fill).
        """
        working: pd.DataFrame = df if "ofi_smooth" in df.columns else self.smooth_ofi(df)

        price_delta: pd.Series = working["price"].diff(self._divergence_window)
        cvd_delta: pd.Series = working["cvd"].diff(self._divergence_window)

        cvd_std: pd.Series = self._trailing_std(cvd_delta)
        price_std: pd.Series = self._trailing_std(price_delta)

        # NaN z-scores (warm-up, zero std) compare False, so those rows are never flagged.
        cvd_z: pd.Series = cvd_delta / cvd_std
        price_z: pd.Series = price_delta / price_std

        bullish_mask: pd.Series = (
            (cvd_z < -self._cvd_z_threshold) & (price_z > -self._price_tolerance) & (working["ofi_smooth"] > 0.0)
        )
        bearish_mask: pd.Series = (
            (cvd_z > self._cvd_z_threshold) & (price_z < self._price_tolerance) & (working["ofi_smooth"] < 0.0)
        )

        signal_col: pd.Series = pd.Series("", index=working.index, dtype=object)
        signal_col = signal_col.mask(bullish_mask, _BULLISH_LABEL)
        signal_col = signal_col.mask(bearish_mask, _BEARISH_LABEL)

        detected: pd.Series = bullish_mask | bearish_mask

        base_cols: list[str] = ["timestamp_ms", "dt", "price", "cvd", "ofi_smooth"]
        result: pd.DataFrame = working.loc[detected, base_cols].copy()
        result["price_delta"] = price_delta.loc[detected].to_numpy()
        result["cvd_delta"] = cvd_delta.loc[detected].to_numpy()
        result["signal"] = signal_col.loc[detected].to_numpy()

        deduped: pd.DataFrame = self._deduplicate_signals(result).reset_index(drop=True)
        if not deduped.empty:
            deduped["signal_ts"] = time.perf_counter()
        else:
            deduped["signal_ts"] = pd.Series(dtype=float)
        return deduped

    def _trailing_std(self, delta: pd.Series) -> pd.Series:
        """Rolling std of the previous ``divergence_window`` deltas, NaN where undefined.

        ``shift(1)`` keeps the current delta out of its own threshold: a large
        move would otherwise inflate the std it is compared against.  The live
        engine keeps 150 ticks, so after ``diff(100)`` only ~50 deltas exist
        there; ``min_periods`` of a fifth of the window (20 by default) keeps
        live signals possible while still requiring some history.
        """
        window: int = self._divergence_window
        std: pd.Series = delta.rolling(window=window, min_periods=max(2, window // 5)).std().shift(1)
        return std.where(std > 0.0)

    def _deduplicate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        """Collapse consecutive same-type clusters into their first row.

        Two adjacent rows belong to the same cluster when they are consecutive
        in the *original* DataFrame positional index (no gap) and share the
        same signal label.  The first row of each cluster is kept: whether a
        row starts a cluster depends only on the row before it, so the output
        is known at that tick (picking e.g. the largest ``cvd_delta`` in the
        cluster would need the ticks after it).

        This prevents a single prolonged absorption episode — which may span
        dozens of 100 ms ticks — from producing dozens of near-identical rows
        in the output table.
        """
        if df.empty:
            return df

        original_positions: pd.Series = df.index.to_series()
        is_new_cluster: pd.Series = (original_positions.diff().fillna(2) > 1) | df["signal"].ne(df["signal"].shift())
        return df.loc[is_new_cluster.to_numpy()]
