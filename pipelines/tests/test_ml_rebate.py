from datetime import date

from pipelines.connectors.mercadolivre import connector as C


def test_rebate_soma_no_gmv_e_nao_no_paid_gmv():
    d = date(2026, 11, 27)
    rows = [{"brand": "kokeshi", "date": d, "gmv": 100.0, "paid_gmv": 100.0},
            {"brand": "barbours", "date": d, "gmv": 50.0, "paid_gmv": 50.0}]
    out = C.com_rebate(rows, {("kokeshi", d): 1.9})
    assert out[0]["gmv"] == 101.9 and out[0]["paid_gmv"] == 100.0
    assert out[1]["gmv"] == 50.0


def test_rebate_indisponivel_nao_derruba(monkeypatch):
    def falha(*a, **k):
        raise RuntimeError("sem acesso")
    monkeypatch.setattr(C, "datamart_query", falha)
    rows = [{"brand": "kokeshi", "date": date(2026, 11, 27), "gmv": 10.0}]
    assert C.somar_rebate(rows) == rows
