# Captura de documentos — o que é automático e por qual canal

Nenhum canal abaixo usa captcha. O Synote não acessa portais com "Não sou um robô": se
uma página passar a pedir verificação humana, o canal é suspenso e o usuário é avisado.

## Notas recebidas (entradas) — todos os estados

| Documento | Canal | Observações |
|---|---|---|
| NF-e | NFeDistribuicaoDFe (Ambiente Nacional) com o A1 da empresa | Resumo chega primeiro; a ciência (automática, se ligada) libera o XML completo. Janela de 90 dias. |
| CT-e | CTeDistribuicaoDFe com o A1 da empresa | Tomador, remetente, destinatário, expedidor, recebedor. |
| NFS-e | Ambiente de Dados Nacional (ADN) | Emitidas e recebidas. Municípios fora do padrão nacional: upload ou programa de envio. |

## Notas emitidas (saídas)

A regra da SEFAZ (NT 2014.002, v1.40 de 07/2026) é explícita: o serviço nacional **não
entrega a NF-e ao próprio emitente** (rejeição 641). Por isso a captura de saídas combina
canais:

| Canal | Estados | Documentos | Como ligar |
|---|---|---|---|
| **autXML** — o CNPJ do escritório informado no campo autXML do emissor | Todos | NF-e (55) | Cadastre o escritório como empresa, envie o A1 dele e marque "Esta empresa é o escritório contábil". As notas dos clientes chegam completas pela busca do escritório e vão para a empresa certa. Vale para notas emitidas depois de configurar o emissor. |
| **SEF/SC** — serviço de distribuição ao contabilista | SC | NF-e emitidas e recebidas, com eventos | Automático para empresas de SC quando o escritório está marcado e é o contabilista no cadastro da SEF/SC. Mês atual e dois anteriores. |
| **SEFAZ/SP** — serviços de apoio à escrituração da NFC-e | SP | NFC-e emitidas, com eventos | Automático para empresas de SP com A1 (e-CNPJ). Últimos 100 dias. |
| **SVRS** — localização por série + página "Download XML" do portal da SVRS | SE e demais UFs autorizadas pela SVRS (lista em `synote/fiscal/ufs.py`, `UFS_SVRS`) | NF-e (55) e NFC-e (65) emitidas | Automático para empresas dessas UFs com o A1 da própria empresa e uma nota-base por série. A localização por série encontra as chaves; cada chave é baixada na página do portal (`/NFESSL/DownloadXMLDFe` e `/NFCESSL/DownloadXMLDFe`) e só é gravada se o XML for da chave pedida e do CNPJ da empresa. Limites: `SYNOTE_SVRS_DOWNLOADS_POR_HORA` (padrão 60) por CNPJ, intervalo mínimo entre requisições (`SYNOTE_SVRS_INTERVALO_SEGUNDOS`), pausa de 6 h em 403/429/bloqueio e suspensão de 24 h, com aviso, se o portal pedir verificação humana. Desligue com `SYNOTE_SVRS_DOWNLOAD=false`. É uma página, não um web service documentado: pode mudar sem aviso. |
| **Programa de envio** (pasta do emissor) | Todos | Todos (NF-e, NFC-e, CT-e, MDF-e, CF-e, NFS-e) | Integrações → Programa de envio automático. |
| **Upload / API** | Todos | Todos | Notas → Enviar XML (aceita ZIP). |

Além do XML, o Synote **localiza** as notas emitidas para apontar o que falta:

* **Por série** — a partir de uma nota de cada série, consulta a situação das seguintes
  na SEFAZ da UF (NFeConsultaProtocolo). Mostra numeração, situação e cancelamentos.
  Depende de a SEFAZ da UF devolver a chave na consulta; alguns autorizadores deixaram
  de devolver em 2026 (relatos para GO e MG).
* **Por eventos** — manifestações do destinatário, CT-e, MDF-e e registros de passagem
  que chegam na distribuição revelam a chave da nota emitida.
* **Pelo SPED** — o Compara SPED aponta as notas escrituradas que não estão no cofre.

Cada nota localizada sem XML aparece como "Sem XML" e some da lista quando o arquivo
chega por qualquer canal.

## O que não tem canal automático oficial

* NFC-e emitidas fora de SP, SC e das UFs da SVRS: programa de envio ou upload.
* NF-e emitidas antes de configurar o autXML (fora de SC): programa de envio ou upload.
* CT-e e MDF-e de emissão própria: programa de envio ou upload.

Existe ainda a API paga "Consulta NF-e" do Serpro (modelo 55, por chave). Ela devolve os
dados em JSON, sem a assinatura do emitente; não é o XML original e por isso não foi
adotada como fonte do cofre.

## Outros estados

Levantamento feito para as saídas; nada nesta tabela está implementado.

| UF | Situação |
|---|---|
| RS | Serviço oficial de integração com empresas contábeis (`nfeIntegracaoContab`, NF-e e NFC-e, Boletim Técnico RS-2014/001). Exige e-CPF/e-CNPJ do contabilista e autorização eletrônica do cliente na SEFAZ-RS. Ainda não implementado. |
| SC | NFC-e: serviço oficial `nfceDownloadContab` (Boletim Técnico SC-2026/003), para o contabilista vinculado. Ainda não implementado (a NF-e de SC já entra pelo serviço de distribuição ao contabilista). |
| SE | Além da SVRS, há relato de terceiros de solicitação de XML na área logada da SEFAZ-SE, com liberação em até 15/30 dias. Não confirmado em fonte oficial. |
| Demais | Portais estaduais com login (gov.br, usuário e senha ou certificado), sem web service documentado. Fora do escopo automático. |

## A validar com certificado real antes de vender

Os clientes de SC e de SP foram escritos a partir dos manuais oficiais (Boletim Técnico
SC-2026/003 v2.02-1 e Nota Técnica SAE NFC-e v1.00) e testados com respostas simuladas.
O envelope SOAP é lido do WSDL do próprio serviço. Antes de anunciar esses dois canais,
rode uma captura real em cada um e confira o resultado.

O canal SVRS foi escrito a partir de páginas públicas do portal e de uma automação aberta
de terceiros; não foi testado com certificado real. Também não está confirmado que a
SVRS ainda devolve a chave na consulta de protocolo (rejeição 562) para Sergipe. Passo
manual antes de ligar em produção:

1. No navegador, com o A1 de um cliente de Sergipe instalado, abra
   `https://dfe-portal.svrs.rs.gov.br/NFESSL/DownloadXMLDFe` e confirme que a página abre
   **sem CAPTCHA, sem login gov.br e sem qualquer verificação humana**.
2. Informe a chave de uma NF-e emitida pelo cliente, clique em "Consultar" e depois em
   "Exportar": o arquivo deve ser o `procNFe` assinado, com o protocolo.
3. Repita com uma NFC-e em `/NFCESSL/DownloadXMLDFe`.
4. Confira se o "Exportar" é um formulário comum (o Synote não executa scripts da página).
   Se a página pedir verificação humana em qualquer passo, deixe `SYNOTE_SVRS_DOWNLOAD=false`.
