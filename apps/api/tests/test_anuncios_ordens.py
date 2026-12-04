"""Ordens ao robô de anúncios pelo Slack: só vale a confirmação do botão (resposta do bot com a ordem
na metadata), de alguém autorizado; e o que a Torre responde quando o DAG conta o que fez."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.main import app
from app.routers import alertas as rota
from app.services import torre_anuncios_ordens as o
from app.services.slack_dm import SlackFalhou

BOT, BOT_ID, DONO, NATH, FULANO = "U0BOT", "B1", "U0DONO", "U0NATH", "U0FULANO"
AGORA = 1796330000.0
SEGREDO = "segredo-do-gatilho"
URL = "/api/v1/alertas/anuncios-estoque/ordens"
PEDIU, CARTAO, CLIQUE = "1796329000.000100", "1796329010.000100", "1796329020.000100"


class _Slack:
    """Canal de mentira: `mensagens` são as mensagens-mãe; respostas (de gente ou do bot) em `threads`."""

    def __init__(self, mensagens: list[dict], threads: dict[str, list[dict]] | None = None):
        self.mensagens = mensagens
        self.threads: dict[str, list[dict]] = threads or {}
        self.postados: list[dict] = []
        self.lidas: list[str] = []
        self.relogio = 1796329900.0
        self.eu = {"user_id": BOT, "bot_id": BOT_ID}

    def __call__(self, _token: str, metodo: str, campos: dict) -> dict:
        if metodo == "auth.test":
            return {"ok": True, **self.eu}
        if metodo == "conversations.history":
            assert campos["oldest"] == f"{AGORA - 72 * 3600:.6f}"
            maes = []
            for m in reversed(self.mensagens):   # o Slack devolve a mais nova primeiro
                t = self.threads.get(m["ts"], [])
                maes.append(dict(m, reply_count=len(t), latest_reply=t[-1]["ts"]) if t else m)
            return {"ok": True, "messages": maes}
        if metodo == "conversations.replies":
            assert campos["include_all_metadata"] == "true"
            self.lidas.append(campos["ts"])
            mae = next(m for m in self.mensagens if m["ts"] == campos["ts"])
            return {"ok": True, "messages": [mae] + self.threads.get(campos["ts"], [])}
        assert metodo == "chat.postMessage"
        self.postados.append(campos)
        self.relogio += 1
        self.threads.setdefault(campos["thread_ts"], []).append(
            {"ts": f"{self.relogio:.6f}", "user": BOT, "bot_id": BOT_ID, "text": campos["text"],
             "metadata": json.loads(campos["metadata"])})
        return {"ok": True}


def _msg(ts: str, user: str, texto: str, **extra) -> dict:
    return {"ts": ts, "user": user, "text": texto, **extra}


def _confirmou(ts: str, quem: str, acao: str = "desligar", skus: str = "40159", marca: str = "", ordem: str = CARTAO,
               **autor) -> dict:
    """A resposta que o agente posta quando alguém clica em Confirmar no cartão `ordem`."""
    payload = {"estado": o.RECEBIDA, "ordem": ordem, "usuario": quem, "acao": acao, "skus": skus, "marca": marca}
    return {"ts": ts, "text": "Recebi", **({"user": BOT, "bot_id": BOT_ID} if not autor else autor),
            "metadata": {"event_type": o.EVENTO_ORDEM, "event_payload": payload}}


def _canal(*respostas: dict) -> _Slack:
    """Alguém pediu no canal, o agente respondeu com o cartão e depois vieram `respostas` na thread."""
    pedido = _msg(PEDIU, DONO, f"<@{BOT}> retirar 40159")
    cartao = _msg(CARTAO, BOT, "Tirar do ar no TikTok: `40159`", bot_id=BOT_ID)
    return _Slack([pedido], {PEDIU: [cartao, *respostas]})


def test_texto_no_canal_nao_e_ordem_so_a_confirmacao_do_botao():
    slack = _canal()   # pediu, o agente mostrou o cartão e ninguém clicou
    slack.mensagens.append(_msg("1796329500.000100", NATH, f"<@{BOT}> voltar KIT150 agora"))   # sem thread
    assert o.ler_ordens("t", "C1", {DONO, NATH}, AGORA, chamar=slack) == [] and slack.postados == []

    slack = _canal(_confirmou(CLIQUE, DONO, marca="kokeshi"))
    ordens = o.ler_ordens("t", "C1", {DONO, NATH}, AGORA, chamar=slack)
    assert ordens == [{"ts": CARTAO, "thread": PEDIU, "usuario": DONO, "acao": "desligar", "skus": ["40159"],
                      "marca": "kokeshi", "cartao_do_robo": False}]
    assert slack.postados == []                      # o "Recebi" é do agente: a Torre não repete
    assert o.ler_ordens("t", "C1", {DONO, NATH}, AGORA, chamar=slack) == ordens   # pendente até o DAG fechar


@pytest.mark.parametrize("autor", [
    {"user": FULANO},                       # gente com token próprio postando a metadata
    {"user": "U0OUTRO", "bot_id": "B9"},    # outro app
    {"bot_id": "B9"},
])
def test_confirmacao_que_nao_foi_escrita_pelo_bot_e_ignorada(autor):
    slack = _canal(_confirmou(CLIQUE, DONO, **autor))
    assert o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=slack) == [] and slack.postados == []


def test_quem_nao_e_autorizado_e_recusado_uma_vez():
    slack = _canal(_confirmou(CLIQUE, FULANO))
    assert o.ler_ordens("t", "C1", {DONO, NATH}, AGORA, chamar=slack) == []
    (recusa,) = slack.postados
    assert recusa["thread_ts"] == PEDIU and f"<@{FULANO}>, não executei" in recusa["text"]
    assert DONO not in recusa["text"] and NATH not in recusa["text"]   # não marca quem não tem nada com isso
    assert json.loads(recusa["metadata"])["event_payload"] == {"estado": o.RECUSADA, "ordem": CARTAO}
    assert o.ler_ordens("t", "C1", {DONO, NATH}, AGORA, chamar=slack) == [] and len(slack.postados) == 1


@pytest.mark.parametrize("ruim", [
    {"acao": "apagar"}, {"skus": ""}, {"skus": "40159,dois codigos"}, {"skus": ",".join(f"S{i}0" for i in range(11))},
    {"marca": "gocase"}, {"quem": "joao"}, {"ordem": "cartao-1"},
])
def test_confirmacao_mal_formada_nao_executa_e_fecha(ruim):
    slack = _canal(_confirmou(CLIQUE, ruim.pop("quem", DONO), **ruim))
    assert o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=slack) == []
    assert "chegou incompleto" in slack.postados[0]["text"]
    assert o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=slack) == [] and len(slack.postados) == 1


def test_clique_duplo_e_uma_ordem_e_cartoes_diferentes_sao_duas():
    outro = "1796329030.000100"
    slack = _canal(_confirmou(CLIQUE, DONO), _confirmou("1796329021.000100", NATH),          # mesmo cartão: vale a última
                   _confirmou("1796329040.000100", NATH, "religar", "KIT150,BB02075", ordem=outro))
    ordens = o.ler_ordens("t", "C1", {DONO, NATH}, AGORA, chamar=slack)
    assert [(x["ts"], x["usuario"], x["acao"], x["skus"], x["marca"]) for x in ordens] == [
        (CARTAO, NATH, "desligar", ["40159"], None), (outro, NATH, "religar", ["KIT150", "BB02075"], None)]


def test_bot_sem_identidade_nao_aceita_mensagem_sem_autor():
    slack = _canal(_confirmou(CLIQUE, DONO, username="webhook"))   # mensagem sem user nem bot_id
    slack.eu = {}                                                   # auth.test sem os ids: vazio não casa com vazio
    assert o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=slack) == [] and slack.postados == []


def test_ordens_saem_na_ordem_dos_cliques_nao_dos_cartoes():
    outro = "1796329030.000100"   # cartão mais novo, clicado antes: o do último clique tem de ficar por último
    slack = _canal(_confirmou("1796329040.000100", DONO, "religar", ordem=outro),
                   _confirmou("1796329050.000100", DONO))
    ordens = o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=slack)
    assert [(x["ts"], x["acao"]) for x in ordens] == [(outro, "religar"), (CARTAO, "desligar")]


def test_confirmacao_velha_nao_acorda_e_thread_parada_nem_e_lida():
    velha = f"{AGORA - 7 * 3600:.6f}"
    slack = _canal(_confirmou(velha, DONO), _msg("1796329800.000100", NATH, "e aí?"))   # thread viva, clique de 7 h atrás
    assert o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=slack) == [] and slack.lidas == [PEDIU]
    parada = _canal(_confirmou(velha, DONO))
    assert o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=parada) == [] and parada.lidas == []


def test_ordem_confirmada_dentro_da_thread_do_relatorio_fica_na_thread():
    relatorio = _msg("1796250000.000100", BOT, "Fala, time!", bot_id=BOT_ID)          # relatório de ontem (22 h atrás)
    pedido = _msg(PEDIU, NATH, f"<@{BOT}> pode voltar o KIT150?")
    slack = _Slack([relatorio], {relatorio["ts"]: [pedido, _confirmou(CLIQUE, NATH, "religar", "KIT150")]})
    (ordem,) = o.ler_ordens("t", "C1", {DONO, NATH}, AGORA, chamar=slack)
    assert (ordem["ts"], ordem["thread"], ordem["acao"], ordem["skus"]) == (CARTAO, relatorio["ts"], "religar", ["KIT150"])
    r = o.Resultado(ts=ordem["ts"], thread=ordem["thread"], usuario=NATH, acao="religar", itens=[
        dict(sku="KIT150", resultado="feito", detalhe="voltou ao ar (1 anúncio).")])
    assert o.responder_resultado("t", "C1", r, chamar=slack) is True
    assert slack.postados[-1]["thread_ts"] == relatorio["ts"]
    assert o.ler_ordens("t", "C1", {DONO, NATH}, AGORA, chamar=slack) == []


def test_resultado_fecha_a_ordem_uma_vez_e_avisa_o_canal_quando_mexeu():
    slack = _canal(_confirmou(CLIQUE, DONO, skus="40159,KIT150"))
    (ordem,) = o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=slack)
    r = o.Resultado(ts=ordem["ts"], thread=ordem["thread"], usuario=DONO, acao="desligar", itens=[
        dict(sku="40159", nome="Kit Renovadores", marca="kokeshi", resultado="feito", detalhe="saiu do ar (2 anúncios)."),
        dict(sku="KIT150", resultado="nao", detalhe="não achei esse código no TikTok.")])
    assert o.responder_resultado("t", "C1", r, chamar=slack) is True
    (final,) = slack.postados
    assert final["thread_ts"] == PEDIU and final["reply_broadcast"] == "true"
    assert json.loads(final["metadata"])["event_payload"] == {"estado": o.FEITA, "ordem": CARTAO}
    assert f":warning: <@{DONO}>, fiz só uma parte:" in final["text"]
    assert ":white_check_mark: `40159` Kit Renovadores (Kokeshi): saiu do ar (2 anúncios)." in final["text"]
    assert ":raised_hand: `KIT150`: não achei" in final["text"]
    assert o.responder_resultado("t", "C1", r, chamar=slack) is False and len(slack.postados) == 1   # retry do DAG
    assert o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=slack) == []                                 # fechada


def test_resultado_sem_item_nao_diz_feito():
    r = o.Resultado(ts=CARTAO, usuario=DONO, acao="desligar")
    assert o.texto_resultado(r).startswith(":raised_hand:")


def test_simulacao_e_erro_geral_nao_vao_para_o_canal():
    simulado = o.Resultado(ts=CARTAO, thread=PEDIU, usuario=DONO, acao="religar", simulacao=True, itens=[
        dict(sku="40159", resultado="feito", detalhe="voltaria ao ar (1 anúncio).")])
    assert "*simulação* e não mexi em nada" in o.texto_resultado(simulado)
    erro = o.Resultado(ts=CARTAO, thread=PEDIU, usuario=DONO, acao="religar", erro="RuntimeError: TikTok fora do ar")
    assert "não consegui voltar ao ar: _RuntimeError: TikTok fora do ar_" in o.texto_resultado(erro)
    for r in (simulado, erro):
        slack = _canal(_confirmou(CLIQUE, DONO, "religar"))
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
        return [{"ts": CARTAO}]

    monkeypatch.setattr(rota.torre_anuncios_ordens, "ler_ordens", ler)
    assert cliente.post(URL).status_code == 401
    r = cliente.post(URL, headers={"X-Alerta-Token": SEGREDO})
    assert r.status_code == 200 and r.json() == {"ordens": [{"ts": CARTAO}]}
    assert visto == {"canal": "C-TTK", "autorizados": {DONO, NATH}}

    def cai(*_a, **_k):
        raise SlackFalhou("conversations.history: missing_scope")

    monkeypatch.setattr(rota.torre_anuncios_ordens, "ler_ordens", cai)
    assert cliente.post(URL, headers={"X-Alerta-Token": SEGREDO}).status_code == 502

    corpo = {"ts": CARTAO, "usuario": DONO, "acao": "desligar", "itens": []}
    monkeypatch.setattr(rota.torre_anuncios_ordens, "responder_resultado", lambda token, canal, r: canal == "C-TTK")
    assert cliente.post(URL + "/resultado", json=corpo).status_code == 401
    assert cliente.post(URL + "/resultado", json=corpo, headers={"X-Alerta-Token": SEGREDO}).json() == {"postou": True}
    ruim = dict(corpo, ts="abc")
    assert cliente.post(URL + "/resultado", json=ruim, headers={"X-Alerta-Token": SEGREDO}).status_code == 422


def test_ok_no_cartao_do_robo_vem_marcado_e_ordem_digitada_nao():
    """Review 04/12: "@Torre retirar 40159 kokeshi" digitado montava a mesma ordem do cartão do robô e virava
    ação do robô (sem trava). Só a thread do cartão do modo aprovação marca `cartao_do_robo`."""
    cartao = _msg(PEDIU, BOT, "Vou tirar do ar no TikTok: 40159 (Kokeshi). De acordo?", bot_id=BOT_ID,
                  metadata={"event_type": "torre_alerta", "event_payload": {
                      "chave": "anuncios-proposta:2026-12-04:desligar:kokeshi:tiktok:40159"}})
    slack = _Slack([cartao], {PEDIU: [_confirmou(CLIQUE, DONO, marca="kokeshi", ordem=PEDIU)]})
    (ordem,) = o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=slack)
    assert ordem["cartao_do_robo"] is True and ordem["skus"] == ["40159"]
    (digitada,) = o.ler_ordens("t", "C1", {DONO}, AGORA, chamar=_canal(_confirmou(CLIQUE, DONO, marca="kokeshi")))
    assert digitada["cartao_do_robo"] is False
