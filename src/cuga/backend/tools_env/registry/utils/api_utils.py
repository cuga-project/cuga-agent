import asyncio
import json
import os
import time
from typing import List, Optional

import aiohttp

from cuga.backend.tools_env.registry.utils.types import AppDefinition
from cuga.config import settings
from loguru import logger
from cuga.backend.activity_tracker.tracker import ActivityTracker
from cuga.backend.observability.otel.hooks import trace_headers

tracker = ActivityTracker()


def get_agent_id() -> Optional[str]:
    """
    Get the current agent ID from environment variable.

    Returns:
        Agent ID if set, None otherwise
    """
    return os.environ.get("AGENT_ID")


def get_registry_base_url() -> str:
    """
    Get the base URL for the registry server.

    If registry_host is configured in settings, use it.
    Otherwise, default to http://localhost:{registry_port}

    Returns:
        str: Base URL for the registry server (without trailing slash)
    """
    if hasattr(settings.server_ports, 'registry_host') and settings.server_ports.registry_host:
        registry_host = settings.server_ports.registry_host
        # Remove trailing slash if present
        return registry_host.rstrip('/')
    else:
        return f'http://localhost:{settings.server_ports.registry}'


async def get_apis(app_name: str, agent_id: Optional[str] = None):
    """
    Execute an asynchronous GET request to retrieve APIs from the registry.

    Args:
        app_name: Name of the application
        agent_id: Optional agent ID for database mode (uses AGENT_ID env var if not provided)

    Returns:
        dict: The JSON response data as a Python dictionary

    Raises:
        Exception: If the request fails or the response is not valid JSON
    """
    all_tools = {}

    # Get tools from tracker
    try:
        logger.debug("calling get_apis")
        tools = tracker.get_tools_by_server(app_name)
        if not settings.advanced_features.registry:
            logger.debug("Registry is not enabled, using external tools")
            return tools
        if tools:
            return tools
    except Exception as e:
        logger.warning(e)

    # Get tools from API
    registry_base = get_registry_base_url()
    url = f'{registry_base}/applications/{app_name}/apis?include_response_schema=true'

    # Add agent_id parameter if provided or available from environment
    if agent_id is None:
        agent_id = get_agent_id()
    if agent_id:
        url += f'&agent_id={agent_id}'

    headers = {'accept': 'application/json'}

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers) as response:
                # Check if the request was successful
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"Request failed with status {response.status}: {error_text}")

                # Parse JSON response
                json_data = await response.json()
                if json_data:
                    all_tools.update(json_data)
                return all_tools

    except Exception as e:
        if len(all_tools) > 0:
            logger.warning("registry is not running, using external apps")
            return all_tools
        else:
            logger.error("Error while calling registry to get apps")
            raise e


_CALL_HEADERS = {"accept": "application/json", "Content-Type": "application/json"}
# One call, plus a retry with the user's gateway token, plus one with the personal key.
_MAX_REGISTRY_POSTS = 3


def _registry_ask(status: int, text: str) -> Optional[tuple[str, ...]]:
    """What a 401 from the registry asks for: the user token of an instance, or the personal
    key for one server of an instance. None for any other answer."""
    from cuga.backend.tools_env.registry import mcp_gateway

    if status != 401:
        return None
    try:
        body = json.loads(text)
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    if body.get("error") == mcp_gateway.ERROR_USER_TOKEN_REQUIRED:
        return ("user_token", str(body.get("instance_id") or ""))
    if body.get("error") == mcp_gateway.ERROR_PERSONAL_KEY_REQUIRED:
        server = body.get("server")
        return (
            "personal_key",
            str(body.get("gateway_instance_id") or ""),
            server if isinstance(server, str) else "",
        )
    return None


async def post_registry_call(
    session: aiohttp.ClientSession, url: str, payload: dict, timeout_seconds: float
) -> tuple[int, str]:
    """POST a tool call to the registry; returns (status, body text).

    The registry can answer 401 with what the call still needs; the call is sent again with
    only that, at most three POSTs in all, and never twice for the same need:

    - the signed-in user's token of an MCP gateway instance (a user-mode gateway tool), sent
      as a header for that instance only. A GatewayAccessError (no user, no role) becomes the
      call's error text.
    - the user's personal key for one server of a gateway instance, sent as ``personal_key``
      with the ``personal_key_target`` it was read for, or ``personal_key_absent`` (with the
      same target) when the user has none. The body is never logged.

    ``timeout_seconds`` covers the whole exchange: all POSTs and the lookups between them.
    """
    from cuga.backend.secrets import personal_keys
    from cuga.backend.server.auth import gateway_tokens
    from cuga.backend.tools_env.registry import mcp_gateway

    deadline = time.monotonic() + timeout_seconds
    body = dict(payload)
    headers = trace_headers(_CALL_HEADERS)
    asked: set[tuple[str, ...]] = set()
    for attempt in range(_MAX_REGISTRY_POSTS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError()
        timeout = aiohttp.ClientTimeout(total=remaining)
        async with session.post(url, json=body, headers=headers, timeout=timeout) as response:
            status, text = response.status, await response.text()
        ask = _registry_ask(status, text)
        if ask is None or ask in asked or attempt == _MAX_REGISTRY_POSTS - 1:
            return status, text
        asked.add(ask)
        if ask[0] == "user_token":
            try:
                extra = await gateway_tokens.retry_headers(status, text)
            except gateway_tokens.GatewayAccessError as e:
                return 403, str(e)
            except mcp_gateway.GatewayError as e:  # the IAM cannot be reached or answered badly
                return 502, str(e)
            if not extra:
                return status, text
            headers.update(extra)
            continue
        _kind, instance_id, server = ask
        if not mcp_gateway.valid_instance_id(instance_id) or not server:
            logger.warning("personal keys: the registry named an invalid target; the call is not retried")
            return status, text
        try:
            key = await personal_keys.resolve_for_call(instance_id, server)
        except Exception as e:
            logger.warning(
                "Reading the personal key for gateway instance {} server {} failed: {}",
                instance_id,
                server,
                type(e).__name__,
            )
            return 502, f"Your personal key for {server} could not be read ({type(e).__name__}). Try again."
        for field in ("personal_key", "personal_key_target", "personal_key_absent"):
            body.pop(field, None)
        # The registry uses the answer only while this is still the called tool's target.
        body["personal_key_target"] = {"gateway_instance_id": instance_id, "server": server}
        if key:
            body["personal_key"] = key
        else:
            body["personal_key_absent"] = True
    return status, text


async def get_apps(agent_id: Optional[str] = None) -> List[AppDefinition]:
    """
    Execute an asynchronous GET request to retrieve applications from the registry.

    Args:
        agent_id: Optional agent ID for database mode (uses AGENT_ID env var if not provided)

    Returns:
        List of AppDefinition objects

    Raises:
        Exception: If the request fails or the response is not valid JSON
    """
    logger.debug("Calling get apps")

    registry_base = get_registry_base_url()
    url = f'{registry_base}/applications'

    # Add agent_id parameter if provided or available from environment
    if agent_id is None:
        agent_id = get_agent_id()
    if agent_id:
        url += f'?agent_id={agent_id}'

    headers = {'accept': 'application/json'}
    external_apps = tracker.apps
    if not settings.advanced_features.registry:
        logger.debug("Registry is not enabled, using external apps")
        return external_apps
    logger.debug(f"External apps are {external_apps}")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers) as response:
                logger.debug("Recieved responses")
                # Check if the request was successful
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"Request failed with status {response.status}: {error_text}")

                # Parse JSON response
                json_data = await response.json()
                result = [AppDefinition(**p) for p in json_data]
                for e in external_apps:
                    result.append(e)

                return result
    except Exception as e:
        if len(external_apps) > 0:
            logger.warning("registry is not running, using external apps")
            return external_apps
        else:
            logger.error("Error while calling registry to get apps")
            raise e


async def count_total_tools() -> int:
    """Count total number of tools across all apps.

    Returns:
        Total number of tools available
    """
    try:
        # If registry is not enabled, count tracker tools
        if not settings.advanced_features.registry:
            total_count = 0
            for server_name, tools_list in tracker.tools.items():
                total_count += len(tools_list)
            logger.debug(f"Total tracker tools count: {total_count}")
            return total_count

        # Otherwise, count tools from registry
        apps = await get_apps()
        total_count = 0

        for app in apps:
            try:
                apis = await get_apis(app.name)
                if apis:
                    total_count += len(apis.keys())
            except Exception as e:
                logger.debug(f"Could not count tools for app {app.name}: {e}")
                continue

        logger.debug(f"Total registry tools count: {total_count}")
        return total_count
    except Exception as e:
        logger.warning(f"Error counting total tools: {e}")
        return 0


def read_json_file(file_path):
    """
    Read and parse a JSON file from the specified path.

    Args:
        file_path (str): Path to the JSON file

    Returns:
        dict: The parsed JSON data
    """
    try:
        with open(file_path, 'r') as file:
            data = json.load(file)
        return data
    except FileNotFoundError:
        print(f"Error: File not found at {file_path}")
    except json.JSONDecodeError:
        print(f"Error: Invalid JSON format in {file_path}")
    except Exception as e:
        print(f"Error reading file: {e}")
