"""The ``lean`` the proof explanation program is given: Lean under the limits of a compile.

The program runs ``lake env <this> ...``. This applies the verifier's rlimits, Landlock and
seccomp through ``lean_child`` and passes on no more output than the caller can safely read.
"""

from __future__ import annotations

import os
import selectors
import shutil
import subprocess
import sys
from pathlib import Path
from typing import BinaryIO, Final

from pals_agent.lean import _limited_command

SCRATCH_VARIABLE: Final = "PALS_PROOF_TRACE_SCRATCH"
LEAN_VARIABLE: Final = "PALS_PROOF_TRACE_LEAN"
TIMEOUT_VARIABLE: Final = "PALS_PROOF_TRACE_TIMEOUT_SECONDS"
STDOUT_LIMIT_BYTES: Final = 8 * 1024 * 1024
STDERR_LIMIT_BYTES: Final = 64 * 1024


def lean_arguments(arguments: list[str], scratch: Path) -> list[str]:
    """Run a script from a copy in the request directory, which the sandbox may read.

    The installed program's own directory stays outside the sandbox.
    """
    if "--run" not in arguments:
        return arguments
    position = arguments.index("--run") + 1
    script = scratch / "Extractor.lean"
    shutil.copyfile(arguments[position], script)
    return ["--threads=1", *arguments[:position], str(script), *arguments[position + 1 :]]


def forward(
    command: list[str],
    stdout: BinaryIO,
    stderr: BinaryIO,
    *,
    stdout_limit: int = STDOUT_LIMIT_BYTES,
    stderr_limit: int = STDERR_LIMIT_BYTES,
) -> int:
    """Run ``command``; kill it past ``stdout_limit`` and drop error output past its own."""
    with subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        assert process.stdout is not None and process.stderr is not None
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, (stdout, stdout_limit))
            selector.register(process.stderr, selectors.EVENT_READ, (stderr, stderr_limit))
            used = {stdout: 0, stderr: 0}
            while selector.get_map():
                for key, _ in selector.select():
                    target, limit = key.data
                    chunk = os.read(key.fd, 65_536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    kept = chunk[: max(0, limit - used[target])]
                    used[target] += len(kept)
                    target.write(kept)
                    if target is stdout and len(kept) < len(chunk):
                        process.kill()
                        return 1
        returncode = process.wait()
    stdout.flush()
    stderr.flush()
    return returncode if returncode >= 0 else 128 - returncode


def main() -> None:
    scratch = Path(os.environ[SCRATCH_VARIABLE])
    command = _limited_command(
        [os.environ[LEAN_VARIABLE], *lean_arguments(sys.argv[1:], scratch)],
        timeout_seconds=float(os.environ[TIMEOUT_VARIABLE]),
        scratch_dir=scratch,
    )
    raise SystemExit(forward(command, sys.stdout.buffer, sys.stderr.buffer))


if __name__ == "__main__":
    main()
