"""
Evaluation-only detectors, kept for the comparison scripts (scripts/fp_eval.py, m7_eval.py,
m10_scorecard.py): the old m3 detector (centroid + Isolation Forest, used by main.py from M3 to
M6), the knn registry entry, and the 5-feature Isolation Forest candidate. None of it runs in
production. Moved word for word out of the engine's detector.py in phase 28 (L1), so the engine
that local mode ships has no scikit-learn and no server imports.
"""
import math

import numpy as np

from detector import K, REFUSAL_RE, baseline_stats, is_refusal_or_empty, knn_distance, knn_threshold, unit  # noqa: F401  (the engine)


# ---------------------------------------------------------------- m3 (old) ---

def m3_fit(baseline_vectors):
    from embeddings import build_baseline, find_threshold
    from anomaly_detector import ShiftLensDetector
    b = np.asarray(baseline_vectors, dtype=np.float32)
    centroid = build_baseline(b)
    det = ShiftLensDetector()
    det.train(b)
    return {"centroid": centroid, "threshold": find_threshold(b, baseline=centroid), "forest": det}


def m3_flag(model, vector):
    from embeddings import compute_similarity
    sim = compute_similarity(vector, model["centroid"])
    return bool(sim < model["threshold"] or model["forest"].predict(vector)["is_anomaly"])


# ---------------------------------------------------------- kNN (M6, M7) ---

def knn_fit(baseline_vectors):
    b = unit(baseline_vectors)
    return {"baseline": b, **knn_threshold(b)}


def knn_flag(model, vector):
    return knn_distance(model["baseline"], vector) > model["threshold"]


DETECTORS = {"m3": (m3_fit, m3_flag), "knn": (knn_fit, knn_flag)}


# ------------------------------------------------- 5-feature Isolation Forest ---

def features(stats, distance, text, latency=None, language_changed=False):
    """The 5-feature vector for the Isolation Forest candidate."""
    lat_z = 0.0 if latency is None or stats["lat_mean"] is None else (latency - stats["lat_mean"]) / stats["lat_sd"]
    return [(distance - stats["dist_mean"]) / max(stats["dist_sd"], 1e-6),
            (math.log(max(1, len(text or ""))) - stats["loglen_mean"]) / stats["loglen_sd"],
            float(is_refusal_or_empty(text)), float(language_changed), lat_z]


def if5_fit(feature_rows, seed=42):
    """Isolation Forest on the 5 features. Offline candidate only (scikit-learn
    costs ~118 MB; Render free has 512 MB). M10 decides whether it is kept."""
    from sklearn.ensemble import IsolationForest
    m = IsolationForest(contamination=0.02, n_estimators=200, random_state=seed)
    m.fit(np.asarray(feature_rows, dtype=np.float32))
    return m


def if5_flag(model, feature_row):
    return bool(model.predict(np.asarray([feature_row], dtype=np.float32))[0] == -1)
