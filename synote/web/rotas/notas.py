"""Cofre de notas: listagem, detalhe, downloads, envio de XML e ações em lote."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from urllib.parse import parse_qsl, urlencode, urlparse

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ...db import agora, get_db
from ...fiscal.chave import validar_chave
from ...fiscal.soap import ErroComunicacao
from ...models import Documento, Evento, IntegracaoDominio, Usuario
from ...services import captura, consultas, exportacao, exportacoes, ingestao, saida
from ...services.captura import SemCertificado
from ...services.registro import auditar
from ..deps import (empresas_visiveis, exigir, ids_permitidos, ip_cliente, obter_empresa, pode, render,
                    usuario_logado, verificar_csrf, voltar, formulario)

router = APIRouter()
POR_PAGINA = 50


def _obter_doc(db: Session, usuario: Usuario, doc_id: int) -> Documento:
    doc = db.get(Documento, doc_id)
    ids = ids_permitidos(usuario)
    if doc is None or doc.tenant_id != usuario.tenant_id or (ids is not None and doc.empresa_id not in ids):
        raise HTTPException(404, "Nota não encontrada.")
    return doc


_ordenar = consultas.ordenar


@router.get("/notas")
def listar(request: Request, pagina: int = 1, db: Session = Depends(get_db),
           usuario: Usuario = Depends(usuario_logado)):
    f = consultas.de_parametros(request.query_params)
    if not request.query_params:
        f.de = date.today().replace(day=1) - timedelta(days=1)
        f.de = f.de.replace(day=1)  # padrão: do mês anterior até hoje
    q = consultas.aplicar(f, usuario.tenant_id, ids_permitidos(usuario))
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    soma = db.scalar(select(func.sum(q.subquery().c.valor))) if total else 0
    pagina = max(1, pagina)
    paginas = max(1, (total + POR_PAGINA - 1) // POR_PAGINA)
    pagina = min(pagina, paginas)
    docs = list(db.scalars(_ordenar(q).offset((pagina - 1) * POR_PAGINA).limit(POR_PAGINA)))
    ativos = f.ativos()
    integ = db.get(IntegracaoDominio, usuario.tenant_id)
    return render(request, "notas/lista.html", db, docs=docs, f=f, total=total, soma=soma or 0,
                  pagina=pagina, paginas=paginas, por_pagina=POR_PAGINA,
                  empresas=empresas_visiveis(db, usuario), consulta=urlencode(ativos),
                  dominio_ativo=bool(integ and integ.ativo),
                  tem_filtro=bool(set(ativos) - {"de"}) or bool(request.query_params))


@router.get("/notas/enviar")
def enviar_form(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("operador"))):
    return render(request, "notas/enviar.html", db, empresas=empresas_visiveis(db, usuario, somente_ativas=True))


@router.post("/notas/enviar", dependencies=[Depends(verificar_csrf)])
def enviar(request: Request, arquivos: list[UploadFile] = File(default=[]),
                 db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("operador"))):
    total = ingestao.Resultado()
    recebidos = 0
    nomes: list[str] = []
    permitidas = ids_permitidos(usuario)
    for arq in arquivos[:500]:
        nome = (arq.filename or "arquivo").replace("\\", "/").split("/")[-1][:200]
        nomes.append(nome)
        if not nome.lower().endswith((".xml", ".zip")):
            total.erros.append(f"{nome}: envie apenas arquivos .xml ou .zip.")
            continue
        conteudo = arq.file.read(ingestao.TAMANHO_MAX_ZIP + 1)
        if not conteudo:
            nomes.pop()
            continue
        recebidos += 1
        total.somar(ingestao.registrar_arquivo(db, usuario.tenant_id, nome, conteudo, "upload",
                                               permitidas=set(permitidas) if permitidas is not None else None))
    auditar(db, "notas.envio", usuario=usuario, ip=ip_cliente(request),
            detalhes={"arquivos": recebidos, "novos": total.novos, "atualizados": total.atualizados})
    if recebidos or total.erros:
        descricao = nomes[0] if len(nomes) == 1 else f"{len(nomes)} arquivos"
        exportacoes.registrar_importacao(db, usuario.tenant_id, "upload", descricao, len(nomes), total,
                                         usuario=usuario)
    db.commit()
    return render(request, "notas/enviar.html", db, resultado=total, recebidos=recebidos,
                  empresas=empresas_visiveis(db, usuario, somente_ativas=True))


@router.post("/notas/chave", dependencies=[Depends(verificar_csrf)])
def baixar_chave(request: Request, empresa_id: int = Form(...), chave: str = Form(""),
                 db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("operador"))):
    emp = obter_empresa(db, usuario, empresa_id)
    chave = "".join(c for c in chave if c.isalnum()).upper()
    if not validar_chave(chave):
        return voltar("/notas/enviar", "Chave de acesso inválida. Confira os 44 dígitos.", "erro")
    try:
        r = captura.baixar_por_chave(db, emp, chave)
    except (SemCertificado, ErroComunicacao) as e:
        return voltar("/notas/enviar", str(e), "erro")
    auditar(db, "notas.download_chave", usuario=usuario, ip=ip_cliente(request), alvo=chave)
    db.commit()
    return voltar("/notas/enviar" if not r["ok"] else f"/notas?busca={chave}", r["mensagem"],
                  "ok" if r["ok"] else "erro")


@router.get("/notas/{doc_id}")
def detalhe(request: Request, doc_id: int, db: Session = Depends(get_db),
            usuario: Usuario = Depends(usuario_logado)):
    doc = _obter_doc(db, usuario, doc_id)
    eventos = list(db.scalars(select(Evento).where(Evento.empresa_id == doc.empresa_id,
                                                   Evento.chave == doc.chave).order_by(Evento.ocorrido_em)))
    ref = urlparse(request.headers.get("referer", ""))
    voltar_para = "/notas" + (f"?{ref.query}" if ref.path == "/notas" and ref.query else "")
    conferente = db.get(Usuario, doc.conferido_por) if doc.conferido_por else None
    if conferente is not None and conferente.tenant_id != usuario.tenant_id:
        conferente = None
    return render(request, "notas/detalhe.html", db, doc=doc, eventos=eventos,
                  prazo=captura.prazo_manifestacao(doc), voltar_para=voltar_para,
                  conferente=conferente.nome if conferente else "")


@router.get("/notas/{doc_id}/xml")
def baixar_xml(doc_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado)):
    doc = _obter_doc(db, usuario, doc_id)
    xml = ingestao.xml_do_documento(db, doc)
    if xml is None:
        raise HTTPException(404, "O XML desta nota ainda não está disponível.")
    return Response(xml, media_type="application/xml",
                    headers={"Content-Disposition": f'attachment; filename="{doc.chave}.xml"'})


@router.get("/notas/{doc_id}/pdf")
def baixar_pdf(doc_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado)):
    from ...services.pdf import PdfIndisponivel, gerar_pdf

    doc = _obter_doc(db, usuario, doc_id)
    xml = ingestao.xml_do_documento(db, doc) if doc.completo else None
    if xml is None:
        raise HTTPException(404, "O PDF só pode ser gerado quando o XML completo estiver no cofre.")
    try:
        pdf = gerar_pdf(doc.tipo, xml, cancelado=doc.situacao == "cancelada")
    except PdfIndisponivel as e:
        raise HTTPException(422, str(e)) from e
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{doc.chave}.pdf"'})


@router.get("/eventos/{evento_id}/xml")
def baixar_evento(evento_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado)):
    ev = db.get(Evento, evento_id)
    ids = ids_permitidos(usuario)
    if ev is None or ev.tenant_id != usuario.tenant_id or (ids is not None and ev.empresa_id not in ids) \
            or not ev.conteudo:
        raise HTTPException(404)
    return Response(ingestao.descompactar(ev.conteudo), media_type="application/xml", headers={
        "Content-Disposition": f'attachment; filename="{ev.chave}-evento-{ev.tp_evento}-{ev.n_seq}.xml"'})


def _selecao(usuario: Usuario, form) -> tuple[consultas.Filtros | None, object]:
    """Documentos escolhidos: marcados (ids) ou todos os do filtro atual. Devolve (filtros, consulta)."""
    ids = ids_permitidos(usuario)
    if form.get("todos") == "1":
        f = consultas.de_parametros(dict(parse_qsl(str(form.get("consulta") or ""))))
    else:
        marcados = [int(v) for v in form.getlist("ids") if str(v).isdigit()][:5000]
        if not marcados:
            return None, None
        f = consultas.Filtros(ids=marcados)
    return f, _ordenar(consultas.aplicar(f, usuario.tenant_id, ids))


def _baixar_lote(db: Session, usuario: Usuario, qual: str, f: consultas.Filtros, q, form, retorno: str,
                 ip: str):
    """ZIP de XML, ZIP de PDF e planilhas: na hora até o limiar; acima dele, em segundo plano."""
    tipo = exportacoes.ACOES[qual]
    selecionadas = db.scalar(select(func.count()).select_from(q.order_by(None).subquery())) or 0
    if selecionadas == 0:
        return voltar(retorno, "Nenhuma nota na seleção.", "erro")
    opcoes = {"eventos": form.get("eventos") != "0", "por_numero": qual == "zip_numero"} \
        if tipo == "zip_xml" else {}
    pedido = exportacoes.descrever_pedido(f, ids_permitidos(usuario), **opcoes)

    if selecionadas > exportacoes.LIMIAR[tipo]:
        fila = exportacoes.na_fila(db, usuario)
        if any(exportacoes.mesmo_pedido(p, tipo, pedido) for p in fila):
            return voltar("/downloads", "Este arquivo já está sendo preparado. Ele aparece aqui quando ficar pronto.",
                          "info")
        if len(fila) >= exportacoes.MAX_NA_FILA:
            return voltar("/downloads", "Você já tem vários arquivos em preparo. Aguarde um deles ficar pronto.",
                          "erro")
        exportacoes.registrar(db, usuario, tipo, pedido, status="pendente", total=selecionadas)
        auditar(db, "notas.download_pedido", usuario=usuario, ip=ip,
                detalhes={"tipo": tipo, "quantidade": selecionadas})
        db.commit()
        return voltar("/downloads", "O arquivo está sendo preparado. Ele aparece aqui quando ficar pronto.",
                      "info")

    if tipo == "zip_xml":
        arq, n = exportacao.zip_xml(db, db.scalars(q.execution_options(yield_per=500)),
                                    incluir_eventos=opcoes["eventos"], por_numero=opcoes["por_numero"])
        if n == 0:
            return voltar(retorno, "Nenhuma das notas escolhidas tem XML completo para baixar.", "erro")
        tamanho = arq.seek(0, 2)
        arq.seek(0)
        exportacoes.registrar(db, usuario, tipo, pedido, status="baixado", total=n, tamanho=tamanho)
        auditar(db, "notas.download_zip", usuario=usuario, ip=ip, detalhes={"quantidade": n})
        db.commit()
        return StreamingResponse(iter(lambda: arq.read(1024 * 256), b""), media_type="application/zip",
                                 headers={"Content-Disposition": f'attachment; filename="synote-xml-{n}.zip"'})
    if tipo == "zip_pdf":
        buf, ok, _falhas = exportacao.zip_pdf(db, db.scalars(q.limit(exportacao.MAX_PDF_ZIP)))
        if ok == 0:
            return voltar(retorno, "Não foi possível gerar PDF das notas escolhidas.", "erro")
        dados = buf.getvalue()
        exportacoes.registrar(db, usuario, tipo, pedido, status="baixado", total=ok, tamanho=len(dados))
        auditar(db, "notas.download_pdf", usuario=usuario, ip=ip, detalhes={"quantidade": ok})
        db.commit()
        return Response(dados, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="synote-pdf-{ok}.zip"'})
    docs = db.scalars(q.execution_options(yield_per=500))
    dados = exportacao.excel_itens(db, docs) if qual == "itens" else exportacao.excel_documentos(db, docs)
    exportacoes.registrar(db, usuario, tipo, pedido, status="baixado", total=selecionadas, tamanho=len(dados))
    auditar(db, f"notas.relatorio_{qual}", usuario=usuario, ip=ip)
    db.commit()
    nome = "synote-itens.xlsx" if qual == "itens" else "synote-notas.xlsx"
    return Response(dados, headers={"Content-Disposition": f'attachment; filename="{nome}"'},
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def _conferir(db: Session, usuario: Usuario, qual: str, q, retorno: str, ip: str):
    """Marca ou desmarca a conferência das notas escolhidas (uma só gravação, sem carregar as notas)."""
    marcar = qual == "conferir"
    escolhidas = q.order_by(None).with_only_columns(Documento.id)
    pendente = Documento.conferido_em.is_(None) if marcar else Documento.conferido_em.is_not(None)
    r = db.execute(
        update(Documento).where(Documento.tenant_id == usuario.tenant_id, Documento.id.in_(escolhidas), pendente)
        .values(conferido_em=agora() if marcar else None, conferido_por=usuario.id if marcar else None,
                atualizado_em=Documento.atualizado_em)  # conferir não conta como alteração do documento
        .execution_options(synchronize_session=False))
    n = r.rowcount or 0
    if n:
        auditar(db, f"notas.{qual}", usuario=usuario, ip=ip, detalhes={"quantidade": n})
    db.commit()
    if marcar:
        if n == 0:
            return voltar(retorno, "As notas escolhidas já estavam conferidas.", "info")
        return voltar(retorno, "Nota marcada como conferida." if n == 1 else f"{n} notas marcadas como conferidas.")
    if n == 0:
        return voltar(retorno, "Nenhuma das notas escolhidas estava conferida.", "info")
    return voltar(retorno, "Conferência desmarcada." if n == 1 else f"Conferência desmarcada em {n} notas.")


@router.post("/notas/acao", dependencies=[Depends(verificar_csrf)])
def acao(request: Request, form=Depends(formulario), db: Session = Depends(get_db),
         usuario: Usuario = Depends(usuario_logado)):
    qual = str(form.get("acao") or "")
    retorno = "/notas" + (f"?{form.get('consulta')}" if form.get("consulta") else "")
    origem = str(form.get("voltar") or "")
    if origem.startswith("/notas/") and origem[7:].isdigit():
        retorno = origem  # ação disparada na tela da própria nota
    f, q = _selecao(usuario, form)
    if q is None:
        return voltar(retorno, "Selecione ao menos uma nota.", "erro")
    ip = ip_cliente(request)

    if qual in exportacoes.ACOES:
        return _baixar_lote(db, usuario, qual, f, q, form, retorno, ip)

    # ---- ações que alteram dados: exigem operador ----
    if not pode(usuario, "operador"):
        raise HTTPException(403, "Você não tem permissão para esta ação.")
    if qual in ("conferir", "desconferir"):
        return _conferir(db, usuario, qual, q, retorno, ip)
    docs = list(db.scalars(q.limit(1000)))
    por_empresa: dict[int, list[Documento]] = defaultdict(list)
    for d in docs:
        por_empresa[d.empresa_id].append(d)

    if qual.startswith("manifestar:"):
        tipo = qual.split(":", 1)[1]
        if tipo != "ciencia" and not pode(usuario, "gerente"):
            raise HTTPException(403, "A manifestação conclusiva é feita por gerentes e administradores.")
        justificativa = str(form.get("justificativa") or "")
        if tipo == "nao_realizada" and len(justificativa.strip()) < 15:
            return voltar(retorno, "Informe a justificativa (mínimo de 15 caracteres).", "erro")
        ok = falhas = 0
        erro_txt = ""
        for emp_id, lista in por_empresa.items():
            emp = obter_empresa(db, usuario, emp_id)
            try:
                res = captura.manifestar(db, emp, lista, tipo, justificativa, usuario, ip)
            except (SemCertificado, ErroComunicacao, ValueError) as e:
                falhas += len(lista)
                erro_txt = str(e)
                continue
            ok += sum(1 for r in res if r["ok"])
            ruins = [r for r in res if not r["ok"]]
            falhas += len(ruins)
            if ruins:
                erro_txt = ruins[0]["motivo"]
        if ok == 0 and falhas == 0:
            return voltar(retorno, "A manifestação vale só para NF-e recebidas.", "erro")
        msg = f"{ok} nota(s) manifestada(s)." + (f" {falhas} não aceita(s): {erro_txt[:160]}" if falhas else "")
        return voltar(retorno, msg, "ok" if ok else "erro")

    if qual == "verificar":
        conferidas = mudou = 0
        for emp_id, lista in por_empresa.items():
            emp = obter_empresa(db, usuario, emp_id)
            antes = {d.id: d.situacao for d in lista}
            try:
                res = saida.verificar_situacao(db, emp, lista)
            except (SemCertificado, ErroComunicacao) as e:
                return voltar(retorno, str(e), "erro")
            conferidas += len(res)
            mudou += sum(1 for d in lista if antes[d.id] != d.situacao)
        return voltar(retorno, f"{conferidas} nota(s) conferida(s) na SEFAZ; {mudou} mudaram de situação.")

    if qual == "dominio":
        from ...services import dominio

        try:
            r = dominio.enviar_documentos(db, usuario.tenant_id, docs)
            db.commit()
        except dominio.ErroDominio as e:
            db.rollback()
            return voltar(retorno, str(e), "erro")
        return voltar(retorno, f"Domínio: {r.get('enviados', 0)} enviada(s), {r.get('erros', 0)} com erro, "
                               f"{r.get('ignorados', 0)} ignorada(s).", "ok" if r.get("enviados") else "erro")

    raise HTTPException(400, "Ação desconhecida.")
