"""
JADX MCP Server - Configuration Module

This module manages server configuration, HTTP client setup, and communication
with the JADX Java plugin. Handles connection management, error handling,
and request/response processing.

Author: Jafar Pathan (zinja-coder@github)
License: See LICENSE file
"""

import logging
import httpx
import json
import sys
import time
from typing import Union, Dict, Any

# Default Configuration
JADX_HOST = "127.0.0.1"
JADX_PORT = 8650
JADX_HTTP_BASE = f"http://{JADX_HOST}:{JADX_PORT}"

# HTTP read timeouts (seconds) for plugin communication
JADX_DEFAULT_TIMEOUT = 60.0
JADX_SEARCH_TIMEOUT = 3600.0
# Only asks whether the plugin is there, so a hung one must not hold up startup.
JADX_HEALTH_TIMEOUT = 3.0

# Logging Setup
logger = logging.getLogger("jadx-mcp-server")
if not logger.handlers:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
    logger.addHandler(handler)
logger.setLevel(logging.ERROR)
logger.propagate = False


def _rebuild_jadx_http_base():
    """Rebuild the base URL used for all requests to the JADX plugin."""
    global JADX_HTTP_BASE
    host = f"[{JADX_HOST}]" if ":" in JADX_HOST and not JADX_HOST.startswith("[") else JADX_HOST
    JADX_HTTP_BASE = f"http://{host}:{JADX_PORT}"


def set_jadx_host(host: str):
    """
    Updates the JADX plugin host.

    Args:
        host: Hostname or IP where JADX AI MCP plugin is reachable

    Side Effects:
        Updates global JADX_HOST and JADX_HTTP_BASE configuration
    """
    global JADX_HOST
    JADX_HOST = host
    _rebuild_jadx_http_base()


def set_jadx_port(port: int):
    """
    Updates the JADX plugin port.

    Args:
        port: TCP port number where JADX AI MCP plugin is listening

    Side Effects:
        Updates global JADX_PORT and JADX_HTTP_BASE configuration
    """
    global JADX_PORT
    JADX_PORT = port
    _rebuild_jadx_http_base()


def health_ping() -> Union[str, Dict[str, Any]]:
    """
    Checks if the JADX Java plugin is reachable.

    Returns:
        Union[str, Dict[str, Any]]: Success message or error dictionary

    Note:
        Performs a synchronous HTTP health check that gives up after JADX_HEALTH_TIMEOUT
    """
    try:
        with httpx.Client(trust_env=False) as client:
            resp = client.get(f"{JADX_HTTP_BASE}/health", timeout=JADX_HEALTH_TIMEOUT)
            resp.raise_for_status()
            return resp.text
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        return {"error": str(e)}


def plugin_reachable() -> bool:
    """Whether the JADX-GUI plugin answers right now."""
    try:
        with httpx.Client(trust_env=False) as client:
            return client.get(f"{JADX_HTTP_BASE}/health", timeout=JADX_HEALTH_TIMEOUT).is_success
    except (httpx.HTTPError, httpx.InvalidURL):
        return False


# Plugin 6.5.0 keeps decompiled source in a cache of its own and does not drop it when
# something is renamed, so a class read before a rename would show the old names for good.
# JADX-GUI also applies renames in the background: source read during the first seconds can
# be old and is cached again, so the cache is dropped before every request in that time and
# once more after it.
RENAME_SETTLE_SECONDS = 30.0
_renamed_at = None


async def _drop_stale_source(client: httpx.AsyncClient) -> None:
    global _renamed_at
    renamed_at = _renamed_at
    if renamed_at is None:
        return
    try:
        resp = await client.post(f"{JADX_HTTP_BASE}/cache-clear", timeout=30)
        resp.raise_for_status()
    except httpx.HTTPError as e:
        logger.error(f"Could not clear the plugin's source cache after a rename: {e}")
        return
    if time.monotonic() - renamed_at > RENAME_SETTLE_SECONDS and _renamed_at == renamed_at:
        _renamed_at = None


def _record_gui_request(endpoint: str, post: bool = False) -> None:
    """Update the jadx_mode report when the live JADX-GUI plugin served a call."""
    try:
        from src.server import headless
        action = f"POST '{endpoint}'" if post else f"served '{endpoint}'"
        headless.record_mode("gui", f"{action} from the JADX-GUI plugin")
    except Exception:
        pass


async def get_from_jadx(
    endpoint: str,
    params: Dict[str, Any] = None,
    timeout: float = JADX_DEFAULT_TIMEOUT,
) -> Union[str, Dict[str, Any]]:
    """
    Generic async helper to request data from the JADX plugin.

    Args:
        endpoint: API endpoint path (e.g., "class-source", "manifest")
        params: Query parameters dictionary for the request

    Returns:
        Union[str, Dict[str, Any]]: Parsed JSON response or error dictionary

    Raises:
        Returns error dict on HTTP failures or connection issues

    Note:
        Automatically handles JSON parsing with fallback to text response
    """
    global _renamed_at
    params = params or {}
    url = f"{JADX_HTTP_BASE}/{endpoint.lstrip('/')}"
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            if endpoint.startswith("rename-"):
                _renamed_at = time.monotonic()  # even a failed or timed out one may apply
            else:
                await _drop_stale_source(client)
            resp = await client.get(url, params=params, timeout=timeout)
            resp.raise_for_status()

            _record_gui_request(endpoint)
            # Try to parse JSON, fallback to text if not valid JSON
            try:
                return resp.json()
            except json.JSONDecodeError:
                return {"response": resp.text}

    except httpx.HTTPStatusError as e:
        error_msg = f"HTTP error {e.response.status_code}: {e.response.text}"
        logger.error(error_msg)
        return {"error": error_msg}

    except (httpx.ConnectError, httpx.ConnectTimeout):
        # JADX-GUI plugin unreachable — fall back to the headless backend
        # (jadx CLI decompile served from disk) when it is configured.
        try:
            from src.server import headless
            return await headless.handle_get(endpoint, params)
        except Exception as e:  # noqa: BLE001 — never crash the tool on fallback
            error_msg = (
                f"Cannot connect to JADX plugin at {JADX_HTTP_BASE} and the "
                f"headless fallback failed: {type(e).__name__}: {str(e)}"
            )
            logger.error(error_msg)
            return {"error": error_msg}

    except httpx.TimeoutException:
        error_msg = (
            f"Request to JADX plugin timed out after {timeout}s for endpoint '{endpoint}'. "
            "The operation may still be running in JADX-GUI. "
            "For large APKs, code-level searches can take several minutes."
        )
        logger.error(error_msg)
        return {"error": error_msg}

    except Exception as e:
        error_msg = f"Unexpected error communicating with JADX plugin: {type(e).__name__}: {str(e)}"
        logger.error(error_msg)
        return {"error": error_msg}


async def post_to_jadx(endpoint: str, params: Dict[str, Any] = None) -> Union[str, Dict[str, Any]]:
    """
    Generic async helper to POST to the JADX plugin (for mutating operations like cache-clear).
    """
    params = params or {}
    url = f"{JADX_HTTP_BASE}/{endpoint.lstrip('/')}"
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            resp = await client.post(url, params=params, timeout=30)
            resp.raise_for_status()
            _record_gui_request(endpoint, post=True)
            try:
                return resp.json()
            except json.JSONDecodeError:
                return {"response": resp.text}
    except httpx.HTTPStatusError as e:
        return {"error": f"HTTP error {e.response.status_code}: {e.response.text}"}
    except (httpx.ConnectError, httpx.ConnectTimeout):
        # Headless fallback for POSTs too (only cache-clear is meaningful
        # headless; everything else returns a gui_required error)
        try:
            from src.server import headless
            return await headless.handle_post(endpoint, params)
        except Exception as e:  # noqa: BLE001
            return {"error": f"Cannot connect to JADX plugin and headless fallback failed: {e}"}
    except httpx.TimeoutException:
        return {
            "error": (
                f"POST to JADX plugin timed out after 30s for endpoint '{endpoint}'. "
                f"Target: {JADX_HTTP_BASE}"
            )
        }
    except Exception as e:
        return {"error": f"POST to {endpoint} failed: {type(e).__name__}: {str(e)}"}


async def get_search_progress() -> Dict[str, Any]:
    """
    Poll the JADX plugin for current search progress.

    Returns:
        Dict with keys: state, scanned, total, matches, search_id, operation_type,
        elapsed_ms.  When state is "failed", also includes "error".
        Returns {"state": "unknown"} on connection failure.
    """
    url = f"{JADX_HTTP_BASE}/search-progress"
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            resp = await client.get(url, timeout=5)
            resp.raise_for_status()
            return resp.json()
    except Exception:
        return {"state": "unknown"}
