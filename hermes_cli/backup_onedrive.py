"""Publish a completed age archive to the Windows user's registered personal OneDrive."""

import base64
import ctypes
import os
import re
import subprocess
import tempfile
from pathlib import Path


# Run on Windows for both native and WSL callers. No plaintext, key material or caller-selected
# destination path crosses this boundary. PowerShell reads ciphertext from its binary stdin.
_PUBLISH = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
$pins = New-Object System.Collections.Stack
$partial = $null
try {
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;
public static class AdeleDirectory {
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern SafeFileHandle CreateFile(string name, uint access, uint share, IntPtr sa,
        uint creation, uint flags, IntPtr template);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern uint GetFinalPathNameByHandle(SafeFileHandle h, StringBuilder path, uint size, uint flags);
    public static SafeFileHandle Pin(string path, out string resolved) {
        // Holding the directory without FILE_SHARE_DELETE prevents a concurrent rename.
        var h = CreateFile(path, 0x80, 3, IntPtr.Zero, 3, 0x02000000, IntPtr.Zero);
        if (h.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
        try {
            var buf = new StringBuilder(32768);
            uint n = GetFinalPathNameByHandle(h, buf, (uint)buf.Capacity, 0);
            if (n == 0 || n >= buf.Capacity) throw new Win32Exception(Marshal.GetLastWin32Error());
            resolved = buf.ToString();
            return h;
        } catch { h.Dispose(); throw; }
    }
}
'@
    $accounts = Get-Item -LiteralPath 'HKCU:\Software\Microsoft\OneDrive\Accounts'
    function AccountPath($name) {
        $account = $accounts.OpenSubKey($name)
        try { $raw = [string]$account.GetValue('UserFolder') } finally { if ($account) { $account.Dispose() } }
        if ($raw -notmatch '^[A-Za-z]:\\' -or -not [IO.Directory]::Exists($raw)) {
            throw 'A registered OneDrive account has no available local sync folder.'
        }
        $full = [IO.Path]::GetFullPath($raw).TrimEnd('\')
        if ($full.Length -le 3) { throw 'A drive root cannot be used as a sync folder.' }
        return $full
    }
    function PinPath($path) {
        $resolved = ''
        $pin = [AdeleDirectory]::Pin($path, [ref]$resolved)
        $pins.Push($pin)
        if (-not $resolved.StartsWith('\\?\', [StringComparison]::Ordinal)) {
            throw 'Cannot establish the Windows sync-folder location.'
        }
        return $resolved.Substring(4).TrimEnd('\')
    }
    $root = AccountPath 'Personal'
    $chain = New-Object System.Collections.Stack
    for ($dir = [IO.DirectoryInfo]::new($root); $dir.Parent; $dir = $dir.Parent) { $chain.Push($dir.FullName) }
    while ($chain.Count) {
        $path = $chain.Pop()
        if ((PinPath $path) -ine $path) { throw 'The personal OneDrive path is redirected.' }
    }
    $syncRoots = @($root)
    foreach ($name in $accounts.GetSubKeyNames()) {
        if ($name -notmatch '^Business') { continue }
        $business = PinPath (AccountPath $name)
        $syncRoots += $business
        if ($root -ieq $business -or $root.StartsWith($business + '\', [StringComparison]::OrdinalIgnoreCase) -or
            $business.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase)) {
            throw 'The personal and business OneDrive sync folders overlap.'
        }
    }
    if ('__MODE__' -eq 'check') {
        $scratch = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__SCRATCH__'))
        if ($scratch) {
            $scratch = PinPath $scratch
            if ($scratch -notmatch '^[A-Za-z]:\\') { throw 'Local Windows temporary storage is required.' }
            foreach ($sync in $syncRoots) {
                if ($scratch -ieq $sync -or $scratch.StartsWith($sync + '\', [StringComparison]::OrdinalIgnoreCase)) {
                    throw 'Temporary storage is inside a OneDrive sync folder.'
                }
            }
        }
        [Console]::WriteLine($root)
        return
    }
    if ($root -ine [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__EXPECTED__'))) {
        throw 'The registered personal OneDrive folder changed during backup.'
    }
    $destination = [IO.Path]::Combine($root, '__FILENAME__')
    $candidate = [IO.Path]::Combine($root, '.adele-' + [Guid]::NewGuid().ToString('N') + '.partial')
    $file = [IO.File]::Open($candidate, 'CreateNew', 'Write', 'None')
    $partial = $candidate
    try {
        [Console]::OpenStandardInput().CopyTo($file)
        if ($file.Length -ne [long]__SIZE__) { throw 'Incomplete ciphertext transfer.' }
        $file.Flush($true)
    } finally { $file.Dispose() }
    if ((AccountPath 'Personal') -ine $root) { throw 'OneDrive account changed before publication.' }
    [IO.File]::Move($partial, $destination)
    $partial = $null
    [Console]::WriteLine($destination)
} catch {
    [Console]::Error.WriteLine('Personal OneDrive backup failed: ' + $_.Exception.Message)
    exit 1
} finally {
    if ($partial) { [IO.File]::Delete($partial) }
    while ($pins.Count) { $pins.Pop().Dispose() }
}
"""


def _windows_powershell() -> Path:
    if os.name == "nt":
        directory = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetWindowsDirectoryW(directory, len(directory))
        if not 0 < size < len(directory):
            raise OSError("Cannot locate the Windows system directory.")
        windows = Path(directory.value)
    else:
        from hermes_constants import is_wsl
        if not is_wsl():
            raise OSError("Personal OneDrive backup requires Windows or WSL with Windows interop.")
        windows = Path("/mnt/c/Windows")
    for system in ("Sysnative", "System32"):
        shell = windows / system / "WindowsPowerShell/v1.0/powershell.exe"
        if shell.is_file():
            return shell
    raise OSError("Cannot find Windows PowerShell for the personal OneDrive sync client.")


def _invoke(script, source) -> str:
    command = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    result = subprocess.run([str(_windows_powershell()), "-NoLogo", "-NoProfile", "-NonInteractive",
                             "-EncodedCommand", command], stdin=source, stdout=subprocess.PIPE)
    if result.returncode:
        raise OSError("Windows could not confirm the personal OneDrive destination.")
    location = result.stdout.decode("utf-8-sig").strip()
    if not re.fullmatch(r"[A-Za-z]:\\[^\r\n]+", location):
        raise OSError("Windows returned no confirmed personal OneDrive path.")
    return location


def personal_backup_scratch() -> tuple[Path, str]:
    """Resolve the account before reading profile data and keep SQLite staging away from the sync root."""
    if os.name == "nt":
        scratch = Path(tempfile.gettempdir()).resolve(strict=True)
        encoded = base64.b64encode(str(scratch).encode("utf-8")).decode("ascii")
    else:
        from hermes_constants import is_wsl
        if not is_wsl():
            raise OSError("Personal OneDrive backup requires Windows or WSL.")
        scratch = Path("/tmp").resolve(strict=True)
        device = scratch.stat().st_dev
        number = f"{os.major(device)}:{os.minor(device)}"
        mounts = Path("/proc/self/mountinfo").read_text().splitlines()
        if not any(line.split()[2] == number and line.split(" - ")[1].split()[0] in {"ext4", "tmpfs"}
                   for line in mounts):
            raise OSError("WSL requires /tmp on a local ext4 or tmpfs filesystem for this backup.")
        encoded = ""
    script = _PUBLISH.replace("__MODE__", "check").replace("__SCRATCH__", encoded).replace("__SIZE__", "0")
    return scratch, _invoke(script, subprocess.DEVNULL)


def publish_personal_backup(archive: Path, expected_root: str) -> str:
    if not re.fullmatch(r"hermes-selected-[a-z0-9+\-]+\.zip\.age", archive.name, re.ASCII):
        raise ValueError("Expected a generated encrypted archive filename.")
    with archive.open("rb") as ciphertext:
        if ciphertext.readline(64) != b"age-encryption.org/v1\n":
            raise ValueError("Expected a binary age archive.")
        ciphertext.seek(0)
        size = os.fstat(ciphertext.fileno()).st_size
        root = base64.b64encode(expected_root.encode("utf-8")).decode("ascii")
        script = (_PUBLISH.replace("__MODE__", "publish").replace("__EXPECTED__", root)
                  .replace("__FILENAME__", archive.name).replace("__SIZE__", str(size)))
        return _invoke(script, ciphertext)
