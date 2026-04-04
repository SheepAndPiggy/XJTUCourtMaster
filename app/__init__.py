from app.config.logging_config import setup_logging
import logging

setup_logging(level="INFO")

def logger_set_up(name):
    logger = logging.getLogger(name)
    return logger

base_logger = logger_set_up(__name__)
base_logger.info("🚀XJTUCourtMaster启动！")