"""Aplica nas notas os cancelamentos/substituicoes ja gravados e ainda sem efeito.

Ate dez/2026 o sistema tirava as letras da chave do evento. Com a chave
alfanumerica o evento ficava gravado, mas nao encontrava a nota, que seguia
"autorizada". Este script le o XML dos eventos com chave cortada, conserta a
chave e aplica o status. Tambem cobre notas cujo cancelamento gravado foi
desfeito por versoes antigas da ingestao.

Simula por padrao e grava um relatorio JSON. So altera o banco com --aplicar:

    python -m backend.app.scripts.reaplicar_eventos_status --relatorio relatorio.json
    python -m backend.app.scripts.reaplicar_eventos_status --aplicar --regenerar-pdf

Nunca rebaixa status (cancelada > substituida > demais) e nao mexe na
conferencia: notas ja conferidas saem marcadas no relatorio para revisao.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.app.db.models import Empresa, Evento, Nota
from backend.app.db.session import SessionLocal, init_db
from backend.app.repositories import notas_repo
from backend.app.services import legacy_ingestion_service
from backend.app.services.nfse_status_service import prioridade_status
from backend.app.services.storage_service import StorageService, get_storage_service

ROTULOS = {"cancelada": "Cancelada", "substituida": "Substituida"}
TAMANHO_CHAVE = 50
# Primeiras chaves com letras recebidas do ADN: 08/12/2026.
INICIO_CHAVE_COM_LETRAS = date(2026, 12, 1)
Alvo = tuple[int, str]


def _so_digitos(valor: str | None) -> str:
    return "".join(c for c in valor or "" if c.isdigit())


def _ler_resumos(storage: StorageService, chaves: set[str], workers: int) -> dict[str, dict[str, Any] | None]:
    def ler(chave: str) -> tuple[str, dict[str, Any] | None]:
        try:
            return chave, legacy_ingestion_service.parse_xml_resumo_bytes(storage.get_bytes(chave), Path(chave).name)
        except Exception:
            return chave, None

    with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="reaplicar-xml") as executor:
        return dict(executor.map(ler, sorted(chaves)))


def _impor(impostos: dict[Alvo, tuple[str, str | None]], alvo: Alvo, status: str, motivo: str | None) -> None:
    atual = impostos.get(alvo)
    if atual is None or prioridade_status(status) > prioridade_status(atual[0]):
        impostos[alvo] = (status, motivo)


def _consertar_chaves(
    db: Session, storage: StorageService, relatorio: dict[str, Any], aplicar: bool, workers: int, empresa_id: int | None
) -> dict[int, str]:
    """Devolve {evento_id: chave afetada correta} dos eventos com chave cortada."""
    query = db.query(Evento).filter(
        Evento.chave_afetada.isnot(None), func.length(Evento.chave_afetada) < TAMANHO_CHAVE
    )
    if empresa_id is not None:
        query = query.filter(Evento.empresa_id == empresa_id)
    eventos = query.order_by(Evento.id.asc()).all()
    resumos = _ler_resumos(storage, {e.xml_storage_key for e in eventos if e.xml_storage_key}, workers)
    corretas: dict[int, str] = {}
    for evento in eventos:
        resumo = resumos.get(evento.xml_storage_key or "")
        chave = str((resumo or {}).get("chave_afetada") or "")
        # O XML precisa ser o mesmo do evento: sem as letras, as chaves batem.
        if len(chave) != TAMANHO_CHAVE or _so_digitos(chave) != _so_digitos(evento.chave_afetada):
            relatorio["eventos_nao_resolvidos"].append({"evento_id": evento.id, "storage_key": evento.xml_storage_key})
            continue
        corretas[int(evento.id)] = chave
        chave_evento = str((resumo or {}).get("chave") or "") or evento.chave_evento
        repetido = (
            db.query(Evento.id)
            .filter(Evento.empresa_id == evento.empresa_id, Evento.chave_evento == chave_evento, Evento.id != evento.id)
            .first()
        )
        relatorio["eventos_corrigidos"].append(
            {"evento_id": evento.id, "de": evento.chave_afetada, "para": chave, "repetido_de": repetido[0] if repetido else None}
        )
        if aplicar:
            evento.chave_afetada = chave
            # Se o mesmo evento ja voltou a ser lido com a chave certa, a chave
            # antiga fica: (empresa_id, chave_evento) e unico.
            if repetido is None:
                evento.chave_evento = chave_evento
            nota = notas_repo.get_nota_by_chave(db, int(evento.empresa_id), chave)
            if nota is not None:
                evento.nota_id = nota.id
            db.commit()
    return corretas


def _status_impostos(
    db: Session,
    storage: StorageService,
    corretas: dict[int, str],
    workers: int,
    empresa_id: int | None,
    substitutas_desde: date,
) -> dict[Alvo, tuple[str, str | None]]:
    impostos: dict[Alvo, tuple[str, str | None]] = {}
    eventos = db.query(Evento.id, Evento.empresa_id, Evento.chave_afetada, Evento.tipo_evento, Evento.descricao).filter(
        Evento.tipo_evento.in_(tuple(ROTULOS)), Evento.chave_afetada.isnot(None)
    )
    # A nota nova traz a chave da antiga (chSubstda), cortada do mesmo jeito.
    novas = db.query(Nota.empresa_id, Nota.xml_storage_key).filter(
        Nota.data_emissao >= substitutas_desde, Nota.xml_storage_key.isnot(None)
    )
    if empresa_id is not None:
        eventos = eventos.filter(Evento.empresa_id == empresa_id)
        novas = novas.filter(Nota.empresa_id == empresa_id)
    for ev in eventos.all():
        _impor(impostos, (int(ev.empresa_id), corretas.get(int(ev.id), ev.chave_afetada)), ev.tipo_evento, ev.descricao)
    pares = novas.all()
    resumos = _ler_resumos(storage, {p.xml_storage_key for p in pares}, workers)
    for par in pares:
        antiga = (resumos.get(par.xml_storage_key) or {}).get("chave_substituida")
        if antiga:
            _impor(impostos, (int(par.empresa_id), antiga), "substituida", "Nota substituta (chSubstda)")
    return impostos


def _aplicar_status(
    db: Session, relatorio: dict[str, Any], impostos: dict[Alvo, tuple[str, str | None]], aplicar: bool
) -> list[int]:
    por_empresa: dict[int, list[str]] = defaultdict(list)
    for empresa, chave in impostos:
        por_empresa[empresa].append(chave)
    alteradas: list[int] = []
    for empresa, chaves in sorted(por_empresa.items()):
        for inicio in range(0, len(chaves), 500):
            lote = db.query(Nota).filter(Nota.empresa_id == empresa, Nota.chave.in_(chaves[inicio : inicio + 500])).all()
            for nota in lote:
                status, motivo = impostos[(empresa, nota.chave)]
                if prioridade_status(status) <= prioridade_status(nota.status_documento):
                    continue
                relatorio["notas_alteradas"].append(
                    {
                        "nota_id": nota.id,
                        "empresa_id": empresa,
                        "numero": nota.numero_nfse,
                        "chave": nota.chave,
                        "prestador": nota.prestador_nome,
                        "data_emissao": nota.data_emissao,
                        "valor_servico": nota.valor_servico,
                        "de": nota.status_documento,
                        "para": status,
                        "motivo": motivo,
                        "ja_conferida": str(nota.conferencia_status or "").strip().lower() not in {"", "pendente"},
                        "status_fila_manual": nota.status_fila_manual,
                    }
                )
                alteradas.append(int(nota.id))
                if aplicar:
                    notas_repo.update_nota(db, nota, {"status_documento": status, "status_rotulo": ROTULOS[status]})
            if aplicar:
                db.commit()
    return alteradas


def _regenerar_pdfs(db: Session, storage: StorageService, relatorio: dict[str, Any], nota_ids: list[int]) -> None:
    for nota_id in nota_ids:
        nota = db.get(Nota, nota_id)
        if nota is None:
            continue
        try:
            empresa = db.get(Empresa, int(nota.empresa_id))
            contexto = SimpleNamespace(id=None, empresa_id=int(nota.empresa_id), empresa=empresa)
            legacy_ingestion_service._regenerar_pdf_espelho_evento(db, storage, contexto, nota, str(nota.status_documento))
            db.commit()
            relatorio["pdfs_regenerados"] += 1
        except Exception as exc:
            # O status ja esta gravado; o PDF pode ser refeito depois.
            db.rollback()
            relatorio["erros"].append({"etapa": "pdf", "nota_id": nota_id, "erro": str(exc)[:500]})


def executar(
    aplicar: bool = False,
    regenerar_pdf: bool = False,
    empresa_id: int | None = None,
    workers: int = 16,
    substitutas_desde: date = INICIO_CHAVE_COM_LETRAS,
    storage: StorageService | None = None,
) -> dict[str, Any]:
    if aplicar and regenerar_pdf:
        from backend.app.core.php_runtime import configurar_php

        configurar_php()  # falha antes de gravar qualquer coisa
    if aplicar:
        init_db()
    storage = storage or get_storage_service()
    relatorio: dict[str, Any] = {
        "modo": "aplicacao" if aplicar else "simulacao",
        "eventos_corrigidos": [],
        "eventos_nao_resolvidos": [],
        "notas_alteradas": [],
        "pdfs_regenerados": 0,
        "erros": [],
    }
    with SessionLocal() as db:
        corretas = _consertar_chaves(db, storage, relatorio, aplicar, workers, empresa_id)
        impostos = _status_impostos(db, storage, corretas, workers, empresa_id, substitutas_desde)
        alteradas = _aplicar_status(db, relatorio, impostos, aplicar)
        if aplicar and regenerar_pdf:
            _regenerar_pdfs(db, storage, relatorio, alteradas)
    return relatorio


def resumir(relatorio: dict[str, Any]) -> dict[str, Any]:
    mudancas: dict[str, int] = defaultdict(int)
    for item in relatorio["notas_alteradas"]:
        mudancas[f"{item['de'] or '-'} -> {item['para']}"] += 1
    return {
        "modo": relatorio["modo"],
        "eventos_corrigidos": len(relatorio["eventos_corrigidos"]),
        "eventos_nao_resolvidos": len(relatorio["eventos_nao_resolvidos"]),
        "notas_alteradas": len(relatorio["notas_alteradas"]),
        "mudancas_por_status": dict(sorted(mudancas.items())),
        "notas_ja_conferidas": sum(1 for item in relatorio["notas_alteradas"] if item["ja_conferida"]),
        "pdfs_regenerados": relatorio["pdfs_regenerados"],
        "erros": len(relatorio["erros"]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--aplicar", action="store_true", help="Grava as correcoes; sem esta opcao apenas simula.")
    parser.add_argument("--regenerar-pdf", action="store_true", help="Refaz o PDF das notas alteradas (exige PHP).")
    parser.add_argument("--empresa-id", type=int, default=None)
    parser.add_argument("--workers", type=int, default=16, help="Leituras paralelas no storage.")
    parser.add_argument("--substitutas-desde", type=date.fromisoformat, default=INICIO_CHAVE_COM_LETRAS)
    parser.add_argument("--relatorio", default="relatorio_reaplicar_eventos_status.json")
    args = parser.parse_args(argv)
    relatorio = executar(args.aplicar, args.regenerar_pdf, args.empresa_id, args.workers, args.substitutas_desde)
    resumo = resumir(relatorio)
    Path(args.relatorio).write_text(
        json.dumps({"resumo": resumo, **relatorio}, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print(json.dumps(resumo, ensure_ascii=False, indent=2))
    print(f"Relatorio completo: {args.relatorio}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
