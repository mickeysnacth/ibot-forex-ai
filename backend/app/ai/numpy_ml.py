"""Self-contained ML algorithms (NumPy only).

The runtime target (Android/PRoot on Python 3.14, musl) has no prebuilt
scikit-learn wheel, so the project ships its own small, well-tested
implementations of the models it needs:

* ``HistGradientBoostingClassifier`` - histogram-based gradient boosted
  decision trees for 3-class softmax classification, with optional early
  stopping on a time-ordered validation set.
* ``LogisticRegressionClassifier`` - multinomial logistic regression baseline.
* ``TemperatureCalibrator`` - calibrates raw model scores on a held-out set
  so the displayed confidence is a calibrated probability, not an arbitrary
  number.

Class order is always ["sell", "neutral", "buy"].
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

CLASSES = ["sell", "neutral", "buy"]
SELL, NEUTRAL, BUY = 0, 1, 2


def softmax(logits: np.ndarray) -> np.ndarray:
    z = logits - np.max(logits, axis=1, keepdims=True)
    e = np.exp(z)
    return e / np.sum(e, axis=1, keepdims=True)


def _onehot(y: np.ndarray, k: int = 3) -> np.ndarray:
    out = np.zeros((len(y), k), dtype=np.float64)
    out[np.arange(len(y)), y] = 1.0
    return out


def log_loss(probs: np.ndarray, y: np.ndarray) -> float:
    p = np.clip(probs[np.arange(len(y)), y], 1e-12, 1.0)
    return float(-np.mean(np.log(p)))


def accuracy(probs: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean(np.argmax(probs, axis=1) == y))


def confusion_matrix(probs: np.ndarray, y: np.ndarray, k: int = 3) -> list[list[int]]:
    pred = np.argmax(probs, axis=1)
    m = [[0] * k for _ in range(k)]
    for t, p in zip(y, pred):
        m[int(t)][int(p)] += 1
    return m


def balanced_accuracy(probs: np.ndarray, y: np.ndarray, k: int = 3) -> float:
    cm = np.array(confusion_matrix(probs, y, k), dtype=np.float64)
    recalls = []
    for c in range(k):
        total = cm[c].sum()
        if total > 0:
            recalls.append(cm[c, c] / total)
    return float(np.mean(recalls)) if recalls else 0.0


def macro_f1(probs: np.ndarray, y: np.ndarray, k: int = 3) -> float:
    cm = np.array(confusion_matrix(probs, y, k), dtype=np.float64)
    f1s = []
    for c in range(k):
        tp = cm[c, c]
        fp = cm[:, c].sum() - tp
        fn = cm[c, :].sum() - tp
        denom = 2 * tp + fp + fn
        f1s.append(float(2 * tp / denom) if denom > 0 else 0.0)
    return float(np.mean(f1s)) if f1s else 0.0


def brier_score(probs: np.ndarray, y: np.ndarray, k: int = 3) -> float:
    oh = _onehot(y, k)
    return float(np.mean(np.sum((probs - oh) ** 2, axis=1)))


def calibration_error(probs: np.ndarray, y: np.ndarray, bins: int = 10) -> tuple[float, list[dict]]:
    """Expected calibration error + reliability table (top-label confidence)."""
    conf = np.max(probs, axis=1)
    pred = np.argmax(probs, axis=1)
    correct = (pred == y).astype(np.float64)
    n = len(y)
    ece = 0.0
    table = []
    edges = np.linspace(0.0, 1.0, bins + 1)
    for b in range(bins):
        lo, hi = edges[b], edges[b + 1]
        mask = (conf > lo) & (conf <= hi) if b > 0 else (conf >= lo) & (conf <= hi)
        cnt = int(mask.sum())
        if cnt == 0:
            continue
        avg_conf = float(conf[mask].mean())
        acc = float(correct[mask].mean())
        ece += (cnt / n) * abs(acc - avg_conf)
        table.append({"bin": [round(float(lo), 2), round(float(hi), 2)], "count": cnt, "avg_confidence": round(avg_conf, 4), "accuracy": round(acc, 4)})
    return float(ece), table


def classification_metrics(probs: np.ndarray, y: np.ndarray, k: int = 3) -> dict:
    ece, table = calibration_error(probs, y)
    return {
        "n": int(len(y)),
        "accuracy": round(accuracy(probs, y), 4),
        "balanced_accuracy": round(balanced_accuracy(probs, y, k), 4),
        "macro_f1": round(macro_f1(probs, y, k), 4),
        "log_loss": round(log_loss(probs, y), 4),
        "brier": round(brier_score(probs, y, k), 4),
        "ece": round(ece, 4),
        "confusion": confusion_matrix(probs, y, k),
        "reliability": table,
        "class_counts": [int((y == c).sum()) for c in range(k)],
    }


# ---------------------------------------------------------------------------
# Histogram gradient boosting
# ---------------------------------------------------------------------------
class HistGradientBoostingClassifier:
    def __init__(
        self,
        n_estimators: int = 120,
        learning_rate: float = 0.07,
        max_depth: int = 3,
        min_samples_leaf: int = 40,
        l2_regularization: float = 1.0,
        max_bins: int = 64,
        subsample: float = 0.85,
        random_state: int = 42,
        n_classes: int = 3,
    ):
        self.n_estimators = int(n_estimators)
        self.learning_rate = float(learning_rate)
        self.max_depth = int(max_depth)
        self.min_samples_leaf = int(min_samples_leaf)
        self.l2_regularization = float(l2_regularization)
        self.max_bins = int(max_bins)
        self.subsample = float(subsample)
        self.random_state = int(random_state)
        self.n_classes = int(n_classes)
        self.edges_: list[np.ndarray] = []
        self.trees_: list[list[dict]] = []  # iteration -> class trees
        self.best_iteration_: int = 0
        self.n_features_: int = 0
        self.feature_importances_: np.ndarray = np.array([])
        self._gain_sum: np.ndarray = np.array([])

    # -- binning ---------------------------------------------------------
    def _fit_bins(self, X: np.ndarray) -> np.ndarray:
        self.n_features_ = X.shape[1]
        self.edges_ = []
        cols = []
        qs = np.linspace(0.0, 1.0, self.max_bins + 1)[1:-1]
        for f in range(self.n_features_):
            col = X[:, f]
            if np.all(np.isfinite(col)) and np.nanstd(col) > 0:
                e = np.unique(np.quantile(col, qs))
            else:
                e = np.array([])
            self.edges_.append(e)
            cols.append(np.searchsorted(e, col, side="right").astype(np.int16))
        return np.stack(cols, axis=1) if cols else np.zeros((len(X), 0), dtype=np.int16)

    def _bin(self, X: np.ndarray) -> np.ndarray:
        cols = [np.searchsorted(self.edges_[f], X[:, f], side="right").astype(np.int16) for f in range(self.n_features_)]
        return np.stack(cols, axis=1)

    # -- tree building ---------------------------------------------------
    def _leaf_value(self, g: np.ndarray, h: np.ndarray) -> float:
        return float(-g.sum() / (h.sum() + self.l2_regularization))

    def _build_tree(self, idx: np.ndarray, depth: int, g: np.ndarray, h: np.ndarray, Xb: np.ndarray, gain_acc: np.ndarray) -> dict:
        n = len(idx)
        if depth >= self.max_depth or n < 2 * self.min_samples_leaf:
            return {"v": self._leaf_value(g[idx], h[idx])}
        g_node = g[idx]
        h_node = h[idx]
        parent_score = float((g_node.sum() ** 2) / (h_node.sum() + self.l2_regularization))
        m = n
        best_gain = 1e-9
        best_f = -1
        best_t = -1
        B = self.max_bins
        for f in range(self.n_features_):
            b = Xb[idx, f]
            cnt = np.bincount(b, minlength=B).astype(np.float64)
            gl = np.bincount(b, weights=g_node, minlength=B)
            hl = np.bincount(b, weights=h_node, minlength=B)
            cl = np.cumsum(cnt)
            GL = np.cumsum(gl)
            HL = np.cumsum(hl)
            GR = g_node.sum() - GL
            HR = h_node.sum() - HL
            valid = (cl >= self.min_samples_leaf) & ((m - cl) >= self.min_samples_leaf)
            if B > 1:
                valid[B - 1] = False
            if not valid.any():
                continue
            score = GL * GL / (HL + self.l2_regularization) + GR * GR / (HR + self.l2_regularization)
            score = np.where(valid, score, -np.inf)
            t = int(np.argmax(score))
            gain = float(score[t]) - parent_score
            if gain > best_gain:
                best_gain = gain
                best_f = f
                best_t = t
        if best_f < 0:
            return {"v": self._leaf_value(g_node, h_node)}
        gain_acc[best_f] += best_gain
        mask = Xb[idx, best_f] <= best_t
        left_idx = idx[mask]
        right_idx = idx[~mask]
        if len(left_idx) == 0 or len(right_idx) == 0:
            return {"v": self._leaf_value(g_node, h_node)}
        return {
            "f": int(best_f),
            "b": int(best_t),
            "l": self._build_tree(left_idx, depth + 1, g, h, Xb, gain_acc),
            "r": self._build_tree(right_idx, depth + 1, g, h, Xb, gain_acc),
        }

    def _tree_output(self, tree: dict, Xb: np.ndarray, out: np.ndarray, mask: np.ndarray, scale: float) -> None:
        if "v" in tree:
            out[mask] += tree["v"] * scale
            return
        f = tree["f"]
        left_mask = mask & (Xb[:, f] <= tree["b"])
        right_mask = mask & ~left_mask
        if left_mask.any():
            self._tree_output(tree["l"], Xb, out, left_mask, scale)
        if right_mask.any():
            self._tree_output(tree["r"], Xb, out, right_mask, scale)

    def _raw(self, Xb: np.ndarray, n_iter: int | None = None) -> np.ndarray:
        n = len(Xb)
        scores = np.zeros((n, self.n_classes), dtype=np.float64)
        iters = self.trees_ if n_iter is None else self.trees_[:n_iter]
        for trees in iters:
            for k in range(self.n_classes):
                out = np.zeros(n, dtype=np.float64)
                self._tree_output(trees[k], Xb, out, np.ones(n, dtype=bool), 1.0)
                scores[:, k] += out
        return scores

    def fit(self, X, y, eval_set=None, early_stopping_rounds: int | None = None) -> "HistGradientBoostingClassifier":
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.int64)
        if len(X) == 0:
            raise ValueError("empty training set")
        X = np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0)
        Xb = self._fit_bins(X)
        n, K = len(y), self.n_classes
        Y = _onehot(y, K)
        rng = np.random.default_rng(self.random_state)
        scores = np.zeros((n, K), dtype=np.float64)
        self.trees_ = []
        self._gain_sum = np.zeros(self.n_features_, dtype=np.float64)
        lr = self.learning_rate
        best_val = math.inf
        best_iter = self.n_estimators
        rounds_without_improvement = 0
        Xv = Xbv = yv = None
        if eval_set is not None and early_stopping_rounds:
            Xv_raw, yv_raw = eval_set
            Xv = np.nan_to_num(np.asarray(Xv_raw, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
            yv = np.asarray(yv_raw, dtype=np.int64)
            Xbv = np.stack([np.searchsorted(self.edges_[f], Xv[:, f], side="right").astype(np.int16) for f in range(self.n_features_)], axis=1)
        for it in range(self.n_estimators):
            p = softmax(scores)
            grad = p - Y
            hess = np.clip(2.0 * p * (1.0 - p), 1e-6, None)
            if self.subsample < 1.0:
                sub = rng.choice(n, max(self.min_samples_leaf * 2, int(n * self.subsample)), replace=False)
            else:
                sub = np.arange(n)
            trees = []
            for k in range(K):
                tree = self._build_tree(sub, 0, grad[:, k], hess[:, k], Xb, self._gain_sum)
                out = np.zeros(n, dtype=np.float64)
                self._tree_output(tree, Xb, out, np.ones(n, dtype=bool), lr)
                scores[:, k] += out
                trees.append(tree)
            self.trees_.append(trees)
            if Xbv is not None:
                val = log_loss(softmax(self._raw(Xbv)), yv)
                if val < best_val - 1e-5:
                    best_val = val
                    best_iter = it + 1
                    rounds_without_improvement = 0
                else:
                    rounds_without_improvement += 1
                    if rounds_without_improvement >= early_stopping_rounds:
                        break
            else:
                best_iter = it + 1
        self.best_iteration_ = max(1, min(best_iter, len(self.trees_)))
        total = self._gain_sum.sum()
        self.feature_importances_ = self._gain_sum / total if total > 0 else np.zeros(self.n_features_)
        return self

    def decision_function(self, X: np.ndarray) -> np.ndarray:
        X = np.nan_to_num(np.asarray(X, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
        return self._raw(self._bin(X), self.best_iteration_)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        return softmax(self.decision_function(X))

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.argmax(self.predict_proba(X), axis=1)


# ---------------------------------------------------------------------------
# Multinomial logistic regression (baseline / alternative)
# ---------------------------------------------------------------------------
class LogisticRegressionClassifier:
    def __init__(self, l2: float = 0.01, learning_rate: float = 0.6, epochs: int = 350, n_classes: int = 3):
        self.l2 = float(l2)
        self.learning_rate = float(learning_rate)
        self.epochs = int(epochs)
        self.n_classes = int(n_classes)
        self.mean_: np.ndarray = np.array([])
        self.std_: np.ndarray = np.array([])
        self.W_: np.ndarray = np.array([])
        self.b_: np.ndarray = np.array([])
        self.feature_importances_: np.ndarray = np.array([])
        self.best_iteration_: int = self.epochs

    def _standardize(self, X: np.ndarray) -> np.ndarray:
        return (np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0) - self.mean_) / self.std_

    def fit(self, X, y, eval_set=None, early_stopping_rounds: int | None = None) -> "LogisticRegressionClassifier":
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.int64)
        X = np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0)
        n, F = X.shape
        K = self.n_classes
        self.mean_ = X.mean(axis=0)
        std = X.std(axis=0)
        self.std_ = np.where(std > 1e-9, std, 1.0)
        Z = (X - self.mean_) / self.std_
        Y = _onehot(y, K)
        W = np.zeros((F, K))
        b = np.zeros(K)
        mW = np.zeros_like(W)
        mb = np.zeros_like(b)
        momentum = 0.9
        best_val = math.inf
        best_params = (W.copy(), b.copy())
        best_iter = self.epochs
        Xv = yv = None
        if eval_set is not None:
            Xv_raw, yv_raw = eval_set
            Xv = (np.nan_to_num(np.asarray(Xv_raw, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0) - self.mean_) / self.std_
            yv = np.asarray(yv_raw, dtype=np.int64)
        stale = 0
        for it in range(1, self.epochs + 1):
            P = softmax(Z @ W + b)
            diff = (P - Y) / n
            gW = Z.T @ diff + self.l2 * W
            gb = diff.sum(axis=0)
            mW = momentum * mW - self.learning_rate * gW
            mb = momentum * mb - self.learning_rate * gb
            W = W + mW
            b = b + mb
            if Xv is not None and early_stopping_rounds:
                val = log_loss(softmax(Xv @ W + b), yv)
                if val < best_val - 1e-5:
                    best_val = val
                    best_params = (W.copy(), b.copy())
                    best_iter = it
                    stale = 0
                else:
                    stale += 1
                    if stale >= early_stopping_rounds:
                        break
            else:
                best_params = (W.copy(), b.copy())
                best_iter = it
        self.W_, self.b_ = best_params
        self.best_iteration_ = best_iter
        imp = np.abs(self.W_).sum(axis=1)
        self.feature_importances_ = imp / imp.sum() if imp.sum() > 0 else imp
        return self

    def decision_function(self, X: np.ndarray) -> np.ndarray:
        Z = self._standardize(np.asarray(X, dtype=np.float64))
        return Z @ self.W_ + self.b_

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        return softmax(self.decision_function(X))

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.argmax(self.predict_proba(X), axis=1)


# ---------------------------------------------------------------------------
# Calibration
# ---------------------------------------------------------------------------
class TemperatureCalibrator:
    """Temperature scaling: p = softmax(logits / T), T fit on held-out data."""

    def __init__(self):
        self.temperature_: float = 1.0
        self.before_: dict = {}
        self.after_: dict = {}

    def fit(self, logits: np.ndarray, y: np.ndarray) -> "TemperatureCalibrator":
        logits = np.asarray(logits, dtype=np.float64)
        y = np.asarray(y, dtype=np.int64)
        self.before_ = classification_metrics(softmax(logits), y)
        if len(y) < 30:
            self.temperature_ = 1.0
            self.after_ = self.before_
            return self
        best_t, best_ll = 1.0, math.inf
        for t in np.exp(np.linspace(math.log(0.25), math.log(5.0), 80)):
            ll = log_loss(softmax(logits / t), y)
            if ll < best_ll:
                best_ll, best_t = ll, float(t)
        self.temperature_ = round(best_t, 4)
        self.after_ = classification_metrics(self.transform(logits), y)
        return self

    def transform(self, logits: np.ndarray) -> np.ndarray:
        return softmax(np.asarray(logits, dtype=np.float64) / self.temperature_)


@dataclass
class CalibratedClassifier:
    estimator: object
    calibrator: TemperatureCalibrator = field(default_factory=TemperatureCalibrator)
    n_features: int = 0
    feature_names: list[str] = field(default_factory=list)
    algorithm: str = "hist_gradient_boosting"

    def decision_function(self, X: np.ndarray) -> np.ndarray:
        return self.estimator.decision_function(X)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        return self.calibrator.transform(self.decision_function(X))

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.argmax(self.predict_proba(X), axis=1)

    @property
    def feature_importances_(self) -> np.ndarray:
        return self.estimator.feature_importances_
