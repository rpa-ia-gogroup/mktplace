"""Ordens ao robô de anúncios pelo Slack: quem pode pedir, o que o bot entende e o que responde."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.main import app
from app.routers import alertas as rota
from app.services import torre_anuncios_ordens as o
from app.services.slack_dm import SlackFalhou

BOT, DONO, NATH, FULANO = "U0BOT", "U0DONO", "U0NATH", "U0FULANO"
AGORA = 1796330000.0
SEGREDO = "segredo-do-gatilho"
URL = "/api/v1/alertas/anuncios-estoque/ordens"


@pytest.mark.parametrize("texto, esperado", [
    (f"<@{BOT}> retirar 40159", ("desligar", ("40159",), None)),
    (f"<@{BOT}> pode voltar o 40159 e o KIT150 da Barbour's?", ("religar", ("40159", "KIT150"), "barbours")),
    (f"oi <@{BOT}>, bom dia! Voltar `bb02075`", ("religar", ("BB02075",), None)),
    (f"<@{BOT}> liberar MOVNUTRIREV rituária", ("liberar", ("MOVNUTRIREV",), "rituaria")),
    (f"<@{BOT}> tirar do ar o 40159, 40159 e 61309MV no tiktok por favor", ("desligar", ("40159", "61309MV"), None)),
    (f"<@{BOT}> desligue *10001* lescent", ("desligar", ("10001",), "lescent")),
])
def test_entende_verbo_codigos_e_marca(texto, esperado):
    p = o.interpretar(texto)
    assert (p.acao, p.skus, p.marca) == esperado and p.duvida == ""


@pytest.mark.parametrize("texto, duvida", [
    (f"<@{BOT}> tira a pausa do 40159", "“pausa”"),            # não pode virar "retirar"
    (f"<@{BOT}> volta a desligar o 40159", "“desligar”"),
    (f"<@{BOT}> como está o 40159?", "não conheço a ordem “como”"),
    (f"<@{BOT}> desliga", "faltou o código"),
    (f"<@{BOT}> religar movnutrirev", "maiúsculas"),             # palavra comum não passa por SKU
    (f"<@{BOT}> retirar 10001 lescent barbours", "mais de uma marca"),
    (f"<@{BOT}> retirar " + " ".join(f"S{i}0" for i in range(11)), "até 10"),
    (f"<@{BOT}>", "nenhum pedido"),
])
def test_na_duvida_nao_executa(texto, duvida):
    p = o.interpretar(texto)
    assert p.acao is None and p.skus == () and duvida in p.duvida


class _Slack:
    """Canal de mentira: `mensagens` é o histórico; as respostas do bot entram nas threads."""

    def __init__(self, mensagens: list[dict]):
        self.mensagens = mensagens
        self.threads: dict[str, list[dict]] = {}
        self.postados: list[dict] = []

    def __call__(self, _token: str, metodo: str, campos: dict) -> dict:
        if metodo == "auth.test":
            return {"ok": True, "user_id": BOT}
        if metodo == "conversations.history":
            assert campos["oldest"] == f"{AGORA - 6 * 3600:.6f}"
            return {"ok": True, "messages": [dict(m, reply_count=len(self.threads.get(m["ts"], [])))
                                             for m in reversed(self.mensagens)]}   # o Slack devolve a mais nova primeiro
        if metodo == "conversations.replies":
            return {"ok": True, "messages": [{"ts": campos["ts"]}] + self.threads.get(campos["ts"], [])}
        assert metodo == "chat.postMessage"
        self.postados.append(campos)
        self.threads.setdefault(campos["thread_ts"], []).append(
            {"bot_id": "B1", "text": campos["text"], "metadata": json.loads(campos["metadata"])})
        return {"ok": True}


def _msg(ts: str, user: str, texto: str, **extra) -> dict:
    return {"ts": ts, "user": user, "text": texto, **extra}


def test_le_o_canal_responde_o_novo_e_devolve_o_pendente():
    slack = _Slack([
        _msg("1796329000.000100", DONO, f"<@{BOT}> retirar 40159 kokeshi"),
        _msg("1796329000.000200", FULANO, f"<@{BOT}> retirar 40159"),                 # não autorizado
        _msg("1796329000.000300", NATH, f"<@{BOT}> tira a pausa do 40159"),           # não entendi
        _msg("1796329000.000400", NATH, "alguém viu o 40159?"),                       # sem menção
        _msg("1796329000.000500", "", f"<@{BOT}> retirar 1", bot_id="B9"),            # outro bot
        _msg("1796329000.000600", DONO, f"<@{BOT}> entrou", subtype="channel_join"),
        _msg("1796329000.000700", DONO, f"<@{BOT}>"),                                 # só chamou o bot
    ])
    ordens = o.ler_ordens("t", "C1", {DONO, NATH}, AGORA, chamar=slack)
    assert ordens == [{"ts": "1796329000.000100", "usuario": DONO, "acao": "desligar", "skus": ["40159"],
                      "marca": "kokeshi"}]
    recebi, recusa, duvida = slack.postados
    assert recebi["thread_ts"] == "1796329000.000100" and "reply_broadcast" not in recebi
    assert f"Recebi, <@{DONO}>" in recebi["text"] and "*tirar do ar* `40159` (kokeshi)" in recebi["text"]
    assert recusa["thread_ts"] == "1796329000.000200" and f"<@{FULANO}>, não executei" in recusa["text"]
    assert DONO not in recusa["text"] and NATH not in recusa["text"]   # não marca quem não tem nada com isso
    assert "“pausa”" in duvida["text"] and "`@Torre retirar 40159`" in duvida["text"]

    # 2ª leitura: nada novo a responder; a ordem recebida segue pendente até o DAG fechar
    slack.mensagens[0]["text"] = f"<@{BOT}> voltar 99999"   # editar depois do "Recebi" não muda a ordem
    assert o.ler_ordens("t", "C1", {DONO, NATH}, AGORA, chamar=slack) == ordens and len(slack.postados) == 3


def test_resultado_fecha_a_ordem_uma_vez_e_avisa_o_canal_quando_mexeu():
    slack = _Slack([_msg("1796329000.000100", DONO, f"<@{BOT}> retirar 40159 KIT150")])
    (ordem,) = o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=slack)
    r = o.Resultado(ts=ordem["ts"], usuario=DONO, acao="desligar", itens=[
        dict(sku="40159", nome="Kit Renovadores", marca="kokeshi", resultado="feito", detalhe="saiu do ar (2 anúncios)."),
        dict(sku="KIT150", resultado="nao", detalhe="não achei esse código no TikTok.")])
    assert o.responder_resultado("t", "C1", r, chamar=slack) is True
    final = slack.postados[-1]
    assert final["thread_ts"] == ordem["ts"] and final["reply_broadcast"] == "true"
    assert f":warning: <@{DONO}>, fiz só uma parte:" in final["text"]
    assert ":white_check_mark: `40159` Kit Renovadores (Kokeshi): saiu do ar (2 anúncios)." in final["text"]
    assert ":raised_hand: `KIT150`: não achei" in final["text"]
    assert o.responder_resultado("t", "C1", r, chamar=slack) is False and len(slack.postados) == 2   # retry do DAG
    assert o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=slack) == []                                 # fechada


def test_simulacao_e_erro_geral_nao_vao_para_o_canal():
    simulado = o.Resultado(ts="1796329000.000100", usuario=DONO, acao="religar", simulacao=True, itens=[
        dict(sku="40159", resultado="feito", detalhe="voltaria ao ar (1 anúncio).")])
    assert "*simulação* e não mexi em nada" in o.texto_resultado(simulado)
    erro = o.Resultado(ts="1796329000.000100", usuario=DONO, acao="religar", erro="RuntimeError: TikTok fora do ar")
    assert "não consegui voltar ao ar: _RuntimeError: TikTok fora do ar_" in o.texto_resultado(erro)
    for r in (simulado, erro):
        slack = _Slack([_msg(r.ts, DONO, f"<@{BOT}> voltar 40159")])
        o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=slack)
        assert o.responder_resultado("t", "C1", r, chamar=slack) is True
        assert "reply_broadcast" not in slack.postados[-1]


@pytest.fixture
def cliente(monkeypatch):
    s = rota.settings
    monkeypatch.setattr(s, "alerta_webhook_secret", SecretStr(SEGREDO))
    monkeypatch.setattr(s, "slack_bot_token", SecretStr("xoxb-token"))
    monkeypatch.setattr(s, "anuncios_estoque_canal_tiktok", "C-TTK")
    monkeypatch.setattr(s, "anuncios_estoque_ordens_autorizados", f"{DONO}, {NATH}")
    return TestClient(app)


def test_rotas_exigem_o_token_e_passam_canal_e_autorizados(cliente, monkeypatch):
    visto = {}

    def ler(token, canal, autorizados, agora):
        visto.update(canal=canal, autorizados=autorizados)
        return [{"ts": "1796329000.000100"}]

    monkeypatch.setattr(rota.torre_anuncios_ordens, "ler_ordens", ler)
    assert cliente.post(URL).status_code == 401
    r = cliente.post(URL, headers={"X-Alerta-Token": SEGREDO})
    assert r.status_code == 200 and r.json() == {"ordens": [{"ts": "1796329000.000100"}]}
    assert visto == {"canal": "C-TTK", "autorizados": {DONO, NATH}}

    def cai(*_a, **_k):
        raise SlackFalhou("conversations.history: missing_scope")

    monkeypatch.setattr(rota.torre_anuncios_ordens, "ler_ordens", cai)
    assert cliente.post(URL, headers={"X-Alerta-Token": SEGREDO}).status_code == 502

    corpo = {"ts": "1796329000.000100", "usuario": DONO, "acao": "desligar", "itens": []}
    monkeypatch.setattr(rota.torre_anuncios_ordens, "responder_resultado", lambda token, canal, r: canal == "C-TTK")
    assert cliente.post(URL + "/resultado", json=corpo).status_code == 401
    assert cliente.post(URL + "/resultado", json=corpo, headers={"X-Alerta-Token": SEGREDO}).json() == {"postou": True}
    ruim = dict(corpo, ts="abc")
    assert cliente.post(URL + "/resultado", json=ruim, headers={"X-Alerta-Token": SEGREDO}).status_code == 422
