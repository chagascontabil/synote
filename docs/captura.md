# Captura de documentos — o que é automático e por qual canal

Todos os canais abaixo são oficiais e não usam captcha. O Synote não acessa portais
com "Não sou um robô".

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

* NFC-e emitidas fora de SP e SC: programa de envio ou upload.
* NF-e emitidas antes de configurar o autXML (fora de SC): programa de envio ou upload.
* CT-e e MDF-e de emissão própria: programa de envio ou upload.

Existe ainda a API paga "Consulta NF-e" do Serpro (modelo 55, por chave). Ela devolve os
dados em JSON, sem a assinatura do emitente; não é o XML original e por isso não foi
adotada como fonte do cofre.

## A validar com certificado real antes de vender

Os clientes de SC e de SP foram escritos a partir dos manuais oficiais (Boletim Técnico
SC-2026/003 v2.02-1 e Nota Técnica SAE NFC-e v1.00) e testados com respostas simuladas.
O envelope SOAP é lido do WSDL do próprio serviço. Antes de anunciar esses dois canais,
rode uma captura real em cada um e confira o resultado.
