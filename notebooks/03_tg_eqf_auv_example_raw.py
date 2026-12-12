"""
TG-EqF for acoustic and depth aided inertial navigation.

Simulates an AUV lawnmower dive with a biased IMU, a Doppler velocity log
(DVL) and a pressure depth sensor, runs two C++ filters on identical data, the
Tangent-Group equivariant filter (gtsam_unstable.tgeqf.TGEqF) and a
multiplicative EKF (gtsam_unstable.mekf.MEKF), and prints a Monte Carlo summary.
Settings follow Lunawat et al., "Equivariant Filter Design for Acoustic and
Depth Aided Inertial Navigation Systems," arXiv:2609.19742.

The navigation frame has z pointing down: gravity is (0, 0, +9.81) and depth
is the z component of position.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Callable, Sequence

import numpy as np
from scipy.stats import chi2
import gtsam
from gtsam_unstable import mekf, tgeqf


@dataclass
class SimConfig:
    """Trajectory, sensor and filter settings, after the paper's Section 7.1.

    The true IMU biases are nonzero here; the paper uses zero true biases.
    """

    duration: float = 300.0
    imu_rate: float = 100.0
    dvl_rate: float = 3.0
    depth_rate: float = 10.0
    speed: float = 0.4
    mean_depth: float = 26.0
    depth_amplitude: float = 2.5
    depth_period: float = 150.0
    turn_starts: tuple = (60.0, 140.0, 220.0)
    turn_angle: float = np.deg2rad(170.0)
    peak_yaw_rate: float = 0.29
    gravity: np.ndarray = field(default_factory=lambda: np.array([0.0, 0.0, 9.81]))
    sigma_gyro: np.ndarray = field(
        default_factory=lambda: np.array([4.5e-4, 3.2e-4, 1.7e-4]))
    sigma_accel: np.ndarray = field(
        default_factory=lambda: np.array([4.5e-3, 6.3e-3, 8.9e-3]))
    sigma_dvl: float = 0.1
    sigma_depth: float = 0.1
    bias_gyro: np.ndarray = field(
        default_factory=lambda: np.array([6e-3, -4e-3, 3e-3]))
    bias_accel: np.ndarray = field(
        default_factory=lambda: np.array([0.05, -0.03, 0.04]))
    initial_sigma_attitude: float = np.deg2rad(5.0)
    initial_sigma_velocity: float = 1e-2
    initial_sigma_position: float = 1e-2
    initial_sigma_bias_gyro: float = 1e-2
    initial_sigma_bias_accel: float = 1e-1


@dataclass
class Trajectory:
    """Ground truth sampled at the IMU rate; body quantities in the IMU frame."""

    t: np.ndarray  # (K,)
    R: np.ndarray  # (K, 3, 3) body-to-navigation rotation
    v: np.ndarray  # (K, 3) navigation-frame velocity
    p: np.ndarray  # (K, 3) navigation-frame position, z = depth
    omega: np.ndarray  # (K, 3) body angular rate
    specific_force: np.ndarray  # (K, 3) body specific force


def _yaw_and_rate(t: np.ndarray, config: SimConfig):
    """Heading and yaw rate of the lawnmower: raised-cosine turns, alternating."""
    turn_duration = 2.0 * config.turn_angle / config.peak_yaw_rate
    yaw = np.zeros_like(t)
    rate = np.zeros_like(t)
    for i, start in enumerate(config.turn_starts):
        direction = 1.0 if i % 2 == 0 else -1.0
        s = np.clip(t - start, 0.0, turn_duration)
        phase = 2.0 * np.pi * s / turn_duration
        yaw += direction * config.peak_yaw_rate / 2.0 * (
            s - turn_duration / (2.0 * np.pi) * np.sin(phase))
        inside = (t > start) & (t < start + turn_duration)
        rate += np.where(inside,
                         direction * config.peak_yaw_rate * (1.0 - np.cos(phase)) / 2.0,
                         0.0)
    return yaw, rate


def make_lawnmower(config: SimConfig) -> Trajectory:
    """Lawnmower at constant horizontal speed with a sinusoidal depth profile.

    The vehicle has no roll and pitches along its flight path, R = Rz(yaw) Ry(pitch),
    so its body x axis follows the velocity and the DVL sees pure surge. A level
    vehicle would leave the gyro z bias unobservable.
    """
    steps = int(round(config.duration * config.imu_rate))
    t = np.arange(steps + 1) / config.imu_rate
    yaw, rate = _yaw_and_rate(t, config)

    # Horizontal position has no closed form through the turns, so integrate
    # the heading on a 20x finer grid and sample it back at the IMU rate.
    fine = 20
    t_fine = np.arange(steps * fine + 1) / (config.imu_rate * fine)
    yaw_fine, _ = _yaw_and_rate(t_fine, config)
    v_fine = config.speed * np.column_stack([np.cos(yaw_fine), np.sin(yaw_fine)])
    xy_fine = np.vstack([np.zeros(2), np.cumsum(
        (v_fine[1:] + v_fine[:-1]) / 2.0, axis=0) / (config.imu_rate * fine)])

    w_depth = 2.0 * np.pi / config.depth_period
    z = config.mean_depth + config.depth_amplitude * np.sin(w_depth * t)
    z_dot = config.depth_amplitude * w_depth * np.cos(w_depth * t)
    z_ddot = -config.depth_amplitude * w_depth**2 * np.sin(w_depth * t)

    pitch = -np.arctan(z_dot / config.speed)
    pitch_rate = -(z_ddot / config.speed) / (1.0 + (z_dot / config.speed)**2)

    cos_yaw, sin_yaw = np.cos(yaw), np.sin(yaw)
    cos_pitch, sin_pitch = np.cos(pitch), np.sin(pitch)
    zeros, ones = np.zeros_like(t), np.ones_like(t)
    Rz = np.stack([np.column_stack([cos_yaw, -sin_yaw, zeros]),
                   np.column_stack([sin_yaw, cos_yaw, zeros]),
                   np.column_stack([zeros, zeros, ones])], axis=1)
    Ry = np.stack([np.column_stack([cos_pitch, zeros, sin_pitch]),
                   np.column_stack([zeros, ones, zeros]),
                   np.column_stack([-sin_pitch, zeros, cos_pitch])], axis=1)
    R = Rz @ Ry
    v = np.column_stack([config.speed * cos_yaw, config.speed * sin_yaw, z_dot])
    p = np.column_stack([xy_fine[::fine], z])
    a_world = np.column_stack([-config.speed * rate * sin_yaw,
                               config.speed * rate * cos_yaw, z_ddot])
    specific_force = np.einsum("kji,kj->ki", R, a_world - config.gravity)
    # Body rate of Rz(yaw) Ry(pitch): the yaw rate seen in the pitched frame
    # plus the pitch rate about body y.
    omega = np.column_stack([-sin_pitch * rate, pitch_rate, cos_pitch * rate])
    return Trajectory(t, R, v, p, omega, specific_force)


@dataclass
class Measurements:
    """Sensor readings indexed by IMU sample; aiding sensors are sparse."""

    gyro: np.ndarray  # (K, 3)
    accel: np.ndarray  # (K, 3)
    dvl: dict  # IMU index -> body-frame velocity (3,)
    depth: dict  # IMU index -> depth


def simulate_measurements(traj: Trajectory, config: SimConfig,
                          rng: np.random.Generator) -> Measurements:
    """Truth plus constant bias plus white noise; draws gyro, accel, DVL, depth.

    IMU sample k covers [t_k, t_k+1] and, like the integrated increments a real
    IMU reports, is the average over that interval (trapezoidal rule).
    """
    K, dt = len(traj.t), 1.0 / config.imu_rate

    def interval_average(signal):
        return np.vstack([(signal[:-1] + signal[1:]) / 2.0, signal[-1:]])

    gyro = interval_average(traj.omega) + config.bias_gyro + rng.standard_normal(
        (K, 3)) * (config.sigma_gyro / np.sqrt(dt))
    accel = interval_average(traj.specific_force) + config.bias_accel + (
        rng.standard_normal((K, 3)) * (config.sigma_accel / np.sqrt(dt)))
    dvl_indices = np.round(np.arange(0, traj.t[-1] * config.dvl_rate + 1e-9)
                           * config.imu_rate / config.dvl_rate).astype(int)
    body_velocity = np.einsum("kji,kj->ki", traj.R[dvl_indices], traj.v[dvl_indices])
    body_velocity += config.sigma_dvl * rng.standard_normal(body_velocity.shape)
    depth_indices = np.arange(0, K, int(round(config.imu_rate / config.depth_rate)))
    depth = traj.p[depth_indices, 2] + config.sigma_depth * rng.standard_normal(
        len(depth_indices))
    return Measurements(gyro, accel, dict(zip(dvl_indices.tolist(), body_velocity)),
                        dict(zip(depth_indices.tolist(), depth)))


def make_state(R: np.ndarray, v: np.ndarray, p: np.ndarray,
               bias_gyro: np.ndarray, bias_accel: np.ndarray) -> tgeqf.State:
    """TG-EqF state (T, b) with the virtual velocity bias at zero."""
    xi = tgeqf.State()
    xi.T = gtsam.Se23(gtsam.Rot3(R), np.column_stack([v, p]))
    xi.b = np.concatenate([bias_gyro, bias_accel, np.zeros(3)])
    return xi


def initial_estimate(traj: Trajectory, config: SimConfig,
                     rng: np.random.Generator) -> tgeqf.State:
    """Initial estimate drawn about the truth as in the paper.

    Attitude is perturbed by a world-frame rotation, the other states additively.
    """
    delta_theta = config.initial_sigma_attitude * rng.standard_normal(3)
    R0 = gtsam.Rot3.Expmap(delta_theta).matrix() @ traj.R[0]
    v0 = traj.v[0] + config.initial_sigma_velocity * rng.standard_normal(3)
    p0 = traj.p[0] + config.initial_sigma_position * rng.standard_normal(3)
    bias_gyro = config.bias_gyro + config.initial_sigma_bias_gyro * rng.standard_normal(3)
    bias_accel = config.bias_accel + config.initial_sigma_bias_accel * rng.standard_normal(3)
    return make_state(R0, v0, p0, bias_gyro, bias_accel)


def navigation_covariance(config: SimConfig) -> np.ndarray:
    """Physical prior: attitude, velocity, position, gyro bias, accel bias."""
    sigmas = np.repeat([config.initial_sigma_attitude, config.initial_sigma_velocity,
                        config.initial_sigma_position, config.initial_sigma_bias_gyro,
                        config.initial_sigma_bias_accel], 3)
    return np.diag(sigmas**2)


def make_filter(xi_hat0: tgeqf.State, config: SimConfig) -> tgeqf.TGEqF:
    """TG-EqF at the identity origin whose initial estimate is xi_hat0."""
    Sigma0 = tgeqf.TGEqF.initialCovariance(xi_hat0, navigation_covariance(config))
    origin = tgeqf.State.identity()
    return tgeqf.TGEqF(origin, Sigma0, tgeqf.phiInverse(origin, xi_hat0))


def imu_noise(config: SimConfig, noise=None):
    """Continuous-time noise PSDs (sigma squared); no bias random walk.

    Fills `noise`, either filter's ImuNoise; a new tgeqf.ImuNoise by default.
    """
    noise = tgeqf.ImuNoise() if noise is None else noise
    noise.gyro = config.sigma_gyro**2
    noise.accel = config.sigma_accel**2
    return noise


def rotation_log(R: np.ndarray) -> np.ndarray:
    """Rotation vector of a rotation matrix."""
    return gtsam.Rot3.Logmap(gtsam.Rot3(R))


@dataclass
class FilterRun:
    """Estimates and errors logged at 10 Hz; error and covariance share a chart.

    The error has D entries, 18 for the TG-EqF and 15 for the MEKF. Both start
    with attitude, velocity and position.
    """

    t: np.ndarray  # (L,)
    R: np.ndarray  # (L, 3, 3)
    v: np.ndarray  # (L, 3)
    p: np.ndarray  # (L, 3)
    bias_gyro: np.ndarray  # (L, 3)
    bias_accel: np.ndarray  # (L, 3)
    error: np.ndarray  # (L, D)
    covariance: np.ndarray  # (L, D, D)


def run_filter(f, noise, covariance: Callable, state: Callable, traj: Trajectory,
               meas: Measurements, config: SimConfig, log_rate: float = 10.0) -> FilterRun:
    """Propagate on every IMU sample; apply DVL, then depth, where present.

    `covariance` reads the filter's covariance, and `state` builds its state type
    from (R, v, p, gyro bias, accel bias), used for the true state.
    """
    dt = 1.0 / config.imu_rate
    R_dvl = config.sigma_dvl**2 * np.eye(3)
    R_depth = np.array([[config.sigma_depth**2]])
    stride = int(round(config.imu_rate / log_rate))
    log = {name: [] for name in FilterRun.__dataclass_fields__}
    for k in range(len(traj.t)):
        if k > 0:
            f.propagate(meas.gyro[k - 1], meas.accel[k - 1], config.gravity, noise, dt)
        if k in meas.dvl:
            f.updateDvl(meas.dvl[k], R_dvl)
        if k in meas.depth:
            f.updateDepthDirect(meas.depth[k], R_depth)
        if k % stride == 0:
            truth = state(traj.R[k], traj.v[k], traj.p[k], config.bias_gyro,
                          config.bias_accel)
            log["t"].append(traj.t[k])
            log["R"].append(f.attitude().matrix())
            log["v"].append(f.velocity())
            log["p"].append(f.position())
            log["bias_gyro"].append(f.biasGyro())
            log["bias_accel"].append(f.biasAccel())
            log["error"].append(f.errorStateVector(truth))
            # The covariance is a view into the filter: keep a copy.
            log["covariance"].append(np.array(covariance()))
    return FilterRun(**{name: np.array(values) for name, values in log.items()})


def run_tg_eqf(traj: Trajectory, meas: Measurements, xi_hat0: tgeqf.State,
               config: SimConfig) -> FilterRun:
    """Run the TG-EqF from the initial estimate xi_hat0."""
    f = make_filter(xi_hat0, config)
    return run_filter(f, imu_noise(config), f.errorCovariance, make_state, traj, meas,
                      config)


def make_mekf_state(R: np.ndarray, v: np.ndarray, p: np.ndarray,
                    bias_gyro: np.ndarray, bias_accel: np.ndarray) -> mekf.MEKFState:
    """MEKF state (R, v, p, gyro bias, accel bias)."""
    return mekf.MEKFState(gtsam.Rot3(R), v, p, bias_gyro, bias_accel)


def make_mekf(xi_hat0: tgeqf.State, config: SimConfig) -> mekf.MEKF:
    """MEKF with the same initial estimate and physical prior as make_filter."""
    v, p = xi_hat0.T.xMatrix().T
    X0 = make_mekf_state(xi_hat0.T.rotation().matrix(), v, p, xi_hat0.b[:3],
                         xi_hat0.b[3:6])
    return mekf.MEKF(X0, mekf.MEKF.initialCovariance(X0, navigation_covariance(config)))


def run_mekf(traj: Trajectory, meas: Measurements, xi_hat0: tgeqf.State,
             config: SimConfig) -> FilterRun:
    """Run the MEKF on the inputs run_tg_eqf takes."""
    f = make_mekf(xi_hat0, config)
    return run_filter(f, imu_noise(config, mekf.ImuNoise()), f.covariance,
                      make_mekf_state, traj, meas, config)


BLOCKS = {"attitude": slice(0, 3), "velocity": slice(3, 6), "position": slice(6, 9)}


def monte_carlo(config: SimConfig, seeds: Sequence[int],
                run: Callable = run_tg_eqf) -> list:
    """Run a filter on one shared trajectory, one random stream per seed.

    Each seed draws the initial estimate first and then the sensor noise, so
    any filter given the same seeds sees identical inputs.
    """
    traj = make_lawnmower(config)
    runs = []
    for seed in seeds:
        rng = np.random.default_rng(seed)
        xi_hat0 = initial_estimate(traj, config, rng)
        runs.append(run(traj, simulate_measurements(traj, config, rng), xi_hat0, config))
    return runs


def anees(runs: Sequence[FilterRun], block: slice) -> np.ndarray:
    """Average normalized estimation error squared of one error block over time."""
    dim = block.stop - block.start
    nees = []
    for run in runs:
        error = run.error[:, block]
        cov = run.covariance[:, block, block]
        whitened = np.linalg.solve(cov, error[..., None])[..., 0]
        nees.append(np.einsum("ki,ki->k", error, whitened))
    return np.mean(nees, axis=0) / dim


def chi2_band(n_seeds: int, dim: int, level: float = 0.95) -> tuple:
    """Interval that holds the ANEES of a consistent filter with this probability."""
    dof = n_seeds * dim
    tail = (1.0 - level) / 2.0
    return chi2.ppf(tail, dof) / dof, chi2.ppf(1.0 - tail, dof) / dof


def turn_mask(t: np.ndarray, config: SimConfig) -> np.ndarray:
    """True while the vehicle is turning."""
    turn_duration = 2.0 * config.turn_angle / config.peak_yaw_rate
    return np.any([(t > start) & (t < start + turn_duration)
                   for start in config.turn_starts], axis=0)


NAV_EPS0 = np.array([0.3, -0.2, 0.4, 0.5, 0.2, -0.3, 1.0, 2.0, -1.0] + [0.0] * 9)
BIAS_EPS0 = np.concatenate([np.zeros(9), 0.01 * np.array([0.3, -0.2, 0.4, 0.5, 0.2, -0.3]),
                            np.zeros(3)])
SCALE = 3.0


def tg_input(omega: np.ndarray, accel: np.ndarray, gravity: np.ndarray) -> tgeqf.Input:
    """IMU input with the virtual velocity input and all bias drifts at zero."""
    u = tgeqf.Input()
    u.w, u.a, u.v = omega, accel, np.zeros(3)
    u.tau_w = u.tau_a = u.tau_v = np.zeros(3)
    u.g_vec = gravity
    return u


def lift_minus_body_rate(xi: tgeqf.State, omega: np.ndarray, accel: np.ndarray,
                         gravity: np.ndarray) -> float:
    """Largest difference between the lift's navigation part and T^{-1} Tdot.

    From the INS equations, T^{-1} Tdot = (omega - b_w, a - b_a + R^T g,
    -b_v + R^T v), with the virtual velocity input at zero.
    """
    lifted = tgeqf.Lift(tg_input(omega, accel, gravity))(xi, None)[:9]
    R, v, b = xi.T.rotation().matrix(), xi.T.xMatrix()[:, 0], xi.b
    body_rate = np.concatenate([omega - b[:3], accel - b[3:6] + R.T @ gravity,
                                -b[6:] + R.T @ v])
    return float(np.max(np.abs(lifted - body_rate)))


def scaled_error_pair(eps0: np.ndarray, scale: float, traj: Trajectory,
                      start: float, duration: float):
    """Errors of two measurement-free filters, started at eps0 and scale * eps0.

    The truth starts on the trajectory at `start` and is integrated through the
    lift with the trajectory's noiseless IMU readings, as the filter is; the
    filters see the same readings and no process noise.
    """
    dt = traj.t[1] - traj.t[0]
    first = int(round(start / dt))
    steps = int(round(duration / dt))
    origin = tgeqf.State.identity()
    gravity = SimConfig().gravity
    xi_start = make_state(traj.R[first], traj.v[first], traj.p[first],
                          np.zeros(3), np.zeros(3))
    X_true = tgeqf.phiInverse(origin, xi_start)
    filters = [tgeqf.TGEqF(origin, 1e-4 * np.eye(18),
                           tgeqf.TGElement.Expmap(-s * eps0) * X_true)
               for s in (1.0, scale)]
    no_noise = np.zeros((18, 18))
    errors = ([], [])
    for k in range(first, first + steps + 1):
        xi_true = tgeqf.phi(X_true, origin)
        for f, log in zip(filters, errors):
            log.append(f.errorStateVector(xi_true))
            f.propagate(traj.omega[k], traj.specific_force[k], gravity, no_noise, dt)
        lift = tgeqf.Lift(tg_input(traj.omega[k], traj.specific_force[k], gravity))
        X_true = X_true * tgeqf.TGElement.Expmap(lift(xi_true, None) * dt)
    return np.array(errors[0]), np.array(errors[1])


def scaling_deviation(errors: np.ndarray, scaled_errors: np.ndarray,
                      scale: float) -> float:
    """Largest relative departure of the scaled run from scale times the first."""
    expected = scale * errors
    return float(np.max(np.linalg.norm(scaled_errors - expected, axis=1)
                        / np.linalg.norm(expected, axis=1)))


def dvl_equivariance_gap(X: tgeqf.TGElement, xi: tgeqf.State) -> float:
    """Difference between h(phi(X, xi)) and rho(X, h(xi)) for the DVL output."""
    acted_then_measured = tgeqf.DVLMeasurement.predict(tgeqf.phi(X, xi))
    measured_then_acted = tgeqf.DVLMeasurement.outputAction(
        X, tgeqf.DVLMeasurement.predict(xi))
    return float(np.max(np.abs(acted_then_measured - measured_then_acted)))


def dvl_linearization_errors(direction: np.ndarray, norms: np.ndarray):
    """DVL prediction error of the standard (C0) and equivariant (C*) output matrices.

    For errors eps = n * direction about the identity origin, compares the
    exact DVL reading with its linear prediction y0 + C eps.
    """
    origin, identity = tgeqf.State.identity(), tgeqf.TGElement.Identity()
    y0 = tgeqf.DVLMeasurement.predict(origin)
    C0 = tgeqf.DVLMeasurement.jacobianC0(origin)
    err_c0, err_cstar = [], []
    for n in norms:
        eps = n * direction
        z = tgeqf.DVLMeasurement.predict(tgeqf.phi(tgeqf.TGElement.Expmap(eps), origin))
        Cstar = tgeqf.DVLMeasurement.jacobianCstar(origin, identity, z)
        err_c0.append(np.linalg.norm(z - y0 - C0 @ eps))
        err_cstar.append(np.linalg.norm(z - y0 - Cstar @ eps))
    return np.array(err_c0), np.array(err_cstar)


def final_rmse(runs: Sequence[FilterRun], traj: Trajectory, config: SimConfig) -> dict:
    """RMSE over the runs of each physical state at the end of the dive."""
    errors = {
        "attitude [rad]": [rotation_log(traj.R[-1].T @ r.R[-1]) for r in runs],
        "velocity [m/s]": [r.v[-1] - traj.v[-1] for r in runs],
        "position [m]": [r.p[-1] - traj.p[-1] for r in runs],
        "gyro bias [rad/s]": [r.bias_gyro[-1] - config.bias_gyro for r in runs],
        "accel bias [m/s^2]": [r.bias_accel[-1] - config.bias_accel for r in runs],
    }
    return {name: float(np.sqrt(np.mean(np.sum(np.square(e), axis=1))))
            for name, e in errors.items()}


def main() -> None:
    seeds = range(20)
    low, high = chi2_band(len(seeds), 3)
    for degrees in (5.0, 15.0):
        config = replace(SimConfig(), initial_sigma_attitude=np.deg2rad(degrees))
        traj = make_lawnmower(config)
        print(f"{len(seeds)} seeds, {config.duration:.0f} s lawnmower dive, "
              f"{degrees:.0f} deg initial attitude uncertainty")
        for filter_name, run in [("TG-EqF", run_tg_eqf), ("MEKF", run_mekf)]:
            runs = monte_carlo(config, seeds, run)
            print(f"  {filter_name}")
            for name, value in final_rmse(runs, traj, config).items():
                print(f"    final RMSE {name:20s} {value:.4g}")
            for name, block in BLOCKS.items():
                print(f"    final ANEES {name:9s} {anees(runs, block)[-1]:.2f}"
                      f"  (consistent: {low:.2f} to {high:.2f})")


if __name__ == "__main__":
    main()
