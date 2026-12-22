from __future__ import annotations

import logging
import os
import tempfile
import time
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable

from sqlalchemy.orm import Session

from backend.app.core.config import settings
from backend.app.core.tempo import agora_local
from backend.app.core.observability import alert_failure, metrics
from backend.app.db.models import Arquivo, Nota
from backend.app.repositories import arquivos_repo, notas_repo
from backend.app.schemas.notas import NotasDownloadFiltros, NotasDownloadLoteRequest
from backend.app.services import notas_service, portal_support_service, relatorio_layouts_service
from backend.app.services.storage_naming_service import (
    build_nota_base_filename,
    build_zip_empresa_folder,
    ordenar_candidatos_pdf,
)
from backend.app.services.storage_service import StorageService


logger = logging.getLogger(__name__)

# R2 has a non-trivial round-trip time. Fetching every object serially makes a
# medium-sized ZIP exceed the HTTP timeout even though each individual object
# is available. Keep concurrency bounded so downloads get faster without
# exhausting the API worker or the storage connection pool.
_TEMP_ZIP_PREFIX = "notas_nfse_"


class NotasDownloadLoteError(RuntimeError):
    pass


@dataclass(frozen=True)
class DownloadLoteResult:
    filename: str
    path: Path
    notas_count: int
    arquivos_count: int
    ausentes_count: int


def _canonical_tipo(value: str | None) -> str:
    normalized = (value or "").lower()
    if normalized == "xml":
        return "XML"
    if normalized in {"pdf_espelho", "espelho"}:
        return "PDF_ESPELHO"
    return value or ""


def _dedupe_path(path: str, used: set[str]) -> str:
    normalized = PurePosixPath(path.replace("\\", "/")).as_posix()
    if normalized not in used:
        used.add(normalized)
        return normalized

    pure = PurePosixPath(normalized)
    stem = pure.stem
    suffix = pure.suffix
    parent = pure.parent.as_posix()
    index = 2
    while True:
        candidate_name = f"{stem} ({index}){suffix}"
        candidate = f"{parent}/{candidate_name}" if parent != "." else candidate_name
        if candidate not in used:
            used.add(candidate)
            return candidate
        index += 1


def _friendly_xml_filename(nota: Nota) -> str:
    return f"{build_nota_base_filename(nota)}.xml"


def _friendly_pdf_filename(nota: Nota) -> str:
    return f"{build_nota_base_filename(nota)}.pdf"


def _empresa_folder(nota: Nota) -> str:
    empresa = getattr(nota, "empresa", None)
    return build_zip_empresa_folder(
        getattr(empresa, "nome", None),
        int(nota.empresa_id) if nota.empresa_id is not None else None,
    )


def _raiz_do_zip(notas: Iterable[Nota]) -> tuple[str, bool]:
    """Pasta raiz do ZIP e se ha varias empresas.

    Com uma empresa so, a raiz e o proprio nome dela (o ZIP tambem). Com varias,
    a raiz e generica e cada empresa ganha uma subpasta.
    """
    por_empresa: dict[int | None, Nota] = {}
    for nota in notas:
        por_empresa.setdefault(nota.empresa_id, nota)
    if len(por_empresa) == 1:
        return _empresa_folder(next(iter(por_empresa.values()))), False
    return "notas_nfse", True


def _zip_folder_for_arquivo(nota: Nota, tipo: str, raiz: str, varias_empresas: bool) -> str:
    kind_folder = "xml" if tipo == "XML" else "pdf"
    if varias_empresas:
        return f"{raiz}/{_empresa_folder(nota)}/{kind_folder}"
    return f"{raiz}/{kind_folder}"


def _select_candidatos(
    arquivos: Iterable[Arquivo],
    incluir_xml: bool,
    incluir_pdf: bool,
    chave_pdf_nota: str | None = None,
) -> list[list[Arquivo]]:
    """Um grupo por arquivo a entregar; cada grupo lista os registros na ordem de tentativa."""
    by_tipo: dict[str, list[Arquivo]] = {"XML": [], "PDF_ESPELHO": []}
    for arquivo in arquivos:
        tipo = _canonical_tipo(arquivo.tipo)
        if tipo in by_tipo:
            by_tipo[tipo].append(arquivo)

    grupos: list[list[Arquivo]] = []
    if incluir_xml and by_tipo["XML"]:
        grupos.append(by_tipo["XML"])
    if incluir_pdf and by_tipo["PDF_ESPELHO"]:
        grupos.append(ordenar_candidatos_pdf(by_tipo["PDF_ESPELHO"], chave_pdf_nota))
    return grupos


def _select_arquivos(
    arquivos: Iterable[Arquivo],
    incluir_xml: bool,
    incluir_pdf: bool,
    chave_pdf_nota: str | None = None,
) -> list[Arquivo]:
    return [grupo[0] for grupo in _select_candidatos(arquivos, incluir_xml, incluir_pdf, chave_pdf_nota)]


def _get_storage_bytes(storage: StorageService, arquivo: Arquivo) -> tuple[Arquivo, bytes | None, Exception | None]:
    try:
        return arquivo, storage.get_bytes(arquivo.storage_key), None
    except Exception as exc:
        return arquivo, None, exc


def _get_primeiro_disponivel(
    storage: StorageService, candidatos: list[Arquivo]
) -> tuple[Arquivo, bytes | None, Exception | None]:
    """Tenta os registros em ordem; devolve o primeiro que existe no storage."""
    resultado: tuple[Arquivo, bytes | None, Exception | None] | None = None
    for arquivo in candidatos:
        resultado = _get_storage_bytes(storage, arquivo)
        if resultado[2] is None and resultado[1] is not None:
            return resultado
    assert resultado is not None
    # Nenhum existe: reporta o primeiro (o que deveria ter sido entregue).
    primeiro = candidatos[0]
    return primeiro, None, resultado[2]


def limpar_zips_temporarios(max_age_hours: int | None = None) -> int:
    """Remove ZIPs abandonados por reinicios durante a geracao/download."""
    horas = max(1, int(max_age_hours or settings.download_temp_max_age_hours or 24))
    limite = time.time() - (horas * 3600)
    removidos = 0
    temp_root = Path(tempfile.gettempdir())
    for path in temp_root.glob(f"{_TEMP_ZIP_PREFIX}*.zip"):
        try:
            if path.is_file() and path.stat().st_mtime < limite:
                path.unlink()
                removidos += 1
        except OSError:
            logger.warning("Nao foi possivel limpar ZIP temporario: %s", path)
    return removidos


def _buscar_notas(db: Session, payload: NotasDownloadLoteRequest, max_notas: int, grupo: str | None = None) -> list[Nota]:
    if payload.nota_ids:
        if len(payload.nota_ids) > max_notas:
            raise NotasDownloadLoteError(
                f"Limite de {max_notas} notas por ZIP excedido. Selecione menos notas ou refine os filtros."
            )
        notas = notas_repo.list_notas_by_ids(db, payload.nota_ids, somente_exportaveis=True)
        if grupo is not None:
            notas = [nota for nota in notas if nota.empresa is not None and nota.empresa.grupo == grupo]
        return notas

    filtros: NotasDownloadFiltros = payload.filtros or NotasDownloadFiltros()
    # Mesmos filtros da tela e da planilha (inclusive divergentes e faixa de
    # valor). Antes o repositorio parava em 5.000 e o ZIP saia incompleto sem
    # aviso, embora o limite configurado fosse 10.000.
    try:
        return notas_service.buscar_notas_exportacao(db, filtros, grupo, max_notas)
    except notas_service.LimiteExportacaoExcedido as exc:
        raise NotasDownloadLoteError(
            f"Limite de {exc.max_notas} notas por ZIP excedido. Refine os filtros para baixar um lote menor."
        ) from exc


def gerar_zip_notas(
    db: Session,
    storage: StorageService,
    payload: NotasDownloadLoteRequest,
    grupo: str | None = None,
) -> DownloadLoteResult:
    metrics.inc("download_batches_started")
    if not payload.incluir_xml and not payload.incluir_pdf:
        raise NotasDownloadLoteError("Selecione XML, PDF ou ambos para gerar o ZIP.")

    max_notas = max(1, int(settings.download_lote_max_notas or 10000))
    logger.info("Download lote iniciado: filtros=%s nota_ids=%s", payload.filtros, payload.nota_ids)
    notas = _buscar_notas(db, payload, max_notas, grupo=grupo)
    logger.info("Download lote: %s notas encontradas", len(notas))
    if not notas:
        raise NotasDownloadLoteError("Nenhuma nota encontrada para os filtros informados.")

    raiz, varias_empresas = _raiz_do_zip(notas)
    used_paths: set[str] = set()
    arquivos_adicionados = 0
    erros: list[str] = []
    registros_disponiveis = 0

    arquivos_por_nota: dict[int, list[Arquivo]] = defaultdict(list)
    arquivos_lote = arquivos_repo.list_arquivos_by_notas(db, [int(nota.id) for nota in notas])
    for arquivo in arquivos_lote:
        if arquivo.nota_id is not None:
            arquivos_por_nota[int(arquivo.nota_id)].append(arquivo)

    arquivos_selecionados: list[tuple[Nota, list[Arquivo]]] = []
    for nota in notas:
        grupos = _select_candidatos(
            arquivos_por_nota.get(int(nota.id), []),
            incluir_xml=payload.incluir_xml,
            incluir_pdf=payload.incluir_pdf,
            chave_pdf_nota=nota.pdf_espelho_storage_key,
        )
        arquivos_selecionados.extend((nota, grupo) for grupo in grupos)

    registros_disponiveis = len(arquivos_selecionados)
    if registros_disponiveis == 0 and not payload.incluir_relatorio:
        raise NotasDownloadLoteError("Nenhum arquivo disponivel para as notas filtradas.")

    # Planilha antes dos arquivos: se ela falhar (limite de linhas), o erro sai
    # sem ter baixado nada do storage.
    relatorio: tuple[Path, str] | None = None
    if payload.incluir_relatorio:
        try:
            relatorio = relatorio_layouts_service.exportar_relatorio_xlsx(
                db, payload.filtros, grupo=grupo, layout=payload.relatorio_layout
            )
        except portal_support_service.PortalSupportError as exc:
            raise NotasDownloadLoteError(str(exc)) from exc

    worker_count = max(1, min(32, int(settings.download_storage_workers or 16)))
    descriptor, temp_name = tempfile.mkstemp(prefix=_TEMP_ZIP_PREFIX, suffix=".zip")
    os.close(descriptor)
    temp_path = Path(temp_name)
    try:
        with (
            zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_STORED) as zip_file,
            ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="zip-storage") as executor,
        ):
            # Processa blocos limitados para que resultados prontos nao mantenham
            # milhares de PDFs simultaneamente na memoria enquanto o ZIP e gravado.
            batch_size = worker_count * 4
            for start in range(0, len(arquivos_selecionados), batch_size):
                batch = arquivos_selecionados[start : start + batch_size]
                resultados = executor.map(
                    lambda item: _get_primeiro_disponivel(storage, item[1]),
                    batch,
                )
                for (nota, _), (arquivo, content, error) in zip(batch, resultados):
                    tipo = _canonical_tipo(arquivo.tipo)
                    filename = _friendly_xml_filename(nota) if tipo == "XML" else _friendly_pdf_filename(nota)
                    folder = _zip_folder_for_arquivo(nota, tipo, raiz, varias_empresas)
                    zip_path = _dedupe_path(f"{folder}/{filename}", used_paths)
                    if error is None and content is not None:
                        # PDF normalmente ja e comprimido; tentar comprimi-lo de
                        # novo gasta CPU sem reduzir tamanho de forma relevante.
                        if tipo == "XML":
                            zip_file.writestr(
                                zip_path,
                                content,
                                compress_type=zipfile.ZIP_DEFLATED,
                                compresslevel=1,
                            )
                        else:
                            zip_file.writestr(zip_path, content, compress_type=zipfile.ZIP_STORED)
                        arquivos_adicionados += 1
                    else:
                        logger.warning(
                            "Arquivo ausente no storage durante download lote: arquivo_id=%s storage_key=%s erro=%s",
                            arquivo.id,
                            arquivo.storage_key,
                            error,
                        )
                        erros.append(
                            f"Nota {nota.id} ({nota.chave}) - arquivo {arquivo.id} {tipo} indisponivel no storage."
                        )

            if erros:
                report = [
                    "RELATORIO DE ARQUIVOS AUSENTES",
                    "",
                    "Alguns arquivos vinculados no banco nao foram encontrados no storage.",
                    "",
                    *erros,
                ]
                zip_file.writestr(
                    _dedupe_path(f"{raiz}/RELATORIO_ERROS.txt", used_paths),
                    "\n".join(report),
                    compress_type=zipfile.ZIP_DEFLATED,
                    compresslevel=1,
                )

            if relatorio is not None:
                zip_file.write(
                    relatorio[0],
                    _dedupe_path(f"{raiz}/{relatorio[1]}", used_paths),
                    compress_type=zipfile.ZIP_DEFLATED,
                    compresslevel=1,
                )
    except Exception as exc:
        alert_failure("download_batch", exc, notas_count=len(notas))
        temp_path.unlink(missing_ok=True)
        raise
    finally:
        if relatorio is not None:
            relatorio[0].unlink(missing_ok=True)

    if arquivos_adicionados == 0 and not erros and relatorio is None:
        temp_path.unlink(missing_ok=True)
        raise NotasDownloadLoteError("Nenhum arquivo disponivel para as notas filtradas.")

    filename = (
        f"notas_nfse_{agora_local().strftime('%Y%m%d_%H%M%S')}.zip" if varias_empresas else f"{raiz}.zip"
    )
    logger.info(
        "Download lote finalizado: notas=%s arquivos=%s ausentes=%s tamanho_zip=%s",
        len(notas),
        arquivos_adicionados,
        len(erros),
        temp_path.stat().st_size,
    )
    metrics.inc("download_batches_completed")
    if erros:
        metrics.inc("download_missing_files", len(erros))
    return DownloadLoteResult(
        filename=filename,
        path=temp_path,
        notas_count=len(notas),
        arquivos_count=arquivos_adicionados,
        ausentes_count=len(erros),
    )
