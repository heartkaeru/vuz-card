import uvicorn
import argparse
import os
import logging
from pathlib import Path
import sys
import tempfile
from dotenv import load_dotenv
from logging_config import configure_logging


def prepare_windows_ca_bundle():
    """Keep default trust roots readable by libcurl when the venv path is Unicode."""
    if sys.platform != "win32" or any(os.environ.get(key) for key in (
        "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE",
    )):
        return None
    import certifi

    source = Path(certifi.where())
    if str(source).isascii():
        return None
    directory = None
    try:
        directory = tempfile.TemporaryDirectory(prefix="vuz-card-ca-")
        target = Path(directory.name) / "cacert.pem"
        if not str(target).isascii():
            raise OSError("Temporary certificate path is not ASCII")
        target.write_bytes(source.read_bytes())
    except OSError:
        if directory is not None:
            directory.cleanup()
        logging.getLogger(__name__).warning(
            "Не удалось подготовить путь сертификатов для загрузчика страниц. "
            "Укажите CURL_CA_BUNDLE с путём без кириллицы."
        )
        return None
    os.environ["CURL_CA_BUNDLE"] = str(target)
    return directory


if __name__ == "__main__":
    backend_dir = Path(__file__).resolve().parent
    os.chdir(backend_dir)
    sys.path.insert(0, str(backend_dir))
    load_dotenv(backend_dir.parent / ".env", override=False)
    load_dotenv(backend_dir / ".env", override=False)
    configure_logging()
    # Keep the temporary directory alive for the lifetime of the backend process.
    ca_bundle_directory = prepare_windows_ca_bundle()
    options = argparse.ArgumentParser(description="Сервер приложения и сборщика данных")
    options.add_argument("--db", type=Path, help="Необязательный путь к базе данных")
    args = options.parse_args()
    if args.db:
        os.environ["VUZ_MVP_DB"] = str(args.db.resolve())
    from app.api.v1.ai import get_repository
    get_repository().fail_interrupted_jobs()
    host = os.environ.get("VUZ_HOST", "127.0.0.1")
    port = int(os.environ.get("VUZ_PORT", "8000"))
    print(f"Сервер запущен: http://{host}:{port}", flush=True)
    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        reload=False,
        log_config=None,
        access_log=False,
    )
