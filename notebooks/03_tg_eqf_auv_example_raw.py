"""
TG-EqF for acoustic and depth aided inertial navigation.

Simulates an AUV lawnmower dive with a biased IMU, a Doppler velocity log
(DVL) and a pressure depth sensor, runs the C++ Tangent-Group equivariant
filter (gtsam_unstable.tgeqf.TGEqF) on it, and prints a Monte Carlo summary.
Settings follow Lunawat et al., "Equivariant Filter Design for Acoustic and
Depth Aided Inertial Navigation Systems," arXiv:2609.19742.

The navigation frame has z pointing down: gravity is (0, 0, +9.81) and depth
is the z component of position.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


@dataclass
class SimConfig:
    """Trajectory, sensor and filter settings (paper, Section 7.1)."""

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
    """Level lawnmower at constant speed with a sinusoidal depth profile."""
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

    cos_yaw, sin_yaw = np.cos(yaw), np.sin(yaw)
    zeros, ones = np.zeros_like(t), np.ones_like(t)
    R = np.stack([np.column_stack([cos_yaw, -sin_yaw, zeros]),
                  np.column_stack([sin_yaw, cos_yaw, zeros]),
                  np.column_stack([zeros, zeros, ones])], axis=1)
    v = np.column_stack([config.speed * cos_yaw, config.speed * sin_yaw, z_dot])
    p = np.column_stack([xy_fine[::fine], z])
    a_world = np.column_stack([-config.speed * rate * sin_yaw,
                               config.speed * rate * cos_yaw, z_ddot])
    specific_force = np.einsum("kji,kj->ki", R, a_world - config.gravity)
    omega = np.column_stack([zeros, zeros, rate])
    return Trajectory(t, R, v, p, omega, specific_force)
