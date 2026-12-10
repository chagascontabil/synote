# Implantação em produção

## O que é preciso ter

| Item | Para quê | Observação |
|---|---|---|
| Servidor Linux no Brasil (2 vCPU, 4 GB, 80 GB SSD) com IP fixo | Rodar o sistema | A SEFAZ bloqueia faixas de IP estrangeiras; escolha um datacenter brasileiro. |
| Domínio (ex.: `synote.seuescritorio.com.br`) | Endereço e HTTPS | Aponte um registro A para o IP do servidor. O certificado HTTPS é emitido sozinho. |
| Certificado A1 (e-CNPJ) de cada empresa | Buscar as notas | Arquivo `.pfx` + senha. O A3 (cartão/token) não funciona em servidor. |
| Certificado A1 do escritório | autXML e SEF/SC | Mesmo cadastro das demais empresas. |
| Conta de e-mail SMTP | Redefinição de senha e alertas | Opcional. |
| Credenciais da API Domínio (Thomson Reuters) | Envio direto ao Domínio | Opcional: sem elas, use a pasta de importação. |
| Local de backup fora do servidor | Recuperação | Outro provedor ou disco do escritório. |

## Instalação automática (recomendado)

Em um servidor Ubuntu 22.04 ou 24.04 novo, com o domínio já apontando para o IP dele,
entre como root e rode:

```
curl -fsSL https://raw.githubusercontent.com/chagascontabil/synote/main/scripts/instalar_servidor.sh -o instalar.sh
bash instalar.sh synote.seudominio.com.br voce@exemplo.com.br "Nome do Escritório" "Seu Nome"
```

O instalador põe o Docker, baixa o Synote em `/opt/synote`, gera as chaves e o `.env`,
fecha o firewall (só 22, 80 e 443), sobe o sistema com HTTPS, cria o primeiro escritório
com senha provisória (mostrada no fim) e agenda o backup diário do banco. Ao terminar,
guarde uma cópia de `/opt/synote/.env` fora do servidor.

## Subir manualmente

1. Instale o Docker no servidor e copie a pasta do Synote para ele.
2. `cp .env.example .env` e preencha. Gere as duas chaves com
   `docker compose run --rm app python -m synote gerar-chave` (uma execução para cada).
3. `docker compose up -d --build`
4. Abra `https://seu-domínio/primeiro-acesso`. O código de instalação pedido na tela é
   gravado no arquivo `/dados/codigo-instalacao.txt`
   (`docker compose exec app cat /dados/codigo-instalacao.txt`).
5. Entre, envie os certificados e confira em Captura se a busca automática ficou "Em dia".

Quem cria o primeiro escritório é o administrador da instalação: ele enxerga o menu
**Administração** (`/admin`), onde cadastra os demais escritórios, define plano e limites,
suspende ou reativa e gera o link de senha do responsável. Cada escritório só vê os
próprios dados; o painel de administração mostra apenas números de uso.

Libere no firewall apenas as portas 80 e 443 (e o SSH restrito ao seu IP).

## Compara SPED para Windows

O programa fica em `dist/SynoteComparaSPED.exe` e é oferecido para download na tela
Compara SPED. Para gerar de novo (em um Windows com Python 3.11):
`powershell -ExecutionPolicy Bypass -File desktop\compara_sped\construir.ps1 -ArquivoUnico`.
Com o Inno Setup instalado, o mesmo comando gera também o instalador. O executável não
tem assinatura digital: o Windows pode pedir confirmação na primeira execução.

## Backup

São três coisas, e as três são necessárias para restaurar:

1. **Banco de dados** — todos os dias:
   `docker compose exec -T db pg_dump -U synote -Fc synote > synote-AAAA-MM-DD.dump`
2. **Volume `dados`** — token do Domínio e arquivos auxiliares.
3. **O arquivo `.env`** — contém a `SYNOTE_MASTER_KEY`. Sem ela, os certificados guardados
   no banco não podem ser abertos. Guarde uma cópia em local separado do backup do banco.

Teste a restauração em outra máquina ao menos uma vez:
`pg_restore -U synote -d synote --clean synote-AAAA-MM-DD.dump`.

## Atualizar

`git pull` (ou copie a nova versão) e `docker compose up -d --build`. As tabelas novas são
criadas na subida. Faça o backup do banco antes.

## Trocar a chave mestra

1. Gere uma chave nova.
2. No `.env`: mova a atual para `SYNOTE_MASTER_KEYS_ANTIGAS` (`{"k1": "<chave atual>"}`),
   ponha a nova em `SYNOTE_MASTER_KEY` e mude `SYNOTE_MASTER_KEY_ID` para `k2`.
3. Reinicie. O que for gravado dali em diante usa a chave nova; o que já existe continua
   legível pela antiga. Só remova a antiga depois de reenviar os certificados.

## Várias instâncias

O worker (buscas na SEFAZ) roda junto com a aplicação. Se um dia houver mais de uma
instância web, deixe o worker em apenas uma: `SYNOTE_WORKER_EMBUTIDO=false` nas demais, ou
um serviço à parte com `python -m synote worker`.

## Instalação no próprio escritório (sem nuvem)

Funciona em um computador Windows ou Linux sempre ligado: instale o Python 3.11, o
PostgreSQL e rode `python -m synote web --host 0.0.0.0`. Para acesso de fora do escritório,
use o mesmo esquema de HTTPS (Caddy) — nunca exponha a porta 8000 diretamente na internet.

## Antes de vender para outros escritórios

* Valide em homologação (`SYNOTE_SEFAZ_AMBIENTE=2`) e depois em produção com um
  certificado real: distribuição de NF-e e CT-e, manifestação, NFS-e e os canais
  estaduais de SC e SP ([captura.md](captura.md)).
* Valide a integração com a API do Domínio com credenciais reais.
* Tenha termos de uso, política de privacidade e contrato de operador de dados (LGPD):
  o sistema guarda certificados digitais e documentos fiscais de terceiros.
* Ligue a verificação em duas etapas para todos: Configurações → Escritório → "Exigir de todos".
* Para o programa de envio, crie uma chave de API por cliente, com a permissão "Envio de XML" e a empresa dele.
