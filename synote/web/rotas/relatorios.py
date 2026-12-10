"""Relatórios fiscais a partir das notas guardadas."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from ...db import get_db
from ...models import Usuario
from ...services import relatorios as svc
from ...services.registro import auditar
from ..deps import empresas_visiveis, ids_permitidos, ip_cliente, obter_empresa, render, usuario_logado

router = APIRouter()

VISOES = (("resumo", "Resumo"), ("cfop", "Por CFOP"), ("uf", "Por UF"), ("parceiros", "Fornecedores e clientes"),
          ("impostos", "Impostos por mês"), ("canceladas", "Canceladas e denegadas"), ("numeracao", "Numeração"),
          ("produtos", "Produtos (NCM)"))
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _quantidade(valor) -> str:
    """Quantidade com até 4 casas, no formato brasileiro."""
    txt = f"{float(valor or 0):,.4f}".rstrip("0").rstrip(".")
    return txt.replace(",", "X").replace(".", ",").replace("X", ".")


@router.get("/relatorios")
def relatorios(request: Request, visao: str = "resumo", formato: str = "", db: Session = Depends(get_db),
               usuario: Usuario = Depends(usuario_logado)):
    if visao not in dict(VISOES):
        visao = "resumo"
    f = svc.filtros_de(request.query_params)
    if f.empresa_id:
        obter_empresa(db, usuario, f.empresa_id)  # 404 fora do escritório ou das empresas permitidas
    planilha = formato == "xlsx"
    dados = svc.calcular(visao, db, usuario.tenant_id, ids_permitidos(usuario), f, completo=planilha)
    if planilha:
        conteudo = svc.excel(db, visao, dados)
        auditar(db, "relatorios.excel", usuario=usuario, ip=ip_cliente(request),
                detalhes={"visao": visao, **f.ativos()})
        db.commit()
        nome = f"synote-relatorio-{visao}-{f.de:%Y%m%d}-{f.ate:%Y%m%d}.xlsx"
        return Response(conteudo, media_type=_XLSX,
                        headers={"Content-Disposition": f'attachment; filename="{nome}"'})
    ativos = f.ativos()
    periodo = {k: v for k, v in ativos.items() if k != "operacao"}
    return render(request, "relatorios/index.html", db, visao=visao, visoes=VISOES, f=f, dados=dados,
                  empresas=empresas_visiveis(db, usuario), filtros_qs=urlencode(ativos),
                  periodo=urlencode(periodo), impostos=svc.IMPOSTOS, quantidade=_quantidade)
