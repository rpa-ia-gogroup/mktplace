from fastapi import FastAPI, Response, status
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.database import readiness
from app.gate_sessao import GateDeSessao
from app.routers import (
    account_performance,
    alertas,
    auth_permitido,
    b2b_revenda,
    bling_diagnostico,
    bling_oauth,
    cx_atendimento,
    cx_site,
    dre,
    expedicao,
    metas,
    ml_ldr,
    performance,
    performance_oficial,
    regioes,
    robo_anuncios,
    tiktok_abertos,
    top_produtos,
    chaves_pessoais,
    marcas_menores,
    tiktok_token_acesso,
)

app = FastAPI(
    title="Torre de Controle de Marketplaces — GoBeauté",
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

# Gate de sessao ANTES do CORS: add_middleware insere por fora, entao o CORS
# fica como camada mais externa e responde preflight/401 com cabecalhos CORS.
app.add_middleware(GateDeSessao)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Torre-Auth"],
)

app.include_router(performance.router)
app.include_router(regioes.router)
app.include_router(expedicao.router)
app.include_router(tiktok_abertos.router)
# CX-MKT-2: secao Performance da Expedicao, inerte ate' `expedicao_performance_api_enabled`.
app.include_router(performance_oficial.router)
# CX-MKT-3: LDR do ML para a faixa do topo (mesma flag da Performance).
app.include_router(ml_ldr.router)
app.include_router(ml_ldr.router_shopee)
app.include_router(dre.router)
app.include_router(b2b_revenda.router)
# T-0014: registrada, mas inerte -- responde 404 enquanto
# `performance_contas_api_enabled` estiver desligada (padrao).
app.include_router(account_performance.router)
# Aba CX (menu principal): `/api/v1/cx/*`, flag `cx_api_enabled` (ligada).
app.include_router(cx_atendimento.router)
app.include_router(cx_site.router)
app.include_router(metas.router)
app.include_router(alertas.router)
app.include_router(robo_anuncios.router)
app.include_router(auth_permitido.router)
# Top 5 produtos por marca na Gerencial (base consolidada por NF).
app.include_router(top_produtos.router)
app.include_router(marcas_menores.router)
app.include_router(chaves_pessoais.router)
# OAuth do Bling para contas novas (Denavita): link (admin) e callback (publico, state assinado).
app.include_router(bling_oauth.router)
# Diagnostico do Bling da Denavita (admin): canais, mapa de lojas e pedidos por loja e semana.
app.include_router(bling_diagnostico.router)
app.include_router(tiktok_token_acesso.router)


@app.on_event("startup")
def _aquecer_bling() -> None:
    """Mantem o cache do Bling (marcas menores) quente em segundo plano; sem credenciais, nao faz nada."""
    from app.services import bling_warm

    bling_warm.iniciar_rotina()


@app.on_event("startup")
def _aquecer_cx_tiktok() -> None:
    """Mantem a CX do TikTok (Open API) quente por dia; sem app configurado, nao faz nada."""
    from app.services import cx_tiktok_service

    cx_tiktok_service.iniciar_rotina()


@app.on_event("startup")
def _aquecer_cmv_notas() -> None:
    """Mantem o CMV pelas notas do periodo padrao da Gerencial quente (Metabase em fila)."""
    from app.services import cmv_notas_service

    cmv_notas_service.iniciar_rotina()


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    """LIVENESS: o processo esta de pe. NAO diz nada sobre o banco.

    Mantido exatamente como era, de proposito. Se `/health` passasse a exigir
    banco, uma indisponibilidade transitoria do Neon faria o Render matar e
    recriar a instancia em laco — trocaria uma degradacao por uma queda.
    """
    return {"status": "ok"}


@app.api_route("/ready", methods=["GET", "HEAD"])
def ready(response: Response):
    """READINESS: esta instancia consegue MESMO servir — inclusive o banco.

    E' ESTE o caminho que o Health Check Path do Render precisa apontar.

    Por que existe (INCIDENTE-API-DB-2, 2026-09-24): um deploy subiu com o
    engine do banco nao inicializado. `/health` respondeu 200, o Render
    promoveu a instancia, e a Torre inteira passou a devolver 503 — Shopee e
    Mercado Livre inclusive. Com o health check apontando para `/ready`, aquela
    instancia nunca teria substituido a saudavel.

    O corpo carrega SOMENTE categoria e nome de classe. Nunca URL, host,
    usuario, senha ou mensagem de excecao: o texto do `ArgumentError` do
    SQLAlchemy contem a URL inteira, e este endpoint e' publico.
    """
    pronto, detalhe = readiness()
    if not pronto:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return detalhe
