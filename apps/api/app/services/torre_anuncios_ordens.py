"""Ordens ao robô de anúncios pelo Slack (usuário, 03/12: "o agente vai ter que seguir ordens,
identificar quem pede... voltar um produto ou retirar um produto... dando feedbacks das ações").

Fluxo, sem evento do Slack nem segredo novo (quem puxa é o Airflow, onde moram os tokens do TikTok):
1. Alguém autorizado escreve no canal do projeto: `@Torre retirar 40159` (ou `voltar` / `liberar`).
2. O DAG de ordens chama `POST /alertas/anuncios-estoque/ordens` a cada poucos minutos: a Torre lê o
   canal, responde na thread o que entendeu e devolve as ordens pendentes.
3. O DAG age no TikTok e chama `.../ordens/resultado`: a Torre responde na thread e no canal.

O estado da ordem mora na própria thread, na `metadata` das respostas do bot (recebida -> feita, ou
recusada): não há tabela. A ordem que vale é a que foi confirmada na resposta "Recebi" (guardada na
metadata), não uma releitura do texto: editar a mensagem depois não muda o que será feito.

Gramática estreita de propósito (mexe em anúncio de verdade): depois da menção vem o verbo e só
códigos de SKU, marca e palavras de ligação. Qualquer outra palavra = não entendi, e o bot ensina
o formato. "tira a pausa do 40159" não pode virar "retirar".

Menção que não começa com verbo de ordem não é comigo: é pergunta para a IA do bot (app
`torre-slack-bot` no GoDeploy), que responde na hora. Lá, `ehOrdemDeAnuncio` (src/index.ts) espelha
`_VERBOS` e `_CORTESIA` daqui para a IA ficar quieta quando é ordem: mudou um lado, mude o outro.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.services.slack_dm import Chamador, _campos_do_post, _slack

EVENTO_ORDEM = "torre_ordem_anuncio"
RECEBIDA, FEITA, RECUSADA = "recebida", "feita", "recusada"
#: ordem mais velha que isto não é mais lida: robô parado não acorda executando pedido de ontem
JANELA_HORAS = 6
#: até onde procurar a mensagem-mãe de uma ordem dada dentro de uma thread (ex.: o relatório de ontem)
THREADS_HORAS = 72
MAX_SKUS = 10

#: só infinitivo e imperativo: "desligou", "tirou" e "sobre" são conversa, não ordem
_VERBOS = {
    "desligar": re.compile(r"(retir|tir|paus|desativ|derrub)(ar|a|e)|deslig(ar|a|ue)|remov(er|e|a)"),
    "religar": re.compile(r"(volt|reativ|ativ)(ar|a|e)|(relig|lig)(ar|a|ue)|sub(ir|a)|sobe"),
    "liberar": re.compile(r"(liber|destrav|solt)(ar|a|e)"),
}
#: "pode retirar o 40159?" é pedido; "retira o 40159?" é pergunta, e pergunta não executa
_PEDIDO = {"pode", "poderia", "consegue"}
#: subtipos de mensagem escrita por gente (resposta enviada também ao canal, mensagem com anexo)
_DE_GENTE = (None, "thread_broadcast", "file_share")
#: como o bot fala de cada ação
FALA = {"desligar": "tirar do ar", "religar": "voltar ao ar", "liberar": "devolver ao robô"}
_CORTESIA = {"oi", "ola", "bom", "boa", "dia", "tarde", "noite", "pode", "poderia", "consegue", "por", "favor",
             "pfv", "pf", "pfvr", "quero", "preciso", "vamos", "bora"}
_LIGACAO = _CORTESIA | {"o", "a", "os", "as", "um", "uma", "do", "da", "dos", "das", "de", "no", "na", "nos", "nas",
                        "em", "e", "pro", "pra", "para", "ar", "produto", "produtos", "sku", "skus", "anuncio",
                        "anuncios", "item", "itens", "codigo", "cod", "tiktok", "ttk", "tik", "tok", "shop",
                        "agora", "hoje", "ja", "obrigado", "obrigada", "obg", "vlw", "valeu", "marca"}
_MARCAS = {"apice": "apice", "barbours": "barbours", "barbour": "barbours", "barbour's": "barbours",
           "kokeshi": "kokeshi", "lescent": "lescent", "rituaria": "rituaria"}
_SKU = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/\-]{1,39}")


@dataclass(frozen=True)
class Pedido:
    acao: Optional[str] = None
    skus: tuple[str, ...] = ()
    marca: Optional[str] = None
    duvida: str = ""   # por que não entendi (vai na resposta)
    conversa: bool = False   # não começa com verbo de ordem: é pergunta para a IA do bot, eu fico quieto


def _sem_acento(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def interpretar(texto: str) -> Pedido:
    """Texto da mensagem do Slack -> pedido. Sem verbo no começo: conversa (não é comigo). Com verbo,
    mas com palavra estranha ou sem SKU: dúvida."""
    limpo = re.sub(r"<[^>]*>", " ", texto or "").replace("*", " ").replace("`", " ")
    palavras = [p.strip("?!.,;:()\"'") for p in re.split(r"[\s,]+", limpo)]
    palavras = [p for p in palavras if p]
    pediu = False
    while palavras and (c := _sem_acento(palavras[0]).lower()) in _CORTESIA:
        pediu |= c in _PEDIDO
        palavras.pop(0)
    if not palavras:
        return Pedido(duvida="não veio nenhum pedido depois da menção", conversa=True)
    verbo = _sem_acento(palavras[0]).lower()
    acoes = [a for a, r in _VERBOS.items() if r.fullmatch(verbo)]
    if len(acoes) != 1:
        return Pedido(duvida=f"não conheço a ordem “{palavras[0]}”", conversa=True)
    if "?" in limpo and not pediu:
        return Pedido(duvida="isso parece pergunta, e pergunta eu não executo (ordem vai sem interrogação)")
    skus: list[str] = []
    marca: Optional[str] = None
    for p in palavras[1:]:
        chave = _sem_acento(p).lower()
        if chave in _MARCAS:
            if marca and marca != _MARCAS[chave]:
                return Pedido(duvida="veio mais de uma marca: mande uma ordem por marca")
            marca = _MARCAS[chave]
        elif chave in _LIGACAO:
            continue
        # SKU tem número, ou vem todo em maiúsculas (MOVNUTRIREV); palavra comum não passa
        elif _SKU.fullmatch(p) and (any(c.isdigit() for c in p) or (p.isupper() and len(p) >= 5)):
            if p.upper() not in skus:
                skus.append(p.upper())
        else:
            return Pedido(duvida=f"não entendi “{p}”" + (" (código só de letras vai em maiúsculas)"
                                                       if p.isalpha() else ""))
    if not skus:
        return Pedido(duvida="faltou o código do produto (SKU)")
    if len(skus) > MAX_SKUS:
        return Pedido(duvida=f"são {len(skus)} produtos: mande até {MAX_SKUS} por ordem")
    return Pedido(acao=acoes[0], skus=tuple(skus), marca=marca)


def ajuda(duvida: str) -> str:
    return (f":thinking_face: Não executei nada: {duvida}.\n"
            "Me peça assim, com o código do produto (SKU):\n"
            "• `@Torre retirar 40159` tira do ar no TikTok e deixa fora até alguém mandar voltar\n"
            "• `@Torre voltar 40159` volta ao ar, e eu não desligo de novo sozinho\n"
            "• `@Torre liberar 40159` devolve o produto para eu decidir pelo estoque\n"
            "Pode mandar vários códigos, e a marca se o código existir em mais de uma: "
            "`@Torre retirar 10001 KIT150 barbours`.")


def _codigos(skus) -> str:
    return ", ".join(f"`{s}`" for s in skus)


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


def _estados(respostas: list[dict], mae: str) -> dict[str, dict]:
    """ts da ordem -> payload da última resposta do bot sobre ela, nesta thread."""
    out: dict[str, dict] = {}
    for m in respostas:
        meta = m.get("metadata") or {}
        if meta.get("event_type") == EVENTO_ORDEM:
            payload = meta.get("event_payload") or {}
            out[payload.get("ordem") or mae] = payload
    return out


def ler_ordens(token: str, canal: str, autorizados: set[str], agora: float,
               chamar: Chamador = _slack) -> list[dict]:
    """Lê o canal, responde o que é novo (recebi / não entendi / não autorizado) e devolve as ordens
    pendentes, da mais antiga para a mais nova. Levanta `SlackFalhou` se o Slack não responder.

    A ordem pode ser uma mensagem solta no canal ou uma resposta dentro de uma thread (o natural é
    responder ao relatório do dia): por isso as mensagens-mãe são lidas numa janela maior e a idade
    que conta é a da própria ordem."""
    bot = chamar(token, "auth.test", {})["user_id"]
    corte = agora - JANELA_HORAS * 3600
    historico = chamar(token, "conversations.history", {
        "channel": canal, "oldest": f"{agora - THREADS_HORAS * 3600:.6f}", "limit": "200"})
    pendentes: list[dict] = []
    for mae in sorted(historico.get("messages") or [], key=lambda m: float(m.get("ts") or 0)):
        if mae.get("thread_ts") not in (None, mae["ts"]):   # resposta enviada também ao canal: é lida na thread dela
            continue
        respostas = (_thread(chamar, token, canal, mae["ts"])
                     if mae.get("reply_count") and float(mae.get("latest_reply") or 0) >= corte else [])
        estados = _estados(respostas, mae["ts"])
        for m in [mae, *respostas]:
            texto = m.get("text") or ""
            if (float(m.get("ts") or 0) < corte or m.get("subtype") not in _DE_GENTE or m.get("bot_id")
                    or not re.search(rf"<@{re.escape(bot)}[|>]", texto)):   # <@U1> ou <@U1|Torre>
                continue
            ts, quem = m["ts"], m.get("user") or ""
            resposta = estados.get(ts)
            if resposta is None:
                p = interpretar(texto)
                if p.conversa:   # só a menção ou pergunta: quem responde é a IA do bot, de quem quer que venha
                    continue
                if quem not in autorizados:
                    # sem citar os autorizados: marcar três pessoas a cada tentativa de outra seria ruído
                    _responder(chamar, token, canal, mae["ts"], f":no_entry: <@{quem}>, não executei: por aqui só "
                               "recebo ordem de quem está autorizado no projeto.", {"estado": RECUSADA, "ordem": ts})
                    continue
                if not p.acao:
                    _responder(chamar, token, canal, mae["ts"], ajuda(p.duvida), {"estado": RECUSADA, "ordem": ts})
                    continue
                resposta = {"estado": RECEBIDA, "ordem": ts, "usuario": quem, "acao": p.acao,
                            "skus": ",".join(p.skus), "marca": p.marca or ""}
                marca = f" ({p.marca})" if p.marca else ""
                _responder(chamar, token, canal, mae["ts"],
                           f":eyes: Recebi, <@{quem}>: vou *{FALA[p.acao]}* {_codigos(p.skus)}{marca} no TikTok. "
                           "Aviso aqui quando terminar.", resposta)
            if resposta.get("estado") == RECEBIDA:
                pendentes.append({"ts": ts, "thread": mae["ts"], "usuario": resposta.get("usuario") or quem,
                                  "acao": resposta["acao"],
                                  "skus": [x for x in (resposta.get("skus") or "").split(",") if x],
                                  "marca": resposta.get("marca") or None})
    return sorted(pendentes, key=lambda o: float(o["ts"]))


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
    atual = _estados(_thread(chamar, token, canal, mae), mae).get(r.ts)
    if atual is not None and atual.get("estado") != RECEBIDA:
        return False
    mexeu = not r.simulacao and any(i.resultado == "feito" for i in r.itens)
    _responder(chamar, token, canal, mae, texto_resultado(r), {"estado": FEITA, "ordem": r.ts}, no_canal=mexeu)
    return True
