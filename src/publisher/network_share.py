"""Cross-platform Office LAN / SMB Network Share connector, tester, and fast-copy engine.

Supports BOTH Windows (UNC \\192.168.x.x\\Share + Windows Credential Manager `cmdkey` / `net use`)
and Linux (CIFS `/mnt/...` mounts, Ubuntu Desktop GVFS `/run/user/.../gvfs/smb-share:...`,
and `gio mount smb://...`).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog

from publisher.win_compat import win_long_path

logger = structlog.get_logger(__name__)

_SMB_URL_RE = re.compile(r"^smb://([^/]+)/([^/]+)(?:/(.*))?$", re.IGNORECASE)
_UNC_PATH_RE = re.compile(r"^(?:\\\\|//)([^\\/]+)[\\/]([^\\/]+)(?:[\\/](.*))?$")
_GVFS_SMB_RE = re.compile(r"/gvfs/smb-share:", re.IGNORECASE)
_COPY_BUFFER_BYTES = 4 * 1024 * 1024  # 4 MB chunked copy for multi-GB videos


@dataclass(frozen=True, slots=True)
class SMBTarget:
    host: str
    share: str
    subpath: str = ""

    def as_windows_unc(self) -> str:
        base = f"\\\\{self.host}\\{self.share}"
        if self.subpath:
            clean_sub = self.subpath.replace("/", "\\").strip("\\")
            return f"{base}\\{clean_sub}"
        return base

    def as_smb_url(self) -> str:
        base = f"smb://{self.host}/{self.share}"
        if self.subpath:
            clean_sub = self.subpath.replace("\\", "/").strip("/")
            return f"{base}/{clean_sub}"
        return base


def parse_smb_target(raw: str) -> SMBTarget | None:
    """Parse Windows UNC (\\\\ip\\share\\sub), //ip/share, or smb://ip/share into SMBTarget."""
    text = raw.strip().strip('"').strip("'")
    m = _SMB_URL_RE.match(text)
    if m:
        return SMBTarget(
            host=m.group(1).strip(),
            share=m.group(2).strip(),
            subpath=(m.group(3) or "").strip("/\\"),
        )
    m = _UNC_PATH_RE.match(text)
    if m:
        return SMBTarget(
            host=m.group(1).strip(),
            share=m.group(2).strip(),
            subpath=(m.group(3) or "").strip("/\\"),
        )
    return None


def _is_linux_network_mount(path_str: str) -> bool:
    """Check /proc/mounts on Linux for cifs/smb3/nfs/gvfs network filesystems."""
    mounts_file = Path("/proc/mounts")
    if not mounts_file.is_file():
        return False
    try:
        resolved = str(Path(path_str).resolve())
        for line in mounts_file.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            mount_point = parts[1].replace("\\040", " ")
            fs_type = parts[2].lower()
            if fs_type in {"cifs", "smb3", "smbfs", "nfs", "nfs4", "fuse.gvfsd-fuse"} and (
                resolved == mount_point or resolved.startswith(mount_point.rstrip("/") + "/")
            ):
                return True
    except OSError:
        return False
    return False


def is_network_share_path(path_value: str | Path) -> bool:
    """Return True if path points to a LAN/SMB/NFS network share on Windows or Linux."""
    raw = str(path_value).strip()
    if not raw:
        return False
    if raw.startswith(("\\\\", "//")) or raw.lower().startswith("smb://"):
        return True
    if _GVFS_SMB_RE.search(raw):
        return True
    if sys.platform != "win32" and _is_linux_network_mount(raw):
        return True
    return False


def _find_existing_linux_mount(target: SMBTarget) -> Path | None:
    """Locate an already-mounted Linux GVFS or CIFS path matching `target`."""
    uid = os.getuid() if hasattr(os, "getuid") else 1000
    gvfs_root = Path(f"/run/user/{uid}/gvfs")
    if gvfs_root.is_dir():
        host_l = target.host.lower()
        share_l = target.share.lower()
        try:
            for entry in gvfs_root.iterdir():
                name_l = entry.name.lower()
                if f"server={host_l}" in name_l and f"share={share_l}" in name_l:
                    candidate = entry / target.subpath.replace("\\", "/") if target.subpath else entry
                    if candidate.is_dir():
                        return candidate
        except OSError:
            pass

    mounts_file = Path("/proc/mounts")
    if mounts_file.is_file():
        expected_src = f"//{target.host}/{target.share}".lower()
        try:
            for line in mounts_file.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) < 3:
                    continue
                src = parts[0].replace("\\040", " ").lower().rstrip("/")
                mnt = parts[1].replace("\\040", " ")
                if src == expected_src:
                    base = Path(mnt)
                    candidate = base / target.subpath.replace("\\", "/") if target.subpath else base
                    if candidate.is_dir():
                        return candidate
        except OSError:
            pass
    return None


def probe_folder_access(folder: Path) -> dict[str, Any]:
    """Safely inspect folder existence, read/write capability, and recommended ingest mode."""
    eff = win_long_path(folder)
    is_net = is_network_share_path(folder)
    exists = False
    readable = False
    writable = False
    file_count = 0
    error = ""

    try:
        exists = eff.is_dir()
    except OSError as exc:
        error = str(exc)

    if exists:
        try:
            entries = list(eff.iterdir())
            readable = True
            file_count = sum(1 for p in entries if p.is_file() and not p.name.startswith("."))
        except OSError as exc:
            error = f"Read denied: {exc}"

        if readable:
            probe = eff / f".nvp_write_probe_{os.getpid()}.tmp"
            try:
                probe.write_text("ok", encoding="utf-8")
                probe.unlink(missing_ok=True)
                writable = True
            except OSError:
                writable = False

    recommended_mode = "copy" if (is_net or not writable) else "move"
    return {
        "path": str(folder),
        "exists": exists,
        "readable": readable,
        "writable": writable,
        "is_network_share": is_net,
        "file_count": file_count,
        "recommended_ingest_mode": recommended_mode,
        "error": error,
    }


def connect_network_share(
    share_path: str,
    *,
    username: str = "",
    password: str = "",
    domain: str = "",
) -> dict[str, Any]:
    """Connect and verify an Office LAN / SMB network share on BOTH Windows and Linux.

    Credentials are passed to the OS credential store (`cmdkey` on Windows, `gio mount` stdin on
    Linux) and NEVER stored in plaintext in `.env` or Git.
    """
    cleaned = share_path.strip().strip('"').strip("'")
    if not cleaned:
        raise ValueError("Network share path cannot be empty.")

    target = parse_smb_target(cleaned)

    # 1. Windows Native SMB / UNC Path (`\\192.168.1.50\Exports`)
    if sys.platform == "win32":
        unc_full = target.as_windows_unc() if target else cleaned
        unc_root = f"\\\\{target.host}\\{target.share}" if target else unc_full

        if target and username.strip():
            full_user = f"{domain.strip()}\\{username.strip()}" if domain.strip() else username.strip()
            # Persist credentials in Windows Credential Manager (survives PC reboots!)
            cmdkey = shutil.which("cmdkey")
            if cmdkey:
                subprocess.run(
                    [cmdkey, f"/add:{target.host}", f"/user:{full_user}", f"/pass:{password}"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    check=False,
                )
            net_bin = shutil.which("net")
            if net_bin:
                # Establish active session immediately for this Windows user
                proc = subprocess.run(
                    [net_bin, "use", unc_root, f"/user:{full_user}", password, "/persistent:yes"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    check=False,
                )
                if proc.returncode != 0:
                    err_txt = (proc.stderr or proc.stdout).strip()[:220]
                    # Code 1219 (multiple connections to same server) is ok if already accessible
                    if not Path(unc_full).is_dir():
                        raise RuntimeError(f"Windows SMB connect failed: {err_txt}")

        report = probe_folder_access(Path(unc_full))
        if not report["readable"]:
            raise RuntimeError(
                report["error"]
                or f"Cannot read network share '{unc_full}'. Check IP, share name, and username/password."
            )
        return {
            "ok": True,
            "os": "Windows",
            "resolved_path": unc_full,
            "access": report,
            "mount_hint": "",
        }

    # 2. Linux Native SMB (GVFS Desktop mount, existing CIFS mount, or already-mounted folder)
    if target is None:
        # User supplied an already-mounted Linux folder (e.g. /mnt/office_exports or /run/user/.../gvfs/...)
        local_p = Path(cleaned).expanduser()
        report = probe_folder_access(local_p)
        if not report["readable"]:
            raise RuntimeError(
                report["error"] or f"Folder not readable: {local_p}. Mount the SMB share first."
            )
        return {
            "ok": True,
            "os": "Linux",
            "resolved_path": str(local_p),
            "access": report,
            "mount_hint": "",
        }

    # Check if already mounted via GVFS or /etc/fstab CIFS
    mounted = _find_existing_linux_mount(target)
    if mounted is None:
        gio_bin = shutil.which("gio")
        if gio_bin:
            smb_root = f"smb://{target.host}/{target.share}"
            stdin_data = None
            if username.strip():
                dom = domain.strip() or "WORKGROUP"
                stdin_data = f"{username.strip()}\n{dom}\n{password}\n"
            subprocess.run(
                [gio_bin, "mount", smb_root],
                input=stdin_data,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=False,
            )
            mounted = _find_existing_linux_mount(target)

    mount_hint = (
        f"sudo mkdir -p /mnt/office_exports && "
        f"sudo mount -t cifs '//{target.host}/{target.share}' /mnt/office_exports "
        f"-o username={username.strip() or 'YOUR_USER'},uid=$(id -u),gid=$(id -g),iocharset=utf8"
    )
    if mounted is None:
        raise RuntimeError(
            f"Could not auto-mount //{target.host}/{target.share} on Linux. "
            f"Open it once in Ubuntu Files OR run: {mount_hint}"
        )

    report = probe_folder_access(mounted)
    if not report["readable"]:
        raise RuntimeError(report["error"] or f"Mounted share is not readable: {mounted}")
    return {
        "ok": True,
        "os": "Linux",
        "resolved_path": str(mounted),
        "access": report,
        "mount_hint": mount_hint,
    }


def fast_copy_file(
    src: Path,
    dst: Path,
    *,
    retries: int = 5,
    delay_seconds: float = 0.7,
) -> Path:
    """Copy a large video cleanly from a LAN share to local SSD using 4 MB chunks + atomic rename."""
    src_eff = win_long_path(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.parent / f".{dst.name}.copying"
    tmp_eff = win_long_path(tmp_dst)
    dst_eff = win_long_path(dst)

    last_exc: OSError | None = None
    for attempt in range(retries):
        try:
            with src_eff.open("rb") as f_in, tmp_eff.open("wb") as f_out:
                shutil.copyfileobj(f_in, f_out, length=_COPY_BUFFER_BYTES)
            os.replace(str(tmp_eff), str(dst_eff))
            return dst
        except (PermissionError, OSError) as exc:
            last_exc = exc
            try:
                tmp_eff.unlink(missing_ok=True)
            except OSError:
                pass
            if attempt < retries - 1:
                time.sleep(delay_seconds)
    if last_exc is not None:
        raise last_exc
    return dst


class SeenFilesCache:
    """Persistent fast fingerprint cache so `copy`/`direct` modes never re-read LAN videos.

    Stores `{resolved_path: [size_bytes, mtime_ns]}` in JSON so unchanged files on an Office
    Common Share are skipped in 0.1 ms with ZERO network traffic across watcher restarts.
    """

    def __init__(self, cache_file: Path, *, max_entries: int = 20000) -> None:
        self.cache_file = cache_file
        self.max_entries = max_entries
        self._data: dict[str, list[int]] = {}
        self._load()

    def _load(self) -> None:
        if not self.cache_file.is_file():
            return
        try:
            raw = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = {
                    str(k): [int(v[0]), int(v[1])]
                    for k, v in raw.items()
                    if isinstance(v, list) and len(v) == 2
                }
        except (OSError, ValueError, TypeError):
            self._data = {}

    def _save(self) -> None:
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            if len(self._data) > self.max_entries:
                # Keep newest entries by dropping oldest inserted keys
                keys = list(self._data.keys())[-self.max_entries :]
                self._data = {k: self._data[k] for k in keys}
            tmp = self.cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data), encoding="utf-8")
            os.replace(str(tmp), str(self.cache_file))
        except OSError as exc:
            logger.warning("seen_cache_save_failed", error=str(exc))

    def is_seen(self, path: Path) -> bool:
        try:
            st = win_long_path(path).stat()
        except OSError:
            return False
        rec = self._data.get(str(path))
        return rec is not None and rec[0] == st.st_size and rec[1] == st.st_mtime_ns

    def mark_seen(self, path: Path) -> None:
        try:
            st = win_long_path(path).stat()
        except OSError:
            return
        self._data[str(path)] = [st.st_size, st.st_mtime_ns]
        self._save()
