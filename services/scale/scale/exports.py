"""Export a site with the analyst's corrections to GIS and modelling tools."""

from __future__ import annotations

import json
import math
import struct
from typing import Any

import numpy as np
from shapely import constrained_delaunay_triangles
from shapely.geometry import Polygon

from .plan import Mass, SitePlan

CREDIT = ("© OpenStreetMap contributors, Overture Maps Foundation (ODbL 1.0); terrain and imagery "
          "credits are listed under sources. Estimated heights are not survey data.")
MATERIALS = {"terrain": (.55, .6, .5), "recorded": (.82, .82, .8), "estimated": (.95, .75, .35),
             "corrected": (.35, .75, .55), "scheme": (.25, .55, 1.0)}


def pairs(values: list[float]) -> list[tuple[float, float]]:
    return list(zip(values[::2], values[1::2]))


def mass_ring(mass: Mass) -> list[tuple[float, float]]:
    angle = math.radians(mass.rotation_deg)
    cosine, sine = math.cos(angle), math.sin(angle)
    return [(mass.x + x * cosine - z * sine, mass.z + x * sine + z * cosine)
            for x, z in ((-mass.width_m / 2, -mass.depth_m / 2), (mass.width_m / 2, -mass.depth_m / 2),
                         (mass.width_m / 2, mass.depth_m / 2), (-mass.width_m / 2, mass.depth_m / 2))]


class SiteExport:
    def __init__(self, site: dict[str, Any], plan: SitePlan, scheme_id: str | None = None) -> None:
        self.site, self.plan = site, plan
        self.width, self.depth = site["extent_m"]["width"], site["extent_m"]["height"]
        self.size = site["terrain"]["size"]
        self.heights = np.array(site["terrain"]["values_m"]).reshape(self.size, self.size)
        self.volumes = [self._building(item) for item in site["buildings"]]
        self.volumes += [
            {"id": mass.id, "kind": "scheme", "scheme": scheme.name, "ring": mass_ring(mass), "holes": [],
             "height_m": mass.height_m, "height_basis": "scheme"}
            for scheme in plan.schemes if scheme.id == scheme_id for mass in scheme.masses]

    def _building(self, item: dict[str, Any]) -> dict[str, Any]:
        override = self.plan.heights.get(item["id"])
        estimated = item["basis"].startswith(("estimated", "assumed"))
        return {
            "id": item["id"], "name": item["name"], "use": item["use"],
            "kind": "corrected" if override else "estimated" if estimated else "recorded",
            "ring": pairs(item["ring"]), "holes": [pairs(hole) for hole in item.get("holes", [])],
            "height_m": override.height_m if override else item["h"],
            "height_low_m": override.height_m if override else item["lo"],
            "height_high_m": override.height_m if override else item["hi"],
            "height_basis": f"user_{override.basis}" if override else item["basis"],
            "dataset": item["dataset"], "updated_at": item["updated_at"]}

    def ground(self, x: float, z: float) -> float:
        column = min(max((x / self.width + .5) * (self.size - 1), 0), self.size - 1)
        row = min(max((z / self.depth + .5) * (self.size - 1), 0), self.size - 1)
        left, top = min(int(column), self.size - 2), min(int(row), self.size - 2)
        u, v = column - left, row - top
        cell = self.heights[top:top + 2, left:left + 2]
        return float((cell[0, 0] * (1 - u) + cell[0, 1] * u) * (1 - v)
                     + (cell[1, 0] * (1 - u) + cell[1, 1] * u) * v)

    def base(self, volume: dict[str, Any]) -> float:
        return min(self.ground(x, z) for x, z in volume["ring"])

    def geojson(self) -> bytes:
        west, south, east, north = (self.site["extent"][key] for key in ("west", "south", "east", "north"))

        def position(x: float, z: float) -> list[float]:
            return [round(west + (x / self.width + .5) * (east - west), 7),
                    round(north - (z / self.depth + .5) * (north - south), 7)]

        def feature(kind: str, geometry: str, coordinates: Any, values: dict[str, Any]) -> dict[str, Any]:
            return {"type": "Feature", "geometry": {"type": geometry, "coordinates": coordinates},
                    "properties": {"layer": kind, **values}}

        def ring(points: list[tuple[float, float]], outer: bool) -> list[list[float]]:
            # RFC 7946: outer rings run anticlockwise, holes clockwise.
            closed = [position(x, z) for x, z in [*points, points[0]]]
            area = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(closed, closed[1:]))
            return closed if (area > 0) == outer else closed[::-1]

        features = [feature("building" if item["kind"] != "scheme" else "scheme", "Polygon",
                            [ring(item["ring"], True), *(ring(hole, False) for hole in item["holes"])],
                            {key: value for key, value in item.items()
                             if key not in {"ring", "holes", "kind"}} | {"ground_m": round(self.base(item), 1)})
                    for item in self.volumes]
        for layer in ("roads", "water"):
            for item in self.site[layer]:
                values = {key: item[key] for key in ("id", "class", "name", "updated_at")}
                if "line" in item:
                    features.append(feature(layer, "LineString", [position(*p) for p in pairs(item["line"])],
                                            values))
                else:
                    features.append(feature(layer, "Polygon", [ring(pairs(item["ring"])[:-1], True)], values))
        for layer in ("places", "transit"):
            features += [feature(layer, "Point", position(*item["at"]),
                                 {key: value for key, value in item.items() if key != "at"})
                         for item in self.site[layer]]
        features += [feature("note", "Point", position(note.x, note.z), {"id": note.id, "text": note.text})
                     for note in self.plan.notes]
        features.append(feature("focus", "Point", position(self.plan.focus.x, self.plan.focus.z),
                                {"name": self.plan.name}))
        return json.dumps({"type": "FeatureCollection", "name": self.plan.name or "Any Site on Earth",
                           "attribution": CREDIT, "sources": self.site["sources"], "features": features},
                          ensure_ascii=False).encode()

    def meshes(self) -> dict[str, np.ndarray]:
        """Triangles per material in glTF axes: x east, y up, z south."""
        x, z = np.meshgrid((np.linspace(-.5, .5, self.size)) * self.width,
                           (np.linspace(-.5, .5, self.size)) * self.depth)
        grid = np.stack([x, self.heights, z], -1)
        a, b, c, d = grid[:-1, :-1], grid[1:, :-1], grid[1:, 1:], grid[:-1, 1:]
        output = {"terrain": [np.concatenate([np.stack([a, b, c], 2).reshape(-1, 3, 3),
                                              np.stack([a, c, d], 2).reshape(-1, 3, 3)])]}
        for volume in self.volumes:
            output.setdefault(volume["kind"], []).append(self._extrude(volume))
        return {name: np.concatenate(parts).astype("<f4") for name, parts in output.items()}

    def _extrude(self, volume: dict[str, Any]) -> np.ndarray:
        low = self.base(volume)
        high = low + volume["height_m"]
        triangles = []
        outline = Polygon(volume["ring"], volume["holes"])
        for part in constrained_delaunay_triangles(outline).geoms:
            points = list(part.exterior.coords)[:3]
            if signed_area(points) > 0:
                points = points[::-1]
            triangles.append([(x, high, z) for x, z in points])
            triangles.append([(x, low, z) for x, z in points[::-1]])
        for ring, solid_inside in ((volume["ring"], True), *((hole, False) for hole in volume["holes"])):
            points = ring if (signed_area(ring) > 0) == solid_inside else ring[::-1]
            for (x1, z1), (x2, z2) in zip(points, [*points[1:], points[0]]):
                triangles += [[(x1, low, z1), (x1, high, z1), (x2, high, z2)],
                              [(x1, low, z1), (x2, high, z2), (x2, low, z2)]]
        return np.array(triangles)

    def glb(self) -> bytes:
        names, meshes = zip(*self.meshes().items())
        binary, views, accessors, gltf_meshes, nodes, materials = b"", [], [], [], [], []
        for index, (name, triangles) in enumerate(zip(names, meshes)):
            normals = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
            normals = normals / np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-9)
            for kind, values in (("POSITION", triangles.reshape(-1, 3)),
                                 ("NORMAL", np.repeat(normals, 3, 0).astype("<f4"))):
                views.append({"buffer": 0, "byteOffset": len(binary), "byteLength": values.nbytes,
                              "target": 34962})
                accessors.append({"bufferView": len(views) - 1, "componentType": 5126, "type": "VEC3",
                                  "count": len(values), **({"min": values.min(0).tolist(),
                                  "max": values.max(0).tolist()} if kind == "POSITION" else {})})
                binary += values.tobytes()
            materials.append({"name": name, "doubleSided": True, "pbrMetallicRoughness": {
                "baseColorFactor": [*MATERIALS[name], 1], "metallicFactor": 0, "roughnessFactor": .9}})
            gltf_meshes.append({"name": name, "primitives": [{"material": index, "attributes": {
                "POSITION": 2 * index, "NORMAL": 2 * index + 1}}]})
            nodes.append({"name": name, "mesh": index})
        document = json.dumps({
            "asset": {"version": "2.0", "generator": "Any Site on Earth", "copyright": CREDIT},
            "scene": 0, "scenes": [{"nodes": list(range(len(nodes)))}], "nodes": nodes,
            "meshes": gltf_meshes, "materials": materials, "accessors": accessors, "bufferViews": views,
            "buffers": [{"byteLength": len(binary)}],
            "extras": {"extent": self.site["extent"], "units": "metres",
                       "sources": self.site["sources"]}}, ensure_ascii=False).encode()
        document += b" " * (-len(document) % 4)
        return (struct.pack("<4sII", b"glTF", 2, 28 + len(document) + len(binary))
                + struct.pack("<I4s", len(document), b"JSON") + document
                + struct.pack("<I4s", len(binary), b"BIN\0") + binary)

    def dxf(self) -> bytes:
        """R12 polylines in metres (x east, y north); buildings carry elevation and thickness."""
        lines = ["999", CREDIT.replace("©", "(c)")]
        # Keep R12 comments ASCII and short. Concatenate the payloads to recover the JSON.
        sources = json.dumps(self.site["sources"], ensure_ascii=True, separators=(",", ":"))
        for offset in range(0, len(sources), 240):
            lines.extend(["999", "sources:" + sources[offset:offset + 240]])
        lines.extend(["0", "SECTION", "2", "ENTITIES"])

        def polyline(layer: str, points: list[tuple[float, float]], closed: bool, elevation: float = 0,
                     thickness: float = 0) -> None:
            lines.extend(["0", "POLYLINE", "8", layer, "66", "1", "10", "0", "20", "0",
                          "30", f"{elevation:.2f}", "39", f"{thickness:.2f}", "70", str(int(closed))])
            for x, z in points:
                lines.extend(["0", "VERTEX", "8", layer, "10", f"{x:.2f}", "20", f"{-z:.2f}",
                              "30", f"{elevation:.2f}"])
            lines.extend(["0", "SEQEND", "8", layer])

        for volume in self.volumes:
            for ring in (volume["ring"], *volume["holes"]):
                polyline(f"BUILDING_{volume['kind'].upper()}" if volume["kind"] != "scheme" else "SCHEME",
                         ring, True, self.base(volume), volume["height_m"])
        for road in self.site["roads"]:
            polyline(f"ROAD_{road['class'].upper()}", pairs(road["line"]), False)
        for water in self.site["water"]:
            polyline("WATER", pairs(water.get("ring") or water["line"]), "ring" in water)
        return "\r\n".join([*lines, "0", "ENDSEC", "0", "EOF", ""]).encode("ascii")


def signed_area(points: list[tuple[float, float]]) -> float:
    return sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(points, [*points[1:], points[0]])) / 2


FORMATS = {"geojson": ("application/geo+json", SiteExport.geojson),
           "glb": ("model/gltf-binary", SiteExport.glb),
           "dxf": ("image/vnd.dxf", SiteExport.dxf)}
