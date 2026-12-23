"""Leitura (sem banco) dos arquivos de referência da margem: MT (zip), limites (xlsx) e equivalências (csv).

Os arquivos são tratados como não confiáveis: tamanho limitado, só o membro esperado do zip,
leitura do xlsx com biblioteca padrão (sem fórmulas, macros ou links externos).
"""
import csv
import hashlib
import io
import re
import zipfile
from datetime import date
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree as ET

from .margem import MargemError, parse_mt

MAX_ZIP = 300 * 1024 * 1024   # descompactado
MAX_XLSX = 50 * 1024 * 1024
MEMBRO_MT = "MaximumTheoreticalMargin.csv"
ABA_LIMITES = "Ações, BDRs, ETFs, FIIs e Units"
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


MAX_ZIP_INTERNO = 200 * 1024 * 1024


def _abrir_zip(conteudo: bytes) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(conteudo))
    except zipfile.BadZipFile as e:
        raise MargemError("arquivo MT não é um zip válido") from e


def _localizar_mt(conteudo: bytes, nivel: int = 0) -> tuple[zipfile.ZipFile, zipfile.ZipInfo]:
    """Acha o MaximumTheoreticalMargin.csv no zip, numa pasta dele ou num zip interno (download da
    "Pesquisa por pregão" da B3 embrulha o MT{AAMMDD}.zip em outro zip). Só um nível de zip interno."""
    z = _abrir_zip(conteudo)
    itens = [i for i in z.infolist() if not i.is_dir()]
    if not itens:
        raise MargemError("zip vazio: a B3 não incluiu nenhum arquivo no download (confira a data do pregão "
                          "e se o arquivo de Margem Teórica Máxima foi marcado)")
    for i in itens:
        if i.filename.replace("\\", "/").rsplit("/", 1)[-1] == MEMBRO_MT:
            return z, i
    internos = [i for i in itens if i.filename.lower().endswith(".zip")]
    if nivel == 0:
        for i in internos:
            if i.file_size > MAX_ZIP_INTERNO:
                raise MargemError("zip interno acima do tamanho máximo")
            try:
                return _localizar_mt(z.read(i), 1)
            except MargemError:
                continue
    nomes = ", ".join(sorted(i.filename for i in itens)[:5])
    raise MargemError(f"{MEMBRO_MT} ausente no zip (contém: {nomes})")


def ler_mt_zip(conteudo: bytes) -> dict:
    """Lê o zip do MT. Retorna data_base, hashes, instrumentos (holdingDay 2) e contagens."""
    z, membro = _localizar_mt(conteudo)
    if membro.file_size > MAX_ZIP:
        raise MargemError("MT acima do tamanho máximo")
    bruto = z.read(membro)
    if len(bruto) > MAX_ZIP:
        raise MargemError("MT acima do tamanho máximo")
    try:
        texto = bruto.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise MargemError("MT com codificação inesperada") from e
    linhas = texto.replace("\r\n", "\n").split("\n")
    try:
        data_base = date.fromisoformat(linhas[0].split(";")[0])
    except ValueError as e:
        raise MargemError("data-base inválida no cabeçalho do MT") from e
    ambiguos: set = set()
    juntados: set = set()
    instr, n_instr, n_mtm = parse_mt(linhas, None, data_base.isoformat(), ambiguos, juntados)
    return {"fonte": "MT", "data_base": data_base, "versao_leiaute": linhas[0].split(";")[2],
            "sha256_conteudo": sha256(bruto), "sha256_arquivo": sha256(conteudo),
            "instrumentos": instr, "n_instrumentos": n_instr, "n_registros": n_mtm,
            "n_ambiguos": len(ambiguos), "n_juntados": len(juntados)}


def _textos_compartilhados(z: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in z.namelist():
        return []
    raiz = ET.fromstring(z.read("xl/sharedStrings.xml"))
    return ["".join(t.text or "" for t in si.iter(f"{{{_NS['m']}}}t")) for si in raiz.findall("m:si", _NS)]


def _caminho_aba(z: zipfile.ZipFile, nome: str) -> str:
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    rid = None
    for s in wb.find("m:sheets", _NS):
        if s.get("name") == nome:
            rid = s.get(f"{{{_NS['r']}}}id")
    if rid is None:
        raise MargemError(f"aba '{nome}' não encontrada")
    rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
    for r in rels:
        if r.get("Id") == rid:
            alvo = r.get("Target").lstrip("/")
            return alvo if alvo.startswith("xl/") else "xl/" + alvo
    raise MargemError("relação da aba não encontrada")


def ler_limites_xlsx(conteudo: bytes, aba: str = ABA_LIMITES) -> dict[str, dict]:
    """Retorna {codigo: {"isin": str|None, "limite": Decimal}} da aba de ações/BDRs/ETFs/FIIs/Units."""
    if len(conteudo) > MAX_XLSX:
        raise MargemError("xlsx acima do tamanho máximo")
    try:
        z = zipfile.ZipFile(io.BytesIO(conteudo))
    except zipfile.BadZipFile as e:
        raise MargemError("xlsx inválido") from e
    textos = _textos_compartilhados(z)
    raiz = ET.fromstring(z.read(_caminho_aba(z, aba)))
    linhas = []
    for row in raiz.iter(f"{{{_NS['m']}}}row"):
        cel = {}
        for c in row.findall("m:c", _NS):
            col = re.match(r"[A-Z]+", c.get("r")).group()
            v = c.find("m:v", _NS)
            if v is None:
                continue
            cel[col] = textos[int(v.text)] if c.get("t") == "s" else v.text
        linhas.append(cel)
    if not linhas or [linhas[0].get(k) for k in "ABC"] != ["Código", "ISIN", "Limite (quantidade)"]:
        raise MargemError("cabeçalho da planilha de limites inesperado")
    out: dict[str, dict] = {}
    for cel in linhas[1:]:
        cod = (cel.get("A") or "").strip()
        if not cod:
            continue
        if cod in out:
            raise MargemError(f"código duplicado na planilha de limites: {cod}")
        try:
            lim = Decimal(cel["C"])
        except (KeyError, InvalidOperation) as e:
            raise MargemError(f"limite inválido para {cod}") from e
        if lim < 0:
            raise MargemError(f"limite negativo para {cod}")
        out[cod] = {"isin": (cel.get("B") or "").strip() or None, "limite": lim}
    return out


def ler_equivalencias_csv(texto: str) -> list[dict]:
    """CSV ``data_base;app;b3;isin;id_instrumento_mt`` -> linhas com validade a partir da data_base."""
    leitor = csv.DictReader(io.StringIO(texto.lstrip("﻿")), delimiter=";")
    esperado = ["data_base", "app", "b3", "isin", "id_instrumento_mt"]
    if leitor.fieldnames != esperado:
        raise MargemError("cabeçalho de equivalências inesperado")
    out, vistos = [], set()
    for r in leitor:
        try:
            d = date.fromisoformat(r["data_base"])
        except ValueError as e:
            raise MargemError(f"data inválida em equivalências: {r['data_base']!r}") from e
        if not r["app"] or not r["b3"]:
            raise MargemError("equivalência sem app/b3")
        if (r["app"], d) in vistos:
            raise MargemError(f"equivalência duplicada: {r['app']}")
        vistos.add((r["app"], d))
        out.append({"app": r["app"], "b3": r["b3"], "isin": r["isin"] or None,
                    "id_mt": r["id_instrumento_mt"] or None, "valido_de": d})
    return out
