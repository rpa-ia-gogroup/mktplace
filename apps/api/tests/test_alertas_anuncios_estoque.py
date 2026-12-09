"""Rota /alertas/anuncios-estoque: o DAG do robô de anúncios manda o resultado, a Torre avisa."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.main import app
from app.routers import alertas as rota
from app.services import torre_anuncios_estoque as tae
from app.services.slack_dm import ResultadoEnvio, SlackFalhou

SEGREDO = "segredo-do-gatilho"
URL = "/api/v1/alertas/anuncios-estoque"
LINHA = {"marca": "apice", "canal": "tiktok", "sku": "20563", "curva": "AA", "estoque": 1643, "x": 897.8,
         "cobertura": 1.83, "motivo": "cobertura abaixo de 2 dias", "anuncios": ["1731"]}
KIT = dict(LINHA, sku="KIT069", curva="A", x=305.4, cobertura=5.4, motivo="componente 20563 desligado no canal")
CORPO = {"dia": "2026-12-02", "modo": "simulacao", "desligar": [LINHA, KIT], "alertar": [], "zerados": 186,
         "sem_base": 415, "ok": 915, "avisos": ["73 kits sem composição"]}


class _Espiao:
    def __init__(self, devolve=None, levanta=None):
        self.devolve, self.levanta, self.chamadas = devolve, levanta, []

    def __call__(self, *args, **kwargs):
        self.chamadas.append((args, kwargs))
        if self.levanta:
            raise self.levanta
        return self.devolve


@pytest.fixture
def ambiente(monkeypatch):
    s = rota.settings
    monkeypatch.setattr(s, "alerta_webhook_secret", SecretStr(SEGREDO))
    monkeypatch.setattr(s, "slack_bot_token", SecretStr("xoxb-token"))
    monkeypatch.setattr(s, "anuncios_estoque_destinatarios", "dono@x.com")
    monkeypatch.setattr(s, "expedicao_alerta_destinatarios", "outro@x.com")
    monkeypatch.setattr(s, "anuncios_estoque_canal_tiktok", "C-TTK")
    enviar = _Espiao(devolve=ResultadoEnvio(enviados=1, ja_tinham=0))
    monkeypatch.setattr(rota, "enviar_dm_sem_repetir", enviar)
    monkeypatch.setattr(rota, "postar_no_canal_sem_repetir", _Espiao(devolve=True))
    return TestClient(app), enviar


def _post(cliente, corpo=CORPO, token=SEGREDO, **params):
    return cliente.post(URL, json=corpo, params=params, headers={} if token is None else {"X-Alerta-Token": token})


def test_envia_so_aos_destinatarios_do_robo_com_chave_do_dia(ambiente):
    cliente, enviar = ambiente
    r = _post(cliente)
    assert r.status_code == 200 and r.json()["enviados"] == 1
    args, kwargs = enviar.chamadas[0]
    assert args[1] == ["dono@x.com"]
    assert args[3] == "anuncios-estoque:2026-12-02:simulacao"
    texto = json.dumps(kwargs["reserva"], ensure_ascii=False)
    assert "Fala{nome}!" in texto and "só simulando, não mexi em nada" in texto
    assert ":red_circle: Desligaria*" in texto and "`20563` Ápice —" in texto
    # o que vai primeiro é a tabela; os tópicos acima são a reserva, se o Slack recusar o bloco novo
    assert [b["type"] for b in kwargs["blocos"]] == ["section", "markdown"]
    # sem rodapé: contadores e avisos do Airflow não vão para o Slack (ficam no histórico)
    tudo = json.dumps(kwargs["blocos"] + kwargs["reserva"], ensure_ascii=False)
    assert "zerados" not in tudo and "sem composição" not in tudo and "sem venda suficiente" not in tudo
    assert "| 🔴 Desligaria | `20563` |" in kwargs["blocos"][1]["text"]
    assert "sai junto com o `20563`" in texto          # kit mostra por que caiu


def test_token_errado_401_e_sem_segredo_503(ambiente, monkeypatch):
    cliente, enviar = ambiente
    assert _post(cliente, token="x").status_code == 401
    assert _post(cliente, token=None).status_code == 401
    monkeypatch.setattr(rota.settings, "alerta_webhook_secret", SecretStr(""))
    assert _post(cliente).status_code == 503
    assert enviar.chamadas == []


def test_sem_destinatarios_503_mas_simular_funciona(ambiente, monkeypatch):
    cliente, enviar = ambiente
    monkeypatch.setattr(rota.settings, "anuncios_estoque_destinatarios", "")
    assert _post(cliente).status_code == 503
    r = _post(cliente, simular="true")
    assert r.status_code == 200 and r.json()["blocos"] and enviar.chamadas == []


def test_slack_falhou_502_sem_vazar_detalhe(ambiente, monkeypatch):
    cliente, _ = ambiente
    monkeypatch.setattr(rota, "enviar_dm_sem_repetir", _Espiao(levanta=SlackFalhou("dono@x.com: erro")))
    r = _post(cliente)
    assert r.status_code == 502 and "dono@x.com" not in r.text


def test_canal_do_projeto_recebe_so_o_tiktok(ambiente, monkeypatch):
    cliente, enviar = ambiente
    postar = _Espiao(devolve=True)
    monkeypatch.setattr(rota, "postar_no_canal_sem_repetir", postar)
    corpo = dict(CORPO, desligar=[LINHA, dict(LINHA, canal="shopee", sku="10125")],
                 avisos=["Status dos anúncios ml/barbours não lido (HTTPError): nada mexido.", "Curva ABC indisponível"])
    r = _post(cliente, corpo=corpo)
    assert r.status_code == 200 and r.json()["canal"] is True
    args, kwargs = postar.chamadas[0]
    assert args[1] == "C-TTK" and args[3] == "anuncios-estoque:2026-12-02:simulacao"
    texto = json.dumps(kwargs["blocos"], ensure_ascii=False)
    assert "`20563`" in texto and "10125" not in texto and "Shopee" not in texto
    assert "Curva ABC" not in texto and "ml/barbours" not in texto and "zerados" not in texto   # sem rodapé
    assert "10125" in json.dumps(enviar.chamadas[0][1]["blocos"])   # a DM segue completa


def test_canal_e_dm_sao_independentes_e_qualquer_falha_da_502(ambiente, monkeypatch):
    cliente, enviar = ambiente
    monkeypatch.setattr(rota, "postar_no_canal_sem_repetir", _Espiao(levanta=SlackFalhou("not_in_channel")))
    assert _post(cliente).status_code == 502 and len(enviar.chamadas) == 1   # a DM saiu
    postar = _Espiao(devolve=True)
    monkeypatch.setattr(rota, "postar_no_canal_sem_repetir", postar)
    monkeypatch.setattr(rota, "enviar_dm_sem_repetir", _Espiao(levanta=SlackFalhou("erro")))
    assert _post(cliente).status_code == 502 and len(postar.chamadas) == 1   # o canal recebeu
    monkeypatch.setattr(rota.settings, "anuncios_estoque_canal_tiktok", "")
    monkeypatch.setattr(rota, "enviar_dm_sem_repetir", enviar)
    r = _post(cliente)
    assert r.status_code == 200 and "canal" not in r.json() and len(postar.chamadas) == 1   # sem canal: só DM


def test_erro_do_robo_vai_so_na_dm(ambiente, monkeypatch):
    cliente, enviar = ambiente
    postar = _Espiao(devolve=True)
    monkeypatch.setattr(rota, "postar_no_canal_sem_repetir", postar)
    erro = {"dia": "2026-12-03", "etapa": "ler o status dos anúncios", "erro": "RuntimeError: Data `Mart` vazio",
            "tentativa": 1, "tentativas": 2}

    def avisar(corpo, token=SEGREDO):
        return cliente.post(URL + "/erro", json=corpo, headers={"X-Alerta-Token": token})

    r = avisar(erro)
    assert r.status_code == 200 and r.json() == {"postou": True} and postar.chamadas == []   # canal: só TikTok
    args, kwargs = enviar.chamadas[0]
    texto = json.dumps(kwargs["blocos"], ensure_ascii=False)
    assert args[1] == ["dono@x.com"] and "ler o status dos anúncios" in texto and "tentativa 1 de 2" in texto
    assert "Data 'Mart' vazio" in texto and "não cheguei a mexer" in texto
    assert avisar(dict(erro, tentativa=2, agiu=True)).status_code == 200
    texto2 = json.dumps(enviar.chamadas[1][1]["blocos"], ensure_ascii=False)
    assert "Não tento mais hoje" in texto2 and "já ter mexido" in texto2
    assert enviar.chamadas[1][0][3] != args[3]         # cada tentativa tem a sua chave
    assert avisar(erro, token="x").status_code == 401
    monkeypatch.setattr(rota.settings, "anuncios_estoque_destinatarios", "")
    assert avisar(erro).status_code == 503 and len(enviar.chamadas) == 2


def test_entrada_invalida_422(ambiente):
    cliente, enviar = ambiente
    assert _post(cliente, corpo=dict(CORPO, modo="outro")).status_code == 422
    assert enviar.chamadas == []


def test_muitas_linhas_corta_em_15_e_conta_o_resto():
    r = tae.Relatorio(dia="2026-12-02", modo="simulacao", desligar=[dict(LINHA, sku=f"S{i}") for i in range(40)])
    texto = json.dumps(tae.montar(r).reserva, ensure_ascii=False)
    assert "desligaria *40 produtos*" in texto and "e mais 25" in texto


def test_separa_por_canal_e_kit_arrastado_aponta_o_componente():
    r = tae.Relatorio(dia="2026-12-02", modo="simulacao", desligar=[
        dict(LINHA, canal="shopee", sku="S1"), dict(LINHA, canal="tiktok", sku="T1"),
        dict(LINHA, canal="tiktok", sku="KIT9", motivo="componente T1 desligado no canal")])
    texto = json.dumps(tae.montar(r).reserva, ensure_ascii=False)
    assert texto.index("*TikTok*") < texto.index("`T1`") < texto.index("*Shopee*") < texto.index("`S1`")
    assert "`KIT9`" in texto and "sai junto com o `T1`" in texto and "*ML*" not in texto


def test_modo_lista_mostra_o_que_foi_feito_de_verdade_no_topo():
    r = tae.Relatorio(dia="2026-12-03", modo="lista", desligar=[dict(LINHA, canal="tiktok", sku="T1")],
                      executado=[dict(marca="apice", canal="tiktok", anuncio="99", acao="desligar", resultado="ok",
                                      skus=["T1"]),
                                 dict(marca="apice", canal="tiktok", anuncio="98", acao="religar",
                                      resultado="erro: 12052700 produto em revisão", skus=["T2"])])
    texto = json.dumps(tae.montar(r).reserva, ensure_ascii=False)
    assert "só nos produtos da lista de teste" in texto and "desliguei *1 anúncio*" in texto
    assert "1 não deu certo" in texto
    assert texto.index("Desliguei*") < texto.index("Não consegui*") < texto.index("não consegui religar")
    assert "`T1` Ápice —" in texto and "*TikTok*" not in texto   # T1 já está em Desliguei: não repete


def test_primeiro_nome_de_quem_recebe():
    from app.services.slack_dm import com_nome
    m = tae.montar(tae.Relatorio(dia="2026-12-03", modo="simulacao"))
    texto, blocos = com_nome(m.texto, m.blocos, {"profile": {"first_name": "João"}})
    assert texto.startswith("Fala, João!") and "Fala, João!" in json.dumps(blocos, ensure_ascii=False)
    texto, _ = com_nome(m.texto, m.blocos, {})
    assert texto.startswith("Fala! Robô")


def test_chave_muda_quando_o_robo_age_e_nao_quando_repete():
    feito = dict(marca="apice", canal="tiktok", anuncio="99", acao="desligar", resultado="ok", skus=["T1"])
    sem = tae.Relatorio(dia="2026-12-03", modo="lista")
    um = tae.Relatorio(dia="2026-12-03", modo="lista", executado=[feito])
    dois = tae.Relatorio(dia="2026-12-03", modo="lista", executado=[feito, dict(feito, anuncio="98")])
    assert tae.chave(sem) == "anuncios-estoque:2026-12-03:lista"
    assert tae.chave(um).startswith(tae.chave(sem) + ":") and tae.chave(um) != tae.chave(dois)
    assert tae.chave(um) == tae.chave(tae.Relatorio(dia="2026-12-03", modo="lista", executado=[feito]))
    falhou = tae.Relatorio(dia="2026-12-03", modo="lista", executado=[dict(feito, resultado="erro: x")])
    assert tae.chave(falhou) != tae.chave(um)   # o que falhou e depois deu certo também avisa


def test_feito_sem_linha_no_plano_nao_inventa_numero_e_nao_repete_sku():
    feito = dict(marca="apice", canal="tiktok", anuncio="99", acao="desligar", resultado="ok", skus=["T9"])
    r = tae.Relatorio(dia="2026-12-03", modo="lista", executado=[feito, dict(feito, anuncio="98")],
                      desligar=[dict(LINHA, sku="KIT1", motivo="componente A, B desligado no canal")])
    texto = json.dumps(tae.montar(r).reserva, ensure_ascii=False)
    assert texto.count("`T9` Ápice · TikTok") == 1 and "– un" not in texto
    assert "sai junto com o `A, B`" in texto


# --- Tabela Markdown (usuário, 03/12: nome do produto, em tabela) ---

def _tabela(r) -> list[str]:
    (bloco,) = [b for b in tae.montar(r).blocos if b["type"] == "markdown"]
    return bloco["text"].split("\n")


def test_tabela_traz_nome_numeros_e_some_com_a_coluna_obs_vazia():
    r = tae.Relatorio(dia="2026-12-03", modo="simulacao",
                      desligar=[dict(LINHA, nome="Creme | de *Pentear* 500g")], alertar=[dict(LINHA, sku="X_1", cobertura=3.3)])
    cab, alinha, desl, risco = _tabela(r)
    assert cab == "| Situação | SKU | Produto | Marca | Estoque | Vende/dia | Acaba em |"
    assert alinha == "| :-- | :-- | :-- | :-- | --: | --: | --: |"
    # `|` no nome quebraria a tabela e `*` viraria negrito
    assert desl == "| 🔴 Desligaria | `20563` | Creme / de \\*Pentear\\* 500g | Ápice | 1.643 | 898 | 1,8 dia |"
    assert risco == "| ⚠️ Em risco | `X_1` | – | Ápice | 1.643 | 898 | 3,3 dias |"   # sem nome: só o código, sem escape dentro do código


def test_tabela_explica_kit_arrastado_saida_somada_e_o_que_nao_tocou():
    somada = "saída somada do 20688 (avulso e kits) só cobre 1,9 dia(s): sai quem mais vende"
    r = tae.Relatorio(dia="2026-12-03", modo="simulacao", desligar=[
        KIT, dict(LINHA, sku="KIT073", cobertura=3.05, motivo=somada),
        dict(LINHA, sku="20688", cobertura=2.4, motivo=somada), dict(LINHA, canal="shopee", sku="S1")],
        nao_tocou=[dict(LINHA, canal="ml", sku="M1", motivo="pausado por outra pessoa: robô não religa"),
                   dict(LINHA, sku="K2", motivo="segue desligado pelo robô: " + somada),
                   dict(LINHA, sku="K3", motivo="saída somada do ZZ9 (avulso e kits) só cobre 1,2 dia(s): sai quem mais vende")],
        demais=[dict(LINHA, sku="20688", nome="Ativador Cachos 500g", motivo="")])
    linhas = _tabela(r)
    assert linhas[0].startswith("| Situação | Canal | SKU |") and linhas[0].endswith("| Acaba em | Obs. |")
    por_sku = {l.split("|")[3].strip(): l for l in linhas[2:]}
    # a coluna mostra a conta que decide (avulso + kits), não a do SKU sozinho
    assert "| 1.643 | 865 | 1,9 dia | estoque e venda do componente `20688` (Ativador Cachos 500g), somando avulso e kits: este é o que mais gasta |" in por_sku["`KIT073`"]
    assert "| 1.643 | 865 | 1,9 dia | estoque e venda somando o avulso e os kits que levam ele |" in por_sku["`20688`"]
    assert "| kit: sai junto com o `20563` |" in por_sku["`KIT069`"]
    # não tocado pela saída somada: o passo segue na Obs. e o Acaba em mostra a soma
    assert por_sku["`K2`"].endswith("| 1.643 | 865 | 1,9 dia | segue desligado pelo robô: estoque e venda do componente `20688` (Ativador Cachos 500g), somando avulso e kits |")
    # componente fora do relatório: colunas seguem do SKU e a Obs. não diz que são do componente
    assert por_sku["`K3`"].endswith("| 1.643 | 898 | 1,2 dia | não mexi: acaba junto com o `ZZ9`, que também sai avulso e em outros kits |")
    assert por_sku["`S1`"].startswith("| 🔴 Desligaria | Shopee |")
    assert por_sku["`M1`"].startswith("| ✋ Não mexi | ML |") and "pausado por outra pessoa" in por_sku["`M1`"]
    assert linhas.index(por_sku["`KIT069`"]) > linhas.index(por_sku["`20688`"])   # kit arrastado no fim do canal


def test_tabela_ordena_pelo_numero_que_mostra_e_avisa_quando_o_slack_recolhe():
    somada = "saída somada do 20688 (avulso e kits) só cobre 1,2 dia(s): sai quem mais vende"
    r = tae.Relatorio(dia="2026-12-03", modo="simulacao", desligar=[
        dict(LINHA, sku="B", cobertura=1.9), dict(LINHA, sku="A", cobertura=2.4, motivo=somada)])
    assert [x.split("|")[2].strip() for x in _tabela(r)[2:]] == ["`A`", "`B`"]   # 1,2 dia (da soma) antes de 1,9
    assert [b["type"] for b in tae.tabela(r)] == ["markdown"]                     # tabela curta: sem dica
    longa = tae.Relatorio(dia="2026-12-03", modo="simulacao", desligar=[dict(LINHA, sku=f"S{i}") for i in range(9)])
    _, dica = tae.tabela(longa)
    assert dica["type"] == "context" and "9 linhas" in dica["elements"][0]["text"]
    assert dica not in tae.montar(longa).reserva                                  # nos tópicos não há tabela para abrir


def test_tabela_no_teste_mostra_feito_e_erro_no_topo_sem_repetir_no_plano():
    r = tae.Relatorio(dia="2026-12-03", modo="lista", desligar=[dict(LINHA, sku="T1", nome="Sérum"), dict(LINHA, sku="T3")],
                      executado=[dict(marca="apice", canal="tiktok", anuncio="98", acao="religar",
                                      resultado="erro: 12052700 produto em revisão", skus=["T2"]),
                                 dict(marca="apice", canal="tiktok", anuncio="99", acao="desligar", resultado="ok",
                                      skus=["T1"])])
    linhas = _tabela(r)[2:]
    assert [l.split("|")[1].strip() for l in linhas] == ["🔴 Desliguei", "❌ Não consegui religar",
                                                         "🟠 No limite (fora do teste)"]
    assert "`T1` | Sérum |" in linhas[0] and "12052700 produto em revisão" in linhas[1] and "`T3`" in linhas[2]


def test_tabela_corta_em_40_e_relatorio_vazio_fica_sem_tabela():
    r = tae.Relatorio(dia="2026-12-02", modo="simulacao", desligar=[dict(LINHA, sku=f"S{i}") for i in range(45)])
    linhas = _tabela(r)
    assert len(linhas) == 2 + tae.MAX_TABELA + 2 and linhas[-1] == "_e mais 5_"
    vazio = tae.montar(tae.Relatorio(dia="2026-12-02", modo="simulacao"))
    assert vazio.blocos == vazio.reserva and all(b["type"] != "markdown" for b in vazio.blocos)


def test_motivo_de_nao_agir_e_recados_entram_na_abertura_dos_dois_layouts():
    travados = ("2 produto(s) travados por ordem no Slack (não mexo até mandarem liberar): "
                "40159 (fora do ar), 10125 (no ar).")
    m = tae.montar(tae.Relatorio(dia="2026-12-04", modo="simulacao", desligar=[LINHA], recados=[travados],
                                 sem_acao="o estoque do Bling está atrasado", avisos=["Kits: 349 pela API do Bling"]))
    for blocos in (m.blocos, m.reserva):
        abertura = blocos[0]["text"]["text"]
        assert ("Hoje não mexi em nada: o estoque do Bling está atrasado. Se estivesse tudo certo, "
                "eu desligaria *1 produto*") in abertura
        assert "Ainda estou só simulando" not in abertura and abertura.endswith(f"\n• {travados}")
    assert "Kits: 349" not in json.dumps(m.blocos + m.reserva, ensure_ascii=False)   # aviso técnico segue fora

    teto = tae.montar(tae.Relatorio(dia="2026-12-04", modo="real", sem_acao="37 ações passam do teto de 30/dia"))
    assert "Hoje eu não mexi em nenhum anúncio: 37 ações passam do teto de 30/dia." in teto.reserva[0]["text"]["text"]
    feito = {"marca": "apice", "canal": "tiktok", "anuncio": "1731", "acao": "desligar", "resultado": "ok",
             "skus": ["20563"]}
    parte = tae.montar(tae.Relatorio(dia="2026-12-04", modo="real", executado=[feito], sem_acao="o teto"))
    assert "nem 1,5–2 dias de venda. Depois não executei mais nada: o teto." in parte.reserva[0]["text"]["text"]

    hoje = tae.montar(tae.Relatorio(dia="2026-12-04", modo="simulacao", desligar=[LINHA])).blocos[0]["text"]["text"]
    assert "Ainda estou só simulando" in hoje and "•" not in hoje   # sem recado, a mensagem de hoje não muda


def test_disparo_manual_tem_chave_propria():
    base = dict(dia="2026-12-03", modo="simulacao")
    assert tae.chave(tae.Relatorio(**base, rodada="ZfeMzXNA")) == "anuncios-estoque:2026-12-03:simulacao:ZfeMzXNA"
    assert tae.chave(tae.Relatorio(**base)) == "anuncios-estoque:2026-12-03:simulacao"


# ---------- rodada de hora em hora: depois do relatório das 8h, só o que mudou ----------
SAIU = dict(LINHA, sku="10001", estoque=500, x=10, cobertura=50, motivo="cobertura de 50 dias")
NOVA = dict(LINHA, sku="20688", estoque=30, x=20, cobertura=1.5)


def test_rodada_da_hora_manda_so_o_que_mudou_com_chave_da_hora(ambiente, monkeypatch):
    cliente, enviar = ambiente
    postar = _Espiao(devolve=True)
    monkeypatch.setattr(rota, "postar_no_canal_sem_repetir", postar)
    corpo = dict(CORPO, desligar=[LINHA, KIT, NOVA, dict(NOVA, canal="shopee", sku="S1")],
                 novidades={"hora": 9, "desligar": [NOVA, dict(NOVA, canal="shopee", sku="S1")], "saiu": [SAIU]})
    r = _post(cliente, corpo=corpo)
    assert r.status_code == 200 and r.json()["enviados"] == 1
    args, kwargs = enviar.chamadas[0]
    assert args[3] == "anuncios-estoque:2026-12-02:simulacao:09h"
    assert "9h" in args[2]
    abertura, tabela = kwargs["blocos"][0]["text"]["text"], kwargs["blocos"][1]["text"]
    assert abertura.startswith("*Atualização das 9h*") and "simulando" in abertura
    assert "*2 produtos entraram no limite*" in abertura and "*1 produto voltou a ter estoque*" in abertura
    assert "| 🔴 Desligaria | TikTok | `20688` |" in tabela and "| 🟢 Voltou a ter estoque | TikTok | `10001` |" in tabela
    assert "`20563`" not in tabela and "KIT069" not in tabela   # o que não mudou não se repete
    assert "`20688`" in json.dumps(kwargs["reserva"], ensure_ascii=False)
    args, kwargs = postar.chamadas[0]
    assert args[3] == "anuncios-estoque:2026-12-02:simulacao:09h"
    texto = json.dumps(kwargs["blocos"], ensure_ascii=False)
    assert "`20688`" in texto and "S1" not in texto and "*1 produto entrou no limite*" in texto


def test_rodada_da_hora_sem_mudanca_nao_manda_nada_mas_grava_o_historico(ambiente, monkeypatch):
    cliente, enviar = ambiente
    postar, gravar = _Espiao(devolve=True), _Espiao()
    monkeypatch.setattr(rota, "postar_no_canal_sem_repetir", postar)
    monkeypatch.setattr(rota.robo_anuncios_historico, "gravar", gravar)
    app.dependency_overrides[rota.get_db] = lambda: object()
    try:
        r = _post(cliente, corpo=dict(CORPO, novidades={"hora": 10}))
    finally:
        app.dependency_overrides.pop(rota.get_db, None)
    assert r.status_code == 200 and r.json()["enviados"] == 0
    assert enviar.chamadas == [] and postar.chamadas == []
    assert len(gravar.chamadas) == 1 and gravar.chamadas[0][0][1].desligar[0].sku == "20563"   # o histórico é o relatório inteiro
    simulado = _post(cliente, corpo=dict(CORPO, novidades={"hora": 10}), simular="true").json()
    assert simulado["mensagem"] is None and simulado["blocos"] is None
    # só a mudança de outro canal: a DM avisa, o canal do TikTok fica quieto
    r = _post(cliente, corpo=dict(CORPO, novidades={"hora": 11, "saiu": [dict(SAIU, canal="ml")]}))
    assert r.status_code == 200 and len(enviar.chamadas) == 1 and postar.chamadas == []


def test_rodada_da_hora_mostra_o_que_fez_com_os_numeros_do_relatorio():
    feito = dict(marca="apice", canal="tiktok", anuncio="1731", acao="desligar", resultado="ok", skus=["20563"])
    religou = dict(feito, anuncio="77", acao="religar", skus=["10001"])
    r = tae.Relatorio(dia="2026-12-04", modo="real", desligar=[LINHA], executado=[feito, religou],
                      novidades={"hora": 11, "desligar": [LINHA], "saiu": [SAIU], "executado": [feito, religou]})
    m = tae.mensagem(r)
    abertura, tabela = m.blocos[0]["text"]["text"], m.blocos[1]["text"]
    assert abertura == "*Atualização das 11h*: desde a última rodada, desliguei *1 anúncio* e religuei *1 anúncio*."
    linhas = [l for l in tabela.split("\n") if l.startswith("| ")][2:]
    assert len(linhas) == 2, tabela   # o que foi feito não se repete como "entrou" nem como "voltou"
    assert linhas[0].startswith("| 🔴 Desliguei | `20563` | – | Ápice | 1.643 | 898 | 1,8 dia |")   # números do relatório
    assert linhas[1].startswith("| 🟢 Religuei | `10001` |")
    assert tae.chave(r) == tae.chave(r.model_copy()) and tae.chave(r).startswith("anuncios-estoque:2026-12-04:real:11h:")
    falhou = r.model_copy(update={"novidades": tae.Novidades(hora=12, executado=[dict(feito, resultado="erro: 500")])})
    assert "Tento de novo na próxima rodada" in json.dumps(tae.mensagem(falhou).reserva, ensure_ascii=False)
    assert tae.mensagem(r.model_copy(update={"novidades": None})).texto == tae.montar(r).texto   # sem novidades, o relatório inteiro


# --- modo aprovação (usuário, 04/12): o robô pergunta no canal e só age com o ok de alguém ---

PROPOSTA = {"acao": "desligar", "marca": "apice", "canal": "tiktok", "skus": ["20625"], "nome": "Esfoliante Melancia 300g",
            "curva": "C", "estoque": 1, "x": 1.75, "cobertura": 0.57, "motivo": "cobertura abaixo de 3 dias",
            "anuncios": ["1732308539435287636"]}


def _ordem_do_bot(valor: str):
    """Espelho de `ordemValida` do torre-slack-bot (src/index.ts): o cartão só vira ordem se passar nela."""
    import re
    c = json.loads(valor)
    acao = {"retirar": "desligar", "desligar": "desligar", "voltar": "religar", "religar": "religar",
            "liberar": "liberar"}.get(str(c.get("acao", "")).strip().lower())
    skus = list(dict.fromkeys(str(x).strip().upper() for x in c.get("skus") or []))
    ok = acao and 1 <= len(skus) <= 10 and all(re.fullmatch(r"[A-Z0-9][A-Z0-9._/-]{1,39}", x) for x in skus)
    marca = re.sub(r"[^a-z]", "", str(c.get("marca") or "").lower())
    return {"acao": acao, "skus": skus, "marca": marca} if ok and marca in {
        "apice", "barbours", "kokeshi", "lescent", "rituaria"} else None


def test_aprovacao_manda_a_mensagem_e_um_cartao_por_proposta_do_tiktok(ambiente, monkeypatch):
    cliente, enviar = ambiente
    postar, cartao = _Espiao(devolve=True), _Espiao(devolve="postou")
    monkeypatch.setattr(rota, "postar_no_canal_sem_repetir", postar)
    monkeypatch.setattr(rota, "postar_ou_atualizar_cartao", cartao)
    shopee = dict(PROPOSTA, canal="shopee", skus=["10125"])
    religa = dict(PROPOSTA, acao="religar", marca="barbours", skus=["BB02075"], nome=None, motivo="")
    corpo = dict(CORPO, modo="aprovacao", desligar=[LINHA, dict(LINHA, sku="20625")],
                 propostas=[PROPOSTA, shopee, religa])
    r = _post(cliente, corpo=corpo)
    assert r.status_code == 200 and r.json()["cartoes"] == 2   # a da Shopee não vira cartão: só o TikTok age
    abertura = enviar.chamadas[0][1]["blocos"][0]["text"]["text"]
    assert "quero desligar *2 produtos*" in abertura and "cartão no canal do projeto" in abertura
    assert "| ⏳ Aguarda ok: desligar |" in enviar.chamadas[0][1]["blocos"][1]["text"]
    (msg, _), = postar.chamadas
    (c1, k1), (c2, k2) = cartao.chamadas
    assert msg[3] == "anuncios-estoque:2026-12-02:aprovacao"   # a mensagem vem antes dos cartões
    # usuário, 04/12: no canal, a mensagem de ligar/desligar marca o canal inteiro; DM e cartões não
    assert msg[2].startswith("<!channel> ") and _["blocos"][0]["text"]["text"].startswith("<!channel> *Fala")
    assert "<!channel>" not in abertura and "<!channel>" not in json.dumps(k1["blocos"])
    assert c1[3] == "anuncios-proposta:2026-12-02:desligar:apice:tiktok:20625"
    assert c2[3] == "anuncios-proposta:2026-12-02:religar:barbours:tiktok:BB02075"
    secao, botoes = k1["blocos"]
    assert secao["text"]["text"].startswith("*Vou tirar do ar no TikTok · Ápice. De acordo?*")
    assert "`20625` Esfoliante Melancia 300g" in secao["text"]["text"] and "dura só *0,6 dia*" in secao["text"]["text"]
    sim, nao = botoes["elements"]
    assert (sim["action_id"], nao["action_id"]) == ("ordem_confirmar", "ordem_cancelar")
    assert sim["text"]["text"] == "De acordo" and nao["text"]["text"] == "Manter no ar"
    assert _ordem_do_bot(sim["value"]) == {"acao": "desligar", "skus": ["20625"], "marca": "apice"}
    assert _ordem_do_bot(k2["blocos"][1]["elements"][0]["value"]) == {"acao": "religar", "skus": ["BB02075"],
                                                                      "marca": "barbours"}
    assert "Vou voltar ao ar no TikTok · Barbour's" in k2["blocos"][0]["text"]["text"]


def test_aprovacao_sem_proposta_nao_posta_cartao_e_simular_mostra_os_cartoes(ambiente, monkeypatch):
    cliente, _ = ambiente
    postar = _Espiao(devolve=True)
    monkeypatch.setattr(rota, "postar_no_canal_sem_repetir", postar)
    r = _post(cliente, corpo=dict(CORPO, modo="aprovacao"))
    assert r.status_code == 200 and "cartoes" not in r.json() and len(postar.chamadas) == 1
    r = _post(cliente, corpo=dict(CORPO, modo="aprovacao", propostas=[PROPOSTA]), simular="true")
    assert r.json()["cartoes"][0][1]["elements"][0]["action_id"] == "ordem_confirmar"


def test_aprovacao_na_rodada_da_hora_avisa_que_os_novos_tem_cartao():
    r = tae.Relatorio.model_validate(dict(CORPO, modo="aprovacao", propostas=[PROPOSTA],
                                          novidades={"hora": 10, "desligar": [dict(LINHA, sku="20625")]}))
    abertura = tae.mensagem(r).blocos[0]["text"]["text"]
    assert abertura.startswith("*Atualização das 10h* · os novos têm cartão para aprovar:")
    vazio = tae.Relatorio.model_validate(dict(CORPO, modo="aprovacao", desligar=[]))
    assert "hoje não tenho nada para desligar nem religar" in tae.mensagem(vazio).blocos[0]["text"]["text"]


def test_cartao_diz_o_porque_numa_frase_e_mostra_a_conta():
    """Usuário, 04/12: "diga vou desligar o produto X porque o seu componente Y dura só 2 dias nesse ritmo de
    vendas" (o 40160 dizia estoque 2.639, vende 534/dia, e ninguém entendia por que saía)."""
    motivo = "saída somada do 20019 (avulso e kits) só cobre 2,0 dia(s): sai quem mais vende"
    kit = dict(PROPOSTA, marca="kokeshi", skus=["40160"], nome="Kit Skincare", curva="A", estoque=2639, x=534,
               cobertura=4.94, motivo=motivo,
               base={"sku": "20019", "nome": "Hidratante Facial", "estoque": 2639, "saida": 1319.5})
    texto = tae.cartao(tae.Proposta.model_validate(kit)).blocos[0]["text"]["text"]
    assert texto.splitlines()[:3] == [
        "*Vou tirar do ar no TikTok · Kokeshi. De acordo?*", "`40160` Kit Skincare · curva A",
        "Porque o seu componente `20019` Hidratante Facial dura só *2,0 dias* nesse ritmo de vendas "
        "(ele também sai avulso e em outros kits)."]
    assert "estoque do `20019`: *2.639*" in texto and "saem *~1.320/dia* dele" in texto
    assert "este kit sozinho leva *~534/dia*" in texto and "4,9" not in texto and "5,0" not in texto
    # sem `base` (Airflow antigo), a frase sai do motivo
    sem_base = tae.cartao(tae.Proposta.model_validate(dict(kit, base=None))).blocos[0]["text"]["text"]
    assert "componente `20019` dura só *2,0 dias*" in sem_base
    # o avulso que mais gasta o próprio estoque
    avulso = dict(kit, skus=["20019"], base=dict(kit["base"]))
    assert "Porque o estoque dele dura só *2,0 dias*" in tae.cartao(tae.Proposta.model_validate(avulso)).blocos[0]["text"]["text"]
    # cobertura simples: a régua da curva
    simples = tae.cartao(tae.Proposta.model_validate(PROPOSTA)).blocos[0]["text"]["text"]
    assert "Porque o estoque dura só *0,6 dia* nesse ritmo de vendas (tiro do ar abaixo de 3 dias na curva C)." in simples
    religa = tae.cartao(tae.Proposta.model_validate(dict(PROPOSTA, acao="religar", estoque=500, x=10, cobertura=50,
                                                         motivo="cobertura ok"))).blocos[0]["text"]["text"]
    assert "Porque o estoque voltou: dá para *50,0 dias* nesse ritmo de vendas." in religa


def test_cartao_reenviado_sem_clique_e_refeito_no_lugar_e_o_respondido_fica():
    """Usuário, 04/12: os cartões das 8h no formato velho devem ganhar o novo, no mesmo lugar."""
    from app.services import slack_dm

    def meta(chave):
        return {"event_type": slack_dm.EVENTO_METADATA, "event_payload": {"chave": chave}}
    historico = {"messages": [
        {"ts": "1.1", "metadata": meta("a"), "blocks": [{"type": "section"}, {"type": "actions"}]},
        {"ts": "1.2", "metadata": meta("b"), "blocks": [{"type": "section"}, {"type": "context"}]}]}
    chamadas = []

    def chamar(token, metodo, campos):
        chamadas.append((metodo, campos))
        return historico if metodo == "conversations.history" else {"ok": True}
    novo = [{"type": "section", "text": {"type": "mrkdwn", "text": "novo"}}]
    assert slack_dm.postar_ou_atualizar_cartao("t", "C1", "x", "a", blocos=novo, chamar=chamar) == "atualizou"
    metodo, campos = chamadas[-1]
    assert (metodo, campos["ts"], json.loads(campos["blocks"])) == ("chat.update", "1.1", novo)
    assert json.loads(campos["metadata"])["event_payload"]["chave"] == "a"   # segue achável na próxima
    assert slack_dm.postar_ou_atualizar_cartao("t", "C1", "x", "b", blocos=novo, chamar=chamar) == "ja_tinha"
    assert chamadas[-1][0] == "conversations.history"   # o já respondido fica como está
    assert slack_dm.postar_ou_atualizar_cartao("t", "C1", "x", "c", blocos=novo, chamar=chamar) == "postou"
    assert chamadas[-1][0] == "chat.postMessage"


def test_voltou_a_ter_estoque_diz_o_canal_e_se_segue_desligado_no_tiktok():
    # 07/12 (10125): "voltou" era do ML; no TikTok seguia desligado e parecia religado
    seguiu = dict(SAIU, motivo="segue desligado pelo robô: cobertura abaixo de 2 dias", cobertura=0.11)
    r = tae.Relatorio(dia="2026-12-07", modo="real", nao_tocou=[seguiu],
                      novidades={"hora": 13, "saiu": [dict(SAIU, canal="ml")]})
    m = tae.mensagem(r)
    abertura, tabela = m.blocos[0]["text"]["text"], m.blocos[1]["text"]
    assert "*1 produto voltou a ter estoque* no ML" in abertura
    linha = next(l for l in tabela.split("\n") if "Voltou" in l)
    assert "o robô não liga nem desliga no ML" in linha and "no TikTok segue desligado" in linha


def test_voltou_nao_diz_desligado_quando_o_tiktok_so_planeja_desligar():
    # review #637: em aprovação, r.desligar é o plano e o anúncio segue no ar
    r = tae.Relatorio(dia="2026-12-07", modo="aprovacao", desligar=[SAIU],
                      novidades={"hora": 13, "saiu": [dict(SAIU, canal="shopee")]})
    m = tae.mensagem(r)
    assert "*1 produto voltou a ter estoque* na Shopee" in m.blocos[0]["text"]["text"]
    linha = next(l for l in m.blocos[1]["text"].split("\n") if "Voltou" in l)
    assert "segue desligado" not in linha   # o canal vai na abertura


def test_zerar_e_devolver_o_proprio_do_full_aparecem_na_tabela_e_na_rodada_da_hora():
    # airflow #3211: anúncio do Full (kokeshi) deixa de ser "não mexi" e vira zerar/devolver o próprio
    zera = dict(LINHA, marca="kokeshi", canal="shopee", sku="KS06002",
                motivo="zeraria o estoque próprio (o Full segue vendendo): cobertura abaixo de 1,5 dias")
    volta = dict(zera, canal="ml", sku="40148", motivo="estoque voltou: devolveria o estoque próprio")
    r = tae.Relatorio(dia="2026-12-07", modo="real", zerar_proprio=[zera], devolver_proprio=[volta])
    tabela = tae.mensagem(r).blocos[1]["text"]
    assert "| 🟠 Zeraria o próprio (Full segue) | Shopee | `KS06002` |" in tabela
    assert "| 🟢 Devolveria o próprio | ML | `40148` |" in tabela
    assert tae.recorte(r, "shopee").zerar_proprio and not tae.recorte(r, "tiktok").zerar_proprio
    hora = r.model_copy(update={"novidades": tae.Novidades(hora=14, zerar_proprio=[zera])})
    m = tae.mensagem(hora)
    assert "*1 produto entrou no limite*" in m.blocos[0]["text"]["text"]
    assert "Zeraria o próprio" in m.blocos[1]["text"]
    assert "zeraria o estoque" not in tabela   # a Obs. não repete o que a Situação já diz
    # reserva (Slack recusou a tabela): as linhas não podem sumir
    reserva = str(tae.mensagem(r).reserva)
    assert "Zeraria o próprio" in reserva and "Devolveria o próprio" in reserva
    assert "KS06002" in str(m.reserva)


def test_zerar_e_devolver_o_proprio_executados_viram_feito_na_tabela_abertura_reserva_e_hora():
    # airflow #3234: o executado traz acao zerar_proprio/devolver_proprio; antes a Torre recusava (422)
    zera = dict(LINHA, marca="kokeshi", canal="shopee", sku="40010",
                motivo="zerei o estoque próprio (o Full segue vendendo): cobertura abaixo de 1,5 dias")
    volta = dict(zera, sku="40148", motivo="estoque voltou: devolvi o estoque próprio")
    ex = [{"marca": "kokeshi", "canal": "shopee", "anuncio": "1", "acao": "zerar_proprio", "resultado": "ok", "skus": ["40010"]},
          {"marca": "kokeshi", "canal": "shopee", "anuncio": "2", "acao": "devolver_proprio", "resultado": "ok", "skus": ["40148"]},
          {"marca": "kokeshi", "canal": "shopee", "anuncio": "3", "acao": "zerar_proprio", "resultado": "erro: timeout", "skus": ["40077"]}]
    r = tae.Relatorio(dia="2026-12-08", modo="real", zerar_proprio=[zera], devolver_proprio=[volta], executado=ex)
    m = tae.mensagem(r)
    tabela = m.blocos[1]["text"]
    assert "| \U0001f7e0 Zerei o próprio (Full segue) | `40010` |" in tabela.replace(" | Shopee", "")
    assert "Devolvi o próprio" in tabela and "Zeraria" not in tabela and "Devolveria" not in tabela
    assert "Não consegui zerar o estoque próprio" in tabela
    abertura = m.blocos[0]["text"]["text"]
    assert "zerei o estoque próprio de *1 anúncio do Full*" in abertura and "devolvi o estoque próprio de *1*" in abertura
    reserva = str(m.reserva)
    assert "Zerei o próprio" in reserva and "não consegui zerar o estoque próprio" in reserva
    hora = r.model_copy(update={"novidades": tae.Novidades(hora=15, executado=ex[:1])})
    assert "zerei o próprio de *1 anúncio do Full*" in tae.mensagem(hora).blocos[0]["text"]["text"]


def test_sku_com_desligar_num_anuncio_e_zerar_o_proprio_noutro_segue_nas_duas_linhas():
    # caso 7 do airflow #3234: zerar o próprio de um anúncio não esconde o "Desligaria" do outro
    base = dict(LINHA, marca="kokeshi", canal="shopee", sku="40010")
    desl = dict(base, motivo="cobertura abaixo de 1,5 dias")
    zera = dict(base, motivo="zerei o estoque próprio (o Full segue vendendo): cobertura abaixo de 1,5 dias")
    ex = [{"marca": "kokeshi", "canal": "shopee", "anuncio": "1", "acao": "zerar_proprio", "resultado": "ok", "skus": ["40010"]}]
    r = tae.Relatorio(dia="2026-12-08", modo="real", desligar=[desl], zerar_proprio=[zera], executado=ex)
    m = tae.mensagem(r)
    assert "Desligaria" in m.blocos[1]["text"] and "Zerei o próprio" in m.blocos[1]["text"]
    assert "Desligaria" in str(m.reserva)
    hora = r.model_copy(update={"novidades": tae.Novidades(hora=15, desligar=[desl], executado=ex)})
    assert "Entrou no limite" in str(tae.mensagem(hora).reserva)


def test_voltou_na_shopee_nao_diz_que_o_robo_nao_mexe_la():
    # airflow #3260: a Shopee liga/desliga de verdade na kokeshi; a Obs. não pode negar isso
    r = tae.Relatorio(dia="2026-12-08", modo="real",
                      novidades={"hora": 16, "saiu": [dict(SAIU, marca="kokeshi", canal="shopee")]})
    linha = next(l for l in tae.mensagem(r).blocos[1]["text"].split("\n") if "Voltou" in l)
    assert "não liga nem desliga" not in linha


def test_canal_do_tiktok_nao_leva_recado_de_outro_canal_nem_do_full():
    # usuário, 09/12: o canal do projeto fala só de TikTok; Shopee, ML e Full ficam na DM
    r = tae.Relatorio(dia="2026-12-09", modo="real", recados=[
        "135 anúncio(s) seguem desligados pelo robô e 1 anúncio(s) do Full seguem com o estoque próprio zerado "
        "pelo robô (o mais antigo desde 04/12).",
        "Status dos anúncios ml/barbours não lido (HTTPError): nada dessa conta seria mexido.",
        "2 anúncio(s) travados por ordem no Slack."])
    assert tae.recorte(r, "tiktok").recados == ["2 anúncio(s) travados por ordem no Slack."]
    assert len(r.recados) == 3   # a DM segue com tudo


def test_frase_so_do_tiktok_vai_ao_canal_e_nao_na_dm():
    geral = "Seguem desligados pelo robô: 130 no TikTok e 8 na Shopee (o mais antigo desde 04/12)."
    tiktok = "130 anúncio(s) seguem fora do ar no TikTok por causa do robô (o mais antigo desde 04/12)."
    r = tae.Relatorio(dia="2026-12-09", modo="real", recados=[geral, tiktok])
    assert tae.para_dm(r).recados == [geral]
    assert tae.recorte(r, "tiktok").recados == [tiktok]
