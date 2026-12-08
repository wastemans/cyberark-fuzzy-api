"""SSH and SCP connection handling."""

import os
import subprocess
import shutil
import tempfile
from contextlib import contextmanager
from typing import Iterator, Optional, Tuple
from pathlib import Path

from rich.console import Console

from .config import Config
from .accounts import Account

console = Console()

# Alias used in the temp ssh_config (argv host must not contain $ / @ metacharacters).
PSM_HOST_ALIAS = "cyberark-psm"


def build_psm_user(ca_username: str, vault_username: str, address: str) -> str:
    """CyberArk PSM User value: ca_user@vault_user@target_address."""
    return f"{ca_username}@{vault_username}@{address}"


def _ssh_config_path(path: str) -> str:
    """Quote a filesystem path for ssh_config (spaces in OneDrive paths, etc.)."""
    # ssh_config: only " needs escaping inside double quotes; \ is otherwise literal.
    return '"' + path.replace('"', '\\"') + '"'


def path_for_ssh_client(path: str, ssh_bin: str) -> str:
    """
    Convert a local path for the SSH/SCP client in use.

    Windows ssh.exe under WSL needs C:/... (or \\\\wsl$\\...) not bare Linux paths.
    Forward slashes are accepted by Windows and avoid ssh_config \\ ambiguity.
    """
    if not ssh_bin.lower().endswith(".exe"):
        return path
    s = str(Path(path).resolve())
    # /mnt/<drive>/rest -> <DRIVE>:/rest
    if len(s) >= 7 and s.startswith("/mnt/") and s[5].isalpha() and s[6] == "/":
        return f"{s[5].upper()}:/{s[7:]}"
    # Other Linux paths (e.g. /tmp): ask wslpath for a Windows form
    wslpath = shutil.which("wslpath")
    if wslpath:
        try:
            out = subprocess.run(
                [wslpath, "-w", s],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip().replace("\\", "/")
        except (OSError, subprocess.SubprocessError):
            pass
    return s


def _tmpdir_for_ssh_client(ssh_bin: str) -> Optional[str]:
    """Prefer a Windows-visible temp dir when the client is ssh.exe."""
    if not ssh_bin.lower().endswith(".exe"):
        return None
    try:
        out = subprocess.run(
            ["cmd.exe", "/c", "echo %TEMP%"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        win = ""
        for line in out.stdout.splitlines():
            line = line.strip()
            if len(line) >= 3 and line[1] == ":":
                win = line
                break
        if win:
            mnt = f"/mnt/{win[0].lower()}{win[2:].replace(chr(92), '/')}"
            if Path(mnt).is_dir():
                return mnt
    except (OSError, subprocess.SubprocessError):
        pass
    return None


@contextmanager
def psm_ssh_config(
    psm_user: str,
    psm_hostname: str,
    identity_file: Optional[str] = None,
    *,
    strict_host_key: str = "accept-new",
    tmpdir: Optional[str] = None,
) -> Iterator[Tuple[str, str]]:
    """
    Temp ssh_config with User/HostName so OpenSSH 9.6+ accepts $ in PSM usernames.

    Yields (config_path, host_alias). Caller runs: ssh -F config_path host_alias
    """
    lines = [
        f"Host {PSM_HOST_ALIAS}",
        f"  HostName {psm_hostname}",
        f"  User {psm_user}",
    ]
    if identity_file:
        lines.append(f"  IdentityFile {_ssh_config_path(identity_file)}")
        lines.append("  IdentitiesOnly yes")
    if strict_host_key:
        lines.append(f"  StrictHostKeyChecking {strict_host_key}")
    content = "\n".join(lines) + "\n"

    mkstemp_kw = {"prefix": "cys-ssh-", "suffix": ".config"}
    if tmpdir:
        mkstemp_kw["dir"] = tmpdir
    fd, path = tempfile.mkstemp(**mkstemp_kw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        yield path, PSM_HOST_ALIAS
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


class SSHManager:
    """Manages SSH and SCP connections through CyberArk PSM."""

    def __init__(self, config: Config):
        self.config = config
        self._ssh_path: Optional[str] = None
        self._scp_path: Optional[str] = None

    @property
    def ssh_path(self) -> str:
        """Get path to SSH executable."""
        if self._ssh_path:
            return self._ssh_path

        if self.config.ssh_bin:
            self._ssh_path = self.config.ssh_bin
            return self._ssh_path

        # Try to find ssh
        if os.name == "nt":
            # Windows - check common locations
            candidates = [
                shutil.which("ssh"),
                r"C:\Windows\System32\OpenSSH\ssh.exe",
                r"C:\Program Files\Git\usr\bin\ssh.exe",
            ]
            for candidate in candidates:
                if candidate and Path(candidate).exists():
                    self._ssh_path = candidate
                    return self._ssh_path
        else:
            self._ssh_path = shutil.which("ssh") or "ssh"

        return self._ssh_path or "ssh"

    @property
    def scp_path(self) -> str:
        """Get path to SCP executable."""
        if self._scp_path:
            return self._scp_path

        # Prefer scp next to a configured ssh_bin (e.g. Windows OpenSSH from WSL)
        if self.config.ssh_bin:
            sibling = Path(self.config.ssh_bin).with_name(
                "scp.exe" if self.config.ssh_bin.lower().endswith(".exe") else "scp"
            )
            if sibling.exists():
                self._scp_path = str(sibling)
                return self._scp_path

        if os.name == "nt":
            candidates = [
                shutil.which("scp"),
                r"C:\Windows\System32\OpenSSH\scp.exe",
                r"C:\Program Files\Git\usr\bin\scp.exe",
            ]
            for candidate in candidates:
                if candidate and Path(candidate).exists():
                    self._scp_path = candidate
                    return self._scp_path
        else:
            self._scp_path = shutil.which("scp") or "scp"

        return self._scp_path or "scp"

    def build_connection_string(self, account: Account) -> str:
        """
        Legacy display / docs form (not safe as ssh argv on OpenSSH 9.6+).

        Format: username@account_user@address@endpoint
        """
        return (
            f"{self.config.username}@{account.username}@"
            f"{account.address}@{self.config.endpoint}"
        )

    def psm_user(self, account: Account) -> str:
        return build_psm_user(
            self.config.username, account.username, account.address
        )

    def psm_hostname(self) -> str:
        return self.config.endpoint

    def connect(self, account: Account, use_key: bool = True) -> int:
        """
        SSH to an account via CyberArk PSM.

        Returns the exit code of the SSH process.
        """
        identity = None
        if use_key and Path(self.config.ssh_key_path).exists():
            identity = path_for_ssh_client(
                str(Path(self.config.ssh_key_path).resolve()), self.ssh_path
            )

        console.print(f"[cyan]Connecting to {account.username}@{account.address}...[/cyan]")

        with psm_ssh_config(
            self.psm_user(account),
            self.psm_hostname(),
            identity_file=identity,
            tmpdir=_tmpdir_for_ssh_client(self.ssh_path),
        ) as (cfg_path, alias):
            cmd = [
                self.ssh_path,
                "-F",
                path_for_ssh_client(cfg_path, self.ssh_path),
                alias,
            ]
            result = subprocess.run(cmd)
        return result.returncode

    def scp_send(
        self,
        account: Account,
        local_path: str,
        remote_path: str = "~/",
        use_key: bool = True,
    ) -> int:
        """
        SCP file to remote host via CyberArk PSM.

        Returns the exit code of the SCP process.
        """
        identity = None
        if use_key and Path(self.config.ssh_key_path).exists():
            identity = path_for_ssh_client(
                str(Path(self.config.ssh_key_path).resolve()), self.ssh_path
            )

        console.print(f"[cyan]Sending {local_path} to {account.address}:{remote_path}...[/cyan]")

        with psm_ssh_config(
            self.psm_user(account),
            self.psm_hostname(),
            identity_file=identity,
            tmpdir=_tmpdir_for_ssh_client(self.ssh_path),
        ) as (cfg_path, alias):
            send_local = path_for_ssh_client(local_path, self.scp_path)
            cmd = [
                self.scp_path,
                "-O",
                "-F",
                path_for_ssh_client(cfg_path, self.scp_path),
                send_local,
                f"{alias}:{remote_path}",
            ]
            result = subprocess.run(cmd)

        if result.returncode == 0:
            console.print("[green]Transfer complete[/green]")
        else:
            console.print(f"[red]Transfer failed (exit code: {result.returncode})[/red]")

        return result.returncode

    def scp_receive(
        self,
        account: Account,
        remote_path: str,
        local_path: str = "./",
        use_key: bool = True,
    ) -> int:
        """
        SCP file from remote host via CyberArk PSM.

        Returns the exit code of the SCP process.
        """
        identity = None
        if use_key and Path(self.config.ssh_key_path).exists():
            identity = path_for_ssh_client(
                str(Path(self.config.ssh_key_path).resolve()), self.ssh_path
            )

        console.print(f"[cyan]Receiving {remote_path} from {account.address}...[/cyan]")

        with psm_ssh_config(
            self.psm_user(account),
            self.psm_hostname(),
            identity_file=identity,
            tmpdir=_tmpdir_for_ssh_client(self.ssh_path),
        ) as (cfg_path, alias):
            recv_local = path_for_ssh_client(local_path, self.scp_path)
            cmd = [
                self.scp_path,
                "-O",
                "-F",
                path_for_ssh_client(cfg_path, self.scp_path),
                f"{alias}:{remote_path}",
                recv_local,
            ]
            result = subprocess.run(cmd)

        if result.returncode == 0:
            console.print(f"[green]Transfer complete: {local_path}[/green]")
        else:
            console.print(f"[red]Transfer failed (exit code: {result.returncode})[/red]")

        return result.returncode
