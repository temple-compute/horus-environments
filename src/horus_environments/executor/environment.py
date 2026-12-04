"""
Python environment executors for Horus tasks.
"""

import asyncio
import hashlib
import json
import posixpath
import re
import shlex
from contextlib import aclosing
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, ClassVar

from horus_builtin.runtime.command import CommandRuntime
from horus_builtin.runtime.python_string import PythonCodeStringRuntime
from horus_builtin.runtime.substitution import is_template, substitute
from horus_runtime.core.executor.base import BaseExecutor, RuntimeFilterType
from horus_runtime.core.task.exceptions import (
    CommandFailedError,
    TaskExecutionError,
)
from horus_runtime.logging import horus_logger
from horus_runtime.settings import runtime_settings
from pydantic import Field, PrivateAttr

from horus_environments.i18n import tr as _

if TYPE_CHECKING:
    from horus_runtime.core.task.base import BaseTask

# Printed right before the task's own command, so a non-zero exit without it
# is a setup failure, not the command's exit code. The leading newline keeps
# it on its own line when setup leaves a partial line on stdout.
_READY_MARKER = "__horus_environment_ready__"
_READY = f"printf '\\n%s\\n' {_READY_MARKER}"

_DEFAULT_ENVIRONMENT_DIR = ".horus_python_environment"
# Reports the env root, flock and the installer variables on the target.
# Sentinels keep shell rc noise out of the parsed values.
_ROOT_SENTINEL = "__horus_env_root__"
_LOCK_SENTINEL = "__horus_env_lock__"
_VAR_SENTINEL = "__horus_env_var__"
_ENV_PROBE = (
    f"printf '{_ROOT_SENTINEL}%s\\n' \"${{HORUS_ENV_ROOT-}}\";"
    f" if command -v flock >/dev/null 2>&1; then echo {_LOCK_SENTINEL}; fi;"
    " env | awk '/^(PIP_|UV_|CONDA|MAMBA)/"
    f' {{ print "{_VAR_SENTINEL}" $0 }}\''
)
# Written into a shared environment once create and pip both succeed.
_ENV_READY_FILE = ".horus-ready"


def _is_local_requirement(requirement: str) -> bool:
    """Return whether a requirement is a path, URL or pip option."""
    requirement = requirement.strip()
    return requirement.startswith((".", "-", "~")) or any(
        char in requirement for char in "/\\@:"
    )


class PythonEnvironmentExecutor(BaseExecutor):
    """
    Shared implementation for Python environment-backed executors.
    """

    add_to_registry: ClassVar[bool] = False

    runtimes: ClassVar[RuntimeFilterType] = (
        CommandRuntime,
        PythonCodeStringRuntime,
    )

    requirements: list[str] = Field(default_factory=list)
    """
    Python package requirements installed into the environment with pip. Pin
    versions: a shared environment keeps the versions of its first build.
    """

    env: dict[str, str] = Field(default_factory=dict)
    """
    Extra environment variables passed to the target process.
    """

    environment_dir: str = _DEFAULT_ENVIRONMENT_DIR
    """
    Directory where the environment is created. Left at the default (written
    out or not), the environment is shared: it lives under
    ``$HORUS_ENV_ROOT`` on the target (else ``.horus_envs`` in the target
    working directory), in a directory named by a hash of its spec, and every
    task with the same spec reuses it. ``HORUS_ENV_ROOT`` comes from the
    target's environment, not from ``env``. A relative path is resolved
    against the task working directory; an absolute path is used as-is (e.g.
    to point at, and reuse, an environment that already exists on the
    target).
    """

    recreate: bool = False
    """
    Recreate the environment before running the task. With the default
    ``environment_dir`` the env is then built in the task working directory
    instead of the shared one, which is left untouched.
    """

    _shared_prefix: ClassVar[str] = "venv"

    # Task id -> shared environment path, set by _resolve_shared_environment.
    _shared_paths: dict[str, str] = PrivateAttr(default_factory=dict)

    async def _spec(self, task: "BaseTask") -> dict[str, object] | None:
        """
        Return what defines the built environment, hashed into its path, or
        ``None`` when it depends on files the hash cannot see.
        """
        del task
        if any(_is_local_requirement(req) for req in self.requirements):
            return None
        return {
            "kind": self.kind,
            "requirements": self.requirements,
            "env": self.env,
        }

    async def _resolve_shared_environment(self, task: "BaseTask") -> None:
        """Point the default ``environment_dir`` at the shared environment."""
        self._shared_paths.pop(task.id, None)
        # recreate wants a fresh env every run: build it in the task dir so a
        # shared env is never wiped under the tasks running in it.
        if self.environment_dir != _DEFAULT_ENVIRONMENT_DIR or self.recreate:
            return
        spec = await self._spec(task)
        if spec is None:
            return
        probe = await task.target.run_command(_ENV_PROBE, detach=False)
        out = (await probe.communicate())[0].decode(errors="replace")
        lines = [line.strip() for line in out.splitlines()]
        # Without flock, concurrent builds would mix in one dir: stay per task.
        if await probe.wait() != 0 or _LOCK_SENTINEL not in lines:
            return
        root = next(
            (
                line.rpartition(_ROOT_SENTINEL)[2]
                for line in reversed(lines)
                if _ROOT_SENTINEL in line
            ),
            "",
        )
        if not root.startswith("/"):
            root = f"{task.target.resolved_working_directory}/.horus_envs"
        spec["target_env"] = sorted(
            line.removeprefix(_VAR_SENTINEL)
            for line in lines
            if line.startswith(_VAR_SENTINEL)
        )
        encoded = json.dumps(spec, sort_keys=True).encode()
        digest = hashlib.sha256(encoded).hexdigest()[:32]
        self._shared_paths[task.id] = str(
            PurePosixPath(root) / f"{self._shared_prefix}-{digest}"
        )

    def _environment_path(self, task: "BaseTask") -> str:
        """Return the target-side path where the environment lives."""
        shared = self._shared_paths.get(task.id)
        # venvs hardcode this path in bin/activate and script shebangs: a
        # ".." through a task dir would break the env once that dir is gone.
        return posixpath.normpath(
            shared or posixpath.join(task.working_dir, self.environment_dir)
        )

    def _locked_setup_command(self, task: "BaseTask") -> str:
        """
        Return the setup commands run under a lock on the environment.

        Map clones (and any tasks sharing ``environment_dir`` on one target)
        start together. Each checks for the interpreter and, finding none,
        builds the same environment at once: a lost race leaves a broken
        environment, and conda/mamba serialize on their package cache, so
        every clone pays for a full build. Under ``flock`` the first builds
        it and the rest wait, then reuse it. A target without ``flock``
        gets no shared env and runs the per-task setup unlocked.
        """
        env_path = self._environment_path(task)
        setup = " && ".join(self._setup_commands(task))
        parent = shlex.quote(str(PurePosixPath(env_path).parent))
        lock = shlex.quote(f"{env_path}.lock")
        return (
            f"mkdir -p {parent} && "
            f"if command -v flock >/dev/null 2>&1;"
            f" then flock {lock} /bin/sh -c {shlex.quote(setup)};"
            f" else {setup}; fi"
        )

    def _python_bin(self, task: "BaseTask") -> str:
        """Return the target-side Python executable inside the environment."""
        return f"{self._environment_path(task)}/bin/python"

    def _environment_log_name(self) -> str:
        """Return a human-readable backend name for setup logs."""
        return type(self).__name__

    def _log_command(self, message: str) -> str:
        """Return a shell command that emits one setup log line."""
        return f"printf '%s\\n' {shlex.quote(message)}"

    def _create_log_command(self, task: "BaseTask") -> str:
        """Return a shell log command for environment creation."""
        return self._log_command(
            _("Creating %(executor)s at %(path)s")
            % {
                "executor": self._environment_log_name(),
                "path": self._environment_path(task),
            }
        )

    def _reuse_log_command(self, task: "BaseTask") -> str:
        """Return a shell log command for environment reuse."""
        return self._log_command(
            _("Using existing %(executor)s at %(path)s")
            % {
                "executor": self._environment_log_name(),
                "path": self._environment_path(task),
            }
        )

    def _pip_install_command(self, task: "BaseTask") -> str | None:
        """Return the pip install command, or ``None`` with no requirements."""
        if not self.requirements:
            return None
        requirements = " ".join(shlex.quote(req) for req in self.requirements)
        return (
            f"{shlex.quote(self._python_bin(task))}"
            f" -m pip install {requirements}"
        )

    @staticmethod
    def _version_probe_snippet() -> str:
        """Python one-liner that prints the interpreter's ``major.minor``."""
        return (
            "import sys; "
            "print(f'{sys.version_info.major}.{sys.version_info.minor}')"
        )

    def _reuse_or_create_command(
        self, task: "BaseTask", create: str, version: str | None
    ) -> str:
        """
        Return a shell snippet that reuses the env when the interpreter exists
        (and, when ``version`` is given, matches ``major.minor``), otherwise
        wipes and recreates it with ``create``.
        """
        env_path = shlex.quote(self._environment_path(task))
        python_bin = shlex.quote(self._python_bin(task))
        if version is not None:
            probe = shlex.quote(self._version_probe_snippet())
            stale = (
                f"[ ! -x {python_bin} ]"
                f' || [ "$({python_bin} -c {probe} 2>/dev/null)"'
                f" != {shlex.quote(version)} ]"
            )
            return (
                f"if {stale};"
                f" then {self._create_log_command(task)}"
                f" && rm -rf {env_path} && {create};"
                f" else {self._reuse_log_command(task)};"
                f" fi"
            )
        return (
            f"if [ -x {python_bin} ];"
            f" then {self._reuse_log_command(task)};"
            f" else {self._create_log_command(task)} && {create};"
            f" fi"
        )

    def _create_command(self, task: "BaseTask") -> str:
        """Return the shell command that creates the environment."""
        raise NotImplementedError

    def _requested_python_version(self) -> str | None:
        """Return the ``major.minor`` an existing env must match, if any."""
        return None

    def _create_environment_command(self, task: "BaseTask") -> str:
        """
        Return the shell command that ensures the environment exists.
        """
        return self._reuse_or_create_command(
            task, self._create_command(task), self._requested_python_version()
        )

    def _run_command(self, task: "BaseTask", prepared_command: str) -> str:
        """Return a command runtime invocation inside the environment."""
        activate = shlex.quote(f"{self._environment_path(task)}/bin/activate")
        return f". {activate} && /bin/sh -c {shlex.quote(prepared_command)}"

    def _run_python_script_command(
        self, task: "BaseTask", script_path: str
    ) -> str:
        """Return a Python runtime invocation inside the environment."""
        python_bin = shlex.quote(self._python_bin(task))
        return f"{_READY} && {python_bin} {shlex.quote(script_path)}"

    def _setup_commands(self, task: "BaseTask") -> list[str]:
        """Return all shell commands required before the runtime executes."""
        env_path = shlex.quote(self._environment_path(task))
        install = self._install_commands(task)
        if task.id not in self._shared_paths:
            commands: list[str] = []
            if self.recreate:
                commands.append(
                    self._log_command(
                        _("Recreating Python environment at %(path)s")
                        % {"path": self._environment_path(task)}
                    )
                )
                commands.append(f"rm -rf {env_path}")
            return [
                *commands,
                self._create_environment_command(task),
                *install,
            ]
        # The spec is in the path, so a ready shared env is used as is. One
        # without the marker is a killed or failed build, and one without its
        # interpreter lost its base Python: both are rebuilt. A ready env is
        # read-only so a task command cannot change it for the others. Another
        # uid of the group cannot delete it then, but can rename it in the
        # group-writable env root: move it aside, drop what can be dropped.
        # Installers copy instead of hard-linking from their package cache:
        # chmod would change the cached files, and another uid can neither
        # link nor chmod them.
        ready = shlex.quote(
            f"{self._environment_path(task)}/{_ENV_READY_FILE}"
        )
        python_bin = shlex.quote(self._python_bin(task))
        stale = f"{env_path}.stale."
        build = " && ".join(
            [
                self._create_log_command(task),
                f"if [ -e {env_path} ] || [ -L {env_path} ];"
                f" then mv {env_path} {stale}$$; fi",
                f"{{ chmod -R u+w {stale}* 2>/dev/null;"
                f" rm -rf {stale}* 2>/dev/null; :; }}",
                "export CONDA_ALWAYS_COPY=true MAMBA_ALWAYS_COPY=true"
                " UV_LINK_MODE=copy",
                self._create_command(task),
                *install,
                f"touch {ready}",
                f"chmod -R a-w {env_path}",
            ]
        )
        return [
            f"if [ -f {ready} ] && [ -x {python_bin} ];"
            f" then {self._reuse_log_command(task)};"
            f" else {build}; fi"
        ]

    def _install_commands(self, task: "BaseTask") -> list[str]:
        """Return the pip install log and command, if any requirements."""
        install = self._pip_install_command(task)
        if install is None:
            return []
        return [
            self._log_command(
                _("Installing %(count)d Python requirement(s) into %(path)s")
                % {
                    "count": len(self.requirements),
                    "path": self._environment_path(task),
                }
            ),
            install,
        ]

    async def _runtime_command(self, task: "BaseTask") -> str:
        """Prepare the task runtime and return its environment command."""
        if isinstance(task.runtime, CommandRuntime):
            command = await task.runtime.setup_runtime(task)
            return self._run_command(task, f"{_READY} && {command}")

        if isinstance(task.runtime, PythonCodeStringRuntime):
            code = await task.runtime.setup_runtime(task)
            script_path = f"{task.working_dir}/.horus_python_runtime.py"
            await task.target.put_file(code.encode(), script_path)
            return self._run_python_script_command(task, script_path)

        raise TaskExecutionError(
            _("Unsupported runtime %(runtime)s for %(executor)s")
            % {
                "runtime": type(task.runtime).__name__,
                "executor": type(self).__name__,
            }
        )

    async def _stage_environment(self, task: "BaseTask") -> None:
        """
        Upload any executor-side files the setup commands depend on.

        No-op by default. Overridden by backends (e.g. Conda) that build the
        environment from a file which must be shipped to the target first.
        """

    async def _execute(self, task: "BaseTask") -> None:
        """
        Provision the selected Python environment and execute the runtime.
        """
        await task.target.mkdir(task.working_dir)
        await self._stage_environment(task)
        await self._resolve_shared_environment(task)
        run_command = await self._runtime_command(task)
        full_command = f"{self._locked_setup_command(task)} && {run_command}"

        horus_logger.log.debug(
            _("Executing task %(task_id)s in %(executor)s: %(command)s")
            % {
                "task_id": task.id,
                "executor": type(self).__name__,
                "command": full_command,
            }
        )

        env = {
            **self.env,
            runtime_settings.SIDE_ARTIFACTS_DIR_ENV: str(
                task.side_artifacts_dir
            ),
        }
        proc = await task.target.run_command(
            full_command,
            cwd=task.working_dir,
            env=env,
        )

        ready = False
        try:
            async with aclosing(proc.stream()) as stream:
                async for stream_name, line in stream:
                    if stream_name == "stdout" and not ready:
                        ready = line.rstrip() == _READY_MARKER.encode()
                        # Also drops the blank line the marker's newline adds.
                        if ready or not line.strip():
                            continue
                    if stream_name == "stdout":
                        horus_logger.log.info(line.decode("utf-8").rstrip())
                    elif stream_name == "stderr":
                        horus_logger.log.warning(line.decode("utf-8").rstrip())
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise

        # Draining the stream hits EOF but doesn't reap the process; wait() is
        # what yields a reliable returncode (matches ShellExecutor).
        returncode = await proc.wait()
        if returncode != 0 and not ready:
            raise TaskExecutionError(
                _("Python environment setup failed with return code %(code)s")
                % {"code": returncode}
            )
        if returncode != 0:
            raise CommandFailedError(
                _(
                    "Python environment command exited with return code "
                    "%(code)s"
                )
                % {"code": returncode},
                returncode,
            )


class CondaPythonEnvironmentExecutor(PythonEnvironmentExecutor):
    """
    Execute tasks in a Conda environment on the task target.
    """

    add_to_registry: ClassVar[bool] = True

    kind: str = "conda_python_environment"
    kind_name: ClassVar[str] = "Conda Python Environment"
    kind_description: ClassVar[str] = _(
        "Executes command and Python runtimes inside a Conda environment."
    )

    conda: str = "conda"
    """Conda executable available on the target."""

    python_version: str | None = None
    """Optional Python version passed to ``conda create``."""

    channels: list[str] = Field(default_factory=list)
    """Conda channels, passed as ``-c`` flags in the given order."""

    conda_requirements: list[str] = Field(default_factory=list)
    """
    Packages installed from conda channels (as opposed to the pip-installed
    ``requirements``). They are baked into the ``conda create`` line, so they
    are resolved once when the environment is provisioned. With the default
    ``environment_dir`` a change builds a new shared environment; with an
    explicit one, use ``recreate: true`` to force a rebuild.
    """

    environment_file: str | None = None
    """
    Path to a conda ``environment.yaml``. When set, the env is created from it
    with ``conda env create -f`` on the target, so the same config works on
    local and remote targets. ``channels`` / ``conda_requirements`` /
    ``python_version`` are ignored — the file is authoritative. Pip
    ``requirements`` are still installed afterwards.

    A relative path is resolved against the workflow's directory (see
    :meth:`anchor_local_paths`) and uploaded from the machine running Horus.

    Alternatively ``${artifact_id}`` names an input artifact of the task. The
    file is then whatever the transfer layer already placed on the target, so
    the machine running Horus never needs a copy — this is how an imported
    workflow provisions its environment.
    """

    _shared_prefix: ClassVar[str] = "conda"

    async def _spec(self, task: "BaseTask") -> dict[str, object] | None:
        """Add the conda flavour, packages and env file content."""
        base = await super()._spec(task)
        if base is None:
            return None
        spec = {
            **base,
            "conda": self.conda,
            "python_version": self.python_version,
            "channels": self.channels,
            "conda_requirements": self.conda_requirements,
        }
        if self.environment_file is not None:
            content = (
                await task.target.get_file(self._remote_environment_file(task))
                if is_template(self.environment_file)
                else Path(self.environment_file).read_bytes()
            )
            # A list item that is a path or pip option refers to other files.
            if re.search(rb"(?m)^\s*-\s+[-./~]|file:", content):
                return None
            spec["environment_file"] = hashlib.sha256(content).hexdigest()
        return spec

    def anchor_local_paths(self, base: Path) -> None:
        """Resolve a relative ``environment_file`` against the workflow dir."""
        if self.environment_file is None or is_template(self.environment_file):
            return
        source = Path(self.environment_file)
        if not source.is_absolute():
            self.environment_file = str((base / source).resolve())

    def _environment_log_name(self) -> str:
        """Return a human-readable backend name for setup logs."""
        return "Conda Python environment"

    def _channel_args(self) -> str:
        """Return the ``-c <channel>`` flags for the configured channels."""
        return " ".join(f"-c {shlex.quote(c)}" for c in self.channels)

    def _remote_environment_file(self, task: "BaseTask") -> str:
        """Return the target-side path where ``environment_file`` is staged."""
        if self.environment_file is not None and is_template(
            self.environment_file
        ):
            # Names an input artifact, already materialised on the target.
            resolved = substitute(self.environment_file, task)
            if is_template(resolved):
                # ``substitute`` leaves unknown placeholders verbatim, which
                # would reach conda as a literal '${id}' filename.
                raise TaskExecutionError(
                    _(
                        "Conda environment_file has unresolved placeholder(s) "
                        "in %(unresolved)s for task %(task_id)s: the artifact "
                        "id must be declared in that task's inputs."
                    )
                    % {"unresolved": resolved, "task_id": task.id}
                )
            return resolved
        return f"{task.working_dir}/.horus_conda_environment.yaml"

    async def _stage_environment(self, task: "BaseTask") -> None:
        """Upload ``environment_file`` to the target before provisioning."""
        if self.environment_file is None or is_template(self.environment_file):
            # Nothing to upload: either unset, or supplied as an artifact that
            # the transfer layer has already put on the target.
            return
        source = Path(self.environment_file)
        try:
            await task.target.put_file(
                source, self._remote_environment_file(task)
            )
        except FileNotFoundError as exc:
            raise TaskExecutionError(
                _("Conda environment_file not found: %(path)s")
                % {"path": self.environment_file}
            ) from exc

    def _create_command(self, task: "BaseTask") -> str:
        """Return the Conda environment creation command."""
        env_path = shlex.quote(self._environment_path(task))
        conda = shlex.quote(self.conda)

        if self.environment_file is not None:
            return (
                f"{conda} env create"
                f" -f {shlex.quote(self._remote_environment_file(task))}"
                f" -p {env_path}"
                " -y"  # Auto-confirm the creation of the environment
            )

        parts = [f"{conda} create -y"]
        channels = self._channel_args()
        if channels:
            parts.append(channels)
        parts.append(f"-p {env_path}")
        parts.append(
            f"python={shlex.quote(self.python_version)}"
            if self.python_version
            else "python"
        )
        parts.append("pip")
        parts.extend(shlex.quote(req) for req in self.conda_requirements)
        return " ".join(parts)

    def _requested_python_version(self) -> str | None:
        """Return the requested ``major.minor`` version, if one was given."""
        # The file owns the interpreter; reuse on existence (no version probe).
        if self.environment_file is not None or self.python_version is None:
            return None
        match = re.search(
            r"(?<!\d)(\d+\.\d+)(?:\.\d+)?(?!\d)", self.python_version
        )
        return match.group(1) if match else None

    def _pip_install_command(self, task: "BaseTask") -> str | None:
        """Install requirements through ``conda run``."""
        if not self.requirements:
            return None
        conda = shlex.quote(self.conda)
        env_path = shlex.quote(self._environment_path(task))
        requirements = " ".join(shlex.quote(req) for req in self.requirements)
        return (
            f"{conda} run -p {env_path} python -m pip install {requirements}"
        )

    def _run_flags(self) -> str:
        """Return extra flags for ``<conda> run``.

        ``conda run`` buffers stdout/stderr and only flushes at the end, which
        would hide Horus's live logs, so we pass ``--no-capture-output``. The
        drop-in replacements ``mamba``/``micromamba`` exec the command directly
        (already unbuffered) and *reject* that flag, so it is only emitted for
        real ``conda``.
        """
        executable = self.conda.rsplit("/", 1)[-1]
        return "" if "mamba" in executable else "--no-capture-output "

    def _in_environment(self, task: "BaseTask", command: str) -> str:
        """Run a shell-quoted ``command`` inside the Conda environment.

        Concurrent ``micromamba run`` calls on one host share a lock on
        ``~/.cache/mamba/proc`` and some of them fail, which drops map items.
        Without ``etc/conda/activate.d`` hooks, activation only puts the env
        on ``PATH`` and sets ``CONDA_PREFIX``, so the command runs directly.
        An env with variables (``conda-meta/state``) still activates.
        """
        env_dir = self._environment_path(task)
        env_path = shlex.quote(env_dir)
        hooks = shlex.quote(f"{env_dir}/etc/conda/activate.d")
        state = shlex.quote(f"{env_dir}/conda-meta/state")
        bin_dir = shlex.quote(f"{env_dir}/bin")
        conda = shlex.quote(self.conda)
        # shortcut: envs with hooks or variables still go through <conda> run
        # and keep its proc-lock race; upgrade if such envs hit it
        return (
            f'if [ -n "$(ls -A {hooks} 2>/dev/null)" ] || [ -s {state} ];'
            f" then {conda} run {self._run_flags()}-p {env_path} {command};"
            f' else PATH={bin_dir}:"$PATH" CONDA_PREFIX={env_path} {command};'
            " fi"
        )

    def _run_command(self, task: "BaseTask", prepared_command: str) -> str:
        """Run a shell command inside the Conda environment."""
        return self._in_environment(
            task, f"/bin/sh -c {shlex.quote(prepared_command)}"
        )

    def _run_python_script_command(
        self, task: "BaseTask", script_path: str
    ) -> str:
        """Run a Python script with the Conda environment's interpreter."""
        run = f"{_READY} && exec python {shlex.quote(script_path)}"
        return self._in_environment(task, f"/bin/sh -c {shlex.quote(run)}")


class UvPythonEnvironmentExecutor(PythonEnvironmentExecutor):
    """
    Execute tasks in a uv-managed virtual environment on the task target.
    """

    add_to_registry: ClassVar[bool] = True

    kind: str = "uv_python_environment"
    kind_name: ClassVar[str] = "uv Python Environment"
    kind_description: ClassVar[str] = _(
        "Executes command and Python runtimes inside a uv virtual environment."
    )

    uv: str = "uv"
    """uv executable available on the target."""

    python: str | None = None
    """Optional interpreter or Python version passed to ``uv venv``."""

    def _environment_log_name(self) -> str:
        """Return a human-readable backend name for setup logs."""
        return "uv Python environment"

    async def _spec(self, task: "BaseTask") -> dict[str, object] | None:
        """Add the uv executable and requested interpreter."""
        base = await super()._spec(task)
        if base is None:
            return None
        return {**base, "uv": self.uv, "python": self.python}

    def _config_flag(self, task: "BaseTask") -> str:
        """Keep uv config files in the task dir out of a shared build."""
        return " --no-config" if task.id in self._shared_paths else ""

    def _requested_python_version(self) -> str | None:
        """
        Return the requested major.minor version when it can be inferred.
        """
        if self.python is None:
            return None
        match = re.search(r"(?<!\d)(\d+\.\d+)(?:\.\d+)?(?!\d)", self.python)
        return match.group(1) if match else None

    def _create_command(self, task: "BaseTask") -> str:
        """Return the uv venv creation command."""
        env_path = shlex.quote(self._environment_path(task))
        uv = shlex.quote(self.uv)
        python = f" --python {shlex.quote(self.python)}" if self.python else ""
        return f"{uv} venv{self._config_flag(task)}{python} {env_path}"

    def _pip_install_command(self, task: "BaseTask") -> str | None:
        """Install requirements through uv pip."""
        if not self.requirements:
            return None
        uv = shlex.quote(self.uv)
        requirements = " ".join(shlex.quote(req) for req in self.requirements)
        return (
            f"{uv} pip install{self._config_flag(task)}"
            f" --python {shlex.quote(self._python_bin(task))} {requirements}"
        )


class VirtualenvPythonEnvironmentExecutor(PythonEnvironmentExecutor):
    """
    Execute tasks in a standard-library venv on the task target.
    """

    add_to_registry: ClassVar[bool] = True

    kind: str = "virtualenv_python_environment"
    kind_name: ClassVar[str] = "Virtualenv Python Environment"
    kind_description: ClassVar[str] = _(
        "Executes command and Python runtimes inside a Python virtualenv."
    )

    python: str = "python"
    """Python interpreter used to create the virtual environment."""

    def _environment_log_name(self) -> str:
        """Return a human-readable backend name for setup logs."""
        return "virtualenv Python environment"

    async def _spec(self, task: "BaseTask") -> dict[str, object] | None:
        """Add the interpreter that creates the venv."""
        base = await super()._spec(task)
        if base is None:
            return None
        return {**base, "python": self.python}

    def _create_command(self, task: "BaseTask") -> str:
        """Return the stdlib venv creation command."""
        env_path = shlex.quote(self._environment_path(task))
        return f"{shlex.quote(self.python)} -m venv {env_path}"
