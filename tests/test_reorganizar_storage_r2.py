from __future__ import annotations

import hashlib

from backend.app.db.models import Arquivo, Empresa, Evento, Nota
from backend.app.db.session import SessionLocal, init_db
from backend.app.scripts import reorganizar_storage_r2 as reorg
from backend.app.services.storage_service import build_pdf_espelho_key


class FakeClient:
    def __init__(self, objetos: dict[str, bytes]):
        self.objetos = dict(objetos)
        self.ordem = {chave: i for i, chave in enumerate(objetos)}

    def list_objects_v2(self, Bucket, Prefix="", **kwargs):
        contents = [
            {
                "Key": chave,
                "Size": len(corpo),
                "ETag": f'"{hashlib.md5(corpo).hexdigest()}"',
                "LastModified": f"2026-01-01T00:00:{self.ordem.get(chave, 99):02d}",
            }
            for chave, corpo in sorted(self.objetos.items())
            if chave.startswith(Prefix)
        ]
        return {"Contents": contents, "IsTruncated": False}

    def delete_objects(self, Bucket, Delete):
        for item in Delete["Objects"]:
            self.objetos.pop(item["Key"], None)
        return {}

    def copy_object(self, Bucket, Key, CopySource, **kwargs):
        self.objetos[Key] = self.objetos[CopySource["Key"]]
        return {}


class FakeStorage:
    bucket = "teste"

    def __init__(self, objetos):
        self.client = FakeClient(objetos)


CNPJ = "55444333000122"
XML = b'<?xml version="1.0"?><NFSe>\r\n</NFSe>'


def _cenario():
    init_db()
    base = f"xml/{CNPJ}/2026/06/NFS-e 2"
    objetos = {
        f"{base}.xml": XML,
        f"{base}_2.xml": XML,
        f"{base}_3.xml": XML,
        f"xml/{CNPJ}/2026/06/outra.xml": b"<outra/>",
        f"pdf-oficial/{CNPJ}/2026/06/NFS-e 2.pdf": b"%PDF oficial",
        f"pdf-espelho/{CNPJ}/2026/06/NFS-e 2.pdf": b"%PDF espelho",
        "test-portal/a.xml": b"x",
    }
    storage = FakeStorage(objetos)
    with SessionLocal() as db:
        empresa = Empresa(nome="Empresa Reorg", cnpj=CNPJ, ambiente="producao", ativo=True, grupo="planning_hub")
        db.add(empresa)
        db.flush()
        nota = Nota(
            empresa_id=empresa.id,
            chave="REORG-1",
            xml_storage_key=f"{base}_3.xml",
            pdf_oficial_storage_key=f"pdf-oficial/{CNPJ}/2026/06/NFS-e 2.pdf",
            pdf_espelho_storage_key=f"pdf-espelho/{CNPJ}/2026/06/NFS-e 2.pdf",
        )
        db.add(nota)
        db.flush()
        comum = {"empresa_id": empresa.id, "nota_id": nota.id, "storage_backend": "r2"}
        db.add_all([
            Arquivo(tipo="xml", storage_key=f"{base}_2.xml", filename="NFS-e 2_2.xml", **comum),
            Arquivo(tipo="xml", storage_key=f"{base}_3.xml", filename="NFS-e 2_3.xml", **comum),
            Arquivo(tipo="pdf_oficial", storage_key=f"pdf-oficial/{CNPJ}/2026/06/NFS-e 2.pdf", **comum),
            Arquivo(tipo="pdf_espelho", storage_key=f"pdf-espelho/{CNPJ}/2026/06/NFS-e 2.pdf", **comum),
            Evento(empresa_id=empresa.id, nota_id=nota.id, chave_evento="REORG-EVT", xml_storage_key=f"{base}_2.xml"),
        ])
        db.commit()
        return storage, nota.id, empresa.id


def test_simulacao_nao_altera_nada_e_aplicacao_reorganiza(monkeypatch):
    # Pagina minuscula: exercita a leitura do banco em varias paginas.
    monkeypatch.setattr(reorg, "PAGINA_BANCO", 1)
    storage, nota_id, empresa_id = _cenario()
    antes = dict(storage.client.objetos)

    simulado = reorg.executar(aplicar=False, storage=storage)
    assert storage.client.objetos == antes
    assert simulado["duplicados"]["copias"] >= 2
    assert simulado["pdf_oficial"]["notas_limpas"] >= 1

    reorg.executar(aplicar=True, storage=storage)
    objetos = storage.client.objetos
    base = f"xml/{CNPJ}/2026/06/NFS-e 2"
    assert f"{base}.xml" in objetos
    assert f"{base}_2.xml" not in objetos and f"{base}_3.xml" not in objetos
    assert f"xml/{CNPJ}/2026/06/outra.xml" in objetos
    assert not any(k.startswith(("pdf-oficial/", "pdf-espelho/", "test-portal/")) for k in objetos)
    assert objetos[f"PDF/{CNPJ}/2026/06/NFS-e 2.pdf"] == b"%PDF espelho"

    with SessionLocal() as db:
        nota = db.get(Nota, nota_id)
        assert nota.xml_storage_key == f"{base}.xml"
        assert nota.pdf_oficial_storage_key is None
        assert nota.pdf_espelho_storage_key == f"PDF/{CNPJ}/2026/06/NFS-e 2.pdf"
        arquivos = db.query(Arquivo).filter(Arquivo.empresa_id == empresa_id).all()
        assert {a.tipo for a in arquivos} == {"xml", "pdf_espelho"}
        assert {a.storage_key for a in arquivos if a.tipo == "xml"} == {f"{base}.xml"}
        assert {a.filename for a in arquivos if a.tipo == "xml"} == {"NFS-e 2.xml"}
        evento = db.query(Evento).filter(Evento.chave_evento == "REORG-EVT").one()
        assert evento.xml_storage_key == f"{base}.xml"

    # Rodar de novo nao muda nada.
    depois = dict(objetos)
    reorg.executar(aplicar=True, storage=storage)
    assert storage.client.objetos == depois


def test_pdf_espelho_novo_vai_para_pasta_pdf():
    assert build_pdf_espelho_key(CNPJ, "2026", "06", "a.pdf") == f"PDF/{CNPJ}/2026/06/a.pdf"


def test_xml_com_crlf_nao_gera_copia(tmp_path, monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path

    caminho = Path(__file__).resolve().parents[1] / "adn_nfse_downloader.py"
    spec = importlib.util.spec_from_file_location("adn_motor_teste_crlf", caminho)
    motor = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, motor)
    spec.loader.exec_module(motor)
    monkeypatch.setattr(motor, "DIR_XML", tmp_path)

    texto = XML.decode("utf-8")
    primeiro, _, _ = motor.save_xml_file("1", "CHAVE12345678", texto)
    segundo, _, _ = motor.save_xml_file("1", "CHAVE12345678", texto)
    assert primeiro == segundo
    assert primeiro.read_bytes() == XML
    assert len(list(tmp_path.glob("*.xml"))) == 1


def test_leitura_reconecta_quando_a_conexao_cai(monkeypatch):
    from sqlalchemy.exc import OperationalError

    monkeypatch.setattr(reorg.time, "sleep", lambda _s: None)
    chamadas = {"n": 0}

    def instavel():
        chamadas["n"] += 1
        if chamadas["n"] < 3:
            raise OperationalError("select", {}, Exception("server closed the connection unexpectedly"))
        return "ok"

    with SessionLocal() as db:
        assert reorg._com_retentativa(db, instavel) == "ok"
    assert chamadas["n"] == 3
