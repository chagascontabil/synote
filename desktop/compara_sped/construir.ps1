<#
.SYNOPSIS
    Gera o Synote Compara SPED para Windows.

.DESCRIPTION
    1. Empacota o programa com o PyInstaller em uma pasta (--onedir).
    2. Havendo Inno Setup (iscc) na máquina, gera o instalador a partir dessa pasta.
       Não havendo, gera também o executável único (--onefile), que já pode ser usado.
    3. Testa o executável em linha de comando com dados fictícios.
    4. Copia o resultado para a pasta dist do projeto, de onde o servidor o oferece para download.

    Os arquivos temporários ficam em %LOCALAPPDATA%\Synote\build, em uma pasta nova a cada execução.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File desktop\compara_sped\construir.ps1
#>
param(
    [string]$Python = (Join-Path $env:LOCALAPPDATA "Synote\venv\Scripts\python.exe"),
    [switch]$ArquivoUnico,   # gera o executável único mesmo quando há Inno Setup
    [switch]$SemTeste
)

$ErrorActionPreference = "Stop"
$Aqui = Split-Path -Parent $MyInvocation.MyCommand.Path
$Raiz = (Resolve-Path (Join-Path $Aqui "..\..")).Path
$Entrada = Join-Path $Aqui "compara_sped.py"
$Destino = Join-Path $Raiz "dist"
$Trabalho = Join-Path $env:LOCALAPPDATA ("Synote\build\compara-sped-" + (Get-Date -Format "yyyyMMdd-HHmmss"))
$Nome = "SynoteComparaSPED"

function Invoke-Programa {
    param([string]$Programa, [string[]]$Argumentos)
    & $Programa @Argumentos
    if ($LASTEXITCODE -ne 0) { throw "Falhou ($LASTEXITCODE): $Programa $($Argumentos -join ' ')" }
}

function Find-Iscc {
    $comando = Get-Command "iscc.exe" -ErrorAction SilentlyContinue
    if ($comando) { return $comando.Source }
    $bases = @(${env:ProgramFiles(x86)}, $env:ProgramFiles, (Join-Path $env:LOCALAPPDATA "Programs"))
    foreach ($base in $bases) {
        if (-not $base) { continue }
        $caminho = Join-Path $base "Inno Setup 6\ISCC.exe"
        if (Test-Path $caminho) { return $caminho }
    }
    return $null
}

function Test-PyInstaller {
    $ErrorActionPreference = "Continue"  # a mensagem de módulo ausente não é erro do roteiro
    & $Python -c "import PyInstaller" 2> $null | Out-Null
    return ($LASTEXITCODE -eq 0)
}

function Test-Executavel {
    # Roda o executável em linha de comando e confere o resultado com o esperado
    param([string]$Executavel, [string]$Amostra, [string]$Rotulo)
    $relatorio = Join-Path $Trabalho "teste-$Rotulo.xlsx"
    $json = Join-Path $Trabalho "teste-$Rotulo.json"
    $argumentos = @("--sped", (Join-Path $Amostra "sped.txt"), "--xml", (Join-Path $Amostra "xml.zip"),
                    "--saida", $relatorio, "--json", $json, "--processos", "3", "--quieto")
    $linha = ($argumentos | ForEach-Object { '"' + $_ + '"' }) -join " "
    $relogio = [System.Diagnostics.Stopwatch]::StartNew()
    $processo = Start-Process -FilePath $Executavel -ArgumentList $linha -Wait -PassThru
    $relogio.Stop()
    if ($processo.ExitCode -ne 0) { throw "O executável ($Rotulo) terminou com código $($processo.ExitCode)." }
    if (-not (Test-Path $relatorio)) { throw "O executável ($Rotulo) não gravou a planilha." }
    $obtido = Get-Content -Raw -Encoding UTF8 $json | ConvertFrom-Json
    $esperado = Get-Content -Raw -Encoding UTF8 (Join-Path $Amostra "esperado.json") | ConvertFrom-Json
    foreach ($campo in @("falta_no_sped", "falta_no_cofre", "valor_divergente", "imposto_divergente",
                         "cancelada_escriturada", "total_divergencias", "total_sped")) {
        if ($obtido.resumo.$campo -ne $esperado.$campo) {
            throw "Teste ($Rotulo): $campo = $($obtido.resumo.$campo), esperado $($esperado.$campo)."
        }
    }
    if ($obtido.leitura.arquivos -ne $esperado.arquivos -or $obtido.leitura.processos -ne 3) {
        throw "Teste ($Rotulo): leitura diferente do esperado."
    }
    $segundos = [math]::Round($relogio.Elapsed.TotalSeconds, 1)
    Write-Host ("  Teste ($Rotulo): {0} XML, {1} divergências, {2} processos, {3} s - certo." -f `
        $obtido.leitura.arquivos, $obtido.resumo.total_divergencias, $obtido.leitura.processos, $segundos)
}

# ---------- preparação ----------
if (-not (Test-Path $Python)) { throw "Python não encontrado em $Python (use -Python)." }
if (-not (Test-PyInstaller)) {
    Write-Host "Instalando o PyInstaller..."
    Invoke-Programa $Python @("-m", "pip", "install", "--quiet", "pyinstaller")
}
$Versao = (Select-String -Path $Entrada -Pattern '^VERSAO = "(.+?)"').Matches[0].Groups[1].Value
$partes = ($Versao.Split(".") + @("0", "0", "0", "0"))[0..3] -join ", "
New-Item -ItemType Directory -Force $Trabalho | Out-Null
New-Item -ItemType Directory -Force $Destino | Out-Null
Write-Host "Synote Compara SPED $Versao"
Write-Host "  Pasta de trabalho: $Trabalho"

$Icone = Join-Path $Aqui "synote.ico"
Invoke-Programa $Python @((Join-Path $Aqui "icone.py"), $Icone) | Out-Null

$InfoVersao = Join-Path $Trabalho "versao.txt"
@"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=($partes), prodvers=($partes), mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('041604B0', [
      StringStruct('CompanyName', 'Synote'),
      StringStruct('FileDescription', 'Synote Compara SPED'),
      StringStruct('FileVersion', '$Versao'),
      StringStruct('InternalName', '$Nome'),
      StringStruct('LegalCopyright', 'Hesley'),
      StringStruct('OriginalFilename', '$Nome.exe'),
      StringStruct('ProductName', 'Synote Compara SPED'),
      StringStruct('ProductVersion', '$Versao')])]),
    VarFileInfo([VarStruct('Translation', [1046, 1200])])
  ]
)
"@ | Set-Content -Encoding UTF8 $InfoVersao

# O programa só usa a leitura de SPED/XML e o Excel: o que é do servidor fica de fora
$Excluidos = @("PIL", "numpy", "pandas", "sqlalchemy", "alembic", "fastapi", "starlette", "pydantic", "uvicorn",
               "cryptography", "requests", "jinja2", "psycopg", "pytest", "fpdf", "IPython", "matplotlib")
$Comuns = @("-m", "PyInstaller", "--noconfirm", "--clean", "--log-level", "WARN", "--windowed",
            "--name", $Nome, "--icon", $Icone, "--version-file", $InfoVersao,
            "--paths", $Raiz, "--paths", $Aqui, "--add-data", "$Icone;.", "--specpath", $Trabalho)
foreach ($modulo in $Excluidos) { $Comuns += @("--exclude-module", $modulo) }

# ---------- pasta do programa (--onedir) ----------
Write-Host "Empacotando (pasta)..."
Invoke-Programa $Python ($Comuns + @("--onedir", "--distpath", (Join-Path $Trabalho "pasta"),
                                     "--workpath", (Join-Path $Trabalho "obj-pasta"), $Entrada))
$PastaApp = Join-Path $Trabalho "pasta\$Nome"
$ExePasta = Join-Path $PastaApp "$Nome.exe"
if (-not (Test-Path $ExePasta)) { throw "O PyInstaller não gerou $ExePasta." }

$Amostra = Join-Path $Trabalho "amostra"
if (-not $SemTeste) {
    Invoke-Programa $Python @((Join-Path $Aqui "gerar_amostra.py"), "--destino", $Amostra, "--notas", "3000",
                              "--formato", "zip") | Out-Null
    Test-Executavel $ExePasta $Amostra "pasta"
}

# ---------- instalador ou executável único ----------
$Gerados = @()
$Iscc = Find-Iscc
if ($Iscc) {
    Write-Host "Gerando o instalador (Inno Setup)..."
    $SaidaInstalador = Join-Path $Trabalho "instalador"
    Invoke-Programa $Iscc @("/Q", "/DVersao=$Versao", "/DOrigem=$PastaApp", "/DIcone=$Icone",
                            "/DSaida=$SaidaInstalador", (Join-Path $Aqui "$Nome.iss"))
    $Instalador = Join-Path $SaidaInstalador "$Nome-Instalador-$Versao.exe"
    Copy-Item -Force $Instalador $Destino
    $Gerados += (Join-Path $Destino (Split-Path -Leaf $Instalador))
} else {
    Write-Host "Inno Setup (iscc) não encontrado: o instalador não foi gerado. Veja o LEIAME.md."
}
if ($ArquivoUnico -or -not $Iscc) {
    Write-Host "Empacotando (executável único)..."
    Invoke-Programa $Python ($Comuns + @("--onefile", "--distpath", (Join-Path $Trabalho "unico"),
                                         "--workpath", (Join-Path $Trabalho "obj-unico"), $Entrada))
    $ExeUnico = Join-Path $Trabalho "unico\$Nome.exe"
    if (-not (Test-Path $ExeUnico)) { throw "O PyInstaller não gerou $ExeUnico." }
    if (-not $SemTeste) { Test-Executavel $ExeUnico $Amostra "unico" }
    Copy-Item -Force $ExeUnico $Destino
    $Gerados += (Join-Path $Destino "$Nome.exe")
}

Write-Host "Pronto:"
foreach ($arquivo in $Gerados) {
    Write-Host ("  {0}  ({1:N1} MB)" -f $arquivo, ((Get-Item $arquivo).Length / 1MB))
}
Write-Host "  Pasta do programa (para o instalador): $PastaApp"
