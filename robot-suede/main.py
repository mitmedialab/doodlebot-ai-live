"""Doodlebot client — the module deployed onto each robot.

This is the *bot* half of the protocol whose server half lives in
``server-suede/robots.py``. It implements the **Locate → Poll → Draw** state
machine from the repo README:

    [*] --> Locate            # find self via aruco marker detection
    Locate --> Poll           # ask the server for a drawing (~1s)
    Poll --> Poll             # nothing yet, wait ~1s
    Poll --> Draw             # drawing received
    Draw --> Locate           # repeat
"""

from __future__ import annotations

import base64
import io
import json
import time
import wave
from dataclasses import dataclass, field
from typing import Callable, Literal, Optional, Union
import socket
import math
import threading
import requests
from collections import deque
from websockets.sync.client import connect
import numpy as np

HOST = "127.0.0.1"
BLE_PORT = 5000

# Set to True to enable social behaviors (facial expressions, speech, celebratory spins).
SOCIAL = False

robot = None
marker_map = None


def send(msg):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.connect((HOST, BLE_PORT))
        s.sendall(("fromPi|" + msg + "\n").encode())

        while True:
            data = s.recv(1024)

            if not data:
                raise RuntimeError("Connection closed")

            if b"ms" in data:
                return


WEBSOCKET_PORT = 8765
SPEAKER_PORT = 8877


def websocket_cmd(cmd, retries=30):
    for attempt in range(retries):
        try:
            print(hostname)
            uri = f"ws://localhost:8765"
            with connect(uri) as ws:
                ws.send(cmd)
                return ws.recv()
            return
        except ConnectionRefusedError:
            time.sleep(1)
    raise RuntimeError(f"websocket at {uri} never came up")


SPEAK_URL = "https://doodlebot.media.mit.edu/speak"
SPEAK_CHUNK_SIZE = 1024


def send_audio_data(wav_bytes: bytes, chunk_size: int = SPEAK_CHUNK_SIZE) -> float:
    """Stream WAV audio to the robot speaker websocket.

    Returns the clip duration in seconds.
    """
    with wave.open(io.BytesIO(wav_bytes)) as wav:
        sample_width = wav.getsampwidth()
        channels = wav.getnchannels()
        rate = wav.getframerate()
        duration = wav.getnframes() / rate

    uri = f"ws://{robot}.direct.mitlivinglab.org:{SPEAKER_PORT}"
    with connect(uri) as ws:
        ws.send(f"(1,{sample_width},{channels},{rate})")
        for i in range(0, len(wav_bytes), chunk_size):
            chunk = wav_bytes[i : i + chunk_size]
            ws.send(json.dumps({"audio_data": base64.b64encode(chunk).decode()}))

    return duration


def speak(text: str, voice_id: str = "1", pitch: float = 0, wait: bool = True) -> None:
    """Synthesize ``text`` on the server and play it through the robot speaker.

    Blocks for the length of the clip when ``wait`` is True.
    """
    resp = requests.post(
        SPEAK_URL,
        params={"voice": voice_id, "pitch": pitch},
        json={"text": text},
        timeout=30,
    )
    resp.raise_for_status()

    duration = send_audio_data(resp.content)
    if wait:
        time.sleep(duration)


ANIM = {
    "angry": "a",
    "annoyed": "y",
    "confused": "m",
    "disgust": "d",
    "engaged": "e",
    "fear": "f",
    "happy": "h",
    "love": "o",
    "neutral": "n",
    "sad": "s",
    "sleeping": "l",
    "surprise": "p",
    "wink": "i",
    "worried": "r",
    "wrong": "w",
}


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


@dataclass
class Config:
    name: str
    server_url: str = "https://doodlebot.media.mit.edu"
    poll_interval_seconds: float = 1.0


# --------------------------------------------------------------------------- #
# Wire types — mirror server-suede/robots.py.
#
# The two modules are deployed independently (separate git subrepos), so these
# are kept as a deliberately small, hand-maintained mirror of the server's
# pydantic models rather than a shared import.
# --------------------------------------------------------------------------- #


@dataclass
class Point:
    x: float
    y: float


Stroke = list[Point]


@dataclass
class Pose:
    x: float
    y: float
    headingDegrees: float = 0.0


@dataclass
class ArucoMarker:
    id: int
    position: Point
    angle: float
    sizeMm: Optional[float] = None


@dataclass
class LineCommand:
    distance: float
    penDown: bool
    kind: Literal["line"] = "line"


@dataclass
class SpinCommand:
    degrees: float
    kind: Literal["spin"] = "spin"


@dataclass
class ArcCommand:
    radius: float
    degrees: float
    kind: Literal["arc"] = "arc"


DrawingCommand = Union[LineCommand, SpinCommand, ArcCommand]


@dataclass
class DrawJob:
    jobId: str
    navigateTo: Pose
    navigateFrom: Pose
    commands: list[DrawingCommand]
    exitPose: Optional[Pose] = None


def _parse_command(raw: dict) -> DrawingCommand:
    kind = raw["kind"]
    if kind == "line":
        return LineCommand(distance=raw["distance"], penDown=raw["penDown"])
    if kind == "spin":
        return SpinCommand(degrees=raw["degrees"])
    if kind == "arc":
        return ArcCommand(radius=raw["radius"], degrees=raw["degrees"])
    raise ValueError(f"Unknown drawing command kind: {kind!r}")


# --------------------------------------------------------------------------- #
# Hardware / vision stubs — implemented when the module is flashed to a bot.
# --------------------------------------------------------------------------- #


@dataclass
class CameraFrame:
    """An opaque captured image (e.g. a numpy array on real hardware)."""

    width: int
    height: int
    pixels: object


@dataclass
class DetectedMarker:
    """An aruco marker seen in a frame, with its pixel-space corners."""

    id: int
    corners: list[Point]


def wait_for_server(host=HOST, port=BLE_PORT, timeout=60, interval=0.5):
    start = time.time()

    while True:
        try:
            with socket.create_connection((host, port), timeout=2):
                print(f"Server is available on {host}:{port}")
                return
        except OSError:
            if time.time() - start > timeout:
                raise TimeoutError(f"Timed out waiting for {host}:{port}")
            time.sleep(interval)


def wait_for_aruco_setup(robot_name, timeout=60, interval=1.0):
    url = f"http://127.0.0.1:8001/aruco/setup"

    start = time.time()

    while True:
        try:
            # Try a GET first (safe probe)
            r = requests.get(url, timeout=2)

            # Any non-5xx response means server is up
            if r.status_code < 500:
                print("ArUco endpoint is ready.")
                return True

        except requests.RequestException:
            pass

        if time.time() - start > timeout:
            raise TimeoutError(f"Timed out waiting for {url}")

        time.sleep(interval)


def setup_aruco_client(robot_name, marker_map):
    response = requests.post(
        f"http://127.0.0.1:8001/aruco/setup",
        json={"robot_name": robot_name, "marker_map": marker_map},
    )
    print("Status:", response.status_code)


def estimate_pose() -> Pose | None:

    try:
        resp = requests.get(f"http://127.0.0.1:8001/aruco/position", timeout=1.0)
        data = resp.json()

        print(data)
        angle = float(data["yaw"] * 180 / math.pi)
        print(angle)

        camera_offset_mm = 51.0
        rad = math.radians(angle)
        true_x = float(data["x"]) - math.cos(rad) * camera_offset_mm
        true_y = float(data["y"]) - math.sin(rad) * camera_offset_mm

        if data:
            return Pose(
                x=true_x,
                y=true_y,
                headingDegrees=float(data["yaw"] * 180 / math.pi),
            )
        return None
    except Exception as error:
        return None


def normalize_angle(a: float) -> float:
    while a > math.pi:
        a -= 2 * math.pi
    while a < -math.pi:
        a += 2 * math.pi
    return a


def navigate_to(target: Pose, current: Pose) -> None:
    """Drive the bot from current to target (pen up)."""

    dx = target.x - current.x
    dy = target.y - current.y

    print("naigating")
    print(target)
    print(current)

    # canvas-style coordinate system (same as your TS)
    target_heading = math.atan2(dy, dx)

    turn1 = normalize_angle(target_heading - math.radians(current.headingDegrees))
    distance = math.hypot(dx, dy)

    # Build commands exactly like your TS goToPoint()
    arc_cmd1 = ArcCommand(
        radius=0,
        degrees=math.degrees(turn1),  # convert radians → degrees for Arduino protocol
    )
    newAngle = current.headingDegrees + math.degrees(turn1)
    turn2 = normalize_angle(
        math.radians(newAngle) - math.radians(target.headingDegrees)
    )
    arc_cmd2 = ArcCommand(
        radius=0,
        degrees=math.degrees(
            -1 * turn2
        ),  # convert radians → degrees for Arduino protocol
    )
    # distanceCm = distance / 10
    # steps = distanceCm * CM_TO_STEPS

    line_cmd = LineCommand(distance=distance, penDown=False)

    # Execute through your existing pipeline
    execute_commands([arc_cmd1, line_cmd, arc_cmd2])
    print(arc_cmd1)
    print(line_cmd)
    print(arc_cmd2)


def send_command(cmd: str) -> None:
    print(f"Sending: {cmd}")
    send(cmd)


CM_TO_STEPS = 7.16 * 16


def execute_commands(
    commands: list[DrawingCommand],
    on_progress: Optional[Callable[[int], None]] = None,
) -> None:
    """Issue line/spin/arc commands to the drive + pen, in order.

    ``on_progress`` is called with how many commands are finished: before each one
    starts, and once more at the end. It must not block, or the robot pauses."""
    send_command(f"u,0")
    currentPen = 0
    for index, cmd in enumerate(commands):
        if on_progress is not None:
            on_progress(index)
        if isinstance(cmd, ArcCommand):
            if cmd.radius == 0:
                if currentPen == 1:
                    send_command(f"u,0")
                    currentPen = 0
            else:
                if currentPen == 0:
                    send_command(f"u,45")
                    currentPen = 1
            radiusInch = 0.0393701 * cmd.radius
            send_command(f"t,{radiusInch},{-1*cmd.degrees}")

        elif isinstance(cmd, LineCommand):
            if cmd.penDown:
                if currentPen == 0:
                    send_command(f"u,45")
                    currentPen = 1
            else:
                if currentPen == 1:
                    send_command(f"u,0")
                    currentPen = 0
            print("before")
            print(cmd.distance)
            distanceCm = cmd.distance / 10
            steps = distanceCm * CM_TO_STEPS
            send_command(f"m,{round(steps)},{round(steps)},2000,2000")

        elif isinstance(cmd, SpinCommand):
            send_command(f"t,0,{-1*cmd.degrees}")

    if on_progress is not None:
        on_progress(len(commands))


# --------------------------------------------------------------------------- #
# Server client — the real "robot talking to the server" half.
# --------------------------------------------------------------------------- #


class ServerClient:
    def __init__(self, config: Config) -> None:
        self._config = config
        self._session = requests.Session()

    def _url(self, path: str) -> str:
        return f"{self._config.server_url.rstrip('/')}{path}"

    def fetch_markers(self) -> dict[str, dict[str, float]]:
        """GET /api/robots/markers — the Locate step's known marker layout."""

        try:
            resp = self._session.get(
                self._url(f"/api/robots/markers?robot={robot}"),
                timeout=10,
            )
            resp.raise_for_status()

            markers = resp.json()["markers"]
            print(markers)

            return {
                str(m["id"]): {
                    "x": m["position"]["x"],
                    "y": m["position"]["y"],
                    "z": 0,
                    "yaw": m["yawRadians"],
                    "size": m["sizeMm"] / 1000,
                }
                for m in markers
            }

        except requests.exceptions.RequestException as e:
            print(f"Failed to fetch markers: {e}")
            return {}

        except (KeyError, ValueError) as e:
            print(f"Invalid marker response: {e}")
            return {}

    def check_in(
        self,
        status: Literal["locating", "ready", "drawing"],
        pose: Pose,
    ) -> Optional[DrawJob]:
        """``POST /api/robots/checkin`` — returns a job to draw, or ``None``.

        The server owns the canvas/occupancy model, so the bot only reports where
        it is; placement (region, rotation, offset) comes back inside the job.
        """
        payload = {
            "name": self._config.name,
            "status": status,
            "pose": {
                "x": pose.x,
                "y": pose.y,
                "headingDegrees": pose.headingDegrees,
            },
        }
        resp = self._session.post(
            self._url("/api/robots/checkin"), json=payload, timeout=10
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("action") != "draw":
            return None

        print("GO")
        print(body["navigateTo"])
        print("exit path")
        print(body.get("exitPath", []))

        return DrawJob(
            jobId=body["jobId"],
            navigateTo=Pose(
                x=body["navigateTo"]["x"],
                y=body["navigateTo"]["y"],
                headingDegrees=body["navigateTo"].get("headingDegrees", 0.0),
            ),
            navigateFrom=Pose(
                x=body["navigateFrom"]["x"],
                y=body["navigateFrom"]["y"],
                headingDegrees=body["navigateFrom"].get("headingDegrees", 0.0),
            ),
            commands=[_parse_command(c) for c in body["commands"]],
            exitPose=body.get("exitPose", None),
        )


class ProgressReporter:
    """Tells the server which command the robot is on, from a background thread.

    Purely for people watching their drawing appear, so it never gets in the way of
    drawing: ``report`` returns at once, failures are only printed, and if the
    network falls behind, only the newest progress is sent."""

    ATTEMPTS = 3
    RETRY_SECONDS = 1.0

    def __init__(self, config: Config) -> None:
        self._name = config.name
        self._url = f"{config.server_url.rstrip('/')}/api/robots/progress"
        # Not ServerClient's session: those aren't safe to share between threads.
        self._session = requests.Session()
        self._latest: Optional[tuple[str, int]] = None
        self._changed = threading.Condition()
        threading.Thread(target=self._run, daemon=True).start()

    def report(self, job_id: str, completed: int) -> None:
        with self._changed:
            self._latest = (job_id, completed)
            self._changed.notify()

    def _run(self) -> None:
        while True:
            with self._changed:
                while self._latest is None:
                    self._changed.wait()
                job_id, completed = self._latest
                self._latest = None
            self._send(job_id, completed)

    def _send(self, job_id: str, completed: int) -> None:
        payload = {"name": self._name, "jobId": job_id, "commandIndex": completed}
        for attempt in range(self.ATTEMPTS):
            try:
                self._session.post(
                    self._url, json=payload, timeout=3
                ).raise_for_status()
                return
            except requests.RequestException as e:
                print(f"Failed to report progress: {e}")
            with self._changed:
                # Wait before retrying, unless there is newer progress to send.
                if self._latest is None and attempt < self.ATTEMPTS - 1:
                    self._changed.wait(self.RETRY_SECONDS)
                if self._latest is not None:
                    return


# --------------------------------------------------------------------------- #
# State machine
# --------------------------------------------------------------------------- #


# def locate(client: ServerClient) -> Pose:
#     """Locate self via aruco code detection (README: ``Locate``)."""
#     # markers = client.fetch_markers()
#     # return estimate_pose(markers)
#     return estimate_pose()

POSE_WINDOW = 7
IDLE_SLEEP_SECONDS = 3

recent_poses = deque(maxlen=POSE_WINDOW)


def angle_diff(a, b):
    """Smallest difference between two headings in degrees."""
    return abs((a - b + 180) % 360 - 180)


def poses_consistent(poses, position_tolerance=50, angle_tolerance=5):
    if len(poses) < POSE_WINDOW:
        return False

    xs = [p.x for p in poses]
    ys = [p.y for p in poses]
    headings = [p.headingDegrees for p in poses]

    return (
        max(xs) - min(xs) <= position_tolerance
        and max(ys) - min(ys) <= position_tolerance
        and max(
            angle_diff(headings[i], headings[j])
            for i in range(POSE_WINDOW)
            for j in range(i + 1, POSE_WINDOW)
        )
        <= angle_tolerance
    )


def run(client: ServerClient) -> None:
    """Run the Locate → Poll → Draw loop forever."""

    progress = ProgressReporter(config)
    current_face = "happy"  # matches the display("(d,h)") at startup
    while True:
        # --- Locate ---------------------------------------------------------
        pose = None
        job: Optional[DrawJob] = None
        idle_since: Optional[float] = None  # when we located with no job to draw

        while pose is None or job is None:

            marker_map = client.fetch_markers()

            setup_aruco_client(hostname, marker_map)

            # Try to localize
            new_pose = estimate_pose()
            if new_pose is not None:
                recent_poses.append(new_pose)

                if poses_consistent(recent_poses):
                    avg_x = sum(p.x for p in recent_poses) / len(recent_poses)
                    avg_y = sum(p.y for p in recent_poses) / len(recent_poses)

                    # Average heading correctly
                    sin_sum = sum(
                        math.sin(math.radians(p.headingDegrees)) for p in recent_poses
                    )
                    cos_sum = sum(
                        math.cos(math.radians(p.headingDegrees)) for p in recent_poses
                    )

                    avg_heading = math.degrees(math.atan2(sin_sum, cos_sum))
                    pose = Pose(x=avg_x, y=avg_y, headingDegrees=avg_heading)
                    recent_poses.clear()  # optional
            else:
                recent_poses.clear()
                idle_since = None
                # SOCIAL: the robot doesn't know where it is -- confused
                if SOCIAL and current_face != "confused":
                    websocket_cmd(f"(d,{ANIM['confused']})")  # dizzy while spinning
                    current_face = "confused"
                execute_commands([SpinCommand(degrees=10)])
                continue

            # Poll for a job if we have a pose
            if pose is not None:
                new_job = client.check_in("ready", pose)
                if new_job is not None:
                    job = new_job
                    idle_since = None
                    if current_face != "happy":
                        websocket_cmd(f"(d,{ANIM['happy']})")  # got work, wake up
                        current_face = "happy"
                elif SOCIAL:
                    # SOCIAL: If the robot has been idle for more than 3 seconds, switch to sleep
                    if idle_since is None:
                        idle_since = time.monotonic()
                    if time.monotonic() - idle_since > IDLE_SLEEP_SECONDS:
                        if current_face != "sleeping":
                            websocket_cmd(f"(d,{ANIM['sleeping']})")
                            current_face = "sleeping"
                    # SOCIAL: If < 3 seconds, the robot has found its place -- it's happy
                    elif current_face != "happy":
                        websocket_cmd(f"(d,{ANIM['happy']})")  # found the marker
                        speak("Locked and loaded!")
                        current_face = "happy"

            if pose is None:
                if len(recent_poses) < POSE_WINDOW:
                    time.sleep(0.1)
            else:
                if job is None:
                    time.sleep(config.poll_interval_seconds)

        # --- Draw -----------------------------------------------------------
        print(f"[{config.name}] drawing {job.jobId} ({len(job.commands)} commands)")
        speak("Here we go!", wait=False)
        print(job.navigateTo)
        navigate_to(job.navigateTo, pose)
        execute_commands(
            job.commands,
            on_progress=lambda completed: progress.report(job.jobId, completed),
        )
        if job.exitPose:
            navigate_to(
                Pose(
                    x=job.exitPose["x"],
                    y=job.exitPose["y"],
                    headingDegrees=job.exitPose["headingDegrees"],
                ),
                job.navigateFrom,
            )

        send_command("u,0")
        if SOCIAL:
            # SOCIAL: celebrate finishing the drawing with a spin
            websocket_cmd(f"(d,{ANIM['happy']})")
            speak("All finished!", wait=False)
            execute_commands([SpinCommand(degrees=360)])


if __name__ == "__main__":

    import argparse

    hostname = socket.gethostname()
    print("hostname", hostname)
    parser = argparse.ArgumentParser(description="Doodlebot client")
    parser.add_argument(
        "--server", default="https://doodlebot.media.mit.edu", help="server base URL"
    )
    wait_for_server()
    wait_for_aruco_setup(hostname, 300)
    args = parser.parse_args()
    config = Config(name=hostname, server_url=args.server)
    client = ServerClient(config)
    print(f"[{config.name}] starting; server = {config.server_url}")

    robot = hostname
    marker_map = client.fetch_markers()

    setup_aruco_client(hostname, marker_map)
    websocket_cmd("(d,h)")
    run(client)
