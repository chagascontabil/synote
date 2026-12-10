"""Consulta de CNPJ em bases públicas (cadastro da Receita Federal), com cópia guardada.

Só o CNPJ consultado sai do sistema — CPF nunca é enviado. A cópia guardada é
global (dado público, igual para todos os escritórios) e evita repetir consultas.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Callable

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import agora, aware
from ..fiscal.chave import limpar_documento, validar_cnpj
from ..models import CadastroCNPJ

log = logging.getLogger("synote.cnpj")

FONTES = (
    ("brasilapi", "https://brasilapi.com.br/api/cnpj/v1/{cnpj}"),
    ("cnpjws", "https://publica.cnpj.ws/cnpj/{cnpj}"),
)
TEMPO_LIMITE = 8  # segundos, por fonte
TAMANHO_MAX_RESPOSTA = 2 * 1024 * 1024
SITUACOES = ("ATIVA", "BAIXADA", "INAPTA", "SUSPENSA", "NULA")
SITUACAO_POR_CODIGO = {"1": "NULA", "01": "NULA", "2": "ATIVA", "02": "ATIVA", "3": "SUSPENSA", "03": "SUSPENSA",
                       "4": "INAPTA", "04": "INAPTA", "8": "BAIXADA", "08": "BAIXADA"}

Buscador = Callable[[str], dict[str, Any] | None]


class ErroConsulta(Exception):
    pass


# ---------------- leitura das respostas ----------------

def _texto(valor, limite: int) -> str | None:
    if valor is None or isinstance(valor, (dict, list, bool)):
        return None
    texto = " ".join(str(valor).split())
    return texto[:limite] or None


def _logico(valor) -> bool | None:
    """Aceita verdadeiro/falso, "Sim"/"Não" e "S"/"N"; vazio fica sem resposta."""
    if isinstance(valor, bool):
        return valor
    if isinstance(valor, str):
        v = valor.strip().lower()
        if v in ("sim", "s", "true"):
            return True
        if v in ("não", "nao", "n", "false"):
            return False
    return None


def _data(valor) -> str | None:
    """Data no formato AAAA-MM-DD (as duas fontes mandam assim; às vezes com hora)."""
    texto = _texto(valor, 30)
    if not texto or len(texto) < 10:
        return None
    dia = texto[:10]
    return dia if dia[4] == "-" and dia[7] == "-" and dia.replace("-", "").isdigit() else None


def _situacao(descricao, codigo=None) -> str | None:
    texto = (_texto(descricao, 30) or "").upper()
    if texto in SITUACOES:
        return texto
    return SITUACAO_POR_CODIGO.get(str(codigo).strip()) if codigo is not None else (texto or None)


def _de_brasilapi(b: dict) -> dict:
    return {
        "cnpj": b.get("cnpj"),
        "razao_social": _texto(b.get("razao_social"), 250),
        "fantasia": _texto(b.get("nome_fantasia"), 250),
        "situacao": _situacao(b.get("descricao_situacao_cadastral"), b.get("situacao_cadastral")),
        "situacao_desde": _data(b.get("data_situacao_cadastral")),
        "uf": (_texto(b.get("uf"), 2) or "").upper() or None,
        "municipio": _texto(b.get("municipio"), 120),
        "cnae": _texto(b.get("cnae_fiscal"), 10),
        "cnae_descricao": _texto(b.get("cnae_fiscal_descricao"), 250),
        "natureza": _texto(b.get("natureza_juridica"), 150),
        "porte": _texto(b.get("porte") or b.get("descricao_porte"), 60),
        "simples": _logico(b.get("opcao_pelo_simples")),
        "mei": _logico(b.get("opcao_pelo_mei")),
        "abertura": _data(b.get("data_inicio_atividade")),
        "dados": {
            "fonte": "brasilapi",
            "logradouro": _texto(" ".join(str(p) for p in (b.get("descricao_tipo_de_logradouro"),
                                                         b.get("logradouro")) if p), 200),
            "numero": _texto(b.get("numero"), 20), "complemento": _texto(b.get("complemento"), 150),
            "bairro": _texto(b.get("bairro"), 100), "cep": _texto(b.get("cep"), 9),
            "matriz_filial": _texto(b.get("descricao_identificador_matriz_filial"), 20),
            "motivo_situacao": _texto(b.get("descricao_motivo_situacao_cadastral"), 150),
        },
    }


def _de_cnpjws(b: dict) -> dict:
    def parte(origem, chave) -> dict:
        valor = origem.get(chave) if isinstance(origem, dict) else None
        return valor if isinstance(valor, dict) else {}

    est = parte(b, "estabelecimento")
    simples = parte(b, "simples")
    atividade = parte(est, "atividade_principal")
    motivo = parte(est, "motivo_situacao_cadastral")
    return {
        "cnpj": est.get("cnpj"),
        "razao_social": _texto(b.get("razao_social"), 250),
        "fantasia": _texto(est.get("nome_fantasia"), 250),
        "situacao": _situacao(est.get("situacao_cadastral")),
        "situacao_desde": _data(est.get("data_situacao_cadastral")),
        "uf": (_texto(parte(est, "estado").get("sigla"), 2) or "").upper() or None,
        "municipio": _texto(parte(est, "cidade").get("nome"), 120),
        "cnae": _texto(atividade.get("id"), 10),
        "cnae_descricao": _texto(atividade.get("descricao"), 250),
        "natureza": _texto(parte(b, "natureza_juridica").get("descricao"), 150),
        "porte": _texto(parte(b, "porte").get("descricao"), 60),
        "simples": _logico(simples.get("simples")),
        "mei": _logico(simples.get("mei")),
        "abertura": _data(est.get("data_inicio_atividade")),
        "dados": {
            "fonte": "cnpjws",
            "logradouro": _texto(" ".join(str(p) for p in (est.get("tipo_logradouro"), est.get("logradouro")) if p),
                                 200),
            "numero": _texto(est.get("numero"), 20), "complemento": _texto(est.get("complemento"), 150),
            "bairro": _texto(est.get("bairro"), 100), "cep": _texto(est.get("cep"), 9),
            "matriz_filial": _texto(est.get("tipo"), 20),
            "motivo_situacao": _texto(motivo.get("descricao"), 150),
        },
    }


def mapear(bruto: Any) -> dict | None:
    """Converte a resposta de qualquer das fontes nos campos de ``CadastroCNPJ``. None se não servir."""
    if not isinstance(bruto, dict):
        return None
    campos = _de_cnpjws(bruto) if isinstance(bruto.get("estabelecimento"), dict) else _de_brasilapi(bruto)
    campos["cnpj"] = limpar_documento(str(campos.get("cnpj") or ""))
    if not campos["razao_social"] or len(campos["cnpj"]) != 14:
        return None
    campos["dados"] = {k: v for k, v in campos["dados"].items() if v}
    return campos


# ---------------- acesso às fontes ----------------

def _buscar_na_rede(cnpj: str) -> dict | None:
    """Fonte principal e, se ela falhar, a alternativa. Uma tentativa em cada, sem repetição."""
    if get_settings().env == "test":
        raise ErroConsulta("A rede não é usada nos testes.")
    import requests

    ultimo: Exception | None = None
    for nome, endereco in FONTES:
        try:
            r = requests.get(endereco.format(cnpj=cnpj), timeout=TEMPO_LIMITE, allow_redirects=False,
                             headers={"Accept": "application/json", "User-Agent": "consulta-cadastral/1.0"})
            if r.status_code == 404:
                return None  # CNPJ não existe na base: não adianta tentar a outra fonte
            if r.status_code != 200 or len(r.content) > TAMANHO_MAX_RESPOSTA:
                raise ErroConsulta(f"{nome}: resposta {r.status_code}")
            dados = r.json()
            if isinstance(dados, dict):
                return dados
            raise ErroConsulta(f"{nome}: resposta fora do formato")
        except (requests.RequestException, ValueError, ErroConsulta) as e:
            ultimo = e
            log.info("Consulta de CNPJ falhou em %s: %s", nome, type(e).__name__)
    raise ErroConsulta("Nenhuma fonte respondeu.") from ultimo


def _gravar(db: Session, cnpj: str, campos: dict) -> CadastroCNPJ:
    valores = {k: v for k, v in campos.items() if k != "cnpj"}
    valores["consultado_em"] = agora()
    cad = db.get(CadastroCNPJ, cnpj)
    if cad is None:
        try:
            with db.begin_nested():
                cad = CadastroCNPJ(cnpj=cnpj, **valores)
                db.add(cad)
                db.flush()
            return cad
        except IntegrityError:  # outra requisição gravou o mesmo CNPJ ao mesmo tempo
            cad = db.get(CadastroCNPJ, cnpj)
            if cad is None:
                raise
    for campo, valor in valores.items():
        setattr(cad, campo, valor)
    db.flush()
    return cad


def guardado(db: Session, cnpj: str | None) -> CadastroCNPJ | None:
    """Só o que já está guardado (não consulta nada)."""
    cnpj = limpar_documento(cnpj)
    return db.get(CadastroCNPJ, cnpj) if len(cnpj) == 14 else None


def consultar(db: Session, cnpj: str, *, forcar: bool = False, max_idade_dias: int = 30,
              buscar: Buscador | None = None) -> CadastroCNPJ | None:
    """Cadastro do CNPJ: o guardado, se for recente; senão consulta a fonte pública e grava.

    Qualquer falha devolve o que houver guardado (ou None). Quem chama faz o ``commit``.
    """
    cnpj = limpar_documento(cnpj)
    if len(cnpj) != 14 or not validar_cnpj(cnpj):
        return None  # CPF e documento inválido nunca saem do sistema
    cad = db.get(CadastroCNPJ, cnpj)
    if cad is not None and not forcar and \
            aware(cad.consultado_em) > agora() - timedelta(days=max(0, max_idade_dias)):
        return cad
    if not get_settings().consulta_cnpj:
        return cad
    try:
        campos = mapear((buscar or _buscar_na_rede)(cnpj))
    except Exception as e:  # rede, formato inesperado, fonte fora do ar: a tela segue sem o dado novo
        log.info("Consulta do CNPJ não concluída: %s", type(e).__name__)
        return cad
    if campos is None or campos["cnpj"] != cnpj:
        return cad
    try:
        return _gravar(db, cnpj, campos)
    except Exception:
        log.exception("Falha ao guardar o cadastro do CNPJ")
        db.rollback()
        return db.get(CadastroCNPJ, cnpj)
