"""Run the optional dual YAM tests with RoboCurve's yam_arena on PYTHONPATH."""

from importlib.util import find_spec
import unittest

import numpy as np


@unittest.skipUnless(find_spec("yam_arena"), "requires the YAM station and URDF")
class TestYam(unittest.TestCase):
    def test_synchronized_targets(self):
        from simple_rua_envs import yam

        ready = yam.joint_pos(yam.HOME)
        point = ready.copy()
        point[0], point[6], point[7], point[13] = .4, 0., -.2, .25
        path, ends = yam.path(yam.HOME, [point, ready], 250)
        q = path[ends[0]-1]
        np.testing.assert_allclose(q[[6, 7, 14, 15]], [0, 0, -yam.OPEN/8, -yam.OPEN/8])
        np.testing.assert_allclose(yam.joint_pos(q), point)
        np.testing.assert_allclose(path[-1], yam.HOME)
        self.assertEqual(len(path), ends[-1])
        speeds = np.abs(np.diff(np.vstack([yam.HOME, path]), axis=0)) * 250
        self.assertTrue(np.all(speeds <= np.tile(yam.SPEED, 2)))
        self.assertTrue(np.all(speeds.reshape(-1, 8)[:, :6] <= 1.5))

    def test_reject_invalid_commands(self):
        from simple_rua_envs import yam

        ready = yam.joint_pos(yam.HOME)
        for points in ([], [ready[:-1]], [ready + [1.]], [ready, ready[:-1]], [[np.nan] * 14],
                       [[10.] + ready[1:]], [ready[:-1] + [1.01]], [ready] * 350):
            with self.assertRaises(ValueError):
                yam.path(yam.HOME, points, 250)
        for args in ({}, dict(yaw=0, quat_wxyz=[1, 0, 0, 0]), dict(quat_wxyz=[0]*4), dict(yaw=0)):
            with self.assertRaises(ValueError):
                yam.solve(np.zeros(3), 4, 3, 2, **args)

    def test_tcp_in_table_frame(self):
        from simple_rua_envs import yam
        from yam_arena import ik

        for sign in (-1, 1):
            base = np.array([sign * .305, -.3, .0025])
            goal = [sign * .22, -.05, .11]
            for orientation in (dict(yaw=0), dict(quat_wxyz=[0, 1, 0, 0])):
                joints = yam.solve(base, *goal, **orientation)
                p, r = ik.tcp_pose(joints)
                np.testing.assert_allclose(base + yam.FORWARD.apply(p), goal, atol=.0003)
                np.testing.assert_allclose(yam.FORWARD.as_matrix() @ r, np.diag([1, -1, -1]), atol=.001)
