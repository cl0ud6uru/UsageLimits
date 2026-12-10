"""Optional user-level Unix socket helper for two Codex app-server reads."""

import argparse
import contextlib
import json
import os
from pathlib import Path
import select
import signal
import socket
import stat
import subprocess
import time

from .codex import COMMANDS, MAX_BYTES, ReadFailure, parse_message, project_read, read_socket, time_left, unavailable


METHODS = {"allowance": "account/rateLimits/read", "activity": "account/usage/read",
           "banked_resets": "account/rateLimits/read"}
READ_SECONDS = 6.0


def _messages(pipe, deadline):
    pending = bytearray()
    total = 0
    while total <= MAX_BYTES:
        wait = time_left(deadline)
        end = pending.find(b"\n")
        if end >= 0:
            line = bytes(pending[:end])
            del pending[:end + 1]
            yield parse_message(line)
            continue
        if not select.select([pipe], [], [], wait)[0]:
            raise TimeoutError
        chunk = os.read(pipe.fileno(), min(16384, MAX_BYTES + 1 - total))
        if not chunk:
            raise ReadFailure("provider_unavailable")
        pending.extend(chunk)
        total += len(chunk)
    raise ReadFailure("invalid_response")


def _result(messages, expected_id):
    for message in messages:
        if "method" in message:
            if "id" in message:
                # A read-only host cannot fulfill server-initiated requests.
                raise ReadFailure("interaction_required")
            continue
        if type(message.get("id")) is not int or message["id"] != expected_id:
            raise ReadFailure("invalid_response")
        if "error" in message:
            error = message["error"]
            if isinstance(error, dict) and error.get("code") == -32601:
                raise ReadFailure("unsupported_method")
            raise ReadFailure("provider_error")
        if not isinstance(message.get("result"), dict):
            raise ReadFailure("invalid_response")
        return message["result"]
    raise ReadFailure("provider_unavailable")


def _send(pipe, message):
    pipe.write(json.dumps(message, separators=(",", ":")).encode("ascii") + b"\n")
    pipe.flush()


def _stop_group(child):
    try:
        with contextlib.suppress(BrokenPipeError):
            child.stdin.close()
        # Keep the leader unreaped until the entire group has been signalled,
        # so the PID cannot be recycled during cleanup. EOF allows an orderly
        # exit. Descendants may outlive a normally exiting group leader.
        if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                if os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
                    break
                time.sleep(0.01)
        else:
            time.sleep(0.5)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def query_codex(executable, operation, working_dir):
    if operation not in METHODS:
        return unavailable("invalid_request")
    if not Path(executable).is_absolute():
        return unavailable("provider_unavailable")
    try:
        # The native CLI manages its own login. Pass environment needed to find
        # its installation and normal home, without forwarding token variables.
        env = {
            key: os.environ[key]
            for key in ("HOME", "CODEX_HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "XDG_CONFIG_HOME",
                        "XDG_DATA_HOME", "XDG_RUNTIME_DIR")
            if key in os.environ
        }
        deadline = time.monotonic() + READ_SECONDS
        with subprocess.Popen(
            [executable, "app-server", "--listen", "stdio://"],
            cwd=working_dir,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as child:
            try:
                messages = _messages(child.stdout, deadline)
                _send(child.stdin, {
                    "id": 0, "method": "initialize", "params": {
                        "clientInfo": {"name": "usage_limits", "version": "1.0"},
                    },
                })
                _result(messages, 0)
                _send(child.stdin, {"method": "initialized", "params": {}})
                _send(child.stdin, {"id": 1, "method": METHODS[operation]})
                return project_read(operation, _result(messages, 1))
            finally:
                _stop_group(child)
    except ReadFailure as error:
        return unavailable(error.reason)
    except TimeoutError:
        return unavailable("timeout")
    except OSError:
        return unavailable("provider_unavailable")
    except (ValueError, RecursionError):
        return unavailable("invalid_response")


def handle_connection(stream, executable, working_dir):
    try:
        command = read_socket(stream, max(map(len, COMMANDS.values())), time.monotonic() + 1)
    except (ReadFailure, TimeoutError):
        command = None
    operation = next((name for name, wire in COMMANDS.items() if wire == command), None)
    answer = unavailable("invalid_request") if operation is None else query_codex(executable, operation, working_dir)
    data = json.dumps(answer, separators=(",", ":"), allow_nan=False).encode("ascii")
    if len(data) > MAX_BYTES:
        data = b'{"status":"unavailable","reason":"invalid_response"}'
    stream.settimeout(1)
    stream.sendall(data)


def serve(path, executable):
    if not path.is_absolute() or not Path(executable).is_absolute():
        raise ValueError("absolute paths required")
    directory = path.parent.stat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077:
        raise ValueError("socket directory must be private and owned by the helper user")

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        # bind fails on an existing path. The private parent protects the
        # socket during setup and prevents other users from replacing it.
        listener.bind(str(path))
        bound = path.lstat()
        try:
            path.chmod(0o600)
            listener.listen(4)
            while True:
                stream, _ = listener.accept()
                with stream, contextlib.suppress(OSError):
                    handle_connection(stream, executable, path.parent)
        finally:
            with contextlib.suppress(FileNotFoundError):
                if os.path.samestat(path.lstat(), bound):
                    path.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--codex", required=True, help="absolute path to the native Codex executable")
    args = parser.parse_args()

    def terminate(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, terminate)
    try:
        serve(args.socket, args.codex)
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError):
        parser.exit(2, "Cannot start helper. Check executable and private socket paths and permissions.\n")


if __name__ == "__main__":
    main()
