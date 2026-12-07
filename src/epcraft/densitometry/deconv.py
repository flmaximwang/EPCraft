"""
deconv — §4.5: multi-Gaussian deconvolution of one overlapping peak cluster.

A multi-band peak cluster is fitted with ``M`` Gaussian components

    f(y) = Σ_k A_k · exp(-(y - μ_k)² / (2 σ_k²))

by Levenberg-Marquardt on the exact normal equations, solved with a small pure-Python
Gaussian elimination.  The means are pinned to their own band's neighbourhood (the midpoints
between the valley-split band centres), so two components can never swap order or slide onto
an adjacent peak.  Everything here is stdlib only — the package has no numeric dependencies.

The fit runs on the **unweighted** ink of the cluster (the shared outer-flank ramp minus the
grey profile).  Only the area integral is multiplied by the lane's per-row Jacobian
``area_factor``, exactly like the valley drop, so a warped lane keeps 2-D ink conservation.
"""

import math

from .values import _dy, _nearest, _rows_in

# LM control (§4.5): hard iteration cap, relative-SSE convergence, damping bounds.
_MAX_ITER = 80
_TOL = 1e-7
_LAM_MIN = 1e-12
_LAM_MAX = 1e12
# A component's area is integrated over ±4σ, where a Gaussian has 1.5e-5 of its peak left.
_TAIL_SIGMA = 4.0


def _solve_linear(h, g, n):
    """Solve ``h · x = g`` in place by Gaussian elimination with partial pivoting.

    ``h`` is a list of ``n`` rows (len n).  Returns ``x`` or None when the matrix is
    numerically singular — the caller raises λ and retries, so a dead component cannot
    poison the whole fit.
    """
    for col in range(n):
        pivot = col
        best = abs(h[col][col])
        for row in range(col + 1, n):
            v = abs(h[row][col])
            if v > best:
                best = v
                pivot = row
        if not (best > 1e-14):
            return None
        if pivot != col:
            h[col], h[pivot] = h[pivot], h[col]
            g[col], g[pivot] = g[pivot], g[col]
        pv = h[col][col]
        row_col = h[col]
        for row in range(col + 1, n):
            row_r = h[row]
            f = row_r[col] / pv
            if f == 0.0:
                continue
            row_r[col] = 0.0
            for c in range(col + 1, n):
                row_r[c] -= f * row_col[c]
            g[row] -= f * g[col]
    x = [0.0] * n
    for row in range(n - 1, -1, -1):
        row_r = h[row]
        acc = g[row]
        for c in range(row + 1, n):
            acc -= row_r[c] * x[c]
        x[row] = acc / row_r[row]
    return x


def _model(amp, mu, sig, ys):
    """The fitted sum over the rows (only used for the final SSE / diagnostic paths)."""
    out = []
    for yy in ys:
        acc = 0.0
        for k in range(len(amp)):
            z = (yy - mu[k]) / sig[k]
            acc += amp[k] * math.exp(-0.5 * z * z)
        out.append(acc)
    return out


def _sse_of(amp, mu, sig, ys, ink):
    """Sum of squared residuals of one parameter set (no Jacobian)."""
    sse = 0.0
    for i, yy in enumerate(ys):
        acc = ink[i]
        for k in range(len(amp)):
            z = (yy - mu[k]) / sig[k]
            acc -= amp[k] * math.exp(-0.5 * z * z)
        sse += acc * acc
    return sse


def _normal_equations(amp, mu, sig, ys, ink):
    """JᵀJ (lower triangle, mirrored) and Jᵀr for the residuals ink - model.

    The Jacobian of component k is
        ∂f/∂A_k   = e_k
        ∂f/∂μ_k   = A_k e_k z_k / σ_k
        ∂f/∂σ_k   = A_k e_k z_k² / σ_k        (z_k = (y - μ_k)/σ_k)
    """
    m = len(amp)
    n = 3 * m
    h = [[0.0] * n for _ in range(n)]
    g = [0.0] * n
    inv_sig = [1.0 / s for s in sig]
    d = [0.0] * n
    for i, yy in enumerate(ys):
        r = ink[i]
        base = 0
        for k in range(m):
            z = (yy - mu[k]) * inv_sig[k]
            e = math.exp(-0.5 * z * z)
            v = amp[k] * e
            r -= v
            d[base] = e
            d[base + 1] = v * z * inv_sig[k]
            d[base + 2] = v * z * z * inv_sig[k]
            base += 3
        for j in range(n):
            dj = d[j]
            if dj == 0.0:
                continue
            row_j = h[j]
            for c in range(j, n):
                row_j[c] += dj * d[c]
            g[j] += dj * r
    for j in range(n):
        for c in range(j):
            h[j][c] = h[c][j]
    return h, g


def _clamp(p, lo, hi):
    return [min(max(v, l), u) for v, l, u in zip(p, lo, hi)]


def _area_of_component(amp, mu, sig, ys, weights):
    """Trapezoid integral of one Gaussian on a row grid, optionally with per-row weights."""
    vals = []
    for j, yy in enumerate(ys):
        z = (yy - mu) / sig
        v = amp * math.exp(-0.5 * z * z)
        vals.append(v * weights[j] if weights is not None else v)
    area = 0.0
    for j in range(len(ys) - 1):
        area += 0.5 * (vals[j] + vals[j + 1]) * (ys[j + 1] - ys[j])
    return area


def _r2(sse, ink):
    n = len(ink)
    if n <= 0:
        return 0.0
    mean = sum(ink) / n
    sst = 0.0
    for v in ink:
        d = v - mean
        sst += d * d
    if sst <= 0.0:
        return 1.0 if sse <= 0.0 else 0.0
    return 1.0 - sse / sst


def fit_gaussians(y, ink, y0_c, y1_c, centers, widths, area_factor=None):
    """Fit ``M = len(centers) >= 2`` Gaussians to the ink rows inside [y0_c, y1_c].

    ``centers`` / ``widths`` are the valley-split band positions and widths (cm), in ascending
    order; component k comes back in the same order, so the caller can map it to its band.
    ``area_factor`` is the lane's optional per-row Jacobian — it scales each component's area
    integral (never the shape fit).

    Returns ``{"model": "gaussian", "r2", "rmse", "converged",
    "components": [{"amplitude", "mu_cm", "sigma_cm", "area"}, ...]}``.
    """
    ys_all = [float(v) for v in (y or [])]
    ink_all = [float(v) for v in (ink or [])]
    if len(ys_all) < 2:
        raise ValueError("fit_gaussians 需要至少 2 行剖面（收到 %d）" % len(ys_all))
    if len(ys_all) != len(ink_all):
        raise ValueError("fit_gaussians：y 与 ink 长度不一致（%d / %d）"
                         % (len(ys_all), len(ink_all)))
    cs = [float(v) for v in (centers or [])]
    ws = [float(v) for v in (widths or [])]
    m = len(cs)
    if m < 2:
        raise ValueError("fit_gaussians 需要至少 2 个高斯分量（收到 %d）" % m)
    if len(ws) != m:
        raise ValueError("fit_gaussians：centers 与 widths 长度不一致（%d / %d）" % (m, len(ws)))
    for k in range(1, m):
        if not cs[k] > cs[k - 1]:
            raise ValueError("fit_gaussians：centers 必须严格递增（%r）" % (cs,))
    if area_factor is not None:
        af = [float(v) for v in area_factor]
        if len(af) != len(ys_all):
            raise ValueError("fit_gaussians：area_factor 长度 %d 与 y_cm %d 不一致"
                             % (len(af), len(ys_all)))
        if not all(math.isfinite(v) and v >= 0.0 for v in af):
            raise ValueError("fit_gaussians：area_factor 必须是有限的非负数")
    else:
        af = None

    dy = _dy(ys_all)
    y0 = float(y0_c)
    y1 = float(y1_c)
    if not (math.isfinite(y0) and math.isfinite(y1)) or y1 <= y0:
        raise ValueError("fit_gaussians：峰簇窗口无效（%r – %r）" % (y0_c, y1_c))
    a, b = _rows_in(ys_all, y0, y1)
    if b < a:
        raise ValueError("fit_gaussians：峰簇窗口 %r – %r 里没有剖面行" % (y0, y1))
    ys = ys_all[a:b + 1]
    ink_s = ink_all[a:b + 1]
    if len(ys) < 3 * m:
        raise ValueError("fit_gaussians：峰簇窗口只有 %d 行，放不下 %d 个分量" % (len(ys), m))

    span = max(y1 - y0, dy)
    sigma_min = max(dy, 0.008)
    sigma_max = max(0.08, 0.8 * span)

    # ---- bounds: A >= 0; σ within [σ_min, σ_max]; μ inside its own valley-split neighbourhood
    lo = [0.0] * (3 * m)
    hi = [float("inf")] * (3 * m)
    for k in range(m):
        mu_lo = y0 if k == 0 else 0.5 * (cs[k - 1] + cs[k])
        mu_hi = y1 if k == m - 1 else 0.5 * (cs[k] + cs[k + 1])
        if mu_hi - mu_lo < 2.0 * dy:
            mid = 0.5 * (mu_lo + mu_hi)
            mu_lo, mu_hi = mid - dy, mid + dy
        lo[3 * k + 1] = mu_lo
        hi[3 * k + 1] = mu_hi
        lo[3 * k + 2] = sigma_min
        hi[3 * k + 2] = sigma_max

    # ---- initialization: μ at the band centre, A at the ink there, σ from the band FWHM
    amp = []
    mu = []
    sig = []
    for k in range(m):
        row = _nearest(ys_all, cs[k])
        row = min(max(row, a), b)
        amp.append(max(1.0, ink_all[row]))
        mu.append(min(max(cs[k], lo[3 * k + 1]), hi[3 * k + 1]))
        s0 = ws[k] / 2.355 if ws[k] > 0.0 else dy
        sig.append(min(max(s0, max(dy, 0.01)), max(0.05, 0.6 * span)))
        sig[-1] = min(max(sig[-1], sigma_min), sigma_max)

    p = []
    for k in range(m):
        p.extend((amp[k], mu[k], sig[k]))

    sse = _sse_of(p[0::3], p[1::3], p[2::3], ys, ink_s)
    lam = 1e-3
    converged = False
    npar = 3 * m
    for _it in range(_MAX_ITER):
        h, g = _normal_equations(p[0::3], p[1::3], p[2::3], ys, ink_s)
        p_scale = 1.0 + max(abs(v) for v in p)
        accepted = False
        improvement = 0.0
        step_norm = 0.0
        for _try in range(14):
            hd = [row[:] for row in h]
            for j in range(npar):
                hd[j][j] += lam * (h[j][j] + 1e-6)
            step = _solve_linear(hd, list(g), npar)
            if step is None:
                lam *= 10.0
                if lam > _LAM_MAX:
                    break
                continue
            trial = _clamp([v + s for v, s in zip(p, step)], lo, hi)
            sse_t = _sse_of(trial[0::3], trial[1::3], trial[2::3], ys, ink_s)
            step_norm = max(abs(s) for s in step)
            if sse_t < sse - 1e-18:
                improvement = sse - sse_t
                p = trial
                sse = sse_t
                lam = max(lam / 3.0, _LAM_MIN)
                accepted = True
                break
            lam *= 10.0
            if lam > _LAM_MAX:
                break
        if not accepted:
            # No damping value produced a better point: we are at (or at the numeric floor of)
            # the minimum, which is convergence, not failure.
            converged = True
            break
        if improvement <= _TOL * max(sse, 1e-9) or step_norm <= 1e-12 * p_scale:
            converged = True
            break

    amp = p[0::3]
    mu = p[1::3]
    sig = p[2::3]
    nrows = len(ys)
    rmse = math.sqrt(max(sse, 0.0) / nrows) if nrows else 0.0
    r2 = _r2(sse, ink_s)

    # ---- deconvolved areas: each component over its own ±4σ tail, on the full profile grid
    # (clamped to the profile), with the lane's per-row Jacobian when the lane was warped.
    lo_y = max(ys_all[0], min(mu[k] - _TAIL_SIGMA * sig[k] for k in range(m)))
    hi_y = min(ys_all[-1], max(mu[k] + _TAIL_SIGMA * sig[k] for k in range(m)))
    if hi_y <= lo_y:
        lo_y, hi_y = y0, y1
    ia, ib = _rows_in(ys_all, lo_y, hi_y)
    if ib < ia:
        ia, ib = a, b
    ys_fit = ys_all[ia:ib + 1]
    w_fit = af[ia:ib + 1] if af is not None else None
    components = []
    for k in range(m):
        area = _area_of_component(amp[k], mu[k], sig[k], ys_fit, w_fit)
        components.append({
            "amplitude": amp[k],
            "mu_cm": mu[k],
            "sigma_cm": sig[k],
            "area": area,
        })
    return {
        "model": "gaussian",
        "r2": r2,
        "rmse": rmse,
        "converged": converged,
        "components": components,
    }
