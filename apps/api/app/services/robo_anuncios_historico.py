"""Historico do robo de anuncios por estoque: grava o relatorio do DAG e responde por dia/canal/marca/produto.

Um registro por (dia, modo), o ultimo envio vence (`audit.robo_anuncios_relatorio`, migration 053).
Toda conta (contagens, filtro por canal/marca, dias faltando) mora aqui; o MCP so' repassa.
"""
from __future__ import annotations

import json
import unicodedata
from datetime import date, timedelta
from typing import Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.torre_anuncios_estoque import Relatorio

MAX_DIAS = 31
#: `demais` = os outros produtos do TikTok (fora de qualquer lista): existe para a busca por produto
SECOES = ("desligar", "religar", "alertar", "variacao_baixa", "nao_tocou", "demais", "zerar_proprio", "devolver_proprio")
MAX_TERMOS = 10

SQL_GRAVAR = """
INSERT INTO audit.robo_anuncios_relatorio (dia, modo, recebido_em, payload)
VALUES (:dia, :modo, CURRENT_TIMESTAMP, {payload})
ON CONFLICT (dia, modo) DO UPDATE SET payload = EXCLUDED.payload, recebido_em = EXCLUDED.recebido_em
"""
SQL_LER = """
SELECT modo, recebido_em, payload FROM audit.robo_anuncios_relatorio
 WHERE dia BETWEEN :desde AND :ate {filtro_modo} ORDER BY dia, modo
"""


def gravar(db: Session, r: Relatorio) -> None:
    """Upsert por (dia, modo). Quem chama decide o que fazer se falhar."""
    # shortcut: o cast jsonb so' vale no Postgres; o SQLite dos testes guarda o texto puro.
    payload = "CAST(:payload AS jsonb)" if db.get_bind().dialect.name == "postgresql" else ":payload"
    db.execute(text(SQL_GRAVAR.format(payload=payload)),
               # aprovação é o modo real com ok no canal: mesma linha do dia (a tabela só aceita simulacao/real)
               {"dia": r.dia, "modo": "real" if r.modo == "aprovacao" else r.modo,
                "payload": json.dumps(r.model_dump(mode="json"))})
    db.commit()


def periodo(desde: Optional[date], ate: Optional[date], hoje: date) -> tuple[date, date]:
    """Padrao: ultimos 7 dias. Devolve ValueError com texto fixo se o intervalo for invalido."""
    ate = ate or hoje
    desde = desde or ate - timedelta(days=6)
    if desde > ate:
        raise ValueError("desde depois de ate")
    if (ate - desde).days + 1 > MAX_DIAS:
        raise ValueError(f"periodo acima de {MAX_DIAS} dias")
    return desde, ate


def _plano(s: Optional[str]) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn").lower().strip()


def termos(busca: Optional[str]) -> list[str]:
    """`busca` da rota -> termos (separados por vírgula ou ponto e vírgula), sem acento nem caixa."""
    return [t for t in (_plano(x) for x in (busca or "").replace(";", ",").split(",")) if t][:MAX_TERMOS]


def _casa(linha, ts: list[str]) -> bool:
    """SKU igual a um termo, ou termo (3+ letras) dentro do nome do produto."""
    sku, nome = _plano(linha.sku), _plano(linha.nome)
    return any(t == sku or (len(t) >= 3 and t in nome) for t in ts)


def consultar(db: Session, desde: date, ate: date, canal: Optional[str] = None, marca: Optional[str] = None,
              modo: Optional[str] = None, max_linhas: int = 100, busca: Optional[str] = None) -> dict:
    ts = termos(busca)
    filtro_modo = "AND modo = :modo" if modo else ""
    params = {"desde": desde, "ate": ate, **({"modo": modo} if modo else {})}
    rows = db.execute(text(SQL_LER.format(filtro_modo=filtro_modo)), params).all()
    dias, vistos = [], set()
    for m, recebido_em, payload in rows:
        r = Relatorio.model_validate(json.loads(payload) if isinstance(payload, str) else payload)
        vistos.add(r.dia)
        filtradas = {s: [l for l in getattr(r, s)
                         if (not canal or l.canal == canal) and (not marca or l.marca == marca)
                         and (not ts or _casa(l, ts))]
                     for s in SECOES}
        # com busca, o que foi executado é só o dos produtos achados (ou de SKU igual a um termo)
        achados = {_plano(x.sku) for v in filtradas.values() for x in v} | set(ts)
        dias.append({
            "dia": r.dia.isoformat(), "modo": m, "recebido_em": str(recebido_em),
            "contagens": {**{s: len(v) for s, v in filtradas.items()},
                          "zerados": r.zerados, "sem_base": r.sem_base, "ok": r.ok},
            "linhas": {s: [l.model_dump() for l in v[:max_linhas]] for s, v in filtradas.items()},
            "cortadas": {s: len(v) - max_linhas for s, v in filtradas.items() if len(v) > max_linhas},
            "avisos": r.avisos,
            "executado": [e.model_dump() for e in r.executado
                          if (not canal or e.canal == canal) and (not marca or e.marca == marca)
                          and (not ts or any(_plano(x) in achados for x in e.skus))][:max_linhas],
        })
    todos = (desde + timedelta(days=i) for i in range((ate - desde).days + 1))
    avisos = []
    if canal or marca or ts:
        avisos.append("zerados, sem_base e ok são do dia inteiro: não separam por canal, marca nem produto.")
    if ts and not any(n for d in dias for s, n in d["contagens"].items() if s in SECOES):
        avisos.append("Nenhum produto com esse código ou nome nos relatórios do período: não é o mesmo que "
                      "estoque zerado. `demais` só existe para o TikTok e a partir do dia em que o robô passou a enviar.")
    return {"desde": desde.isoformat(), "ate": ate.isoformat(), "canal": canal, "marca": marca, "modo": modo,
            "dias": dias, "dias_sem_relatorio": [d.isoformat() for d in todos if d not in vistos],
            "avisos": avisos}
