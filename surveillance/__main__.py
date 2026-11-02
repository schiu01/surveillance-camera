import logging

from surveillance.config import Settings
from surveillance.cleanup import cleanup_for_disk_space
from surveillance.database import EventDatabase
from surveillance.logging_config import configure_logging

settings = Settings.from_env()
configure_logging(settings.storage_dir)
logger = logging.getLogger(__name__)
database = EventDatabase(settings.database_path)
cleanup_for_disk_space(settings.storage_dir, database)
