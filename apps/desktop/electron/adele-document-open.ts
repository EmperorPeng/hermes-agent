import { execFile } from 'node:child_process'
import path from 'node:path'
import { promisify } from 'node:util'
import type { Target } from './adele-fleet-status'

const exec = promisify(execFile)
const system = path.join(process.env.SystemRoot || 'C:\\Windows', process.arch === 'ia32' ? 'Sysnative' : 'System32')
const reserved = /^(?:con|prn|aux|nul|conin\$|conout\$|com[1-9¹²³]|lpt[1-9¹²³]) *(?:\.|$)/i
function safePart(s: string) {
  return s.length > 0 && !/[<>:"/\\|?*\p{C}]/u.test(s) && !/[. ]$/.test(s) && !reserved.test(s)
}

// Use the selected distro's own mount table in both directions. A WSL-only volume or
// a network share cannot provide the native local-volume guarantees used by the opener.
export async function documentWindowsPath(target: Target, uri: string): Promise<string | null> {
  if (!uri.startsWith('file:///') || /[?#]/.test(uri)) { return null }
  try {
    const parts = uri.slice('file:///'.length).split('/').map(decodeURIComponent)
    if (!parts.every(safePart) || !/\.docx$/i.test(parts[parts.length - 1])) { return null }
    const linux = '/' + parts.join('/')
    const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => key.toUpperCase() !== 'WSLENV'))
    async function convert(flag: '-u' | '-w', file: string) {
      const { stdout } = await exec(path.join(system, 'wsl.exe'), ['--distribution', target.distro, '--user', target.user,
        '--cd', '/', '--exec', '/usr/bin/wslpath', '-a', flag, file], { encoding: 'utf8', windowsHide: true, timeout: 8000, maxBuffer: 65536, env })
      return stdout.replace(/\r?\n$/, '')
    }
    const native = await convert('-w', linux)
    if (!/^[A-Za-z]:\\/.test(native) || !native.slice(3).split('\\').every(safePart) ||
        !/\.docx$/i.test(native) || path.win32.normalize(native) !== native) { return null }
    return await convert('-u', native) === linux ? native : null
  } catch { return null }
}

// The fixed script takes only base64 JSON on stdin. Pin each directory against
// renames and reparse-point changes, then deny writes/deletes on the DOCX until
// the registered Windows open verb returns. Never pass a filename as shell code.
const broker = `
$ErrorActionPreference = 'Stop'
$request = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::In.ReadToEnd())) | ConvertFrom-Json
$held = [Collections.Generic.List[System.IDisposable]]::new()
$result = 'unavailable'
try {
  Add-Type -TypeDefinition @'
using System;
using Microsoft.Win32.SafeHandles;
using System.Runtime.InteropServices;
public static class AdeleDocumentHandle {
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true, ExactSpelling=true)]
    public static extern SafeFileHandle CreateFileW(string path, uint access, uint share,
        IntPtr security, uint creation, uint flags, IntPtr template);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true, ExactSpelling=true)]
    public static extern uint GetFinalPathNameByHandleW(SafeFileHandle handle, System.Text.StringBuilder path, uint capacity, uint flags);
}
'@
  $file = [string]$request.file
  $drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($file))
  if ($drive.DriveType -ne 'Fixed' -or $drive.DriveFormat -notin @('NTFS','ReFS')) {
    $result = 'unmapped'
  } else {
    $folders = [Collections.Generic.Stack[string]]::new()
    $dir = [IO.Directory]::GetParent($file)
    while ($dir -and $dir.Parent) { $folders.Push($dir.FullName); $dir = $dir.Parent }
    foreach ($folder in $folders) {
      # FILE_READ_ATTRIBUTES, FILE_SHARE_READ, OPEN_EXISTING,
      # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
      $handle = [AdeleDocumentHandle]::CreateFileW($folder,128,1,[IntPtr]::Zero,3,0x02200000,[IntPtr]::Zero)
      if ($handle.IsInvalid) { $handle.Dispose(); throw 'Directory unavailable' }
      $held.Add($handle)
      if ([IO.File]::GetAttributes($folder) -band [IO.FileAttributes]::ReparsePoint) {
        $result = 'unmapped'; throw 'Redirected directory'
      }
    }
    $leaf = [AdeleDocumentHandle]::CreateFileW($file,2147483648,1,[IntPtr]::Zero,3,0x00200000,[IntPtr]::Zero)
    if ($leaf.IsInvalid) { $leaf.Dispose(); throw 'File unavailable' }
    $held.Add($leaf)
    if ([IO.File]::GetAttributes($file) -band [IO.FileAttributes]::ReparsePoint) { $result = 'unmapped'; throw 'Redirected file' }
    $actual = [Text.StringBuilder]::new(32768)
    $length = [AdeleDocumentHandle]::GetFinalPathNameByHandleW($leaf,$actual,$actual.Capacity,0)
    $expected = [string]::Concat([char]92,[char]92,'?',[char]92,$file)
    if (!$length -or $length -ge $actual.Capacity -or ![string]::Equals($actual.ToString(),$expected,[StringComparison]::Ordinal)) {
      $result = 'unmapped'; throw 'Different native path'
    }
    $stream = [IO.FileStream]::new($leaf,[IO.FileAccess]::Read)
    $held.Add($stream)
    if ($stream.Length -gt 26214400) { $result = 'changed'; throw 'Size mismatch' }
    $hash = [Security.Cryptography.SHA256]::Create()
    $held.Add($hash)
    $digest = [BitConverter]::ToString($hash.ComputeHash($stream)).Replace('-','')
    if ($digest -ine [string]$request.sha256) { $result = 'changed' }
    else {
      $result = 'failed'
      $start = New-Object Diagnostics.ProcessStartInfo
      $start.FileName = $file
      $start.Verb = 'open'
      $start.UseShellExecute = $true
      $application = [Diagnostics.Process]::Start($start)
      if ($application) { $application.Dispose() }
      $result = 'handed_off'
    }
  }
} catch {} finally {
  for ($i=$held.Count-1; $i -ge 0; $i--) { $held[$i].Dispose() }
}
[Console]::Write($result)
`

export type OpenOutcome = 'handed_off' | 'unmapped' | 'changed' | 'unavailable' | 'failed' | 'unconfirmed'

export async function openSignedDocx(file: string, sha256: string): Promise<OpenOutcome> {
  return new Promise(resolve => {
    const child = execFile(path.join(system, 'WindowsPowerShell', 'v1.0', 'powershell.exe'),
      ['-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand', Buffer.from(broker, 'utf16le').toString('base64')],
      { encoding: 'utf8', windowsHide: true, timeout: 30000, maxBuffer: 8192 }, (error, stdout) => {
        const outcome = stdout.trim()
        resolve(!error && ['handed_off', 'unmapped', 'changed', 'unavailable', 'failed'].includes(outcome) ? outcome as OpenOutcome : 'unconfirmed')
      })
    child.stdin?.on('error', () => resolve('unconfirmed'))
    child.stdin?.end(Buffer.from(JSON.stringify({ file, sha256 }), 'utf8').toString('base64'))
  })
}
