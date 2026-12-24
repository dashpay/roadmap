
"""Keep runtime state outside Git with descriptor-relative filesystem access."""

import fcntl
import json
import os
import re
import stat
import sys
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .config import ConfigError, validate_team

COMPONENT = re.compile(r"[A-Za-z0-9._-]+", re.ASCII)
HISTORY_FILE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.json", re.ASCII)
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


class UnsafeStatePathError(ValueError):
    """The state path violates the runtime isolation boundary."""


MAX_FILE_ID = 255


def validate_file_id(value):
    """Return `value` if it is one safe filename component; the message never echoes the value."""
    if (not isinstance(value, str) or len(value) > MAX_FILE_ID or not COMPONENT.fullmatch(value)
            or value.lower() in {".", "..", ".git"}):
        raise UnsafeStatePathError("Invalid state file name")
    return value


def component(value):
    if not COMPONENT.fullmatch(value) or value.lower() in {".", "..", ".git"}:
        raise UnsafeStatePathError(f"Unsafe state path component: {value!r}")
    return value


def state_root_path(value):
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    if ".." in path.parts or path.anchor != "/":
        raise UnsafeStatePathError("Invalid state root")
    # macOS exposes its system temporary directory through this fixed alias.
    if (sys.platform == "darwin" and path.parts[1:2] == ("tmp",)
            and Path("/tmp").is_symlink() and os.readlink("/tmp") == "private/tmp"
            and os.lstat("/tmp").st_uid == 0):
        path = Path("/private/tmp").joinpath(*path.parts[2:])
    return path


def git_worktree_stat(target_parent):
    configured = os.environ.get("GIT_WORK_TREE")
    if configured is None:
        return None
    try:
        worktree = Path(configured).resolve()
        if target_parent.is_relative_to(worktree):
            raise UnsafeStatePathError("Runtime state cannot be inside GIT_WORK_TREE")
        return worktree.stat()
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError) as exc:
        raise UnsafeStatePathError("Cannot safely resolve GIT_WORK_TREE") from exc


def check_git(fd, worktree=None):
    if worktree is not None and os.path.samestat(os.fstat(fd), worktree):
        raise UnsafeStatePathError("Runtime state cannot be inside GIT_WORK_TREE")
    try:
        os.stat(".git", dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        # A bare Git repository has no .git entry.
        for marker in ("HEAD", "objects", "refs"):
            try:
                os.stat(marker, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return
    raise UnsafeStatePathError("Runtime state cannot be inside a Git repository")


def check_regular(fd):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UnsafeStatePathError("Expected a regular state file with one hard link")


def check_target(parent, name):
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UnsafeStatePathError(f"Unsafe state file: {name}")


def check_ancestry(ancestors):
    for fd, parent, name in ancestors:
        check_git(fd)
        if parent is None:
            continue
        try:
            live = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise UnsafeStatePathError("State directory moved during access") from exc
        if not os.path.samestat(live, os.fstat(fd)):
            raise UnsafeStatePathError("State directory moved during access")


class StateGuard:
    def __init__(self, root, team):
        try:
            validate_team(team)
        except ConfigError as exc:
            raise UnsafeStatePathError(str(exc)) from exc
        self.team_root = state_root_path(root) / "teams" / team

    def relative(self, target):
        raw = os.fspath(target)
        path = Path(raw)
        if any(part in {".", ".."} for part in raw.split("/")):
            raise UnsafeStatePathError("Dot segments are forbidden in state paths")
        if path.is_absolute():
            path = state_root_path(path)
            if not path.is_relative_to(self.team_root):
                raise UnsafeStatePathError("State file must be inside the team root")
            path = path.relative_to(self.team_root)
        if not path.parts:
            raise UnsafeStatePathError("Expected a state filename")
        return tuple(component(part) for part in path.parts)

    @contextmanager
    def parent(self, parts, *, create=False):
        worktree = git_worktree_stat(self.team_root.joinpath(*parts[:-1]))
        with ExitStack() as handles:
            def hold(fd):
                handles.callback(os.close, fd)
                return fd

            try:
                fd = hold(os.open("/", DIRECTORY))
                ancestors = [(fd, None, None)]
                check_git(fd, worktree)
                for name in (*self.team_root.parts[1:], *parts[:-1]):
                    try:
                        child = os.open(name, DIRECTORY, dir_fd=fd)
                    except FileNotFoundError:
                        if not create:
                            raise
                        check_ancestry(ancestors)
                        try:
                            os.mkdir(name, mode=0o700, dir_fd=fd)
                        except FileExistsError:
                            pass
                        child = os.open(name, DIRECTORY, dir_fd=fd)
                    ancestors.append((hold(child), fd, name))
                    fd = child
                    check_git(fd, worktree)
            except FileNotFoundError:
                raise
            except OSError as exc:
                raise UnsafeStatePathError(f"Cannot safely traverse state directory: {exc.filename}") from exc
            yield fd, parts[-1], ancestors

    def validate(self):
        try:
            with self.parent(("_",)):
                pass
        except FileNotFoundError:
            pass

    def same_file(self, first, second):
        first_parts, second_parts = self.relative(first), self.relative(second)
        if first_parts == second_parts:
            return True
        try:
            with self.parent(first_parts) as (first_dir, first_name, _):
                with self.parent(second_parts) as (second_dir, second_name, _):
                    return os.path.samestat(
                        os.stat(first_name, dir_fd=first_dir, follow_symlinks=False),
                        os.stat(second_name, dir_fd=second_dir, follow_symlinks=False),
                    )
        except FileNotFoundError:
            return False

    @contextmanager
    def open_regular(self, target):
        with self.parent(self.relative(target)) as (parent, name, ancestors):
            check_target(parent, name)
            try:
                fd = os.open(name, READ, dir_fd=parent)
            except FileNotFoundError:
                raise
            except OSError as exc:
                raise UnsafeStatePathError(f"Cannot safely open state file: {name}") from exc
            try:
                check_regular(fd)
                check_ancestry(ancestors)
                source = os.fdopen(fd, "rb")
            except BaseException:
                os.close(fd)
                raise
            with source:
                yield source

    def read_bytes(self, target, *, limit=None):
        with self.open_regular(target) as source:
            if limit is None:
                return source.read()
            if os.fstat(source.fileno()).st_size > limit:
                raise ValueError(f"State file exceeds {limit} bytes")
            data = source.read(limit + 1)
            if len(data) > limit:
                raise ValueError(f"State file exceeds {limit} bytes")
            return data

    def read_json(self, target):
        with self.open_regular(target) as source:
            return json.load(source)

    def write_json(self, target, value):
        data = json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        self.write_bytes(target, data.encode("utf-8"))

    def write_text(self, target, text):
        self.write_bytes(target, text.encode("utf-8"))

    def write_bytes(self, target, data):
        with self.parent(self.relative(target), create=True) as (parent, name, ancestors):
            check_ancestry(ancestors)
            check_target(parent, name)
            temporary = f".roadmap-{uuid.uuid4().hex}.tmp"
            fd = os.open(temporary, CREATE, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as destination:
                    destination.write(data)
                    destination.flush()
                    os.fsync(destination.fileno())
                check_ancestry(ancestors)
                check_target(parent, name)
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            finally:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass

    def list_dir(self, subdir):
        """List directory entries after verifying the path beneath the team root."""
        parts = (*self.relative(subdir), "_")
        try:
            with self.parent(parts) as (parent, _, ancestors):
                check_ancestry(ancestors)
                return sorted(os.listdir(parent))
        except FileNotFoundError:
            return []

    def unlink(self, target):
        with self.parent(self.relative(target)) as (parent, name, ancestors):
            self.unlink_regular(parent, name, ancestors)

    @staticmethod
    def unlink_regular(parent, name, ancestors):
        check_target(parent, name)
        check_ancestry(ancestors)
        os.unlink(name, dir_fd=parent)
        os.fsync(parent)

    def prune_history(self, keep=30, *, subdir="history", protected=None):
        """Retain the newest daily snapshots; leave non-snapshot entries alone."""
        try:
            with self.parent((*self.relative(subdir), "_")) as (parent, _, ancestors):
                check_ancestry(ancestors)
                regular = []
                for name in os.listdir(parent):
                    if HISTORY_FILE.fullmatch(name):
                        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                            regular.append(name)
                # A clock correction can put an active delivery claim behind newer dates.
                if protected in regular:
                    regular.remove(protected)
                    keep -= 1
                for name in sorted(regular, reverse=True)[max(0, keep):]:
                    self.unlink_regular(parent, name, ancestors)
        except FileNotFoundError:
            pass

    @contextmanager
    def lock(self, filename):
        """Hold an exclusive advisory lock on a no-follow lockfile in the team root."""
        with self.parent((component(filename),), create=True) as (parent, name, ancestors):
            check_ancestry(ancestors)
            check_target(parent, name)
            try:
                fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                             0o600, dir_fd=parent)
            except OSError as exc:
                raise UnsafeStatePathError(f"Cannot safely open the lock {name}") from exc
            try:
                check_regular(fd)
                fcntl.flock(fd, fcntl.LOCK_EX)
                check_ancestry(ancestors)
                if not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=parent, follow_symlinks=False)):
                    raise UnsafeStatePathError(f"Lock {name} was replaced")
                yield
            finally:
                os.close(fd)
