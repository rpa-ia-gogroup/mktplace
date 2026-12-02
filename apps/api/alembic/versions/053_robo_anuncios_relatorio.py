"""Historico do robo de anuncios por estoque — um relatorio por (dia, modo).

POR QUE
-------
O DAG `marketplace_estoque_anuncios` (Airflow) manda o resultado do dia para
`POST /api/v1/alertas/anuncios-estoque`, que hoje so' vira DM no Slack. Sem historico, ninguem
responde "quantos SKUs foram desligados e por que, quantos religados, quais em alerta" por dia,
canal ou marca. O MCP da Torre (`torre_robo_anuncios`) le esta tabela.

O QUE MUDA
----------
Tabela nova `audit.robo_anuncios_relatorio` (dia, modo, recebido_em, payload jsonb), unica por
(dia, modo): o ultimo envio do dia vence. `payload` e' o Relatorio inteiro (sem tokens nem dado
pessoal: marca, canal, SKU, curva, estoque, cobertura, motivo e codigos de anuncio).
Nenhuma tabela existente e' tocada.

APLICACAO
---------
Manual no Neon (`alembic upgrade 053`), ANTES do deploy da API.
"""
from alembic import op

revision = "053"
down_revision = "052"
branch_labels = None
depends_on = None

UPGRADE_SQL = [
    """
    CREATE TABLE IF NOT EXISTS audit.robo_anuncios_relatorio (
        id          BIGSERIAL PRIMARY KEY,
        dia         DATE NOT NULL,
        modo        TEXT NOT NULL CHECK (modo IN ('simulacao', 'real')),
        recebido_em TIMESTAMPTZ NOT NULL DEFAULT now(),
        payload     JSONB NOT NULL,
        CONSTRAINT uq_robo_anuncios_relatorio_dia_modo UNIQUE (dia, modo)
    )
    """,
]

DOWNGRADE_SQL = ["DROP TABLE IF EXISTS audit.robo_anuncios_relatorio"]


def upgrade() -> None:
    for stmt in UPGRADE_SQL:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_SQL:
        op.execute(stmt)
