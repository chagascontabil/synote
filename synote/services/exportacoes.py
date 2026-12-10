"""Área Arquivos: downloads gerados em segundo plano e histórico de importações.

Lotes pequenos são respondidos na hora pela tela de notas e ficam só no histórico
(status ``baixado``, sem arquivo guardado). Os grandes viram um pedido ``pendente``,
que o worker transforma em arquivo dentro de ``arquivos_dir/exportacoes/<escritório>/``.

Situações de um pedido: pendente → gerando → pronto → expirado, ou erro.
Enquanto o pedido está ``gerando``, ``expira_em`` guarda o prazo de vida do trabalho
(renovado durante a geração): se o processo morrer e o prazo passar, o pedido volta
para a fila. Depois de pronto, ``expira_em`` é a validade do arquivo.
"""

from __future__ import annotations

import logging
import os
import secrets
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from sqlalchemy import Select, select, update
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import SessionLocal, agora, aware
from ..models import Documento, DocumentoXML, Empresa, Evento, Exportacao, Importacao, Usuario
from . import consultas, exportacao
from .ingestao import Resultado, descompactar

log = logging.getLogger("synote.exportacoes")

# ação da tela de notas -> tipo do download
ACOES = {"zip": "zip_xml", "zip_numero": "zip_xml", "pdf": "zip_pdf", "excel": "excel", "itens": "excel_itens"}
# até este número de notas a resposta sai na hora; acima, vai para o segundo plano
LIMIAR = {"zip_xml": 2000, "zip_pdf": exportacao.MAX_PDF_ZIP, "excel": 20000, "excel_itens": 3000}
# teto de notas por arquivo gerado em segundo plano
TETO = {"zip_xml": 200_000, "zip_pdf": 5_000, "excel": exportacao.MAX_LINHAS_EXCEL,
        "excel_itens": exportacao.MAX_DOCS_ITENS}
EXTENSAO = {"zip_xml": "zip", "zip_pdf": "zip", "excel": "xlsx", "excel_itens": "xlsx"}
TIPO_MIME = {"zip": "application/zip",
             "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
VALIDADE = timedelta(days=7)
PRAZO_GERANDO = timedelta(minutes=30)
MAX_TENTATIVAS = 3
MAX_NA_FILA = 10  # pedidos em preparo por usuário
PASTA = "exportacoes"
MAX_ERROS_IMPORTACAO = 20


class SemConteudo(Exception):
    """A seleção não rendeu nenhum arquivo (a mensagem vai para o usuário)."""


@dataclass(frozen=True)
class Reservado:
    """Pedido tirado da fila: cópia dos dados, independente da sessão do banco."""

    id: int
    tenant_id: int
    tipo: str
    filtros: dict[str, Any]


# ---------------- pedidos ----------------

def descrever_pedido(f: consultas.Filtros, escopo: list[int] | None, **opcoes: Any) -> dict[str, Any]:
    """Tudo o que é preciso para refazer a seleção depois: a consulta ou as notas marcadas,
    as opções e as empresas que o usuário podia ver no momento do pedido (None = todas)."""
    pedido: dict[str, Any] = {"escopo": sorted(escopo) if escopo is not None else None}
    if f.ids:
        pedido["ids"] = [int(i) for i in f.ids]
    else:
        pedido["consulta"] = f.ativos()
    pedido.update(opcoes)
    return pedido


def consulta_do_pedido(tenant_id: int, pedido: dict[str, Any]) -> Select:
    """Refaz a seleção de um pedido, presa ao escritório e ao escopo de empresas gravado nele."""
    if not isinstance(pedido, dict) or "escopo" not in pedido:
        raise ValueError("Pedido sem escopo de empresas.")
    escopo = pedido["escopo"]
    if escopo is not None:
        escopo = [int(i) for i in escopo]
    if "ids" in pedido:
        f = consultas.Filtros(ids=[int(i) for i in pedido["ids"]] or [-1])
    elif "consulta" in pedido:
        f = consultas.de_parametros({str(k): str(v) for k, v in (pedido["consulta"] or {}).items()})
    else:
        raise ValueError("Pedido sem seleção de notas.")
    return consultas.ordenar(consultas.aplicar(f, tenant_id, escopo))


def registrar(db: Session, usuario: Usuario, tipo: str, pedido: dict[str, Any], *, status: str,
              total: int, tamanho: int | None = None) -> Exportacao:
    """Grava o pedido (``pendente``) ou o download já entregue (``baixado``). Não faz commit."""
    exp = Exportacao(tenant_id=usuario.tenant_id, usuario_id=usuario.id, tipo=tipo, filtros=pedido,
                     status=status, total=total, tamanho=tamanho)
    db.add(exp)
    return exp


def na_fila(db: Session, usuario: Usuario) -> list[Exportacao]:
    """Pedidos do usuário que ainda estão em preparo."""
    return list(db.scalars(select(Exportacao).where(
        Exportacao.tenant_id == usuario.tenant_id, Exportacao.usuario_id == usuario.id,
        Exportacao.status.in_(("pendente", "gerando")))))


def mesmo_pedido(exp: Exportacao, tipo: str, pedido: dict[str, Any]) -> bool:
    """O pedido em preparo é igual ao que está sendo feito agora? (clique repetido no botão)"""
    gravado = {k: v for k, v in exp.filtros.items() if k != "tentativas"} if isinstance(exp.filtros, dict) else None
    return exp.tipo == tipo and gravado == pedido


def situacao(exp: Exportacao) -> str:
    """Situação para a tela: um arquivo pronto cuja validade passou conta como expirado."""
    if exp.status == "pronto" and (exp.expira_em is None or aware(exp.expira_em) <= agora()):
        return "expirado"
    return exp.status


# ---------------- arquivos em disco ----------------

def pasta_base() -> Path:
    return get_settings().arquivos_dir / PASTA


def caminho_do_arquivo(exp: Exportacao) -> Path | None:
    """Caminho do arquivo do pedido, ou None se o nome gravado não apontar para dentro da
    pasta de exportações do próprio escritório (o banco nunca decide sozinho o que é servido)."""
    if not exp.arquivo or "\x00" in exp.arquivo:
        return None
    raiz = get_settings().arquivos_dir.resolve()
    pasta = (raiz / PASTA / str(int(exp.tenant_id))).resolve()
    try:
        alvo = (raiz / exp.arquivo).resolve()
    except (OSError, ValueError):
        return None
    if alvo.parent != pasta or not alvo.name.startswith(f"{int(exp.id)}-"):
        return None
    return alvo


def remover_arquivo(exp: Exportacao) -> None:
    alvo = caminho_do_arquivo(exp)
    if alvo is not None:
        try:
            alvo.unlink(missing_ok=True)
        except OSError:
            log.warning("Não foi possível apagar o arquivo do download %s", exp.id)


class _Leitura:
    """Conta as notas lidas da seleção e avisa, de tempos em tempos, que o trabalho segue vivo."""

    def __init__(self, documentos: Iterable[Documento], pulso: Callable[[], None]):
        self._documentos, self._pulso = documentos, pulso
        self.lidas = 0
        self.completa = False  # True quando a seleção foi lida até o fim
        self._ultimo = time.monotonic()

    def __iter__(self) -> Iterator[Documento]:
        for doc in self._documentos:
            self.lidas += 1
            if self.lidas % 50 == 0 and time.monotonic() - self._ultimo > 60:
                self._ultimo = time.monotonic()
                self._pulso()
            yield doc
        self.completa = True


def _zip_xml(db: Session, documentos: Iterable[Documento], destino: Path, incluir_eventos: bool,
             por_numero: bool, teto: int) -> tuple[int, bool]:
    """Mesmo conteúdo de ``exportacao.zip_xml``, gravado direto no disco. Devolve (notas, cortado)."""
    empresas: dict[int, Empresa | None] = {}
    usados: set[str] = set()
    n = 0
    with zipfile.ZipFile(destino, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for doc in documentos:
            if n >= teto:
                return n, True
            if not doc.completo:
                continue
            reg = db.get(DocumentoXML, doc.id)
            if reg is None:
                continue
            if doc.empresa_id not in empresas:
                empresas[doc.empresa_id] = db.get(Empresa, doc.empresa_id)
            pasta = exportacao._pasta(doc, empresas)
            nome = f"{pasta}/{exportacao._limpo(exportacao._nome_arquivo(doc, por_numero))}.xml"
            if nome in usados:
                db.expunge(reg)
                continue
            usados.add(nome)
            z.writestr(nome, descompactar(reg.conteudo))
            db.expunge(reg)
            n += 1
            if incluir_eventos:
                for ev in db.scalars(select(Evento).where(Evento.empresa_id == doc.empresa_id,
                                                          Evento.chave == doc.chave)):
                    if ev.conteudo:
                        z.writestr(f"{pasta}/{doc.chave}-evento-{ev.tp_evento}-{ev.n_seq}.xml",
                                   descompactar(ev.conteudo))
                    db.expunge(ev)
    return n, False


def _zip_pdf(db: Session, documentos: Iterable[Documento], destino: Path, teto: int) -> tuple[int, int, bool]:
    """PDF de cada nota, um por vez, direto no disco. Devolve (gerados, falhas, cortado)."""
    from .pdf import PdfIndisponivel, gerar_pdf

    usados: set[str] = set()
    ok = falhas = 0
    with zipfile.ZipFile(destino, "w", zipfile.ZIP_DEFLATED) as z:
        for doc in documentos:
            if ok + falhas >= teto:
                return ok, falhas, True
            reg = db.get(DocumentoXML, doc.id) if doc.completo else None
            if reg is None:
                falhas += 1
                continue
            try:
                pdf = gerar_pdf(doc.tipo, descompactar(reg.conteudo), cancelado=doc.situacao == "cancelada")
            except PdfIndisponivel:
                falhas += 1
                continue
            finally:
                db.expunge(reg)
            nome = f"{exportacao._limpo(exportacao._nome_arquivo(doc, True))}.pdf"
            if nome in usados:
                continue
            usados.add(nome)
            z.writestr(nome, pdf)
            ok += 1
    return ok, falhas, False


def _milhar(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def _escrever(db: Session, tipo: str, pedido: dict[str, Any], leitura: _Leitura,
              destino: Path) -> tuple[int, str | None]:
    """Gera o arquivo do pedido em ``destino``. Devolve (quantidade de notas, observação)."""
    teto = TETO[tipo]
    limitado = f"Limitado às primeiras {_milhar(teto)} notas. Refine o filtro para baixar o restante."
    if tipo == "zip_xml":
        n, cortado = _zip_xml(db, leitura, destino, pedido.get("eventos", True) is not False,
                              bool(pedido.get("por_numero")), teto)
        if n == 0:
            raise SemConteudo("Nenhuma das notas escolhidas tem XML completo.")
        return n, limitado if cortado else None
    if tipo == "zip_pdf":
        ok, falhas, cortado = _zip_pdf(db, leitura, destino, teto)
        if ok == 0:
            raise SemConteudo("Não foi possível gerar PDF das notas escolhidas.")
        notas = [limitado] if cortado else []
        if falhas:
            notas.append(f"{_milhar(falhas)} nota(s) sem PDF (sem XML completo ou tipo sem modelo de impressão).")
        return ok, " ".join(notas) or None
    if tipo in ("excel", "excel_itens"):
        gerar = exportacao.excel_itens if tipo == "excel_itens" else exportacao.excel_documentos
        dados = gerar(db, leitura)
        cortado = not leitura.completa
        n = leitura.lidas - (1 if cortado else 0)
        if n <= 0:
            raise SemConteudo("Nenhuma nota na seleção.")
        destino.write_bytes(dados)
        return n, limitado if cortado else None
    raise SemConteudo("Tipo de download desconhecido.")


# ---------------- fila em segundo plano ----------------

def _pulso(exp_id: int) -> None:
    """Renova o prazo de vida do pedido em geração (sessão própria: não mexe na leitura em curso)."""
    try:
        with SessionLocal() as db:
            db.execute(update(Exportacao).where(Exportacao.id == exp_id, Exportacao.status == "gerando")
                       .values(expira_em=agora() + PRAZO_GERANDO))
            db.commit()
    except Exception:
        log.warning("Não foi possível renovar o prazo do download %s", exp_id)


def _manter(db: Session) -> None:
    """Devolve à fila os pedidos presos em ``gerando`` e apaga os arquivos vencidos."""
    agora_ = agora()
    presos = list(db.scalars(select(Exportacao).where(Exportacao.status == "gerando",
                                                      Exportacao.expira_em < agora_)))
    for exp in presos:
        tentativas = exp.filtros.get("tentativas") if isinstance(exp.filtros, dict) else MAX_TENTATIVAS
        esgotado = int(tentativas or 0) >= MAX_TENTATIVAS
        valores: dict[str, Any] = {"status": "erro", "expira_em": None,
                                   "erro": "Não foi possível gerar o arquivo. Peça o download de novo."} \
            if esgotado else {"status": "pendente", "expira_em": None}
        db.execute(update(Exportacao).where(Exportacao.id == exp.id, Exportacao.status == "gerando",
                                            Exportacao.expira_em < agora_).values(**valores))
    vencidos = list(db.scalars(select(Exportacao).where(Exportacao.status == "pronto",
                                                        Exportacao.expira_em <= agora_)))
    for exp in vencidos:
        remover_arquivo(exp)
        exp.status, exp.arquivo = "expirado", None
    db.commit()


def _reservar(db: Session) -> Reservado | None:
    """Pega o pedido pendente mais antigo. O UPDATE condicional garante um só dono por pedido."""
    for _ in range(5):
        exp_id = db.scalar(select(Exportacao.id).where(Exportacao.status == "pendente")
                           .order_by(Exportacao.id).limit(1))
        if exp_id is None:
            db.rollback()
            return None
        r = db.execute(update(Exportacao).where(Exportacao.id == exp_id, Exportacao.status == "pendente")
                       .values(status="gerando", expira_em=agora() + PRAZO_GERANDO, erro=None))
        db.commit()
        if r.rowcount == 1:
            exp = db.get(Exportacao, exp_id, populate_existing=True)
            if exp is None:
                continue
            pedido = dict(exp.filtros) if isinstance(exp.filtros, dict) else {}
            pedido["tentativas"] = int(pedido.get("tentativas") or 0) + 1
            exp.filtros = pedido
            db.commit()
            return Reservado(exp.id, exp.tenant_id, exp.tipo, pedido)
    return None


def _encerrar(db: Session, exp_id: int, **valores: Any) -> bool:
    """Grava o desfecho só se o pedido ainda existir e ainda for deste trabalho."""
    r = db.execute(update(Exportacao).where(Exportacao.id == exp_id, Exportacao.status == "gerando")
                   .values(**valores))
    db.commit()
    return r.rowcount == 1


def _gerar(db: Session, pedido: Reservado) -> bool:
    exp_id, tenant_id = pedido.id, pedido.tenant_id
    extensao = EXTENSAO.get(pedido.tipo)
    if extensao is None:
        _encerrar(db, exp_id, status="erro", expira_em=None, erro="Tipo de download desconhecido.")
        return False
    pasta = pasta_base() / str(int(tenant_id))
    pasta.mkdir(parents=True, exist_ok=True)
    for sobra in pasta.glob(f"{int(exp_id)}-*"):  # restos de uma tentativa interrompida
        try:
            sobra.unlink()
        except OSError:
            pass
    nome = f"{int(exp_id)}-{secrets.token_hex(8)}.{extensao}"
    final, parcial = pasta / nome, pasta / (nome + ".parcial")
    try:
        consulta = consulta_do_pedido(tenant_id, pedido.filtros)
        leitura = _Leitura(db.scalars(consulta.execution_options(yield_per=200)), lambda: _pulso(exp_id))
        total, observacao = _escrever(db, pedido.tipo, pedido.filtros, leitura, parcial)
        tamanho = parcial.stat().st_size
        os.replace(parcial, final)
    except SemConteudo as e:
        db.rollback()
        parcial.unlink(missing_ok=True)
        _encerrar(db, exp_id, status="erro", expira_em=None, erro=str(e)[:500])
        return False
    except Exception:
        log.exception("Falha ao gerar o download %s", exp_id)
        db.rollback()
        try:
            parcial.unlink(missing_ok=True)
        except OSError:
            pass
        _encerrar(db, exp_id, status="erro", expira_em=None,
                  erro="Não foi possível gerar o arquivo. Peça o download de novo.")
        return False
    db.rollback()  # encerra a leitura antes de gravar o desfecho
    pronto = _encerrar(db, exp_id, status="pronto", arquivo=f"{PASTA}/{int(tenant_id)}/{nome}",
                       tamanho=tamanho, total=total, erro=(observacao or None),
                       expira_em=agora() + VALIDADE)
    if not pronto:  # pedido excluído (ou retomado por outro processo) durante a geração
        final.unlink(missing_ok=True)
    return pronto


def processar_pendentes(limite: int = 20) -> int:
    """Gera os arquivos pedidos e ainda pendentes. Devolve quantos foram concluídos."""
    concluidos = 0
    with SessionLocal() as db:
        _manter(db)
        for _ in range(limite):
            pedido = _reservar(db)
            if pedido is None:
                break
            if _gerar(db, pedido):
                concluidos += 1
            db.expunge_all()
    return concluidos


# ---------------- histórico de importações ----------------

def _mensagens(res: Resultado) -> list[str]:
    erros = [str(e)[:300] for e in res.erros]
    if res.sem_empresa:
        erros.append(f"{res.sem_empresa} arquivo(s) de empresa não cadastrada.")
    return erros


def _juntar_erros(atuais: list | None, novos: list[str]) -> list[str] | None:
    juntos = [str(e) for e in (atuais or [])]
    for e in novos:
        if e not in juntos:
            juntos.append(e)
    if len(juntos) > MAX_ERROS_IMPORTACAO:
        juntos = juntos[:MAX_ERROS_IMPORTACAO - 1] + ["Há mais erros além destes."]
    return juntos or None


def registrar_importacao(db: Session, tenant_id: int, origem: str, descricao: str, arquivos: int,
                         res: Resultado, *, usuario: Usuario | None = None, quem: str | None = None,
                         acumular: bool = False, desde: datetime | None = None) -> None:
    """Uma linha no histórico de importações. Não faz commit.

    Com ``acumular`` (API e programa de envio), soma na linha aberta pela mesma origem na
    última hora, para o histórico não ganhar uma linha por arquivo enviado.
    """
    nome = usuario.nome if usuario is not None else quem
    descricao = (descricao or "")[:250]
    erros = _mensagens(res)
    if acumular:
        limite = desde or (agora() - timedelta(hours=1))
        linha = db.scalar(select(Importacao).where(
            Importacao.tenant_id == tenant_id, Importacao.origem == origem, Importacao.descricao == descricao,
            Importacao.usuario_id.is_(None), Importacao.usuario_nome == nome, Importacao.criado_em >= limite,
        ).order_by(Importacao.id.desc()).limit(1))
        if linha is not None:
            db.execute(update(Importacao).where(Importacao.id == linha.id).values(
                arquivos=Importacao.arquivos + arquivos, novos=Importacao.novos + res.novos,
                atualizados=Importacao.atualizados + res.atualizados, eventos=Importacao.eventos + res.eventos,
                ignorados=Importacao.ignorados + res.ignorados, erros=_juntar_erros(linha.erros, erros)))
            return
    db.add(Importacao(tenant_id=tenant_id, usuario_id=usuario.id if usuario is not None else None,
                      usuario_nome=(nome or None), origem=origem, descricao=descricao, arquivos=arquivos,
                      novos=res.novos, atualizados=res.atualizados, eventos=res.eventos,
                      ignorados=res.ignorados, erros=_juntar_erros(None, erros)))
