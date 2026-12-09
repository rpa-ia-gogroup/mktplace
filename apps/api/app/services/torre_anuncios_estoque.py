"""Aviso do robô de anúncios por estoque (DAG `marketplace_estoque_anuncios` do Airflow).

O robô (regras do plano da Nath, 02/12/2026) roda no Airflow, onde estão os tokens
dos marketplaces, e manda o resultado para a rota `POST /api/v1/alertas/anuncios-estoque`.
Aqui só se valida a entrada e se monta a DM do bot "Torre": nenhuma regra mora aqui.

Uma DM por dia e modo (chave `anuncios-estoque:<dia>:<modo>`): o DAG pode repetir sem duplicar.
Se o robô agiu, a chave leva o que ele fez: uma 2ª rodada no dia com ação nova avisa de novo.
Disparo manual do DAG manda `rodada`, que entra na chave: quem pediu uma rodada nova recebe o aviso.
O robô roda de hora em hora (usuário, 03/12): a 1ª rodada do dia manda o relatório inteiro; as seguintes
mandam também `novidades` (o que entrou e saiu do limite e o que foi feito desde a anterior). Aí a
mensagem é só isso, com chave da hora, e nada sai se nada mudou; o histórico grava o relatório inteiro.

Formato (usuário, 03/12: "mostrar o nome do produto, em markdown, tabelas"): abertura + UMA tabela
Markdown (bloco `markdown` do Slack) com situação, SKU, nome, estoque, venda/dia e quando acaba. O
layout antigo em tópicos vai junto como `reserva`: se o Slack recusar o bloco novo, é ele que sai.
O relatório também é gravado (`robo_anuncios_historico.py`) para o MCP responder por dia/canal/marca.

Canal do projeto (usuário, 03/12): o TikTok é o primeiro a agir sozinho, então tudo dele vai também
para o #proj-ttk-liga-desliga: o recorte TikTok do relatório (desligou, religou, não conseguiu,
avisos) e qualquer erro que pare o robô (`Erro`, rota `/alertas/anuncios-estoque/erro`).

Modo aprovação (usuário, 04/12: "fique no modo real, mas pendente de aprovação: ele manda 'vou desligar
isso, de acordo?' e alguém clica no botão no grupo"): o robô não executa; cada ação nova do dia vem em
`propostas` e vira um cartão no canal com os mesmos botões do cartão de ordem do agente
(`ordem_confirmar`/`ordem_cancelar`, valor = a ordem). O clique é tratado pelo bot (`torre-slack-bot`) e vira
ordem como qualquer outra; o DAG de ordens reconhece a proposta do robô e executa como ação do robô.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.services import slack_blocks as sb
from app.services.slack_dm import NOME

CANAIS = {"tiktok": "TikTok", "shopee": "Shopee", "ml": "ML"}
MARCAS = {"apice": "Ápice", "barbours": "Barbour's", "kokeshi": "Kokeshi", "lescent": "Lescent",
          "rituaria": "Rituária", "denavita": "Denavita"}
#: linhas por seção: o resto vira "+N" (Slack corta seção em 3000 caracteres)
MAX_LINHAS = 15
#: o que foi feito de verdade, por ação (tabela e layout em tópicos)
FEITO = {"desligar": "🔴 Desliguei", "religar": "🟢 Religuei",
         "zerar_proprio": "🟠 Zerei o próprio (Full segue)", "devolver_proprio": "🟢 Devolvi o próprio"}
VERBO = {"desligar": "desligar", "religar": "religar",
         "zerar_proprio": "zerar o estoque próprio", "devolver_proprio": "devolver o estoque próprio"}
#: linhas da tabela: o resto vira "+N" (os blocos `markdown` somam até 12 mil caracteres por mensagem)
MAX_TABELA = 40
#: o Slack recolhe a tabela depois de umas 8 linhas (visto em 03/12): o resto abre com um clique nela
LINHAS_A_VISTA = 8
#: motivo da regra de saída somada (Airflow, regras.py): estoque dividido entre o avulso e os kits
_SOMADA = re.compile(r"saída somada do (\S+) .*?só cobre (\d+(?:[.,]\d+)?) dia")


class Linha(BaseModel):
    marca: str = Field(max_length=40)
    canal: str = Field(max_length=20)
    sku: str = Field(max_length=80)
    nome: Optional[str] = Field(default=None, max_length=120)   # nome do produto no Bling, já limpo
    curva: Optional[str] = Field(default=None, max_length=4)
    estoque: Optional[float] = None
    x: Optional[float] = None
    cobertura: Optional[float] = None
    motivo: str = Field(default="", max_length=200)
    anuncios: list[str] = Field(default_factory=list, max_length=20)


class Execucao(BaseModel):
    """Ação feita de verdade num anúncio (etapa 2: só TikTok no começo)."""
    marca: str = Field(max_length=40)
    canal: str = Field(max_length=20)
    anuncio: str = Field(max_length=40)
    # zerar/devolver_proprio: anúncio do Full, só o estoque próprio (airflow #3234)
    acao: Literal["desligar", "religar", "zerar_proprio", "devolver_proprio"]
    resultado: str = Field(default="", max_length=240)   # "ok" ou "erro: ..."
    skus: list[str] = Field(default_factory=list, max_length=20)


class BaseSomada(BaseModel):
    """O estoque dividido que derrubou o produto (saída somada): o cartão explica a conta com ele."""
    sku: str = Field(max_length=40)
    nome: Optional[str] = Field(default=None, max_length=120)
    estoque: float = Field(ge=0)
    saida: float = Field(gt=0)   # un/dia de quem segue no ar, somando avulso e kits


class Proposta(BaseModel):
    """Ação que o robô quer fazer e espera o ok de alguém no canal (modo aprovação)."""
    acao: Literal["desligar", "religar"]
    marca: str = Field(max_length=40)
    canal: str = Field(max_length=20)
    skus: list[str] = Field(min_length=1, max_length=10)   # o cartão vira ordem por SKU (bot e Torre: até 10)
    nome: Optional[str] = Field(default=None, max_length=120)
    curva: Optional[str] = Field(default=None, max_length=4)
    estoque: Optional[float] = None
    x: Optional[float] = None
    cobertura: Optional[float] = None
    motivo: str = Field(default="", max_length=200)
    anuncios: list[str] = Field(default_factory=list, max_length=20)
    base: Optional[BaseSomada] = None


class Novidades(BaseModel):
    """Rodada de hora em hora, depois do relatório inteiro do dia: só o que mudou desde a anterior."""
    hora: int = Field(ge=0, le=23)
    desligar: list[Linha] = Field(default_factory=list, max_length=2000)
    variacao_baixa: list[Linha] = Field(default_factory=list, max_length=2000)
    nao_tocou: list[Linha] = Field(default_factory=list, max_length=2000)
    saiu: list[Linha] = Field(default_factory=list, max_length=2000)   # voltou a ter estoque
    zerar_proprio: list[Linha] = Field(default_factory=list, max_length=2000)   # airflow #3211
    executado: list[Execucao] = Field(default_factory=list, max_length=500)


class Relatorio(BaseModel):
    dia: date
    # lista = só os anúncios com SKU da lista de teste são mexidos; o resto segue simulação.
    # aprovacao = real, mas cada ação espera o ok de alguém no canal (`propostas`)
    modo: Literal["simulacao", "lista", "aprovacao", "real"]
    desligar: list[Linha] = Field(default_factory=list, max_length=2000)
    alertar: list[Linha] = Field(default_factory=list, max_length=2000)
    variacao_baixa: list[Linha] = Field(default_factory=list, max_length=2000)
    # Fase 2 do robô: opcionais, o DAG atual não manda. `nao_tocou` traz o motivo (pausa manual, banido...).
    religar: list[Linha] = Field(default_factory=list, max_length=2000)
    nao_tocou: list[Linha] = Field(default_factory=list, max_length=2000)
    # anúncio do Full: zera/devolve só o estoque próprio, o Full segue vendendo (airflow #3211)
    zerar_proprio: list[Linha] = Field(default_factory=list, max_length=2000)
    devolver_proprio: list[Linha] = Field(default_factory=list, max_length=2000)
    zerados: int = 0
    sem_base: int = 0
    ok: int = 0
    avisos: list[str] = Field(default_factory=list, max_length=20)
    # O Airflow separa o que quem lê precisa saber: `sem_acao` é por que nada foi executado num dia de
    # valer (abre a mensagem) e `recados` são frases que entram logo abaixo (travados por ordem, o que
    # segue desligado pelo robô). O resto de `avisos` (kits, curva pela cópia...) fica só no histórico.
    sem_acao: Optional[str] = Field(default=None, max_length=200)
    recados: list[str] = Field(default_factory=list, max_length=6)
    executado: list[Execucao] = Field(default_factory=list, max_length=500)
    # Os outros produtos do TikTok, que não entraram em nenhuma lista (cobertura ok, zerado, sem base):
    # só para a consulta por produto ("por que tirar do ar, se tem X de estoque?"). Fora da mensagem.
    demais: list[Linha] = Field(default_factory=list, max_length=5000)
    rodada: Optional[str] = Field(default=None, max_length=40)   # só em disparo manual do DAG
    novidades: Optional[Novidades] = None   # rodada de hora em hora: a mensagem é só isto
    propostas: list[Proposta] = Field(default_factory=list, max_length=100)   # só as novas desta rodada


class Erro(BaseModel):
    """O robô parou com erro em alguma etapa: o DAG avisa e levanta a falha de novo."""
    dia: date
    etapa: str = Field(max_length=80)
    erro: str = Field(max_length=400)
    tentativa: int = Field(default=1, ge=1, le=50)
    tentativas: int = Field(default=1, ge=1, le=50)
    agiu: bool = False   # pode já ter mexido em anúncio antes de parar


def chave_erro(e: Erro) -> str:
    """Cada tentativa avisa uma vez; a mesma chamada repetida não duplica."""
    resumo = hashlib.sha1(f"{e.etapa}|{e.erro}".encode()).hexdigest()[:10]
    return f"anuncios-estoque-erro:{e.dia.isoformat()}:{e.tentativa}:{resumo}"


def montar_erro(e: Erro) -> sb.Mensagem:
    agiu = (":warning: *Posso já ter mexido em anúncio antes de parar*: vale conferir no canal de venda."
            if e.agiu else "Nesta tentativa não cheguei a mexer em nenhum anúncio.")
    de_novo = (f"Tento de novo daqui a pouco (tentativa {e.tentativa} de {e.tentativas})."
               if e.tentativa < e.tentativas else "Não tento mais hoje: alguém precisa olhar o Airflow.")
    detalhe = e.erro.replace("`", "'")   # não fecha o bloco de código do Slack
    md = (f":x: *O robô de anúncios parou com erro* ({e.dia:%d/%m}) na etapa _{e.etapa}_.\n"
          f"{agiu} {de_novo}\n```{detalhe}```")
    return sb.Mensagem(texto=f"Robô de anúncios {e.dia:%d/%m}: parou com erro na etapa {e.etapa}",
                       blocos=[sb.secao(md)])


def montar_sem_relatorio(dia: date) -> sb.Mensagem:
    """Vigia: o robô não mandou nada hoje (DAG pausado, worker morto, Airflow fora)."""
    md = (f":rotating_light: *O robô de anúncios não deu sinal hoje* ({dia:%d/%m}).\n"
          "Até agora não chegou o relatório do dia: nada foi conferido, desligado nem religado. "
          "Alguém precisa olhar o Airflow (DAG `marketplace_estoque_anuncios`).")
    return sb.Mensagem(texto=f"Robô de anúncios {dia:%d/%m}: sem relatório hoje", blocos=[sb.secao(md)])


# Recado que fala de outro canal, do Full ou da contagem de todos os canais (usuário, 09/12: o canal do
# projeto é só TikTok; o resto fica na DM).
_FORA_DO_TIKTOK = re.compile(r"seguem desligados pelo robô|\bfull\b|próprio|shopee|\bml\b|mercado livre", re.I)


def recorte(r: Relatorio, canal: str) -> Relatorio:
    """Só um canal de venda: linhas e ações (e, no TikTok, só os recados dele)."""
    def so_o_canal(m: BaseModel, listas: tuple[str, ...]) -> dict:
        return {nome: [x for x in getattr(m, nome) if x.canal == canal] for nome in listas}
    nov = r.novidades and r.novidades.model_copy(
        update=so_o_canal(r.novidades, ("desligar", "variacao_baixa", "nao_tocou", "saiu", "executado", "zerar_proprio")))
    return r.model_copy(update={**so_o_canal(r, ("desligar", "religar", "alertar", "variacao_baixa", "nao_tocou",
                                                  "executado", "propostas", "zerar_proprio", "devolver_proprio")),
                                "novidades": nov,
                                "recados": [x for x in r.recados if not _FORA_DO_TIKTOK.search(x)]
                                if canal == "tiktok" else r.recados})


def chave(r: Relatorio) -> str:
    """Sem ação: uma DM por dia e modo. Com ação: a chave muda quando muda o que foi feito, para
    uma rodada nova no mesmo dia (disparo manual depois da das 8h) não ficar sem aviso.
    Rodada de hora em hora: uma mensagem por hora, com a mesma regra para o que foi feito nela."""
    if r.novidades is not None:
        r = r.model_copy(update={"rodada": f"{r.novidades.hora:02d}h", "executado": r.novidades.executado,
                                 "novidades": None})
    base = f"anuncios-estoque:{r.dia.isoformat()}:{r.modo}" + (f":{r.rodada}" if r.rodada else "")
    if not r.executado:
        return base
    feito = sorted(f"{e.marca}|{e.canal}|{e.anuncio}|{e.acao}|{e.resultado == 'ok'}" for e in r.executado)
    return f"{base}:{hashlib.sha1(';'.join(feito).encode()).hexdigest()[:10]}"


def _n(v: Optional[float], casas: int = 0) -> str:
    if v is None:
        return "–"
    return f"{v:,.{casas}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _dias(v: Optional[float]) -> str:
    return f"{_n(v, 1)} dia" + ("" if v is not None and v < 2 else "s")


def _linha(l: Linha) -> str:
    """Uma linha por SKU, em português de gente: quanto tem, quanto vende, quando acaba."""
    marca = MARCAS.get(l.marca, l.marca)
    if l.nome:
        marca = f"{l.nome} · {marca}"
    if l.motivo.startswith("componente"):   # kit que cai junto com um componente
        comp = l.motivo[len("componente"):].split(" desligado")[0].strip() or "?"   # pode ser "A, B"
        return f"• `{l.sku}` {marca} — kit, sai junto com o `{comp}`"
    if l.motivo and not l.motivo.startswith("cobertura"):   # não tocados: o motivo é a notícia
        return f"• `{l.sku}` {marca} — {l.motivo}"
    return (f"• `{l.sku}` {marca} — {_n(l.estoque)} un pra ~{_n(l.x)}/dia, "
            f"acaba em *{_dias(l.cobertura)}*")


def _bloco(titulo: str, linhas: list[Linha], max_linhas: int = MAX_LINHAS) -> list[dict]:
    if not linhas:
        return []
    # quem acaba primeiro no topo, kits arrastados no fim
    ordenadas = sorted(linhas, key=lambda l: (l.motivo.startswith("componente"), l.cobertura or 0))
    corpo = "\n".join(_linha(l) for l in ordenadas[:max_linhas])
    if len(ordenadas) > max_linhas:
        corpo += f"\n_e mais {len(ordenadas) - max_linhas}_"
    return [sb.secao(f"*{titulo}*\n{corpo}")]


def _celula(s: str, n: int = 48) -> str:
    """Texto livre numa célula: sem `|` (quebra a tabela) e sem virar negrito/itálico por acidente."""
    s = " ".join(str(s).replace("|", "/").split())
    return re.sub(r"([*_`\\])", r"\\\1", s if len(s) <= n else s[: n - 1] + "…")


def _cod(s: str) -> str:
    """Código em letra de máquina: ali dentro o Slack não lê escape, então só tira o que quebra."""
    return "`" + str(s).replace("|", "/").replace("`", "'") + "`"


def _acaba_em(linha: "Linha | Proposta") -> Optional[float]:
    """Os dias que decidem: na saída somada é o número da soma (avulso + kits), não o do SKU sozinho."""
    somada = _SOMADA.search(linha.motivo)
    return float(somada.group(2).replace(",", ".")) if somada else linha.cobertura


def _celulas(situacao: str, l: Linha, obs: str, com_canal: bool,
             ref: Optional[dict[tuple[str, str], Linha]] = None) -> list[str]:
    ref = ref or {}

    def comp(sku: str) -> str:   # código + nome do componente: só o código não diz qual produto é
        b = ref.get((l.marca, sku.upper()))
        return _cod(sku) + (f" ({_celula(b.nome, 40)})" if b and b.nome else "")

    acaba = _dias(_acaba_em(l)) if _acaba_em(l) is not None else "–"
    estoque, vende = _n(l.estoque), _n(l.x)
    somada = _SOMADA.search(l.motivo)
    if somada:
        # "Acaba em" é a conta do componente (estoque dele ÷ o que sai dele somando avulso e kits): as
        # colunas Estoque e Vende/dia mostram a mesma conta, senão o número não fecha para quem lê
        x, dura = somada.group(1), _acaba_em(l)
        base = l if x.upper() == l.sku.upper() else ref.get((l.marca, x.upper()))
        trocou = bool(base and base.estoque is not None and dura)
        if trocou:
            estoque, vende = _n(base.estoque), _n(base.estoque / dura)
        if base is l:
            conta = ("estoque e venda somando o avulso e os kits que levam ele" if trocou
                     else "somando o que sai avulso e nos kits")
        else:   # sem a conta do componente as colunas seguem do SKU: a Obs. não pode dizer o contrário
            conta = (f"estoque e venda do componente {comp(x)}, somando avulso e kits" if trocou
                     else f"acaba junto com o {comp(x)}, que também sai avulso e em outros kits")
    if obs:
        obs = _celula(obs, 90)
    elif l.motivo.startswith("componente"):   # kit que cai junto com um componente
        cs = l.motivo[len("componente"):].split(" desligado")[0].strip() or "?"   # pode ser "A, B"
        obs = "kit: sai junto com o " + " e o ".join(comp(c.strip()) for c in cs.split(",") if c.strip())
    elif somada and situacao.startswith("✋"):   # não tocado: o passo é a notícia, a conta complementa
        passo = l.motivo[:somada.start()].rstrip(" :;") or "não mexi"
        obs = f"{_celula(passo, 60)}: {conta}"
    elif somada:
        obs = conta + (": este é o que mais gasta" if trocou and base is not l else "")
    elif l.motivo and not l.motivo.startswith("cobertura"):   # não tocados: o motivo é a notícia
        # zerar o próprio: a Situação já diz o passo; a Obs. fica só com a regra
        m = (l.motivo.split(": ", 1)[-1]
             if l.motivo.startswith(("zeraria o estoque próprio", "zerei o estoque próprio")) else l.motivo)
        obs = "" if m.startswith("cobertura") else _celula(m, 90)
    return ([situacao] + ([CANAIS.get(l.canal, l.canal)] if com_canal else [])
            + [_cod(l.sku), _celula(l.nome or "–"), MARCAS.get(l.marca, l.marca),
               estoque, vende, acaba, obs])


def _no(canal: str) -> str:
    return ("na " if canal == "shopee" else "no ") + CANAIS.get(canal, canal)


def _obs_voltou(l: Linha, desligados_tiktok: set) -> str:
    """07/12 (10125): "voltou" do ML lia como religado; diz o canal e se o TikTok segue desligado."""
    if l.canal == "tiktok":
        return ""
    # Shopee liga/desliga de verdade em algumas marcas (airflow #3260, kokeshi): só o ML segue sem
    partes = [f"o robô não liga nem desliga {_no(l.canal)}"] if l.canal == "ml" else []
    if (l.marca, l.sku.upper()) in desligados_tiktok:
        partes.append("no TikTok segue desligado")
    return "; ".join(partes)


def tabela(r: Relatorio, voltou: list[Linha] = (), referencia: list[Linha] = (),
           desligados_tiktok: set = frozenset()) -> list[dict]:
    """As mesmas linhas do layout em tópicos, numa tabela só (o Slack não diz quantas cabem por
    mensagem): feito de verdade no topo, depois o plano por canal, por fim o que o robô não tocou.
    `voltou`: na rodada da hora, o que saiu do limite (e não foi religado nela)."""
    plano = {(l.marca, l.canal, l.sku): l
             for l in r.desligar + r.religar + r.zerar_proprio + r.devolver_proprio + list(voltou)}
    linhas: list[tuple[str, Linha, str]] = []   # (situação, linha, observação)
    vistos: set[tuple[str, str, str]] = set()
    for e in sorted(r.executado, key=lambda e: (e.resultado != "ok", e.acao)):
        for s in e.skus[:3] or [e.anuncio]:
            k = (e.marca, e.canal, s)
            if k in vistos:   # SKU em 2 anúncios: uma linha só
                continue
            vistos.add(k)
            l = plano.get(k) or Linha(marca=e.marca, canal=e.canal, sku=s)
            if e.resultado == "ok":
                linhas.append((FEITO[e.acao], l, ""))
            else:
                linhas.append((f"❌ Não consegui {VERBO[e.acao]}", l,
                               e.resultado.removeprefix("erro:").strip()[:120] or "erro"))
    feitos = _feitos(r.executado, "desligar", "religar")
    canais = list(CANAIS) + sorted(
        {l.canal for l in r.desligar + r.religar + r.alertar + r.variacao_baixa} - set(CANAIS))
    for canal in canais:
        aprova = r.modo == "aprovacao" and canal == "tiktok"
        desligaria = ("🟠 No limite (fora do teste)" if r.modo == "lista" and canal == "tiktok"
                      else "⏳ Aguarda ok: desligar" if aprova else "🔴 Desligaria")
        religaria = "⏳ Aguarda ok: religar" if aprova else "🟢 Religaria"
        for situacao, lista, repete in ((desligaria, r.desligar, False), (religaria, r.religar, False),
                                        ("⚠️ Em risco", r.alertar, True),
                                        ("🟡 Variação acabando", r.variacao_baixa, True)):
            # no teste/real, o que já entrou em "Desliguei" não se repete no plano
            do_canal = [l for l in lista
                        if l.canal == canal and (repete or (l.marca, l.canal, l.sku) not in
                                                 _feitos(r.executado, "desligar" if lista is r.desligar else "religar"))]
            # quem acaba primeiro no topo (pelo número que a coluna mostra), kits arrastados no fim
            do_canal.sort(key=lambda l: (l.motivo.startswith("componente"), _acaba_em(l) or 0))
            linhas += [(situacao, l, "") for l in do_canal]
    zerados, devolvidos = _feitos(r.executado, "zerar_proprio"), _feitos(r.executado, "devolver_proprio")
    linhas += [("🟠 Zeraria o próprio (Full segue)", l, "") for l in r.zerar_proprio
               if (l.marca, l.canal, l.sku) not in zerados]
    linhas += [("🟢 Devolveria o próprio", l, "") for l in r.devolver_proprio
               if (l.marca, l.canal, l.sku) not in devolvidos]
    linhas += [("🟢 Voltou a ter estoque", l, _obs_voltou(l, desligados_tiktok))
               for l in voltou if (l.marca, l.canal, l.sku) not in feitos]
    linhas += [("✋ Não mexi", l, "") for l in r.nao_tocou]
    if not linhas:
        return []
    com_canal = len({l.canal for _, l, _ in linhas}) > 1
    todas = (list(referencia) + r.demais + r.alertar + r.variacao_baixa + r.nao_tocou + r.religar
             + list(voltou) + r.desligar + r.zerar_proprio + r.devolver_proprio)
    ref = {(x.marca, x.sku.upper()): x for x in sorted(todas, key=lambda x: bool(x.nome))}   # com nome vence
    corpo = [_celulas(situacao, l, obs, com_canal, ref) for situacao, l, obs in linhas[:MAX_TABELA]]
    cab = (["Situação"] + (["Canal"] if com_canal else [])
           + ["SKU", "Produto", "Marca", "Estoque", "Vende/dia", "Acaba em", "Obs."])
    alinha = [":--"] * (len(cab) - 4) + ["--:", "--:", "--:", ":--"]
    if not any(c[-1] for c in corpo):   # sem observação nenhuma, a coluna some
        cab, alinha, corpo = cab[:-1], alinha[:-1], [c[:-1] for c in corpo]
    md = "\n".join("| " + " | ".join(c) + " |" for c in [cab, alinha] + corpo)
    if len(linhas) > MAX_TABELA:
        md += f"\n\n_e mais {len(linhas) - MAX_TABELA}_"
    dica = ([sb.nota(f":point_up: A tabela tem {len(corpo)} linhas: clique nela para abrir inteira.")]
            if len(corpo) > LINHAS_A_VISTA else [])
    return [{"type": "markdown", "text": md}] + dica


def _plural(n: int, um: str, varios: str) -> str:
    return f"{n} {um if n == 1 else varios}"


def _feitos(execs: list[Execucao], *acoes: str) -> set[tuple[str, str, str]]:
    """(marca, canal, sku) do que foi executado nas `acoes` (todas, sem nenhuma). Por ação: o mesmo SKU
    pode ter um anúncio a desligar e outro do Full com o próprio zerado (airflow #3234)."""
    return {(e.marca, e.canal, s) for e in execs if not acoes or e.acao in acoes for s in e.skus}


def _feito(r: Relatorio) -> list[dict]:
    """O que o robô fez de verdade, com os números do plano do dia ao lado."""
    plano = {(l.marca, l.canal, l.sku): l for l in r.desligar + r.religar + r.zerar_proprio + r.devolver_proprio}
    ok = [e for e in r.executado if e.resultado == "ok"]
    falhou = [e for e in r.executado if e.resultado != "ok"]
    blocos: list[dict] = []
    for acao, titulo in (("desligar", ":red_circle: Desliguei"), ("religar", ":large_green_circle: Religuei"),
                         ("zerar_proprio", ":large_orange_circle: Zerei o próprio (Full segue)"),
                         ("devolver_proprio", ":large_green_circle: Devolvi o próprio")):
        linhas, vistos = [], set()
        for e in (x for x in ok if x.acao == acao):
            for s in e.skus[:3] or [e.anuncio]:
                if (e.marca, e.canal, s) in vistos:   # SKU em 2 anúncios: uma linha só
                    continue
                vistos.add((e.marca, e.canal, s))
                l = plano.get((e.marca, e.canal, s))
                # sem linha no plano (feito numa rodada anterior do dia): só o SKU, sem número inventado
                texto = _linha(l) if l else f"• `{s}` {MARCAS.get(e.marca, e.marca)}"
                linhas.append(f"{texto} · {CANAIS.get(e.canal, e.canal)}")
        if linhas:
            corpo = "\n".join(linhas[:MAX_LINHAS]) + (f"\n_e mais {len(linhas) - MAX_LINHAS}_"
                                                    if len(linhas) > MAX_LINHAS else "")
            blocos.append(sb.secao(f"*{titulo}*\n{corpo}"))
    if falhou:
        corpo = "\n".join(
            f"• `{', '.join(e.skus[:3]) or e.anuncio}` {MARCAS.get(e.marca, e.marca)} · {CANAIS.get(e.canal, e.canal)} — "
            f"não consegui {VERBO[e.acao]}: _{e.resultado.removeprefix('erro:').strip()[:120]}_"
            for e in falhou[:MAX_LINHAS])
        blocos.append(sb.secao(f"*:x: Não consegui*\n{corpo}\n_Tento de novo na próxima rodada._"))
    return blocos


def _abertura(r: Relatorio) -> str:
    """O primeiro parágrafo é a mensagem: o que aconteceu e por quê, como uma pessoa contaria."""
    risco = len({(l.marca, l.sku) for l in r.alertar})
    em_risco = (f" Fora isso, tem *{_plural(risco, 'produto', 'produtos')} em risco* de acabar nos próximos dias."
                if risco else "")
    recados = "".join(f"\n• {x[:300]}" for x in r.recados)   # logo abaixo da abertura, nos dois layouts
    if r.modo == "simulacao":
        n = len({(l.marca, l.canal, l.sku) for l in r.desligar})
        if r.sem_acao:   # dia de valer que virou simulação (Bling atrasado, sem curva): o porquê vem primeiro
            faria = (f"Se estivesse tudo certo, eu desligaria *{_plural(n, 'produto', 'produtos')}* que não "
                     f"aguentam nem 1,5–2 dias de venda." if n else "De todo jeito, hoje eu não desligaria nada.")
            return f"*Fala{NOME}! :wave:*\nHoje não mexi em nada: {r.sem_acao}. {faria}{em_risco}{recados}"
        faria = (f"se estivesse valendo, hoje eu desligaria *{_plural(n, 'produto', 'produtos')}* "
                 f"que não aguentam nem 1,5–2 dias de venda." if n else "hoje eu não desligaria nada.")
        return f"*Fala{NOME}! :wave:*\nAinda estou só simulando, não mexi em nada: {faria}{em_risco}{recados}"
    if r.modo == "aprovacao":
        return f"*Fala{NOME}! :wave:*\n{_pedido_de_ok(r)}{em_risco}{recados}"
    ok = [e for e in r.executado if e.resultado == "ok"]
    desl = sum(1 for e in ok if e.acao == "desligar")
    rel = sum(1 for e in ok if e.acao == "religar")
    zer, dev = (sum(1 for e in ok if e.acao == a) for a in ("zerar_proprio", "devolver_proprio"))
    falhou = len(r.executado) - len(ok)
    partes = []
    if desl:
        partes.append(f"desliguei *{_plural(desl, 'anúncio', 'anúncios')}* porque o estoque não aguentava "
                      f"nem 1,5–2 dias de venda")
    if rel:
        partes.append(f"religuei *{rel}* que voltaram a ter estoque")
    if zer:
        partes.append(f"zerei o estoque próprio de *{_plural(zer, 'anúncio', 'anúncios')} do Full* "
                      f"(o Full segue vendendo)")
    if dev:
        partes.append(f"devolvi o estoque próprio de *{dev}* que voltaram a ter estoque")
    feito = (_junta(partes) + ".") if partes else "não mexi em nenhum anúncio."
    if r.sem_acao:   # teto do dia: o porquê fica junto do que (não) foi feito
        feito = (f"{feito} Depois não executei mais nada: {r.sem_acao}." if partes
                 else f"não mexi em nenhum anúncio: {r.sem_acao}.")
    teste = " (só nos produtos da lista de teste)" if r.modo == "lista" else ""
    erro = f" {_plural(falhou, 'não deu', 'não deram')} certo, te conto abaixo." if falhou else ""
    return f"*Fala{NOME}! :wave:*\nHoje{teste} eu {feito}{erro}{em_risco}{recados}"


def _pedido_de_ok(r: Relatorio) -> str:
    """Modo aprovação: o que o robô quer fazer no TikTok e onde se aprova."""
    def n(ls: list[Linha]) -> int:
        return len({(l.marca, l.sku) for l in ls if l.canal == "tiktok"})
    partes = [t for c, t in ((n(r.desligar), f"desligar *{_plural(n(r.desligar), 'produto', 'produtos')}* que não "
                                             "aguentam nem 1,5–2 dias de venda"),
                             (n(r.religar), f"religar *{n(r.religar)}* que voltaram a ter estoque")) if c]
    if not partes:
        return "No TikTok, hoje não tenho nada para desligar nem religar."
    return (f"No TikTok, quero {_junta(partes)}. Cada um tem um cartão no canal do projeto: com o ok de "
            "alguém, eu faço em até 5 minutos.")


def montar(r: Relatorio) -> sb.Mensagem:
    """Sem rodapé (usuário, 03/12: "não mande isso"): os contadores (zerados, ok, sem venda) e os avisos
    do Airflow (kits, curva, status não lido) não vão para o Slack. Ficam no histórico e no MCP.
    O que quem lê precisa saber vem separado (`sem_acao`, `recados`) e entra na abertura."""
    blocos: list[dict] = [sb.secao(_abertura(r))]
    blocos += _feito(r)
    desligados, religados = _feitos(r.executado, "desligar"), _feitos(r.executado, "religar")
    canais = list(CANAIS) + sorted(
        {l.canal for l in r.desligar + r.religar + r.alertar + r.variacao_baixa} - set(CANAIS))
    for canal in canais:
        do_canal = lambda ls: [l for l in ls if l.canal == canal]  # noqa: E731
        # no teste/real, o que já entrou em "Desliguei" não se repete aqui
        desl = [l for l in do_canal(r.desligar) if (l.marca, l.canal, l.sku) not in desligados]
        rel = [l for l in do_canal(r.religar) if (l.marca, l.canal, l.sku) not in religados]
        alerta, var = do_canal(r.alertar), do_canal(r.variacao_baixa)
        if not (desl or rel or alerta or var):
            continue
        blocos.append(sb.divisor())
        blocos.append(sb.secao(f"*{CANAIS.get(canal, canal)}*"))
        rotulo = ("Desligaria" if r.modo == "simulacao" or canal != "tiktok"
                  else "Também estão no limite (fora da lista de teste)" if r.modo == "lista"
                  else "Aguardando ok para desligar" if r.modo == "aprovacao" else "Desligaria")
        blocos += _bloco(f":red_circle: {rotulo}", desl)
        blocos += _bloco(":large_green_circle: Religaria", rel)
        blocos += _bloco(":warning: Em risco, mas ainda no ar", alerta)
        blocos += _bloco(":large_yellow_circle: Uma variação acabando (o anúncio segue no ar)", var)
    if r.nao_tocou:
        blocos.append(sb.divisor())
        blocos += _bloco(":raised_hand: Não mexi", r.nao_tocou, max_linhas=8)
    zerados, devolvidos = _feitos(r.executado, "zerar_proprio"), _feitos(r.executado, "devolver_proprio")
    blocos += _bloco(":large_orange_circle: Zeraria o próprio (Full segue)",
                     [l for l in r.zerar_proprio if (l.marca, l.canal, l.sku) not in zerados])
    blocos += _bloco(":large_green_circle: Devolveria o próprio",
                     [l for l in r.devolver_proprio if (l.marca, l.canal, l.sku) not in devolvidos])
    em_tabela = tabela(r)
    ok = sum(1 for e in r.executado if e.resultado == "ok")
    resumo = (f"Fala{NOME}! Robô de anúncios {r.dia:%d/%m}: "
              + (f"{len(r.desligar)} desligaria, {len(r.alertar)} em risco" if r.modo in ("simulacao", "aprovacao")
                 else f"{ok} ação(ões) feitas, {len(r.alertar)} em risco"))
    # shortcut: os dois layouts convivem até a tabela rodar uns dias no Slack; depois, apagar `_bloco`/`_feito`
    reserva = sb.limitar(blocos)
    return sb.Mensagem(texto=resumo, blocos=[blocos[0]] + em_tabela if em_tabela else reserva, reserva=reserva)


def _junta(partes: list[str]) -> str:
    return ", ".join(partes[:-1]) + " e " + partes[-1] if len(partes) > 1 else partes[0]


def montar_novidades(r: Relatorio) -> Optional[sb.Mensagem]:
    """Rodada da hora: só o que mudou desde a anterior; o que foi feito leva os números do relatório.
    Nada mudou: None (não sai mensagem)."""
    n = r.novidades
    feitos = _feitos(n.executado)   # o que foi feito (qualquer ação) não conta como "entrou" nem "voltou"
    desligados, zerados = _feitos(n.executado, "desligar"), _feitos(n.executado, "zerar_proprio")

    def com(ls: list[Linha], acao: str) -> list[Linha]:
        return [l for l in ls if (l.marca, l.canal, l.sku) in _feitos(n.executado, acao)]

    def sem(ls: list[Linha]) -> list[Linha]:
        return [l for l in ls if (l.marca, l.canal, l.sku) not in feitos]

    zerar = {(l.marca, l.canal, l.sku): l for l in n.zerar_proprio + com(r.zerar_proprio, "zerar_proprio")}
    so_isto = r.model_copy(update={"desligar": n.desligar + com(r.desligar, "desligar"),
                                   "religar": com(r.religar, "religar"), "alertar": [],
                                   "variacao_baixa": n.variacao_baixa, "nao_tocou": n.nao_tocou,
                                   "zerar_proprio": list(zerar.values()),
                                   "devolver_proprio": com(r.devolver_proprio, "devolver_proprio"),
                                   "executado": n.executado, "novidades": None})
    ok = [e for e in n.executado if e.resultado == "ok"]
    desl, rel, zer, dev = (sum(1 for e in ok if e.acao == a)
                           for a in ("desligar", "religar", "zerar_proprio", "devolver_proprio"))
    falhou = len(n.executado) - len(ok)
    entrou = len({(l.marca, l.canal, l.sku) for l in sem(n.desligar + n.variacao_baixa + n.nao_tocou + n.zerar_proprio)})
    voltou = len({(l.marca, l.canal, l.sku) for l in sem(n.saiu)})
    onde = " " + _junta([_no(c) for c in dict.fromkeys(l.canal for l in sem(n.saiu))]) if voltou else ""
    partes = [t for c, t in ((desl, f"desliguei *{_plural(desl, 'anúncio', 'anúncios')}*"),
                             (rel, f"religuei *{_plural(rel, 'anúncio', 'anúncios')}*"),
                             (zer, f"zerei o próprio de *{_plural(zer, 'anúncio', 'anúncios')} do Full*"),
                             (dev, f"devolvi o próprio de *{_plural(dev, 'anúncio', 'anúncios')}*"),
                             (falhou, f"{_plural(falhou, 'ação não deu', 'ações não deram')} certo"),
                             (entrou, f"*{_plural(entrou, 'produto entrou', 'produtos entraram')} no limite*"),
                             (voltou, f"*{_plural(voltou, 'produto voltou', 'produtos voltaram')} a ter estoque*{onde}"))
              if c]
    if not partes:
        return None
    simulando = (" · ainda só simulando" if r.modo == "simulacao"
                 else " · os novos têm cartão para aprovar" if r.modo == "aprovacao" and r.propostas else "")
    abertura = sb.secao(f"*Atualização das {n.hora}h*{simulando}: desde a última rodada, {_junta(partes)}.")
    reserva = sb.limitar([abertura] + _feito(so_isto)
                         + _bloco(":red_circle: Entrou no limite",
                                  [l for l in so_isto.desligar if (l.marca, l.canal, l.sku) not in desligados])
                         + _bloco(":large_yellow_circle: Uma variação acabando (o anúncio segue no ar)", n.variacao_baixa)
                         + _bloco(":large_orange_circle: Zeraria o próprio (Full segue)",
                                  [l for l in n.zerar_proprio if (l.marca, l.canal, l.sku) not in zerados])
                         + _bloco(":large_green_circle: Voltou a ter estoque", sem(n.saiu))
                         + _bloco(":raised_hand: Não mexi", n.nao_tocou, max_linhas=8))
    # o que está desligado de fato no TikTok (r.desligar é o plano: em aprovação o anúncio segue no ar)
    desligados_tiktok = ({(e.marca, s.upper()) for e in r.executado + n.executado for s in e.skus
                          if e.canal == "tiktok" and e.acao == "desligar" and e.resultado == "ok"}
                         | {(l.marca, l.sku.upper()) for l in r.nao_tocou
                            if l.canal == "tiktok" and "segue desligado" in l.motivo})
    em_tabela = tabela(so_isto, voltou=n.saiu, referencia=r.alertar + r.desligar + r.nao_tocou + r.religar,
                       desligados_tiktok=desligados_tiktok)   # números dos componentes
    return sb.Mensagem(texto=f"Robô de anúncios {r.dia:%d/%m}, atualização das {n.hora}h",
                       blocos=[abertura] + em_tabela if em_tabela else reserva, reserva=reserva)


def para_dm(r: Relatorio) -> Relatorio:
    """A DM já tem a frase geral com o canal de cada um (airflow #3289): a só do TikTok é do canal do projeto."""
    # texto casado com estado.aviso_memoria_tiktok do airflow: mudou lá, mude aqui
    return r.model_copy(update={"recados": [x for x in r.recados if "fora do ar no TikTok por causa do robô" not in x]})


def mensagem(r: Relatorio) -> Optional[sb.Mensagem]:
    """O relatório inteiro, ou só o que mudou na rodada da hora (None: nada mudou)."""
    return montar(r) if r.novidades is None else montar_novidades(r)


#: como o cartão fala de cada ação (o "Recebi" do bot usa "tirar do ar" / "voltar ao ar")
_ACAO_CARTAO = {"desligar": "Vou tirar do ar no TikTok", "religar": "Vou voltar ao ar no TikTok"}


def chave_proposta(dia: date, p: Proposta) -> str:
    """Um cartão por ação, produto e dia: a próxima rodada não pergunta de novo o que ainda espera o ok."""
    return f"anuncios-proposta:{dia.isoformat()}:{p.acao}:{p.marca}:{p.canal}:{','.join(sorted(p.skus))}"


_REGUA = re.compile(r"abaixo de (\d+(?:[.,]\d+)?) dias")


def _vende(x: Optional[float]) -> str:
    return f"~{_n(x, 1 if x < 10 else 0)}/dia" if x else "–"


def _por_que(p: Proposta) -> list[str]:
    """O porquê do cartão numa frase e a conta logo abaixo (usuário, 04/12: "diga vou desligar o produto X
    porque o seu componente Y dura só 2 dias nesse ritmo de vendas": 2.639 de estoque e 534/dia, sozinhos,
    não explicam um kit que acaba em 2 dias)."""
    if p.acao == "religar":
        dura = f"dá para *{_dias(p.cobertura)}*" if p.cobertura is not None else "cobre a venda de novo"
        return [f"Porque o estoque voltou: {dura} nesse ritmo de vendas.",
                f"> :package: estoque: *{_n(p.estoque)}*", f"> :shopping_trolley: vende *{_vende(p.x)}*"]
    somada, b = _SOMADA.search(p.motivo), p.base
    comp = b.sku if b else somada.group(1) if somada else None
    if comp and comp.upper() not in {s.upper() for s in p.skus}:   # kit que divide o estoque de um componente
        nome = f" {b.nome}" if b and b.nome else ""
        linhas = [f"Porque o seu componente {_cod(comp)}{nome} dura só *{_dias(_acaba_em(p))}* nesse ritmo de "
                  "vendas (ele também sai avulso e em outros kits)."]
        if b:
            linhas += [f"> :package: estoque do {_cod(comp)}: *{_n(b.estoque)}*",
                       f"> :shopping_trolley: saem *{_vende(b.saida)}* dele, somando avulso e kits",
                       f"> :point_right: este kit sozinho leva *{_vende(p.x)}*: é o que mais gasta, e sem ele o "
                       f"{_cod(comp)} dura mais para os outros"]
        return linhas
    if comp:   # o avulso é quem mais gasta o próprio estoque
        linhas = [f"Porque o estoque dele dura só *{_dias(_acaba_em(p))}* nesse ritmo de vendas, somando o "
                  "avulso e os kits que levam ele."]
        if b:
            linhas += [f"> :package: estoque: *{_n(b.estoque)}*",
                       f"> :shopping_trolley: saem *{_vende(b.saida)}*, somando avulso e kits",
                       f"> :point_right: o avulso sozinho leva *{_vende(p.x)}*: é o que mais gasta"]
        return linhas
    if p.cobertura is None:
        return [f"_{p.motivo[:200]}_"] if p.motivo else []
    regua = _REGUA.search(p.motivo)
    tiro = (f" (tiro do ar abaixo de {regua.group(1).replace('.', ',')} dias" + (f" na curva {p.curva}" if p.curva else "") + ")"
            if regua else "")
    return [f"Porque o estoque dura só *{_dias(p.cobertura)}* nesse ritmo de vendas{tiro}.",
            f"> :package: estoque: *{_n(p.estoque)}*", f"> :shopping_trolley: vende *{_vende(p.x)}*"]


def cartao(p: Proposta) -> sb.Mensagem:
    """O pedido de ok. Os botões são os do cartão de ordem do agente (mesmo `action_id` e valor = a ordem):
    quem trata o clique é o bot, que confere o autorizado, responde "Recebi" na thread e fecha o cartão."""
    marca = MARCAS.get(p.marca, p.marca)
    produto = (" · ".join(_cod(s) for s in p.skus) + (f" {p.nome}" if p.nome else "")
               + (f" · curva {p.curva}" if p.curva else ""))
    md = f"*{_ACAO_CARTAO[p.acao]} · {marca}. De acordo?*\n{produto}\n" + "\n".join(_por_que(p))
    ordem = json.dumps({"acao": p.acao, "skus": [s.upper() for s in p.skus], "marca": p.marca})
    nao = "Manter no ar" if p.acao == "desligar" else "Deixar fora"
    blocos = [sb.secao(md), {"type": "actions", "elements": [
        {"type": "button", "action_id": "ordem_confirmar", "style": "primary",
         "text": {"type": "plain_text", "text": "De acordo"}, "value": ordem},
        {"type": "button", "action_id": "ordem_cancelar", "text": {"type": "plain_text", "text": nao}, "value": ordem},
    ]}]
    return sb.Mensagem(texto=f"{_ACAO_CARTAO[p.acao]}: {', '.join(p.skus)} ({marca}). De acordo?", blocos=blocos)


def para_todos(m: Optional[sb.Mensagem]) -> Optional[sb.Mensagem]:
    """Mensagem do canal sobre ligar e desligar avisa o canal inteiro (usuário, 04/12: "toda mensagem sobre
    ligar e desligar produtos a Torre deve marcar o canal inteiro, para dar visibilidade"). Vai no texto da
    notificação e no 1º bloco; os cartões, logo abaixo, não repetem (seriam 20+ avisos por rodada)."""
    if m is None:
        return None

    def marca(blocos: list[dict]) -> list[dict]:
        if not blocos or blocos[0].get("type") != "section":
            return [sb.secao("<!channel>")] + list(blocos)
        b = dict(blocos[0], text=dict(blocos[0]["text"], text="<!channel> " + blocos[0]["text"]["text"]))
        return [b] + list(blocos[1:])
    return sb.Mensagem(texto="<!channel> " + m.texto, blocos=marca(m.blocos), reserva=marca(m.reserva) if m.reserva else [])
