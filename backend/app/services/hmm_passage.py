"""隐状态 + 首达概率（论文《隐马尔可夫条件交易》的可落地子集）。

核心问题不是"现在像不像上涨状态"，而是：
    在给定 G / L / H 与成本下，**先到 +G 还是先到 -L** 的概率是多少，够不够补偿。

模块只做三件事：
1. 对单只股票的历史日收益拟合 K 状态高斯 HMM（EM）。
2. 用前向滤波得到**因果**状态后验 π_t（不做平滑，避免用到未来数据）。
3. 把 (价格格子 × 隐状态) 建成吸收马尔可夫链，递推得到首达概率：
      pT = P(先到 +G)   pS = P(先到 -L)   p0 = P(H 步内都没触发)
   并给出命题 1 的胜率阈值与净期望。

论文命题 4 的提醒：若各状态漂移都为零，则 pT = L/(G+L)、净期望恰为 0——
隐状态本身不创造方向性 alpha，只改变风险与到达时间。所以本模块的用途是
**校准"需要多高胜率才值得做"**，而不是凭空产生优势。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

_EPS = 1e-9


@dataclass
class HmmModel:
    A: np.ndarray        # (K,K) 转移矩阵
    mu: np.ndarray       # (K,) 各状态日均收益
    sigma: np.ndarray    # (K,) 各状态日波动
    pi0: np.ndarray      # (K,) 初始分布

    @property
    def k(self) -> int:
        return int(self.A.shape[0])


def _emission_logpdf(x: np.ndarray, mu: np.ndarray, sigma: np.ndarray) -> np.ndarray:
    """(T,K) 对数似然。"""
    var = np.maximum(sigma ** 2, _EPS)
    return -0.5 * (np.log(2 * np.pi * var)[None, :] + (x[:, None] - mu[None, :]) ** 2 / var[None, :])


def _forward(x: np.ndarray, A: np.ndarray, mu: np.ndarray, sigma: np.ndarray, pi0: np.ndarray):
    """前向算法，返回 (loglik, alpha(T,K), scale(T,))。"""
    T, K = len(x), A.shape[0]
    logb = _emission_logpdf(x, mu, sigma)
    b = np.exp(logb - logb.max(axis=1, keepdims=True))
    alpha = np.zeros((T, K))
    scale = np.zeros(T)
    a = pi0 * b[0]
    s = a.sum()
    scale[0] = s
    alpha[0] = a / (s + _EPS)
    for t in range(1, T):
        a = (alpha[t - 1] @ A) * b[t]
        s = a.sum()
        scale[t] = s
        alpha[t] = a / (s + _EPS)
    loglik = float(np.log(scale + _EPS).sum())
    return loglik, alpha, scale


def fit_hmm(returns: np.ndarray, k: int = 2, n_iter: int = 40, seed: int = 7) -> HmmModel:
    """单变量高斯 HMM 的 EM 拟合（对角协方差）。"""
    x = np.asarray(returns, dtype=float)
    x = x[np.isfinite(x)]
    if x.size < 60:
        # 样本太少 → 退化为单状态
        return HmmModel(
            A=np.eye(1),
            mu=np.array([float(x.mean()) if x.size else 0.0]),
            sigma=np.array([float(x.std() + 1e-4) if x.size else 0.02]),
            pi0=np.array([1.0]),
        )

    rng = np.random.default_rng(seed)
    k = max(1, min(k, max(1, x.size // 40)))

    # 用分位数初始化均值，方差取全局
    qs = np.linspace(0.15, 0.85, k + 2)[1:-1] if k > 1 else np.array([0.5])
    mu = np.quantile(x, qs)
    sigma = np.full(k, x.std() + 1e-4)
    A = np.full((k, k), 0.15 / max(1, k - 1)) if k > 1 else np.ones((1, 1))
    if k > 1:
        np.fill_diagonal(A, 0.85)
        A = A / A.sum(axis=1, keepdims=True)
    pi0 = np.full(k, 1.0 / k) + rng.normal(0, 1e-3, k).clip(0, None)
    pi0 = pi0 / pi0.sum()

    prev_ll = -np.inf
    for _ in range(n_iter):
        ll, alpha, scale = _forward(x, A, mu, sigma, pi0)
        # 后向
        T = len(x)
        logb = _emission_logpdf(x, mu, sigma)
        b = np.exp(logb - logb.max(axis=1, keepdims=True))
        beta = np.ones((T, k))
        for t in range(T - 2, -1, -1):
            v = (A @ (b[t + 1] * beta[t + 1])) / (scale[t + 1] + _EPS)
            beta[t] = v / (v.sum() + _EPS)

        gamma = alpha * beta
        gamma /= gamma.sum(axis=1, keepdims=True) + _EPS

        xi_sum = np.zeros((k, k))
        for t in range(T - 1):
            num = alpha[t][:, None] * A * (b[t + 1] * beta[t + 1])[None, :]
            xi_sum += num / (num.sum() + _EPS)

        A = xi_sum / (xi_sum.sum(axis=1, keepdims=True) + _EPS)
        w = gamma.sum(axis=0) + _EPS
        mu = (gamma * x[:, None]).sum(axis=0) / w
        var = (gamma * (x[:, None] - mu[None, :]) ** 2).sum(axis=0) / w
        sigma = np.sqrt(np.maximum(var, 1e-8))
        pi0 = gamma[0] / gamma[0].sum()

        if abs(ll - prev_ll) < 1e-5:
            break
        prev_ll = ll

    order = np.argsort(mu)  # 按漂移从低到高排序，状态编号才有可比语义
    return HmmModel(A=A[np.ix_(order, order)], mu=mu[order], sigma=sigma[order], pi0=pi0[order])


def filter_probs(model: HmmModel, returns: np.ndarray) -> np.ndarray:
    """因果前向滤波：返回 (T,K)，第 t 行只用 0..t 的观测。"""
    x = np.asarray(returns, dtype=float)
    ok = np.isfinite(x)
    x = np.where(ok, x, 0.0)
    _, alpha, _ = _forward(x, model.A, model.mu, model.sigma, model.pi0)
    out = alpha.copy()
    out[~ok] = np.nan
    return out


def first_passage(
    model: HmmModel,
    pi_t: np.ndarray,
    sigma_ref: float,
    *,
    gain_pct: float,
    loss_pct: float,
    horizon: int,
    cost_pct: float = 0.0012,
    timeout_ret_pct: float = 0.0,
) -> dict:
    """在 (价格格子 × 隐状态) 上递推首达概率。

    价格每步 ±1 格，格子宽度取 sigma_ref（默认用该股近期日波动）。
    上限 gain_pct、下限 loss_pct 各自转成格数。
    """
    sigma_ref = float(max(sigma_ref, 1e-4))
    step = sigma_ref
    n_up = max(1, int(round(gain_pct / step)))
    n_dn = max(1, int(round(loss_pct / step)))
    k = model.k

    # 每状态每日上行概率：把漂移折进 ±1 的随机游走
    up = np.clip(0.5 + model.mu / (2 * step), 0.0, 1.0)

    # 状态向量：level ∈ [-n_dn, +n_up]，共 n_levels 格；边界外为吸收
    levels = np.arange(-n_dn, n_up + 1)
    n_lvl = len(levels)

    # 分布 shape (k, n_lvl)
    p = np.zeros((k, n_lvl))
    p[:, np.where(levels == 0)[0][0]] = pi_t

    p_tp = 0.0
    p_sl = 0.0

    for _ in range(int(max(1, horizon))):
        # 先做状态转移，再按各状态的上行概率移动一格
        q = (p.T @ model.A).T       # (k, n_lvl)
        nxt = np.zeros_like(q)
        for i in range(k):
            u = up[i]
            row = q[i]
            up_part = row * u      # 上移一格
            dn_part = row * (1 - u)
            # 上移：level +1
            nxt[i, 1:] += up_part[:-1]
            p_tp += float(up_part[-1])      # 从最高格再上一步 → 触及 +G
            # 下移：level -1
            nxt[i, :-1] += dn_part[1:]
            p_sl += float(dn_part[0])
        p = nxt

    p0 = float(p.sum())
    total = p_tp + p_sl + p0
    if total > 0:
        p_tp, p_sl, p0 = p_tp / total, p_sl / total, p0 / total

    ev = gain_pct * p_tp - loss_pct * p_sl + timeout_ret_pct * p0 - cost_pct
    threshold = (loss_pct + cost_pct - p0 * (loss_pct + timeout_ret_pct)) / (gain_pct + loss_pct)

    return {
        "p_tp": round(p_tp, 4),
        "p_sl": round(p_sl, 4),
        "p_timeout": round(p0, 4),
        "expected_pct": round(ev * 100, 3),
        "required_p_tp": round(threshold, 4),
        "edge": round(p_tp - threshold, 4),
        "levels_up": n_up,
        "levels_down": n_dn,
        "step_pct": round(step * 100, 3),
    }
