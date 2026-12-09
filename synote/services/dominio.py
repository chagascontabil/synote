"""Integração com o Domínio Sistemas (Thomson Reuters).

Dois modos, escolhidos por escritório em ``IntegracaoDominio.modo``:

* ``api``   — API oficial "Integração API para ERPs": o XML vai direto para
  a caixa de entrada do Domínio do cliente. O token OAuth é único do
  integrador, vale 24 h e NÃO pode ser pedido a toda hora (a Domínio bloqueia
  a integração de quem abusa); por isso ele fica em cache na memória e num
  arquivo cifrado, e só é renovado perto de expirar.
* ``pasta`` — sem API: os XML são organizados em pastas (ou num ZIP) no
  formato que a "Importação Padrão → Arquivo XML" do Domínio consome.

Regras da Domínio que o código respeita: só aceita NF-e, NFC-e, NFS-e, CF-e,
CT-e e CT-e OS; a API não é retroativa (só vale para o que chega depois da
ativação); e nota cancelada entra como regular se o evento de cancelamento
não for junto — por isso o evento segue no mesmo lote / na mesma pasta.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import threading
import time
import zipfile
from datetime import timedelta, timezone
from pathlib import Path
from typing import Iterator

import requests
from requests.exceptions import RequestException
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import agora, aware
from ..fiscal import parser
from ..models import Documento, DominioEmpresa, DominioEnvio, Empresa, Evento, IntegracaoDominio
from ..security.crypto import ErroCripto, cifrar_texto, decifrar_texto
from .ingestao import descompactar, xml_do_documento

log = logging.getLogger("synote.dominio")

URL_TOKEN = "https://auth.thomsonreuters.com/oauth/token"
URL_API = "https://api.onvio.com.br/dominio"
URL_INFO = URL_API + "/integration/v1/activation/info"
URL_ATIVAR = URL_API + "/integration/v1/activation/enable"
URL_LOTES = URL_API + "/invoice/v3/batches"
AUDIENCE = "409f91f6-dc17-44c8-a5d8-e0a1bafd8b67"

TIMEOUT = 60                       # segundos, em toda chamada
TIPOS_ACEITOS = ("nfe", "nfce", "nfse", "cfe", "cte", "cteos")
EVENTOS_CANCELAMENTO = ("110111", "110112")
MAX_ARQUIVOS_LOTE = 50
MAX_BYTES_LOTE = 10 * 1024 * 1024
MAX_TENTATIVAS = 5

FOLGA_TOKEN = 30 * 60              # renova quando faltar menos que isso para expirar
MAX_PEDIDOS_TOKEN_DIA = 20         # trava de segurança (a Domínio bloqueia por volta de 40)
ESPERA_APOS_RECUSA = 2 * 60 * 60   # credencial recusada: só tenta de novo depois disso (ou se ela mudar)

_PASTA_TIPO = {"nfe": "NFe", "nfce": "NFCe", "cte": "CTe", "cteos": "CTeOS", "nfse": "NFSe", "cfe": "CFe"}
_BR = timezone(timedelta(hours=-3))
_CTX_TOKEN = "dominio|token"

_trava_token = threading.Lock()
_tokens: dict[str, dict] = {}      # impressão digital do client_id -> {token, expira_em, obtido_em}


class ErroDominio(Exception):
    """Falha na integração; a mensagem diz ao usuário o que fazer.

    ``geral`` marca o erro que não é culpa do documento (rede, credencial,
    limite de requisições): não conta tentativa. ``interrompe`` pede para
    parar a rodada de envio em vez de insistir nos próximos lotes.
    """

    def __init__(self, mensagem: str, *, status: int | None = None, geral: bool = False,
                 interrompe: bool | None = None):
        super().__init__(mensagem)
        self.status = status
        self.geral = geral
        self.interrompe = geral if interrompe is None else interrompe


# ---------------- HTTP ----------------

def _http(metodo: str, url: str, **kwargs):
    try:
        return requests.request(metodo, url, timeout=TIMEOUT, **kwargs)
    except RequestException as e:
        # só o tipo do erro: a mensagem do requests pode trazer a URL inteira
        log.warning("Falha de comunicação com a Domínio (%s %s): %s", metodo, url, type(e).__name__)
        raise ErroDominio(
            "Não foi possível falar com a API Domínio (sem resposta em até 60 s). Verifique a internet "
            "do servidor e tente de novo em alguns minutos.", geral=True) from e


def _json(resp) -> dict:
    try:
        dados = resp.json()
    except ValueError:
        return {}
    return dados if isinstance(dados, dict) else {"itens": dados}


def _detalhe(resp) -> str:
    """Texto curto do motivo informado pela Domínio (sem despejar a resposta inteira)."""
    dados = _json(resp)
    partes: list[str] = []
    for campo in ("message", "error_description", "detail", "title", "mensagem", "error"):
        valor = dados.get(campo)
        if isinstance(valor, str) and valor.strip():
            partes.append(valor.strip())
            break
    erros = dados.get("errors")
    if isinstance(erros, list):
        for item in erros[:3]:
            if isinstance(item, dict):
                item = item.get("message") or item.get("detail") or ""
            if isinstance(item, str) and item.strip():
                partes.append(item.strip())
    return re.sub(r"\s+", " ", "; ".join(partes))[:200]


def _erro_http(resp, contexto: str) -> ErroDominio:
    """Traduz o status HTTP. ``contexto``: token | ativacao | envio | consulta."""
    st = int(resp.status_code)
    detalhe = _detalhe(resp)
    sufixo = f" Resposta da Domínio: {detalhe}" if detalhe else ""
    if st == 401:
        msg = "Credenciais da API Domínio recusadas. Confira o client_id e o client_secret."
        if contexto == "ativacao":
            msg += " Confira também se a chave gerada pelo contador no Onvio foi copiada inteira."
        return ErroDominio(msg, status=st, geral=True)
    if st == 403:
        if contexto == "token":
            msg = ("A Thomson Reuters negou o token da API Domínio (403). O cadastro de integrador pode "
                   "estar bloqueado: fale com o suporte da Domínio antes de tentar de novo.")
            return ErroDominio(msg + sufixo, status=st, geral=True)
        msg = ("A Domínio negou o acesso desta empresa (403). A chave de integração pode ter sido revogada: "
               "peça ao contador para gerar uma nova chave no Onvio e ative a empresa de novo.")
        return ErroDominio(msg + sufixo, status=st)
    if st == 404:
        if contexto == "consulta":
            msg = "A Domínio não encontrou este lote. Confira se ele foi enviado por esta mesma empresa."
        elif contexto == "ativacao":
            msg = ("A Domínio não reconheceu a chave informada. Peça ao contador para conferir a chave "
                   "gerada no Onvio (menu de integração por API) e tente de novo.")
        else:
            msg = "A Domínio não encontrou o serviço de recebimento de XML (404). Avise o suporte do Synote."
        return ErroDominio(msg + sufixo, status=st)
    if st == 413:
        return ErroDominio("A Domínio recusou o lote por ser grande demais (413). Envie menos documentos "
                           "por vez." + sufixo, status=st)
    if st == 429:
        return ErroDominio("A Domínio está limitando as requisições (429). Aguarde pelo menos uma hora antes "
                           "de tentar de novo, para não bloquear a integração.", status=st, geral=True)
    if st >= 500:
        return ErroDominio(f"A API Domínio está instável (erro {st}). Não é preciso fazer nada: "
                           "tente de novo mais tarde.", status=st, interrompe=True)
    if contexto == "ativacao":
        msg = (f"A Domínio recusou a chave informada (erro {st}). Confira com o contador a chave gerada "
               "no Onvio e tente de novo.")
    elif contexto == "envio":
        msg = (f"A Domínio recusou o lote (erro {st}). Confira se os XML são de documentos aceitos "
               "(NF-e, NFC-e, NFS-e, CF-e, CT-e ou CT-e OS) e estão íntegros.")
    elif contexto == "token":
        msg = (f"A Thomson Reuters recusou o pedido de token (erro {st}). Confira o client_id e o "
               "client_secret da API Domínio.")
        return ErroDominio(msg + sufixo, status=st, geral=True)
    else:
        msg = f"A Domínio recusou a consulta (erro {st})."
    return ErroDominio(msg + sufixo, status=st)


def _cabecalhos(token: str, chave: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "x-integration-key": chave}


# ---------------- token (cache em memória + arquivo cifrado) ----------------

def _arquivo_token() -> Path:
    return get_settings().data_dir / "dominio-token.bin"


def _digital(*partes: str) -> str:
    return hashlib.sha256("\x00".join(partes).encode("utf-8")).hexdigest()[:32]


def _ler_estado() -> dict:
    vazio: dict = {"tokens": {}, "pedidos": [], "recusas": {}}
    try:
        blob = _arquivo_token().read_bytes()
        dados = json.loads(decifrar_texto(blob, _CTX_TOKEN))
    except (OSError, ErroCripto, ValueError):
        return vazio
    if not isinstance(dados, dict):
        return vazio
    for campo, padrao in vazio.items():
        if not isinstance(dados.get(campo), type(padrao)):
            dados[campo] = padrao
    return dados


def _gravar_estado(estado: dict) -> None:
    """Gravação atômica; se falhar, o cache em memória continua valendo."""
    arq = _arquivo_token()
    tmp = arq.with_name(f"{arq.name}.{os.getpid()}.tmp")
    try:
        arq.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(cifrar_texto(json.dumps(estado), _CTX_TOKEN))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, arq)
    except OSError as e:
        log.warning("Não foi possível gravar o cache do token Domínio: %s", type(e).__name__)
        try:
            tmp.unlink()
        except OSError:
            pass


def _valido(reg: dict | None, agora_ts: float) -> bool:
    try:
        return bool(isinstance(reg, dict) and reg.get("token")
                    and float(reg["expira_em"]) - agora_ts > FOLGA_TOKEN)
    except (KeyError, TypeError, ValueError):
        return False


def _obter_token(client_id: str, client_secret: str) -> str:
    """Token de acesso, reaproveitado enquanto faltar mais de 30 min para expirar."""
    fp_cred = _digital(client_id, client_secret)
    fp = fp_cred  # o token guardado vale só para quem tem o mesmo par id + segredo
    with _trava_token:  # um pedido por vez: evita duas threads pedirem token juntas
        agora_ts = time.time()
        if _valido(_tokens.get(fp), agora_ts):
            return _tokens[fp]["token"]
        estado = _ler_estado()  # outro processo (web/worker) pode já ter renovado
        if _valido(estado["tokens"].get(fp), agora_ts):
            _tokens[fp] = estado["tokens"][fp]
            return _tokens[fp]["token"]

        if float(estado["recusas"].get(fp_cred) or 0) > agora_ts:
            raise ErroDominio(
                "Credenciais da API Domínio recusadas. Confira o client_id e o client_secret. "
                "(Para não bloquear a integração, o Synote só tenta de novo quando as credenciais "
                "forem corrigidas ou depois de 2 horas.)", status=401, geral=True)
        pedidos = [p for p in estado["pedidos"] if isinstance(p, (int, float)) and agora_ts - p < 86400]
        if len(pedidos) >= MAX_PEDIDOS_TOKEN_DIA:
            raise ErroDominio(
                "Limite de segurança atingido: o Synote já pediu muitos tokens à Domínio nas últimas 24 horas "
                "e parou para não bloquear a integração. Confira as credenciais e tente de novo amanhã.",
                geral=True)
        pedidos.append(agora_ts)
        estado["pedidos"] = pedidos
        estado["recusas"] = {k: v for k, v in estado["recusas"].items()
                             if isinstance(v, (int, float)) and v > agora_ts}
        _gravar_estado(estado)  # conta o pedido antes de fazê-lo

        resp = _http("POST", URL_TOKEN, auth=(client_id, client_secret),
                     headers={"Content-Type": "application/x-www-form-urlencoded"},
                     data={"grant_type": "client_credentials", "client_id": client_id,
                           "client_secret": client_secret, "audience": AUDIENCE})
        if resp.status_code != 200:
            if resp.status_code in (400, 401, 403):
                estado["recusas"][fp_cred] = agora_ts + ESPERA_APOS_RECUSA
                _gravar_estado(estado)
            log.warning("Pedido de token Domínio recusado (HTTP %s).", resp.status_code)
            raise _erro_http(resp, "token")
        dados = _json(resp)
        token = dados.get("access_token")
        if not isinstance(token, str) or not token:
            raise ErroDominio("A Thomson Reuters respondeu sem o token de acesso. Tente de novo mais tarde; "
                              "se persistir, avise o suporte da Domínio.", geral=True)
        try:
            validade = float(dados.get("expires_in") or 86400)
        except (TypeError, ValueError):
            validade = 86400.0
        reg = {"token": token, "expira_em": agora_ts + validade, "obtido_em": agora_ts}
        _tokens[fp] = reg
        estado["tokens"] = {k: v for k, v in estado["tokens"].items() if _valido(v, agora_ts)}
        estado["tokens"][fp] = reg
        _gravar_estado(estado)
        log.info("Token da API Domínio renovado (vale %.0f h).", validade / 3600)
        return token


def _descartar_token(client_id: str, idade_minima: float = FOLGA_TOKEN) -> None:
    """Esquece o token em cache (a API o recusou). Token recém-obtido é mantido:
    se ele já nasce recusado, pedir outro só gastaria a cota."""
    fp = _digital(client_id)
    with _trava_token:
        agora_ts = time.time()
        estado = _ler_estado()
        reg = _tokens.get(fp) or estado["tokens"].get(fp)
        if not isinstance(reg, dict):
            return
        try:
            if agora_ts - float(reg.get("obtido_em") or 0) < idade_minima:
                return
        except (TypeError, ValueError):
            pass
        _tokens.pop(fp, None)
        if estado["tokens"].pop(fp, None) is not None:
            _gravar_estado(estado)


def esquecer_token() -> None:
    """Descarta os tokens guardados (memória e arquivo). O contador de pedidos
    das últimas 24 h é mantido, para a trava de segurança continuar valendo."""
    with _trava_token:
        _tokens.clear()
        estado = _ler_estado()
        if estado["tokens"]:
            estado["tokens"] = {}
            _gravar_estado(estado)


# ---------------- credenciais ----------------

def _ctx_cred(tenant_id: int, campo: str) -> str:
    return f"dominio|{tenant_id}|{campo}"


def _ctx_empresa(empresa: Empresa) -> str:
    return f"dominio|{empresa.tenant_id}|emp|{empresa.id}"


def salvar_credenciais(db: Session, tenant_id: int, client_id: str | None, client_secret: str | None,
                       modo: str = "api", pasta_destino: str | None = None,
                       envio_automatico: bool = False) -> IntegracaoDominio:
    """Grava a configuração do escritório (credenciais cifradas). Não faz commit.

    Campo de credencial em branco mantém o valor já gravado — assim a tela
    não precisa reexibir o segredo para salvar outra opção.
    """
    if modo not in ("api", "pasta"):
        raise ErroDominio("Modo de integração inválido: escolha 'api' ou 'pasta'.")
    client_id, client_secret = (client_id or "").strip(), (client_secret or "").strip()
    integ = db.get(IntegracaoDominio, tenant_id)
    if integ is None:
        integ = IntegracaoDominio(tenant_id=tenant_id)
        db.add(integ)
    if client_id:
        integ.client_id = cifrar_texto(client_id, _ctx_cred(tenant_id, "client_id"))
    if client_secret:
        integ.client_secret = cifrar_texto(client_secret, _ctx_cred(tenant_id, "client_secret"))
    if modo == "api" and not (integ.client_id and integ.client_secret):
        raise ErroDominio("Informe o client_id e o client_secret fornecidos pela Domínio para usar a API.")
    pasta = (pasta_destino or "").strip()
    if len(pasta) > 500:
        raise ErroDominio("O caminho da pasta de destino é longo demais (máximo de 500 caracteres).")
    integ.modo = modo
    integ.pasta_destino = pasta or None
    integ.envio_automatico = bool(envio_automatico)
    integ.ativo = True
    integ.atualizado_em = agora()
    db.flush()
    return integ


def _credenciais(db: Session, tenant_id: int) -> tuple[str, str]:
    integ = db.get(IntegracaoDominio, tenant_id)
    if integ is None or not integ.client_id or not integ.client_secret:
        raise ErroDominio("A API Domínio ainda não está configurada. Informe o client_id e o client_secret "
                          "na tela de integração com o Domínio.", geral=True)
    try:
        return (decifrar_texto(integ.client_id, _ctx_cred(tenant_id, "client_id")),
                decifrar_texto(integ.client_secret, _ctx_cred(tenant_id, "client_secret")))
    except ErroCripto as e:
        raise ErroDominio("Não foi possível ler as credenciais da API Domínio guardadas. "
                          "Informe o client_id e o client_secret novamente.", geral=True) from e


def _registro_empresa(db: Session, empresa: Empresa) -> tuple[DominioEmpresa, str]:
    reg = db.get(DominioEmpresa, empresa.id)
    if reg is None or not reg.ativo or not reg.chave_integracao:
        raise ErroDominio(f"A empresa {empresa.nome} ainda não foi ativada na API Domínio. "
                          "Ative-a com a chave gerada pelo contador no Onvio.")
    try:
        return reg, decifrar_texto(reg.chave_integracao, _ctx_empresa(empresa))
    except ErroCripto as e:
        raise ErroDominio(f"Não foi possível ler a chave de integração da empresa {empresa.nome}. "
                          "Ative a empresa de novo com uma chave gerada no Onvio.") from e


# ---------------- ativação ----------------

def _plano(dados: dict, prefixo: str = "") -> Iterator[tuple[str, str]]:
    for k, v in dados.items():
        chave = (prefixo + str(k)).lower()
        if isinstance(v, dict):
            yield from _plano(v, chave + ".")
        elif isinstance(v, (str, int)) and not isinstance(v, bool):
            yield chave, str(v).strip()


def _achar(dados: dict, alternativas: tuple[tuple[str, ...], ...], sem: tuple[str, ...] = ()) -> str | None:
    """Primeiro valor cujo nome de campo contém todos os pedaços de uma alternativa.

    A documentação pública não fixa os nomes dos campos do retorno; a busca
    por pedaços aguenta variações (clientNationalIdentity, client.cnpj...).
    """
    itens = list(_plano(dados))
    for partes in alternativas:
        for chave, valor in itens:
            if valor and all(p in chave for p in partes) and not any(s in chave for s in sem):
                return valor
    return None


_SO_ALNUM = re.compile(r"[^0-9A-Za-z]")


def ativar_empresa(db: Session, empresa: Empresa, chave_contador: str) -> dict:
    """Confere a chave gerada pelo contador no Onvio e ativa a integração da empresa.

    Guarda (cifrada) a ``integrationKey`` devolvida pela Domínio — é ela, e não
    a chave do contador, que vai nos envios. Faz commit. Devolve os dados
    informados pela Domínio (escritório, cliente e CNPJ), sem a chave.
    """
    chave_contador = (chave_contador or "").strip()
    if not chave_contador:
        raise ErroDominio("Informe a chave de integração gerada pelo contador no Onvio.")
    client_id, client_secret = _credenciais(db, empresa.tenant_id)
    token = _obter_token(client_id, client_secret)
    cab = _cabecalhos(token, chave_contador)

    resp = _http("GET", URL_INFO, headers=cab)
    if resp.status_code != 200:
        if resp.status_code == 401:
            _descartar_token(client_id)
        raise _erro_http(resp, "ativacao")
    info = _json(resp)
    fora_escritorio = ("office", "accountant", "accounting", "escritorio")
    cnpj = _achar(info, (("client", "identity"), ("client", "cnpj"), ("client", "regist"),
                         ("client", "document"), ("customer", "identity"), ("customer", "cnpj"),
                         ("cnpj",), ("identity",), ("regist",)), sem=fora_escritorio)
    cliente = _achar(info, (("client", "name"), ("customer", "name"), ("cliente",)), sem=fora_escritorio)
    escritorio = _achar(info, (("office", "name"), ("accountant", "name"), ("accounting", "name"),
                               ("escritorio",)), sem=("identity", "cnpj", "regist"))
    cnpj_limpo = _SO_ALNUM.sub("", cnpj or "").upper()
    if not cnpj_limpo:
        raise ErroDominio("A Domínio não informou o CNPJ do cliente desta chave, então não dá para confirmar "
                          "que ela é desta empresa. Peça ao contador para gerar a chave de novo no Onvio.")
    if cnpj_limpo != _SO_ALNUM.sub("", empresa.documento).upper():
        raise ErroDominio(
            f"Esta chave é de outro cliente no Domínio ({cliente or 'sem nome'}, CNPJ {cnpj_limpo}), "
            f"não da empresa {empresa.nome} ({empresa.documento}). Peça ao contador a chave gerada "
            "para o CNPJ certo.")

    resp = _http("POST", URL_ATIVAR, headers=cab)
    if resp.status_code not in (200, 201):
        raise _erro_http(resp, "ativacao")
    chave_integracao = _json(resp).get("integrationKey")
    if not isinstance(chave_integracao, str) or not chave_integracao.strip():
        raise ErroDominio("A Domínio confirmou a chave, mas não devolveu a chave de integração. "
                          "Tente de novo; se persistir, peça ao contador para gerar uma nova chave no Onvio.")

    reg = db.get(DominioEmpresa, empresa.id)
    if reg is None:
        reg = DominioEmpresa(empresa_id=empresa.id, tenant_id=empresa.tenant_id)
        db.add(reg)
    reg.chave_integracao = cifrar_texto(chave_integracao.strip(), _ctx_empresa(empresa))
    reg.ativo = True
    reg.ativado_em = agora()
    db.commit()  # a chave já foi gerada do lado da Domínio: não pode se perder
    log.info("Empresa %s ativada na API Domínio.", empresa.documento)
    return {"escritorio": escritorio, "cliente": cliente, "cnpj": cnpj_limpo,
            "ativado_em": reg.ativado_em.isoformat(),
            "dados": {k: v for k, v in info.items() if "key" not in str(k).lower()}}


# ---------------- XML dos documentos e do cancelamento ----------------

def _pedacos(itens: list, tamanho: int = 400) -> Iterator[list]:
    for i in range(0, len(itens), tamanho):
        yield itens[i:i + tamanho]


def _eh_resumo(xml: bytes) -> bool:
    try:
        return parser._nome(parser.carregar(xml)).startswith("res")
    except parser.XMLInvalido:
        return True


def _cancelamentos(db: Session, tenant_id: int, documentos: list[Documento]) -> dict[tuple[int, str], bytes]:
    """(empresa_id, chave) -> XML completo do evento de cancelamento, quando existe."""
    achados: dict[tuple[int, str], tuple[int, bytes]] = {}
    chaves = sorted({d.chave for d in documentos})
    for parte in _pedacos(chaves):
        consulta = select(Evento).where(Evento.tenant_id == tenant_id, Evento.chave.in_(parte),
                                        Evento.tp_evento.in_(EVENTOS_CANCELAMENTO),
                                        Evento.conteudo.is_not(None))
        for ev in db.scalars(consulta):
            try:
                xml = descompactar(ev.conteudo)
            except Exception:  # conteúdo corrompido: segue sem o evento
                continue
            if _eh_resumo(xml):  # resEvento não serve para o Domínio
                continue
            ident = (ev.empresa_id, ev.chave)
            if ident not in achados or ev.n_seq >= achados[ident][0]:
                achados[ident] = (ev.n_seq, xml)
    return {ident: xml for ident, (_, xml) in achados.items()}


def _nome_seguro(texto: str | None, reserva: str) -> str:
    """Só letras, números, hífen e sublinhado — nada que mude de pasta."""
    limpo = re.sub(r"[^0-9A-Za-z_-]", "", texto or "")[:80]
    return limpo or reserva


# ---------------- (a) API: envio ----------------

def _marcar(db: Session, envios: dict[int, DominioEnvio], doc: Documento, *, status: str, mensagem: str,
            lote_id: str | None = None, conta_tentativa: bool = True) -> None:
    envio = envios.get(doc.id)
    if envio is None:
        envio = DominioEnvio(tenant_id=doc.tenant_id, documento_id=doc.id, tentativas=0)
        db.add(envio)
        envios[doc.id] = envio
    envio.status = status
    envio.mensagem = mensagem[:500]
    if conta_tentativa:
        envio.tentativas = (envio.tentativas or 0) + 1
    if status == "enviado":
        envio.lote_id = lote_id
        envio.enviado_em = agora()


def _id_lote(dados: dict) -> str | None:
    for campo in ("id", "batchId"):
        valor = dados.get(campo)
        if isinstance(valor, (str, int)) and not isinstance(valor, bool) and str(valor).strip():
            return str(valor).strip()[:80]
    return None


def _enviar_lote(token: str, chave_integracao: str, arquivos: list[tuple[str, bytes]]) -> str:
    resp = _http("POST", URL_LOTES, headers=_cabecalhos(token, chave_integracao),
                 files=[("file[]", (nome, xml, "application/xml")) for nome, xml in arquivos],
                 data={"query": json.dumps({"boxeFile": False})})
    if resp.status_code != 201:
        raise _erro_http(resp, "envio")
    lote_id = _id_lote(_json(resp))
    if not lote_id:
        raise ErroDominio("A Domínio respondeu ao envio sem o identificador do lote, então não dá para "
                          "confirmar o recebimento. Tente de novo; se persistir, avise o suporte do Synote.")
    return lote_id


def enviar_documentos(db: Session, tenant_id: int, documentos: list[Documento]) -> dict:
    """Envia documentos completos à API Domínio, em lotes de até 50 arquivos por empresa.

    Documento cancelado leva junto o XML do evento de cancelamento. Cria ou
    atualiza ``DominioEnvio`` e faz commit a cada lote. Não reenvia o que já
    está como "enviado". Devolve ``{"enviados", "erros", "ignorados"}``.

    Falha geral (rede, credencial, limite de requisições) interrompe a rodada:
    o que ficou sem tentar entra em "ignorados" e segue pendente. Levanta
    ``ErroDominio`` se as credenciais faltarem ou o token for recusado.
    """
    res = {"enviados": 0, "erros": 0, "ignorados": 0}
    vistos: set[int] = set()
    docs: list[Documento] = []
    for d in documentos:
        if d.id in vistos:
            continue
        vistos.add(d.id)
        docs.append(d)
    if not docs:
        return res

    envios: dict[int, DominioEnvio] = {}
    for parte in _pedacos([d.id for d in docs]):
        for e in db.scalars(select(DominioEnvio).where(DominioEnvio.tenant_id == tenant_id,
                                                       DominioEnvio.documento_id.in_(parte))):
            envios[e.documento_id] = e
    ativas = {r.empresa_id for r in db.scalars(
        select(DominioEmpresa).where(DominioEmpresa.tenant_id == tenant_id, DominioEmpresa.ativo.is_(True),
                                     DominioEmpresa.chave_integracao.is_not(None)))}

    por_empresa: dict[int, list[Documento]] = {}
    for d in docs:
        ja_foi = d.id in envios and envios[d.id].status == "enviado"
        if (d.tenant_id != tenant_id or not d.completo or d.tipo not in TIPOS_ACEITOS
                or d.empresa_id not in ativas or ja_foi):
            res["ignorados"] += 1
            continue
        por_empresa.setdefault(d.empresa_id, []).append(d)
    if not por_empresa:
        return res  # nada a enviar: nem pede token

    client_id, client_secret = _credenciais(db, tenant_id)
    token = _obter_token(client_id, client_secret)
    fila = [d for lista in por_empresa.values() for d in lista]
    cancelamentos = _cancelamentos(db, tenant_id, [d for d in fila if d.situacao == "cancelada"])
    interrompido = False

    for empresa_id, lista in por_empresa.items():
        if interrompido:
            res["ignorados"] += len(lista)
            continue
        empresa = lista[0].empresa
        try:
            _, chave_integracao = _registro_empresa(db, empresa)
        except ErroDominio as e:
            for d in lista:
                _marcar(db, envios, d, status="erro", mensagem=str(e))
            res["erros"] += len(lista)
            db.commit()
            continue

        # monta os lotes: documento e seu cancelamento sempre juntos
        lotes: list[list[tuple[Documento, list[tuple[str, bytes]]]]] = [[]]
        n_arquivos = n_bytes = 0
        for d in lista:
            xml = xml_do_documento(db, d)
            if not xml:
                _marcar(db, envios, d, status="erro", mensagem="O XML deste documento não está no cofre.")
                res["erros"] += 1
                continue
            nome = _nome_seguro(d.chave, f"doc-{d.id}")
            arquivos = [(f"{nome}.xml", xml)]
            evento = cancelamentos.get((d.empresa_id, d.chave)) if d.situacao == "cancelada" else None
            if evento:
                arquivos.append((f"{nome}-cancelamento.xml", evento))
            tamanho = sum(len(x) for _, x in arquivos)
            if lotes[-1] and (n_arquivos + len(arquivos) > MAX_ARQUIVOS_LOTE
                              or n_bytes + tamanho > MAX_BYTES_LOTE):
                lotes.append([])
                n_arquivos = n_bytes = 0
            lotes[-1].append((d, arquivos))
            n_arquivos += len(arquivos)
            n_bytes += tamanho

        for lote in lotes:
            if not lote:
                continue
            if interrompido:
                res["ignorados"] += len(lote)
                continue
            arquivos = [a for _, arqs in lote for a in arqs]
            try:
                lote_id = _enviar_lote(token, chave_integracao, arquivos)
            except ErroDominio as e:
                if e.status == 401:
                    _descartar_token(client_id)
                for d, _ in lote:
                    _marcar(db, envios, d, status="erro", mensagem=str(e), conta_tentativa=not e.geral)
                res["erros"] += len(lote)
                interrompido = e.interrompe
                log.warning("Lote Domínio recusado (empresa %s, %d documento(s), HTTP %s).",
                            empresa.documento, len(lote), e.status)
            else:
                for d, arqs in lote:
                    aviso = ""
                    if d.situacao == "cancelada":
                        aviso = (" com o evento de cancelamento" if len(arqs) > 1 else
                                 " SEM o evento de cancelamento (XML do evento não capturado): "
                                 "confira a situação da nota no Domínio")
                    _marcar(db, envios, d, status="enviado", lote_id=lote_id,
                            mensagem=f"Enviado à Domínio no lote {lote_id}{aviso}.")
                res["enviados"] += len(lote)
                log.info("Lote Domínio %s enviado (empresa %s, %d documento(s)).",
                         lote_id, empresa.documento, len(lote))
            db.commit()
    db.commit()
    return res


def pendentes_para_envio(db: Session, tenant_id: int, limite: int = 500) -> list[Documento]:
    """Documentos que o envio automático deve mandar à API.

    Completos, de tipo aceito, de empresa ativada, capturados depois da
    ativação (a API não é retroativa), ainda não enviados e com menos de 5
    tentativas.
    """
    consulta = (
        select(Documento)
        .join(DominioEmpresa, DominioEmpresa.empresa_id == Documento.empresa_id)
        .outerjoin(DominioEnvio, DominioEnvio.documento_id == Documento.id)
        .where(
            Documento.tenant_id == tenant_id,
            DominioEmpresa.tenant_id == tenant_id,
            DominioEmpresa.ativo.is_(True),
            DominioEmpresa.chave_integracao.is_not(None),
            DominioEmpresa.ativado_em.is_not(None),
            Documento.completo.is_(True),
            Documento.tipo.in_(TIPOS_ACEITOS),
            Documento.capturado_em >= DominioEmpresa.ativado_em,
            or_(DominioEnvio.id.is_(None),
                and_(DominioEnvio.status != "enviado", DominioEnvio.tentativas < MAX_TENTATIVAS)),
        )
        .order_by(Documento.id)
        .limit(max(1, int(limite)))
    )
    return list(db.scalars(consulta))


def consultar_lote(db: Session, tenant_id: int, empresa: Empresa, lote_id: str) -> dict:
    """Situação de um lote na Domínio (JSON devolvido pela API, sem alterações)."""
    if empresa.tenant_id != tenant_id:
        raise ErroDominio("Empresa não pertence a este escritório.")
    lote_id = (lote_id or "").strip()
    if not re.fullmatch(r"[0-9A-Za-z._-]{1,80}", lote_id):
        raise ErroDominio("Identificador de lote inválido.")
    client_id, client_secret = _credenciais(db, tenant_id)
    _, chave_integracao = _registro_empresa(db, empresa)
    token = _obter_token(client_id, client_secret)
    resp = _http("GET", f"{URL_LOTES}/{lote_id}", headers=_cabecalhos(token, chave_integracao))
    if resp.status_code != 200:
        if resp.status_code == 401:
            _descartar_token(client_id)
        raise _erro_http(resp, "consulta")
    return _json(resp)


# ---------------- (b) pasta organizada / ZIP ----------------

def _competencia(doc: Documento) -> str:
    """AAAA-MM da emissão, no horário de Brasília."""
    emitido = aware(doc.emitido_em)
    if emitido is not None:
        return emitido.astimezone(_BR).strftime("%Y-%m")
    chave = doc.chave or ""
    if len(chave) == 44 and chave[2:6].isdigit() and 1 <= int(chave[4:6]) <= 12:
        return f"20{chave[2:4]}-{chave[4:6]}"
    return "sem-data"


def _arquivos_pasta(db: Session, tenant_id: int, documentos: list[Documento],
                    res: dict) -> Iterator[tuple[tuple[str, ...], bytes, bool]]:
    """Gera (partes do caminho relativo, conteúdo, é cancelamento) e conta os descartes em ``res``."""
    vistos: set[int] = set()
    docs = []
    for d in documentos:
        if d.id in vistos:
            continue
        vistos.add(d.id)
        if d.tenant_id != tenant_id or not d.completo or d.tipo not in _PASTA_TIPO:
            res["ignorados"] += 1
            continue
        docs.append(d)
    cancelamentos = _cancelamentos(db, tenant_id, docs)
    for d in docs:
        xml = xml_do_documento(db, d)
        if not xml:
            res["erros"] += 1
            continue
        pasta = (
            _nome_seguro(d.empresa.documento, f"empresa-{d.empresa_id}"),
            _competencia(d),
            _PASTA_TIPO[d.tipo],
            "Saidas" if d.operacao == "saida" else "Entradas",
        )
        nome = _nome_seguro(d.chave, f"doc-{d.id}")
        yield pasta + (f"{nome}.xml",), xml, False
        evento = cancelamentos.get((d.empresa_id, d.chave))
        if evento:
            yield pasta + (f"{nome}-cancelamento.xml",), evento, True


def _caminho_seguro(base: Path, partes: tuple[str, ...]) -> Path:
    """Caminho final, garantidamente dentro de ``base`` (já resolvida)."""
    for parte in partes:
        if not parte or parte in (".", "..") or re.search(r'[\\/:*?"<>|\x00]', parte):
            raise ErroDominio("Nome de arquivo inválido na exportação.")
    alvo = base.joinpath(*partes).resolve()
    if alvo == base or not alvo.is_relative_to(base):
        raise ErroDominio("A exportação tentou gravar fora da pasta de destino.")
    return alvo


def _gravar_se_mudou(alvo: Path, conteudo: bytes) -> bool:
    """Grava de forma atômica; devolve False se o arquivo já estava idêntico."""
    try:
        if alvo.is_file() and alvo.stat().st_size == len(conteudo) and alvo.read_bytes() == conteudo:
            return False
    except OSError:
        pass
    alvo.parent.mkdir(parents=True, exist_ok=True)
    tmp = alvo.with_name(f".{alvo.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(conteudo)
        os.replace(tmp, alvo)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return True


def exportar_para_pasta(db: Session, tenant_id: int, documentos: list[Documento], destino: Path) -> dict:
    """Grava os XML completos em ``destino``, prontos para a Importação Padrão do Domínio:

    ``<CNPJ>/<AAAA-MM>/<NFe|NFCe|CTe|CTeOS|NFSe|CFe>/<Entradas|Saidas>/<chave>.xml``

    O evento de cancelamento fica ao lado, como ``<chave>-cancelamento.xml``.
    Pode ser repetida à vontade: arquivo idêntico não é regravado. Devolve
    ``{"gravados", "inalterados", "cancelamentos", "ignorados", "erros"}``
    (``cancelamentos`` conta os eventos, já incluídos nos dois primeiros).
    """
    res = {"gravados": 0, "inalterados": 0, "cancelamentos": 0, "ignorados": 0, "erros": 0}
    destino = Path(destino)
    try:
        destino.mkdir(parents=True, exist_ok=True)
        base = destino.resolve()
    except OSError as e:
        raise ErroDominio(f"Não foi possível usar a pasta de destino ({destino}). Confira se ela existe "
                          "e se o Synote tem permissão de gravação.") from e
    for partes, conteudo, eh_cancelamento in _arquivos_pasta(db, tenant_id, documentos, res):
        try:
            mudou = _gravar_se_mudou(_caminho_seguro(base, partes), conteudo)
        except (OSError, ErroDominio) as e:
            log.warning("Exportação para pasta: falha em %s (%s).", "/".join(partes), type(e).__name__)
            res["erros"] += 1
            continue
        res["gravados" if mudou else "inalterados"] += 1
        if eh_cancelamento:
            res["cancelamentos"] += 1
    return res


def exportar_pendentes_para_pasta(db: Session, integ: IntegracaoDominio, limite: int = 500) -> dict:
    """Envio automático no modo pasta: grava as notas novas (e os cancelamentos que
    chegaram depois) na pasta configurada e marca cada nota como enviada."""
    if not (integ.pasta_destino or "").strip():
        return {"gravados": 0, "inalterados": 0, "cancelamentos": 0, "ignorados": 0, "erros": 0}
    consulta = (
        select(Documento)
        .outerjoin(DominioEnvio, DominioEnvio.documento_id == Documento.id)
        .where(
            Documento.tenant_id == integ.tenant_id,
            Documento.completo.is_(True),
            Documento.tipo.in_(tuple(_PASTA_TIPO)),
            or_(DominioEnvio.id.is_(None),
                DominioEnvio.status != "enviado",
                and_(Documento.situacao == "cancelada", DominioEnvio.lote_id == "pasta",
                     or_(DominioEnvio.mensagem.is_(None), DominioEnvio.mensagem != "cancelada"))),
        )
        .order_by(Documento.id)
        .limit(max(1, int(limite)))
    )
    docs = list(db.scalars(consulta))
    if not docs:
        return {"gravados": 0, "inalterados": 0, "cancelamentos": 0, "ignorados": 0, "erros": 0}
    res = exportar_para_pasta(db, integ.tenant_id, docs, Path(integ.pasta_destino.strip()))
    if res["erros"]:
        return res  # nada é marcado: a próxima rodada repete (arquivo idêntico não é regravado)
    envios = {e.documento_id: e for e in db.scalars(
        select(DominioEnvio).where(DominioEnvio.documento_id.in_([d.id for d in docs])))}
    for d in docs:
        envio = envios.get(d.id)
        if envio is None:
            envio = DominioEnvio(tenant_id=integ.tenant_id, documento_id=d.id)
            db.add(envio)
        envio.status, envio.lote_id, envio.enviado_em = "enviado", "pasta", agora()
        envio.mensagem = "cancelada" if d.situacao == "cancelada" else None
    return res


def montar_zip(db: Session, tenant_id: int, documentos: list[Documento]) -> bytes:
    """ZIP com a mesma estrutura de ``exportar_para_pasta`` (para download)."""
    res = {"ignorados": 0, "erros": 0}
    buf = io.BytesIO()
    nomes: set[str] = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for partes, conteudo, _ in _arquivos_pasta(db, tenant_id, documentos, res):
            nome = "/".join(partes)
            if nome in nomes:
                continue
            nomes.add(nome)
            z.writestr(nome, conteudo)
    return buf.getvalue()
