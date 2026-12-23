"""
JADX MCP Server - Android Resource Analysis Tools

This module provides MCP tools for analyzing Android application resources
including the AndroidManifest.xml, strings, and resource files.

Author: Jafar Pathan (zinja-coder@github)
License: See LICENSE file
"""

from src.server.config import get_from_jadx
from src.PaginationUtils import PaginationUtils
import xml.etree.ElementTree as ET
from typing import List, Optional


_ANDROID = "{http://schemas.android.com/apk/res/android}"


def _exported(element: ET.Element, target_sdk: int) -> Optional[bool]:
    """Whether other apps can reach a component; None when a resource decides it."""
    value = element.get(f"{_ANDROID}exported", "").strip().lower()
    if value in ("true", "false"):
        return value == "true"
    if value:
        return None
    if element.tag == "provider":
        return target_sdk < 17      # the default changed in Android 4.2
    return element.find("intent-filter") is not None


def _target_sdk(root: ET.Element) -> int:
    """targetSdkVersion, by Android's rules: it defaults to the minimum, and that to 1."""
    uses_sdk = root.find("uses-sdk")
    for name in ("targetSdkVersion", "minSdkVersion"):
        value = uses_sdk.get(_ANDROID + name) if uses_sdk is not None else None
        if value:
            return int(value) if value.isdigit() else 10_000    # a preview's code name
    return 1


async def get_android_manifest() -> dict:
    """
    Retrieve and return the AndroidManifest.xml content.

    Returns:
        dict: Parsed AndroidManifest.xml with permissions, activities, and metadata

    MCP Tool: get_android_manifest
    Description: Extracts app configuration, permissions, and component declarations
    """
    return await get_from_jadx("manifest")


async def get_manifest_component(component_type: str, only_exported: bool = False) -> dict:
    """
    Retrieve specified component data from AndroidManifest.xml, support filter exported components.
    Support standard Android components: activity, provider, service, receiver.

    Args:
        component_type: Exact type of component to fetch (activity/provider/service/receiver)
        only_exported: Whether to return only exported components, default False

    Returns:
        dict: All data for the specified component type in manifest

    MCP Tool: get_manifest_component
    Description: Extracts specific component data (activity/provider/service/receiver) from AndroidManifest.xml
    """
    supported_types = ["activity", "provider", "receiver", "service"]
    if component_type not in supported_types:
        return {
            "error": f"Unsupported component type: {component_type}, exact match required",
            "supported_types": supported_types
        }

    manifest_data = await get_android_manifest()
    if manifest_data.get("error"):
        return manifest_data
    manifest_xml = manifest_data.get("content", "")
    if not manifest_xml:
        return {"error": "AndroidManifest.xml content is empty, no data to parse"}

    try:
        ET.register_namespace("android", "http://schemas.android.com/apk/res/android")
        root = ET.fromstring(manifest_xml)
        target_sdk = _target_sdk(root)
        component_xml_list: List[str] = []
        unresolved = 0
        tags = [component_type] + (["activity-alias"] if component_type == "activity" else [])
        for tag in tags:
            for element in root.iter(tag):
                exported = _exported(element, target_sdk)
                if only_exported and exported is False:
                    continue
                unresolved += exported is None
                xml = ET.tostring(element, encoding="unicode", short_empty_elements=True)
                component_xml_list.append(
                    xml.replace('xmlns:android="http://schemas.android.com/apk/res/android"', ''))
        result = {
            "component_type": component_type,
            "only_exported": only_exported,
            "count": len(component_xml_list),
            "components": component_xml_list
        }
        application = root.find("application")
        permission = application.get(f"{_ANDROID}permission") if application is not None else None
        if permission:
            result["application_permission"] = permission
        if only_exported and unresolved:
            result["note"] = (f"{unresolved} of these set 'exported' from a resource; look it up "
                              "to see whether they really are.")
        return result

    except ET.ParseError as e:
        return {"error": f"AndroidManifest.xml parse failed: {str(e)}"}
    except Exception as e:
        return {"error": f"Unexpected error when fetching component: {str(e)}"}


async def get_strings(offset: int = 0, count: int = 0) -> dict:
    """
    Retrieve contents of strings.xml files that exist in application.

    Args:
        offset: Starting index for pagination (default: 0)
        count: Number of strings to return (0 = all, default: 0)

    Returns:
        dict: Paginated string resources from all strings.xml files

    MCP Tool: get_strings
    Description: Extracts localized string resources for analysis
    """
    return await PaginationUtils.get_paginated_data(
        endpoint="strings",
        offset=offset,
        count=count,
        data_extractor=lambda parsed: parsed.get("strings", []),
        fetch_function=get_from_jadx
    )


async def get_all_resource_file_names(offset: int = 0, count: int = 0) -> dict:
    """
    Retrieve all resource files names that exist in application.

    Args:
        offset: Starting index for pagination (default: 0)
        count: Number of filenames to return (0 = all, default: 0)

    Returns:
        dict: Paginated list of all resource file paths in the APK

    MCP Tool: get_all_resource_file_names
    Description: Enumerates all resource files (layouts, drawables, etc.)
    """
    return await PaginationUtils.get_paginated_data(
        endpoint="list-all-resource-files-names",
        offset=offset,
        count=count,
        data_extractor=lambda parsed: parsed.get("files", []),
        fetch_function=get_from_jadx
    )


async def get_resource_file(resource_name: str) -> dict:
    """
    Retrieve resource file content.

    Args:
        resource_name: Path to the resource file (e.g., res/layout/activity_main.xml)

    Returns:
        dict: Contents of the specified resource file

    MCP Tool: get_resource_file
    Description: Fetches content of any resource file by path
    """
    return await get_from_jadx("get-resource-file", {"file_name": resource_name})
