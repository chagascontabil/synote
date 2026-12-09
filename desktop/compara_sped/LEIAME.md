# Synote Compara SPED (programa para Windows)

Confronta um arquivo SPED (EFD ICMS/IPI ou EFD-Contribuições) com os XML que estão no
computador do usuário. Usa o mesmo motor do Compara SPED do servidor
(`synote/fiscal/confronto.py`); só muda a origem das notas: em vez do cofre, pastas, arquivos
`.xml` e `.zip` (inclusive ZIP dentro de ZIP, lido sem extrair para o disco).

Criado por Hesley.

## Uso

Abra o programa, escolha o arquivo do SPED, adicione as pastas ou os ZIP com os XML e clique em
**Comparar**. O resultado pode ser filtrado, ordenado, pesquisado e salvo em Excel (mesma
planilha do servidor). As últimas pastas usadas ficam em `%LOCALAPPDATA%\Synote\compara_sped.json`.

Linha de comando (mesmo executável):

```
SynoteComparaSPED.exe --sped efd.txt --xml C:\notas notas.zip --saida relatorio.xlsx --json resultado.json
```

| Opção | Para quê |
| --- | --- |
| `--sped ARQUIVO` | arquivo do SPED (.txt) |
| `--xml FONTE [FONTE ...]` | pastas (com subpastas), `.zip` ou `.xml` |
| `--saida XLSX` | grava a planilha |
| `--json ARQUIVO` | grava resumo, leitura e divergências em JSON |
| `--tolerancia 0.02` | diferença de valor aceita, em reais |
| `--processos N` | processos de leitura (padrão: automático) |
| `--quieto` | não mostra o resumo na tela |

Código de saída: `0` comparação feita, `1` SPED inválido ou arquivo ilegível, `2` argumentos errados.
Como o executável é de janela, o `cmd` e o PowerShell não esperam por ele: em roteiros use
`start /wait SynoteComparaSPED.exe ...` ou `Start-Process -Wait`.

Direto do código-fonte: `python desktop\compara_sped\compara_sped.py [opções]`.

## Como as notas são lidas

- O papel do contribuinte vem do CNPJ do SPED: emitente (saída, ou entrada quando `tpNF` = 0),
  destinatário ou tomador (entrada). O CNPJ idêntico tem preferência. Mesma raiz de CNPJ: na
  EFD-Contribuições vale sempre; na EFD ICMS/IPI, se há XML do CNPJ exato, os de outros
  estabelecimentos são desconsiderados (com aviso); se não há, todos os de mesma raiz são considerados.
- XML repetido da mesma chave: fica o completo no lugar do resumo e o que tem protocolo.
- Cancelamento: eventos 110111/110112 (e o `CFeCanc`) encontrados nas fontes, ou protocolo com
  `cStat` de cancelamento/denegação.
- XML ilegível não interrompe: é contado e listado em "Ver arquivos".
- Limites: XML até 10 MB; ZIP interno até 300 MB e 3 níveis de ZIP dentro de ZIP; 4 GB
  descompactados por ZIP interno; 2 milhões de arquivos por ZIP.

## Gerar o executável e o instalador

```
powershell -ExecutionPolicy Bypass -File desktop\compara_sped\construir.ps1
```

O roteiro instala o PyInstaller no ambiente (se faltar), empacota o programa em uma pasta, testa
o executável com dados fictícios e copia o resultado para `dist\` do projeto — de onde o servidor
o oferece para download na tela do Compara SPED.

- **Com Inno Setup 6.3+ instalado** (`iscc` no PATH ou na pasta padrão): gera
  `dist\SynoteComparaSPED-Instalador-<versão>.exe` a partir de `SynoteComparaSPED.iss`.
  O instalador não pede senha de administrador.
- **Sem Inno Setup**: gera `dist\SynoteComparaSPED.exe`, executável único que funciona sem instalar.

Para gerar o instalador depois, instale o Inno Setup (https://jrsoftware.org/isinfo.php) e rode o
`construir.ps1` de novo. À mão, com a pasta do programa já gerada:

```
iscc /DOrigem="<pasta de trabalho>\pasta\SynoteComparaSPED" /DSaida="<destino>" desktop\compara_sped\SynoteComparaSPED.iss
```

Opções do roteiro: `-ArquivoUnico` (gera o executável único mesmo com Inno Setup), `-SemTeste`,
`-Python <caminho>`. A versão vem de `VERSAO` em `compara_sped.py`.

## Arquivos

| Arquivo | Conteúdo |
| --- | --- |
| `compara_sped.py` | entrada do programa e linha de comando |
| `janela.py` | interface (tkinter) |
| `icone.py` / `synote.ico` | gerador do ícone e o ícone |
| `gerar_amostra.py` | SPED e XML fictícios para teste e medição de tempo |
| `construir.ps1` / `SynoteComparaSPED.iss` | empacotamento e instalador |
