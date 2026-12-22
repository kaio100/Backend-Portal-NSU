from __future__ import annotations

from types import SimpleNamespace

from backend.app.services import notas_download_service as dl
from backend.app.services import notas_service
from backend.app.services.storage_naming_service import ordenar_candidatos_pdf


def _arq(id_, key, tipo="PDF_ESPELHO"):
    return SimpleNamespace(id=id_, storage_key=key, tipo=tipo)


ANTIGO = _arq(569314, "pdf-espelho/41351382000185/2026/12/A NFS-e 1.pdf")
NOVO = _arq(600631, "PDF/41351382000185/2026/12/A NFS-e 1.pdf")
XML = _arq(569313, "xml/41351382000185/2026/12/A NFS-e 1.xml", tipo="XML")


def test_pdf_novo_vem_antes_do_registro_em_pasta_antiga():
    # Caso real (nota 71470): o registro mais antigo aponta para pdf-espelho/, apagada.
    assert dl._select_arquivos([XML, ANTIGO, NOVO], True, True) == [XML, NOVO]
    assert notas_service._selecionar_arquivos_visiveis([XML, ANTIGO, NOVO]) == [XML, NOVO]


def test_chave_da_nota_tem_prioridade():
    outro = _arq(700000, "PDF/41351382000185/2026/12/B.pdf")
    assert ordenar_candidatos_pdf([NOVO, outro], NOVO.storage_key)[0] is NOVO
    assert ordenar_candidatos_pdf([NOVO, outro])[0] is outro  # sem chave: o mais novo


def test_download_tenta_o_proximo_registro_se_o_primeiro_nao_existe():
    class Storage:
        def get_bytes(self, key):
            if key == NOVO.storage_key:
                raise FileNotFoundError(key)
            return b"%PDF"

    outro = _arq(1, "PDF/41351382000185/2026/12/A NFS-e 1 (2).pdf")
    arquivo, conteudo, erro = dl._get_primeiro_disponivel(Storage(), [NOVO, outro])
    assert (arquivo, conteudo, erro) == (outro, b"%PDF", None)

    class Vazio:
        def get_bytes(self, key):
            raise FileNotFoundError(key)

    arquivo, conteudo, erro = dl._get_primeiro_disponivel(Vazio(), [NOVO, ANTIGO])
    assert arquivo is NOVO and conteudo is None and isinstance(erro, FileNotFoundError)
