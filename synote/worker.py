"""Worker: agenda e executa as capturas automáticas.

Pode rodar embutido no processo web (padrão em desenvolvimento) ou separado:
``python -m synote worker``. Várias instâncias podem rodar ao mesmo tempo: cada
tarefa é "reservada" no banco antes de executar.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from sqlalchemy import delete, select, update

from .config import get_settings
from .db import SessionLocal, agora
from .models import (ChavePendente, ControleNSU, DominioEmpresa, Empresa, IntegracaoDominio, Sessao, Tenant,
                     SerieSaida, TokenSenha)
from .services import captura, certificados, exportacoes, ingestao, rotinas, saida

log = logging.getLogger("synote.worker")
_SERVICOS = {"nfe": Empresa.capt_nfe, "cte": Empresa.capt_cte, "nfse": Empresa.capt_nfse}
RESERVA_MINUTOS = 20


_ESCRITORIO_ATIVO = Empresa.tenant_id.in_(select(Tenant.id).where(Tenant.ativo.is_(True)))

def _garantir_controles() -> None:
    """Cria o cursor de NSU para empresas novas (primeira captura imediata)."""
    with SessionLocal() as db:
        for servico, flag in _SERVICOS.items():
            existentes = select(ControleNSU.empresa_id).where(ControleNSU.servico == servico)
            for emp in db.scalars(select(Empresa).where(Empresa.ativo.is_(True), _ESCRITORIO_ATIVO, flag.is_(True),
                                                        Empresa.id.not_in(existentes)).limit(500)):
                db.add(ControleNSU(tenant_id=emp.tenant_id, empresa_id=emp.id, servico=servico,
                                   proxima_consulta_em=agora()))
        db.commit()


def _reservar_capturas(limite: int) -> list[tuple[int, str]]:
    tarefas = []
    with SessionLocal() as db:
        agora_ = agora()
        q = (select(ControleNSU).join(Empresa, Empresa.id == ControleNSU.empresa_id)
             .where(Empresa.ativo.is_(True), _ESCRITORIO_ATIVO, ControleNSU.proxima_consulta_em <= agora_)
             .order_by(ControleNSU.proxima_consulta_em).limit(limite * 3))
        for c in db.scalars(q):
            emp = db.get(Empresa, c.empresa_id)
            campo = "capt_saida" if c.servico in captura.ESTADUAIS else f"capt_{c.servico}"
            if not getattr(emp, campo, False):
                continue
            reservado = db.execute(
                update(ControleNSU).where(ControleNSU.id == c.id, ControleNSU.proxima_consulta_em <= agora_)
                .values(proxima_consulta_em=agora_ + timedelta(minutes=RESERVA_MINUTOS)))
            db.commit()
            if reservado.rowcount:
                tarefas.append((c.empresa_id, c.servico))
            if len(tarefas) >= limite:
                break
    return tarefas


def _reservar_saidas(limite: int) -> list[int]:
    empresas: list[int] = []
    with SessionLocal() as db:
        agora_ = agora()
        q = (select(SerieSaida.empresa_id).join(Empresa, Empresa.id == SerieSaida.empresa_id)
             .where(Empresa.ativo.is_(True), _ESCRITORIO_ATIVO, Empresa.capt_saida.is_(True), SerieSaida.ativo.is_(True),
                    SerieSaida.proxima_varredura_em <= agora_).distinct().limit(limite))
        for emp_id in db.scalars(q):
            reservado = db.execute(
                update(SerieSaida).where(SerieSaida.empresa_id == emp_id, SerieSaida.ativo.is_(True),
                                         SerieSaida.proxima_varredura_em <= agora_)
                .values(proxima_varredura_em=agora_ + timedelta(minutes=RESERVA_MINUTOS)))
            db.commit()
            if reservado.rowcount:
                empresas.append(emp_id)
    return empresas


def _reservar_pendentes(limite: int) -> list[int]:
    """Empresas com notas de saída localizadas que ainda aguardam o XML completo."""
    empresas: list[int] = []
    with SessionLocal() as db:
        agora_ = agora()
        devidas = (ChavePendente.resolvida.is_(False),
                   (ChavePendente.proxima_tentativa_em.is_(None)) | (ChavePendente.proxima_tentativa_em <= agora_))
        q = (select(ChavePendente.empresa_id).join(Empresa, Empresa.id == ChavePendente.empresa_id)
             .where(Empresa.ativo.is_(True), _ESCRITORIO_ATIVO, *devidas).distinct().limit(limite))
        for emp_id in db.scalars(q):
            reservado = db.execute(update(ChavePendente).where(ChavePendente.empresa_id == emp_id, *devidas)
                                   .values(proxima_tentativa_em=agora_ + timedelta(minutes=RESERVA_MINUTOS)))
            db.commit()
            if reservado.rowcount:
                empresas.append(emp_id)
    return empresas


def _executar_pendentes(empresa_id: int) -> None:
    with SessionLocal() as db:
        emp = db.get(Empresa, empresa_id)
        if emp is None:
            return
        try:
            inicio = time.monotonic()
            r = saida.baixar_pendentes(db, emp)
            portal = r.get("portal")
            if portal and (portal["tentadas"] or portal["cstat"]) and not portal.get("suspenso"):
                captura.registrar_consulta(
                    db, emp, "svrs", inicio, portal["ok"], portal["cstat"],
                    f"{portal['baixadas']} de {portal['tentadas']} XML baixado(s) pelo portal da SVRS."
                    + (f" {portal['motivo']}" if portal["motivo"] and not portal["baixadas"] else ""),
                    ingestao.Resultado(novos=int(portal["baixadas"])))
                db.commit()
            baixadas = int(r.get("baixadas") or 0) - int(portal["baixadas"] if portal else 0)
            if baixadas > 0:
                log.info("Saídas %s: %s XML baixados", emp.documento, baixadas)
                total = ingestao.Resultado(novos=baixadas)
                captura.registrar_consulta(db, emp, "pendentes", inicio, True, None,
                                           f"{baixadas} XML de notas emitidas baixado(s).", total)
                db.commit()
        except Exception:
            db.rollback()
            log.exception("Falha ao baixar XML pendentes da empresa %s", empresa_id)


def _executar_captura(empresa_id: int, servico: str) -> None:
    with SessionLocal() as db:
        emp = db.get(Empresa, empresa_id)
        if emp is None:
            return
        try:
            r = captura.capturar(db, emp, servico)
            if r.get("novos") or r.get("atualizados"):
                log.info("Captura %s %s: %s novos, %s atualizados", servico, emp.documento,
                         r.get("novos"), r.get("atualizados"))
        except Exception:
            db.rollback()
            log.exception("Falha na captura %s da empresa %s", servico, empresa_id)


def _executar_saida(empresa_id: int) -> None:
    with SessionLocal() as db:
        emp = db.get(Empresa, empresa_id)
        if emp is None:
            return
        try:
            inicio = time.monotonic()
            r = saida.varrer_empresa(db, emp)
            if r.get("encontradas"):
                log.info("Saídas %s: %s notas encontradas", emp.documento, r["encontradas"])
            total = ingestao.Resultado(novos=int(r.get("encontradas") or 0))
            captura.registrar_consulta(db, emp, "serie", inicio, True, None,
                                       f"Numeração conferida: {total.novos} nota(s) localizada(s).", total)
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Falha na varredura de saídas da empresa %s", empresa_id)


def _enviar_dominio() -> None:
    """Envio automático ao Domínio: pela API ou gravando os XML na pasta configurada."""
    try:
        from .services import dominio
    except ImportError:
        return
    with SessionLocal() as db:
        for integ in db.scalars(select(IntegracaoDominio).where(
                IntegracaoDominio.ativo.is_(True), IntegracaoDominio.envio_automatico.is_(True),
                IntegracaoDominio.tenant_id.in_(select(Tenant.id).where(Tenant.ativo.is_(True))),
                IntegracaoDominio.modo == "pasta")):
            try:
                res = dominio.exportar_pendentes_para_pasta(db, integ)
                db.commit()
                if res["erros"]:
                    log.warning("Envio para a pasta do Domínio com %s falha(s) (escritório %s)",
                                res["erros"], integ.tenant_id)
            except Exception:
                db.rollback()
                log.exception("Falha ao gravar na pasta do Domínio (escritório %s)", integ.tenant_id)
        for integ in db.scalars(select(IntegracaoDominio).where(
                IntegracaoDominio.ativo.is_(True), IntegracaoDominio.envio_automatico.is_(True),
                IntegracaoDominio.tenant_id.in_(select(Tenant.id).where(Tenant.ativo.is_(True))),
                IntegracaoDominio.modo == "api")):
            if not db.scalar(select(DominioEmpresa.empresa_id).where(
                    DominioEmpresa.tenant_id == integ.tenant_id, DominioEmpresa.ativo.is_(True)).limit(1)):
                continue
            try:
                docs = dominio.pendentes_para_envio(db, integ.tenant_id, limite=200)
                if docs:
                    dominio.enviar_documentos(db, integ.tenant_id, docs)
                    db.commit()
            except Exception:
                db.rollback()
                log.exception("Falha no envio automático ao Domínio (escritório %s)", integ.tenant_id)


def _manutencao() -> None:
    with SessionLocal() as db:
        db.execute(delete(Sessao).where(Sessao.expira_em <= agora()))
        db.execute(delete(TokenSenha).where(TokenSenha.expira_em <= agora() - timedelta(days=1)))
        certificados.verificar_vencimentos(db)
        captura.agendar_estaduais(db)
        db.commit()
        try:
            rotinas.manutencao(db)
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Falha nas rotinas periódicas")


def _exportacoes() -> None:
    try:
        exportacoes.processar_pendentes()
    except Exception:
        log.exception("Falha ao gerar downloads em segundo plano")


def executar(parar: threading.Event) -> None:
    s = get_settings()
    log.info("Worker iniciado (%s threads, SEFAZ %s).", s.worker_threads,
             "SIMULADA" if s.sefaz_simulado else ("produção" if s.sefaz_ambiente == 1 else "homologação"))
    ultima_manutencao = 0.0
    ultimo_dominio = 0.0
    exportando = None
    em_curso: set = set()
    with ThreadPoolExecutor(max_workers=s.worker_threads, thread_name_prefix="synote") as pool:
        while not parar.is_set():
            try:
                em_curso = {f for f in em_curso if not f.done()}
                livres = max(0, s.worker_threads * 2 - len(em_curso))
                if livres:
                    _garantir_controles()
                    for emp_id, servico in _reservar_capturas(livres):
                        em_curso.add(pool.submit(_executar_captura, emp_id, servico))
                    for emp_id in _reservar_saidas(max(1, livres // 2)):
                        em_curso.add(pool.submit(_executar_saida, emp_id))
                    for emp_id in _reservar_pendentes(max(1, livres // 2)):
                        em_curso.add(pool.submit(_executar_pendentes, emp_id))
                if exportando is None or exportando.done():
                    exportando = pool.submit(_exportacoes)
                if time.monotonic() - ultimo_dominio > 600:
                    ultimo_dominio = time.monotonic()
                    em_curso.add(pool.submit(_enviar_dominio))
                if time.monotonic() - ultima_manutencao > 3600:
                    ultima_manutencao = time.monotonic()
                    _manutencao()
            except Exception:
                log.exception("Erro no ciclo do worker")
            parar.wait(s.worker_intervalo_segundos)
    log.info("Worker encerrado.")


def iniciar_em_segundo_plano():
    """Sobe o worker em uma thread; devolve a função que o encerra."""
    parar = threading.Event()
    t = threading.Thread(target=executar, args=(parar,), name="synote-worker", daemon=True)
    t.start()
    return parar.set
