import argparse
import sys
from pathlib import Path


def build_parser():
    parser = argparse.ArgumentParser(
        description="YouTube Transcriber",
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="URLs do YouTube ou caminhos locais para processar.",
    )
    parser.add_argument(
        "--url",
        action="append",
        dest="url_options",
        default=[],
        help="URL do YouTube para processar. Pode ser usado mais de uma vez.",
    )
    parser.add_argument(
        "--urls",
        dest="urls_file",
        help="Arquivo .txt com uma URL por linha.",
    )
    window = parser.add_mutually_exclusive_group()
    window.add_argument(
        "--qt", action="store_true",
        help="Abrir a interface em Qt. É o padrão; com a opção, a falta do PySide6 é um erro.",
    )
    window.add_argument(
        "--antiga", action="store_true", help="Abrir a interface anterior, em Tkinter, com os mesmos dados.",
    )
    return parser


def collect_urls(args):
    urls = []
    urls.extend(args.urls)
    urls.extend(args.url_options)

    if args.urls_file:
        urls_path = Path(args.urls_file).expanduser()
        with urls_path.open("r", encoding="utf-8") as handle:
            urls.extend(
                line.strip()
                for line in handle
                if line.strip() and not line.lstrip().startswith("#")
            )

    return urls


def run_cli(urls):
    """Process URLs via application layer (create job + wait)."""
    from database import init_database
    from app.jobs import create_job, wait_job
    from pathlib import Path as P

    init_database()
    exit_code = 0
    for raw in urls:
        raw = str(raw).strip()
        if not raw:
            continue
        is_local = P(raw).expanduser().exists() and not raw.startswith("http")
        if is_local:
            jid = create_job(path=raw, auto_start=True)
        else:
            jid = create_job(url=raw, auto_start=True)
        print(f"job {jid} …")
        job = wait_job(jid)
        print(f"  → {job.status}" + (f" ({job.error_message})" if job.error_message else ""))
        if job.status != "done":
            exit_code = 1
    return exit_code


def _validate_qt_data():
    """A consulta de prontidão sozinha permite ler um esquema sem permissão de escrita."""
    from contextlib import closing
    from config import Config
    from database import _connect, _ReadOnlyGuardConnection, SchemaReadOnlyError, ensure_database_ready

    Config()
    with closing(_connect()) as connection:
        if isinstance(connection, _ReadOnlyGuardConnection):
            raise SchemaReadOnlyError(connection._ro_message)
    ensure_database_ready()


def main():
    from config import DataMigrationRequiredError
    from database import MigrationBlockedError, SchemaReadOnlyError

    parser = build_parser()
    args = parser.parse_args()
    if (args.qt or args.antiga) and (args.urls or args.url_options or args.urls_file):
        parser.error("--qt e --antiga não aceitam entradas da linha de comando.")
    urls = collect_urls(args)

    try:
        if urls:
            return run_cli(urls)

        if not args.antiga:
            try:
                from gui_qt.window import run as run_qt
            except ImportError as exc:
                if not (exc.name or "").startswith(("PySide6", "shiboken6")):
                    raise
                run_qt = None
                print(
                    "PySide6 indisponível. Instale com python -m pip install -r requirements.txt."
                    + ("" if args.qt else " Abrindo a interface anterior."),
                    file=sys.stderr,
                )
                if args.qt:
                    return 2
            if run_qt:
                return run_qt(_validate_qt_data, {
                    DataMigrationRequiredError: "Preparação de dados necessária",
                    MigrationBlockedError: "Migração do banco bloqueada",
                    SchemaReadOnlyError: "Banco em modo somente leitura",
                })

        from gui.app import run

        run()
        return 0
    except (DataMigrationRequiredError, SchemaReadOnlyError, MigrationBlockedError) as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
