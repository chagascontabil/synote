# Synote

Captura, guarda e confere documentos fiscais eletrônicos para escritórios de contabilidade.
Criado por Hesley.

* Busca automática na SEFAZ de NF-e, CT-e e NFS-e recebidas, com manifestação do destinatário.
* Notas emitidas por autXML, portal da SVRS com o A1 da empresa (SE e demais estados atendidos), serviços estaduais (SC, SP), programa de envio e upload — veja [docs/captura.md](docs/captura.md).
* Cofre de XML com filtros, download em lote (XML, PDF, Excel), situação na SEFAZ e eventos.
* Controle de certificados A1 com aviso de vencimento.
* Compara SPED (EFD ICMS/IPI e Contribuições) na web e em programa para Windows.
* Integração com o Domínio (API da Thomson Reuters ou pasta de importação) e API própria.
* Painel de captura: situação de cada empresa, resposta da SEFAZ e histórico das consultas.
* Fechamento mensal com pendências por empresa e pacote do mês (XML + planilha).
* Relatórios por CFOP, UF, fornecedor, imposto, produto (NCM) e numeração faltante, com Excel.
* Fornecedores e clientes com consulta do cadastro do CNPJ; links com validade para o cliente baixar as notas.
* Central de downloads e histórico de importações; conferência de notas.
* Perfis de acesso: Principal, Administrador, Gerente, Equipe, Consulta e Cliente.
* Vários escritórios na mesma instalação, isolados entre si, com painel de administração (`/admin`).

Apresentação e demonstração navegável: https://chagascontabil.github.io/synote/

## Rodar no computador (desenvolvimento)

Requer Python 3.11.

```powershell
python -m venv "$env:LOCALAPPDATA\Synote\venv"
```

```powershell
& "$env:LOCALAPPDATA\Synote\venv\Scripts\pip" install -r requirements.txt
```

```powershell
& "$env:LOCALAPPDATA\Synote\venv\Scripts\python" -m synote web
```

Abra http://127.0.0.1:8000 e cadastre o escritório. O banco (SQLite) e os segredos ficam
em `%LOCALAPPDATA%\Synote`, nunca na pasta do código.

**Demonstração sem SEFAZ** (dados fictícios, banco separado):

```powershell
& "$env:LOCALAPPDATA\Synote\venv\Scripts\python" scripts\demo.py
```

**Primeiro escritório pela linha de comando** (gera uma senha provisória, trocada no primeiro acesso):

```powershell
& "$env:LOCALAPPDATA\Synote\venv\Scripts\python" -m synote criar-escritorio --nome "Meu Escritório" --responsavel "Nome" --email voce@exemplo.com.br --dono-do-sistema --senha-provisoria
```

**Site de apresentação** (página estática + demonstração com dados fictícios, publicada no GitHub Pages):

```powershell
& "$env:LOCALAPPDATA\Synote\venv\Scripts\python" scripts\site.py saida-do-site
```

**Testes:**

```powershell
& "$env:LOCALAPPDATA\Synote\venv\Scripts\python" -m pytest tests -q
```

## Produção

O caminho recomendado é um servidor Linux no Brasil com Docker: PostgreSQL, a aplicação e
HTTPS automático. O passo a passo, o backup e a troca de chaves estão em
[docs/implantacao.md](docs/implantacao.md).

## Organização do código

| Pasta | Conteúdo |
|---|---|
| `synote/fiscal` | Web services da SEFAZ, leitura de XML e SPED, certificado, simulador |
| `synote/services` | Regras: captura, saídas, ingestão, exportação, SPED, PDF, Domínio, usuários |
| `synote/security` | Senhas, sessões, cifragem dos certificados, verificação em duas etapas |
| `synote/web` | Telas (FastAPI + Jinja2), CSS e JavaScript |
| `synote/api` | API para integrações (`/api/v1`, chave no cabeçalho `X-API-Key`) |
| `synote/worker.py` | Tarefas em segundo plano (buscas, envios, manutenção) |
| `agente` | Programa de envio automático instalado no computador do emissor |
| `desktop` | Compara SPED para Windows |
| `site`, `scripts/site.py` | Página de apresentação e gerador da demonstração estática |
| `tests` | Testes automáticos |

## Segurança

* Senhas com Argon2id, bloqueio por tentativas, verificação em duas etapas (TOTP).
* Certificados A1 e senhas cifrados com AES-256-GCM; a chave mestra fica fora do banco.
* Cada consulta é restrita ao escritório e às empresas permitidas ao usuário.
* Proteção contra CSRF, política de conteúdo restrita (sem scripts externos) e trilha de auditoria.
* Chaves de API com escopo: a do programa de envio só envia e fica presa a uma empresa.
* Limite de tamanho por rota, contado nos bytes recebidos; XML enviado por arquivo é validado antes de entrar no cofre.
* Nenhum segredo, certificado ou banco de dados deve ser gravado na pasta do código.
