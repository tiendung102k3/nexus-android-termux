"""Element Fusion: merges ByteTrack tracks, OCR labels, and lazy UIAutomator2 semantic nodes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from nexus_engine.vision.tracker import Track, bbox_iou

if TYPE_CHECKING:
    from nexus_engine.state.vse import UiElement


@dataclass(frozen=True, slots=True)
class SemanticNode:
    text: str
    content_desc: str
    resource_id: str
    class_name: str
    box: tuple[int, int, int, int]
    clickable: bool = False

    @property
    def best_label(self) -> str:
        return self.text or self.content_desc or self.resource_id.split("/")[-1]


def fuse_elements(
    tracks: list[Track],
    semantic_nodes: list[SemanticNode] | None = None,
    ocr_labels: dict[int, str] | None = None,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    iou_threshold: float = 0.25,
) -> list[UiElement]:
    """Combine visual tracks (scaled to screen coords) with OCR text and optional U2 nodes."""
    from nexus_engine.state.vse import UiElement

    fused: list[UiElement] = []
    ocr_map = ocr_labels or {}
    nodes = semantic_nodes or []
    used_nodes: set[int] = set()

    for t in tracks:
        tx0, ty0, tx1, ty1 = t.box_int
        sx0, sy0, sx1, sy1 = round(tx0 * scale_x), round(ty0 * scale_y), round(tx1 * scale_x), round(ty1 * scale_y)
        label = ocr_map.get(t.track_id) or t.label
        src = "track+ocr" if t.track_id in ocr_map else "track"
        kind = t.kind

        # Match semantic U2 node by IoU when lazy U2 query was invoked
        best_ni = -1
        best_iou = iou_threshold
        for ni, node in enumerate(nodes):
            if ni in used_nodes:
                continue
            iou = bbox_iou((sx0, sy0, sx1, sy1), node.box)
            if iou >= best_iou:
                best_iou = iou
                best_ni = ni

        if best_ni >= 0:
            used_nodes.add(best_ni)
            node = nodes[best_ni]
            label = node.best_label or label
            src = f"{src}+u2"
            if node.clickable and kind == "ui_region":
                kind = "button"

        fused.append(
            UiElement(
                tid=t.track_id,
                kind=kind,
                label=label,
                box=(sx0, sy0, sx1, sy1),
                conf=t.conf,
                src=src,
            )
        )

    # Append unmatched clickable/labeled semantic nodes with negative ephemeral IDs
    next_u2_id = -1
    for ni, node in enumerate(nodes):
        if ni in used_nodes:
            continue
        if node.clickable or node.best_label:
            fused.append(
                UiElement(
                    tid=next_u2_id,
                    kind="button" if node.clickable else "node",
                    label=node.best_label,
                    box=node.box,
                    conf=0.98,
                    src="u2",
                )
            )
            next_u2_id -= 1
    return fused
