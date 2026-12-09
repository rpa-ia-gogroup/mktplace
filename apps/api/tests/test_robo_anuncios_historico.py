"""Histórico do robô de anúncios: POST grava antes da DM; GET devolve contagens, filtros e dias faltando."""
from __future__ import annotations

import json
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import get_db
from app.gate_sessao import CAMINHOS_PUBLICOS
from app.main import app
from app.services import robo_anuncios_historico as hist
from app.services import torre_anuncios_estoque as tae
from app.services.torre_anuncios_estoque import Relatorio
from tests.test_alertas_anuncios_estoque import CORPO, LINHA as L, _post, ambiente  # noqa: F401 (fixture)


def _rel(dia, modo="simulacao", **kw):
    return Relatorio(dia=dia, modo=modo, zerados=3, sem_base=4, ok=5, avisos=["aviso do dia"], **kw)


@pytest.fixture
def sessao(monkeypatch):
    # SQLite em memória no lugar do Neon: mesma SQL, tabela sem schema `audit`.
    eng = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    with eng.begin() as c:
        c.execute(text("CREATE TABLE audit_robo (id INTEGER PRIMARY KEY, dia TEXT, modo TEXT, recebido_em TEXT,"
                       " payload TEXT, UNIQUE(dia, modo))"))
    s = sessionmaker(bind=eng)()
    monkeypatch.setattr(hist, "SQL_GRAVAR", hist.SQL_GRAVAR.replace("audit.robo_anuncios_relatorio", "audit_robo"))
    monkeypatch.setattr(hist, "SQL_LER", hist.SQL_LER.replace("audit.robo_anuncios_relatorio", "audit_robo"))
    app.dependency_overrides[get_db] = lambda: s
    yield s
    app.dependency_overrides.pop(get_db, None)


def _gravadas(s):
    return s.execute(text("SELECT dia, modo, payload FROM audit_robo ORDER BY modo")).all()


def _get(**params):
    return TestClient(app).get("/api/v1/robo-anuncios", params=params)


# --- POST: grava antes da DM ---

def test_post_grava_e_repetir_o_dia_so_atualiza(ambiente, sessao):
    cliente, _ = ambiente
    assert _post(cliente).status_code == 200
    ((dia, modo, payload),) = _gravadas(sessao)
    assert (dia, modo) == ("2026-12-02", "simulacao") and json.loads(payload)["desligar"][0]["sku"] == "20563"
    assert _post(cliente, corpo=dict(CORPO, desligar=[L], ok=1)).status_code == 200
    ((_, _, payload),) = _gravadas(sessao)               # mesma linha: o último envio vence
    assert len(json.loads(payload)["desligar"]) == 1 and json.loads(payload)["ok"] == 1
    assert _post(cliente, corpo=dict(CORPO, modo="real")).status_code == 200
    assert len(_gravadas(sessao)) == 2                    # outro modo = outra linha


def test_simular_nao_grava(ambiente, sessao):
    cliente, _ = ambiente
    assert _post(cliente, simular="true").status_code == 200
    assert _gravadas(sessao) == []


def test_falha_de_banco_nao_impede_a_dm(ambiente):
    class Quebrado:
        def get_bind(self):
            raise RuntimeError("banco fora")

        def rollback(self):
            pass

    cliente, enviar = ambiente
    app.dependency_overrides[get_db] = lambda: Quebrado()
    try:
        r = _post(cliente)
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert r.status_code == 200 and r.json()["enviados"] == 1 and len(enviar.chamadas) == 1


def test_sem_banco_configurado_a_dm_sai_igual(ambiente):
    cliente, enviar = ambiente
    app.dependency_overrides[get_db] = lambda: None
    try:
        r = _post(cliente)
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert r.status_code == 200 and len(enviar.chamadas) == 1


def test_dm_com_religar_e_nao_tocou_mostra_secao_e_contador():
    r = Relatorio(dia="2026-12-02", modo="real", religar=[dict(L, sku="R1", canal="shopee")],
                  nao_tocou=[dict(L, sku="N1", motivo="pausa manual"), dict(L, sku="N2", motivo="banido")])
    texto = json.dumps(tae.montar(r).reserva, ensure_ascii=False)
    assert "Religaria*" in texto and "`R1`" in texto and "Não mexi*" in texto and "pausa manual" in texto
    vazio = json.dumps(tae.montar(Relatorio(dia="2026-12-02", modo="real")).blocos, ensure_ascii=False)
    assert "Religaria" not in vazio and "Não mexi" not in vazio


# --- GET ---

def test_get_nao_e_rota_publica_do_gate():
    assert not any("/api/v1/robo-anuncios".startswith(p) for p in CAMINHOS_PUBLICOS)


def test_contagens_filtros_e_dias_sem_relatorio(sessao):
    hist.gravar(sessao, _rel(date(2026, 12, 1), desligar=[L, dict(L, sku="K1", canal="shopee", marca="kokeshi")],
                             religar=[dict(L, sku="R1")], nao_tocou=[dict(L, sku="N1", motivo="pausa manual")]))
    hist.gravar(sessao, _rel(date(2026, 12, 2), alertar=[dict(L, sku="B1", canal="ml")]))
    r = _get(desde="2026-11-30", ate="2026-12-02").json()
    assert r["dias_sem_relatorio"] == ["2026-11-30"]
    d1, d2 = r["dias"]
    assert d1["contagens"] == {"desligar": 2, "religar": 1, "alertar": 0, "variacao_baixa": 0, "nao_tocou": 1,
                               "demais": 0, "zerar_proprio": 0, "devolver_proprio": 0, "zerados": 3, "sem_base": 4, "ok": 5}
    assert d2["contagens"]["alertar"] == 1 and d1["avisos"] == ["aviso do dia"]
    assert [l["sku"] for l in d1["linhas"]["nao_tocou"]] == ["N1"]

    shopee = _get(desde="2026-12-01", ate="2026-12-02", canal="shopee").json()
    assert shopee["dias"][0]["contagens"]["desligar"] == 1 and shopee["dias"][0]["contagens"]["religar"] == 0
    assert [l["sku"] for l in shopee["dias"][0]["linhas"]["desligar"]] == ["K1"]
    assert any("não separam" in a for a in shopee["avisos"])
    apice = _get(desde="2026-12-01", ate="2026-12-02", canal="tiktok", marca="apice").json()
    assert apice["dias"][0]["contagens"]["desligar"] == 1 and apice["dias"][0]["contagens"]["religar"] == 1


def test_busca_acha_o_produto_em_qualquer_secao_inclusive_nos_demais(sessao):
    saudavel = dict(L, sku="40159", nome="Kit Hidratação Completa Rosto e Olho", marca="kokeshi", curva="A",
                    estoque=1139, x=68.0, cobertura=16.75, motivo="cobertura ok")
    hist.gravar(sessao, _rel(date(2026, 12, 3), desligar=[dict(L, nome="Creme de Pentear Nutri Waves 500g")],
                             alertar=[dict(L, sku="KIT40159", nome="Kit com outro nome")],
                             demais=[saudavel, dict(saudavel, sku="X9", nome="Sérum Facial")]))
    dia = lambda **kw: _get(desde="2026-12-03", ate="2026-12-03", **kw).json()  # noqa: E731
    (d,) = dia(busca="40159")["dias"]                       # SKU é igualdade: KIT40159 não entra
    assert d["contagens"]["demais"] == 1 and d["contagens"]["alertar"] == 0 and d["contagens"]["desligar"] == 0
    assert d["linhas"]["demais"][0] | {"anuncios": []} == saudavel | {"anuncios": []}
    (d,) = dia(busca="hidratacao completa")["dias"]         # nome: pedaço, sem acento nem caixa
    assert [x["sku"] for x in d["linhas"]["demais"]] == ["40159"]
    (d,) = dia(busca="x9, 20563 ; nutri waves")["dias"]     # vários termos, em qualquer seção
    assert [x["sku"] for x in d["linhas"]["demais"]] == ["X9"] and [x["sku"] for x in d["linhas"]["desligar"]] == ["20563"]
    (d,) = dia(busca="ki")["dias"]                          # termo curto não casa com nome
    assert sum(d["contagens"][s] for s in hist.SECOES) == 0
    vazio = dia(busca="NAOEXISTE")
    assert any("não é o mesmo que" in a for a in vazio["avisos"])
    (d,) = dia()["dias"]                                    # sem busca: tudo, e `demais` conta as linhas
    assert d["contagens"]["demais"] == 2 and d["contagens"]["desligar"] == 1
    assert _get(busca="x" * 201).status_code == 422


def test_modo_e_corte_de_linhas(sessao):
    hist.gravar(sessao, _rel(date(2026, 12, 2), "simulacao", desligar=[dict(L, sku=f"S{i}") for i in range(5)]))
    hist.gravar(sessao, _rel(date(2026, 12, 2), "real"))
    r = _get(desde="2026-12-02", ate="2026-12-02").json()
    assert [d["modo"] for d in r["dias"]] == ["real", "simulacao"] and r["dias_sem_relatorio"] == []
    r = _get(desde="2026-12-02", ate="2026-12-02", modo="simulacao", max_linhas=2).json()
    (d,) = r["dias"]
    assert d["contagens"]["desligar"] == 5 and len(d["linhas"]["desligar"]) == 2 and d["cortadas"] == {"desligar": 3}


def test_payload_antigo_sem_religar_e_nao_tocou_le_normal(sessao):
    antigo = {"dia": "2026-12-02", "modo": "simulacao", "desligar": [L], "zerados": 1}
    sessao.execute(text("INSERT INTO audit_robo (dia, modo, recebido_em, payload)"
                        " VALUES ('2026-12-02', 'simulacao', 'x', :p)"), {"p": json.dumps(antigo)})
    (d,) = _get(desde="2026-12-02", ate="2026-12-02").json()["dias"]
    assert d["contagens"]["religar"] == 0 and d["contagens"]["desligar"] == 1


def test_executado_vem_no_get_filtrado_por_canal(sessao):
    ex = [dict(marca="apice", canal="tiktok", anuncio="99", acao="desligar", resultado="ok", skus=["T1"]),
          dict(marca="apice", canal="shopee", anuncio="77", acao="desligar", resultado="ok", skus=["S1"])]
    hist.gravar(sessao, _rel(date(2026, 12, 3), "lista", executado=ex))
    (d,) = _get(desde="2026-12-03", ate="2026-12-03", canal="tiktok", modo="lista").json()["dias"]
    assert d["modo"] == "lista" and [e["anuncio"] for e in d["executado"]] == ["99"]
    # com busca, só o que foi feito com aquele produto (o agente pergunta de um produto por vez)
    dia = lambda busca: _get(desde="2026-12-03", ate="2026-12-03", busca=busca).json()["dias"][0]["executado"]  # noqa: E731
    assert [e["anuncio"] for e in dia("s1")] == ["77"] and dia("40159") == []


def test_entrada_invalida_422(sessao):
    assert _get(desde="2026-12-05", ate="2026-12-01").status_code == 422
    assert _get(desde="2026-10-01", ate="2026-12-01").status_code == 422      # mais de 31 dias
    assert _get(marca="gocase").status_code == 422
    assert _get(canal="site").status_code == 422
    assert _get(modo="outro").status_code == 422


def test_padrao_e_ultimos_7_dias_e_sem_banco_503(sessao, monkeypatch):
    monkeypatch.setattr("app.routers.robo_anuncios.today_brt", lambda: date(2026, 12, 2))
    r = _get().json()
    assert (r["desde"], r["ate"]) == ("2026-11-26", "2026-12-02") and len(r["dias_sem_relatorio"]) == 7
    app.dependency_overrides[get_db] = lambda: None
    assert _get().status_code == 503


# --- Vigia: cobra o relatório do dia ---

def test_vigia_avisa_na_dm_so_quando_o_relatorio_do_dia_nao_chegou(ambiente, sessao, monkeypatch):
    from app.routers import alertas as rota
    from tests.test_alertas_anuncios_estoque import SEGREDO, _Espiao

    cliente, enviar = ambiente
    postar = _Espiao(devolve=True)
    monkeypatch.setattr(rota, "postar_no_canal_sem_repetir", postar)
    monkeypatch.setattr(rota, "today_brt", lambda: date(2026, 12, 2))

    def vigia(token=SEGREDO):
        return cliente.post("/api/v1/alertas/anuncios-estoque/vigia", headers={"X-Alerta-Token": token})

    r = vigia()                                           # nada gravado hoje: avisa
    assert r.status_code == 200 and r.json() == {"dia": "2026-12-02", "relatorio": False, "enviados": 1, "ja_tinham": 0}
    args, kwargs = enviar.chamadas[0]
    assert args[1] == ["dono@x.com"] and args[3] == "anuncios-estoque-vigia:2026-12-02"
    assert "não deu sinal hoje" in json.dumps(kwargs["blocos"], ensure_ascii=False) and postar.chamadas == []
    hist.gravar(sessao, _rel(date(2026, 12, 2)))          # relatório chegou: silêncio
    assert vigia().json()["relatorio"] is True and len(enviar.chamadas) == 1
    assert vigia(token="x").status_code == 401
    app.dependency_overrides[get_db] = lambda: None       # sem banco não alarma no escuro
    assert vigia().status_code == 503 and len(enviar.chamadas) == 1


def test_aprovacao_grava_na_linha_do_modo_real_do_dia(sessao):
    hist.gravar(sessao, _rel(date(2026, 12, 4), "aprovacao", desligar=[L]))
    hist.gravar(sessao, _rel(date(2026, 12, 4), "real"))   # trocar de modo no meio do dia: o último vence
    ((dia, modo, payload),) = _gravadas(sessao)
    assert modo == "real" and json.loads(payload)["modo"] == "real"
    hist.gravar(sessao, _rel(date(2026, 12, 4), "aprovacao", desligar=[L]))
    ((dia, modo, payload),) = _gravadas(sessao)
    assert modo == "real" and json.loads(payload)["modo"] == "aprovacao"
