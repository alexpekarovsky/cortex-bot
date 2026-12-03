"""
XSOAR Playbook API Tools

Direct REST API tools for managing playbooks (get, insert, delete).
These use the REST API instead of the SDK for better performance and simplicity.
"""

import asyncio
import base64
import io
import json
import logging
import os
import zipfile
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import urlsplit

from fastmcp import Context
from pydantic import Field

from pkg.util import create_response
from usecase.base_module import BaseModule
from usecase.fetcher import get_fetcher

logger = logging.getLogger(__name__)


def _read_playbook_zip(path):
    limit = 16 * 1024 * 1024
    if path.suffix.lower() != ".zip" or not path.is_file():
        raise ValueError("Expected a ZIP file")
    with path.open("rb") as source:
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("ZIP exceeds size limit")
    # Rebuild the archive so only the checked files are sent to the tenant.
    result = io.BytesIO()
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive, zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as clean:
            entries = [entry for entry in archive.infolist() if not entry.is_dir()]
            if not entries or sum(entry.file_size for entry in entries) > limit:
                raise ValueError("ZIP is empty or exceeds size limit")
            names = set()
            for entry in entries:
                name = entry.filename
                parts = name.split("/")
                if (any(part in ("", ".", "..") for part in parts) or "\\" in name
                        or ":" in name or name in names or not name.lower().endswith((".yaml", ".yml"))):
                    raise ValueError("ZIP contains an unsupported file")
                payload = archive.read(entry)
                if not payload.strip():
                    raise ValueError("ZIP contains empty YAML")
                payload.decode("utf-8")
                names.add(name)
                clean.writestr(name, payload)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as error:
        raise ValueError("Could not read the playbook ZIP") from error
    return result.getvalue()


def _playbook_url(base, operation):
    parts = urlsplit(base)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment):
        raise ValueError("Expected an HTTPS tenant URL without credentials, query or fragment")
    return f"{base.rstrip('/')}/public_api/v1/playbooks/{operation}"


def _parse(data):
    if data is None:
        return None
    if isinstance(data, str):
        return json.loads(data)
    return data


async def get_playbook(
    ctx: Context,
    filter: Annotated[Optional[dict | str], Field(description='Filter object with "field" (name or id) and "value"')] = None
) -> str:
    """
    Get a playbook by filtering based on its name or ID. The playbook's YAML is returned in a ZIP file.

    Use this to:
    - Download existing playbooks for backup
    - Export playbooks for version control
    - Retrieve playbook YAML for modification
    - Get playbook content for analysis

    You must have Instance Administrator permissions to run this endpoint.

    **WARNING:** This tool can return LARGE responses with detailed event data.
    For cases with many events, responses may be very large. Consider filtering
    by specific alert IDs rather than broad criteria to manage response size.

    Args:
        ctx: The FastMCP context.
        filter: Filter object with field ("name" or "id") and value.

    Returns:
        JSON response with playbook YAML content and metadata.
    """
    import requests

    filter = _parse(filter)
    if not filter:
        return create_response(data={"error": "filter is required. Example: {\"field\": \"name\", \"value\": \"My Playbook\"}"}, is_error=True)

    fetcher = await get_fetcher(ctx)

    request_data = {"request_data": {"filter": filter}}

    # Use requests library directly for binary ZIP response
    headers = {
        "Authorization": fetcher.api_key,
        "x-xdr-auth-id": fetcher.api_key_id,
        "Content-Type": "application/json"
    }

    try:
        response = await asyncio.to_thread(
            requests.post, _playbook_url(fetcher.url, "get"), json=request_data,
            headers=headers, verify=True, allow_redirects=False, timeout=30,
        )

        if response.status_code != 200:
            return create_response(
                data={
                    "error": f"API request failed: {response.status_code} - {response.text}",
                    "filter": filter
                },
                is_error=True
            )

        # Response is binary ZIP file
        zip_content = response.content
        zip_buffer = io.BytesIO(zip_content)

        with zipfile.ZipFile(zip_buffer, 'r') as zip_file:
            # List files in ZIP
            file_list = zip_file.namelist()

            if not file_list:
                return create_response(
                    data={"error": "ZIP file is empty"},
                    is_error=True
                )

            # Find the YAML file (not metadata.json)
            yaml_files = [f for f in file_list if f.endswith(('.yml', '.yaml'))]
            yaml_filename = yaml_files[0] if yaml_files else file_list[0]
            yaml_content = zip_file.read(yaml_filename).decode('utf-8')

            return create_response(data={
                "playbook_name": filter.get("value"),
                "filter_field": filter.get("field"),
                "yaml_filename": yaml_filename,
                "yaml_content": yaml_content,
                "file_list": file_list,
                "size_bytes": len(zip_content),
                "success": True
            })

    except zipfile.BadZipFile:
        return create_response(
            data={
                "error": "Response is not a valid ZIP file",
                "filter": filter,
                "response_size": len(response.content)
            },
            is_error=True
        )
    except Exception as e:
        return create_response(
            data={
                "error": f"Failed to process playbook: {str(e)}",
                "filter": filter
            },
            is_error=True
        )


async def insert_playbook(
    ctx: Context,
    file: Annotated[str, Field(description="Path to ZIP file containing playbook YAML")]
) -> str:
    """
    Add or update a playbook by uploading the YAML in a ZIP file.

    Use this to:
    - Upload new playbooks to XSIAM
    - Update existing playbooks
    - Deploy playbooks from development to production
    - Restore playbooks from backup

    You must have Instance Administrator permissions to run this endpoint.

    **IMPORTANT - File Format:**
    - The playbook YAML must be inside a ZIP file
    - The ZIP file should contain the playbook YAML file
    - File name format: {PlaybookID}.yml (e.g., My_Playbook.yml)

    **Workflow:**
    1. Create or modify playbook YAML file
    2. Zip the YAML file: `zip playbook.zip My_Playbook.yml`
    3. Use this tool to upload the ZIP file
    4. Check response for success or errors

    **Note:** This tool uploads via multipart/form-data. The file parameter
    should be the path to the ZIP file on the local filesystem.

    Args:
        ctx: The FastMCP context.
        file: Path to ZIP file containing the playbook YAML.

    Returns:
        JSON response with upload status and any errors.
    """
    import requests

    try:
        resolved = Path(file).resolve()
        allowed_bases = [Path.home().resolve(), Path("/tmp").resolve()]
        if not any(base in resolved.parents for base in allowed_bases):
            raise ValueError("File outside allowed directories")
        zip_data = _read_playbook_zip(resolved)
    except (OSError, ValueError):
        return create_response(
            data={"error": "Choose a ZIP under your home directory or /tmp containing only playbook YAML files, up to 16 MiB"},
            is_error=True,
        )

    fetcher = await get_fetcher(ctx)
    try:
        response = await asyncio.to_thread(
            requests.post, _playbook_url(fetcher.url, "insert"),
            files={"file": ("playbook.zip", zip_data, "application/zip")},
            headers={"Authorization": fetcher.api_key, "x-xdr-auth-id": fetcher.api_key_id},
            verify=True, allow_redirects=False, timeout=60,
        )
    except (ValueError, requests.RequestException):
        return create_response(data={"error": "Could not upload the playbook to the HTTPS tenant"}, is_error=True)

    if response.status_code != 200:
        return create_response(data={"error": f"Upload failed: HTTP {response.status_code}"}, is_error=True)
    try:
        result = response.json()
    except ValueError:
        result = response.text

    if isinstance(result, str) and result.strip().lower() == "success":
        return create_response(data={"success": True, "message": "Playbook uploaded successfully"})
    if not isinstance(result, dict) or not isinstance(result.get("objects", {}), dict):
        return create_response(data={"error": "Unexpected upload response"}, is_error=True)

    failures = result.get("objects", {}).get("failures_items", [])
    if failures:
        return create_response(
            data={"success": False, "objects_count": result.get("objects_count"),
                  "failures": failures, "error": "Some playbooks failed to upload"},
            is_error=True,
        )
    return create_response(data={"success": True, "objects_count": result.get("objects_count")})


async def delete_playbook(
    ctx: Context,
    filter: Annotated[Optional[dict | str], Field(description='Filter object with "field" (name or id) and "value"')] = None,
    confirm_destructive_action: Annotated[bool, Field(
        description="REQUIRED: Must be True. Permanently deletes a playbook."
    )] = False,
) -> str:
    """DESTRUCTIVE: Delete a playbook by filtering based on its name or ID. Not reversible.

    Use this to:
    - Remove obsolete playbooks
    - Clean up test playbooks
    - Manage playbook inventory

    You must have Instance Administrator permissions to run this endpoint.
    Consider using get_playbook to download a backup first.

    Args:
        ctx: The FastMCP context.
        filter: Filter object with field ("name" or "id") and value.

    Returns:
        JSON response with deletion status.
    """
    if not confirm_destructive_action:
        return create_response(
            data={
                "error": "Destructive action not confirmed",
                "message": "This permanently deletes a playbook. "
                           "Set confirm_destructive_action=True to proceed.",
                "risk_level": "HIGH",
                "reversible": False
            },
            is_error=True
        )
    filter = _parse(filter)
    if not filter:
        return create_response(data={"error": "filter is required. Example: {\"field\": \"name\", \"value\": \"My Playbook\"}"}, is_error=True)

    fetcher = await get_fetcher(ctx)

    request_data = {"request_data": {"filter": filter}}

    response = await fetcher.send_request(
        path="/public_api/v1/playbooks/delete",
        method="POST",
        data=request_data
    )

    return create_response(data={
        "success": True,
        "filter": filter,
        "message": f"Playbook deleted successfully",
        "response": response
    })


class PlaybookAPIModule(BaseModule):
    """
    MCP module for managing XSOAR playbooks via REST API.

    Provides tools to:
    - Download playbooks (get)
    - Upload/update playbooks (insert)
    - Delete playbooks (delete)

    Uses REST API directly (preferred over SDK for playbook operations).
    """

    def register_tools(self):
        self._add_tool(get_playbook)
        self._add_tool(insert_playbook)
        self._add_tool(delete_playbook)

    def register_resources(self):
        """Playbook API module doesn't register resources."""
        pass
