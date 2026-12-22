"""A tiny SSH server that answers like a Cisco IOS switch, using the test fixtures.

Used to check the real Nornir + Netmiko path locally:  python development/fake_ios_ssh.py 2222
Set FAKE_SLOW_COMMAND="show mac address-table" (and FAKE_SLOW_SECONDS, default 30) to make one command answer late,
to try what a read timeout does.
"""

import os
import socket
import time
import sys
import threading
from pathlib import Path

import paramiko

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nautobot_network_state.tests.fixtures import COMMAND_FILES, fixture  # noqa: E402

HOST_KEY = paramiko.RSAKey.generate(2048)
PROMPT = b"access-sw-01#"
EXTRA = {"terminal length 0": "", "terminal width 511": "", "": ""}


class Server(paramiko.ServerInterface):
    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_shell_request(self, channel):
        return True

    def check_channel_pty_request(self, *args):
        return True


def handle(client):
    transport = paramiko.Transport(client)
    transport.add_server_key(HOST_KEY)
    transport.start_server(server=Server())
    chan = transport.accept(20)
    if chan is None:
        return
    chan.send(b"\r\n" + PROMPT)
    buf = b""
    while True:
        data = chan.recv(1024)
        if not data:
            break
        buf += data
        while b"\n" in buf or b"\r" in buf:
            for sep in (b"\r\n", b"\n", b"\r"):
                if sep in buf:
                    line, buf = buf.split(sep, 1)
                    break
            command = line.decode().strip()
            if command in ("exit", "logout"):
                chan.close()
                return
            if command in COMMAND_FILES:
                output = fixture(COMMAND_FILES[command])
            elif command in EXTRA:
                output = EXTRA[command]
            else:
                output = "                   ^\n% Invalid input detected at '^' marker.\n"
            if command == os.environ.get("FAKE_SLOW_COMMAND"):
                time.sleep(float(os.environ.get("FAKE_SLOW_SECONDS", "30")))
            reply = command + "\n" + output
            chan.send(reply.replace("\n", "\r\n").encode() + b"\r\n" + PROMPT)


def main(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", port))
    sock.listen(50)
    while True:
        client, _ = sock.accept()
        threading.Thread(target=handle, args=(client,), daemon=True).start()


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 2222)
