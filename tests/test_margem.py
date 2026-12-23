import json
from decimal import Decimal as D
from itertools import permutations
from pathlib import Path

import pytest

from app.margem import MargemError, Posicao, calcular, dentro_tolerancia, parse_mt

FX = json.loads((Path(__file__).parent / "fixtures" / "fixture-margem-v1.2.json").read_text())
CAB = "2026-12-11;maximumTheoreticalMargin;1"


def _linhas():
    out = [CAB]
    for x in FX["linhas"]:
        out += [x["instrument"], x["mtm"]]
    return out


def _mt():
    mt, _, _ = parse_mt(_linhas(), {x["b3"] for x in FX["linhas"]}, "2026-12-11")
    return mt


def _limites():
    return {x["b3"]: x["isin_limite"][1] for x in FX["linhas"] if x["tipo"] == "garantia"}


def _pos(**kw):
    return [Posicao(x["b3"], x["quantidade"], x["tipo"], kw.get(x["b3"])) for x in FX["linhas"]]


def test_totais_fixture():
    r = calcular(_pos(), _mt(), _limites())
    for k, v in FX["esperado"].items():
        assert D(r[k]) == D(v)
    assert r["aporte"] == "0.0000" and r["excedente"] == "23218.4310"
    assert r["uso_pct"] == "45.32" and not r["excluidas_estrategia"]
    assert r["compensacao_travas"] is False and r["liquidez_modelada"] is False


def test_por_linha():
    r = calcular(_pos(), _mt(), _limites())
    por = {i["codigo"]: i for i in r["opcoes"] + r["garantias"]}
    for x in FX["linhas"]:
        assert D(por[x["b3"]].get("risco") or por[x["b3"]]["credito"]) == D(x["esperado"])


def test_pernas_de_estrategia_ficam_fora_de_R():
    perna = next(x for x in FX["linhas"] if x["tipo"] == "opcao" and D(x["esperado"]) > 0)
    r = calcular(_pos(**{perna["b3"]: 7}), _mt(), _limites())
    assert D(r["R"]) == D(FX["esperado"]["R"]) - D(perna["esperado"])
    assert D(r["G"]) == D(FX["esperado"]["G"])
    assert r["excluidas_estrategia"][0]["codigo"] == perna["b3"]
    assert perna["b3"] not in {o["codigo"] for o in r["opcoes"]}


def test_limite_parcial_e_aporte():
    g = next(x for x in FX["linhas"] if x["tipo"] == "garantia")
    r = calcular([Posicao(g["b3"], g["quantidade"], "garantia")], _mt(), {g["b3"]: 1})
    assert r["garantias"][0]["quantidade_aceita"] == 1
    op = next(x for x in FX["linhas"] if x["tipo"] == "opcao" and D(x["esperado"]) > 0)
    r = calcular([Posicao(op["b3"], op["quantidade"], "opcao")], _mt(), {})
    assert D(r["aporte"]) == D(op["esperado"]) and r["uso_pct"] is None


def test_validacoes_calculo():
    with pytest.raises(MargemError, match="série ausente"):
        calcular([Posicao("XXXX1", 1, "opcao")], {}, {})
    g = next(x for x in FX["linhas"] if x["tipo"] == "garantia")
    with pytest.raises(MargemError, match="limite ausente"):
        calcular([Posicao(g["b3"], 1, "garantia")], _mt(), {})
    with pytest.raises(MargemError, match="quantidade ≤ 0"):
        calcular([Posicao(g["b3"], -1, "garantia")], _mt(), _limites())


def test_sinal_inesperado_e_nulo():
    ok = ["INSTRUMENT;1;8;BVMF;1,00;AAAA1", "MTM;2;0;5,0;;;"]
    mt, _, _ = parse_mt([CAB] + ok)
    with pytest.raises(MargemError, match="sinal inesperado"):
        calcular([Posicao("AAAA1", -1, "opcao")], mt, {})
    vazio = ["INSTRUMENT;1;8;BVMF;1,00;AAAA1", "MTM;2;;-5,0;;;"]
    mt, _, _ = parse_mt([CAB] + vazio)
    with pytest.raises(MargemError, match="nulo"):
        calcular([Posicao("AAAA1", 1, "opcao")], mt, {})


def test_credito_phi_divergente():
    mt, _, _ = parse_mt([CAB, "INSTRUMENT;1;8;BVMF;10,00;BBBB3", "MTM;2;1;2;8;7;"])
    with pytest.raises(MargemError, match="phi1"):
        calcular([Posicao("BBBB3", 1, "garantia")], mt, {"BBBB3": 10})


def test_parse_validacoes():
    l = _linhas()
    for lista, msg in [
        ([l[0], l[2]] + l[1:2], "órfão"),
        (l[:3] + [l[2]] + l[3:], "duplicado"),
        (l[:2] + [l[1]] + l[2:], "instrumento duplicado"),
        (["2026-12-11;x;1"] + l[1:], "cabeçalho"),
        (l + ["FOO;1"], "inesperado"),
    ]:
        with pytest.raises(MargemError, match=msg):
            parse_mt(lista)
    with pytest.raises(MargemError, match="data-base"):
        parse_mt(l, None, "2026-12-14")
    with pytest.raises(MargemError, match="ausente"):
        parse_mt(l, {"NAOEXISTE"})


def test_tolerancia():
    assert dentro_tolerancia(D("42462.47"), D("42462.55"), D("42462.55"))
    assert not dentro_tolerancia(D("42462.47"), D("42470.00"), D("42462.55"))


def _zip(arquivos: dict) -> bytes:
    import io, zipfile
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for nome, conteudo in arquivos.items():
            z.writestr(nome, conteudo)
    return b.getvalue()


_CSV_MIN = "2026-12-11;maximumTheoreticalMargin;1\nINSTRUMENT;ID1;ORIG;BVMF;10.5;PETR4\nMTM;2;-1;-2;3;3;\n"


def test_ler_mt_zip_raiz_pasta_e_zip_interno():
    from app.margem_import import ler_mt_zip
    for zz in (_zip({"MaximumTheoreticalMargin.csv": _CSV_MIN}),
               _zip({"MT261211/MaximumTheoreticalMargin.csv": _CSV_MIN}),
               _zip({"MT261211.zip": _zip({"MaximumTheoreticalMargin.csv": _CSV_MIN})})):
        r = ler_mt_zip(zz)
        assert r["data_base"].isoformat() == "2026-12-11" and "PETR4" in r["instrumentos"]


def test_ler_mt_zip_vazio_e_sem_mt():
    from app.margem_import import ler_mt_zip
    with pytest.raises(MargemError, match="zip vazio"):
        ler_mt_zip(_zip({}))
    with pytest.raises(MargemError, match="ausente no zip"):
        ler_mt_zip(_zip({"outro.csv": "x"}))


# ---------- código em mais de uma linha INSTRUMENT ----------
_VAR = ["INSTRUMENT;V;8;BVMF;50,09;SUZB3", "MTM;2;40,07;62,61;;;"]
_CRED = ["INSTRUMENT;C;8;BVMF;50,83;SUZB3", "MTM;2;;;40,66;40,660;"]
_CRED2 = ["INSTRUMENT;C2;8;BVMF;51;SUZB3", "MTM;2;;;40,66;40,66;"]
_DIVERGE = ["INSTRUMENT;D;8;BVMF;51;SUZB3", "MTM;2;;;1;1;"]


def _ler(*blocos):
    amb, jun = set(), set()
    mt, _, _ = parse_mt([CAB] + [linha for b in blocos for linha in b], None, None, amb, jun)
    return mt, amb, jun


@pytest.mark.parametrize("blocos", [p for t in ([_VAR, _CRED], [_VAR, _CRED, _CRED2]) for p in permutations(t)])
def test_linhas_que_se_completam_sao_juntadas(blocos):
    mt, amb, jun = _ler(*blocos)
    i = mt["SUZB3"]
    assert (i.id, i.origem, i.preco) == ("V", "8", D("50.09"))
    assert (i.compra, i.venda, i.cred_phi1, i.cred_phi2) == (D("40.07"), D("62.61"), D("40.66"), D("40.66"))
    assert jun == {"SUZB3"} and not amb


def test_so_credito_repetido_igual_fica_com_a_primeira_linha():
    assert _ler(_CRED, _CRED2)[0]["SUZB3"].id == "C"
    assert _ler(_CRED2, _CRED)[0]["SUZB3"].id == "C2"


@pytest.mark.parametrize("blocos", [p for t in ([_CRED, _DIVERGE], [_VAR, _CRED, _DIVERGE])
                                    for p in permutations(t)])
def test_linhas_divergentes_continuam_descartadas(blocos):
    mt, amb, jun = _ler(*blocos)
    assert "SUZB3" not in mt and amb == {"SUZB3"} and not jun


@pytest.mark.parametrize("blocos", list(permutations([_VAR, _CRED])))
def test_caminho_estrito_rejeita_mesmo_as_que_se_completam(blocos):
    with pytest.raises(MargemError, match="código ambíguo: SUZB3"):
        parse_mt([CAB] + [linha for b in blocos for linha in b])


def test_garantia_com_codigo_repetido_conta_em_G():
    mt, _, _ = _ler(_CRED, _VAR)
    r = calcular([Posicao("SUZB3", 100, "garantia")], mt, {"SUZB3": 1000}, ignorar_ausentes=True)
    assert r["G"] == "4066.0000" and r["ausentes_mt"] == []
