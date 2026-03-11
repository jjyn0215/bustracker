"""Fetch CCTV cameras from UTIC/ITS APIs and auto-map them to shuttle routes.

Usage:
    cd bus_server
    python -m scripts.fetch_cameras                 # fetch + auto-map
    python -m scripts.fetch_cameras --radius 800    # custom radius in meters
"""

import asyncio
import json
import logging
import math
import sys

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models.base import Base
from app.models.camera import Camera
from app.models.route import RouteCameraMapping, ShuttleRoute

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

# 아산~천안 지역 bounding box (조회 범위)
BBOX = {
    "minX": "126.95",
    "maxX": "127.15",
    "minY": "36.70",
    "maxY": "36.85",
}


def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distance in meters between two points."""
    R = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _point_to_segment_distance(
    px: float, py: float,
    ax: float, ay: float,
    bx: float, by: float,
) -> float:
    """Approximate perpendicular distance (meters) from point P to line segment A-B."""
    abx, aby = bx - ax, by - ay
    apx, apy = px - ax, py - ay
    ab2 = abx * abx + aby * aby
    if ab2 == 0:
        return _haversine(px, py, ax, ay)
    t = max(0.0, min(1.0, (apx * abx + apy * aby) / ab2))
    proj_lat = ax + t * abx
    proj_lon = ay + t * aby
    return _haversine(px, py, proj_lat, proj_lon)


def _min_distance_to_polyline(lat: float, lon: float, waypoints: list[list[float]]) -> float:
    """Minimum distance from a point to a polyline (list of [lat, lng])."""
    min_dist = float("inf")
    for i in range(len(waypoints) - 1):
        d = _point_to_segment_distance(
            lat, lon,
            waypoints[i][0], waypoints[i][1],
            waypoints[i + 1][0], waypoints[i + 1][1],
        )
        min_dist = min(min_dist, d)
    return min_dist


def _project_on_polyline(lat: float, lon: float, waypoints: list[list[float]]) -> float:
    """Return cumulative distance (meters) along the polyline to the closest projection of the point."""
    best_cum = 0.0
    best_dist = float("inf")
    cum = 0.0

    for i in range(len(waypoints) - 1):
        seg_len = _haversine(waypoints[i][0], waypoints[i][1], waypoints[i + 1][0], waypoints[i + 1][1])
        d = _point_to_segment_distance(
            lat, lon,
            waypoints[i][0], waypoints[i][1],
            waypoints[i + 1][0], waypoints[i + 1][1],
        )
        if d < best_dist:
            best_dist = d
            # approximate projection fraction
            abx = waypoints[i + 1][0] - waypoints[i][0]
            aby = waypoints[i + 1][1] - waypoints[i][1]
            apx = lat - waypoints[i][0]
            apy = lon - waypoints[i][1]
            ab2 = abx * abx + aby * aby
            t = max(0.0, min(1.0, (apx * abx + apy * aby) / ab2)) if ab2 > 0 else 0.0
            best_cum = cum + t * seg_len
        cum += seg_len

    return best_cum


# ---------------------------------------------------------------------------
# CCTV API 호출
# ---------------------------------------------------------------------------
async def fetch_its_cameras() -> list[dict]:
    """Fetch cameras from ITS (국가교통정보센터) API."""
    if not settings.its_api_key:
        logger.warning("ITS API key not set — skipping")
        return []

    url = f"{settings.its_base_url}/cctvInfo"
    params = {
        "apiKey": settings.its_api_key,
        "type": "its",
        "cctvType": "1",
        "getType": "json",
        **BBOX,
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        data = resp.json()

    items = data.get("response", {}).get("data", [])
    cameras = []
    for item in items:
        cameras.append({
            "external_id": str(item.get("cctvId", "")),
            "source": "its",
            "name": item.get("cctvName", ""),
            "latitude": float(item.get("coordY", 0)),
            "longitude": float(item.get("coordX", 0)),
            "road_name": item.get("cctvName", ""),
            "stream_url": item.get("cctvurl"),
            "snapshot_url": None,
        })
    logger.info("ITS: fetched %d cameras in region", len(cameras))
    return cameras


async def fetch_utic_cameras() -> list[dict]:
    """Fetch cameras from UTIC API."""
    if not settings.utic_api_key:
        logger.warning("UTIC API key not set — skipping")
        return []

    url = f"{settings.utic_base_url}/openapi/cctvInfo"
    params = {
        "key": settings.utic_api_key,
        "type": "ex",
        "cctvType": "1",
        "getType": "json",
        **BBOX,
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        data = resp.json()

    items = data.get("response", {}).get("data", [])
    cameras = []
    for item in items:
        cameras.append({
            "external_id": str(item.get("cctvId", "")),
            "source": "utic",
            "name": item.get("cctvName", ""),
            "latitude": float(item.get("coordY", 0)),
            "longitude": float(item.get("coordX", 0)),
            "road_name": item.get("cctvName", ""),
            "stream_url": item.get("cctvurl"),
            "snapshot_url": None,
        })
    logger.info("UTIC: fetched %d cameras in region", len(cameras))
    return cameras


# ---------------------------------------------------------------------------
# DB 저장 + 경로 매핑
# ---------------------------------------------------------------------------
async def save_and_map(radius_m: float = 500.0) -> None:
    engine = create_async_engine(settings.database_url, echo=False)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # Fetch cameras from APIs
    its_cameras, utic_cameras = await asyncio.gather(
        fetch_its_cameras(),
        fetch_utic_cameras(),
    )
    all_raw = its_cameras + utic_cameras
    logger.info("Total cameras fetched: %d", len(all_raw))

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        # Upsert cameras
        camera_id_map: dict[str, int] = {}
        for raw in all_raw:
            ext_id = raw["external_id"]
            existing = await session.execute(
                select(Camera).where(Camera.external_id == ext_id)
            )
            cam = existing.scalar_one_or_none()
            if cam is None:
                cam = Camera(**raw)
                session.add(cam)
                await session.flush()
            else:
                cam.stream_url = raw.get("stream_url") or cam.stream_url
                cam.snapshot_url = raw.get("snapshot_url") or cam.snapshot_url
            camera_id_map[ext_id] = cam.id

        await session.commit()
        logger.info("Cameras in DB: %d", len(camera_id_map))

        # Load all routes
        result = await session.execute(select(ShuttleRoute))
        routes = result.scalars().all()

        if not routes:
            logger.error("No routes found. Run seed_data.py first!")
            await engine.dispose()
            return

        # Auto-map cameras to routes
        total_mappings = 0
        for route in routes:
            waypoints = json.loads(route.waypoints_json)
            if len(waypoints) < 2:
                continue

            # Total route length for expected_seconds estimation
            route_length = sum(
                _haversine(waypoints[i][0], waypoints[i][1], waypoints[i + 1][0], waypoints[i + 1][1])
                for i in range(len(waypoints) - 1)
            )
            # Assume 48 min total travel time (from timetable)
            total_time_sec = 48 * 60

            # Find cameras near this route
            nearby: list[tuple[int, float]] = []  # (camera_id, cumulative_distance)
            for ext_id, cam_id in camera_id_map.items():
                cam = await session.get(Camera, cam_id)
                if cam is None:
                    continue
                dist = _min_distance_to_polyline(cam.latitude, cam.longitude, waypoints)
                if dist <= radius_m:
                    cum_dist = _project_on_polyline(cam.latitude, cam.longitude, waypoints)
                    nearby.append((cam_id, cum_dist))

            # Sort by cumulative distance & insert mappings
            nearby.sort(key=lambda x: x[1])

            # Clear old mappings for this route
            await session.execute(
                RouteCameraMapping.__table__.delete().where(
                    RouteCameraMapping.route_id == route.id
                )
            )

            for seq, (cam_id, cum_dist) in enumerate(nearby, start=1):
                expected_sec = (cum_dist / route_length * total_time_sec) if route_length > 0 else 0
                session.add(
                    RouteCameraMapping(
                        route_id=route.id,
                        camera_id=cam_id,
                        sequence_order=seq,
                        expected_seconds_from_start=expected_sec,
                    )
                )
                total_mappings += 1

            logger.info(
                "Route '%s': %d cameras within %dm",
                route.name,
                len(nearby),
                int(radius_m),
            )

        await session.commit()
        logger.info("Total route-camera mappings created: %d", total_mappings)

    await engine.dispose()
    logger.info("Camera fetch & mapping complete!")


if __name__ == "__main__":
    radius = 500.0
    for i, arg in enumerate(sys.argv):
        if arg == "--radius" and i + 1 < len(sys.argv):
            radius = float(sys.argv[i + 1])
    asyncio.run(save_and_map(radius_m=radius))
