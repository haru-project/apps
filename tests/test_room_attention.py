"""Run inside the flavor's reasoner image on an isolated ROS domain."""
from pathlib import Path
import sys
from time import monotonic, sleep

import pytest

pytest.importorskip('haru_agent_reasoner_msgs.msg')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import room_attention as room
from action_msgs.msg import GoalStatus, GoalStatusArray
from haru2_core_msgs.msg import MotorStatus
from haru_belief_msgs.msg import PersonState
from rclpy.action import ActionServer, CancelResponse
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node


def test_inputs_survive_runner_teardown_and_stop_releases_only_borrowed_inputs(monkeypatch):
    from types import SimpleNamespace
    inputs = room.RoomInputs(SimpleNamespace(scenarios=set()))
    enabled = {'video_input': False, 'audio_input': True, 'skeletons': False, 'belief': False,
               'recognition': True, 'verification': True, 'localization': True}
    busy = False

    def gateway(port, path, data=None, timeout=3):
        if path == '/system':
            return {'state': 'running', 'hold': {'apps': []}}
        if path == '/launch-records/active':
            return {'record': {'app_id': 'school'} if busy else None}
        if path == '/flavour':
            return {'flavour': 'user-multilingual'}
        if path.endswith('/devices'):
            return {'devices': [
                {'device_id': name, 'labels': [label], 'is_connected': True,
                 'capabilities': [{'name': cap, 'is_enabled': enabled[cap]}]}
                for name, label, cap in [('cam', 'kinect-azure', 'video_input'), ('mic', 'zoom-h8', 'audio_input')]]}
        if path.endswith('/command'):
            enabled[data['capability']] = data['command_type'] == 'enable'
            return {'success': True}
        _, _, _, name, method = path.split('/')
        if method == 'get_state':
            return {'state': {'current_state': {'id': 3 if enabled[name] else 2}}}
        enabled[name] = data['transition_id'] == 3
        return {'result': {'success': True}}

    monkeypatch.setattr(room, 'api', gateway)
    inputs.ensure()
    assert all(enabled.values())
    busy = True
    enabled['video_input'] = enabled['belief'] = False
    inputs.ensure()
    assert not enabled['video_input'] and not enabled['belief']
    busy = False
    inputs.ensure()
    assert all(enabled.values())
    inputs.release()
    assert not any(enabled[k] for k in ('video_input', 'skeletons', 'belief'))
    assert all(enabled[k] for k in ('audio_input', 'recognition', 'verification', 'localization'))


def test_room_handoff_wake_and_stack_stop():
    room.rclpy.init()
    n = room.RoomAttention()
    robot = Node('simulated_room')
    ex = MultiThreadedExecutor(num_threads=4)
    ex.add_node(n)
    ex.add_node(robot)
    goals, canceled, tracks = [], [], []
    hold_gesture = True

    def play(handle):
        goals.append(handle.request)
        end = monotonic() + 3
        while hold_gesture and not handle.is_cancel_requested and monotonic() < end:
            sleep(.02)
        if handle.is_cancel_requested:
            canceled.append(handle.request.id)
            handle.canceled()
        else:
            handle.succeed()
        return room.AdvancedRoutine.Result(id=handle.request.id, played=not handle.is_cancel_requested)

    server = ActionServer(robot, room.AdvancedRoutine, '/haru2/advanced_action_routine', play,
                          cancel_callback=lambda _: CancelResponse.ACCEPT,
                          callback_group=ReentrantCallbackGroup())
    robot.create_subscription(room.TrackCommand, '/haru2/cmd_track', tracks.append, 10)
    pub = robot.create_publisher(room.PersonsState, '/perception/fusion/persons', 1)
    motors = robot.create_publisher(room.MotorsInfo, '/haru2/motors_info', 1)
    routine = robot.create_publisher(room.RoutineStatus, '/haru2/routine_status', 1)
    status = robot.create_publisher(GoalStatusArray, '/haru_agent/new_task_raw/_action/status',
                                   room.QoSProfile(depth=1, durability=room.DurabilityPolicy.TRANSIENT_LOCAL))
    playing = 5000
    person = PersonState(uuid='child')
    person.pose.head_frame_id = 'head'
    person.speaking.is_speaking = True
    visible = [person]
    healthy = True
    def pump(done, timeout=3):
        end = monotonic() + timeout
        while monotonic() < end:
            stamp = robot.get_clock().now().to_msg()
            person.pose.last_update = person.speaking.last_update = stamp
            msg = room.PersonsState(persons=visible)
            msg.header.stamp = stamp
            motor = MotorStatus(motor_name='neck')
            motor.error.failed_read = not healthy
            motors.publish(room.MotorsInfo(motors=[motor]))
            routine.publish(room.RoutineStatus(playing=bool(playing), id=playing))
            pub.publish(msg)
            ex.spin_once(timeout_sec=.02)
            sleep(.005)
            if done():
                return
        assert done()

    try:
        n.inputs.until = monotonic() + 60
        pump(lambda: goals and tracks)
        assert goals[0].id == room.NOD and goals[0].disable_audio and not goals[0].loop
        assert any(t.track_frame == 'person_identity/child/gaze_frame' for t in tracks)
        status.publish(GoalStatusArray(status_list=[GoalStatus(status=GoalStatus.STATUS_ACCEPTED)]))
        pump(lambda: canceled and n.scenarios)
        assert canceled == [room.NOD]
        playing = room.SLEEPING
        pump(lambda: n.asleep)
        assert len(goals) == 1
        hold_gesture = False
        status.publish(GoalStatusArray(status_list=[GoalStatus(status=GoalStatus.STATUS_SUCCEEDED)]))
        pump(lambda: not n.scenarios)
        assert len(goals) == 1
        n.cooldown = n.rest_until = 0
        pump(lambda: len(goals) == 2)
        assert goals[-1].id == room.WAKE
        playing = room.WAKE
        pump(lambda: not n.asleep and n.gesture_handle is None)
        playing = 0
        pump(lambda: bool(n.target))
        healthy = False
        pump(lambda: not n.target and tracks[-1].command == room.TrackCommand.STOP_TRACKING)
        healthy = True
        pump(lambda: bool(n.target))
        visible.clear()
        pump(lambda: not n.target)
        visible.append(person)
        pump(lambda: bool(n.target))
        n.inputs.stop.set()
        pump(lambda: not n.target and tracks[-1].command == room.TrackCommand.STOP_TRACKING)
        assert len(goals) == 2
    finally:
        n.inputs.stop.set()
        n.yield_robot()
        ex.shutdown(timeout_sec=4)
        server.destroy()
        robot.destroy_node()
        n.destroy_node()
        room.rclpy.shutdown()
