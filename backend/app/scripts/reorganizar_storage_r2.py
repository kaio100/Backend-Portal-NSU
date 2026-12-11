"""Reorganiza o bucket R2: tira XML duplicado, apaga pdf-oficial/, move
pdf-espelho/ para PDF/ e apaga as pastas test-*.

Por padrao so SIMULA (lista, conta e mostra o que faria). Com --aplicar,
executa. Cada etapa atualiza o banco ANTES de apagar qualquer objeto, e so
apaga objeto que nenhum registro usa mais (conferido de novo logo antes de
apagar, com a mesma regra do limpar_orfaos_storage). Pode rodar de novo sem
problema: o que ja foi feito e pulado.

Rode com o worker pausado (API_WORKER_ENABLED=false e
EMBEDDED_SCHEDULER_ENABLED=false) e com a versao nova do codigo ja implantada
(ela grava PDF em PDF/ e nao regrava XML duplicado).

Uso:
    python -m backend.app.scripts.reorganizar_storage_r2              # simulacao
    python -m backend.app.scripts.reorganizar_storage_r2 --aplicar
    python -m backend.app.scripts.reorganizar_storage_r2 --etapas pdf_oficial --aplicar

Etapas (na ordem): duplicados, pdf_oficial, pdf, testes.
"""

from __future__ import annotations

import argparse
import json
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePosixPath
from typing import Any, Iterable, Iterator

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backend.app.db.models import Arquivo, Certificado, Evento, Nota
from backend.app.db.session import SessionLocal, init_db
from backend.app.scripts.limpar_orfaos_storage import _normalizar
from backend.app.services.storage_service import PREFIXO_PDF

ETAPAS = ("duplicados", "pdf_oficial", "pdf", "testes")
PREFIXO_XML = "xml/"
PREFIXO_PDF_OFICIAL = "pdf-oficial/"
PREFIXO_PDF_ANTIGO = "pdf-espelho/"
PREFIXO_PDF_NOVO = f"{PREFIXO_PDF}/"
PREFIXOS_TESTE = ("test-portal/", "test-download/", "test-tipo-direcao/")
LOTE_BANCO = 1000
LOTE_DELETE = 1000  # limite do DeleteObjects
COPIAS_PARALELAS = 16


# ---------------------------------------------------------------- storage


def listar_objetos(storage: Any, prefixo: str) -> Iterator[dict]:
    """Objetos do prefixo com Key, Size e ETag (sem aspas)."""
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"Bucket": storage.bucket, "Prefix": prefixo}
        if token:
            kwargs["ContinuationToken"] = token
        resposta = storage.client.list_objects_v2(**kwargs)
        for item in resposta.get("Contents", []):
            yield {
                "Key": item["Key"],
                "Size": int(item.get("Size", 0)),
                "ETag": str(item.get("ETag", "")).strip('"'),
                "LastModified": str(item.get("LastModified", "")),
            }
        if not resposta.get("IsTruncated"):
            return
        token = resposta.get("NextContinuationToken")
        if not token:
            return


def _lotes(itens: list, tamanho: int) -> Iterator[list]:
    for inicio in range(0, len(itens), tamanho):
        yield itens[inicio : inicio + tamanho]


def apagar_objetos(storage: Any, chaves: Iterable[str]) -> int:
    apagados = 0
    for lote in _lotes(sorted(set(chaves)), LOTE_DELETE):
        resposta = storage.client.delete_objects(
            Bucket=storage.bucket,
            Delete={"Objects": [{"Key": chave} for chave in lote], "Quiet": True},
        )
        erros = resposta.get("Errors") or []
        if erros:
            raise RuntimeError(f"Falha ao apagar {len(erros)} objetos, ex.: {erros[:3]}")
        apagados += len(lote)
    return apagados


def _apagar_se_livre(db: Session, storage: Any, candidatos: list[str], aplicar: bool) -> dict:
    """Apaga so o que nenhum registro do banco usa (conferido agora)."""
    if not candidatos:
        return {"candidatos": 0, "em_uso": 0, "apagados": 0}
    if not aplicar:
        # Na simulacao o banco ainda nao foi repontado; a conferencia de uso
        # so faz sentido depois da etapa de banco.
        return {"candidatos": len(candidatos), "em_uso": None, "apagados": 0}
    em_uso = _chaves_em_uso_paginado(db)
    livres = [chave for chave in candidatos if chave not in em_uso]
    return {
        "candidatos": len(candidatos),
        "em_uso": len(candidatos) - len(livres),
        "apagados": apagar_objetos(storage, livres),
    }


def _bytes(objetos: Iterable[dict]) -> int:
    return sum(int(obj["Size"]) for obj in objetos)


# ---------------------------------------------------------------- banco


PAGINA_BANCO = 20000
TENTATIVAS_BANCO = 5


def _com_retentativa(db: Session, funcao):
    """Roda uma leitura curta; se a conexao cair (pooler do Supabase), tenta de novo."""
    for tentativa in range(1, TENTATIVAS_BANCO + 1):
        try:
            return funcao()
        except OperationalError:
            db.rollback()
            db.close()
            if tentativa == TENTATIVAS_BANCO:
                raise
            time.sleep(2 * tentativa)


def _paginar(db: Session, modelo: Any, colunas: list, filtro: Any) -> Iterator[tuple]:
    """Le em paginas por id, cada uma numa consulta curta (evita queda em leitura longa)."""
    ultimo_id = 0
    while True:
        consulta = (
            select(modelo.id, *colunas)
            .where(filtro, modelo.id > ultimo_id)
            .order_by(modelo.id)
            .limit(PAGINA_BANCO)
        )
        linhas = _com_retentativa(db, lambda: db.execute(consulta).all())
        if not linhas:
            return
        yield from linhas
        ultimo_id = linhas[-1][0]


def _gravar_em_lotes(db: Session, modelo: Any, mudancas: list[dict]) -> None:
    # Agrupa por conjunto de colunas para o UPDATE em lote por chave primaria.
    por_formato: dict[tuple, list[dict]] = defaultdict(list)
    for valores in mudancas:
        por_formato[tuple(sorted(valores))].append(valores)
    for grupo in por_formato.values():
        for lote in _lotes(grupo, LOTE_BANCO):
            def gravar(lote=lote):
                db.execute(update(modelo), lote)
                db.commit()
            # UPDATE pelo id com valor fixo: repetir o lote e seguro.
            _com_retentativa(db, gravar)


def _repontar(db: Session, modelo: Any, coluna: Any, mapa: dict[str, str], prefixo: str,
              aplicar: bool, coluna_nome_arquivo: Any = None) -> int:
    """Troca chaves antigas pelas novas (pelo id, em lotes). Devolve quantas linhas mudam."""
    colunas = [coluna] + ([coluna_nome_arquivo] if coluna_nome_arquivo is not None else [])
    mudancas: list[dict] = []
    for linha in _paginar(db, modelo, colunas, coluna.like(f"{prefixo}%")):
        atual = linha[1]
        nova = mapa.get(atual)
        if not nova:
            continue
        valores = {"id": linha[0], coluna.key: nova}
        if coluna_nome_arquivo is not None:
            nome_antigo = PurePosixPath(atual).name
            if linha[2] == nome_antigo:
                valores[coluna_nome_arquivo.key] = PurePosixPath(nova).name
        mudancas.append(valores)
    if aplicar:
        _gravar_em_lotes(db, modelo, mudancas)
    return len(mudancas)


def _chaves_em_uso_paginado(db: Session) -> set[str]:
    """Mesma regra do limpar_orfaos_storage._chaves_em_uso (todos os PFX contam), lida em paginas."""
    em_uso: set[str] = set()
    fontes = [
        (Arquivo, Arquivo.storage_key),
        (Nota, Nota.xml_storage_key),
        (Nota, Nota.pdf_oficial_storage_key),
        (Nota, Nota.pdf_espelho_storage_key),
        (Nota, Nota.arquivo_backup_storage_key),
        (Evento, Evento.xml_storage_key),
        (Certificado, Certificado.storage_key),
    ]
    for modelo, coluna in fontes:
        for _, valor in _paginar(db, modelo, [coluna], coluna.isnot(None)):
            chave = _normalizar(valor)
            if chave:
                em_uso.add(chave)
    return em_uso


# ---------------------------------------------------------------- etapas


def etapa_duplicados(db: Session, storage: Any, aplicar: bool) -> dict:
    """XML com mesmo conteudo (ETag + tamanho) na mesma empresa: fica um so."""
    grupos: dict[tuple[str, str, int], list[dict]] = defaultdict(list)
    total = 0
    for obj in listar_objetos(storage, PREFIXO_XML):
        total += 1
        partes = obj["Key"].split("/")
        cnpj = partes[1] if len(partes) > 2 else ""
        grupos[(cnpj, obj["ETag"], obj["Size"])].append(obj)

    mapa: dict[str, str] = {}
    redundantes: list[dict] = []
    for objetos in grupos.values():
        if len(objetos) < 2:
            continue
        # Fica o nome mais curto (o original, sem _2/_NSU...); empate: o mais antigo.
        objetos.sort(key=lambda o: (len(PurePosixPath(o["Key"]).name), o["LastModified"], o["Key"]))
        canonico = objetos[0]["Key"]
        for obj in objetos[1:]:
            mapa[obj["Key"]] = canonico
            redundantes.append(obj)

    resultado = {
        "xml_total": total,
        "xml_unicos": total - len(redundantes),
        "copias": len(redundantes),
        "bytes_liberados": _bytes(redundantes),
        "arquivos_repontados": _repontar(db, Arquivo, Arquivo.storage_key, mapa, PREFIXO_XML, aplicar,
                                         coluna_nome_arquivo=Arquivo.filename),
        "notas_repontadas": _repontar(db, Nota, Nota.xml_storage_key, mapa, PREFIXO_XML, aplicar),
        "eventos_repontados": _repontar(db, Evento, Evento.xml_storage_key, mapa, PREFIXO_XML, aplicar),
    }
    resultado["apagar"] = _apagar_se_livre(db, storage, list(mapa), aplicar)
    return resultado


def etapa_pdf_oficial(db: Session, storage: Any, aplicar: bool) -> dict:
    """Tira as referencias a pdf-oficial/ do banco e apaga a pasta."""
    objetos = list(listar_objetos(storage, PREFIXO_PDF_OFICIAL))
    filtro_nota = Nota.pdf_oficial_storage_key.like(f"{PREFIXO_PDF_OFICIAL}%")
    filtro_arquivo = Arquivo.storage_key.like(f"{PREFIXO_PDF_OFICIAL}%")
    resultado = {
        "objetos": len(objetos),
        "bytes_liberados": _bytes(objetos),
        "notas_limpas": db.query(Nota.id).filter(filtro_nota).count(),
        "registros_arquivos_removidos": db.query(Arquivo.id).filter(filtro_arquivo).count(),
    }
    if aplicar:
        def limpar():
            db.execute(update(Nota).where(filtro_nota).values(pdf_oficial_storage_key=None))
            db.query(Arquivo).filter(filtro_arquivo).delete(synchronize_session=False)
            db.commit()
        _com_retentativa(db, limpar)
    resultado["apagar"] = _apagar_se_livre(db, storage, [obj["Key"] for obj in objetos], aplicar)
    return resultado


def _nova_chave_pdf(chave: str) -> str:
    return PREFIXO_PDF_NOVO + chave[len(PREFIXO_PDF_ANTIGO):]


def etapa_pdf(db: Session, storage: Any, aplicar: bool) -> dict:
    """Copia pdf-espelho/ para PDF/, aponta o banco para PDF/ e apaga o antigo."""
    antigos = list(listar_objetos(storage, PREFIXO_PDF_ANTIGO))
    destino = {obj["Key"]: obj["Size"] for obj in listar_objetos(storage, PREFIXO_PDF_NOVO)}
    a_copiar = [obj for obj in antigos if destino.get(_nova_chave_pdf(obj["Key"])) != obj["Size"]]

    def copiar(obj: dict) -> str:
        nova = _nova_chave_pdf(obj["Key"])
        storage.client.copy_object(
            Bucket=storage.bucket,
            Key=nova,
            CopySource={"Bucket": storage.bucket, "Key": obj["Key"]},
            MetadataDirective="COPY",
        )
        return nova

    copiados = 0
    if aplicar and a_copiar:
        with ThreadPoolExecutor(max_workers=COPIAS_PARALELAS) as pool:
            for nova in pool.map(copiar, a_copiar):
                destino[nova] = -1  # existe; tamanho conferido abaixo
                copiados += 1
        destino = {obj["Key"]: obj["Size"] for obj in listar_objetos(storage, PREFIXO_PDF_NOVO)}

    # So aponta o banco (e so apaga) o que ja tem copia identica em PDF/.
    mapa = {
        obj["Key"]: _nova_chave_pdf(obj["Key"])
        for obj in antigos
        if destino.get(_nova_chave_pdf(obj["Key"])) == obj["Size"] or not aplicar
    }
    resultado = {
        "objetos": len(antigos),
        "bytes": _bytes(antigos),
        "copiados": copiados if aplicar else len(a_copiar),
        "notas_repontadas": _repontar(db, Nota, Nota.pdf_espelho_storage_key, mapa, PREFIXO_PDF_ANTIGO, aplicar),
        "arquivos_repontados": _repontar(db, Arquivo, Arquivo.storage_key, mapa, PREFIXO_PDF_ANTIGO, aplicar),
    }
    resultado["sem_copia"] = len(antigos) - len(mapa)
    resultado["apagar"] = _apagar_se_livre(db, storage, list(mapa), aplicar)
    return resultado


def etapa_testes(db: Session, storage: Any, aplicar: bool) -> dict:
    objetos = [obj for prefixo in PREFIXOS_TESTE for obj in listar_objetos(storage, prefixo)]
    resultado = {"objetos": len(objetos), "bytes_liberados": _bytes(objetos)}
    resultado["apagar"] = _apagar_se_livre(db, storage, [obj["Key"] for obj in objetos], aplicar)
    return resultado


FUNCOES = {
    "duplicados": etapa_duplicados,
    "pdf_oficial": etapa_pdf_oficial,
    "pdf": etapa_pdf,
    "testes": etapa_testes,
}


def executar(etapas: Iterable[str] = ETAPAS, aplicar: bool = False, storage: Any = None) -> dict:
    init_db()
    if storage is None:
        from backend.app.scripts.r2_common import build_r2_storage

        storage = build_r2_storage()
    relatorio: dict[str, Any] = {"modo": "aplicacao" if aplicar else "simulacao", "bucket": storage.bucket}
    with SessionLocal() as db:
        for etapa in ETAPAS:
            if etapa in etapas:
                relatorio[etapa] = FUNCOES[etapa](db, storage, aplicar)
                print(etapa, json.dumps(relatorio[etapa], ensure_ascii=False), flush=True)
    return relatorio


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--aplicar", action="store_true", help="Executa de verdade (sem isso so simula).")
    parser.add_argument("--etapas", default=",".join(ETAPAS), help=f"Lista separada por virgula: {', '.join(ETAPAS)}.")
    parser.add_argument("--relatorio", default="", help="Grava o relatorio JSON neste caminho.")
    args = parser.parse_args()
    etapas = [e.strip() for e in args.etapas.split(",") if e.strip()]
    desconhecidas = [e for e in etapas if e not in ETAPAS]
    if desconhecidas:
        parser.error(f"Etapas desconhecidas: {desconhecidas}")
    relatorio = executar(etapas, aplicar=args.aplicar)
    if args.relatorio:
        with open(args.relatorio, "w", encoding="utf-8") as saida:
            json.dump(relatorio, saida, ensure_ascii=False, indent=2)
    if not args.aplicar:
        print("Simulacao: nada foi alterado. Rode com --aplicar para executar.")


if __name__ == "__main__":
    main()
