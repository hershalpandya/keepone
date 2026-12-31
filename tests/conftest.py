import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import IO, Any

import pytest

from keepone.catalog import Catalog

_FAKE_RCLONE_ENV_VARS = (
    "FAKE_RCLONE_CORRUPT",
    "FAKE_RCLONE_FAIL_AFTER",
    "FAKE_RCLONE_FREE",
    "FAKE_RCLONE_MKDIR_FAIL",
    "FAKE_RCLONE_RMDIR_FAIL",
    "FAKE_RCLONE_MISSING_FILE_RC",
    "FAKE_RCLONE_GDOCS",
    "FAKE_RCLONE_OMIT_EMPTY_HASHES",
    "FAKE_RCLONE_DUPLICATES",
    "FAKE_RCLONE_TIME_TRUNC",
    "FAKE_RCLONE_CHECK_ERROR",
    "FAKE_RCLONE_CAT_FAIL",
    "FAKE_RCLONE_CAT_SHORT",
    "FAKE_RCLONE_SERVED_LOG",
)


def _load_fake_rclone() -> Any:
    path = Path(__file__).with_name("fake_rclone.py")
    spec = importlib.util.spec_from_file_location("keepone_tests_fake_rclone", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_FAKE_RCLONE = _load_fake_rclone()


def _is_fake_rclone_call(args: object, shell: bool) -> bool:
    if shell or isinstance(args, (str, bytes)):
        return False
    return isinstance(args, Sequence) and len(args) >= 1 and args[0] == "rclone"


def _decode_stream(
    data: bytes,
    *,
    text_mode: bool,
    encoding: str | None,
    errors: str | None,
) -> str | bytes:
    if not text_mode:
        return data
    return data.decode(encoding or "utf-8", errors=errors or "replace")


class _ByteSink(io.RawIOBase):
    """Write bytes into a caller-owned binary or text file-like object without closing it."""

    def __init__(self, target: Any) -> None:
        self._target = target
        self._is_text = isinstance(target, io.TextIOBase) or (
            getattr(target, "encoding", None) is not None
        )

    def writable(self) -> bool:
        return True

    def write(self, b: Any) -> int:
        data = bytes(b)
        if self._is_text:
            self._target.write(data.decode("utf-8", errors="replace"))
        else:
            self._target.write(data)
        return len(data)

    def flush(self) -> None:
        if hasattr(self._target, "flush"):
            self._target.flush()


def _resolve_sink(
    spec: Any,
    *,
    stdout_sink: IO[bytes] | None = None,
) -> tuple[IO[bytes], io.BytesIO | None, bool]:
    """Return (sink, capture_buffer_or_none, forward_to_sys_stream)."""
    if spec is subprocess.PIPE:
        buf = io.BytesIO()
        return buf, buf, False
    if spec is subprocess.DEVNULL:
        return io.BytesIO(), None, False
    if spec is subprocess.STDOUT and stdout_sink is not None:
        return stdout_sink, None, False
    if spec is None:
        return io.BytesIO(), None, True
    return _ByteSink(spec), None, False  # type: ignore[return-value]


def _invoke_fake_rclone(
    argv: list[str],
    *,
    env: Mapping[str, str] | None,
    stdin_bytes: bytes | None,
    stdout_sink: IO[bytes],
    stderr_sink: IO[bytes],
) -> int:
    saved_argv = sys.argv
    saved_env = dict(os.environ) if env is not None else None
    active_env = os.environ if env is None else env
    try:
        sys.argv = ["rclone", *argv]
        try:
            return int(
                _FAKE_RCLONE.run_main(
                    argv,
                    env=active_env,
                    stdin=io.BytesIO(stdin_bytes) if stdin_bytes is not None else None,
                    stdout=stdout_sink,
                    stderr=stderr_sink,
                )
            )
        except SystemExit as exc:
            if exc.code is None:
                return 0
            if isinstance(exc.code, int):
                return exc.code
            return 1
    finally:
        sys.argv = saved_argv
        if saved_env is not None and dict(os.environ) != saved_env:
            os.environ.clear()
            os.environ.update(saved_env)


def _forward_unowned(sink: IO[bytes], target: Any) -> None:
    if isinstance(sink, io.BytesIO):
        data = sink.getvalue()
        if data and target is not None and not getattr(target, "closed", False):
            target.write(data.decode("utf-8", errors="replace"))


class _FakePopen:
    def __init__(
        self,
        args: Sequence[str],
        *,
        stdin: Any = None,
        stdout: Any = None,
        stderr: Any = None,
        env: Mapping[str, str] | None = None,
        text: bool | None = None,
        universal_newlines: bool | None = None,
        encoding: str | None = None,
        errors: str | None = None,
        **kwargs: Any,
    ) -> None:
        if kwargs:
            unsupported = ", ".join(sorted(kwargs))
            raise NotImplementedError(
                f"in-process fake_rclone Popen does not support kwargs: {unsupported}"
            )
        self.args = args
        self.pid = os.getpid()
        text_mode = bool(text or universal_newlines or encoding is not None or errors is not None)
        out_sink, out_buf, fwd_out = _resolve_sink(stdout)
        err_sink, err_buf, fwd_err = _resolve_sink(stderr, stdout_sink=out_sink)

        rc = _invoke_fake_rclone(
            [str(a) for a in args[1:]],
            env=env,
            stdin_bytes=None,
            stdout_sink=out_sink,
            stderr_sink=err_sink,
        )
        if fwd_out:
            _forward_unowned(out_sink, sys.stdout)
        if fwd_err:
            _forward_unowned(err_sink, sys.stderr)

        self.returncode: int = rc
        self.stdin: Any = (
            (io.StringIO() if text_mode else io.BytesIO()) if stdin is subprocess.PIPE else None
        )
        self.stdout: Any = None
        if out_buf is not None:
            raw_out = out_buf.getvalue()
            self.stdout = (
                io.StringIO(raw_out.decode(encoding or "utf-8", errors=errors or "replace"))
                if text_mode
                else io.BytesIO(raw_out)
            )
        self.stderr: Any = None
        if err_buf is not None:
            raw_err = err_buf.getvalue()
            self.stderr = (
                io.StringIO(raw_err.decode(encoding or "utf-8", errors=errors or "replace"))
                if text_mode
                else io.BytesIO(raw_err)
            )

    def poll(self) -> int:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return self.returncode

    def communicate(self, input: Any = None, timeout: float | None = None) -> tuple[Any, Any]:
        del input, timeout
        out = self.stdout.read() if self.stdout is not None and not self.stdout.closed else None
        err = self.stderr.read() if self.stderr is not None and not self.stderr.closed else None
        return out, err

    def terminate(self) -> None:
        return None

    def kill(self) -> None:
        return None

    def __enter__(self) -> "_FakePopen":
        return self

    def __exit__(self, *_exc: object) -> None:
        for stream in (self.stdin, self.stdout, self.stderr):
            if stream is not None and not stream.closed:
                stream.close()


@pytest.fixture
def catalog(tmp_path):
    c = Catalog(tmp_path / "catalog.db")
    yield c
    c.close()


def write(root: Path, rel: str, data: bytes, mtime: float | None = None) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def record_rclone_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Wrap subprocess.run and subprocess.Popen after fake_rclone initializes."""
    calls: list[list[str]] = []
    prev_run = subprocess.run
    prev_popen = subprocess.Popen

    def spy_run(args: Any, *pos: Any, **kw: Any) -> Any:
        if isinstance(args, (list, tuple)) and args and args[0] == "rclone":
            calls.append([str(a) for a in args[1:]])
        return prev_run(args, *pos, **kw)

    def spy_popen(args: Any, *pos: Any, **kw: Any) -> Any:
        if isinstance(args, (list, tuple)) and args and args[0] == "rclone":
            calls.append([str(a) for a in args[1:]])
        return prev_popen(args, *pos, **kw)

    monkeypatch.setattr(subprocess, "run", spy_run)
    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    return calls


class FailingPopen:
    """Minimal Popen double returning a failed rclone invocation."""

    def __init__(
        self,
        args: Any = (),
        *,
        returncode: int = 7,
        stdout: str = "",
        stderr_msg: str = "",
        stderr: Any = None,
        **_kw: Any,
    ) -> None:
        del args
        self.returncode = returncode
        self.stdout = io.StringIO(stdout)
        if stderr is not None and stderr_msg:
            stderr.write(stderr_msg)
            stderr.flush()
        self.stderr = io.StringIO(stderr_msg)

    def poll(self) -> int:
        return self.returncode

    def wait(self) -> int:
        return self.returncode


@pytest.fixture
def fake_exiftool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put tests/fake_exiftool.py first on PATH as ``exiftool``; return the wrapper."""
    for name in ("VERSION", "CRASH", "CRASH_ONCE", "HANG", "GARBAGE", "LOG"):
        monkeypatch.delenv(f"FAKE_EXIFTOOL_{name}", raising=False)
    bin_dir = tmp_path / "fake-exiftool-bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "exiftool"
    script = Path(__file__).with_name("fake_exiftool.py")
    command = shlex.join([sys.executable, "-S", "-E", str(script)])
    wrapper.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return wrapper


@pytest.fixture
def drives(tmp_path):
    """Two fake external drives with overlapping content."""
    ssd, hdd = tmp_path / "SSD", tmp_path / "HDD"
    photo = os.urandom(50_000)
    song = os.urandom(30_000)
    doc = b"tax return 2009\n" * 100
    write(ssd, "Photos/2009/IMG_0001.jpg", photo, 1_250_000_000)
    write(ssd, "Music/song.mp3", song)
    write(ssd, "Docs/taxes.txt", doc)
    write(ssd, "Docs/unique_ssd.txt", b"only on ssd")
    write(hdd, "Backup 2012/Photos/IMG_0001.jpg", photo, 1_400_000_000)  # same bytes, new date
    write(hdd, "Backup 2012/Photos/Copy of IMG_0001.jpg", photo)
    write(hdd, "old/song (1).mp3", song)
    write(hdd, "old/same_size_different.bin", os.urandom(30_000))  # size collision, different bytes
    write(hdd, ".DS_Store", b"junk")
    write(hdd, "._IMG_0001.jpg", b"appledouble")
    write(hdd, "empty1.txt", b"")
    write(hdd, "empty2.txt", b"")
    return {"ssd": ssd, "hdd": hdd, "photo": photo, "song": song, "doc": doc}


def lsjson(entries: list[dict]) -> str:
    """Format like real rclone lsjson: one object per line."""
    return "[\n" + ",\n".join(json.dumps(e) for e in entries) + "\n]\n"


@pytest.fixture
def fake_rclone(tmp_path, monkeypatch):
    """Put a fake `rclone` (tests/fake_rclone.py) first on PATH and dispatch it in-process."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    script = Path(__file__).with_name("fake_rclone.py")
    exe = bindir / "rclone"
    exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" -S -E "{script}" "$@"\n')
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    for var in _FAKE_RCLONE_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    real_run = subprocess.run
    real_popen = subprocess.Popen

    def fake_run(
        args: Any,
        *pos_args: Any,
        stdin: Any = None,
        input: Any = None,
        stdout: Any = None,
        stderr: Any = None,
        capture_output: bool = False,
        shell: bool = False,
        check: bool = False,
        encoding: str | None = None,
        errors: str | None = None,
        text: bool | None = None,
        universal_newlines: bool | None = None,
        env: Mapping[str, str] | None = None,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[Any]:
        if pos_args or not _is_fake_rclone_call(args, bool(shell)):
            return real_run(
                args,
                *pos_args,
                stdin=stdin,
                input=input,
                stdout=stdout,
                stderr=stderr,
                capture_output=capture_output,
                shell=shell,
                check=check,
                encoding=encoding,
                errors=errors,
                text=text,
                universal_newlines=universal_newlines,
                env=env,
                **kwargs,
            )

        if capture_output:
            if stdout is not None or stderr is not None:
                raise ValueError("stdout and stderr arguments may not be used with capture_output.")
            stdout = subprocess.PIPE
            stderr = subprocess.PIPE

        text_mode = bool(text or universal_newlines or encoding is not None or errors is not None)
        stdin_bytes: bytes | None = None
        if input is not None:
            if isinstance(input, str):
                stdin_bytes = input.encode(encoding or "utf-8", errors=errors or "replace")
            else:
                stdin_bytes = bytes(input)

        out_sink, out_buf, fwd_out = _resolve_sink(stdout)
        err_sink, err_buf, fwd_err = _resolve_sink(stderr, stdout_sink=out_sink)

        rc = _invoke_fake_rclone(
            [str(a) for a in args[1:]],
            env=env,
            stdin_bytes=stdin_bytes,
            stdout_sink=out_sink,
            stderr_sink=err_sink,
        )
        if fwd_out:
            _forward_unowned(out_sink, sys.stdout)
        if fwd_err:
            _forward_unowned(err_sink, sys.stderr)

        out_val = (
            _decode_stream(
                out_buf.getvalue(), text_mode=text_mode, encoding=encoding, errors=errors
            )
            if out_buf is not None
            else None
        )
        err_val = (
            _decode_stream(
                err_buf.getvalue(), text_mode=text_mode, encoding=encoding, errors=errors
            )
            if err_buf is not None
            else None
        )
        if check and rc != 0:
            raise subprocess.CalledProcessError(rc, args, output=out_val, stderr=err_val)
        return subprocess.CompletedProcess(args, rc, out_val, err_val)

    def fake_popen(
        args: Any,
        *pos_args: Any,
        shell: bool = False,
        **kwargs: Any,
    ) -> Any:
        if pos_args or not _is_fake_rclone_call(args, bool(shell)):
            return real_popen(args, *pos_args, shell=shell, **kwargs)
        return _FakePopen(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    return monkeypatch
