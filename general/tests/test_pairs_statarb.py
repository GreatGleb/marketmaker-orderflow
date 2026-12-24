"""Парный арбитраж: регрессия окна, ADF, исполнение и знак ног.

Голые assert, без pytest. Сеть, база и архив не нужны.

Стерегут то, что сдвигает результат молча: регрессию, которая видит
будущие свечи, ADF, пропускающий случайное блуждание, вход по цене
сигнальной свечи и перепутанные лонг и шорт при Z < 0.
"""
import numpy as np
import pandas as pd

from app.scripts.pairs_statarb import (
    EG_CRITICAL_5,
    LEG_COST_PERCENT,
    adf_t,
    rolling_fit,
    simulate,
    splice_pol,
)


def test_rolling_fit_matches_polyfit_and_ignores_future():
    rng = np.random.default_rng(1)
    x = np.cumsum(rng.normal(size=300)) * 0.01 + 5
    y = 0.3 + 1.7 * x + rng.normal(size=300) * 0.01
    alpha, beta, sigma, z = rolling_fit(y, x, 100)
    b, a = np.polyfit(x[100:200], y[100:200], 1)
    assert abs(beta[199] - b) < 1e-8 and abs(alpha[199] - a) < 1e-8
    residual = y[100:200] - a - b * x[100:200]
    assert abs(sigma[199] - residual.std(ddof=2)) < 1e-8
    assert abs(z[199] - residual[-1] / residual.std(ddof=2)) < 1e-8
    # Будущее не влияет на прошлое окно.
    y2 = y.copy()
    y2[250:] += 10
    assert abs(rolling_fit(y2, x, 100)[1][199] - beta[199]) < 1e-12
    assert np.isnan(beta[98])


def test_adf_separates_stationary_from_random_walk():
    rng = np.random.default_rng(7)
    noise = rng.normal(size=400)
    walk = np.cumsum(noise)
    ar = np.zeros(400)
    for i in range(1, 400):
        ar[i] = 0.5 * ar[i - 1] + noise[i]
    assert adf_t(ar - ar.mean()) < EG_CRITICAL_5
    assert adf_t(walk - walk.mean()) > EG_CRITICAL_5


def test_simulate_long_cheap_leg_next_open():
    # Одна пара, β = 1, σ = 0.01. На свече 0 Z = −3 (A дешёвая) —
    # лонг A, шорт B по открытию свечи 1; на свече 2 Z = +0.1 — выход
    # по открытию свечи 3.
    bars = 4
    ca = np.array([[100.0], [101.0], [102.0], [102.0]])
    cb = np.full((bars, 1), 100.0)
    oa = np.array([[100.0], [100.5], [101.5], [103.0]])
    ob = np.full((bars, 1), 100.0)
    alpha = np.zeros((bars, 1))
    z = np.array([[-3.0], [-1.0], [0.1], [0.0]])
    # Перед ними — 200 свечей истории со стационарным спредом, чтобы ADF
    # на окне входа пропустил сделку.
    rng = np.random.default_rng(3)
    pre = 200
    noise = np.zeros(pre)
    for i in range(1, pre):
        noise[i] = 0.3 * noise[i - 1] + rng.normal() * 0.001
    base = np.full(pre, 100.0)
    ca = np.vstack([(base * np.exp(noise)).reshape(-1, 1), ca])
    cb = np.vstack([base.reshape(-1, 1), cb])
    oa = np.vstack([ca[:pre], oa])
    ob = np.vstack([cb[:pre], ob])
    zeros = np.zeros((pre + bars, 1))
    alpha = np.vstack([np.zeros((pre, 1)), alpha])
    beta = np.ones((pre + bars, 1))
    sigma = np.full((pre + bars, 1), 0.01)
    z = np.vstack([np.zeros((pre, 1)), z])
    window = 100
    equity, trades, (candidates, rejected) = simulate(
        ca, cb, oa, ob, zeros, zeros, alpha, beta, sigma, z,
        window, 2.0, pre, pre + bars,
    )
    assert (candidates, rejected) == (1, 0), (candidates, rejected)
    assert len(trades) == 1
    pair, side, entry_bar, exit_bar, gross, cost, funding = trades[0]
    assert (side, entry_bar, exit_bar) == (1, pre + 1, pre + 3)
    size = 0.01 / ((4.0 - 3.0) * 0.01)          # = 1 капитал на ногу A …
    size = min(size, 1.0 / 2)                    # … режется до 1× на пару
    qa, qb = size / 100.5, -size / 100.0
    assert abs(gross - (qa * (103.0 - 100.5) + qb * 0)) < 1e-12
    half = LEG_COST_PERCENT / 200
    expected_cost = 2 * size * half + (abs(qa) * 103.0 + abs(qb) * 100.0) * half
    assert abs(cost - expected_cost) < 1e-12 and funding == 0


def test_splice_pol():
    index = pd.date_range("2024-09-01", periods=4, freq="1h")
    close = pd.DataFrame({"MATICUSDT": [1.0, 1.1, np.nan, np.nan],
                          "POLUSDT": [np.nan, 1.09, 1.2, 1.3]}, index=index)
    assert splice_pol(close).tolist() == [1.0, 1.1, 1.2, 1.3]


def main():
    test_rolling_fit_matches_polyfit_and_ignores_future()
    test_adf_separates_stationary_from_random_walk()
    test_simulate_long_cheap_leg_next_open()
    test_splice_pol()
    print("Проверки парного арбитража прошли.")


if __name__ == "__main__":
    main()
