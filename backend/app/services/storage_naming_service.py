from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any


INVALID_PATH_CHARS = r'[\\/:*?"<>|\x00-\x1f]+'


def _clean_name(value: str | None, fallback: str, max_length: int) -> str:
    text = (value or fallback or "").strip()
    text = re.sub(INVALID_PATH_CHARS, " ", text)
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    text = text.replace("..", " ")
    text = text.strip(" .")
    text = text[:max_length].strip(" .")
    if not text or text in {".", ".."} or PurePosixPath(text).is_absolute():
        return fallback
    return text


def safe_folder_name(value: str | None, fallback: str = "sem_nome") -> str:
    return _clean_name(value, fallback, max_length=120)


def safe_file_name(value: str | None, fallback: str = "arquivo") -> str:
    return _clean_name(value, fallback, max_length=160)


def build_zip_empresa_folder(empresa_nome: str | None, empresa_id: int | None) -> str:
    fallback = f"empresa_{empresa_id}" if empresa_id is not None else "empresa_sem_id"
    return safe_folder_name(empresa_nome, fallback=fallback)


def _chave_curta(chave: str | None) -> str:
    cleaned = re.sub(r"\W+", "", chave or "")
    return cleaned[-6:] if cleaned else "SEM_NUMERO"


def build_nota_base_filename(nota: Any) -> str:
    numero = safe_file_name(getattr(nota, "numero_nfse", None), fallback="")
    if not numero:
        numero = _chave_curta(getattr(nota, "chave", None))
    status = str(getattr(nota, "status_documento", None) or "").strip().lower()
    prefixo = {
        "cancelada": "CANCELADO",
        "cancelado": "CANCELADO",
        "substituida": "SUBSTITUIDO",
        "substituido": "SUBSTITUIDO",
    }.get(status, "")
    base = f"NFS-e {numero}"
    return safe_file_name(f"{prefixo} {base}" if prefixo else base, fallback=base)


# Pastas antigas do PDF (apagadas do R2 em dez/2026). Um registro que ainda
# aponta para elas quase sempre e um arquivo que nao existe mais.
PREFIXOS_PDF_LEGADOS = ("pdf-espelho/", "pdf-oficial/")


def eh_chave_pdf_legada(chave: str | None) -> bool:
    return str(chave or "").replace("\\", "/").lstrip("/").startswith(PREFIXOS_PDF_LEGADOS)


def ordenar_candidatos_pdf(arquivos: list[Any], chave_nota: str | None = None) -> list[Any]:
    """Ordem de tentativa dos registros de PDF de uma nota.

    Primeiro o registro da chave gravada na nota (se nao for pasta antiga),
    depois os que nao estao em pasta antiga, e entre iguais o mais novo.
    Antes o download pegava o registro mais antigo, que depois da limpeza de
    dez/2026 apontava para pdf-espelho/ (apagada) mesmo havendo outro em PDF/.
    """

    def prioridade(arquivo: Any) -> tuple[int, int, int]:
        chave = getattr(arquivo, "storage_key", None)
        legado = eh_chave_pdf_legada(chave)
        da_nota = bool(chave_nota) and chave == chave_nota and not legado
        return (0 if da_nota else 1, 1 if legado else 0, -int(getattr(arquivo, "id", 0) or 0))

    return sorted(arquivos, key=prioridade)
