$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$env:PYTHONUTF8 = '1'

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw 'Python не найден в PATH. Установите Python 3.10+ и включите Add Python to PATH.'
}

if (-not (Test-Path '.venv\Scripts\python.exe')) {
    Write-Host 'Создаю виртуальное окружение .venv...'
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Не удалось создать виртуальное окружение.' }
}

$py = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
Write-Host 'Проверяю зависимости приложения...'
& $py -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Не удалось установить зависимости приложения.' }

Write-Host ''
Write-Host 'SkyNet Review запущен: http://127.0.0.1:8000' -ForegroundColor Green
Write-Host 'Чтобы остановить сервер, нажмите Ctrl+C.'
& $py -m uvicorn --app-dir backend server:app --host 127.0.0.1 --port 8000
