"""GitHub-OAuth-gated development tools with workspace confinement.

The existing unrestricted local MCP remains separate. This module intentionally
never imports the privileged rootfs helper or opens interactive PTYs.
"""
from __future__ import annotations

import hashlib
import os
import re
import signal
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import security

PROTECTED_NAMES = {'.env', '.npmrc', '.pypirc', '.netrc', 'id_rsa', 'id_ed25519',
                   'credentials', 'credentials.json', 'auth.json', 'oauth.json',
                   'cloudflare.env', '.git-credentials'}
PROTECTED_PARTS = {'.ssh', '.aws', '.gnupg', '.config', '.local', 'node_modules',
                   '.venv', 'venv', '.git', '__pycache__'}
MAX_FILE = 2 * 1024 * 1024

class WorkspaceError(ValueError):
    pass


def roots(config: dict[str, Any]) -> list[Path]:
    selected: list[Path] = []
    entries = config.get('remote_dev_roots', [])
    if not isinstance(entries, list):
        raise WorkspaceError('remote_dev_roots must be a list')
    for raw in entries:
        if not isinstance(raw, str) or not raw.strip():
            raise WorkspaceError('remote_dev_roots contains an invalid entry')
        path = Path(raw).expanduser().resolve(strict=True)
        if not path.is_dir() or path == Path('/') or path == Path.home():
            raise WorkspaceError('remote_dev_roots must be existing dedicated directories')
        selected.append(path)
    return selected


def resolve(config: dict[str, Any], root: str, relative: str = '.', *, write: bool = False) -> Path:
    allowed = roots(config)
    if not allowed:
        raise WorkspaceError('Remote development has no authorized workspaces')
    if not isinstance(root, str) or not root.strip():
        raise WorkspaceError('Workspace required')
    chosen = Path(root).expanduser().resolve(strict=True)
    if chosen not in allowed:
        raise WorkspaceError('Workspace is not authorized')
    if not isinstance(relative, str) or not relative or '\x00' in relative:
        raise WorkspaceError('Invalid relative path')
    candidate = Path(relative)
    if candidate.is_absolute() or any(p in ('..', '') for p in candidate.parts):
        raise WorkspaceError('Only workspace-relative paths are allowed')
    if any(p in PROTECTED_PARTS for p in candidate.parts) or candidate.name.lower() in PROTECTED_NAMES:
        raise WorkspaceError('Credential or internal path is protected')
    # Refuse symbolic links and hard-linked files rather than treating aliases
    # as independently authorized source files.
    current = chosen
    for part in candidate.parts:
        current = current / part
        if current.is_symlink():
            raise WorkspaceError('Symbolic links are not supported')
    result = (chosen / candidate).resolve(strict=False)
    if not result.is_relative_to(chosen):
        raise WorkspaceError('Path escapes authorized workspace')
    if result.exists() and result.is_file() and result.stat().st_nlink != 1:
        raise WorkspaceError('Hard-linked files are not supported')
    if write and result == chosen:
        raise WorkspaceError('Cannot overwrite workspace root')
    return result


def _safe_env(root: Path) -> dict[str, str]:
    # Do not pass the operator's OAuth, GitHub, Cloudflare or SSH credentials to builds.
    env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(root),
           'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8', 'GIT_TERMINAL_PROMPT': '0',
           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
           'PIP_DISABLE_PIP_VERSION_CHECK': '1', 'CI': '1', 'TMPDIR': '/tmp'}
    return env


def _execute(argv: list[str], cwd: Path, root: Path, timeout: int = 60) -> dict[str, Any]:
    if not isinstance(timeout, int) or timeout < 1 or timeout > 600:
        raise WorkspaceError('Timeout must be between 1 and 600 seconds')
    start = time.monotonic()
    # All arbitrary commands require an explicit OS isolation backend.
    # No shell execution with the privileged operator's identity.
    sandbox = shutil.which('bwrap')
    if not sandbox:
        raise WorkspaceError('Command execution requires bubblewrap sandbox')
    # Keep the running process's home and its credentials outside the namespace.
    # Bind only the approved project and a minimal, read-only executable runtime.
    cwd_relative = cwd.relative_to(root)
    mounts = []
    for system_dir in ('/usr', '/bin', '/lib', '/lib64', '/etc/ssl', '/etc/alternatives'):
        if Path(system_dir).exists():
            mounts.extend(['--ro-bind', system_dir, system_dir])
    argv = [sandbox, '--die-with-parent', '--new-session', '--unshare-all', '--share-net',
            *mounts, '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp',
            '--bind', str(root), '/workspace', '--setenv', 'HOME', '/workspace',
            '--chdir', str(Path('/workspace') / cwd_relative), '--', *argv]
    cwd = root
    # Spooled files avoid pipe deadlocks and unbounded RAM for noisy builds.
    import tempfile
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        proc = subprocess.Popen(argv, cwd=str(cwd), env=_safe_env(root),
                                stdin=subprocess.DEVNULL, stdout=stdout_file,
                                stderr=stderr_file, start_new_session=True)
        try:
            proc.wait(timeout=timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout = stdout_file.read(65537)
        stderr = stderr_file.read(65537)
    return {'ok': proc.returncode == 0 and not timed_out,
            'exit_code': proc.returncode, 'timed_out': timed_out,
            'stdout': stdout[:65536].decode('utf-8', 'replace'),
            'stderr': stderr[:65536].decode('utf-8', 'replace'),
            'output_truncated': len(stdout) > 65536 or len(stderr) > 65536,
            'duration_ms': int((time.monotonic() - start)*1000)}


def list_files(cfg: dict[str, Any], workspace: str, directory: str = '.') -> dict[str, Any]:
    target = resolve(cfg, workspace, directory)
    if not target.is_dir():
        raise WorkspaceError('Directory not found')
    files = []
    for child in sorted(target.iterdir(), key=lambda p: p.name)[:500]:
        if child.name in PROTECTED_PARTS or child.name.lower() in PROTECTED_NAMES:
            continue
        # Avoid following symlinks into hidden paths.
        if child.is_symlink() or not child.resolve().is_relative_to(resolve(cfg, workspace)):
            continue
        files.append({'name': child.name, 'directory': child.is_dir()})
    return {'ok': True, 'files': files}


def read_file(cfg: dict[str, Any], workspace: str, path: str) -> dict[str, Any]:
    target = resolve(cfg, workspace, path)
    if not target.is_file() or target.stat().st_size > MAX_FILE:
        raise WorkspaceError('Not a readable source file (maximum 2 MiB)')
    data = target.read_bytes()
    if b'\0' in data:
        raise WorkspaceError('Binary files are not supported')
    return {'ok': True, 'content': data.decode('utf-8'), 'sha256': hashlib.sha256(data).hexdigest()}


def write_file(cfg: dict[str, Any], workspace: str, path: str, content: str,
               expected_sha256: str | None = None) -> dict[str, Any]:
    target = resolve(cfg, workspace, path, write=True)
    if not isinstance(content, str) or len(content.encode('utf-8')) > MAX_FILE:
        raise WorkspaceError('Content must be UTF-8 text under 2 MiB')
    if not target.parent.is_dir() or not target.parent.resolve().is_relative_to(resolve(cfg, workspace)):
        raise WorkspaceError('Parent directory must already exist')
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise WorkspaceError('Target must be a regular file')
    old = target.read_bytes() if target.exists() else None
    if expected_sha256 is not None and (hashlib.sha256(old).hexdigest() if old is not None else None) != expected_sha256:
        raise WorkspaceError('File changed since it was read')
    if old is not None and len(old) > MAX_FILE:
        raise WorkspaceError('Existing file exceeds write limit')
    data = content.encode('utf-8')
    if old is not None and old == data:
        return {'ok': True, 'changed': False, 'sha256': hashlib.sha256(data).hexdigest()}
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix='.remote-dev-', dir=str(target.parent))
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o644)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return {'ok': True, 'changed': True, 'sha256': hashlib.sha256(data).hexdigest()}


def make_directory(cfg: dict[str, Any], workspace: str, path: str) -> dict[str, Any]:
    target = resolve(cfg, workspace, path, write=True)
    # Resolve all existing components; symlink traversal outside root is rejected above.
    target.mkdir(parents=True, exist_ok=True)
    return {'ok': True, 'path': str(target)}


def edit_file(cfg: dict[str, Any], workspace: str, path: str, old_text: str, new_text: str,
              expected_sha256: str | None = None) -> dict[str, Any]:
    data = read_file(cfg, workspace, path)
    if not old_text or data['content'].count(old_text) != 1:
        raise WorkspaceError('Expected exactly one matching edit location')
    if expected_sha256 and expected_sha256 != data['sha256']:
        raise WorkspaceError('File changed since it was read')
    updated = data['content'].replace(old_text, new_text, 1)
    return write_file(cfg, workspace, path, updated, data['sha256'])


def run_command(cfg: dict[str, Any], workspace: str, command: str,
                directory: str = '.', timeout: int = 60) -> dict[str, Any]:
    root = resolve(cfg, workspace)
    cwd = resolve(cfg, workspace, directory)
    if not cwd.is_dir():
        raise WorkspaceError('Working directory must exist')
    if not isinstance(command, str) or not command.strip() or len(command) > 4000:
        raise WorkspaceError('Invalid command')
    # Avoid inheriting host credentials and forbid direct privileged escalation.
    # All allowed commands are launched inside the isolated execution backend.
    if re.search(r'(?<![\w])(?:sudo|su|doas|pkexec|mount|umount|chroot|nsenter)(?![\w])', command):
        raise WorkspaceError('Privileged host commands are unavailable to remote clients')
    return _execute(['/bin/bash', '-lc', command], cwd, root, timeout)


def git(cfg: dict[str, Any], workspace: str, args: list[str], timeout: int = 60) -> dict[str, Any]:
    root = resolve(cfg, workspace)
    if not isinstance(args, list) or len(args) > 20 or any(not isinstance(x, str) or not x or len(x)>500 for x in args):
        raise WorkspaceError('Invalid Git arguments')
    if not args or args[0] not in ('status', 'diff', 'log', 'add', 'commit', 'branch', 'switch', 'checkout', 'restore'):
        raise WorkspaceError('Git operation is not authorized for remote workspace')
    if args[0] == 'commit' and any(x.startswith('--') and x not in ('--no-verify',) for x in args[1:]):
        raise WorkspaceError('Unsupported Git commit option')
    return _execute(['git', '--no-pager', *args], root, root, timeout)
