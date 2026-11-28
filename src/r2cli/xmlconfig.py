"""XML <-> JSON helpers for bucket CORS and lifecycle configuration."""

from __future__ import annotations

import json
import xml.sax.saxutils as sax

from .models import parse_xml


def xml_to_obj(data: bytes) -> dict:
    root = parse_xml(data)
    if root is None:
        return {}
    return {root.tag: _element_value(root)}


def _element_value(elem) -> object:
    children = list(elem)
    if not children:
        return (elem.text or "").strip()
    groups: dict[str, list] = {}
    for child in children:
        groups.setdefault(child.tag, []).append(_element_value(child))
    out: dict[str, object] = {}
    for key, values in groups.items():
        out[key] = values if len(values) > 1 else values[0]
    return out


def obj_to_xml(root_tag: str, value: object, indent: int = 0) -> str:
    pad = "  " * indent
    if isinstance(value, dict):
        body = []
        for key, child in value.items():
            body.append(obj_to_xml(key, child, indent + 1))
        inner = "\n".join(body)
        return f"{pad}<{root_tag}>\n{inner}\n{pad}</{root_tag}>"
    if isinstance(value, list):
        return "\n".join(obj_to_xml(root_tag, item, indent) for item in value)
    if isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = sax.escape(str(value))
    return f"{pad}<{root_tag}>{text}</{root_tag}>"

def pretty(data: bytes) -> str:
    """Indent XML for human display without changing its meaning."""
    root = parse_xml(data)
    if root is None:
        return data.decode("utf-8", errors="replace")
    try:
        import xml.etree.ElementTree as ET

        ET.indent(root, space="  ")
        return ET.tostring(root, encoding="unicode") + "\n"
    except Exception:
        return data.decode("utf-8", errors="replace")


def parse_config_input(raw: bytes, root_tag: str) -> bytes:
    """Accept either XML or JSON (detected by the first non-space byte)."""
    text = raw.lstrip()
    if text.startswith((b"{", b"[")):
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError(f"JSON 解析失败: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON 顶层必须是对象，例如 {\"Rule\": [...]}")
        if root_tag in data:
            body = data[root_tag]
        else:
            body = data
        inner = obj_to_xml(root_tag, body) if not isinstance(body, dict) else _dict_to_root(root_tag, body)
        xml = f'<?xml version="1.0" encoding="UTF-8"?>\n{inner}\n'
    else:
        xml = raw.decode("utf-8", errors="strict")
    if parse_xml(xml) is None:
        raise ValueError("XML 解析失败：请检查标签是否闭合")
    return xml.encode("utf-8")


def _dict_to_root(root_tag: str, body: dict) -> str:
    parts = [f"<{root_tag}>"]
    for key, value in body.items():
        parts.append(obj_to_xml(key, value, 1))
    parts.append(f"</{root_tag}>")
    return "\n".join(parts)
