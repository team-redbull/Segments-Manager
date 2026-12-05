"""
Error Handling Utilities and Resilience Patterns

Provides robust error handling for database calls,
network failures, and other edge cases.
"""

import logging
import asyncio
from typing import Callable
from functools import wraps
from fastapi import HTTPException

logger = logging.getLogger(__name__)


class NetworkTimeoutError(Exception):
    """Custom exception for network timeouts"""
    pass


def retry_on_network_error(max_retries: int = 3, delay: float = 1.0, backoff: float = 2.0):
    """Decorator to retry function on network errors with exponential backoff."""
    def decorator(func: Callable):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            current_delay = delay
            last_exception = None

            for attempt in range(max_retries + 1):
                try:
                    return await func(*args, **kwargs)

                except (ConnectionError, TimeoutError, OSError, NetworkTimeoutError) as e:
                    last_exception = e

                    if attempt < max_retries:
                        logger.warning(
                            f"Network error in {func.__name__} (attempt {attempt + 1}/{max_retries}): {e}. "
                            f"Retrying in {current_delay:.1f}s..."
                        )
                        await asyncio.sleep(current_delay)
                        current_delay *= backoff
                    else:
                        logger.error(
                            f"Network error in {func.__name__} failed after {max_retries} retries: {e}"
                        )

                except HTTPException:
                    raise

                except Exception as e:
                    logger.error(f"Non-retryable error in {func.__name__}: {e}")
                    raise

            raise NetworkTimeoutError(
                f"Operation failed after {max_retries} retries: {str(last_exception)}"
            )

        return wrapper
    return decorator


def handle_db_errors(func: Callable):
    """Decorator to handle database errors and convert them to appropriate HTTP exceptions."""
    @wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)

        except (ConnectionError, TimeoutError, OSError, NetworkTimeoutError) as e:
            logger.error(f"Network error in {func.__name__}: {e}")
            raise HTTPException(
                status_code=503,
                detail="Unable to connect to database. Please check network connectivity."
            )

        except HTTPException:
            raise

        except Exception as e:
            logger.error(f"Unexpected error in {func.__name__}: {e}", exc_info=True)
            raise HTTPException(
                status_code=500,
                detail=f"Internal server error: {str(e)}"
            )

    return wrapper


def db_operation(operation_name: str, threshold_ms: int = 1000, max_retries: int = 3):
    """Combined decorator for database operations: error handling + retry + timing."""
    from .logging_decorators import log_operation_timing

    def decorator(func: Callable) -> Callable:
        decorated_func = log_operation_timing(operation_name, threshold_ms=threshold_ms)(func)
        decorated_func = retry_on_network_error(max_retries=max_retries)(decorated_func)
        decorated_func = handle_db_errors(decorated_func)
        return decorated_func

    return decorator
