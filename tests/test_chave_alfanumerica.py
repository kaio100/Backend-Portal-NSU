"""Chave de acesso com letras (ADN, dez/2026): o evento precisa achar a nota."""

from __future__ import annotations

import base64
import gzip
import re
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app.db.models import Arquivo, Empresa, Evento, Nota, Processo
from backend.app.db.session import SessionLocal, init_db
from backend.app.main import app
from backend.app.scripts import reaplicar_eventos_status
from backend.app.services import eventos_sync_service, legacy_ingestion_service
from backend.app.services.storage_service import LocalFilesystemStorage

FIXTURES = Path(__file__).parent / "fixtures" / "nfse_reais"
CHAVE = "211130022290000000000010000000000004261270000H2J79"
CHAVE_NOVA = "211130022290000000000010000000000005261270000QNE91"


def _trocar_chave(nome: str, chave: str) -> bytes:
    """Evento real do ADN com a chave trocada pela alfanumerica."""
    xml = (FIXTURES / nome).read_text(encoding="utf-8")
    antiga = re.search(r"<chNFSe>\s*(\d{50})", xml).group(1)
    return xml.replace(antiga, chave).encode("utf-8")


CANCELAMENTO = _trocar_chave("evento_e101101_cancelamento.xml", CHAVE)
SUBSTITUICAO = _trocar_chave("evento_e105102_cancelamento_por_substituicao.xml", CHAVE)


def _xml_nota(chave: str, substituida: str = "") -> bytes:
    subst = f"<subst><chSubstda>{substituida}</chSubstda></subst>" if substituida else ""
    return (
        '<NFSe xmlns="http://www.sped.fazenda.gov.br/nfse"><infNFSe Id="NFS' + chave + '">'
        f"<cStat>100</cStat><nNFSe>4</nNFSe><DPS><infDPS>{subst}</infDPS></DPS></infNFSe></NFSe>"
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
def storage(tmp_path):
    return LocalFilesystemStorage(tmp_path / "storage")


def _empresa(db) -> Empresa:
    empresa = Empresa(nome="Chave LTDA", cnpj="22333444000155", ambiente="producao", ativo=True, grupo="planning_hub")
    db.add(empresa)
    db.flush()
    return empresa


def _nota(db, storage, empresa, chave=CHAVE, xml=None, **extra) -> Nota:
    key = f"xml/{empresa.cnpj}/2026/12/{chave}.xml"
    storage.put_bytes(key, xml or _xml_nota(chave))
    dados = {"status_documento": "autorizada", "status_rotulo": "Autorizada", "data_emissao": date(2026, 12, 17), **extra}
    nota = Nota(empresa_id=empresa.id, chave=chave, numero_nfse="4", xml_storage_key=key, **dados)
    db.add(nota)
    db.flush()
    return nota


def _evento_cortado(db, storage, empresa, xml=CANCELAMENTO, tipo="cancelada") -> Evento:
    """Como o sistema antigo gravava: chaves sem as letras e sem nota."""
    resumo = legacy_ingestion_service.parse_xml_resumo_bytes(xml, "e.xml")
    key = f"xml/{empresa.cnpj}/2026/12/evento_{tipo}.xml"
    storage.put_bytes(key, xml)
    evento = Evento(
        empresa_id=empresa.id,
        chave_evento="0" + re.sub(r"\D", "", resumo["chave"]),
        chave_afetada=re.sub(r"\D", "", CHAVE),
        tipo_evento=tipo,
        descricao="Cancelamento de NFS-e",
        xml_storage_key=key,
    )
    db.add(evento)
    db.flush()
    return evento


@pytest.mark.parametrize("xml,status", [(CANCELAMENTO, "cancelada"), (SUBSTITUICAO, "substituida")], ids=["cancelada", "substituida"])
def test_evento_guarda_as_letras_da_chave(xml, status):
    resumo = legacy_ingestion_service.parse_xml_resumo_bytes(xml, "evento.xml")
    assert resumo["chave_afetada"] == CHAVE
    assert resumo["status_documento"] == status
    assert len(resumo["chave"]) == 50


def test_nota_guarda_as_letras_da_chave_e_da_substituida():
    resumo = legacy_ingestion_service.parse_xml_resumo_bytes(_xml_nota(CHAVE_NOVA, CHAVE), "nota.xml")
    assert resumo["chave"] == CHAVE_NOVA
    assert resumo["chave_substituida"] == CHAVE


def test_chave_numerica_e_nome_de_arquivo_continuam_iguais():
    for arquivo in FIXTURES.glob("*.xml"):
        ident = re.search(r'Id="([^"]+)"', arquivo.read_text(encoding="utf-8")).group(1)
        assert legacy_ingestion_service._parse_xml_resumo(arquivo)["chave"] == re.sub(r"\D", "", ident)[-50:]
    extrair = legacy_ingestion_service._extract_chave_from_xml
    assert extrair(Path(f"123_{CHAVE}.xml")) == CHAVE
    assert extrair(Path("PRESTADOR_DE_SERVICOS_LTDA NFS-e 4.xml")) == "PRESTADOR_DE_SERVICOS_LTDA NFS-e 4"
    assert legacy_ingestion_service._chave_do_valor("http://www.sped.fazenda.gov.br/nfse NFSe_v1.01.xsd") == ""


@pytest.mark.parametrize("xml,status", [(CANCELAMENTO, "cancelada"), (SUBSTITUICAO, "substituida")], ids=["cancelada", "substituida"])
def test_resumo_da_nota_mostra_o_status_real(storage, monkeypatch, xml, status):
    monkeypatch.setattr(legacy_ingestion_service, "_regenerar_pdf_espelho_evento", lambda *a: None)
    payload = {
        "LoteDFe": [
            {"NSU": "9", "TipoDocumento": "EVENTO", "ArquivoXml": base64.b64encode(gzip.compress(xml)).decode("ascii")}
        ]
    }
    with SessionLocal() as db:
        empresa = _empresa(db)
        nota = _nota(db, storage, empresa)
        intacta = _nota(db, storage, empresa, CHAVE_NOVA)
        eventos_sync_service.aplicar_eventos_payload(db, storage, nota, empresa, payload)
        nota_id, intacta_id = nota.id, intacta.id
    client = TestClient(app)
    detalhe = client.get(f"/notas/{nota_id}")
    assert detalhe.status_code == 200, detalhe.text
    assert detalhe.json()["status_nota"] == status
    assert client.get(f"/notas/{intacta_id}").json()["status_nota"] == "autorizada"


def test_script_simula_sem_gravar_e_depois_aplica(storage):
    with SessionLocal() as db:
        empresa = _empresa(db)
        nota_id = _nota(db, storage, empresa, conferencia_status="ok", status_fila_manual="correta").id
        evento_id = _evento_cortado(db, storage, empresa).id
        db.commit()

    simulado = reaplicar_eventos_status.executar(storage=storage, workers=2)
    assert [(n["nota_id"], n["para"], n["ja_conferida"]) for n in simulado["notas_alteradas"]] == [(nota_id, "cancelada", True)]
    with SessionLocal() as db:
        assert db.get(Nota, nota_id).status_documento == "autorizada"
        assert db.get(Evento, evento_id).chave_afetada != CHAVE

    reaplicar_eventos_status.executar(aplicar=True, storage=storage, workers=2)
    with SessionLocal() as db:
        nota, evento = db.get(Nota, nota_id), db.get(Evento, evento_id)
        assert (nota.status_documento, nota.status_rotulo) == ("cancelada", "Cancelada")
        assert nota.conferencia_status == "ok"
        assert (evento.chave_afetada, evento.nota_id) == (CHAVE, nota_id)
        assert evento.chave_evento == legacy_ingestion_service.parse_xml_resumo_bytes(CANCELAMENTO, "e.xml")["chave"]

    segunda = reaplicar_eventos_status.executar(aplicar=True, storage=storage, workers=2)
    assert segunda["notas_alteradas"] == [] and segunda["eventos_corrigidos"] == []


def test_script_recupera_cancelamento_desfeito_e_substituida_sem_evento(storage):
    numerica = "2" * 50
    with SessionLocal() as db:
        empresa = _empresa(db)
        desfeita = _nota(db, storage, empresa, numerica).id
        db.add(Evento(empresa_id=empresa.id, chave_evento="EV1", chave_afetada=numerica, tipo_evento="cancelada"))
        antiga = _nota(db, storage, empresa).id
        nova = _nota(db, storage, empresa, CHAVE_NOVA, _xml_nota(CHAVE_NOVA, CHAVE)).id
        db.commit()
    reaplicar_eventos_status.executar(aplicar=True, storage=storage, workers=2)
    with SessionLocal() as db:
        assert db.get(Nota, desfeita).status_documento == "cancelada"
        assert db.get(Nota, antiga).status_documento == "substituida"
        assert db.get(Nota, nova).status_documento == "autorizada"


def test_script_nao_rebaixa_nem_quebra_com_evento_repetido(storage):
    with SessionLocal() as db:
        empresa = _empresa(db)
        nota_id = _nota(db, storage, empresa, status_documento="cancelada", status_rotulo="Cancelada").id
        evento = _evento_cortado(db, storage, empresa, SUBSTITUICAO, "substituida")
        certa = legacy_ingestion_service.parse_xml_resumo_bytes(SUBSTITUICAO, "e.xml")["chave"]
        db.add(Evento(empresa_id=empresa.id, chave_evento=certa, chave_afetada=CHAVE, tipo_evento="substituida"))
        db.commit()
        evento_id = evento.id
    relatorio = reaplicar_eventos_status.executar(aplicar=True, storage=storage, workers=2)
    assert relatorio["notas_alteradas"] == []
    with SessionLocal() as db:
        assert db.get(Nota, nota_id).status_documento == "cancelada"
        assert db.get(Evento, evento_id).chave_afetada == CHAVE
