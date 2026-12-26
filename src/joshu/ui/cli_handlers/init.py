"""Initialization helpers for CLI."""

import logging

from joshu.core.config import get_config_manager

logger = logging.getLogger(__name__)


def initialize_context(with_context: bool = False) -> tuple:
    """
    Initialize configuration and environment credentials for CLI commands.

    Args:
        with_context: Deprecated no-op parameter retained for caller compatibility.

    Returns:
        tuple: (config_manager, None, current_model)
    """
    del with_context
    from joshu.core.credentials import load_environment

    load_environment()  # the project's .env, then /login keys

    config_manager = get_config_manager()
    current_model = config_manager.get("model")

    return config_manager, None, current_model


def setup_logging(verbose: bool = False) -> None:
    """Setup logging based on verbose mode."""
    if verbose:
        logging.getLogger().setLevel(logging.DEBUG)
        logging.getLogger("joshu").setLevel(logging.DEBUG)
        logger.setLevel(logging.DEBUG)
    else:
        logging.getLogger().setLevel(logging.WARNING)
        logging.getLogger("joshu").setLevel(logging.WARNING)
        logger.setLevel(logging.WARNING)

    # Reduce logging from specific modules
    logging.getLogger("httpx").setLevel(logging.WARNING)
