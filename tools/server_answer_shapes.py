"""The bodies in which the server refuses a request, for the stand-in servers of the tests."""
from __future__ import annotations

from http import HTTPStatus
from typing import Any

ADMIN_PROBLEM = "https://honua.io/problems/admin"
PROTOCOL_PROBLEM = "about:blank"


def problem(status: int, detail: str = "refused", kind: str = ADMIN_PROBLEM) -> dict[str, Any]:
    """Refused sign-ins and import requests under the admin routes, and refusals under the OGC API routes.

    WFS, WMS, WPS, SOAP and OData refuse in formats of their own.
    """
    return {"type": kind, "title": HTTPStatus(status).phrase, "status": status, "detail": detail}


def failure(message: str = "refused") -> dict[str, Any]:
    """Refused changes of keys, connections, tables and layers."""
    return {"success": False, "message": message}


def geoservices_refusal(code: int, message: str = "refused") -> dict[str, Any]:
    """Every refusal under /rest/services. It arrives as HTTP 200."""
    return {"error": {"code": code, "message": message, "details": []}}


def odata_refusal(status: int, message: str = "refused") -> dict[str, Any]:
    code = "ResourceNotFound" if status == HTTPStatus.NOT_FOUND else "InvalidQuery"
    return {"error": {"code": code, "message": message, "details": [{"code": code, "message": message}]}}


def wfs_refusal(message: str = "refused") -> str:
    return (f'<ows:ExceptionReport xmlns:ows="http://www.opengis.net/ows/1.1" version="2.0.0" language="en">'
            f'<ows:Exception exceptionCode="InvalidParameterValue"><ows:ExceptionText>{message}</ows:ExceptionText>'
            f'</ows:Exception></ows:ExceptionReport>')


def wms_refusal(message: str = "refused") -> str:
    return (f'<ServiceExceptionReport xmlns="http://www.opengis.net/ogc" version="1.3.0">'
            f'<ServiceException code="InvalidParameterValue">{message}</ServiceException></ServiceExceptionReport>')


def wps_refusal(message: str = "refused") -> str:
    return (f'<?xml version="1.0" encoding="UTF-8"?><ows:ExceptionReport xmlns:ows="http://www.opengis.net/ows/2.0" version="2.0.0">'
            f'<ows:Exception exceptionCode="InvalidParameterValue" locator="request"><ows:ExceptionText>{message}</ows:ExceptionText>'
            f'</ows:Exception></ows:ExceptionReport>')


def soap_refusal(message: str = "refused") -> str:
    return (f'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body><soap:Fault>'
            f'<faultcode>soap:Client</faultcode><faultstring>{message}</faultstring></soap:Fault></soap:Body></soap:Envelope>')
