"""Aviso do robô de anúncios por estoque (DAG `marketplace_estoque_anuncios` do Airflow).

O robô (regras do plano da Nath, 02/12/2026) roda no Airflow, onde estão os tokens
dos marketplaces, e manda o resultado para a rota `POST /api/v1/alertas/anuncios-estoque`.
Aqui só se valida a entrada e se monta a DM do bot "Torre": nenhuma regra mora aqui.

Uma DM por dia e modo (chave `anuncios-estoque:<dia>:<modo>`): o DAG pode repetir sem duplicar.
O relatório também é gravado (`robo_anuncios_historico.py`) para o MCP responder por dia/canal/marca.
"""
from __future__ import annotations

from datetime import date
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.services import slack_blocks as sb

CANAIS = {"tiktok": "TikTok", "shopee": "Shopee", "ml": "ML"}
MARCAS = {"apice": "Ápice", "barbours": "Barbour's", "kokeshi": "Kokeshi", "lescent": "Lescent",
          "rituaria": "Rituária", "denavita": "Denavita"}
#: linhas por seção: o resto vira "+N" (Slack corta seção em 3000 caracteres)
MAX_LINHAS = 15


class Linha(BaseModel):
    marca: str = Field(max_length=40)
    canal: str = Field(max_length=20)
    sku: str = Field(max_length=80)
    curva: Optional[str] = Field(default=None, max_length=4)
    estoque: Optional[float] = None
    x: Optional[float] = None
    cobertura: Optional[float] = None
    motivo: str = Field(default="", max_length=200)
    anuncios: list[str] = Field(default_factory=list, max_length=20)


class Relatorio(BaseModel):
    dia: date
    modo: Literal["simulacao", "real"]
    desligar: list[Linha] = Field(default_factory=list, max_length=2000)
    alertar: list[Linha] = Field(default_factory=list, max_length=2000)
    variacao_baixa: list[Linha] = Field(default_factory=list, max_length=2000)
    # Fase 2 do robô: opcionais, o DAG atual não manda. `nao_tocou` traz o motivo (pausa manual, banido...).
    religar: list[Linha] = Field(default_factory=list, max_length=2000)
    nao_tocou: list[Linha] = Field(default_factory=list, max_length=2000)
    zerados: int = 0
    sem_base: int = 0
    ok: int = 0
    avisos: list[str] = Field(default_factory=list, max_length=20)


def chave(r: Relatorio) -> str:
    return f"anuncios-estoque:{r.dia.isoformat()}:{r.modo}"


def _n(v: Optional[float], casas: int = 0) -> str:
    if v is None:
        return "–"
    return f"{v:,.{casas}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _linha(l: Linha) -> str:
    curva = l.curva or "sem curva"
    marca = MARCAS.get(l.marca, l.marca)
    if l.motivo.startswith("componente"):  # kit que cai junto com um componente
        comp = l.motivo.split()[1] if len(l.motivo.split()) > 1 else "?"
        return f"• `{l.sku}` {marca} · {curva} — cai junto com `{comp}`"
    return (f"• `{l.sku}` {marca} · {curva} — {_n(l.estoque)} un · {_n(l.x, 1)}/dia → "
            f"*{_n(l.cobertura, 1)} dia(s)*")


def _secao(titulo: str, linhas: list[Linha]) -> list[dict]:
    if not linhas:
        return []
    # quem cai por cobertura primeiro (mais venda no topo), kits arrastados no fim
    ordenadas = sorted(linhas, key=lambda l: (l.motivo.startswith("componente"), -(l.x or 0)))
    corpo = "\n".join(_linha(l) for l in ordenadas[:MAX_LINHAS])
    if len(ordenadas) > MAX_LINHAS:
        corpo += f"\n_+{len(ordenadas) - MAX_LINHAS} outros_"
    return [sb.secao(f"*{titulo} ({len(linhas)})*\n{corpo}")]


def montar(r: Relatorio) -> sb.Mensagem:
    simulando = r.modo == "simulacao"
    verbo = "desligaria" if simulando else "desligou"
    resumo = (f"{len(r.desligar)} {verbo}, {len(r.alertar)} em alerta, {r.zerados} zerados (só aviso), "
              f"{r.ok} ok, {r.sem_base} sem base")
    titulo = (":robot_face: Robô de anúncios · " + ("simulação" if simulando else "ações")
              + f" de {r.dia:%d/%m}")
    blocos: list[dict] = [sb.titulo(titulo)]
    if simulando:
        blocos.append(sb.nota("Simulação: nada foi desligado. É o que o robô faria hoje."))
    rotulo_rel = ":large_green_circle: " + ("Religaria" if simulando else "Religou")
    pares = [(":red_circle: " + verbo.capitalize(), str(len(r.desligar)))]
    if r.religar:
        pares.append((rotulo_rel, str(len(r.religar))))
    pares += [(":warning: Alerta", str(len(r.alertar))),
              (":black_circle: Zerados (só aviso)", str(r.zerados)),
              (":white_check_mark: OK", str(r.ok))]
    blocos.append(sb.campos(*pares))
    blocos.append(sb.nota(f"{_n(r.sem_base)} sem venda suficiente para calcular"
                          + (f" · {len(r.nao_tocou)} não tocados" if r.nao_tocou else "")))
    rotulo_desl = ":red_circle: Desligaria" if simulando else ":red_circle: Desligou"
    canais = list(CANAIS) + sorted(
        {l.canal for l in r.desligar + r.religar + r.alertar + r.variacao_baixa} - set(CANAIS))
    for canal in canais:
        do_canal = lambda ls: [l for l in ls if l.canal == canal]  # noqa: E731
        desl, rel = do_canal(r.desligar), do_canal(r.religar)
        alerta, var = do_canal(r.alertar), do_canal(r.variacao_baixa)
        if not (desl or rel or alerta or var):
            continue
        blocos.append(sb.divisor())
        blocos.append(sb.secao(f"*{CANAIS.get(canal, canal)}*"))
        blocos += _secao(rotulo_desl, desl)
        blocos += _secao(rotulo_rel, rel)
        blocos += _secao(":warning: Alerta", alerta)
        blocos += _secao(":large_yellow_circle: Variação baixa (anúncio segue no ar)", var)
    if r.avisos:
        blocos.append(sb.divisor())
        blocos.append(sb.nota(*[f":information_source: {a}" for a in r.avisos]))
    return sb.Mensagem(texto=f"Robô de anúncios {r.dia:%d/%m}: {resumo}", blocos=sb.limitar(blocos))
