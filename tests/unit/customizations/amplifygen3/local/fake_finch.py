# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""A stand-in for ``subprocess.run`` that keeps a stack's networks, containers and
host-port reservations the way Finch does, as measured on Finch 1.19.0
(nerdctl 2.3.5, Linux):

- each host port a container publishes is reserved (a ``sleep`` process holds
  it, beside CNI rules) from the start until the container's task is deleted by
  ``stop`` or ``rm``; a container that exited on its own still reserves them;
- ``network rm`` succeeds while a stopped container still references the network;
- ``stop`` or ``rm`` of a container with a task whose network is gone fails in the
  poststop hook; ``rm -f`` still exits 0, the container stays and its ports stay
  reserved for good (``leaked``). The network re-created before that lets the
  hook run;
- a ``run`` refused at start leaves a container with no task, whose
  ``{{.State.Status}}`` is "";
- ``linger`` seconds: how long a released port still looks held from the host,
  as Finch's VM forwards it on macOS (0 on Linux);
- ``stop_keeps_forward``: as measured on macOS (Finch 1.19.0, Lima 2.1.2), the VM
  keeps forwarding a stopped container's host ports (over 60 s) until the
  container is removed, which frees them at once;
- ``logs`` prints a container's ``output``, stopped or not.
- ``port`` prints the host port a container publishes a container port on, and
  ``image inspect`` finds every image present.
- ``max_networks``: how many networks the address pools hold; a ``network create``
  past it fails as Docker's does when its default pools are used up.

Commands go to argv[0] ``docker`` (the tests' runtime); the wording is Finch's.
"""

import subprocess

NO_NETWORK = 'level=fatal msg="no such network: \\"{network}\\""'


class FakeFinch:
    def __init__(self, linger=0.0, stop_keeps_forward=False):
        self.linger = linger
        self.stop_keeps_forward = stop_keeps_forward
        self.now = 0.0
        self.networks = set()
        self.volumes = set()
        # name -> {"network", "ports", "task", "state", "forwarded", "output"}
        self.containers = {}
        # Ports reserved for good for a container that is gone.
        self.leaked = set()
        # Port -> when it stops looking held from the host.
        self._lingering = {}
        # stderr for the next `run` to fail with at start, leaving a task-less container.
        self.fail_next_start = None
        # Containers `rm` cannot remove, whatever the network.
        self.stuck = set()
        # How many networks the address pools hold (None: no limit).
        self.max_networks = None
        # The error every `logs` fails with, when set.
        self.logs_error = None
        self.calls = []
        self.sleeps = []

    # The clock `run` waits on.
    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def add_container(
        self,
        name,
        network,
        ports=(),
        state="exited",
        task=True,
        output="",
        published=None,
    ):
        """`published`: container port -> host port, as `port` reports them; the
        host ports are reserved whether or not they are in it."""
        self.containers[name] = {
            "network": network,
            "ports": set(ports),
            "task": task,
            "state": state,
            "forwarded": False,
            "output": output,
            "published": dict(published or {}),
        }

    def crash(self, name):
        """The container's process exits; its task, and so its ports, stay."""
        self.containers[name]["state"] = "exited"

    def reserved(self, port):
        """Whether `port` is reserved, or still looks so from the host."""
        if port in self.leaked or self._lingering.get(port, -1) > self.now:
            return True
        return any(
            port in c["ports"] and (c["task"] or c["forwarded"])
            for c in self.containers.values()
        )

    def port_free(self, port):
        return not self.reserved(port)

    def _delete_task(self, name):
        """The poststop hook: frees the ports, or leaks them when the network is gone.
        Returns the hook's error, or None."""
        c = self.containers[name]
        if not c["task"]:
            return None
        c["task"] = False
        if c["network"] is not None and c["network"] not in self.networks:
            self.leaked |= c["ports"]
            return NO_NETWORK.format(network=c["network"])
        for port in c["ports"]:
            self._lingering[port] = self.now + self.linger
        return None

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        args = list(argv[1:])
        ok = subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        def done(code=0, stdout="", stderr=""):
            return subprocess.CompletedProcess(
                argv, code, stdout=stdout, stderr=stderr
            )

        if args[:2] == ["network", "inspect"]:
            return done(0 if args[2] in self.networks else 1)
        if args[:2] == ["network", "create"]:
            if (
                self.max_networks is not None
                and args[2] not in self.networks
                and len(self.networks) >= self.max_networks
            ):
                return done(
                    1,
                    stderr="Error response from daemon: all predefined address "
                    "pools have been fully subnetted",
                )
            self.networks.add(args[2])
            return ok
        if args[:2] == ["network", "ls"]:
            wanted = args[args.index("--filter") + 1].removeprefix("name=")
            return done(
                stdout="\n".join(n for n in self.networks if wanted in n)
            )
        if args[:2] == ["network", "rm"]:
            self.networks.discard(args[2])
            return ok
        if args[:2] == ["ps", "-a"]:
            wanted = args[args.index("--filter") + 1].removeprefix("name=")
            return done(
                stdout="\n".join(n for n in self.containers if wanted in n)
            )
        if args[:2] == ["ps", "--filter"]:
            wanted = args[2].removeprefix("name=")
            return done(
                stdout="\n".join(
                    n
                    for n, c in self.containers.items()
                    if wanted in n and c["state"] == "running"
                )
            )
        if args[:2] == ["inspect", "-f"]:
            c = self.containers.get(args[3])
            if c is None:
                return done(1, stderr=f"no such container {args[3]}")
            if args[2] == "{{.State.Running}}":
                return done(stdout=str(c["state"] == "running").lower() + "\n")
            return done(stdout=c["state"] + "\n")
        if args[0] == "stop":
            name = args[1]
            if name not in self.containers:
                return done(1, stderr=f"no such container: {name}")
            error = self._delete_task(name)
            if error:
                return done(
                    1,
                    stderr=f"unable to cleanup network for container: {name}: {error}",
                )
            if self.containers[name]["state"] == "running":
                self.containers[name]["state"] = "exited"
            self.containers[name]["forwarded"] = self.stop_keeps_forward
            return ok
        if args[:2] == ["image", "inspect"]:
            return ok
        if args[0] == "port":
            c = self.containers.get(args[1])
            host = (
                c["published"].get(int(args[2].split("/")[0])) if c else None
            )
            if host is None:
                return done(
                    1,
                    stderr=f"no public port {args[2]} published for {args[1]}",
                )
            return done(stdout=f"127.0.0.1:{host}\n")
        if args[0] == "logs":
            return self._logs(args[-1], kwargs.get("stdout"))
        if args[:2] == ["rm", "-f"]:
            name = args[-1]
            if name not in self.containers:
                return done(stderr=f"no such container: {name}")
            error = self._delete_task(name)
            if error or name in self.stuck:
                return done(
                    stderr=f"failed to delete task: error running poststop hook: {error}"
                )
            del self.containers[name]
            return ok
        if args[0] == "run":
            return self._run(args)
        if args[:2] == ["volume", "ls"]:
            wanted = args[args.index("--filter") + 1].removeprefix("name=")
            return done(
                stdout="\n".join(v for v in self.volumes if wanted in v)
            )
        if args[:2] == ["volume", "rm"]:
            self.volumes.discard(args[2])
            return ok
        raise AssertionError(f"unexpected runtime call: {argv}")

    def _logs(self, name, stdout):
        """`logs <name>`; written to `stdout` when it is a file, as `save_stopped_logs`
        passes one."""
        c = self.containers.get(name)
        code, text = 0, c["output"] if c else ""
        if c is None or self.logs_error:
            code, text = 1, self.logs_error or f"no such container: {name}\n"
        if hasattr(stdout, "write"):
            stdout.write(text.encode())
            text = None
        return subprocess.CompletedProcess(
            ["docker", "logs", name], code, stdout=text, stderr=""
        )

    def _run(self, args):
        name = args[args.index("--name") + 1]
        network = (
            args[args.index("--network") + 1] if "--network" in args else None
        )
        # Each `-p 127.0.0.1:<host>:<container>`, as container port -> host port.
        published = {
            int(args[i + 1].split(":")[2]): int(args[i + 1].split(":")[1])
            for i, a in enumerate(args)
            if a == "-p"
        }
        ports = set(published.values())
        if name in self.containers:
            return subprocess.CompletedProcess(
                args, 1, stdout="", stderr=f'name "{name}" is already used'
            )
        for port in sorted(ports):
            if self.reserved(port):
                return subprocess.CompletedProcess(
                    args,
                    1,
                    stdout="",
                    stderr=f"failed to load networking flags: bind for 127.0.0.1:{port} failed: port is already allocated",
                )
        if self.fail_next_start is not None:
            stderr, self.fail_next_start = self.fail_next_start, None
            self.add_container(name, network, ports, state="", task=False)
            return subprocess.CompletedProcess(
                args, 1, stdout="", stderr=stderr
            )
        self.add_container(
            name, network, ports, state="running", published=published
        )
        # A named volume a `-v` mounts is created with the container; a bind mount
        # (a host path) is not one.
        mounts = [
            args[i + 1].split(":")[0]
            for i, a in enumerate(args)
            if a == "-v" and not args[i + 1].startswith("/")
        ]
        self.containers[name]["mounts"] = mounts
        self.volumes.update(mounts)
        return subprocess.CompletedProcess(
            args, 0, stdout="0123abcd\n", stderr=""
        )
