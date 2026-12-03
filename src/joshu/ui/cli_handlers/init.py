"""Initialization helpers for CLI."""

import logging

from joshu.core.config import get_config_manager

logger = logging.getLogger(__name__)


def initialize_context(with_context: bool = True) -> tuple:
    """
    Initialize configuration and (optionally) context provider.

    Args:
        with_context: When False, skip constructing ContextProvider and
            querying detailed system info (used by CLI subcommands that don't
            need conversation context).

    Returns:
        tuple: (config_manager, context_provider, current_model)
    """
    from joshu.core.credentials import load_environment

    load_environment()  # the project's .env, then /login keys

    config_manager = get_config_manager()
    current_model = config_manager.get("model")

    context_provider = None
    if with_context:
        from joshu.core.context_provider import ContextProvider
        from joshu.tools.system_info import get_detailed_system_info

        context_provider = ContextProvider()
        system_info = get_detailed_system_info()
        context_provider.set_system_info(system_info)

    return config_manager, context_provider, current_model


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
