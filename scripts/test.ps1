# Run the whole test suite. The groups are independent, so they run in parallel.
# Prints each group's result and exits nonzero if any group fails.
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root '.venv\Scripts\python.exe'
$groups = @(
    @('tests/test_model_normalization.py', 'tests/test_matching.py'),
    @('tests/test_repository.py', 'tests/test_resolver.py', 'tests/test_handler.py'),
    @('tests/test_local_http.py'),
    @('tests/test_address_v2.py'),
    @('tests/test_stack.py'),
    @('tests/test_package.py')
)

# A file missing from the list would silently never run, so check for that.
$listed = $groups | ForEach-Object { $_ } | Split-Path -Leaf | Sort-Object
$present = Get-ChildItem (Join-Path $root 'tests\test_*.py') | ForEach-Object Name | Sort-Object
if (Compare-Object $listed $present) { throw 'scripts/test.ps1 does not list every test file.' }

$results = $groups | ForEach-Object -Parallel {
    Set-Location $using:root
    $output = & $using:python -m pytest -v -p no:cacheprovider @_ 2>&1 | Out-String
    [pscustomobject]@{ Files = $_ -join ' '; ExitCode = $LASTEXITCODE; Output = $output }
}
foreach ($result in $results) { "=== $($result.Files)"; $result.Output; "exit code: $($result.ExitCode)" }
if ($results | Where-Object ExitCode -ne 0) { exit 1 }
