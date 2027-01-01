param([Parameter(Mandatory)][string]$Destination)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$llvm = 'C:\Program Files\LLVM\bin'
$python = 'C:\Program Files\Python313'
[void][IO.Directory]::CreateDirectory($Destination)
Push-Location -LiteralPath $Destination
try {
    & "$llvm\llvm-rc.exe" /fo LabMCP.res "$PSScriptRoot\LabMCP.rc"
    & "$llvm\clang-cl.exe" /nologo /O2 /W3 /MT /Brepro -fuse-ld=lld "/I$python\include" /FeLabMCP.Server.exe "$PSScriptRoot\LabMCP.c" LabMCP.res /link /subsystem:windows "/libpath:$python\libs" /delayload:python313.dll delayimp.lib shell32.lib python313.lib
    & "$llvm\llvm-rc.exe" /d SHARED /fo Shared.res "$PSScriptRoot\LabMCP.rc"
    & "$llvm\clang-cl.exe" /nologo /O2 /W3 /MT /Brepro -fuse-ld=lld "/I$python\include" /DSHARED /FeLabMCP.Shared.exe "$PSScriptRoot\LabMCP.c" Shared.res /link /subsystem:windows "/libpath:$python\libs" /delayload:python313.dll delayimp.lib shell32.lib python313.lib
    & "$llvm\llvm-rc.exe" /d LINKHOST /fo Link.res "$PSScriptRoot\LabMCP.rc"
    & "$llvm\clang-cl.exe" /nologo /O2 /W3 /MT /Brepro -fuse-ld=lld /FeLabMCP.Link.exe "$PSScriptRoot\Link.c" Link.res /link /subsystem:windows shell32.lib
} finally {
    Pop-Location
}
