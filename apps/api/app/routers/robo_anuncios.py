"""Historico do robo de anuncios por estoque (leitura, para o MCP da Torre e o time).

GET /api/v1/robo-anuncios  — protegida pelo mesmo gate de sessao/chave das rotas /performance
(nao esta em CAMINHOS_PUBLICOS). A gravacao e' do POST de `alertas.py`.
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps.period import today_brt
from app.services import robo_anuncios_historico as hist
from app.services.torre_anuncios_estoque import MARCAS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/robo-anuncios", tags=["robo-anuncios"])


@router.get("")
def historico(
    desde: Optional[date] = Query(None, description="AAAA-MM-DD. Padrão: 6 dias antes de `ate`."),
    ate: Optional[date] = Query(None, description="AAAA-MM-DD. Padrão: hoje (BRT)."),
    canal: Optional[Literal["ml", "shopee", "tiktok"]] = Query(None),
    marca: Optional[str] = Query(None, description="apice, barbours, kokeshi, lescent, rituaria, denavita."),
    modo: Optional[Literal["simulacao", "lista", "real"]] = Query(None, description="Padrão: os dois."),
    max_linhas: int = Query(100, ge=1, le=500, description="Linhas por seção e por dia; as contagens são completas."),
    busca: Optional[str] = Query(None, max_length=200, description="SKU exato ou parte do nome do produto; "
                                 "vários separados por vírgula. Filtra as linhas de todas as seções."),
    db: Session = Depends(get_db),
) -> dict:
    """Por dia: contagens (desligar, religar, alertar...) e as linhas filtradas por canal/marca/produto.
    `demais` são os outros produtos do TikTok, fora de qualquer lista, para a consulta por produto."""
    if marca and marca not in MARCAS:
        raise HTTPException(422, "Marca invalida.")
    try:
        desde, ate = hist.periodo(desde, ate, today_brt())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if db is None:
        raise HTTPException(503, "Banco de dados indisponivel. Verifique DATABASE_URL.")
    try:
        return hist.consultar(db, desde, ate, canal, marca, modo, max_linhas, busca)
    except Exception as exc:  # noqa: BLE001 — texto do banco nunca sai
        logger.exception("robo-anuncios: leitura falhou")
        raise HTTPException(503, "Historico do robo indisponivel.") from exc
