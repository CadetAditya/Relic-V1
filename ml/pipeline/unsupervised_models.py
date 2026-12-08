"""
Unsupervised Feature Engineering Module for RELIC
Integrates DBSCAN (Spatial Hotspot Clustering) and Isolation Forest (Velocity & Liquidity Anomaly)
Strictly Leakage-Free: Fitted exclusively on historical training events (Events 1-254).
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union
import numpy as np
import pandas as pd
import joblib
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

    def fit(
        self,
        tables: dict,
        events_df: pd.DataFrame,
        train_events_count: int = 254
    ):
        """
        Fits all unsupervised models strictly on historical training events (Events 1-254).
        Guarantees zero data leakage into evaluation or production test sets.
        """
        print("\n" + "=" * 70)
        print("FITTING LEAKAGE-FREE UNSUPERVISED FEATURE MODELS (EVENTS 1-254)")
        print("=" * 70)

        # 1. Determine training cutoff
        eligible_events = events_df[events_df["has_next_withdrawal"]].sort_values("prediction_datetime")
        train_events = eligible_events.iloc[:train_events_count]
        train_cutoff = train_events["prediction_datetime"].max()
        print(f"✓ Training window cutoff datetime: {train_cutoff} ({len(train_events)} events)")

        withdrawals = tables["withdrawals"].copy()
        withdrawals["withdrawal_datetime"] = _ensure_datetime_series(withdrawals, "withdrawal_datetime")
        atm_locations = tables["atm_locations"].copy()
        transactions = tables["transactions"].copy()
        transactions["transaction_datetime"] = _ensure_datetime_series(transactions, "transaction_datetime")

        self.dbscan_core_points_deg = self._fit_dbscan_hotspots(
            withdrawals, atm_locations, _ensure_timestamp(train_cutoff)
        )

        # ----------------------------------------------------------------------
        # B1. Isolation Forest: Account Velocity Anomaly
        # Features: [tx_count_last_2h, incoming_amount_sum, unique_senders_count, avg_inter_tx_seconds]
        # ----------------------------------------------------------------------
        print("\n[Component B1] Fitting Account Velocity Isolation Forest...")
        acc_feat_rows = []
        for _, ev in train_events.iterrows():
            acc_id = ev["account_id"]
            t0 = ev["prediction_datetime"]
            t_start = t0 - pd.Timedelta(hours=2)

            sub_tx = transactions[
                (transactions["receiver_account_id"] == acc_id) &
                (transactions["transaction_datetime"] >= t_start) &
                (transactions["transaction_datetime"] <= t0)
            ]

            tx_count = len(sub_tx)
            amount_sum = float(sub_tx["amount"].sum()) if not sub_tx.empty else 0.0
            unique_senders = int(sub_tx["sender_account_id"].nunique()) if not sub_tx.empty else 0
            if tx_count > 1:
                diffs = sub_tx.sort_values("transaction_datetime")["transaction_datetime"].diff().dt.total_seconds().dropna()
                avg_inter = float(diffs.mean()) if not diffs.empty else 0.0
            else:
                avg_inter = 0.0

            acc_feat_rows.append([tx_count, amount_sum, unique_senders, avg_inter])

        acc_feat_df = pd.DataFrame(
            acc_feat_rows,
            columns=["tx_count_last_2h", "incoming_amount_sum", "unique_senders_count", "avg_inter_tx_seconds"]
        )

        self.iforest_acc = IsolationForest(
            n_estimators=IFOREST_N_ESTIMATORS,
            contamination=IFOREST_CONTAMINATION,
            random_state=RANDOM_STATE,
            n_jobs=-1
        )
        self.iforest_acc.fit(acc_feat_df)
        print(f"✓ Account Velocity Isolation Forest fitted on {len(acc_feat_df)} training instances.")

        # ----------------------------------------------------------------------
        # B2. Isolation Forest: ATM Temporal Liquidity Anomaly
        # Features: [withdrawals_last_3h, off_peak_night_ratio, avg_withdrawal_size_at_atm]
        # ----------------------------------------------------------------------
        print("\n[Component B2] Fitting ATM Temporal Liquidity Isolation Forest...")
        atm_feat_rows = []
        # Sample across active train events and ATMs to capture baseline liquidity profiles
        for _, ev in train_events.iloc[::ATM_BASELINE_STRIDE].iterrows():
            t0 = ev["prediction_datetime"]
            t_3h = t0 - pd.Timedelta(hours=LIQUIDITY_LOOKBACK_HOURS)
            for atm_id in atm_locations["atm_id"].unique():
                sub_wd = withdrawals[
                    (withdrawals["atm_id"] == atm_id) &
                    (withdrawals["withdrawal_datetime"] <= t0)
                ]
                w_3h = len(sub_wd[sub_wd["withdrawal_datetime"] >= t_3h])
                if not sub_wd.empty:
                    hours = sub_wd["withdrawal_datetime"].dt.hour
                    night_ratio = float(((hours >= 22) | (hours < 6)).mean())
                    avg_size = float(sub_wd["amount"].mean())
                else:
                    night_ratio = 0.0
                    avg_size = 0.0
                atm_feat_rows.append([w_3h, night_ratio, avg_size])

        atm_feat_df = pd.DataFrame(
            atm_feat_rows,
            columns=["withdrawals_last_3h", "off_peak_night_ratio", "avg_withdrawal_size_at_atm"]
        )

        self.iforest_atm = IsolationForest(
            n_estimators=IFOREST_N_ESTIMATORS,
            contamination=IFOREST_CONTAMINATION,
            random_state=RANDOM_STATE,
            n_jobs=-1
        )
        self.iforest_atm.fit(atm_feat_df)
        print(f"✓ ATM Liquidity Isolation Forest fitted on {len(atm_feat_df)} baseline terminal records.")

        if self.artifacts_dir:
            self.save(self.artifacts_dir)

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
        pred_time: pd.Timestamp,
        transactions_df: pd.DataFrame
    ) -> float:
        """
        Computes shifted anomaly score -iforest_acc.decision_function(...) for an account.
        Higher positive score indicates higher velocity anomaly.
        """
        if self.iforest_acc is None:
            return 0.0

        if not isinstance(pred_time, pd.Timestamp):
            pred_time = pd.to_datetime(pred_time)

        t_start = pred_time - pd.Timedelta(hours=2)

        if not pd.api.types.is_datetime64_any_dtype(transactions_df["transaction_datetime"]):
            tx_dt = pd.to_datetime(transactions_df["transaction_datetime"])
        else:
            tx_dt = transactions_df["transaction_datetime"]

        sub_mask = (
            (transactions_df["receiver_account_id"] == account_id) &
            (tx_dt >= t_start) &
            (tx_dt <= pred_time)
        )
        sub_tx = transactions_df[sub_mask]

        tx_count = len(sub_tx)
        amount_sum = float(sub_tx["amount"].sum()) if not sub_tx.empty else 0.0
        unique_senders = int(sub_tx["sender_account_id"].nunique()) if not sub_tx.empty else 0
        if tx_count > 1:
            diffs = tx_dt[sub_mask].sort_values().diff().dt.total_seconds().dropna()
            avg_inter = float(diffs.mean()) if not diffs.empty else 0.0
        else:
            avg_inter = 0.0

        sample_df = pd.DataFrame(
            [[tx_count, amount_sum, unique_senders, avg_inter]],
            columns=["tx_count_last_2h", "incoming_amount_sum", "unique_senders_count", "avg_inter_tx_seconds"]
        )
        score = - float(self.iforest_acc.decision_function(sample_df)[0])
        return round(score, 4)

    def compute_atm_liquidity_scores(
        self,
        atm_ids: list,
        pred_time: pd.Timestamp,
        withdrawals_df: pd.DataFrame,
        wd_by_atm: Optional[dict] = None
    ) -> np.ndarray:
        """
        Batch computes shifted anomaly scores for candidate ATMs at pred_time.
        """
        if self.iforest_atm is None or len(atm_ids) == 0:
            return np.zeros(len(atm_ids))

        if not isinstance(pred_time, pd.Timestamp):
            pred_time = pd.to_datetime(pred_time)

        t_3h = pred_time - pd.Timedelta(hours=3)
        atm_samples = []

        if wd_by_atm is None:
            if not pd.api.types.is_datetime64_any_dtype(withdrawals_df["withdrawal_datetime"]):
                withdrawals_df = withdrawals_df.copy()
                withdrawals_df["withdrawal_datetime"] = pd.to_datetime(withdrawals_df["withdrawal_datetime"])
            wd_by_atm = {k: v for k, v in withdrawals_df.groupby("atm_id")}

        for aid in atm_ids:
            sub_wd = wd_by_atm.get(aid)
            if sub_wd is not None and not sub_wd.empty:
                sub_prior = sub_wd[sub_wd["withdrawal_datetime"] <= pred_time]
                if not sub_prior.empty:
                    w_3h = int((sub_prior["withdrawal_datetime"] >= t_3h).sum())
                    hours = sub_prior["withdrawal_datetime"].dt.hour
                    night_ratio = float(((hours >= 22) | (hours < 6)).mean())
                    avg_size = float(sub_prior["amount"].mean())
                else:
                    w_3h, night_ratio, avg_size = 0, 0.0, 0.0
            else:
                w_3h, night_ratio, avg_size = 0, 0.0, 0.0
            atm_samples.append([w_3h, night_ratio, avg_size])

        samples_df = pd.DataFrame(
            atm_samples,
            columns=["withdrawals_last_3h", "off_peak_night_ratio", "avg_withdrawal_size_at_atm"]
        )
        raw_scores = - self.iforest_atm.decision_function(samples_df)
        return np.round(raw_scores, 4)
