"""Lazy on-demand UIAutomator2 v3.x oracle bridge + pure-stdlib XML hierarchy parser.

Never installs an Accessibility Service APK and stays detached until explicitly requested.
"""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

from nexus_engine.vision.fusion import SemanticNode

_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def parse_bounds(raw: str) -> tuple[int, int, int, int] | None:
    m = _BOUNDS_RE.match(raw.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))


def parse_ui_hierarchy_xml(
    xml_text: str,
    text_filter: str | None = None,
    resource_id_filter: str | None = None,
    only_interactive_or_labeled: bool = True,
    max_nodes: int = 80,
) -> list[SemanticNode]:
    """Parse Android UIAutomator XML dump into compact SemanticNodes to save LLM tokens."""
    root = ET.fromstring(xml_text)
    t_sub = text_filter.lower() if text_filter else None
    r_sub = resource_id_filter.lower() if resource_id_filter else None
    out: list[SemanticNode] = []

    for elem in root.iter("node"):
        text = (elem.attrib.get("text") or "").strip()
        desc = (elem.attrib.get("content-desc") or "").strip()
        rid = (elem.attrib.get("resource-id") or "").strip()
        cls = (elem.attrib.get("class") or "").strip()
        clickable = elem.attrib.get("clickable", "false").lower() == "true"
        bounds = parse_bounds(elem.attrib.get("bounds", ""))
        if bounds is None:
            continue
        if only_interactive_or_labeled and not (clickable or text or desc):
            continue
        if t_sub and t_sub not in text.lower() and t_sub not in desc.lower():
            continue
        if r_sub and r_sub not in rid.lower():
            continue
        out.append(
            SemanticNode(
                text=text,
                content_desc=desc,
                resource_id=rid,
                class_name=cls,
                box=bounds,
                clickable=clickable,
            )
        )
        if len(out) >= max_nodes:
            break
    return out


@dataclass
class LazyU2Bridge:
    """Connects to openatx/uiautomator2 v3.x lazily and detaches after idle timeout."""

    serial: str
    idle_timeout_s: float = 60.0
    _device: Any = None
    _last_used: float = 0.0

    def is_available(self) -> bool:
        try:
            import uiautomator2  # noqa: F401
            return True
        except Exception:
            return False

    def _ensure_connected(self) -> Any:
        now = time.monotonic()
        if self._device is not None and (now - self._last_used) <= self.idle_timeout_s:
            self._last_used = now
            return self._device
        import uiautomator2 as u2  # type: ignore[import-not-found]
        self._device = u2.connect(self.serial)
        self._last_used = now
        return self._device

    def release(self) -> None:
        self._device = None
        self._last_used = 0.0

    def query_tree(
        self,
        text_filter: str | None = None,
        resource_id_filter: str | None = None,
        max_nodes: int = 60,
    ) -> dict[str, Any]:
        if not self.is_available():
            return {
                "available": False,
                "nodes": [],
                "hint": "Install optional extra: pip install 'uiautomator2>=3.2' 'adbutils>=2.7'",
            }
        dev = self._ensure_connected()
        xml_text = dev.dump_hierarchy(compressed=True)
        nodes = parse_ui_hierarchy_xml(
            xml_text,
            text_filter=text_filter,
            resource_id_filter=resource_id_filter,
            max_nodes=max_nodes,
        )
        return {
            "available": True,
            "count": len(nodes),
            "nodes": [
                {
                    "text": n.text,
                    "desc": n.content_desc,
                    "id": n.resource_id,
                    "box": list(n.box),
                    "clickable": n.clickable,
                }
                for n in nodes
            ],
        }
