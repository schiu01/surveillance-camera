import logging
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path


def configure_logging(storage_dir: Path) -> Path:
    log_dir = storage_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = (log_dir / "surveillance.log").resolve()

    root_logger = logging.getLogger()
    if root_logger.level > logging.INFO:
        root_logger.setLevel(logging.INFO)

    if not any(
        getattr(handler, "baseFilename", None) == str(log_path)
        for handler in root_logger.handlers
    ):
        handler = TimedRotatingFileHandler(
            log_path,
            when="midnight",
            interval=1,
            backupCount=6,
            encoding="utf-8",
            utc=False,
            delay=True,
        )
        handler.setLevel(logging.INFO)
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        root_logger.addHandler(handler)

    return log_path
