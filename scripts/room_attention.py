"""Silent room attention for the Multilingual Container Manager flavor."""
from collections import deque
import json
import signal
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from urllib.request import Request, urlopen

import rclpy
from action_msgs.msg import GoalStatus, GoalStatusArray
from haru2_core_msgs.action import AdvancedRoutine
from haru2_core_msgs.msg import MotorsInfo, RoutineStatus, TrackCommand, TTSStatus
from haru_agent_reasoner_msgs.msg import ScenarioProgressState
from haru_belief_msgs.msg import PersonsState
from rclpy.action import ActionClient
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, qos_profile_sensor_data
from rclpy.signals import SignalHandlerOptions


def api(port, path, data=None, timeout=3):
    body = json.dumps(data).encode() if data is not None else None
    request = Request(f'http://127.0.0.1:{port}{path}', data=body,
                      headers={'Content-Type': 'application/json'})
    with urlopen(request, timeout=timeout) as reply:
        return json.load(reply)


def runner_busy(system):
    return bool((system.get('hold') or {}).get('apps') or
                api(8100, '/launch-records/active')['record'] is not None)


def room_is_free():
    system = api(8100, '/system')
    return (system['state'] == 'running' and not runner_busy(system)
            and api(8100, '/flavour')['flavour'] == 'user-multilingual')


# Core's normal waiting loops can yield to a short silent acknowledgment.
WAITING_LOOPS = {0, 5000, 5001, 6000, 6001}
LISTEN, NOD, WAKE, SLEEPING, FALLING_ASLEEP = 2005, 2007, 2044, 2045, 2046


class RoomInputs:
    """Borrow existing inputs. The Runner takes ownership during a launch."""
    def __init__(self, node):
        self.node = node
        self.until = 0.
        self.stop = Event()
        self.owned = []
        self.thread = Thread(target=self.run, daemon=True)

    def command(self, key, enable):
        kind, name, capability = key
        if kind == 'device':
            result = api(8103, '/api/device-manager/devices/command', {
                'device_id': name, 'capability': capability,
                'command_type': 'enable' if enable else 'disable', 'params': {}}, timeout=15)
            return result.get('success') is True
        result = api(8103, f'/api/supervisor/{name}/change_state',
                     {'transition_id': 3 if enable else 4}, timeout=90)
        return 'error' not in result and result.get('result', {}).get('success') is not False

    def acquire(self, key):
        if (not self.stop.is_set() and not self.node.scenarios and
                room_is_free() and self.command(key, True) and key not in self.owned):
            self.owned.append(key)

    def ensure(self):
        devices = api(8103, '/api/device-manager/devices')['devices']
        services = []
        for label, cap, needed in [('kinect-azure', 'video_input', ('skeletons', 'belief')),
                                   ('zoom-h8', 'audio_input', ('recognition', 'localization', 'verification'))]:
            for d in devices:
                if not d['is_connected'] or label not in d['labels']:
                    continue
                state = next((c for c in d['capabilities'] if c['name'] == cap), None)
                if state is None:
                    continue
                if not state['is_enabled']:
                    self.acquire(('device', d['device_id'], cap))
                services.extend(needed)
                break
        for name in services:
            if self.stop.is_set() or self.node.scenarios:
                return
            state = api(8103, f'/api/supervisor/{name}/get_state')['state']['current_state']
            if state['id'] == 2:  # Container Manager supervises configuration and recovery.
                self.acquire(('service', name, ''))

    def release(self):
        for key in self.owned[::-1]:
            try:
                if self.node.scenarios or runner_busy(api(8100, '/system')):
                    break
                self.command(key, False)
            except (OSError, ValueError, KeyError):
                continue
        self.owned.clear()

    def run(self):
        next_check = 0.
        while not self.stop.is_set():
            try:
                if not room_is_free() or self.node.scenarios:
                    self.until = 0.
                else:
                    self.until = monotonic() + 2
                    if monotonic() >= next_check and self.node.motors_until > monotonic():
                        next_check = monotonic() + 6
                        self.ensure()
            except (OSError, ValueError, KeyError) as exc:
                self.until = 0.
                self.node.get_logger().warning(f'Room inputs unavailable: {exc}', throttle_duration_sec=30)
            self.stop.wait(.5)
        self.release()


class RoomAttention(Node):
    def __init__(self):
        super().__init__('multilingual_room_attention')
        self.sent_stamps = deque(maxlen=32)
        self.track = self.create_publisher(TrackCommand, '/haru2/cmd_track', 1)
        self.create_subscription(TrackCommand, '/haru2/cmd_track', self.observe_tracking, 10)
        self.actions = ActionClient(self, AdvancedRoutine, '/haru2/advanced_action_routine')
        self.scenarios = set()
        self.motors_until = self.routine_until = self.rest_until = self.cooldown = 0.
        self.playing = 0
        self.speaking = False
        self.asleep = False
        self.people = {}
        self.target = ''
        self.speaker = ''
        self.target_since = 0.
        self.pending = None
        self.gesture_handle = None
        self.generation = 0
        self.inputs = RoomInputs(self)
        self.create_subscription(MotorsInfo, '/haru2/motors_info', self.motors, qos_profile_sensor_data)
        self.create_subscription(TTSStatus, '/haru2/tts_status',
                                 lambda msg: setattr(self, 'speaking', msg.status == TTSStatus.PLAYING),
                                 qos_profile_sensor_data)
        self.create_subscription(RoutineStatus, '/haru2/routine_status', self.routine, qos_profile_sensor_data)
        self.create_subscription(PersonsState, '/perception/fusion/persons', self.observe, qos_profile_sensor_data)
        retained = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        self.create_subscription(ScenarioProgressState, '/haru_agent/scenario_progress/state',
                                 lambda msg: self.busy('episode', msg.running), retained)
        for path in ('/haru_agent/new_task_raw', '/haru_agent/run_episode', '/execute_task'):
            self.create_subscription(GoalStatusArray, path + '/_action/status',
                lambda msg, source=path: self.busy(source, any(s.status in (
                    GoalStatus.STATUS_ACCEPTED, GoalStatus.STATUS_EXECUTING, GoalStatus.STATUS_CANCELING)
                    for s in msg.status_list)), retained)
        self.create_timer(.2, self.tick)
        self.create_timer(5., lambda: Path('/tmp/room-attention.alive').touch())

    def busy(self, source, running):
        if running:
            self.scenarios.add(source)
            self.yield_robot()
        elif source in self.scenarios:
            self.scenarios.remove(source)
            self.rest_until = monotonic() + 3

    def motors(self, msg):
        healthy = msg.motors and all(m.motor_name and not (m.status_byte & ~0x33) and
            not any(getattr(m.error, k) for k in m.error.get_fields_and_field_types()) for m in msg.motors)
        self.motors_until = monotonic() + 3 if healthy else 0.

    def routine(self, msg):
        self.playing = msg.id if msg.playing else 0
        self.routine_until = monotonic() + 3
        if self.playing in (SLEEPING, FALLING_ASLEEP):
            self.asleep = True
        elif self.playing not in WAITING_LOOPS:
            self.asleep = False

    def recent(self, stamp, limit):
        age = (self.get_clock().now().nanoseconds - stamp.sec * 10**9 - stamp.nanosec) / 10**9
        return -.2 <= age <= limit

    def observe(self, msg):
        now = monotonic()
        self.people = {}
        if not self.recent(msg.header.stamp, 2):
            return
        for p in msg.persons:
            key = p.identity.person_key or p.uuid
            if not key or not (p.pose.head_frame_id or p.pose.body_frame_id) or not self.recent(p.pose.last_update, 2):
                continue
            speaking = p.speaking.is_speaking and self.recent(p.speaking.last_update, 1.5)
            self.people[f'person_identity/{key}/gaze_frame'] = (now, speaking)

    def observe_tracking(self, msg):
        stamp = (msg.header.stamp.sec, msg.header.stamp.nanosec)
        if stamp not in self.sent_stamps:
            # A subsequent scenario command owns tracking, including its stop.
            self.target = ''
            self.rest_until = monotonic() + 3

    def gaze(self, frame):
        msg = TrackCommand(command=TrackCommand.START_TRACKING if frame else TrackCommand.STOP_TRACKING,
                           track_frame=frame or 'empty', disable_base=True)
        msg.header.frame_id = 'world'
        msg.header.stamp = self.get_clock().now().to_msg()
        self.sent_stamps.append((msg.header.stamp.sec, msg.header.stamp.nanosec))
        self.track.publish(msg)
        self.target = frame
        self.target_since = monotonic()

    def yield_robot(self):
        if self.target:
            self.gaze('')
        if self.pending is not None or self.gesture_handle is not None:
            self.generation += 1
            if self.gesture_handle is not None:
                self.gesture_handle.cancel_goal_async()
                self.gesture_handle = None
        self.speaker = ''

    def gesture(self, routine_id):
        if self.pending is not None or self.gesture_handle is not None or not self.actions.server_is_ready():
            return False
        if self.target:
            self.gaze('')  # The routine owns the neck until its result.
        generation = self.generation
        self.cooldown = monotonic() + (8 if routine_id == WAKE else 6)
        goal = AdvancedRoutine.Goal(id=routine_id, disable_audio=True, disable_base_yaw=True, loop=False)
        self.pending = self.actions.send_goal_async(goal)
        def accepted(future):
            self.pending = None
            try:
                handle = future.result()
            except Exception as exc:
                self.get_logger().warning(f'Room routine was unavailable: {exc}')
                return
            if not handle.accepted:
                return
            if generation != self.generation:
                handle.cancel_goal_async()
                return
            self.gesture_handle = handle
            def finished(result):
                if self.gesture_handle is handle:
                    self.gesture_handle = None
                    try:
                        if routine_id == WAKE and result.result().result.played:
                            self.asleep = False
                    except Exception as exc:
                        self.get_logger().warning(f'Room routine result unavailable: {exc}')
            handle.get_result_async().add_done_callback(finished)
        self.pending.add_done_callback(accepted)
        return True

    def tick(self):
        now = monotonic()
        if self.inputs.stop.is_set() or self.scenarios or self.speaking or now < self.rest_until or now >= min(
                self.motors_until, self.routine_until, self.inputs.until):
            self.yield_robot()
            return
        if self.pending is not None or self.gesture_handle is not None:
            return
        if self.asleep:
            if self.playing in WAITING_LOOPS | {SLEEPING} and now >= self.cooldown:
                self.gesture(WAKE)
            return
        if self.playing not in WAITING_LOOPS:
            if self.target:
                self.gaze('')
            return
        visible = sorted(k for k,(seen,_) in self.people.items() if now - seen < 2)
        if not visible:
            self.yield_robot()
            return
        speakers = [k for k in visible if self.people[k][1]]
        candidates = speakers or visible
        target = self.target if self.target in candidates else candidates[0]
        if not speakers and target == self.target and now - self.target_since > 9:
            target = candidates[(candidates.index(target) + 1) % len(candidates)]
        changed = target != self.target
        if changed:
            self.gaze(target)
        speaker = target if target in speakers else ''
        if not speaker:
            self.speaker = ''
        if now >= self.cooldown and (changed or (speaker and self.speaker != speaker)):
            if self.gesture(NOD if speaker else LISTEN):
                self.speaker = speaker


def main():
    rclpy.init(signal_handler_options=SignalHandlerOptions.NO)
    node = RoomAttention()
    closing = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: closing.set())
    node.inputs.thread.start()
    try:
        while not closing.is_set():
            rclpy.spin_once(node, timeout_sec=.15)
    finally:
        node.inputs.stop.set()
        node.inputs.until = 0.
        node.yield_robot()
        end = monotonic() + 2
        while rclpy.ok() and monotonic() < end:
            rclpy.spin_once(node, timeout_sec=.1)
        node.inputs.thread.join()
        node.destroy_node()
        rclpy.shutdown()


if __name__ == '__main__':
    main()
