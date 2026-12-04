"""Ordens ao robô de anúncios pelo Slack (usuário, 03/12: "o agente vai ter que seguir ordens,
identificar quem pede... voltar um produto ou retirar um produto... dando feedbacks das ações"; e
depois: "tem que ser bem inteligente", entender estoque e venda e questionar antes de agir).

Quem conversa com a pessoa é o agente (app `torre-slack-bot` no GoDeploy), não esta API:
1. Alguém pede no canal do projeto, do jeito que quiser: `@Torre retirar 40159`. O agente consulta
   estoque, venda por dia e o plano do robô, questiona quando o pedido não bate com os dados e mostra
   um cartão com o botão Confirmar.
2. O clique em Confirmar vira uma resposta do bot na thread, com a ordem na `metadata` (estado
   `recebida`: ordem, usuario, acao, skus, marca). Só isso é ordem: texto no canal não executa nada.
3. O DAG de ordens chama `POST /alertas/anuncios-estoque/ordens` a cada poucos minutos: a Torre
   confere a ordem (escrita pelo próprio bot, bem formada, de alguém autorizado) e devolve as pendentes.
4. O DAG age no TikTok e chama `.../ordens/resultado`: a Torre responde na thread e no canal.

Sem evento do Slack nem segredo novo nesta API (quem puxa é o Airflow, onde moram os tokens do TikTok).
O estado da ordem mora na própria thread, na `metadata` das respostas do bot (recebida -> feita, ou
recusada): não há tabela. A ordem que vale é a que está na metadata da confirmação.
"""
from __future__ import annotations

import json
import re
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.services.slack_dm import Chamador, _campos_do_post, _slack

EVENTO_ORDEM = "torre_ordem_anuncio"
RECEBIDA, FEITA, RECUSADA = "recebida", "feita", "recusada"
#: confirmação mais velha que isto não é mais lida: robô parado não acorda executando pedido de ontem
JANELA_HORAS = 6
#: até onde procurar a mensagem-mãe de uma ordem dada dentro de uma thread (ex.: o relatório de ontem)
THREADS_HORAS = 72
MAX_SKUS = 10

#: como o bot fala de cada ação
FALA = {"desligar": "tirar do ar", "religar": "voltar ao ar", "liberar": "devolver ao robô"}
_MARCAS = {"apice", "barbours", "kokeshi", "lescent", "rituaria"}
_SKU = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/\-]{1,39}")
_TS = re.compile(r"\d{10}\.\d{6}")
_USUARIO = re.compile(r"[UW][A-Z0-9]{2,20}")


def _pedido(e: dict) -> Optional[dict]:
    """Payload da confirmação -> pedido para o DAG; None se veio mal formado. O agente valida antes de
    mostrar o botão: aqui é a segunda tranca, porque isto mexe em anúncio de verdade."""
    skus = [x for x in str(e.get("skus") or "").split(",") if x]
    marca = e.get("marca") or None
    if (e.get("acao") not in FALA or not 1 <= len(skus) <= MAX_SKUS or not all(_SKU.fullmatch(x) for x in skus)
            or (marca is not None and marca not in _MARCAS)
            or not _USUARIO.fullmatch(str(e.get("usuario") or ""))):
        return None
    return {"usuario": e["usuario"], "acao": e["acao"], "skus": skus, "marca": marca}


def _responder(chamar: Chamador, token: str, canal: str, ts: str, texto: str, payload: dict,
               no_canal: bool = False) -> None:
    metadata = json.dumps({"event_type": EVENTO_ORDEM, "event_payload": payload}, ensure_ascii=False)
    campos = {**_campos_do_post(canal, texto, None, metadata), "thread_ts": ts}
    if no_canal:   # a ação feita por ordem também aparece no canal ("alertar tudo")
        campos["reply_broadcast"] = "true"
    chamar(token, "chat.postMessage", campos)


def _thread(chamar: Chamador, token: str, canal: str, ts: str) -> list[dict]:
    r = chamar(token, "conversations.replies", {"channel": canal, "ts": ts, "limit": "200",
                                                "include_all_metadata": "true"})
    return [m for m in r.get("messages") or [] if m.get("ts") != ts]   # a 1ª é a própria mensagem-mãe


def _estados(respostas: list[dict], eu: dict) -> dict[str, dict]:
    """Ordem -> payload da última resposta DO BOT sobre ela, nesta thread; `quando` é a hora dessa
    resposta. Metadata em mensagem de outro autor (gente com token, outro app) não vale: é o que
    impede alguém de forjar uma confirmação."""
    out: dict[str, dict] = {}
    for m in respostas:
        meta = m.get("metadata") or {}
        do_bot = any(eu.get(k) and m.get(c) == eu.get(k) for c, k in (("user", "user_id"), ("bot_id", "bot_id")))
        if meta.get("event_type") == EVENTO_ORDEM and do_bot:
            payload = meta.get("event_payload") or {}
            out[payload.get("ordem") or m["ts"]] = {**payload, "quando": float(m["ts"])}
    return out


def _cartao_do_robo(mae: dict) -> bool:
    """A thread é um cartão do modo aprovação (postado pela Torre com a chave `anuncios-proposta:`): o ok
    é ação do robô. Ordem digitada ("@Torre retirar 40159") mora em outra thread e segue como ordem de gente
    (review de 04/12: a mesma ordem digitada casava com a proposta e virava ação do robô, sem trava)."""
    meta = mae.get("metadata") or {}
    return str((meta.get("event_payload") or {}).get("chave") or "").startswith("anuncios-proposta:")


def ler_ordens(token: str, canal: str, autorizados: set[str], agora: float,
               chamar: Chamador = _slack) -> list[dict]:
    """Ordens confirmadas e ainda não executadas, da mais antiga para a mais nova. Recusa na thread a
    confirmação de quem não é autorizado ou que chegou mal formada. Levanta `SlackFalhou` se o Slack
    não responder. A ordem da lista é a dos cliques: com dois cartões do mesmo produto, vale o último.

    A confirmação fica na thread em que a pessoa pediu (mensagem solta no canal ou resposta ao
    relatório do dia): por isso as mensagens-mãe são lidas numa janela maior e a idade que conta é a
    da própria confirmação. Duas confirmações do mesmo cartão (clique duplo) são uma ordem só."""
    eu = chamar(token, "auth.test", {})
    corte = agora - JANELA_HORAS * 3600
    # shortcut: lê até 200 mensagens-mãe em 72 h e as 200 primeiras respostas de cada thread, sem paginar;
    # o canal do projeto tem poucas por dia. Passou disso, paginar pelo cursor. (Clique em thread com mais
    # de 71 h o agente recusa na hora, para a ordem não ficar esperando uma leitura que não vem.)
    historico = chamar(token, "conversations.history", {
        "channel": canal, "oldest": f"{agora - THREADS_HORAS * 3600:.6f}", "limit": "200",
        "include_all_metadata": "true"})
    pendentes: list[tuple[float, dict]] = []
    for mae in sorted(historico.get("messages") or [], key=lambda m: float(m.get("ts") or 0)):
        # resposta enviada também ao canal é lida na thread dela; thread sem nada recente não tem ordem viva
        if mae.get("thread_ts") not in (None, mae["ts"]) or float(mae.get("latest_reply") or 0) < corte:
            continue
        for ordem, e in _estados(_thread(chamar, token, canal, mae["ts"]), eu).items():
            if e.get("estado") != RECEBIDA or e["quando"] < corte:
                continue
            pedido = _pedido(e) if _TS.fullmatch(ordem) else None
            if pedido is None:
                _responder(chamar, token, canal, mae["ts"], ":thinking_face: Não executei nada: o pedido chegou "
                           "incompleto. Me peça de novo.", {"estado": RECUSADA, "ordem": ordem})
            elif pedido["usuario"] not in autorizados:
                # sem citar os autorizados: marcar três pessoas a cada tentativa de outra seria ruído
                _responder(chamar, token, canal, mae["ts"], f":no_entry: <@{pedido['usuario']}>, não executei: por "
                           "aqui só recebo ordem de quem está autorizado no projeto.",
                           {"estado": RECUSADA, "ordem": ordem})
            else:
                pendentes.append((e["quando"], {"ts": ordem, "thread": mae["ts"], **pedido,
                                                "cartao_do_robo": _cartao_do_robo(mae)}))
    return [p for _, p in sorted(pendentes, key=lambda x: x[0])]


class ItemResultado(BaseModel):
    sku: str = Field(max_length=80)
    nome: Optional[str] = Field(default=None, max_length=120)
    marca: Optional[str] = Field(default=None, max_length=40)
    # feito = mexeu em anúncio; ok = não precisou mexer (já estava); nao = não fez e explica; erro = tentou e falhou
    resultado: Literal["feito", "ok", "nao", "erro"]
    detalhe: str = Field(max_length=300)   # frase pronta do Airflow: "saiu do ar (2 anúncios)"


class Resultado(BaseModel):
    ts: str = Field(pattern=r"^\d{10}\.\d{6}$")
    thread: Optional[str] = Field(default=None, pattern=r"^\d{10}\.\d{6}$")   # mensagem-mãe; sem ela, a própria ordem
    usuario: str = Field(pattern=r"^[UW][A-Z0-9]{2,20}$")
    acao: Literal["desligar", "religar", "liberar"]
    simulacao: bool = False
    itens: list[ItemResultado] = Field(default_factory=list, max_length=MAX_SKUS)
    erro: Optional[str] = Field(default=None, max_length=400)   # falha geral, antes de olhar item a item


_EMOJI = {"feito": ":white_check_mark:", "ok": ":information_source:", "nao": ":raised_hand:", "erro": ":x:"}


def texto_resultado(r: Resultado) -> str:
    from app.services.torre_anuncios_estoque import MARCAS

    if r.erro:
        return (f":x: <@{r.usuario}>, não consegui {FALA[r.acao]}: _{r.erro}_\n"
                "Nada foi mexido. Pode pedir de novo.")
    feitos = sum(1 for i in r.itens if i.resultado == "feito")
    if r.simulacao:
        cabeca = f":test_tube: <@{r.usuario}>, estou em *simulação* e não mexi em nada. Se estivesse valendo:"
    elif feitos and feitos == len(r.itens):
        cabeca = f":white_check_mark: Feito, <@{r.usuario}>."
    elif feitos:
        cabeca = f":warning: <@{r.usuario}>, fiz só uma parte:"
    else:
        cabeca = f":raised_hand: <@{r.usuario}>, não mexi em nada:"
    linhas = []
    for i in r.itens:
        produto = f"`{i.sku}`" + (f" {i.nome}" if i.nome else "") + (f" ({MARCAS.get(i.marca, i.marca)})"
                                                                     if i.marca else "")
        linhas.append(f"{_EMOJI[i.resultado]} {produto}: {i.detalhe}")
    return "\n".join([cabeca] + linhas)


def responder_resultado(token: str, canal: str, r: Resultado, chamar: Chamador = _slack) -> bool:
    """Fecha a ordem na thread. Devolve False se ela já estava fechada (chamada repetida do DAG)."""
    mae = r.thread or r.ts
    atual = _estados(_thread(chamar, token, canal, mae), chamar(token, "auth.test", {})).get(r.ts)
    if atual is not None and atual.get("estado") != RECEBIDA:
        return False
    mexeu = not r.simulacao and any(i.resultado == "feito" for i in r.itens)
    _responder(chamar, token, canal, mae, texto_resultado(r), {"estado": FEITA, "ordem": r.ts}, no_canal=mexeu)
    return True
