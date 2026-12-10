"""Captura (situação e histórico das consultas à SEFAZ) e avisos do escritório."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, lazyload

from ...config import get_settings
from ...db import agora, aware, get_db
from ...fiscal.chave import limpar_documento
from ...models import (Alerta, Certificado, ChavePendente, ConsultaLog, ControleNSU, Empresa, SerieSaida,
                       Usuario)
from ...services import captura
from ...services.registro import auditar
from ..deps import (empresas_visiveis, exigir, ids_permitidos, ip_cliente, obter_empresa, render,
                    usuario_logado, verificar_csrf, voltar)

router = APIRouter()
POR_PAGINA = 50
MAX_AVISOS_ABERTOS = 300
MAX_AVISOS_RESOLVIDOS = 100
_BR = timezone(timedelta(hours=-3))

# Serviços de documentos recebidos: (código, rótulo, campo do cadastro que liga a captura)
SERVICOS = (("nfe", "NF-e recebidas", "capt_nfe"), ("cte", "CT-e", "capt_cte"), ("nfse", "NFS-e", "capt_nfse"))
# Rótulos do histórico (inclui as rotinas de saídas, que não têm cursor de NSU)
ROTULO_SERVICO = {"nfe": "NF-e recebidas", "cte": "CT-e", "nfse": "NFS-e", "sc": "NF-e (SEF/SC)",
                  "spnfce": "NFC-e (SEFAZ/SP)", "serie": "Conferência de numeração",
                  "pendentes": "XML de notas emitidas", "svrs": "XML pelo portal da SVRS"}
# Situação: código → (rótulo, classe do selo)
SITUACOES = {"em_dia": ("Em dia", "ok"), "erro": ("Com erro", "erro"),
             "sem_certificado": ("Sem certificado", "erro"), "aguardando": ("Aguardando", "info"),
             "desligada": ("Desligada", ""), "inativa": ("Inativa", ""), "sem_serie": ("Não configurada", "")}
# Do pior para o melhor: a situação da empresa é a pior entre os serviços ligados
_ORDEM = ("sem_certificado", "erro", "aguardando", "em_dia")
FILTRO_SITUACAO = (("erro", "Com erro"), ("sem_certificado", "Sem certificado"),
                   ("aguardando", "Aguardando"), ("em_dia", "Em dia"))

RESPOSTAS = {
    "137": "Nenhum documento novo.",
    "138": "Documentos localizados.",
    "656": "Consumo indevido: a SEFAZ pediu para aguardar 1 hora.",
    "108": "Serviço da SEFAZ paralisado no momento.",
    "109": "Serviço da SEFAZ paralisado, sem previsão de retorno.",
    "593": "O CNPJ consultado é diferente do CNPJ do certificado digital.",
    "rede": "Falha de comunicação com a SEFAZ.",
    "cert": "Sem certificado digital válido.",
}
# Códigos próprios dos serviços estaduais
RESPOSTAS_SERVICO = {"sc": {"117": "Nenhum documento novo.", "118": "Documentos localizados."}}


# ---------------- regras de situação ----------------

def resposta_amigavel(cstat: str | None, motivo: str | None = None, servico: str = "") -> str:
    """Traduz a última resposta da SEFAZ para um texto que o usuário entende."""
    cstat, motivo = (cstat or "").strip(), (motivo or "").strip()
    if not cstat:
        return motivo or "Ainda não consultada."
    if cstat == "cert":
        # certificado ilegível ou escritório não marcado: o motivo já explica o que fazer
        if motivo and "sem certificado digital válido" not in motivo:
            return motivo
        return RESPOSTAS["cert"]
    proprio = RESPOSTAS_SERVICO.get(servico, {}).get(cstat) or RESPOSTAS.get(cstat)
    if proprio:
        return proprio
    if cstat == "ok":
        return motivo or "Consulta concluída."
    if cstat == "erro":
        return motivo or "A consulta falhou."
    return f"{cstat} — {motivo}" if motivo else f"Código {cstat}."


def situacao_servico(empresa: Empresa, ligado: bool, controle: ControleNSU | None, tem_certificado: bool) -> str:
    """Situação de um serviço de captura (nfe, cte, nfse) de uma empresa."""
    if not ligado:
        return "desligada"
    if not empresa.ativo:
        return "inativa"
    if (controle is not None and controle.ultimo_cstat == "cert") or not tem_certificado:
        return "sem_certificado"
    if controle is not None and (controle.ultimo_cstat == "rede" or (controle.erros_seguidos or 0) > 0):
        return "erro"
    if controle is None or controle.ultima_consulta_em is None:
        return "aguardando"
    return "em_dia"


def situacao_saidas(empresa: Empresa, estaduais: list[ControleNSU], series: list[SerieSaida], pendentes: int,
                    tem_certificado: bool) -> tuple[str, str]:
    """Situação das saídas (serviços estaduais, séries e XML pendentes) e um detalhe curto."""
    if not empresa.capt_saida:
        return "desligada", ""
    if not empresa.ativo:
        return "inativa", ""
    ativas = [s for s in series if s.ativo]
    if not estaduais and not ativas and not pendentes:
        return "sem_serie", "Nenhuma série configurada"
    partes = []
    if ativas:
        partes.append(f"{len(ativas)} série{'s' if len(ativas) != 1 else ''}")
    partes += [captura.SERVICOS.get(c.servico, c.servico) for c in estaduais]
    if pendentes:
        partes.append(f"{pendentes} aguardando XML")
    detalhe = " · ".join(partes)
    if any(c.ultimo_cstat == "cert" for c in estaduais) or not tem_certificado:
        return "sem_certificado", detalhe
    if any(c.ultimo_cstat == "rede" or (c.erros_seguidos or 0) > 0 for c in estaduais):
        return "erro", detalhe
    if not any(c.ultima_consulta_em for c in estaduais) and not any(s.ultima_varredura_em for s in ativas):
        return "aguardando", detalhe
    return "em_dia", detalhe


def situacao_geral(empresa: Empresa, codigos: list[str]) -> str:
    """Pior situação entre os serviços ligados; empresa parada fica fora dos indicadores."""
    for codigo in _ORDEM:
        if codigo in codigos:
            return codigo
    return "inativa" if not empresa.ativo else "desligada"


def _selo(codigo: str, rotulo_servico: str, dica: str = "", nota: str = "") -> dict:
    rotulo, classe = SITUACOES[codigo]
    return {"servico": rotulo_servico, "codigo": codigo, "rotulo": rotulo, "classe": classe, "dica": dica,
            "nota": nota}


def _com_problema(c: ControleNSU) -> bool:
    return c.ultimo_cstat in ("cert", "rede") or (c.erros_seguidos or 0) > 0


def montar_linha(empresa: Empresa, controles: dict[str, ControleNSU], series: list[SerieSaida], pendentes: int,
                 tem_certificado: bool, agora_: datetime) -> dict:
    """Resumo de uma empresa para o painel de captura (tudo em memória)."""
    selos, ligados = [], []
    for codigo, rotulo, campo in SERVICOS:
        c = controles.get(codigo)
        sit = situacao_servico(empresa, bool(getattr(empresa, campo)), c, tem_certificado)
        dica = resposta_amigavel(c.ultimo_cstat, c.ultimo_motivo, codigo) if c is not None and c.ultimo_cstat else ""
        selos.append(_selo(sit, rotulo, dica))
        if c is not None and empresa.ativo and getattr(empresa, campo):
            ligados.append(c)
    estaduais = [c for s, c in controles.items() if s in captura.ESTADUAIS]
    sit_saida, detalhe = situacao_saidas(empresa, estaduais, series, pendentes, tem_certificado)
    selos.append(_selo(sit_saida, "Saídas", detalhe,
                       f"{pendentes} aguardando XML" if pendentes and sit_saida not in ("desligada", "inativa") else ""))
    ativas = [s for s in series if s.ativo]
    if empresa.ativo and empresa.capt_saida:
        ligados += estaduais
    geral = situacao_geral(empresa, [s["codigo"] for s in selos])

    consultas = [aware(c.ultima_consulta_em) for c in controles.values() if c.ultima_consulta_em]
    consultas += [aware(s.ultima_varredura_em) for s in series if s.ultima_varredura_em]
    proximas = [aware(c.proxima_consulta_em) for c in ligados if c.proxima_consulta_em]
    if empresa.ativo and empresa.capt_saida:
        proximas += [aware(s.proxima_varredura_em) for s in ativas if s.proxima_varredura_em]
    proxima = min(proximas) if proximas else None

    # Última resposta: a do serviço com problema, se houver; senão a mais recente
    respondidos = [c for c in ligados if c.ultimo_cstat or c.ultima_consulta_em]
    antigo = datetime.min.replace(tzinfo=timezone.utc)
    respondidos.sort(key=lambda c: (_com_problema(c), aware(c.ultima_consulta_em) or antigo), reverse=True)
    if respondidos:
        c = respondidos[0]
        resposta = (f"{captura.SERVICOS.get(c.servico, c.servico)}: "
                    f"{resposta_amigavel(c.ultimo_cstat, c.ultimo_motivo, c.servico)}")
    elif geral == "sem_certificado":
        resposta = "Envie o certificado digital para iniciar a captura."
    elif geral == "aguardando":
        resposta = "A primeira busca começa em instantes."
    else:
        resposta = ""
    if proxima is None:
        proxima_txt = ""
    elif proxima <= agora_:
        proxima_txt = "agora"
    else:  # no mesmo dia basta a hora
        local = proxima.astimezone(_BR)
        proxima_txt = local.strftime("%H:%M" if local.date() == agora_.astimezone(_BR).date() else "%d/%m %H:%M")
    return {
        "e": empresa, "selos": selos, "geral": geral,
        "ultima": max(consultas) if consultas else None,
        "proxima": proxima, "proxima_ja": bool(proxima and proxima <= agora_), "proxima_txt": proxima_txt,
        "total": sum(c.total_docs or 0 for c in controles.values()) + sum(s.encontradas or 0 for s in series),
        "resposta": resposta,
        "pode_buscar": empresa.ativo and geral in _ORDEM and tem_certificado,
    }


# ---------------- carga dos dados (poucas consultas, montagem em memória) ----------------

def _sem_exigir_certificado() -> bool:
    return bool(get_settings().sefaz_simulado)


def _raizes_com_certificado(db: Session, tenant_id: int) -> tuple[set[str], set[str]]:
    """Documentos (e raízes de CNPJ) que têm certificado válido no escritório."""
    documentos = set(db.scalars(select(Certificado.documento).where(
        Certificado.tenant_id == tenant_id, Certificado.ativo.is_(True), Certificado.valido_ate > agora())))
    return documentos, {d[:8] for d in documentos}


def _tem_certificado(empresa: Empresa, documentos: set[str], raizes: set[str], agora_: datetime) -> bool:
    """Mesma regra de ``certificados.certificado_da_empresa``, sem consultar o banco por empresa."""
    c = empresa.certificado
    if c is not None and c.ativo and aware(c.valido_ate) > agora_:
        return True
    return empresa.raiz in raizes if len(empresa.documento) == 14 else empresa.documento in documentos


def _linhas(db: Session, usuario: Usuario) -> list[dict]:
    empresas = empresas_visiveis(db, usuario)
    if not empresas:
        return []
    t, ids = usuario.tenant_id, ids_permitidos(usuario)

    def escopo(q, coluna):
        return q if ids is None else q.where(coluna.in_(ids or [-1]))

    controles: dict[int, dict[str, ControleNSU]] = defaultdict(dict)
    for c in db.scalars(escopo(select(ControleNSU).where(ControleNSU.tenant_id == t), ControleNSU.empresa_id)):
        controles[c.empresa_id][c.servico] = c
    series: dict[int, list[SerieSaida]] = defaultdict(list)
    for s in db.scalars(escopo(select(SerieSaida).where(SerieSaida.tenant_id == t), SerieSaida.empresa_id)
                        .options(lazyload(SerieSaida.empresa)).order_by(SerieSaida.modelo, SerieSaida.serie)):
        series[s.empresa_id].append(s)
    pendentes = dict(db.execute(escopo(
        select(ChavePendente.empresa_id, func.count(ChavePendente.id)).where(
            ChavePendente.tenant_id == t, ChavePendente.resolvida.is_(False)),
        ChavePendente.empresa_id).group_by(ChavePendente.empresa_id)).all())
    agora_ = agora()
    simulado = _sem_exigir_certificado()
    documentos, raizes = (set(), set()) if simulado else _raizes_com_certificado(db, t)
    linhas = [montar_linha(e, controles.get(e.id, {}), series.get(e.id, []), pendentes.get(e.id, 0),
                           simulado or _tem_certificado(e, documentos, raizes, agora_), agora_) for e in empresas]
    # quem precisa de atenção aparece primeiro; dentro de cada grupo vale a ordem alfabética
    peso = {codigo: i for i, codigo in enumerate(_ORDEM)}
    linhas.sort(key=lambda l: peso.get(l["geral"], len(_ORDEM)))
    return linhas


# ---------------- captura: situação ----------------

@router.get("/capturas")
def painel_captura(request: Request, busca: str = "", situacao: str = "", db: Session = Depends(get_db),
                   usuario: Usuario = Depends(exigir("leitor"))):
    linhas = _linhas(db, usuario)
    contagem = {codigo: 0 for codigo in _ORDEM}
    for l in linhas:
        if l["geral"] in contagem:
            contagem[l["geral"]] += 1
    consultas = [l["ultima"] for l in linhas if l["ultima"]]
    q_novas = select(func.coalesce(func.sum(ConsultaLog.novos), 0)).where(
        ConsultaLog.tenant_id == usuario.tenant_id, ConsultaLog.iniciado_em >= agora() - timedelta(hours=24),
        ConsultaLog.servico.not_in(("pendentes", "svrs")))  # o XML baixado depois não é nota nova
    ids = ids_permitidos(usuario)
    if ids is not None:
        q_novas = q_novas.where(ConsultaLog.empresa_id.in_(ids or [-1]))
    numeros = {**contagem, "novas": db.scalar(q_novas) or 0, "ultima": max(consultas) if consultas else None}

    total = len(linhas)
    busca = busca.strip()
    if busca:
        termo, limpo = busca.lower(), limpar_documento(busca)
        linhas = [l for l in linhas if termo in l["e"].razao_social.lower()
                  or termo in (l["e"].fantasia or "").lower() or (limpo and limpo in l["e"].documento)]
    if situacao not in dict(FILTRO_SITUACAO):
        situacao = ""
    if situacao:
        linhas = [l for l in linhas if l["geral"] == situacao]
    return render(request, "capturas/situacao.html", db, linhas=linhas, n=numeros, total=total, busca=busca,
                  situacao=situacao, opcoes=FILTRO_SITUACAO, rotulos=[rotulo for _c, rotulo, _f in SERVICOS])


@router.post("/capturas/buscar", dependencies=[Depends(verificar_csrf)])
def buscar(request: Request, empresa_id: str = Form(""), db: Session = Depends(get_db),
           usuario: Usuario = Depends(exigir("operador"))):
    """Antecipa a próxima consulta de uma empresa (ou de todas), respeitando o intervalo da SEFAZ."""
    empresa_id = empresa_id.strip()
    if empresa_id:
        if not empresa_id.isdigit():
            raise HTTPException(404, "Empresa não encontrada.")
        empresas = [obter_empresa(db, usuario, int(empresa_id))]
    else:
        empresas = empresas_visiveis(db, usuario, somente_ativas=True)
    agora_ = agora()
    simulado = _sem_exigir_certificado()
    documentos, raizes = (set(), set()) if simulado else _raizes_com_certificado(db, usuario.tenant_id)
    series: dict[int, list[SerieSaida]] = defaultdict(list)
    q_series = select(SerieSaida).where(SerieSaida.tenant_id == usuario.tenant_id, SerieSaida.ativo.is_(True))
    if empresa_id:
        q_series = q_series.where(SerieSaida.empresa_id == empresas[0].id)
    for s in db.scalars(q_series.options(lazyload(SerieSaida.empresa))):
        series[s.empresa_id].append(s)

    iniciadas = aguardando = sem_certificado = 0
    for emp in empresas:
        if not emp.ativo:
            continue
        if not (simulado or _tem_certificado(emp, documentos, raizes, agora_)):
            sem_certificado += 1
            continue
        for servico, _rotulo, campo in SERVICOS:
            if not getattr(emp, campo):
                continue
            if captura.agendar_agora(db, emp, servico):
                iniciadas += 1
            else:
                aguardando += 1
        if emp.capt_saida and series.get(emp.id):
            for s in series[emp.id]:
                s.proxima_varredura_em = agora_
            iniciadas += 1
    auditar(db, "captura.buscar", usuario=usuario, ip=ip_cliente(request),
            alvo=f"empresa:{empresas[0].id}" if empresa_id else "todas",
            detalhes={"iniciadas": iniciadas, "aguardando": aguardando, "sem_certificado": sem_certificado})
    db.commit()

    def plural(n: int, um: str, varios: str) -> str:
        return f"{n} {um if n == 1 else varios}"

    if empresa_id and not empresas[0].ativo:
        return voltar("/capturas", "Esta empresa está inativa. Ative o cadastro para buscar as notas.", "erro")
    if not iniciadas and not aguardando:
        if sem_certificado:
            return voltar("/capturas", "Envie o certificado digital para buscar as notas.", "erro")
        return voltar("/capturas", "Nenhuma captura ligada para buscar.", "info")
    partes = []
    if iniciadas:
        partes.append(plural(iniciadas, "busca iniciada", "buscas iniciadas") + ".")
    if aguardando:
        partes.append(plural(aguardando, "busca aguarda", "buscas aguardam") + " o intervalo de 1 hora da SEFAZ.")
    if sem_certificado:
        partes.append(plural(sem_certificado, "empresa", "empresas") + " sem certificado.")
    return voltar("/capturas", " ".join(partes), "ok" if iniciadas else "info")


# ---------------- captura: histórico ----------------

def _dia(texto: str) -> date | None:
    try:
        return date.fromisoformat(texto.strip())
    except ValueError:
        return None


def _duracao(ms: int | None) -> str:
    ms = int(ms or 0)
    if ms < 1000:
        return f"{ms} ms"
    if ms < 60000:
        return f"{ms / 1000:.1f} s".replace(".", ",")
    return f"{ms // 60000} min {ms % 60000 // 1000} s"


def _resultado(log: ConsultaLog) -> tuple[str, str]:
    """(rótulo, classe do selo) de uma linha do histórico."""
    if not log.ok:
        return {"cert": "Sem certificado", "rede": "Falha de comunicação"}.get(log.cstat or "", "Erro"), "erro"
    if log.cstat == "656":
        return "Aguardar 1 hora", "alerta"
    if log.novos:
        return "Notas novas", "ok"
    return "Sem novidades", ""


@router.get("/capturas/historico")
def historico(request: Request, empresa: str = "", servico: str = "", resultado: str = "", de: str = "",
              ate: str = "", pagina: str = "1", db: Session = Depends(get_db),
              usuario: Usuario = Depends(exigir("leitor"))):
    t, ids = usuario.tenant_id, ids_permitidos(usuario)
    q = select(ConsultaLog).where(ConsultaLog.tenant_id == t)
    if ids is not None:
        q = q.where(ConsultaLog.empresa_id.in_(ids or [-1]))
    ativos: dict[str, str] = {}
    empresa_id = None
    if empresa.strip():
        if not empresa.strip().isdigit():
            raise HTTPException(404, "Empresa não encontrada.")
        empresa_id = obter_empresa(db, usuario, int(empresa.strip())).id
        q = q.where(ConsultaLog.empresa_id == empresa_id)
        ativos["empresa"] = str(empresa_id)
    if servico in ROTULO_SERVICO:
        q = q.where(ConsultaLog.servico == servico)
        ativos["servico"] = servico
    else:
        servico = ""
    if resultado == "erro":
        q = q.where(ConsultaLog.ok.is_(False))
    elif resultado == "novas":
        q = q.where(ConsultaLog.novos > 0)
    else:
        resultado = ""
    if resultado:
        ativos["resultado"] = resultado
    dia_de, dia_ate = _dia(de), _dia(ate)
    if dia_de:
        q = q.where(ConsultaLog.iniciado_em >= datetime.combine(dia_de, time.min, tzinfo=_BR))
        ativos["de"] = dia_de.isoformat()
    if dia_ate:
        q = q.where(ConsultaLog.iniciado_em < datetime.combine(dia_ate + timedelta(days=1), time.min, tzinfo=_BR))
        ativos["ate"] = dia_ate.isoformat()

    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    paginas = max(1, (total + POR_PAGINA - 1) // POR_PAGINA)
    pagina_ = min(max(1, int(pagina) if pagina.strip().isdigit() else 1), paginas)
    registros = list(db.scalars(q.order_by(ConsultaLog.iniciado_em.desc(), ConsultaLog.id.desc())
                                .offset((pagina_ - 1) * POR_PAGINA).limit(POR_PAGINA)))
    linhas = [{"c": c, "servico": ROTULO_SERVICO.get(c.servico, c.servico), "resultado": _resultado(c),
               "mensagem": c.mensagem or resposta_amigavel(c.cstat, None, c.servico),
               "duracao": _duracao(c.duracao_ms)} for c in registros]
    return render(request, "capturas/historico.html", db, linhas=linhas, total=total, pagina=pagina_,
                  paginas=paginas, por_pagina=POR_PAGINA, consulta=urlencode(ativos), tem_filtro=bool(ativos),
                  empresas=empresas_visiveis(db, usuario), servicos=ROTULO_SERVICO,
                  f={"empresa": empresa_id, "servico": servico, "resultado": resultado, "de": dia_de,
                     "ate": dia_ate})


# ---------------- avisos ----------------

_SEVERIDADE = {"erro": ("Erro", "erro", 0), "aviso": ("Atenção", "alerta", 1), "info": ("Informação", "info", 2)}


def _avisos(usuario: Usuario, resolvido: bool):
    q = select(Alerta).where(Alerta.tenant_id == usuario.tenant_id, Alerta.resolvido.is_(resolvido))
    ids = ids_permitidos(usuario)
    if ids is not None:  # acesso restrito: só os avisos das empresas permitidas (nunca os do escritório)
        q = q.where(Alerta.empresa_id.in_(ids or [-1]))
    return q


@router.get("/avisos")
def avisos(request: Request, aba: str = "", db: Session = Depends(get_db),
           usuario: Usuario = Depends(usuario_logado)):
    resolvidos = aba == "resolvidos"
    abertos = db.scalar(select(func.count()).select_from(_avisos(usuario, False).subquery())) or 0
    limite = MAX_AVISOS_RESOLVIDOS if resolvidos else MAX_AVISOS_ABERTOS
    lista = list(db.scalars(_avisos(usuario, resolvidos).order_by(Alerta.atualizado_em.desc(), Alerta.id.desc())
                            .limit(limite)))
    if not resolvidos:
        lista.sort(key=lambda a: _SEVERIDADE.get(a.severidade, _SEVERIDADE["aviso"])[2])  # estável: erros primeiro
    nomes = {e.id: e.nome for e in empresas_visiveis(db, usuario)} if any(a.empresa_id for a in lista) else {}
    linhas = [{"a": a, "empresa": nomes.get(a.empresa_id),
               "selo": _SEVERIDADE.get(a.severidade, _SEVERIDADE["aviso"])[:2]} for a in lista]
    return render(request, "avisos.html", db, linhas=linhas, resolvidos=resolvidos, abertos=abertos,
                  limite=limite)


@router.post("/avisos/resolver-todos", dependencies=[Depends(verificar_csrf)])
def resolver_todos(request: Request, db: Session = Depends(get_db),
                   usuario: Usuario = Depends(exigir("operador"))):
    q = update(Alerta).where(Alerta.tenant_id == usuario.tenant_id, Alerta.resolvido.is_(False))
    ids = ids_permitidos(usuario)
    if ids is not None:
        q = q.where(Alerta.empresa_id.in_(ids or [-1]))
    n = db.execute(q.values(resolvido=True, atualizado_em=agora())
                   .execution_options(synchronize_session=False)).rowcount or 0
    if n:
        auditar(db, "aviso.resolver_todos", usuario=usuario, ip=ip_cliente(request), detalhes={"quantidade": n})
    db.commit()
    if not n:
        return voltar("/avisos", "Nenhum aviso em aberto.", "info")
    return voltar("/avisos", f"{n} aviso{'s' if n != 1 else ''} marcado{'s' if n != 1 else ''} como "
                             f"resolvido{'s' if n != 1 else ''}.")


@router.post("/avisos/{aviso_id}/resolver", dependencies=[Depends(verificar_csrf)])
def resolver(request: Request, aviso_id: int, db: Session = Depends(get_db),
             usuario: Usuario = Depends(exigir("operador"))):
    a = db.get(Alerta, aviso_id)
    ids = ids_permitidos(usuario)
    if a is None or a.tenant_id != usuario.tenant_id or (ids is not None and a.empresa_id not in ids):
        raise HTTPException(404, "Aviso não encontrado.")
    if not a.resolvido:
        a.resolvido = True
        auditar(db, "aviso.resolver", usuario=usuario, ip=ip_cliente(request), alvo=f"aviso:{a.id}",
                detalhes={"tipo": a.tipo, "empresa_id": a.empresa_id})
        db.commit()
    return voltar("/avisos", "Aviso marcado como resolvido.")
