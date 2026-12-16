from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from typing import Callable


# Paths arrive over stdin as UTF-8 base64 so spaces, quotes, CJK, and other
# filename characters never become PowerShell source or command-line arguments.
_RESTORE_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
$result = 'error'
try {
    $encoded = [Console]::In.ReadToEnd()
    $target = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($encoded))
    $targetFull = [IO.Path]::GetFullPath($target)
    if (Test-Path -LiteralPath $targetFull) {
        $result = 'already_exists'
    } else {
        $shell = New-Object -ComObject Shell.Application
        $bin = $shell.Namespace(10)
        if ($null -eq $bin) {
            $result = 'unavailable'
        } else {
            $matches = New-Object 'System.Collections.Generic.List[object]'
            foreach ($item in $bin.Items()) {
                try {
                    $deletedFrom = [string]$item.ExtendedProperty('System.Recycle.DeletedFrom')
                    if ([string]::IsNullOrWhiteSpace($deletedFrom)) { continue }
                    # The recycle-bin Shell namespace exposes the original
                    # display name; filesystem names may be internal $R names.
                    $originalName = [string]$item.Name
                    if ([string]::IsNullOrWhiteSpace($originalName)) { continue }
                    $candidate = Join-Path -Path $deletedFrom -ChildPath $originalName
                    if ([StringComparer]::OrdinalIgnoreCase.Equals(
                        [IO.Path]::GetFullPath($candidate), $targetFull)) {
                        $matches.Add($item)
                        if ($matches.Count -gt 1) { break }
                    }
                } catch {
                    continue
                }
            }
            if ($matches.Count -eq 0) {
                $result = 'not_found'
            } elseif ($matches.Count -gt 1) {
                $result = 'ambiguous'
            } else {
                $verbs = $matches[0].Verbs()
                $restoreVerb = $null
                for ($index = 0; $index -lt $verbs.Count; $index++) {
                    $verb = $verbs.Item($index)
                    $verbName = ([string]$verb.Name).Replace('&', '').Trim()
                    if ($verbName -match '^(Restore|还原|恢复)(\([A-Za-z]\))?(\.\.\.)?$') {
                        $restoreVerb = $verb
                        break
                    }
                }
                if ($null -eq $restoreVerb) {
                    $result = 'unavailable'
                } elseif (Test-Path -LiteralPath $targetFull) {
                    $result = 'already_exists'
                } else {
                    $restoreVerb.DoIt()
                    $deadline = [DateTime]::UtcNow.AddSeconds(5)
                    while ([DateTime]::UtcNow -lt $deadline -and
                           -not (Test-Path -LiteralPath $targetFull)) {
                        Start-Sleep -Milliseconds 100
                    }
                    if (Test-Path -LiteralPath $targetFull) {
                        $result = 'restored'
                    } else {
                        $result = 'started'
                    }
                }
            }
        }
    }
} catch {
    $result = 'error'
}
[Console]::Out.WriteLine((ConvertTo-Json -Compress -InputObject @{ status = $result }))
'''


def restore_from_recycle_bin(
    original_path: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    """Ask the Windows Shell to restore one exact original path from Recycle Bin.

    Returns a small status code; never reads file contents or changes a different
    destination. Multiple recycled copies of the same original path are refused.
    """
    if runner is None:
        runner = subprocess.run
    if os.name != 'nt':
        return 'unavailable'
    if not original_path or not os.path.isabs(original_path):
        return 'invalid_path'
    if os.path.lexists(original_path):
        return 'already_exists'

    powershell = shutil.which('powershell.exe') or shutil.which('powershell')
    if not powershell:
        return 'unavailable'

    encoded_command = base64.b64encode(_RESTORE_SCRIPT.encode('utf-16-le')).decode('ascii')
    encoded_path = base64.b64encode(original_path.encode('utf-8')).decode('ascii')
    command = [powershell, '-NoLogo', '-NoProfile', '-NonInteractive', '-STA',
               '-EncodedCommand', encoded_command]
    try:
        completed = runner(
            command,
            input=encoded_path,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=20,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except (OSError, subprocess.SubprocessError):
        return 'error'
    if completed.returncode != 0:
        return 'error'

    output = (completed.stdout or '').strip().splitlines()
    if not output:
        return 'error'
    try:
        result = json.loads(output[-1]).get('status')
    except (json.JSONDecodeError, AttributeError, TypeError):
        return 'error'
    return result if result in {
        'already_exists', 'ambiguous', 'error', 'invalid_path',
        'not_found', 'restored', 'started', 'unavailable',
    } else 'error'
