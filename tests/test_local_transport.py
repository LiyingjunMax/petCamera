"""Loopback-only H.264 RTSP/TCP fixture and offline synthetic HEVC decode."""

import re
import socketserver
import struct
import subprocess
import threading
import time

from petvision.config import SourceConfig
from petvision.stream import VideoStreamReader


def test_hevc_offline(tmp_path):
    path = tmp_path / "fixture.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=2960x1666:r=53/5",
            "-frames:v",
            "12",
            "-an",
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-x265-params",
            "pools=1:frame-threads=1:log-level=error",
            str(path),
        ],
        check=True,
        timeout=40,
        stderr=subprocess.PIPE,
    )
    reader = VideoStreamReader(SourceConfig(kind="file", uri=str(path), sample_fps=2))
    packets = [e.packet for e in reader.iter_events() if e.kind == "frame"]
    assert reader.stats.total_frames_read == 12 and len(packets) >= 2
    assert all(p.frame.shape[:2] == (540, 960) for p in packets)


class RTSP(socketserver.StreamRequestHandler):
    """One interleaved TCP track. Always serve the in-memory test fixture."""

    def handle(self):
        self.connection.settimeout(5)
        try:
            while line := self.rfile.readline(4096):
                op = line.split()[0]
                headers = {}
                while line := self.rfile.readline(4096).strip():
                    k, v = line.split(b":", 1)
                    headers[k.lower()] = v.strip()
                reply = b"RTSP/1.0 200 OK\r\nCSeq: " + headers[b"cseq"] + b"\r\n"
                body = b""
                if op == b"OPTIONS":
                    reply += b"Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN\r\n"
                if op == b"DESCRIBE":
                    body = (
                        b"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=fixture\r\nt=0 0\r\n"
                        b"m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=fmtp:96 packetization-mode=1\r\na=control:trackID=0\r\n"
                    )
                    reply += (
                        b"Content-Type: application/sdp\r\nContent-Length: %d\r\n"
                        % len(body)
                    )
                if op in (b"SETUP", b"PLAY"):
                    reply += b"Session: 12345\r\n"
                if op == b"SETUP":
                    reply += b"Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n"
                self.wfile.write(reply + b"\r\n" + body)
                if op == b"PLAY":
                    self.server.plays += 1
                    i = 0
                    for seq, nal in enumerate(self.server.units):
                        # Every frame is a single small IDR with SPS/PPS.
                        end = (nal[0] & 31) == 5
                        packet = (
                            struct.pack(
                                "!BBHII", 128, 224 if end else 96, seq, i * 9000, 1
                            )
                            + nal
                        )
                        self.wfile.write(
                            b"$\x00" + struct.pack("!H", len(packet)) + packet
                        )
                        if end:
                            i += 1
                            time.sleep(0.025)
                    return
        except (OSError, ValueError, KeyError):
            return


def test_synthetic_rtsp_reconnect():
    raw = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=128x96:r=10",
            "-frames:v",
            "32",
            "-an",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-g",
            "1",
            "-f",
            "h264",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
        timeout=15,
    ).stdout
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), RTSP) as server:
        server.units = [n for n in re.split(b"\\x00\\x00\\x00?\\x01", raw) if n]
        server.plays = 0
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            cfg = SourceConfig(
                kind="rtsp",
                uri=f"rtsp://127.0.0.1:{server.server_address[1]}/fixture",
                hevc_keyframe_grace_s=0,
                reconnect_initial_delay_s=0.05,
                max_reconnect_attempts=2,
            )
            reader = VideoStreamReader(cfg, max_runtime_s=6)
            frames = []
            for e in reader.iter_events():
                if e.kind == "frame":
                    frames.append((server.plays, e.packet.frame.shape))
            assert reader.stats.reconnect_count >= 1
            assert len({p for p, shape in frames if shape == (96, 128, 3)}) >= 2
        finally:
            server.shutdown()
            thread.join()
