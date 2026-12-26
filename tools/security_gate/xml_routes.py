"""Requests for the routes that read XML, and for the map route, which must not read a style document."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote
import xml.etree.ElementTree as ElementTree
from xml.sax.saxutils import escape

from .client import RequestSpec, TargetConfig

WPS_PATH = "/wps"
WFS_PATH = "/wfs"
SOAP_PATH = "/services"
WPS_NAMESPACE = "http://www.opengis.net/wps/2.0"
WFS_VERSION = "2.0.0"
WMS_VERSION = "1.3.0"
# What each route answers when its XML reader, or the check of the envelope that comes with it, refuses a document.
WPS_READER_REFUSAL = "The XML request is not valid or contains prohibited constructs."
SOAP_READER_REFUSAL = "Malformed SOAP request."
FILTER_XML_REFUSAL = "Filter is not well-formed XML."
INVALID_FILTER_XML = '<!DOCTYPE f [<!ENTITY a "x">]><fes:Filter xmlns:fes="http://www.opengis.net/fes/2.0">&a;</fes:Filter>'
RED_FILL = '<Fill><CssParameter name="fill">#ff0000</CssParameter></Fill>'
RED_FEATURES = (
    f'<PolygonSymbolizer>{RED_FILL}</PolygonSymbolizer>'
    f'<PointSymbolizer><Graphic><Mark><WellKnownName>square</WellKnownName>{RED_FILL}</Mark><Size>40</Size></Graphic></PointSymbolizer>'
)
MAP_MARGIN_DEGREES = 0.01
BOX_EDGES = ("westBoundLongitude", "southBoundLatitude", "eastBoundLongitude", "northBoundLatitude")


def nested_elements(depth: int) -> str:
    return "<a>" * depth + "x" + "</a>" * depth


def wps_request(content: str) -> RequestSpec:
    """A capabilities request that the server answers with 200 unless its XML reader refuses the content."""
    document = f'<GetCapabilities service="WPS" xmlns="{WPS_NAMESPACE}">{content}</GetCapabilities>'
    return RequestSpec("POST", WPS_PATH, headers={"Content-Type": "application/xml"}, body=document.encode("utf-8"))


def soap_request(document: str) -> RequestSpec:
    return RequestSpec("POST", SOAP_PATH, headers={"Content-Type": "text/xml"}, body=document.encode("utf-8"))


@dataclass(frozen=True)
class MapLayer:
    """A layer as the map service lists it, with its bounds in degrees."""

    name: str
    bounds: tuple[float, ...]


def _map_service(target: TargetConfig) -> str:
    return f"/ogc/services/{quote(target.service_name, safe='')}/wms?SERVICE=WMS&VERSION={WMS_VERSION}"


def map_capabilities_request(target: TargetConfig) -> RequestSpec:
    return RequestSpec("GET", f"{_map_service(target)}&REQUEST=GetCapabilities")


def first_map_layer(capabilities: str) -> MapLayer:
    for layer in ElementTree.fromstring(capabilities).iterfind(".//{*}Layer[{*}Name]"):
        box = layer.find("{*}EX_GeographicBoundingBox")
        if box is not None:
            return MapLayer(layer.findtext("{*}Name", ""), tuple(float(box.findtext(f"{{*}}{edge}", "")) for edge in BOX_EDGES))
    raise ValueError("the map service lists no layer with bounds")


def map_request(target: TargetConfig, layer: MapLayer) -> RequestSpec:
    west, south, east, north = layer.bounds
    box = (west - MAP_MARGIN_DEGREES, south - MAP_MARGIN_DEGREES, east + MAP_MARGIN_DEGREES, north + MAP_MARGIN_DEGREES)
    return RequestSpec("GET", (
        f"{_map_service(target)}&REQUEST=GetMap&LAYERS={quote(layer.name, safe='')}&STYLES=&CRS=CRS:84"
        f"&BBOX={','.join(f'{edge:.6f}' for edge in box)}&WIDTH=64&HEIGHT=64&FORMAT=image/png"))


def style_document(layer: MapLayer) -> str:
    """Draws the layer in red for a reader that resolves the entities to its name."""
    return (
        f'<!DOCTYPE StyledLayerDescriptor [<!ENTITY a "{escape(layer.name)}"><!ENTITY b "&a;">]>'
        '<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld"><NamedLayer><Name>&b;</Name><UserStyle><FeatureTypeStyle>'
        f'<Rule>{RED_FEATURES}</Rule></FeatureTypeStyle></UserStyle></NamedLayer></StyledLayerDescriptor>')


def with_style_document(request: RequestSpec, layer: MapLayer) -> RequestSpec:
    return RequestSpec(request.method, f"{request.path}&SLD_BODY={quote(style_document(layer), safe='')}")


def with_filter_xml(request: RequestSpec, filter_xml: str = INVALID_FILTER_XML) -> RequestSpec:
    return RequestSpec(request.method, f"{request.path}&FILTER={quote(filter_xml, safe='')}")


def wfs_capabilities_request() -> RequestSpec:
    return RequestSpec("GET", f"{WFS_PATH}?SERVICE=WFS&VERSION={WFS_VERSION}&REQUEST=GetCapabilities")


def first_wfs_type_name(capabilities: str) -> str:
    for feature_type in ElementTree.fromstring(capabilities).iterfind(".//{*}FeatureType"):
        name = feature_type.findtext("{*}Name", "").strip()
        if name:
            return name
    raise ValueError("the WFS service lists no feature type")


def wfs_filter_request(type_name: str, filter_xml: str = INVALID_FILTER_XML) -> RequestSpec:
    query = (
        f"SERVICE=WFS&VERSION={WFS_VERSION}&REQUEST=GetFeature"
        f"&TYPENAMES={quote(type_name, safe='')}&FILTER={quote(filter_xml, safe='')}"
    )
    return RequestSpec("GET", f"{WFS_PATH}?{query}")
