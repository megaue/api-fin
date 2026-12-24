from datetime import date, datetime, timezone

from app import rotina_precos as rp


def preparar(monkeypatch, livre=True):
    feitos = []
    monkeypatch.setattr(rp, "reservar", lambda c, dia: livre)
    monkeypatch.setattr(rp, "executar", lambda c, dia: feitos.append(dia))
    return feitos


def test_so_executa_a_partir_das_12h_de_sao_paulo(monkeypatch):
    feitos = preparar(monkeypatch)
    assert rp.verificar(None, datetime(2026, 12, 23, 14, 59, tzinfo=timezone.utc), None) is None and feitos == []
    assert rp.verificar(None, datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc), None) == date(2026, 12, 23)
    assert feitos == [date(2026, 12, 23)]


def test_uma_vez_por_dia_e_volta_no_dia_seguinte(monkeypatch):
    feitos = preparar(monkeypatch)
    ultimo = rp.verificar(None, datetime(2026, 12, 23, 12, 0, tzinfo=rp.TZ), None)
    ultimo = rp.verificar(None, datetime(2026, 12, 23, 18, 0, tzinfo=rp.TZ), ultimo)
    rp.verificar(None, datetime(2026, 12, 24, 12, 1, tzinfo=rp.TZ), ultimo)
    assert feitos == [date(2026, 12, 23), date(2026, 12, 24)]


def test_outro_worker_ja_reservou(monkeypatch):
    feitos = preparar(monkeypatch, livre=False)
    assert rp.verificar(None, datetime(2026, 12, 23, 12, 0, tzinfo=rp.TZ), None) == date(2026, 12, 23) and feitos == []


def test_falha_na_b3_nao_impede_os_precos(monkeypatch):
    gravado = []

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params): gravado.append(params[0].obj)
        def cursor(self): return self

    def b3_fora(conectar, dia):
        raise rp.B3Error("a B3 respondeu HTTP 500")
    monkeypatch.setattr(rp, "completar_pela_b3", b3_fora)
    monkeypatch.setattr(rp, "atualizar", lambda c: {"atualizados": ["PETRA380"], "erros": []})
    rp.executar(Cursor, date(2026, 12, 24))
    assert gravado == [{"atualizados": ["PETRA380"], "erros": ["a B3 respondeu HTTP 500"], "cadastro_completado": []}]
