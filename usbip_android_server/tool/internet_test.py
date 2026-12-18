"""Run the Android instrumentation echo device through real Cloudflare and Windows USB/IP."""
import hashlib
import os
from pathlib import Path
import queue
import re
import socket
import struct
import subprocess as sp
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
ADB = Path(os.environ["LOCALAPPDATA"]) / "Android/Sdk/platform-tools/adb.exe"
CF = ROOT.parent / "UsbipServerAgent/cloudflared.exe"
USBIP = Path(os.environ["ProgramFiles"]) / "USBip/usbip.exe"


def read(sock, length):
    data = bytearray()
    while len(data) < length:
        block = sock.recv(length - len(data))
        if not block:
            raise EOFError("TCP relay closed")
        data.extend(block)
    return bytes(data)


def transfer(port, alias):
    # Windows CLI verifies the private device list. Only the test harness knows
    # the random bus ID. No kernel driver is attached to a synthetic peripheral.
    cli = sp.run([USBIP, "--tcp-port", str(port), "list", "-r", "127.0.0.1"],
                 capture_output=True, timeout=18)
    print("Windows usbip.exe list returned", cli.returncode, flush=True)
    if cli.returncode:
        print((cli.stdout + cli.stderr).decode(errors="replace")[:210], flush=True)
    with socket.create_connection(("127.0.0.1", port), timeout=15) as sock:
        sock.sendall(struct.pack(">HHI", 0x111, 0x8005, 0))
        if read(sock, 12) != struct.pack(">HHII", 0x111, 5, 0, 0):
            raise ValueError("Unexpected device list")
    sent, received = hashlib.sha256(), hashlib.sha256()
    start = time.monotonic()
    with socket.create_connection(("127.0.0.1", port), timeout=15) as sock:
        sock.sendall(struct.pack(">HHI32s", 0x111, 0x8003, 0, alias.encode()))
        if read(sock, 8) != struct.pack(">HHI", 0x111, 3, 0):
            raise ValueError("Import rejected")
        if read(sock, 312)[256:288].rstrip(b"\0") != alias.encode():
            raise ValueError("Unexpected bus ID")
        for n in range(16):
            payload = os.urandom(65536)
            sent.update(payload)
            for direction in (0, 1):
                seq = 2*n + direction + 1
                packet = struct.pack(">7I20x", 1, seq, 0x10002, direction, 1, 0, len(payload))
                sock.sendall(packet if direction else packet + payload)
                command, reply_seq, _, _, _, status, length = struct.unpack(">7I20x", read(sock, 48))
                if (command, reply_seq, status, length) != (3, seq, 0, len(payload)):
                    raise ValueError("Bad USB/IP completion")
            received.update(read(sock, len(payload)))
    if sent.digest() != received.digest():
        raise ValueError("Payload mismatch")
    print("PASS 1048576 bytes each way, 32 transfers, %.2fs, SHA256 %s" %
          (time.monotonic() - start, received.hexdigest()), flush=True)


def run(serial):
    adb = [ADB, "-s", serial]
    proc = sp.Popen(adb + ["shell", "am", "instrument", "-w", "-r",
        "com.snakeusbip.server.test/com.snakeusbip.server.TunnelTest"],
        stdout=sp.PIPE, stderr=sp.STDOUT, text=True)
    lines = queue.Queue()

    def consume():
        for line in proc.stdout:
            lines.put(line.strip())
        lines.put(None)

    threading.Thread(target=consume, daemon=True).start()
    deadline = time.monotonic() + 210
    verified = False
    endpoint = None
    attempts = 0
    try:
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=4)
            except queue.Empty:
                line = ""
            if line is None:
                break
            match = re.search(r"endpoint=https://([a-z0-9-]+\.trycloudflare\.com)/(1-[a-z0-9]+)", line)
            if match:
                endpoint = match.groups()
                attempts = 0
                print("Android confirmed Cloudflare DNS", flush=True)
            elif line and "endpoint=" not in line:
                print(line[:220], flush=True)
                if "INSTRUMENTATION_RESULT: bytes=1048576" in line and verified:
                    return
            if not endpoint or verified or attempts >= 5:
                continue
            hostname, alias = endpoint
            attempts += 1
            with socket.socket() as temp:
                temp.bind(("127.0.0.1", 0))
                port = temp.getsockname()[1]
            proxy = sp.Popen([CF, "access", "tcp", "--hostname", hostname, "--url", f"localhost:{port}"],
                             stdout=sp.DEVNULL, stderr=sp.PIPE)
            try:
                time.sleep(1.5)
                transfer(port, alias)
                verified = True
            except (OSError, EOFError, sp.TimeoutExpired) as exc:
                print("Retry", type(exc).__name__, flush=True)
            finally:
                proxy.terminate()
                for msg in proxy.communicate(timeout=8)[1].decode(errors="replace").splitlines():
                    if "ERR" in msg:
                        print(msg.replace(hostname, "[test tunnel]")[:160], flush=True)
        raise RuntimeError("Missing verified Android completion")
    finally:
        if proc.poll() is None:
            try:
                proc.wait(timeout=4)
            except sp.TimeoutExpired:
                sp.run(adb + ["shell", "am", "force-stop", "com.snakeusbip.server"])
                proc.terminate()


if __name__ == "__main__":
    run(sys.argv[1])
