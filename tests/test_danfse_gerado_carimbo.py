"""O botao "Gerar DANFSe" envia so o XML: o carimbo vem do status no banco."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.app.db.models import Arquivo, Empresa, Evento, Nota, Processo
from backend.app.db.session import SessionLocal, init_db
from backend.app.main import app
from backend.app.services.danfse_service import DanfseService

CHAVE_LETRAS = "211130022290000000000010000000000004261270000H2J79"
CHAVE_NUMERICA = "33045572290000000000001000000000368926040741774383"


def _xml(chave: str) -> bytes:
    return (
        '<NFSe xmlns="http://www.sped.fazenda.gov.br/nfse"><infNFSe Id="NFS' + chave + '">'
        "<cStat>100</cStat><nNFSe>4</nNFSe></infNFSe></NFSe>"
    ).encode("utf-8")


def _limpar():
    with SessionLocal() as db:
        for modelo in (Evento, Arquivo, Nota, Processo, Empresa):
            db.query(modelo).delete()
        db.commit()


@pytest.fixture(autouse=True)
def _banco_limpo():
    init_db()
    _limpar()
    yield
    _limpar()


@pytest.fixture()
def carimbos(monkeypatch):
    usados: list[str | None] = []

    def generate(self, xml_content, watermark=None):
        usados.append(watermark)
        return b"%PDF-teste", "DANFSe-4.pdf"

    monkeypatch.setattr(DanfseService, "generate", generate)
    return usados


def _nota(chave: str, status: str, cnpj: str = "22333444000155", grupo: str = "planning_hub") -> None:
    with SessionLocal() as db:
        empresa = Empresa(nome="LTDA", cnpj=cnpj, ambiente="producao", ativo=True, grupo=grupo)
        db.add(empresa)
        db.flush()
        db.add(Nota(empresa_id=empresa.id, chave=chave, numero_nfse="4", status_documento=status))
        db.commit()


def _gerar(chave: str):
    resposta = TestClient(app).post("/api/danfse/gerar", files={"arquivo_xml": ("nota.xml", _xml(chave), "text/xml")})
    assert resposta.status_code == 200, resposta.text


@pytest.mark.parametrize("chave", [CHAVE_LETRAS, CHAVE_NUMERICA])
@pytest.mark.parametrize(
    ("status", "esperado"),
    [("cancelada", "cancelada"), ("substituida", "substituida"), ("autorizada", None)],
)
def test_carimbo_segue_o_status_da_nota(carimbos, chave, status, esperado):
    _nota(chave, status)
    _gerar(chave)
    assert carimbos == [esperado]


def test_nota_fora_do_sistema_ou_de_outro_grupo_nao_tem_carimbo(carimbos):
    _gerar(CHAVE_LETRAS)
    _nota(CHAVE_LETRAS, "cancelada", grupo="outro_grupo")
    _gerar(CHAVE_LETRAS)
    assert carimbos == [None, None]


def test_nota_em_duas_empresas_usa_o_status_mais_forte(carimbos):
    _nota(CHAVE_LETRAS, "autorizada")
    _nota(CHAVE_LETRAS, "cancelada", cnpj="55666777000188")
    _gerar(CHAVE_LETRAS)
    assert carimbos == ["cancelada"]
