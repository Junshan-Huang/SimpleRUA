"""RoboCurve YAM station. Two 7-D commands drive 16 physical joints."""

import numpy as np
from scipy.spatial.transform import Rotation
from yam_arena import constants as c, ik


SIDES = ("left", "right")
OPEN = -2 * c.FINGER_OPEN
HOME = (c.READY + [c.FINGER_OPEN] * 2) * 2
# Map station +X forward and +Y left into table +Y forward and -X left.
FORWARD = Rotation.from_euler("z", 90, degrees=True)
LIMITS = np.column_stack((ik.LOWER, ik.UPPER))
SPEED = np.array([c.SHOULDER["velocity"]] * 3 + [c.WRIST["velocity"]] * 3
                 + [c.GRIPPER["velocity"]] * 2)


def joint_pos(q):
    arms = np.asarray(q, float).reshape(2, 8)
    grip = np.clip(arms[:, 6:].mean(axis=1) / c.FINGER_OPEN, 0., 1.)
    return np.column_stack((arms[:, :6], grip)).ravel().tolist()


def targets(points):
    a = np.asarray(points, float)
    if a.ndim != 2 or a.shape[1] != 14 or not len(a) or not np.isfinite(a).all():
        raise ValueError("Expected finite 14-D waypoints [left q1..6, opening, right q1..6, opening]")
    a = a.reshape(-1, 2, 7)
    if np.any(a[:, :, -1] < 0) or np.any(a[:, :, -1] > 1):
        raise ValueError("YAM gripper opening must be in [0, 1]")
    if np.any(a[:, :, :6] < ik.LOWER - 1e-6) or np.any(a[:, :, :6] > ik.UPPER + 1e-6):
        raise ValueError("YAM joint target outside the URDF limits")
    fingers = np.repeat(a[:, :, 6:] * c.FINGER_OPEN, 2, axis=2)
    return np.concatenate([a[:, :, :6].clip(ik.LOWER, ik.UPPER), fingers], axis=2).reshape(-1, 16)


def path(current, points, hz):
    """Synchronize both arms, with zero target speed at stops and a bounded command slew."""
    q = np.vstack([current, targets(points)])
    delta = np.diff(q, axis=0)
    speed = np.minimum(SPEED, [1.5] * 6 + [np.inf] * 2)
    seconds = (1.5 * abs(delta) / np.tile(speed, 2)).max(axis=1)
    if np.maximum(seconds, .25).sum() > 85:
        raise ValueError("YAM trajectory too long. Split the waypoints.")
    ticks = np.ceil(np.maximum(seconds, .25) * hz).astype(int)
    segments = []
    for start, change, n in zip(q[:-1], delta, ticks, strict=True):
        t = np.arange(1, n+1)[:, None] / n
        segments.append(start + change * t**2 * (3 - 2*t))
    return np.vstack(segments), ticks.cumsum().tolist()


def solve(base, x, y, z, yaw=None, quat_wxyz=None):
    if (yaw is None) == (quat_wxyz is None):
        raise ValueError("Specify yaw or quat_wxyz")
    if yaw is not None:
        rot = Rotation.from_euler("z", yaw, degrees=True) * Rotation.from_euler("x", 180, degrees=True)
    else:
        if len(quat_wxyz) != 4 or not np.isclose(np.linalg.norm(quat_wxyz), 1.):
            raise ValueError("Expected a unit quaternion")
        rot = Rotation.from_quat(quat_wxyz, scalar_first=True)
    pos = FORWARD.inv().apply(np.array([x, y, z]) - base)
    r = (FORWARD.inv() * rot).as_quat()
    if not np.isfinite(np.r_[pos, r]).all():
        raise ValueError("Expected a finite TCP pose")
    q, dp, dr = ik.solve(pos, r, iters=48)
    if not (dp <= .0003 and dr <= .001):
        raise ValueError("No YAM IK solution within 0.3 mm and 0.001 rad")
    return q.tolist()
