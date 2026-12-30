# Build the Lambda ZIP and, with -Synth, the CloudFormation template.
#   .\scripts\build.ps1
#   .\scripts\build.ps1 -Synth
# Nothing here contacts AWS. The build downloads wheels from PyPI.
param([switch]$Synth)

$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) { throw 'Create .venv first; see README.md.' }

& $python (Join-Path $PSScriptRoot 'build_lambda.py')
if ($LASTEXITCODE -ne 0) { throw 'Build failed.' }

if ($Synth) {
    # app.py runs directly instead of through "cdk synth", because the CDK CLI
    # looks for AWS credentials and may use them to look up the account.
    $saved = @{ out = $env:CDK_OUTDIR; quiet = $env:JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION }
    try {
        $env:CDK_OUTDIR = Join-Path $root 'cdk.out'
        $env:JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION = '1'
        & $python (Join-Path $root 'app.py')
        if ($LASTEXITCODE -ne 0) { throw 'Synthesis failed.' }
        Write-Output "Template: $env:CDK_OUTDIR\LaasLocationService.template.json"
    }
    finally {
        $env:CDK_OUTDIR = $saved.out
        $env:JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION = $saved.quiet
    }
}
