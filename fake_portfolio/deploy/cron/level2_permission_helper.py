#!/usr/bin/python3 -I
from __future__ import annotations

import errno
import json
import os
import resource
import stat
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


TRUSTED_HOME = Path("/home")
TRUSTED_LEVEL2_COMPONENT = "level2_his"
PERMISSION_MODE = 0o777
MAX_PINNED_ENTRIES = 100_000
MAX_DIRECTORY_DEPTH = 32
# The traversal keeps every accepted node open until verification and chmod finish.
# Reserve space for stdio, trusted ancestors, recursive O_PATH handles, scanners,
# and the transient /proc/self/fdinfo handles used for mount identity checks.
FILE_DESCRIPTOR_RESERVE = 256
REQUIRED_NOFILE_SOFT_LIMIT = MAX_PINNED_ENTRIES + FILE_DESCRIPTOR_RESERVE


class PreflightError(RuntimeError):
    """The privileged permission preflight could not prove a safe target."""


@dataclass(frozen=True)
class _PinnedNode:
    fd: int
    parent_fd: int | None
    name: str | None
    relative_path: str
    device: int
    inode: int
    mount_id: int
    kind: str


def _limit_text(value: int) -> str:
    if value == resource.RLIM_INFINITY:
        return "infinity"
    return str(value)


def _limit_is_sufficient(value: int, required: int) -> bool:
    return value == resource.RLIM_INFINITY or value >= required


def _os_error_details(exc: OSError) -> str:
    error_number = exc.errno
    error_name = errno.errorcode.get(error_number, "UNKNOWN")
    description = exc.strerror or str(exc)
    return f"errno={error_number} ({error_name}) strerror={description!r}"


def _ensure_nofile_capacity() -> tuple[int, int, bool]:
    initial_soft, initial_hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if not _limit_is_sufficient(initial_hard, REQUIRED_NOFILE_SOFT_LIMIT):
        raise PreflightError(
            "RLIMIT_NOFILE hard limit is too low for the pinned-tree safety "
            f"contract: soft={_limit_text(initial_soft)} "
            f"hard={_limit_text(initial_hard)} "
            f"required={REQUIRED_NOFILE_SOFT_LIMIT}"
        )

    raised = not _limit_is_sufficient(
        initial_soft, REQUIRED_NOFILE_SOFT_LIMIT
    )
    if raised:
        try:
            resource.setrlimit(
                resource.RLIMIT_NOFILE,
                (REQUIRED_NOFILE_SOFT_LIMIT, initial_hard),
            )
        except OSError as exc:
            raise PreflightError(
                "cannot raise RLIMIT_NOFILE before pinned-tree traversal: "
                f"soft={_limit_text(initial_soft)} "
                f"hard={_limit_text(initial_hard)} "
                f"required={REQUIRED_NOFILE_SOFT_LIMIT} "
                f"{_os_error_details(exc)}"
            ) from exc
        except ValueError as exc:
            raise PreflightError(
                "cannot raise RLIMIT_NOFILE before pinned-tree traversal: "
                f"soft={_limit_text(initial_soft)} "
                f"hard={_limit_text(initial_hard)} "
                f"required={REQUIRED_NOFILE_SOFT_LIMIT} "
                f"reason={exc}"
            ) from exc

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if not _limit_is_sufficient(soft, REQUIRED_NOFILE_SOFT_LIMIT):
        raise PreflightError(
            "RLIMIT_NOFILE soft limit remains too low after adjustment: "
            f"soft={_limit_text(soft)} hard={_limit_text(hard)} "
            f"required={REQUIRED_NOFILE_SOFT_LIMIT}"
        )
    return soft, hard, raised


def _validated_trade_date(value: object) -> str:
    trade_date = str(value)
    if len(trade_date) != 8 or not trade_date.isdigit():
        raise ValueError("trade date must use canonical YYYYMMDD")
    try:
        parsed = datetime.strptime(trade_date, "%Y%m%d")
    except ValueError as exc:
        raise ValueError("trade date is not a valid calendar date") from exc
    if parsed.strftime("%Y%m%d") != trade_date:
        raise ValueError("trade date must use canonical YYYYMMDD")
    return trade_date


def _directory_flags() -> int:
    required = ("O_DIRECTORY", "O_NOFOLLOW")
    missing = [name for name in required if not hasattr(os, name)]
    if missing:
        raise PreflightError(f"required safe-open flags are unavailable: {missing}")
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _path_flags() -> int:
    if not hasattr(os, "O_PATH") or not hasattr(os, "O_NOFOLLOW"):
        raise PreflightError("O_PATH and O_NOFOLLOW are required for safe tree traversal")
    return os.O_PATH | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _same_identity(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


def _mount_id(fd: int) -> int:
    try:
        with open(f"/proc/self/fdinfo/{fd}", "r", encoding="ascii") as handle:
            for line in handle:
                key, separator, value = line.partition(":")
                if key == "mnt_id" and separator:
                    return int(value.strip())
    except OSError as exc:
        raise PreflightError(
            f"cannot determine mount identity for pinned fd {fd}: "
            f"{_os_error_details(exc)}"
        ) from exc
    except ValueError as exc:
        raise PreflightError(
            f"cannot parse mount identity for pinned fd {fd}: {exc}"
        ) from exc
    raise PreflightError(f"mount identity is missing for pinned fd {fd}")


def _open_directory(path: str | Path, *, dir_fd: int | None = None) -> int:
    try:
        return os.open(path, _directory_flags(), dir_fd=dir_fd)
    except OSError as exc:
        raise PreflightError(
            "cannot safely open real directory without following links: "
            f"{path}; {_os_error_details(exc)}"
        ) from exc


def _append_node(nodes: list[_PinnedNode], node: _PinnedNode) -> None:
    if len(nodes) >= MAX_PINNED_ENTRIES:
        raise PreflightError(
            f"permission target exceeds the {MAX_PINNED_ENTRIES} entry safety limit"
        )
    nodes.append(node)


def _pin_children(
    parent: _PinnedNode,
    nodes: list[_PinnedNode],
    directory_snapshots: dict[int, tuple[str, ...]],
    *,
    boundary_device: int,
    boundary_mount_id: int,
    depth: int,
) -> None:
    if depth >= MAX_DIRECTORY_DEPTH:
        raise PreflightError(
            f"permission target exceeds the {MAX_DIRECTORY_DEPTH} directory-depth safety limit"
        )
    try:
        with os.scandir(parent.fd) as scanner:
            names = tuple(sorted(entry.name for entry in scanner))
    except OSError as exc:
        raise PreflightError(
            f"cannot enumerate pinned directory: {parent.relative_path}; "
            f"{_os_error_details(exc)}"
        ) from exc
    directory_snapshots[parent.fd] = names

    for name in names:
        if not name or name in {".", ".."} or "/" in name:
            raise PreflightError(f"invalid directory entry name under {parent.relative_path!r}")
        relative_path = f"{parent.relative_path}/{name}" if parent.relative_path else name
        path_fd: int | None = None
        pinned_fd: int | None = None
        try:
            path_fd = os.open(name, _path_flags(), dir_fd=parent.fd)
            path_stat = os.fstat(path_fd)
            path_mount_id = _mount_id(path_fd)
            if (
                path_stat.st_dev != boundary_device
                or path_mount_id != boundary_mount_id
            ):
                raise PreflightError(
                    f"refusing to cross a filesystem boundary at {relative_path}"
                )

            if stat.S_ISLNK(path_stat.st_mode):
                pinned_fd = path_fd
                path_fd = None
                _append_node(
                    nodes,
                    _PinnedNode(
                        fd=pinned_fd,
                        parent_fd=parent.fd,
                        name=name,
                        relative_path=relative_path,
                        device=path_stat.st_dev,
                        inode=path_stat.st_ino,
                        mount_id=path_mount_id,
                        kind="symlink",
                    ),
                )
                pinned_fd = None
                continue

            if stat.S_ISDIR(path_stat.st_mode):
                pinned_fd = _open_directory(name, dir_fd=parent.fd)
                pinned_stat = os.fstat(pinned_fd)
                pinned_mount_id = _mount_id(pinned_fd)
                if (
                    not _same_identity(path_stat, pinned_stat)
                    or pinned_mount_id != path_mount_id
                ):
                    raise PreflightError(
                        f"directory changed while it was being pinned: {relative_path}"
                    )
                node = _PinnedNode(
                    fd=pinned_fd,
                    parent_fd=parent.fd,
                    name=name,
                    relative_path=relative_path,
                    device=pinned_stat.st_dev,
                    inode=pinned_stat.st_ino,
                    mount_id=pinned_mount_id,
                    kind="directory",
                )
                _append_node(nodes, node)
                pinned_fd = None
                _pin_children(
                    node,
                    nodes,
                    directory_snapshots,
                    boundary_device=boundary_device,
                    boundary_mount_id=boundary_mount_id,
                    depth=depth + 1,
                )
                continue

            if stat.S_ISREG(path_stat.st_mode):
                if path_stat.st_nlink != 1:
                    raise PreflightError(
                        "refusing to chmod a multiply linked regular file outside a "
                        f"provable single-tree boundary: {relative_path}"
                    )
                pinned_fd = os.open(
                    name,
                    os.O_RDONLY
                    | os.O_NOFOLLOW
                    | os.O_NONBLOCK
                    | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=parent.fd,
                )
                pinned_stat = os.fstat(pinned_fd)
                pinned_mount_id = _mount_id(pinned_fd)
                if (
                    not _same_identity(path_stat, pinned_stat)
                    or pinned_mount_id != path_mount_id
                    or not stat.S_ISREG(pinned_stat.st_mode)
                ):
                    raise PreflightError(
                        f"file changed while it was being pinned: {relative_path}"
                    )
                _append_node(
                    nodes,
                    _PinnedNode(
                        fd=pinned_fd,
                        parent_fd=parent.fd,
                        name=name,
                        relative_path=relative_path,
                        device=pinned_stat.st_dev,
                        inode=pinned_stat.st_ino,
                        mount_id=pinned_mount_id,
                        kind="file",
                    ),
                )
                pinned_fd = None
                continue

            raise PreflightError(
                f"unsupported non-file entry in permission target: {relative_path}"
            )
        except OSError as exc:
            raise PreflightError(
                f"cannot safely pin Level 2 entry: {relative_path}; "
                f"{_os_error_details(exc)}"
            ) from exc
        finally:
            if pinned_fd is not None:
                os.close(pinned_fd)
            if path_fd is not None:
                os.close(path_fd)


def _verify_named_directory(
    name: str | Path,
    expected: os.stat_result,
    *,
    dir_fd: int | None = None,
) -> None:
    try:
        actual = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError as exc:
        raise PreflightError(
            f"verified directory path disappeared: {name}; "
            f"{_os_error_details(exc)}"
        ) from exc
    if not stat.S_ISDIR(actual.st_mode) or not _same_identity(actual, expected):
        raise PreflightError(f"verified directory path changed identity: {name}")


def _verify_pinned_tree(
    nodes: list[_PinnedNode],
    directory_snapshots: dict[int, tuple[str, ...]],
) -> None:
    for node in nodes:
        if node.parent_fd is not None and node.name is not None:
            try:
                named_stat = os.stat(
                    node.name,
                    dir_fd=node.parent_fd,
                    follow_symlinks=False,
                )
            except OSError as exc:
                raise PreflightError(
                    f"pinned entry path disappeared: {node.relative_path}; "
                    f"{_os_error_details(exc)}"
                ) from exc
            if not _same_identity(named_stat, os.fstat(node.fd)):
                raise PreflightError(
                    f"pinned entry path changed identity: {node.relative_path}"
                )
            if _mount_id(node.fd) != node.mount_id:
                raise PreflightError(
                    f"pinned entry changed mount identity: {node.relative_path}"
                )

        if node.kind == "directory":
            try:
                with os.scandir(node.fd) as scanner:
                    actual_names = tuple(sorted(entry.name for entry in scanner))
            except OSError as exc:
                raise PreflightError(
                    "cannot re-enumerate pinned directory: "
                    f"{node.relative_path or '.'}; {_os_error_details(exc)}"
                ) from exc
            if actual_names != directory_snapshots.get(node.fd):
                raise PreflightError(
                    "pinned directory entries changed during permission preparation: "
                    f"{node.relative_path or '.'}"
                )


def prepare_permissions(
    trade_date_value: object,
    *,
    trusted_home: Path = TRUSTED_HOME,
    level2_component: str = TRUSTED_LEVEL2_COMPONENT,
) -> dict[str, object]:
    trade_date = _validated_trade_date(trade_date_value)
    trusted_home = Path(trusted_home)
    if not trusted_home.is_absolute() or trusted_home == Path(trusted_home.anchor):
        raise PreflightError("trusted home must be an absolute non-root directory")
    if (
        not level2_component
        or level2_component in {".", ".."}
        or Path(level2_component).name != level2_component
    ):
        raise PreflightError("trusted Level 2 component must be one directory name")

    nofile_soft, nofile_hard, nofile_raised = _ensure_nofile_capacity()

    home_fd = _open_directory(trusted_home)
    level2_fd: int | None = None
    date_fd: int | None = None
    nodes: list[_PinnedNode] = []
    directory_snapshots: dict[int, tuple[str, ...]] = {}
    try:
        home_stat = os.fstat(home_fd)
        level2_fd = _open_directory(level2_component, dir_fd=home_fd)
        level2_stat = os.fstat(level2_fd)
        date_fd = _open_directory(trade_date, dir_fd=level2_fd)
        date_stat = os.fstat(date_fd)
        level2_mount_id = _mount_id(level2_fd)
        date_mount_id = _mount_id(date_fd)
        if (
            date_stat.st_dev != level2_stat.st_dev
            or date_mount_id != level2_mount_id
        ):
            os.close(date_fd)
            date_fd = None
            raise PreflightError(
                "Level 2 date directory must not be a separate mount or bind mount"
            )
        date_node = _PinnedNode(
            fd=date_fd,
            parent_fd=None,
            name=None,
            relative_path="",
            device=date_stat.st_dev,
            inode=date_stat.st_ino,
            mount_id=date_mount_id,
            kind="directory",
        )
        nodes.append(date_node)
        date_fd = None

        _verify_named_directory(trusted_home, home_stat)
        _verify_named_directory(level2_component, level2_stat, dir_fd=home_fd)
        _verify_named_directory(trade_date, date_stat, dir_fd=level2_fd)
        _pin_children(
            date_node,
            nodes,
            directory_snapshots,
            boundary_device=date_stat.st_dev,
            boundary_mount_id=date_mount_id,
            depth=0,
        )
        _verify_pinned_tree(nodes, directory_snapshots)
        _verify_named_directory(trusted_home, home_stat)
        _verify_named_directory(level2_component, level2_stat, dir_fd=home_fd)
        _verify_named_directory(trade_date, date_stat, dir_fd=level2_fd)

        changeable = [node for node in nodes if node.kind != "symlink"]
        for node in reversed(changeable):
            try:
                os.fchmod(node.fd, PERMISSION_MODE)
            except OSError as exc:
                raise PreflightError(
                    "cannot set mode 0777 on pinned entry: "
                    f"{node.relative_path or '.'}; {_os_error_details(exc)}"
                ) from exc

        for node in changeable:
            actual = os.fstat(node.fd)
            if (
                (actual.st_dev, actual.st_ino) != (node.device, node.inode)
                or _mount_id(node.fd) != node.mount_id
            ):
                raise PreflightError(
                    f"pinned entry changed identity: {node.relative_path or '.'}"
                )
            if stat.S_IMODE(actual.st_mode) != PERMISSION_MODE:
                raise PreflightError(
                    f"mode verification failed for pinned entry: {node.relative_path or '.'}"
                )

        _verify_pinned_tree(nodes, directory_snapshots)
        _verify_named_directory(trusted_home, home_stat)
        _verify_named_directory(level2_component, level2_stat, dir_fd=home_fd)
        _verify_named_directory(trade_date, date_stat, dir_fd=level2_fd)
        return {
            "schema_version": 1,
            "trade_date": trade_date,
            "date_root": str(trusted_home / level2_component / trade_date),
            "mode": "0777",
            "pinned_device": date_stat.st_dev,
            "pinned_inode": date_stat.st_ino,
            "entries_scanned": len(nodes),
            "entries_changed": len(changeable),
            "symlinks_skipped": len(nodes) - len(changeable),
            "nofile_soft_limit": nofile_soft,
            "nofile_hard_limit": nofile_hard,
            "nofile_required": REQUIRED_NOFILE_SOFT_LIMIT,
            "nofile_soft_limit_raised": nofile_raised,
        }
    finally:
        for node in reversed(nodes):
            os.close(node.fd)
        if date_fd is not None:
            os.close(date_fd)
        if level2_fd is not None:
            os.close(level2_fd)
        os.close(home_fd)


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if os.geteuid() != 0:
        print("ERROR: helper must run as root", file=sys.stderr)
        return 77
    if len(arguments) != 1:
        print("ERROR: exactly one YYYYMMDD trade date is required", file=sys.stderr)
        return 64
    try:
        result = prepare_permissions(arguments[0])
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
