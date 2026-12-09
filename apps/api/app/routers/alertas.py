"""Alertas do bot "Torre", disparados pelos crons do GoDeploy.

Mapa completo: `docs/torre_bot_alertas.md`. Todas chamadas pelo app
`torre-alerta-gatilho` (`infra/godeploy/torre-alerta-gatilho`):

  POST /api/v1/alertas/expedicao-vencidos  A1, a cada 15 min (`alerta_vencidos.py`)
  POST /api/v1/alertas/criticos            A2 + A3, a cada 15 min (`torre_alertas.py`)
  POST /api/v1/alertas/report-diario       R1, as 8h de Brasilia (`torre_report.py`)
  POST /api/v1/alertas/expedicao-dia       A5 (?momento=manha, 9h) e A6 (?momento=corte,
                                           15h30) (`torre_expedicao_dia.py`)
  POST /api/v1/alertas/anuncios-estoque    robô de anúncios: chamada pelo DAG do Airflow
                                           (`torre_anuncios_estoque.py`), não pelo GoDeploy;
                                           grava o histórico (`robo_anuncios_historico.py`)

O envio que nao se repete mora em `app/services/slack_dm.py`.

Fica fora de `app/routers/expedicao.py`, que e' SOMENTE GET por contrato.

Ordem das checagens: nada e' lido antes de a anterior passar.
  1. segredo nao configurado -> 503 (rota desligada);
  2. `X-Alerta-Token` ausente ou diferente -> 401;
  3. banco indisponivel -> 503;
  4. sem `simular` e sem token do Slack ou destinatarios -> 503;
  5. Slack recusou -> 502 (o GoDeploy tenta de novo; quem ja' recebeu e' pulado).
Mensagens FIXAS: nada da entrada nem da excecao volta na resposta.
"""
from __future__ import annotations

import hmac
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, get_db
from app.deps.period import today_brt
from app.services import datamart_leitura, robo_anuncios_historico
from app.services import full_impacto_service as impacto_svc
from app.services import full_slow_moving_service as slow_svc
from app.services import oportunidades_service as oport_svc
from app.services import (
    torre_alertas,
    torre_anuncios_estoque,
    torre_anuncios_ordens,
    torre_expedicao_dia,
    torre_report,
)
from app.services.alerta_vencidos import EVENTO, avaliar
from app.services.slack_dm import (
    Item,
    SlackFalhou,
    enviar_dm_sem_repetir,
    enviar_itens_sem_repetir,
    postar_no_canal_sem_repetir,
    postar_ou_atualizar_cartao,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/alertas", tags=["alertas"])


def _autorizado(recebido: Optional[str]) -> bool:
    esperado = settings.alerta_webhook_secret.get_secret_value()
    return bool(recebido) and hmac.compare_digest(
        recebido.encode("utf-8"), esperado.encode("utf-8"))


@router.post("/expedicao-vencidos")
def disparar_alerta_vencidos(
    simular: bool = Query(False, description="Avalia e devolve a mensagem sem enviar."),
    x_alerta_token: Optional[str] = Header(None, alias="X-Alerta-Token"),
    db: Session = Depends(get_db),
) -> dict:
    if not settings.alerta_webhook_secret.get_secret_value():
        raise HTTPException(503, "Alerta nao configurado.")
    if not _autorizado(x_alerta_token):
        raise HTTPException(401, "Nao autorizado.")
    if db is None:
        raise HTTPException(503, "Banco de dados indisponivel.")
    token = settings.slack_bot_token.get_secret_value()
    destinatarios = settings.expedicao_alerta_destinatarios_list
    if not simular and not (token and destinatarios):
        raise HTTPException(503, "Envio nao configurado.")

    a = avaliar(db, agora=datetime.now(timezone.utc))
    corpo = {"canal": a.canal, "situacao": a.situacao, "evento": a.evento,
             "enviados": 0, "ja_tinham": 0}
    if simular:
        corpo["mensagem"], corpo["blocos"] = a.mensagem, a.blocos
        return corpo
    if a.situacao != EVENTO:
        return corpo
    try:
        r = enviar_dm_sem_repetir(token, destinatarios, a.mensagem, a.chave, blocos=a.blocos)
    except SlackFalhou as exc:
        # `SlackFalhou` nunca carrega o token; mesmo assim so' o metodo/erro vai ao log.
        logger.warning("alerta de vencidos: Slack falhou (%s)", exc)
        raise HTTPException(502, "Slack recusou o envio.") from None
    corpo["enviados"], corpo["ja_tinham"] = r.enviados, r.ja_tinham
    logger.info("alerta de vencidos: %s, enviados=%d, ja_tinham=%d",
                a.evento, r.enviados, r.ja_tinham)
    return corpo


def _conferir(x_alerta_token: Optional[str], db, simular: bool) -> tuple[str, list[str]]:
    """Checagens 1 a 4 do docstring, na mesma ordem. Devolve (token, destinatarios)."""
    if not settings.alerta_webhook_secret.get_secret_value():
        raise HTTPException(503, "Alerta nao configurado.")
    if not _autorizado(x_alerta_token):
        raise HTTPException(401, "Nao autorizado.")
    if db is None:
        raise HTTPException(503, "Banco de dados indisponivel.")
    token = settings.slack_bot_token.get_secret_value()
    destinatarios = settings.expedicao_alerta_destinatarios_list
    if not simular and not (token and destinatarios):
        raise HTTPException(503, "Envio nao configurado.")
    return token, destinatarios


def _enviar(nome: str, token: str, destinatarios: list[str], itens: list[Item], montar) -> dict:
    try:
        r = enviar_itens_sem_repetir(token, destinatarios, itens, montar)
    except SlackFalhou as exc:
        logger.warning("%s: Slack falhou (%s)", nome, exc)
        raise HTTPException(502, "Slack recusou o envio.") from None
    logger.info("%s: itens=%d, enviados=%d, ja_tinham=%d", nome, len(itens), r.enviados, r.ja_tinham)
    return {"enviados": r.enviados, "ja_tinham": r.ja_tinham}


@router.post("/criticos")
def disparar_alertas_criticos(
    simular: bool = Query(False, description="Avalia e devolve a mensagem sem enviar."),
    x_alerta_token: Optional[str] = Header(None, alias="X-Alerta-Token"),
    db: Session = Depends(get_db),
) -> dict:
    """A2 (LDR acima do teto) e A3 (performance oficial da Kokeshi)."""
    token, destinatarios = _conferir(x_alerta_token, db, simular)
    a = torre_alertas.avaliar_criticos(db, agora=datetime.now(timezone.utc))
    corpo = {"itens": len(a.itens), "chaves": [i.chave for i in a.itens],
             "canais_indisponiveis": a.canais_indisponiveis,
             "saude_indisponivel": a.saude_indisponivel, "enviados": 0, "ja_tinham": 0}
    if simular:
        m = torre_alertas.montar_mensagem_criticos(a.itens) if a.itens else None
        corpo["mensagem"], corpo["blocos"] = (m.texto, m.blocos) if m else (None, None)
        return corpo
    if not a.itens:
        return corpo
    corpo.update(_enviar("alertas criticos", token, destinatarios, a.itens,
                         torre_alertas.montar_mensagem_criticos))
    return corpo


def _oportunidades_do_report(db: Session) -> list[str]:
    """OPORTUNIDADES-1: top 3 do grupo para o report. Falha = secao vazia; o report sai igual."""
    try:
        ml, shopee = settings.ml_full_stock_api_enabled, settings.shopee_fbs_stock_enabled

        def impacto() -> dict:
            # Sessao propria: o impacto abre transacao so' leitura, e a do report ja' fez consultas.
            if SessionLocal is None:
                raise RuntimeError("sem banco")
            with SessionLocal() as s:
                return impacto_svc.get_impacto_ruptura(s, ml_ligado=ml, shopee_ligado=shopee)

        r = oport_svc.get_oportunidades(
            impacto,
            lambda: slow_svc.get_slow_moving(datamart_leitura.consultar, hoje=today_brt(), lookups=lambda: None).model_dump())
        return torre_report.linhas_oportunidades(r["geral"])
    except Exception as exc:  # noqa: BLE001 -- oportunidade e' extra no report
        logger.warning("report diario: oportunidades fora (%s)", type(exc).__name__)
        return []


@router.post("/report-diario")
def disparar_report_diario(
    simular: bool = Query(False, description="Monta e devolve o report sem enviar."),
    x_alerta_token: Optional[str] = Header(None, alias="X-Alerta-Token"),
    db: Session = Depends(get_db),
) -> dict:
    """R1: resumo de ontem (GMV, avancos, problemas). Uma vez por dia por pessoa."""
    token, destinatarios = _conferir(x_alerta_token, db, simular)
    try:
        dados = torre_report.ler_dados(db, agora=datetime.now(timezone.utc))
    except Exception as exc:  # noqa: BLE001 — motivo fixo; o texto nunca sai
        logger.warning("report diario: leitura falhou (%s)", type(exc).__name__)
        raise HTTPException(503, "Dados indisponiveis.") from None
    rep = torre_report.compor_report(dados)
    rep.oportunidades = _oportunidades_do_report(db)
    texto = torre_report.montar_mensagem(rep)
    msg = torre_report.montar_blocos(rep)
    corpo = {"dia": rep.ontem.isoformat(), "avancos": len(rep.avancos),
             "problemas": len(rep.problemas), "enviados": 0, "ja_tinham": 0}
    if simular:
        corpo["mensagem"], corpo["blocos"] = texto, msg.blocos
        return corpo
    item = Item(torre_report.chave_do_report(rep), texto)
    corpo.update(_enviar("report diario", token, destinatarios, [item], lambda _novos: msg))
    return corpo


@router.post("/expedicao-dia")
def disparar_expedicao_dia(
    momento: str = Query(..., description="`manha` (vencem hoje) ou `corte` (corte da coleta)."),
    simular: bool = Query(False, description="Monta e devolve a mensagem sem enviar."),
    x_alerta_token: Optional[str] = Header(None, alias="X-Alerta-Token"),
    db: Session = Depends(get_db),
) -> dict:
    """A5/A6: o que vence hoje na Expedicao. Uma vez por dia e momento por pessoa."""
    token, destinatarios = _conferir(x_alerta_token, db, simular)
    if momento not in torre_expedicao_dia.MOMENTOS:
        raise HTTPException(422, "Momento invalido. Use manha ou corte.")
    leitura = torre_expedicao_dia.ler_dia(db, agora=datetime.now(timezone.utc))
    par = torre_expedicao_dia.item(leitura, momento)
    corpo = {"momento": momento, "dia": leitura.hoje.isoformat(),
             "canais": [c.canal for c in leitura.canais],
             "canais_indisponiveis": leitura.indisponiveis,
             "vencem_hoje": sum(c.total_hoje() for c in leitura.canais),
             "enviados": 0, "ja_tinham": 0}
    if simular:
        corpo["mensagem"], corpo["blocos"] = (par[1].texto, par[1].blocos) if par else (None, None)
        return corpo
    if par is None:
        return corpo
    item, msg = par
    corpo.update(_enviar(f"expedicao dia ({momento})", token, destinatarios, [item],
                         lambda _novos: msg))
    return corpo


@router.post("/anuncios-estoque")
def disparar_anuncios_estoque(
    relatorio: torre_anuncios_estoque.Relatorio,
    simular: bool = Query(False, description="Monta e devolve a mensagem sem enviar nem gravar."),
    x_alerta_token: Optional[str] = Header(None, alias="X-Alerta-Token"),
    db: Session = Depends(get_db),
) -> dict:
    """Resultado do robô de anúncios (Airflow) vira DM. Uma por dia e modo por pessoa.

    Mesmas checagens das outras rotas. Antes da DM grava o relatório (upsert por dia+modo, o último
    vence) para o histórico do MCP; falha de banco só é logada, a DM sai igual.
    Destinatários próprios (`ANUNCIOS_ESTOQUE_DESTINATARIOS`), não os da Expedição.
    O recorte TikTok vai também para o canal do projeto (`ANUNCIOS_ESTOQUE_CANAL_TIKTOK`), uma vez
    por chave; DM e canal são independentes: se um falhar o outro sai, e a rota responde 502.
    Rodada de hora em hora (`novidades`): só o que mudou; sem mudança (no todo ou só no TikTok), não
    sai mensagem, mas o histórico grava o relatório inteiro do mesmo jeito.
    Modo aprovação: depois da mensagem, um cartão no canal para cada proposta do TikTok (uma vez por
    dia e produto); o clique é do bot, e a resposta conta quantos cartões saíram (`cartoes`).
    """
    if not settings.alerta_webhook_secret.get_secret_value():
        raise HTTPException(503, "Alerta nao configurado.")
    if not _autorizado(x_alerta_token):
        raise HTTPException(401, "Nao autorizado.")
    token = settings.slack_bot_token.get_secret_value()
    destinatarios = settings.anuncios_estoque_destinatarios_list
    if not simular and not (token and destinatarios):
        raise HTTPException(503, "Envio nao configurado.")
    msg = torre_anuncios_estoque.mensagem(torre_anuncios_estoque.para_dm(relatorio))   # None: rodada da hora sem novidade
    corpo = {"dia": relatorio.dia.isoformat(), "modo": relatorio.modo,
             "desligar": len(relatorio.desligar), "alertar": len(relatorio.alertar),
             "enviados": 0, "ja_tinham": 0}
    cartoes = [torre_anuncios_estoque.cartao(p) for p in relatorio.propostas if p.canal == "tiktok"]
    if simular:
        corpo["mensagem"], corpo["blocos"] = (msg.texto, msg.blocos) if msg else (None, None)
        corpo["cartoes"] = [c.blocos for c in cartoes]
        return corpo
    try:
        if db is None:
            raise RuntimeError("sem banco")
        robo_anuncios_historico.gravar(db, relatorio)
    except Exception as exc:  # noqa: BLE001 -- historico e' extra, a DM nao pode depender dele
        logger.warning("anuncios-estoque: nao gravou o historico (%s)", type(exc).__name__)
        if db is not None:
            db.rollback()
    falhas: list[str] = []
    try:
        if msg:
            r = enviar_dm_sem_repetir(token, destinatarios, msg.texto, torre_anuncios_estoque.chave(relatorio),
                                      blocos=msg.blocos, reserva=msg.reserva)
            corpo.update(enviados=r.enviados, ja_tinham=r.ja_tinham)
    except SlackFalhou as exc:
        falhas.append(str(exc))
    canal = settings.anuncios_estoque_canal_tiktok
    tiktok = torre_anuncios_estoque.recorte(relatorio, "tiktok") if canal else None
    msg_canal = tiktok and torre_anuncios_estoque.para_todos(torre_anuncios_estoque.mensagem(tiktok))
    if msg_canal:
        try:
            corpo["canal"] = postar_no_canal_sem_repetir(
                token, canal, msg_canal.texto, torre_anuncios_estoque.chave(tiktok), blocos=msg_canal.blocos,
                reserva=msg_canal.reserva)
        except SlackFalhou as exc:
            falhas.append(str(exc))
    if canal and cartoes:   # depois da mensagem: quem lê vê o contexto e logo abaixo os pedidos de ok
        corpo["cartoes"], corpo["cartoes_atualizados"] = 0, 0
        for p, c in zip((p for p in relatorio.propostas if p.canal == "tiktok"), cartoes):
            try:   # proposta reenviada com cartão ainda sem clique: o cartão é refeito no lugar
                feito = postar_ou_atualizar_cartao(
                    token, canal, c.texto, torre_anuncios_estoque.chave_proposta(relatorio.dia, p), blocos=c.blocos)
            except SlackFalhou as exc:
                falhas.append(str(exc))
                continue
            corpo["cartoes"] += feito == "postou"
            corpo["cartoes_atualizados"] += feito == "atualizou"
    if falhas:
        logger.warning("anuncios-estoque: Slack falhou (%s)", "; ".join(falhas))
        raise HTTPException(502, "Slack recusou o envio.") from None
    return corpo


@router.post("/anuncios-estoque/erro")
def avisar_erro_anuncios_estoque(
    erro: torre_anuncios_estoque.Erro,
    x_alerta_token: Optional[str] = Header(None, alias="X-Alerta-Token"),
) -> dict:
    """O robô de anúncios parou com erro (o DAG chama antes de levantar a falha): vai só na DM dos
    destinatários do robô (usuário, 09/12: o canal do projeto fala só de TikTok, erro pode ser de
    qualquer canal). Uma mensagem por tentativa; a mesma chamada repetida não duplica."""
    if not settings.alerta_webhook_secret.get_secret_value():
        raise HTTPException(503, "Alerta nao configurado.")
    if not _autorizado(x_alerta_token):
        raise HTTPException(401, "Nao autorizado.")
    token, destinatarios = settings.slack_bot_token.get_secret_value(), settings.anuncios_estoque_destinatarios_list
    if not (token and destinatarios):
        raise HTTPException(503, "Envio nao configurado.")
    msg = torre_anuncios_estoque.montar_erro(erro)
    try:
        postou = enviar_dm_sem_repetir(token, destinatarios, msg.texto, torre_anuncios_estoque.chave_erro(erro),
                                       blocos=msg.blocos).enviados > 0
    except SlackFalhou as exc:
        logger.warning("anuncios-estoque/erro: Slack falhou (%s)", exc)
        raise HTTPException(502, "Slack recusou o envio.") from None
    return {"postou": postou}


@router.post("/anuncios-estoque/vigia")
def vigiar_anuncios_estoque(
    x_alerta_token: Optional[str] = Header(None, alias="X-Alerta-Token"),
    db: Session = Depends(get_db),
) -> dict:
    """Cobra o relatório do dia (cron do GoDeploy, 9h30 de Brasília). O aviso de erro do DAG não
    pega o robô que nem roda ou morre no meio: se hoje não chegou relatório nenhum, avisa na DM dos
    destinatários do robô, uma vez por dia. Sem conseguir ler o histórico responde 503 e não alarma no escuro."""
    if not settings.alerta_webhook_secret.get_secret_value():
        raise HTTPException(503, "Alerta nao configurado.")
    if not _autorizado(x_alerta_token):
        raise HTTPException(401, "Nao autorizado.")
    token, destinatarios = settings.slack_bot_token.get_secret_value(), settings.anuncios_estoque_destinatarios_list
    if not (token and destinatarios):
        raise HTTPException(503, "Envio nao configurado.")
    if db is None:
        raise HTTPException(503, "Banco de dados indisponivel.")
    hoje = today_brt()
    try:
        chegou = not robo_anuncios_historico.consultar(db, hoje, hoje, max_linhas=0)["dias_sem_relatorio"]
    except Exception as exc:  # noqa: BLE001 -- texto do banco nunca sai
        logger.exception("anuncios-estoque/vigia: leitura falhou")
        raise HTTPException(503, "Historico do robo indisponivel.") from exc
    corpo = {"dia": hoje.isoformat(), "relatorio": chegou, "enviados": 0, "ja_tinham": 0}
    if chegou:
        return corpo
    msg = torre_anuncios_estoque.montar_sem_relatorio(hoje)
    try:
        r = enviar_dm_sem_repetir(token, destinatarios, msg.texto, f"anuncios-estoque-vigia:{hoje.isoformat()}",
                                  blocos=msg.blocos)
    except SlackFalhou as exc:
        logger.warning("anuncios-estoque/vigia: Slack falhou (%s)", exc)
        raise HTTPException(502, "Slack recusou o envio.") from None
    corpo.update(enviados=r.enviados, ja_tinham=r.ja_tinham)
    return corpo


def _canal_das_ordens(x_alerta_token: Optional[str]) -> tuple[str, str]:
    if not settings.alerta_webhook_secret.get_secret_value():
        raise HTTPException(503, "Alerta nao configurado.")
    if not _autorizado(x_alerta_token):
        raise HTTPException(401, "Nao autorizado.")
    token, canal = settings.slack_bot_token.get_secret_value(), settings.anuncios_estoque_canal_tiktok
    if not (token and canal):
        raise HTTPException(503, "Envio nao configurado.")
    return token, canal


@router.post("/anuncios-estoque/ordens")
def ler_ordens_anuncios_estoque(
    x_alerta_token: Optional[str] = Header(None, alias="X-Alerta-Token"),
) -> dict:
    """Ordens ao robô confirmadas no canal do projeto (clique em Confirmar no cartão do agente). O DAG
    de ordens chama de tempos em tempos: a Torre devolve o que falta executar e recusa na thread a
    confirmação de quem não está em `ANUNCIOS_ESTOQUE_ORDENS_AUTORIZADOS`."""
    token, canal = _canal_das_ordens(x_alerta_token)
    autorizados = {u.strip() for u in settings.anuncios_estoque_ordens_autorizados.split(",") if u.strip()}
    try:
        ordens = torre_anuncios_ordens.ler_ordens(token, canal, autorizados, datetime.now(timezone.utc).timestamp())
    except SlackFalhou as exc:
        logger.warning("anuncios-estoque/ordens: Slack falhou (%s)", exc)
        raise HTTPException(502, "Slack nao respondeu.") from None
    return {"ordens": ordens}


@router.post("/anuncios-estoque/ordens/resultado")
def fechar_ordem_anuncios_estoque(
    resultado: torre_anuncios_ordens.Resultado,
    x_alerta_token: Optional[str] = Header(None, alias="X-Alerta-Token"),
) -> dict:
    """O DAG conta o que fez com a ordem: vira resposta na thread (e no canal, se mexeu em anúncio)."""
    token, canal = _canal_das_ordens(x_alerta_token)
    try:
        return {"postou": torre_anuncios_ordens.responder_resultado(token, canal, resultado)}
    except SlackFalhou as exc:
        logger.warning("anuncios-estoque/ordens/resultado: Slack falhou (%s)", exc)
        raise HTTPException(502, "Slack recusou o envio.") from None
