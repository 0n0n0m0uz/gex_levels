# src/gex_levels/gex/gex_calculations.py

from __future__ import annotations

import json
import os
from typing import Iterable

import numpy as np
from scipy.stats import linregress, norm

from gex_levels.config import (
    OUTPUT_DIR,
    RISK_FREE_RATE,
    SKEW_ALPHA,
    WALL_HYSTERESIS,
)
from gex_levels.black_scholes.black_scholes_calcs import bs_delta, bs_gamma


# =============================================================================
# Numerical / model constants
# =============================================================================

MIN_T = 1.0 / (252.0 * 6.5 * 3600.0)   # 1 second of trading time
MIN_IV = 0.005                           # 0.5% minimum IV
MAX_IV = 5.0                             # 500% maximum IV
MIN_SPOT = 1e-12
MIN_STRIKE = 1e-12

GEX_GRID_POINTS = 401
GEX_GRID_LOW = 0.85
GEX_GRID_HIGH = 1.15

SKEW_ATM_LOW = 0.95
SKEW_ATM_HIGH = 1.05
SKEW_MIN_POINTS = 5

VOL_TRIGGER_FRACTION = 0.05

WALL_LOW_QUANTILE = 0.25
WALL_HIGH_QUANTILE = 0.75


# =============================================================================
# Validation helpers
# =============================================================================

def _validate_option_array(arr: np.ndarray) -> np.ndarray:
    """
    Normalize an option matrix to shape (N, 4):

        [strike, OI, T, IV]

    Invalid rows are removed instead of allowing NaN/inf to silently
    propagate into the GEX engine.
    """
    if arr is None:
        return np.empty((0, 4), dtype=float)

    arr = np.asarray(arr, dtype=float)

    if arr.size == 0:
        return np.empty((0, 4), dtype=float)

    if arr.ndim == 1:
        if arr.size != 4:
            raise ValueError("Option array must contain exactly 4 columns.")
        arr = arr.reshape(1, 4)

    if arr.ndim != 2 or arr.shape[1] != 4:
        raise ValueError(
            f"Expected option array with shape (N, 4), got {arr.shape}"
        )

    finite = np.all(np.isfinite(arr), axis=1)
    valid = (
        finite
        & (arr[:, 0] > MIN_STRIKE)
        & (arr[:, 1] >= 0.0)
        & (arr[:, 2] > 0.0)
        & (arr[:, 3] > 0.0)
    )

    out = arr[valid].copy()

    if len(out) == 0:
        return np.empty((0, 4), dtype=float)

    out[:, 2] = np.maximum(out[:, 2], MIN_T)
    out[:, 3] = np.clip(out[:, 3], MIN_IV, MAX_IV)

    return out


def _safe_spot(spot: float) -> float:
    spot = float(spot)

    if not np.isfinite(spot) or spot <= MIN_SPOT:
        raise ValueError(f"Invalid spot price: {spot}")

    return spot


# =============================================================================
# GEX
# =============================================================================

def compute_per_strike_gex(
    arr: np.ndarray,
    spot: float,
    r: float,
    sign: float = 1.0,
) -> dict[float, float]:
    """
    Aggregate dollar gamma exposure per 1% underlying move by strike.

    Formula:

        signed_gamma
        = sign * gamma * OI * 100 * spot² * 0.01

    This function preserves the project's existing public API while adding
    stronger input validation and numerical hygiene.
    """
    arr = _validate_option_array(arr)

    if len(arr) == 0:
        return {}

    spot = _safe_spot(spot)
    r = float(r)
    sign = float(sign)

    K = arr[:, 0]
    OI = arr[:, 1]
    T = arr[:, 2]
    IV = arr[:, 3]

    gamma = np.asarray(
        bs_gamma(spot, K, T, r, IV),
        dtype=float,
    )

    gamma = np.nan_to_num(
        gamma,
        nan=0.0,
        posinf=0.0,
        neginf=0.0,
    )

    gex = sign * gamma * OI * 100.0 * spot * spot * 0.01

    result: dict[float, float] = {}

    for strike, value in zip(K, gex):
        if not np.isfinite(value):
            continue

        strike_f = float(strike)
        result[strike_f] = result.get(strike_f, 0.0) + float(value)

    return result


# =============================================================================
# Dealer Delta Exposure
# =============================================================================

def compute_net_dex(
    calls: np.ndarray,
    puts: np.ndarray,
    spot: float,
    r: float,
) -> tuple[float, str]:
    """
    Compute net dealer delta exposure.

    Convention retained from the original project:

        dealer short calls  -> negative call delta contribution
        dealer long puts    -> positive put delta contribution

    Returns:

        (net_dex, regime)

    where regime is either "dealer_long" or "dealer_short".
    """
    spot = _safe_spot(spot)
    net = 0.0

    datasets: Iterable[tuple[np.ndarray, bool, float]] = (
        (calls, True, -1.0),
        (puts, False, +1.0),
    )

    for arr, is_call, sign in datasets:
        arr = _validate_option_array(arr)

        if len(arr) == 0:
            continue

        K = arr[:, 0]
        OI = arr[:, 1]
        T = arr[:, 2]
        IV = arr[:, 3]

        delta = np.asarray(
            bs_delta(
                spot,
                K,
                T,
                r,
                IV,
                is_call=is_call,
            ),
            dtype=float,
        )

        delta = np.nan_to_num(
            delta,
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        )

        contribution = sign * delta * OI * 100.0
        contribution = np.nan_to_num(
            contribution,
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        )

        net += float(np.sum(contribution))

    regime = "dealer_long" if net >= 0.0 else "dealer_short"

    return float(net), regime


# =============================================================================
# Put / Call Ratio
# =============================================================================

def compute_pcr(
    calls: np.ndarray,
    puts: np.ndarray,
) -> tuple[float, float]:
    """
    Compute:

        PCR_RAW      = put OI / call OI
        PCR_NOTIONAL = sum(put OI * strike) /
                       sum(call OI * strike)
    """
    calls = _validate_option_array(calls)
    puts = _validate_option_array(puts)

    if len(calls) == 0 or len(puts) == 0:
        return 1.0, 1.0

    call_oi = float(np.sum(calls[:, 1]))
    put_oi = float(np.sum(puts[:, 1]))

    call_notional = float(np.sum(calls[:, 1] * calls[:, 0]))
    put_notional = float(np.sum(puts[:, 1] * puts[:, 0]))

    pcr_raw = (
        put_oi / call_oi
        if call_oi > 0.0
        else 1.0
    )

    pcr_notional = (
        put_notional / call_notional
        if call_notional > 0.0
        else 1.0
    )

    return float(pcr_raw), float(pcr_notional)


# =============================================================================
# Max Pain
# =============================================================================

def compute_max_pain(
    calls: np.ndarray,
    puts: np.ndarray,
) -> float:
    """
    Compute the strike minimizing aggregate intrinsic-value payout.
    """
    calls = _validate_option_array(calls)
    puts = _validate_option_array(puts)

    if len(calls) == 0 and len(puts) == 0:
        return 0.0

    call_K = calls[:, 0] if len(calls) else np.empty(0, dtype=float)
    call_OI = calls[:, 1] if len(calls) else np.empty(0, dtype=float)

    put_K = puts[:, 0] if len(puts) else np.empty(0, dtype=float)
    put_OI = puts[:, 1] if len(puts) else np.empty(0, dtype=float)

    candidates = np.unique(
        np.concatenate([call_K, put_K])
    )

    if len(candidates) == 0:
        return 0.0

    settlement = candidates[:, None]

    call_pain = (
        np.maximum(
            settlement - call_K[None, :],
            0.0,
        )
        * call_OI[None, :]
    ).sum(axis=1) if len(call_K) else np.zeros(len(candidates))

    put_pain = (
        np.maximum(
            put_K[None, :] - settlement,
            0.0,
        )
        * put_OI[None, :]
    ).sum(axis=1) if len(put_K) else np.zeros(len(candidates))

    total_pain = call_pain + put_pain

    return float(
        candidates[int(np.argmin(total_pain))]
    )


# =============================================================================
# HVL
# =============================================================================

def compute_hvl(
    call_gex: dict[float, float],
    put_gex: dict[float, float],
) -> float:
    """
    Compute the GEX concentration center using absolute dollar GEX.

    Unlike net GEX, absolute GEX prevents positive and negative exposure
    from cancelling before the location of the concentration is determined.
    """
    combined: dict[float, float] = {}

    for gex_map in (call_gex, put_gex):
        for strike, gex in gex_map.items():
            if not np.isfinite(gex):
                continue

            combined[strike] = (
                combined.get(strike, 0.0)
                + abs(float(gex))
            )

    if not combined:
        return 0.0

    total_weight = float(sum(combined.values()))

    if total_weight <= 0.0:
        return 0.0

    numerator = sum(
        strike * weight
        for strike, weight in combined.items()
    )

    return float(numerator / total_weight)


# =============================================================================
# Gamma Wall Zones
# =============================================================================

def compute_wall_zones(
    gex_dict: dict[float, float],
    spot: float,
    direction: str = "call",
) -> tuple[float, float, float]:
    """
    Identify a gamma wall and its concentration zone.

    Instead of selecting the single largest strike, this method finds the
    25%-75% cumulative concentration interval.

    Returns:

        (wall, wall_low, wall_high)
    """
    spot = _safe_spot(spot)

    if not gex_dict:
        return spot, spot, spot

    direction = direction.lower().strip()

    if direction not in {"call", "put"}:
        raise ValueError(
            "direction must be either 'call' or 'put'"
        )

    if direction == "call":
        strikes = sorted(
            float(s)
            for s, g in gex_dict.items()
            if np.isfinite(g)
            and float(s) >= spot
            and g > 0.0
        )

        total = sum(
            float(gex_dict[s])
            for s in strikes
        )

    else:
        strikes = sorted(
            (
                float(s)
                for s, g in gex_dict.items()
                if np.isfinite(g)
                and float(s) <= spot
                and g < 0.0
            ),
            reverse=True,
        )

        total = sum(
            abs(float(gex_dict[s]))
            for s in strikes
        )

    if not strikes or total <= 0.0:
        finite_items = {
            float(k): float(v)
            for k, v in gex_dict.items()
            if np.isfinite(v)
        }

        if not finite_items:
            return spot, spot, spot

        if direction == "call":
            fallback = max(
                finite_items,
                key=finite_items.get,
            )
        else:
            fallback = max(
                finite_items,
                key=lambda k: abs(finite_items[k]),
            )

        return float(fallback), float(fallback), float(fallback)

    cumulative = 0.0
    wall_low = strikes[0]
    wall_high = strikes[-1]

    found_low = False
    found_high = False

    low_target = total * WALL_LOW_QUANTILE
    high_target = total * WALL_HIGH_QUANTILE

    for strike in strikes:
        value = (
            float(gex_dict[strike])
            if direction == "call"
            else abs(float(gex_dict[strike]))
        )

        cumulative += value

        if not found_low and cumulative >= low_target:
            wall_low = strike
            found_low = True

        if not found_high and cumulative >= high_target:
            wall_high = strike
            found_high = True
            break

    if not found_low:
        wall_low = strikes[0]

    if not found_high:
        wall_high = strikes[-1]

    wall = wall_high

    return (
        float(wall),
        float(wall_low),
        float(wall_high),
    )


# =============================================================================
# Volatility Trigger
# =============================================================================

def compute_vol_trigger(
    call_gex: dict[float, float],
    gamma_flip: float,
) -> float:
    """
    Find the first meaningful positive call-GEX strike at or above
    the gamma flip.

    The original 5% threshold is retained, but the implementation now
    handles negative/invalid maps safely.
    """
    gamma_flip = float(gamma_flip)

    if not call_gex:
        return gamma_flip

    positive_values = [
        float(g)
        for g in call_gex.values()
        if np.isfinite(g) and g > 0.0
    ]

    if not positive_values:
        return gamma_flip

    max_positive_gex = max(positive_values)
    threshold = max_positive_gex * VOL_TRIGGER_FRACTION

    candidates = sorted(
        float(strike)
        for strike, gex in call_gex.items()
        if np.isfinite(gex)
        and gex >= threshold
        and float(strike) >= gamma_flip
    )

    return (
        float(candidates[0])
        if candidates
        else gamma_flip
    )


# =============================================================================
# ATM Skew
# =============================================================================

def compute_skew_slope(
    calls: np.ndarray,
    puts: np.ndarray,
    spot: float,
) -> tuple[float, float]:
    """
    Estimate local ATM IV slope around spot using near-ATM puts.

    Returns:

        (slope, R²)

    A more conservative regression is used:
    - filters invalid IV
    - sorts by strike
    - requires a minimum number of observations
    - removes duplicated strikes
    """
    spot = _safe_spot(spot)

    puts = _validate_option_array(puts)

    if len(puts) == 0:
        return 0.0, 0.0

    K = puts[:, 0]
    IV = puts[:, 3]

    near_atm = (
        (K >= spot * SKEW_ATM_LOW)
        & (K <= spot * SKEW_ATM_HIGH)
        & np.isfinite(K)
        & np.isfinite(IV)
        & (IV > 0.0)
    )

    K_near = K[near_atm]
    IV_near = IV[near_atm]

    if len(K_near) < SKEW_MIN_POINTS:
        return 0.0, 0.0

    order = np.argsort(K_near)

    K_near = K_near[order]
    IV_near = IV_near[order]

    unique_K, unique_idx = np.unique(
        K_near,
        return_index=True,
    )

    unique_IV = IV_near[unique_idx]

    if len(unique_K) < SKEW_MIN_POINTS:
        return 0.0, 0.0

    try:
        result = linregress(
            unique_K,
            unique_IV,
        )
    except ValueError:
        return 0.0, 0.0

    if (
        not np.isfinite(result.slope)
        or not np.isfinite(result.rvalue)
    ):
        return 0.0, 0.0

    r_squared = float(np.clip(result.rvalue ** 2, 0.0, 1.0))

    return float(result.slope), r_squared


# =============================================================================
# Robust Gamma Profile Engine
# =============================================================================

def _compute_net_gex_curve(
    calls: np.ndarray,
    puts: np.ndarray,
    hypothetical_spots: np.ndarray,
    skew_slope: float,
    skew_alpha: float,
    r: float,
) -> np.ndarray:
    """
    Compute the entire net-GEX curve over a hypothetical spot grid.

    This is separated from find_gamma_flip so the core numerical engine is
    easier to validate and reuse.
    """
    net_gex = np.zeros(
        len(hypothetical_spots),
        dtype=float,
    )

    datasets = (
        (_validate_option_array(calls), +1.0),
        (_validate_option_array(puts), -1.0),
    )

    for arr, sign in datasets:
        if len(arr) == 0:
            continue

        K = arr[:, 0]
        OI = arr[:, 1]
        T = np.maximum(arr[:, 2], MIN_T)
        IV = np.clip(arr[:, 3], MIN_IV, MAX_IV)

        S = hypothetical_spots[:, None]

        spot_shift = (
            float(hypothetical_spots[len(hypothetical_spots) // 2])
            - S
        )

        IV_adj = (
            IV[None, :]
            + float(skew_alpha)
            * float(skew_slope)
            * spot_shift
        )

        IV_adj = np.clip(
            IV_adj,
            MIN_IV,
            MAX_IV,
        )

        sqrt_T = np.sqrt(T[None, :])

        with np.errstate(
            divide="ignore",
            invalid="ignore",
            over="ignore",
        ):
            d1 = (
                np.log(
                    S / K[None, :]
                )
                + (
                    r
                    + IV_adj ** 2 / 2.0
                )
                * T[None, :]
            ) / (
                IV_adj * sqrt_T
            )

            gamma = (
                norm.pdf(d1)
                / (
                    S
                    * IV_adj
                    * sqrt_T
                )
            )

            gex = (
                gamma
                * OI[None, :]
                * 100.0
                * S ** 2
                * 0.01
            )

        gex = np.nan_to_num(
            gex,
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        )

        net_gex += sign * np.sum(
            gex,
            axis=1,
        )

    return np.nan_to_num(
        net_gex,
        nan=0.0,
        posinf=0.0,
        neginf=0.0,
    )


def _interpolate_zero(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
) -> float:
    """
    Stable linear interpolation between two points around zero.
    """
    denominator = y2 - y1

    if not np.isfinite(denominator) or abs(denominator) < 1e-15:
        return float((x1 + x2) / 2.0)

    weight = -y1 / denominator
    weight = float(np.clip(weight, 0.0, 1.0))

    return float(
        x1 + weight * (x2 - x1)
    )


def find_gamma_flip(
    calls: np.ndarray,
    puts: np.ndarray,
    spot: float,
    skew_slope: float,
    skew_alpha: float = SKEW_ALPHA,
    r: float = RISK_FREE_RATE,
) -> float:
    """
    Find the gamma-flip level using an adaptive high-resolution GEX curve.

    Improvements over the original implementation:
    - validates contracts before calculation
    - protects T and IV
    - computes the complete net-GEX curve separately
    - detects exact zeroes
    - detects every sign transition
    - chooses the transition closest to spot
    - linearly interpolates the crossing
    - rejects pathological numerical outputs
    """
    spot = _safe_spot(spot)

    calls = _validate_option_array(calls)
    puts = _validate_option_array(puts)

    if len(calls) == 0 and len(puts) == 0:
        return spot

    lower = spot * GEX_GRID_LOW
    upper = spot * GEX_GRID_HIGH

    if lower <= 0.0 or upper <= lower:
        return spot

    hypothetical_spots = np.linspace(
        lower,
        upper,
        GEX_GRID_POINTS,
        dtype=float,
    )

    net_gex = _compute_net_gex_curve(
        calls=calls,
        puts=puts,
        hypothetical_spots=hypothetical_spots,
        skew_slope=float(skew_slope),
        skew_alpha=float(skew_alpha),
        r=float(r),
    )

    if len(net_gex) != len(hypothetical_spots):
        return spot

    if not np.any(np.isfinite(net_gex)):
        return spot

    finite = np.isfinite(net_gex)

    hypothetical_spots = hypothetical_spots[finite]
    net_gex = net_gex[finite]

    if len(hypothetical_spots) < 2:
        return spot

    # Exact zero
    exact_zero_idx = np.where(
        np.isclose(
            net_gex,
            0.0,
            atol=max(
                np.max(np.abs(net_gex)) * 1e-12,
                1e-12,
            ),
            rtol=0.0,
        )
    )[0]

    if len(exact_zero_idx):
        closest = exact_zero_idx[
            np.argmin(
                np.abs(
                    hypothetical_spots[exact_zero_idx]
                    - spot
                )
            )
        ]

        return float(
            hypothetical_spots[closest]
        )

    signs = np.sign(net_gex)

    transitions = np.where(
        signs[:-1] * signs[1:] < 0
    )[0]

    if len(transitions) == 0:
        return spot

    candidate_flips: list[float] = []

    for idx in transitions:
        flip = _interpolate_zero(
            hypothetical_spots[idx],
            net_gex[idx],
            hypothetical_spots[idx + 1],
            net_gex[idx + 1],
        )

        if np.isfinite(flip):
            candidate_flips.append(
                float(flip)
            )

    if not candidate_flips:
        return spot

    gamma_flip = min(
        candidate_flips,
        key=lambda x: abs(x - spot),
    )

    if not (
        lower <= gamma_flip <= upper
    ):
        return spot

    return float(gamma_flip)


# =============================================================================
# Historical Wall State
# =============================================================================

def read_previous_etf_walls(
    symbol: str,
    out_symbol: str,
    tenor: str,
) -> tuple[float, float]:
    """
    Read previous ticker-space walls from JSON output.

    Invalid or missing files safely return zeros.
    """
    path = os.path.join(
        OUTPUT_DIR,
        f"gex_{out_symbol}_{tenor}.json",
    )

    try:
        with open(
            path,
            "r",
            encoding="utf-8",
        ) as f:
            prev_data = json.load(f)

        call_wall = float(
            prev_data.get(
                "etf_call_wall",
                0.0,
            )
        )

        put_wall = float(
            prev_data.get(
                "etf_put_wall",
                0.0,
            )
        )

        if not np.isfinite(call_wall):
            call_wall = 0.0

        if not np.isfinite(put_wall):
            put_wall = 0.0

        return call_wall, put_wall

    except (
        FileNotFoundError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
        OSError,
    ):
        return 0.0, 0.0


# =============================================================================
# Index-space conversion
# =============================================================================

def convert_to_index_space(
    ratio,
    gamma_flip,
    call_wall,
    put_wall,
    hvl,
    vol_trigger,
    max_pain,
    net_dex,
):
    """
    Convert ticker-space levels into index/futures price space.
    """
    ratio = float(ratio)

    if not np.isfinite(ratio) or ratio <= 0.0:
        raise ValueError(
            f"Invalid index conversion ratio: {ratio}"
        )

    return (
        float(gamma_flip) * ratio,
        float(call_wall) * ratio,
        float(put_wall) * ratio,
        float(hvl) * ratio,
        float(vol_trigger) * ratio,
        float(max_pain) * ratio,
        float(net_dex) * ratio,
    )


# =============================================================================
# Hysteresis
# =============================================================================

def apply_hysteresis(
    gex_map: dict[float, float],
    new_wall: float,
    prev_wall: float,
) -> float:
    """
    Preserve the previous wall unless the new candidate is materially
    stronger according to WALL_HYSTERESIS.
    """
    if not gex_map:
        return float(new_wall)

    new_wall = float(new_wall)
    prev_wall = float(prev_wall)

    if not np.isfinite(new_wall):
        return prev_wall

    if prev_wall == 0.0 or prev_wall not in gex_map:
        return new_wall

    new_strength = abs(
        float(gex_map.get(new_wall, 0.0))
    )

    prev_strength = abs(
        float(gex_map.get(prev_wall, 0.0))
    )

    if (
        not np.isfinite(new_strength)
        or not np.isfinite(prev_strength)
    ):
        return new_wall

    if prev_strength <= 0.0:
        return new_wall

    threshold = max(
        0.0,
        float(WALL_HYSTERESIS),
    )

    if new_strength > (
        prev_strength * (1.0 + threshold)
    ):
        return new_wall

    return prev_wall
