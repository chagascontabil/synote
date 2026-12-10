"""Empresas (CNPJ/CPF), certificados digitais e captura de saídas."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...db import get_db
from ...fiscal.certificado import ErroCertificado
from ...fiscal.chave import UF_CODIGO, limpar_documento, validar_documento
from ...models import (Certificado, ChavePendente, ControleNSU, Documento, Empresa, SerieSaida, Tenant, Usuario)
from ...services import captura, certificados, saida
from ...services.registro import auditar
from ..deps import (empresas_visiveis, exigir, ip_cliente, obter_empresa, render, usuario_logado,
                    verificar_csrf, voltar, pode, ids_permitidos)

router = APIRouter()
UFS = sorted(UF_CODIGO)
SERVICOS = (("nfe", "NF-e recebidas", "capt_nfe"), ("cte", "CT-e", "capt_cte"), ("nfse", "NFS-e", "capt_nfse"))


def _limite_empresas(db: Session, usuario: Usuario) -> bool:
    maximo = usuario.tenant.max_empresas or 0
    if not maximo:
        return True
    atual = db.scalar(select(func.count(Empresa.id)).where(Empresa.tenant_id == usuario.tenant_id)) or 0
    return atual < maximo


@router.get("/empresas")
def listar(request: Request, busca: str = "", db: Session = Depends(get_db),
           usuario: Usuario = Depends(usuario_logado)):
    empresas = empresas_visiveis(db, usuario)
    if busca.strip():
        termo, limpo = busca.strip().lower(), limpar_documento(busca)
        empresas = [e for e in empresas if termo in e.razao_social.lower() or termo in (e.fantasia or "").lower()
                    or (limpo and limpo in e.documento)]
    contagem = dict(db.execute(select(Documento.empresa_id, func.count(Documento.id))
                               .where(Documento.tenant_id == usuario.tenant_id).group_by(Documento.empresa_id)).all())
    linhas = [{"e": e, "cert": certificados.situacao(e.certificado), "notas": contagem.get(e.id, 0)}
              for e in empresas]
    return render(request, "empresas/lista.html", db, linhas=linhas, busca=busca)


@router.get("/empresas/nova")
def nova_form(request: Request, cnpj: str = "", db: Session = Depends(get_db),
              usuario: Usuario = Depends(exigir("gerente"))):
    """Formulário de cadastro. Com ``?cnpj=``, já vem preenchido com o cadastro público do CNPJ."""
    dados: dict = {}
    erro = None
    if cnpj.strip():
        from ...fiscal.chave import validar_cnpj
        from ...services import cnpj as consulta_cnpj
        from .parceiros import limite_consulta

        doc = limpar_documento(cnpj)[:20]
        dados["documento"] = doc
        if len(doc) != 14 or not validar_cnpj(doc):
            erro = "Informe um CNPJ válido para buscar os dados."
        else:
            cadastro = None
            if limite_consulta.permitir(f"u{usuario.id}"):
                cadastro = consulta_cnpj.consultar(db, doc)
                db.commit()
            else:
                cadastro = consulta_cnpj.guardado(db, doc)
            if cadastro is None:
                erro = "Não foi possível buscar os dados agora. Preencha os campos abaixo."
            else:
                dados.update(razao_social=cadastro.razao_social or "", fantasia=cadastro.fantasia or "",
                             uf=cadastro.uf if cadastro.uf in UF_CODIGO else "")
    return render(request, "empresas/form.html", db, empresa=None, ufs=UFS, dados=dados, erro=erro)


def _validar(dados: dict) -> str | None:
    if not validar_documento(dados["documento"]):
        return "CNPJ ou CPF inválido."
    if len(dados["razao_social"]) < 2:
        return "Informe a razão social."
    if dados["uf"] not in UF_CODIGO:
        return "Escolha a UF."
    return None


def _dados_form(documento, razao_social, fantasia, uf, ie, im, codigo_erp) -> dict:
    return {"documento": limpar_documento(documento), "razao_social": " ".join(razao_social.split())[:250],
            "fantasia": " ".join(fantasia.split())[:250], "uf": uf.upper()[:2], "ie": ie.strip()[:20],
            "im": im.strip()[:20], "codigo_erp": codigo_erp.strip()[:30]}


@router.post("/empresas/nova", dependencies=[Depends(verificar_csrf)])
def nova(request: Request, documento: str = Form(""), razao_social: str = Form(""), fantasia: str = Form(""),
         uf: str = Form(""), ie: str = Form(""), im: str = Form(""), codigo_erp: str = Form(""),
         db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("gerente"))):
    dados = _dados_form(documento, razao_social, fantasia, uf, ie, im, codigo_erp)
    erro = _validar(dados)
    if not erro and not _limite_empresas(db, usuario):
        erro = "O limite de empresas do seu plano foi atingido."
    if not erro and db.scalar(select(Empresa.id).where(Empresa.tenant_id == usuario.tenant_id,
                                                       Empresa.documento == dados["documento"])):
        erro = "Esta empresa já está cadastrada."
    if erro:
        return render(request, "empresas/form.html", db, status_code=400, empresa=None, ufs=UFS,
                      dados=dados, erro=erro)
    emp = Empresa(tenant_id=usuario.tenant_id, **{k: (v or None) if k in ("fantasia", "ie", "im", "codigo_erp")
                                                 else v for k, v in dados.items()})
    db.add(emp)
    db.flush()
    certificados.certificado_da_empresa(db, emp)
    auditar(db, "empresa.criar", usuario=usuario, ip=ip_cliente(request), alvo=f"empresa:{emp.id}",
            detalhes={"documento": emp.documento})
    db.commit()
    return voltar(f"/empresas/{emp.id}", "Empresa cadastrada.")


@router.get("/empresas/{empresa_id}")
def detalhe(request: Request, empresa_id: int, db: Session = Depends(get_db),
            usuario: Usuario = Depends(usuario_logado)):
    emp = obter_empresa(db, usuario, empresa_id)
    controles = {c.servico: c for c in db.scalars(select(ControleNSU).where(ControleNSU.empresa_id == emp.id))}
    series = list(db.scalars(select(SerieSaida).where(SerieSaida.empresa_id == emp.id)
                             .order_by(SerieSaida.modelo, SerieSaida.serie)))
    faltantes = {s.id: saida.numeros_faltantes(db, emp, s.modelo, s.serie)[:40] for s in series}
    pendentes = db.scalar(select(func.count(ChavePendente.id)).where(
        ChavePendente.empresa_id == emp.id, ChavePendente.resolvida.is_(False))) or 0
    total = db.scalar(select(func.count(Documento.id)).where(Documento.empresa_id == emp.id)) or 0
    cert = certificados.certificado_da_empresa(db, emp)
    db.commit()
    return render(request, "empresas/detalhe.html", db, empresa=emp, controles=controles, series=series,
                  faltantes=faltantes, pendentes=pendentes, total=total, cert=cert,
                  escritorio=captura.escritorio_de(db, usuario.tenant_id),
                  cert_sit=certificados.situacao(cert), servicos=SERVICOS)


@router.get("/empresas/{empresa_id}/editar")
def editar_form(request: Request, empresa_id: int, db: Session = Depends(get_db),
                usuario: Usuario = Depends(exigir("gerente"))):
    emp = obter_empresa(db, usuario, empresa_id)
    return render(request, "empresas/form.html", db, empresa=emp, ufs=UFS, eh_escritorio=_eh_escritorio(db, emp), dados={
        "documento": emp.documento, "razao_social": emp.razao_social, "fantasia": emp.fantasia or "",
        "uf": emp.uf, "ie": emp.ie or "", "im": emp.im or "", "codigo_erp": emp.codigo_erp or ""})


@router.post("/empresas/{empresa_id}/editar", dependencies=[Depends(verificar_csrf)])
def editar(request: Request, empresa_id: int, razao_social: str = Form(""), fantasia: str = Form(""),
           uf: str = Form(""), ie: str = Form(""), im: str = Form(""), codigo_erp: str = Form(""),
           capt_nfe: str = Form(""), capt_cte: str = Form(""), capt_nfse: str = Form(""),
           capt_saida: str = Form(""), ciencia: str = Form(""), ativo: str = Form(""),
           escritorio: str = Form(""),
           db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("gerente"))):
    emp = obter_empresa(db, usuario, empresa_id)
    dados = _dados_form(emp.documento, razao_social, fantasia, uf, ie, im, codigo_erp)
    erro = _validar(dados)
    if erro:
        return render(request, "empresas/form.html", db, status_code=400, empresa=emp, ufs=UFS,
                      eh_escritorio=_eh_escritorio(db, emp), dados=dados, erro=erro)
    emp.razao_social, emp.fantasia, emp.uf = dados["razao_social"], dados["fantasia"] or None, dados["uf"]
    emp.ie, emp.im, emp.codigo_erp = dados["ie"] or None, dados["im"] or None, dados["codigo_erp"] or None
    emp.capt_nfe, emp.capt_cte, emp.capt_nfse = bool(capt_nfe), bool(capt_cte), bool(capt_nfse)
    emp.capt_saida, emp.ativo = bool(capt_saida), bool(ativo)
    emp.manifestacao_auto = "ciencia" if ciencia else ""
    if pode(usuario, "admin"):
        escritorio_ = db.get(Tenant, usuario.tenant_id)
        if escritorio:
            escritorio_.documento = emp.documento
        elif escritorio_.documento == emp.documento:
            escritorio_.documento = None
    auditar(db, "empresa.editar", usuario=usuario, ip=ip_cliente(request), alvo=f"empresa:{emp.id}")
    db.commit()
    return voltar(f"/empresas/{emp.id}", "Alterações salvas.")


def _eh_escritorio(db: Session, emp: Empresa) -> bool:
    return db.scalar(select(Tenant.documento).where(Tenant.id == emp.tenant_id)) == emp.documento


@router.post("/empresas/{empresa_id}/excluir", dependencies=[Depends(verificar_csrf)])
def excluir(request: Request, empresa_id: int, confirmar: str = Form(""), db: Session = Depends(get_db),
            usuario: Usuario = Depends(exigir("admin"))):
    emp = obter_empresa(db, usuario, empresa_id)
    if limpar_documento(confirmar) != emp.documento:
        return voltar(f"/empresas/{emp.id}", "Para excluir, digite o CNPJ/CPF da empresa.", "erro")
    auditar(db, "empresa.excluir", usuario=usuario, ip=ip_cliente(request), alvo=f"empresa:{emp.id}",
            detalhes={"documento": emp.documento, "razao_social": emp.razao_social})
    db.delete(emp)
    db.commit()
    return voltar("/empresas", "Empresa e notas excluídas.")


@router.post("/empresas/{empresa_id}/buscar", dependencies=[Depends(verificar_csrf)])
def buscar_agora(request: Request, empresa_id: int, db: Session = Depends(get_db),
                 usuario: Usuario = Depends(exigir("operador"))):
    emp = obter_empresa(db, usuario, empresa_id)
    agendadas = 0
    for servico, _rotulo, campo in SERVICOS:
        if getattr(emp, campo) and captura.agendar_agora(db, emp, servico):
            agendadas += 1
    from ...db import agora

    for serie in db.scalars(select(SerieSaida).where(SerieSaida.empresa_id == emp.id, SerieSaida.ativo.is_(True))):
        serie.proxima_varredura_em = agora()
    db.commit()
    if agendadas:
        return voltar(f"/empresas/{emp.id}", "Busca iniciada. As notas aparecem em instantes.")
    return voltar(f"/empresas/{emp.id}",
                  "A SEFAZ só permite uma nova consulta a cada hora. A próxima busca já está agendada.", "info")


@router.post("/empresas/{empresa_id}/saidas", dependencies=[Depends(verificar_csrf)])
def configurar_saida(request: Request, empresa_id: int, chave: str = Form(""),
                           arquivo: UploadFile | None = File(default=None), db: Session = Depends(get_db),
                           usuario: Usuario = Depends(exigir("gerente"))):
    emp = obter_empresa(db, usuario, empresa_id)
    xml = arquivo.file.read(5 * 1024 * 1024) if arquivo is not None and arquivo.filename else b""
    chave = "".join(c for c in chave if c.isalnum()).upper()
    if not xml and not chave:
        return voltar(f"/empresas/{emp.id}#saidas", "Envie o XML de uma nota de saída ou informe a chave.", "erro")
    try:
        serie = saida.configurar_serie(db, emp, xml=xml or None, chave=chave or None)
    except saida.NotaBaseInvalida as e:
        db.rollback()
        return voltar(f"/empresas/{emp.id}#saidas", str(e), "erro")
    auditar(db, "saida.configurar", usuario=usuario, ip=ip_cliente(request), alvo=f"empresa:{emp.id}",
            detalhes={"modelo": serie.modelo, "serie": serie.serie, "a_partir_de": serie.ultimo_numero})
    db.commit()
    return voltar(f"/empresas/{emp.id}#saidas",
                  f"Série {serie.serie} configurada. A busca começa a partir da nota {serie.ultimo_numero + 1}.")


@router.post("/empresas/{empresa_id}/saidas/{serie_id}/remover", dependencies=[Depends(verificar_csrf)])
def remover_serie(empresa_id: int, serie_id: int, db: Session = Depends(get_db),
                  usuario: Usuario = Depends(exigir("gerente"))):
    emp = obter_empresa(db, usuario, empresa_id)
    serie = db.get(SerieSaida, serie_id)
    if serie is None or serie.empresa_id != emp.id:
        raise HTTPException(404)
    db.delete(serie)
    db.commit()
    return voltar(f"/empresas/{emp.id}#saidas", "Série removida.")


# ---------------- certificados ----------------

@router.get("/certificados")
def certs(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("operador"))):
    q = select(Certificado).where(Certificado.tenant_id == usuario.tenant_id, Certificado.ativo.is_(True))
    proprias = ids_permitidos(usuario)
    if proprias is not None:  # acesso restrito: só os certificados das empresas permitidas
        q = q.where(Certificado.id.in_(select(Empresa.certificado_id).where(Empresa.id.in_(proprias or [-1]))))
    lista = list(db.scalars(q.order_by(Certificado.valido_ate)))
    usos = dict(db.execute(select(Empresa.certificado_id, func.count(Empresa.id))
                           .where(Empresa.tenant_id == usuario.tenant_id).group_by(Empresa.certificado_id)).all())
    linhas = [{"c": c, "sit": certificados.situacao(c), "empresas": usos.get(c.id, 0)} for c in lista]
    return render(request, "certificados.html", db, linhas=linhas, ufs=UFS)


@router.post("/certificados", dependencies=[Depends(verificar_csrf)])
def cert_enviar(request: Request, arquivo: UploadFile = File(...), senha: str = Form(""),
                      uf: str = Form(""), db: Session = Depends(get_db),
                      usuario: Usuario = Depends(exigir("gerente"))):
    pfx = arquivo.file.read(certificados.TAMANHO_MAX_PFX + 1)
    try:
        cert = certificados.salvar(db, usuario.tenant_id, pfx, senha, usuario, ip_cliente(request))
    except ErroCertificado as e:
        db.rollback()
        return voltar("/certificados", str(e), "erro")
    mensagem = f"Certificado de {cert.titular} guardado."
    # Cadastra a empresa automaticamente quando ainda não existe
    existe = db.scalar(select(Empresa.id).where(Empresa.tenant_id == usuario.tenant_id,
                                                Empresa.documento == cert.documento))
    if not existe and uf.upper() in UF_CODIGO and _limite_empresas(db, usuario):
        emp = Empresa(tenant_id=usuario.tenant_id, documento=cert.documento, razao_social=cert.titular,
                      uf=uf.upper(), certificado_id=cert.id)
        db.add(emp)
        mensagem += " Empresa cadastrada e captura iniciada."
    elif not existe:
        mensagem += " Cadastre a empresa para iniciar a captura."
    db.commit()
    return voltar("/certificados", mensagem)


@router.post("/certificados/{cert_id}/excluir", dependencies=[Depends(verificar_csrf)])
def cert_excluir(request: Request, cert_id: int, db: Session = Depends(get_db),
                 usuario: Usuario = Depends(exigir("admin"))):
    cert = db.get(Certificado, cert_id)
    if cert is None or cert.tenant_id != usuario.tenant_id:
        raise HTTPException(404)
    auditar(db, "certificado.excluir", usuario=usuario, ip=ip_cliente(request), alvo=f"certificado:{cert.id}",
            detalhes={"titular": cert.titular, "documento": cert.documento})
    db.delete(cert)
    db.commit()
    return voltar("/certificados", "Certificado excluído. As notas já capturadas continuam no cofre.")
