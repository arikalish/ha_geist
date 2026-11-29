"""HTTP API client for ha_geist that fetches and parses data.xml."""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import aiohttp
import async_timeout
from defusedxml.ElementTree import fromstring
from homeassistant.util import slugify

from .const import LOGGER
from .exceptions import (
    IntegrationBlueprintApiClientAuthenticationError,
    IntegrationBlueprintApiClientCommunicationError,
    IntegrationBlueprintApiClientError,
)
from .types import Alarm, Device, Field, ParsedData, unique_alarm_ids

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element


def _verify_response_or_raise(response: aiohttp.ClientResponse, endpoint: str) -> None:
    """Verify that the response is valid."""
    if response.status in (401, 403):
        msg = f"Invalid credentials at {endpoint} (HTTP {response.status})"
        raise IntegrationBlueprintApiClientAuthenticationError(msg)
    response.raise_for_status()


def _parse_alarm(alarm_elem: Element, devices_by_id: dict[str, Device]) -> Alarm:
    device_id = alarm_elem.get("device-id")
    field_key = alarm_elem.get("field")
    source_id = alarm_elem.get("alarm-num") or alarm_elem.get("cid")
    status = alarm_elem.get("status")
    if not device_id or not field_key or not status:
        msg = "XML alarm is missing device ID, field, or status"
        raise IntegrationBlueprintApiClientError(msg)
    device = devices_by_id.get(device_id)
    field = device.fields.get(field_key) if device else None
    field_name = field.niceName if field and field.niceName else field_key
    limit_type = alarm_elem.get("limtype") or alarm_elem.get("limType")
    name = " ".join(part for part in (field_name, limit_type, "Alarm") if part)
    thresholds = [
        f"{label} {value}"
        for key, label in (
            ("limit", "limit"),
            ("em-warn", "warning"),
            ("em-trip", "alarm"),
        )
        if (value := alarm_elem.get(key)) is not None
    ]
    if thresholds:
        name = f"{name} ({', '.join(thresholds)})"
    alarm_id = slugify(
        "_".join(part for part in (device_id, field_key, limit_type, source_id) if part)
    )
    return Alarm(
        id=alarm_id,
        name=name,
        state="clear" if status.lower() == "untripped" else status.lower(),
        device_id=device_id if device else None,
        attributes={
            "reported_status": status,
            **({"limtype": limit_type} if limit_type else {}),
            **{
                key: alarm_elem.attrib[key]
                for key in (
                    "field",
                    "limit",
                    "delay",
                    "repeat",
                    "enabled",
                    "em-trip",
                    "em-warn",
                )
                if key in alarm_elem.attrib
            },
        },
    )


def _parse_xml(root: Element, text: str) -> ParsedData:
    parsed: ParsedData = {"devices": [], "raw": text, "alarms": None}
    devices_container = root.find("devices")
    if devices_container is None:
        return parsed
    manufacturer = root.attrib.get("company")
    sw_version = root.attrib.get("version") or root.attrib.get("product-version")
    devices: list[Device] = []
    for device_elem in devices_container.findall("device"):
        device = Device(
            id=device_elem.attrib.get("id", ""),
            name=device_elem.attrib.get("name", ""),
            type=device_elem.attrib.get("type"),
            available=device_elem.attrib.get("available"),
            index=device_elem.attrib.get("index"),
            manufacturer=manufacturer,
            sw_version=sw_version if device_elem.attrib.get("index") == "0" else None,
            serial_number=device_elem.attrib.get("id"),
        )
        for child in device_elem:
            if child.tag.lower() == "field":
                key = child.attrib.get("key")
                if key:
                    device.fields[key] = Field(
                        key=key,
                        value=child.attrib.get("value"),
                        niceName=child.attrib.get("niceName"),
                    )
            else:
                setattr(device, child.tag, child.text)
        devices.append(device)
    hosts = [device for device in devices if device.index == "0"]
    if len(hosts) == 1:
        for device in devices:
            if device is not hosts[0]:
                device.via_device_id = hosts[0].id
                device.name = f"{hosts[0].name} {device.name}".strip()
    parsed["devices"] = devices
    alarms_container = root.find("alarms")
    if alarms_container is not None:
        devices_by_id = {device.id: device for device in devices}
        parsed["alarms"] = unique_alarm_ids(
            [
                _parse_alarm(alarm_elem, devices_by_id)
                for alarm_elem in alarms_container.findall("alarm")
                if alarm_elem.get("enabled") != "0"
            ]
        )
    return parsed


class IntegrationBlueprintApiClient:
    """
    API client that fetches a `data.xml` file using HTTP Basic Auth.

    The client returns a parsed representation of XML devices and alarm data.
    """

    def __init__(
        self,
        username: str | None,
        password: str | None,
        session: aiohttp.ClientSession,
        base_url: str | None = None,
    ) -> None:
        """
        Initialize the client.

        The URL may point to a host or a full XML path; hosts use `/data.xml`.
        """
        self._username = username
        self._password = password
        self._session = session
        self._base_url = base_url

    async def async_get_data(self) -> ParsedData:
        """Download and parse `data.xml` using HTTP Basic Auth."""
        if self._base_url:
            url = (
                self._base_url
                if self._base_url.lower().endswith(".xml")
                else f"{self._base_url.rstrip('/')}/data.xml"
            )
        else:
            url = "http://example.com/data.xml"
        parsed_url = urlsplit(url)
        endpoint = f"{parsed_url.hostname}{parsed_url.path}"
        try:
            auth = None
            if self._username and self._password:
                auth = aiohttp.BasicAuth(self._username, self._password)
            async with (
                async_timeout.timeout(15),
                self._session.request(method="GET", url=url, auth=auth) as response,
            ):
                _verify_response_or_raise(response, endpoint)
                text = await response.text()
                root = fromstring(text)
                parsed = _parse_xml(root, text)
                LOGGER.debug(
                    "Parsed data.xml: server_host=%s, server_name=%s, devices=%d",
                    urlsplit(url).hostname,
                    root.attrib.get("host"),
                    len(parsed["devices"]),
                )
                return parsed
        except IntegrationBlueprintApiClientAuthenticationError:
            raise
        except TimeoutError as exception:
            msg = f"Timeout fetching information from {endpoint}"
            raise IntegrationBlueprintApiClientCommunicationError(msg) from exception
        except (aiohttp.ClientError, socket.gaierror) as exception:
            msg = (
                f"Error fetching information from {endpoint}: "
                f"{type(exception).__name__}"
            )
            if isinstance(exception, aiohttp.ClientResponseError):
                msg += f" (HTTP {exception.status})"
            raise IntegrationBlueprintApiClientCommunicationError(msg) from exception
        except Exception as exception:  # pylint: disable=broad-except
            msg = f"Something really wrong happened! - {exception}"
            raise IntegrationBlueprintApiClientError(msg) from exception
