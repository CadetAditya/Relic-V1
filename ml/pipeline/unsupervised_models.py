"""
Unsupervised Feature Engineering Module for RELIC.

Implements leakage-free unsupervised anomaly and spatial-clustering signals
for ATM cash-out interception:
  1. DBSCAN Spatial Fraud Hotspot Clustering (haversine metric over verified
     historical fraud withdrawal coordinates).
  2. Account Velocity Anomaly Scorer (Isolation Forest over short-horizon
     incoming fund velocity and sender fan-in).
  3. ATM Temporal Liquidity Anomaly Scorer (Isolation Forest over terminal-level
     withdrawal burstiness, off-peak night share, and mean ticket size).

All unsupervised estimators are strictly calibrated on historical training
events (first 254 prediction episodes) to prevent temporal data leakage.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

import joblib
import numpy as np
import pandas as pd
from sklearn.cluster import DBSCAN
from sklearn.ensemble import IsolationForest

try:
    from ml.pipeline.config import (
        ATM_BASELINE_STRIDE,
        DBSCAN_FALLBACK_DISTANCE_KM,
        DBSCAN_HOTSPOT_RADIUS_KM,
        DBSCAN_MIN_SAMPLES,
        EARTH_RADIUS_KM,
        IFOREST_CONTAMINATION,
        IFOREST_N_ESTIMATORS,
        LIQUIDITY_LOOKBACK_HOURS,
        NIGHT_END_HOUR,
        NIGHT_START_HOUR,
        RANDOM_STATE,
        TRAIN_EVENTS_COUNT,
        VELOCITY_LOOKBACK_HOURS,
    )
except ImportError:
    EARTH_RADIUS_KM = 6371.0
    DBSCAN_HOTSPOT_RADIUS_KM = 1.5
    DBSCAN_MIN_SAMPLES = 4
    DBSCAN_FALLBACK_DISTANCE_KM = 99.0
    VELOCITY_LOOKBACK_HOURS = 2
    LIQUIDITY_LOOKBACK_HOURS = 3
    IFOREST_N_ESTIMATORS = 100
    IFOREST_CONTAMINATION = "auto"
    ATM_BASELINE_STRIDE = 3
    NIGHT_START_HOUR = 22
    NIGHT_END_HOUR = 6
    RANDOM_STATE = 42
    TRAIN_EVENTS_COUNT = 254

ACCOUNT_VELOCITY_FEATURE_COLUMNS: List[str] = [
    "tx_count_last_2h",
    "incoming_amount_sum",
    "unique_senders_count",
    "avg_inter_tx_seconds",
]

ATM_LIQUIDITY_FEATURE_COLUMNS: List[str] = [
    "withdrawals_last_3h",
    "off_peak_night_ratio",
    "avg_withdrawal_size_at_atm",
]


def _ensure_timestamp(value: Union[str, pd.Timestamp]) -> pd.Timestamp:
    """Normalizes string or timestamp-like values into a pandas Timestamp."""
    return value if isinstance(value, pd.Timestamp) else pd.to_datetime(value)


def _ensure_datetime_series(df: pd.DataFrame, column: str) -> pd.Series:
    """Returns a datetime64 Series for `column` without mutating the caller DataFrame."""
    series = df[column]
    if pd.api.types.is_datetime64_any_dtype(series):
        return series
    return pd.to_datetime(series)


def _haversine_distance_matrix_km(
    query_lats: np.ndarray,
    query_lons: np.ndarray,
    core_lats: np.ndarray,
    core_lons: np.ndarray,
) -> np.ndarray:
    """Computes pairwise great-circle distances (km) between query and core points."""
    phi_query = np.radians(query_lats)[:, None]
    phi_core = np.radians(core_lats)[None, :]
    delta_phi = phi_core - phi_query
    delta_lambda = np.radians(core_lons)[None, :] - np.radians(query_lons)[:, None]

    hav = (
        np.sin(delta_phi / 2.0) ** 2
        + np.cos(phi_query) * np.cos(phi_core) * (np.sin(delta_lambda / 2.0) ** 2)
    )
    return EARTH_RADIUS_KM * 2.0 * np.arcsin(np.clip(np.sqrt(hav), 0.0, 1.0))


class UnsupervisedFeatureEngine:
    """
    Coordinates offline fitting, artifact persistence, and real-time inference
    for RELIC's unsupervised spatial and behavioral anomaly sub-models.
    """

    DBSCAN_ARTIFACT_NAME = "dbscan_fraud_clusters.joblib"
    IFOREST_ACC_ARTIFACT_NAME = "iforest_account_velocity.joblib"
    IFOREST_ATM_ARTIFACT_NAME = "iforest_atm_liquidity.joblib"

    def __init__(self, artifacts_dir: Optional[Path] = None):
        self.artifacts_dir = Path(artifacts_dir) if artifacts_dir is not None else None
        self.dbscan_core_points_deg: Optional[np.ndarray] = None
        self.iforest_acc: Optional[IsolationForest] = None
        self.iforest_atm: Optional[IsolationForest] = None

    # ------------------------------------------------------------------
    # Shared Feature Extraction Helpers (Training & Inference Parity)
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_account_velocity_vector(
        account_id: str,
        pred_time: pd.Timestamp,
        transactions_df: pd.DataFrame,
        tx_dt: Optional[pd.Series] = None,
    ) -> List[float]:
        """Extracts [tx_count_last_2h, incoming_amount_sum, unique_senders_count, avg_inter_tx_seconds]."""
        if transactions_df is None or transactions_df.empty:
            return [0, 0.0, 0, 0.0]

        dt_series = tx_dt if tx_dt is not None else _ensure_datetime_series(transactions_df, "transaction_datetime")
        window_start = pred_time - pd.Timedelta(hours=VELOCITY_LOOKBACK_HOURS)

        window_mask = (
            (transactions_df["receiver_account_id"] == account_id)
            & (dt_series >= window_start)
            & (dt_series <= pred_time)
        )
        sub_tx = transactions_df[window_mask]
        tx_count = len(sub_tx)

        if tx_count == 0:
            return [0, 0.0, 0, 0.0]

        amount_sum = float(sub_tx["amount"].sum())
        unique_senders = int(sub_tx["sender_account_id"].nunique())

        avg_inter_seconds = 0.0
        if tx_count > 1:
            inter_gaps = dt_series[window_mask].sort_values().diff().dt.total_seconds().dropna()
            if not inter_gaps.empty:
                avg_inter_seconds = float(inter_gaps.mean())

        return [tx_count, amount_sum, unique_senders, avg_inter_seconds]

    @staticmethod
    def _extract_atm_liquidity_vector(
        sub_prior_wd: Optional[pd.DataFrame],
        window_start: pd.Timestamp,
    ) -> List[float]:
        """Extracts [withdrawals_last_3h, off_peak_night_ratio, avg_withdrawal_size_at_atm]."""
        if sub_prior_wd is None or sub_prior_wd.empty:
            return [0, 0.0, 0.0]

        w_3h = int((sub_prior_wd["withdrawal_datetime"] >= window_start).sum())
        hours = sub_prior_wd["withdrawal_datetime"].dt.hour
        night_ratio = float(((hours >= NIGHT_START_HOUR) | (hours < NIGHT_END_HOUR)).mean())
        avg_size = float(sub_prior_wd["amount"].mean())
        return [w_3h, night_ratio, avg_size]

    # ------------------------------------------------------------------
    # Offline Leakage-Free Training
    # ------------------------------------------------------------------

    def _fit_dbscan_hotspots(
        self,
        withdrawals: pd.DataFrame,
        atm_locations: pd.DataFrame,
        train_cutoff: pd.Timestamp,
    ) -> np.ndarray:
        """Fits haversine DBSCAN over verified training-window fraud withdrawals."""
        print("\n[Component A] Fitting DBSCAN on verified fraud coordinates...")
        train_fraud_wd = withdrawals[
            (withdrawals["fraud_linked"] == 1)
            & (withdrawals["withdrawal_datetime"] <= train_cutoff)
        ]

        fraud_geo = train_fraud_wd.merge(
            atm_locations[["atm_id", "latitude", "longitude"]],
            on="atm_id",
            how="inner",
        ).dropna(subset=["latitude", "longitude"])

        if fraud_geo.empty:
            print("! Warning: No fraud coordinate records available before training cutoff.")
            return np.empty((0, 2))

        coords_deg = fraud_geo[["latitude", "longitude"]].values
        coords_rad = np.radians(coords_deg)

        dbscan = DBSCAN(
            eps=DBSCAN_HOTSPOT_RADIUS_KM / EARTH_RADIUS_KM,
            min_samples=DBSCAN_MIN_SAMPLES,
            metric="haversine",
        )
        dbscan.fit(coords_rad)

        core_indices = dbscan.core_sample_indices_
        if len(core_indices) == 0:
            print("! Warning: No DBSCAN core points found with current eps/min_samples.")
            return np.empty((0, 2))

        core_points_deg = np.unique(coords_deg[core_indices], axis=0)
        n_clusters = len(set(dbscan.labels_)) - (1 if -1 in dbscan.labels_ else 0)
        print(
            f"✓ DBSCAN identified {n_clusters} spatial clusters with "
            f"{len(core_points_deg)} unique core cashpoints."
        )
        return core_points_deg

    def _fit_account_velocity_model(
        self,
        train_events: pd.DataFrame,
        transactions: pd.DataFrame,
    ) -> IsolationForest:
        """Fits the Account Velocity Isolation Forest across historical training episodes."""
        print("\n[Component B1] Fitting Account Velocity Isolation Forest...")
        tx_dt = _ensure_datetime_series(transactions, "transaction_datetime")
        acc_rows = [
            self._extract_account_velocity_vector(
                ev["account_id"],
                _ensure_timestamp(ev["prediction_datetime"]),
                transactions,
                tx_dt=tx_dt,
            )
            for _, ev in train_events.iterrows()
        ]
        acc_feat_df = pd.DataFrame(acc_rows, columns=ACCOUNT_VELOCITY_FEATURE_COLUMNS)

        model = IsolationForest(
            n_estimators=IFOREST_N_ESTIMATORS,
            contamination=IFOREST_CONTAMINATION,
            random_state=RANDOM_STATE,
            n_jobs=-1,
        )
        model.fit(acc_feat_df)
        print(f"✓ Account Velocity Isolation Forest fitted on {len(acc_feat_df)} training instances.")
        return model

    def _fit_atm_liquidity_model(
        self,
        train_events: pd.DataFrame,
        atm_locations: pd.DataFrame,
        withdrawals: pd.DataFrame,
    ) -> IsolationForest:
        """Fits the ATM Temporal Liquidity Isolation Forest on sampled historical snapshots."""
        print("\n[Component B2] Fitting ATM Temporal Liquidity Isolation Forest...")
        wd_by_atm = {atm_id: grp for atm_id, grp in withdrawals.groupby("atm_id")}
        unique_atms = atm_locations["atm_id"].unique()

        atm_rows: List[List[float]] = []
        for _, ev in train_events.iloc[::ATM_BASELINE_STRIDE].iterrows():
            t0 = _ensure_timestamp(ev["prediction_datetime"])
            window_start = t0 - pd.Timedelta(hours=LIQUIDITY_LOOKBACK_HOURS)
            for atm_id in unique_atms:
                atm_hist = wd_by_atm.get(atm_id)
                sub_prior = (
                    atm_hist[atm_hist["withdrawal_datetime"] <= t0]
                    if atm_hist is not None and not atm_hist.empty
                    else None
                )
                atm_rows.append(self._extract_atm_liquidity_vector(sub_prior, window_start))

        atm_feat_df = pd.DataFrame(atm_rows, columns=ATM_LIQUIDITY_FEATURE_COLUMNS)

        model = IsolationForest(
            n_estimators=IFOREST_N_ESTIMATORS,
            contamination=IFOREST_CONTAMINATION,
            random_state=RANDOM_STATE,
            n_jobs=-1,
        )
        model.fit(atm_feat_df)
        print(f"✓ ATM Liquidity Isolation Forest fitted on {len(atm_feat_df)} baseline terminal records.")
        return model

    def fit(
        self,
        tables: Dict[str, pd.DataFrame],
        events_df: pd.DataFrame,
        train_events_count: int = TRAIN_EVENTS_COUNT,
    ) -> "UnsupervisedFeatureEngine":
        """
        Fits all unsupervised models strictly on historical training events (Events 1-254).
        Guarantees zero data leakage into evaluation or production test sets.
        """
        print("\n" + "=" * 70)
        print("FITTING LEAKAGE-FREE UNSUPERVISED FEATURE MODELS (EVENTS 1-254)")
        print("=" * 70)

        eligible_events = events_df[events_df["has_next_withdrawal"]].sort_values("prediction_datetime")
        train_events = eligible_events.iloc[:train_events_count]
        train_cutoff = _ensure_timestamp(train_events["prediction_datetime"].max())
        print(f"✓ Training window cutoff datetime: {train_cutoff} ({len(train_events)} events)")

        withdrawals = tables["withdrawals"].copy()
        withdrawals["withdrawal_datetime"] = _ensure_datetime_series(withdrawals, "withdrawal_datetime")
        atm_locations = tables["atm_locations"].copy()
        transactions = tables["transactions"].copy()
        transactions["transaction_datetime"] = _ensure_datetime_series(transactions, "transaction_datetime")

        self.dbscan_core_points_deg = self._fit_dbscan_hotspots(withdrawals, atm_locations, train_cutoff)
        self.iforest_acc = self._fit_account_velocity_model(train_events, transactions)
        self.iforest_atm = self._fit_atm_liquidity_model(train_events, atm_locations, withdrawals)

        if self.artifacts_dir is not None:
            self.save(self.artifacts_dir)

        return self

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------

    def save(self, artifacts_dir: Union[str, Path]) -> None:
        """Persists fitted DBSCAN core points and Isolation Forest estimators."""
        target_dir = Path(artifacts_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        joblib.dump(self.dbscan_core_points_deg, target_dir / self.DBSCAN_ARTIFACT_NAME)
        joblib.dump(self.iforest_acc, target_dir / self.IFOREST_ACC_ARTIFACT_NAME)
        joblib.dump(self.iforest_atm, target_dir / self.IFOREST_ATM_ARTIFACT_NAME)
        print(f"✓ Unsupervised model artifacts saved to {target_dir}")

    def load(self, artifacts_dir: Union[str, Path]) -> "UnsupervisedFeatureEngine":
        """Loads fitted DBSCAN core points and Isolation Forest estimators from disk."""
        source_dir = Path(artifacts_dir)
        dbscan_path = source_dir / self.DBSCAN_ARTIFACT_NAME
        if_acc_path = source_dir / self.IFOREST_ACC_ARTIFACT_NAME
        if_atm_path = source_dir / self.IFOREST_ATM_ARTIFACT_NAME

        if not (dbscan_path.exists() and if_acc_path.exists() and if_atm_path.exists()):
            raise FileNotFoundError(f"Unsupervised artifacts missing in {source_dir}")

        self.dbscan_core_points_deg = joblib.load(dbscan_path)
        self.iforest_acc = joblib.load(if_acc_path)
        self.iforest_atm = joblib.load(if_atm_path)
        return self

    # ------------------------------------------------------------------
    # Inference Scoring Methods
    # ------------------------------------------------------------------

    def compute_dbscan_features(
        self,
        lats: np.ndarray,
        lons: np.ndarray,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """
        Vectorized computation of:
          - dist_to_nearest_hotspot_km: minimum Haversine distance to a DBSCAN core point
          - is_in_fraud_hotspot: 1 if distance <= DBSCAN_HOTSPOT_RADIUS_KM, else 0
        """
        lats_arr = np.asarray(lats, dtype=float)
        lons_arr = np.asarray(lons, dtype=float)
        n_candidates = len(lats_arr)

        if n_candidates == 0:
            return np.empty(0, dtype=float), np.empty(0, dtype=int)

        if self.dbscan_core_points_deg is None or len(self.dbscan_core_points_deg) == 0:
            return (
                np.full(n_candidates, DBSCAN_FALLBACK_DISTANCE_KM, dtype=float),
                np.zeros(n_candidates, dtype=int),
            )

        dists_km = _haversine_distance_matrix_km(
            lats_arr,
            lons_arr,
            self.dbscan_core_points_deg[:, 0],
            self.dbscan_core_points_deg[:, 1],
        )
        min_dists = dists_km.min(axis=1)
        is_hotspot = (min_dists <= DBSCAN_HOTSPOT_RADIUS_KM).astype(int)
        return np.round(min_dists, 4), is_hotspot

    def compute_account_velocity_score(
        self,
        account_id: str,
        pred_time: Union[str, pd.Timestamp],
        transactions_df: pd.DataFrame,
    ) -> float:
        """
        Computes negated Isolation Forest decision score (-decision_function) for an account.
        Positive values indicate elevated short-window fund velocity / fan-in anomalies.
        """
        if self.iforest_acc is None or transactions_df is None or transactions_df.empty:
            return 0.0

        ts = _ensure_timestamp(pred_time)
        feat_vec = self._extract_account_velocity_vector(account_id, ts, transactions_df)
        sample_df = pd.DataFrame([feat_vec], columns=ACCOUNT_VELOCITY_FEATURE_COLUMNS)
        score = -float(self.iforest_acc.decision_function(sample_df)[0])
        return round(score, 4)

    def compute_atm_liquidity_scores(
        self,
        atm_ids: List[str],
        pred_time: Union[str, pd.Timestamp],
        withdrawals_df: pd.DataFrame,
        wd_by_atm: Optional[Dict[str, pd.DataFrame]] = None,
    ) -> np.ndarray:
        """
        Batch-computes negated Isolation Forest decision scores for candidate ATMs at `pred_time`.
        """
        if self.iforest_atm is None or len(atm_ids) == 0:
            return np.zeros(len(atm_ids), dtype=float)

        if withdrawals_df is None or withdrawals_df.empty:
            if wd_by_atm is None:
                return np.zeros(len(atm_ids), dtype=float)

        ts = _ensure_timestamp(pred_time)
        window_start = ts - pd.Timedelta(hours=LIQUIDITY_LOOKBACK_HOURS)

        if wd_by_atm is None:
            if not pd.api.types.is_datetime64_any_dtype(withdrawals_df["withdrawal_datetime"]):
                withdrawals_df = withdrawals_df.copy()
                withdrawals_df["withdrawal_datetime"] = pd.to_datetime(withdrawals_df["withdrawal_datetime"])
            wd_by_atm = {atm_id: grp for atm_id, grp in withdrawals_df.groupby("atm_id")}

        atm_samples: List[List[float]] = []
        for aid in atm_ids:
            sub_wd = wd_by_atm.get(aid)
            sub_prior = (
                sub_wd[sub_wd["withdrawal_datetime"] <= ts]
                if sub_wd is not None and not sub_wd.empty
                else None
            )
            atm_samples.append(self._extract_atm_liquidity_vector(sub_prior, window_start))

        samples_df = pd.DataFrame(atm_samples, columns=ATM_LIQUIDITY_FEATURE_COLUMNS)
        raw_scores = -self.iforest_atm.decision_function(samples_df)
        return np.round(raw_scores, 4)

    def score_candidate_batch(
        self,
        account_id: str,
        pred_time: Union[str, pd.Timestamp],
        candidate_lats: np.ndarray,
        candidate_lons: np.ndarray,
        candidate_atm_ids: List[str],
        transactions_df: Optional[pd.DataFrame],
        withdrawals_df: Optional[pd.DataFrame],
        wd_by_atm: Optional[Dict[str, pd.DataFrame]] = None,
    ) -> Tuple[float, np.ndarray, np.ndarray, np.ndarray]:
        """
        Computes all unsupervised candidate signals in a single coordinated call:
          (account_velocity_score, hotspot_dists_km, in_hotspot_flags, atm_liquidity_scores).
        """
        ts = _ensure_timestamp(pred_time)
        acc_velocity = self.compute_account_velocity_score(account_id, ts, transactions_df)
        hotspot_dists, in_hotspots = self.compute_dbscan_features(candidate_lats, candidate_lons)
        atm_liq_scores = self.compute_atm_liquidity_scores(
            candidate_atm_ids,
            ts,
            withdrawals_df,
            wd_by_atm=wd_by_atm,
        )
        return acc_velocity, hotspot_dists, in_hotspots, atm_liq_scores


def compute_unsupervised_candidate_features(
    engine: Optional[UnsupervisedFeatureEngine],
    account_id: str,
    pred_time: Union[str, pd.Timestamp],
    candidate_lats: np.ndarray,
    candidate_lons: np.ndarray,
    candidate_atm_ids: List[str],
    transactions_df: Optional[pd.DataFrame],
    withdrawals_df: Optional[pd.DataFrame],
    wd_by_atm: Optional[Dict[str, pd.DataFrame]] = None,
) -> Tuple[float, np.ndarray, np.ndarray, np.ndarray]:
    """
    Safe inference wrapper around `UnsupervisedFeatureEngine.score_candidate_batch`.
    Returns neutral fallback values if the unsupervised engine is unavailable.
    """
    n_candidates = len(candidate_atm_ids)
    if engine is None:
        return (
            0.0,
            np.full(n_candidates, DBSCAN_FALLBACK_DISTANCE_KM, dtype=float),
            np.zeros(n_candidates, dtype=int),
            np.zeros(n_candidates, dtype=float),
        )

    return engine.score_candidate_batch(
        account_id=account_id,
        pred_time=pred_time,
        candidate_lats=candidate_lats,
        candidate_lons=candidate_lons,
        candidate_atm_ids=candidate_atm_ids,
        transactions_df=transactions_df,
        withdrawals_df=withdrawals_df,
        wd_by_atm=wd_by_atm,
    )


def load_unsupervised_engine(
    primary_dir: Union[str, Path],
    fallback_dir: Optional[Union[str, Path]] = None,
) -> Optional[UnsupervisedFeatureEngine]:
    """
    Attempts to load pre-trained unsupervised artifacts from `primary_dir`
    (with optional fallback directory), returning None on failure.
    """
    candidate_dirs = [Path(primary_dir)]
    if fallback_dir is not None and Path(fallback_dir) != Path(primary_dir):
        candidate_dirs.append(Path(fallback_dir))

    engine = UnsupervisedFeatureEngine(artifacts_dir=candidate_dirs[0])
    for artifact_dir in candidate_dirs:
        try:
            engine.load(artifact_dir)
            engine.artifacts_dir = artifact_dir
            return engine
        except FileNotFoundError:
            continue
        except Exception:
            continue
    return None
