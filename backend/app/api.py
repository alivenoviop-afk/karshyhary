import base64
import io
import os
import time
from collections import defaultdict, deque
from typing import Optional

from fastapi import APIRouter, Depends, Header, Request
from PIL import Image
from pydantic import BaseModel, Field

from . import forecast as fc
from . import tracker
from .store import CITIES, ApiError, now_utc

router = APIRouter(prefix="/api")

ROLES = ("resident", "contractor", "akimat")
REPORT_LIMIT = 5
REPORT_WINDOW_S = 3600
MAX_PHOTO_B64 = 12_000_000
TRACKER_SPEED = float(os.environ.get("TRACKER_SPEED", "60"))
_report_hits = defaultdict(deque)


class Ctx:
    def __init__(self, city, role, crew_id, actor_id):
        self.city = city
        self.role = role
        self.crew_id = crew_id
        self.actor_id = actor_id


def get_ctx(
    request: Request,
    city: str = "almaty",
    x_role: str = Header(default="resident"),
    x_crew_id: Optional[int] = Header(default=None),
    x_actor_id: Optional[str] = Header(default=None),
):
    if x_role not in ROLES:
        raise ApiError(400, "bad_role", "Неизвестная роль")
    if city not in CITIES:
        raise ApiError(404, "unknown_city", "Город не найден")
    c = CITIES[city]
    # список бригад доступен без X-Crew-Id: именно его получают, чтобы выбрать бригаду
    listing_crews = request.url.path.endswith("/crews")
    if x_role == "contractor" and not listing_crews:
        if x_crew_id is None:
            raise ApiError(400, "crew_required", "Для подрядчика нужна бригада (заголовок X-Crew-Id)")
        if x_crew_id not in c.crews:
            raise ApiError(400, "crew_required", "Бригада не найдена в этом городе")
    return Ctx(c, x_role, x_crew_id, x_actor_id)


def need(ctx, *roles):
    if ctx.role not in roles:
        raise ApiError(403, "forbidden", "Действие недоступно для этой роли")


def check_rate(actor):
    now = time.time()
    q = _report_hits[actor]
    while q and now - q[0] > REPORT_WINDOW_S:
        q.popleft()
    if len(q) >= REPORT_LIMIT:
        raise ApiError(429, "rate_limited", "Не больше 5 жалоб в час с одного устройства")
    q.append(now)


def clean_photo(data_url: Optional[str]) -> Optional[str]:
    """Перекодирует фото, удаляя EXIF (геолокация, модель телефона)."""
    if not data_url:
        return None
    if len(data_url) > MAX_PHOTO_B64:
        raise ApiError(413, "photo_too_large", "Фото слишком большое (макс. 8 МБ)")
    try:
        b64 = data_url.split(",", 1)[1] if "," in data_url else data_url
        raw = base64.b64decode(b64)
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        img.thumbnail((1280, 1280))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except ApiError:
        raise
    except Exception:
        raise ApiError(400, "bad_photo", "Не удалось обработать фото")


def on_active_route(plan, crew_id, sid):
    return any(
        st["street_id"] == sid
        for r in plan["routes"] if r["crew_id"] == crew_id
        for st in r["stops"]
    )


class ReportIn(BaseModel):
    lat: float
    lon: float
    kind: str = Field(pattern="^(not_cleared|ice|blocked)$")
    note: str = Field(default="", max_length=500)
    photo: Optional[str] = None


class ReplyIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class PhotoIn(BaseModel):
    data: str = Field(min_length=10)  # data URL


class PlanIn(BaseModel):
    crews: int = Field(3, ge=1, le=20)
    hours: float = Field(8.0, gt=0, le=24)
    ice: bool = False


class ClearIn(BaseModel):
    street_id: int
    reagent_kg: float = Field(0, ge=0)
    photo: Optional[str] = None


class StreetIn(BaseModel):
    street_id: int


class AcceptIn(BaseModel):
    event_id: int


@router.get("/health")
def health():
    return {"ok": True, "cities": len(CITIES)}


@router.get("/cities")
def cities():
    return [
        {"code": c.code, "name": c.name, "center": c.center, "streets": len(c.streets),
         "crews": len(c.crews), "note": c.note}
        for c in CITIES.values()
    ]


@router.get("/crews")
def crews(ctx: Ctx = Depends(get_ctx)):
    return [
        {"id": cid, "name": c["name"], "vehicle_kind": c["vehicle"]["kind"],
         "tracker_id": c["vehicle"]["tracker_id"]}
        for cid, c in sorted(ctx.city.crews.items())
    ]


@router.get("/streets")
def streets(ctx: Ctx = Depends(get_ctx)):
    c = ctx.city
    plan = c.active_plan()
    on_plan = {}
    if plan:
        for r in plan["routes"]:
            for st in r["stops"]:
                on_plan[st["street_id"]] = r["crew_id"]
    return [
        {
            "id": s["id"],
            "name": s["name"],
            "category": s.get("category", "Улица"),
            "district": s["district"],
            "coords": s["coords"],
            "base_priority": s["base_priority"],
            "priority": _priority(c, s),
            "length_km": round(s["length_km"], 3),
            "cleared": s["cleared_at"] is not None,
            "pending": s["pending_at"] is not None,
            "surface": s.get("surface"),
            "cleared_at": s["cleared_at"],
            "open_reports": len(c.open_reports(s["id"])),
            "crew_id": on_plan.get(s["id"]),
        }
        for s in c.streets.values()
    ]


def _priority(c, s):
    from . import planner
    return planner.effective_priority(c, s)


@router.get("/facilities")
def facilities(ctx: Ctx = Depends(get_ctx)):
    return ctx.city.facilities


@router.get("/forecast")
def forecast(ctx: Ctx = Depends(get_ctx)):
    return fc.get_forecast(ctx.city)


# --- жалобы ---------------------------------------------------------

@router.post("/reports")
def create_report(body: ReportIn, ctx: Ctx = Depends(get_ctx)):
    need(ctx, "resident", "akimat")
    if not ctx.actor_id:
        raise ApiError(400, "actor_required", "Нужен заголовок X-Actor-Id")
    check_rate(ctx.actor_id)
    photo = clean_photo(body.photo)
    rep = ctx.city.add_report(body.lat, body.lon, body.kind, body.note, ctx.actor_id, ctx.role, photo=photo)
    return rep


@router.get("/reports")
def list_reports(ctx: Ctx = Depends(get_ctx)):
    need(ctx, "resident", "contractor", "akimat")
    if ctx.role == "akimat":
        return ctx.city.reports
    if ctx.role == "resident":
        return [r for r in ctx.city.reports if r["actor_id"] == ctx.actor_id]
    plan = ctx.city.active_plan()
    if not plan:
        return []
    street_ids = {
        st["street_id"] for r in plan["routes"] if r["crew_id"] == ctx.crew_id for st in r["stops"]
    }
    return [r for r in ctx.city.reports if r["street_id"] in street_ids]


@router.post("/reports/{rid}/accept")
def accept_report(rid: int, ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    r = ctx.city.find_report(rid)
    if r["status"] != "open":
        raise ApiError(409, "bad_state", "Принять можно только открытую жалобу")
    r["status"] = "accepted"
    return r


@router.post("/reports/{rid}/reject")
def reject_report(rid: int, ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    r = ctx.city.find_report(rid)
    if r["status"] != "open":
        raise ApiError(409, "bad_state", "Отклонить можно только открытую жалобу")
    r["status"] = "rejected"
    return r


@router.post("/reports/{rid}/replies")
def reply_report(rid: int, body: ReplyIn, ctx: Ctx = Depends(get_ctx)):
    need(ctx, "resident", "contractor", "akimat")
    return ctx.city.add_reply(rid, ctx.role, body.text)


@router.post("/reports/{rid}/photo")
def report_photo(rid: int, body: PhotoIn, ctx: Ctx = Depends(get_ctx)):
    """Фото к жалобе: data URL, EXIF удаляется."""
    need(ctx, "resident", "akimat")
    return ctx.city.set_report_photo(rid, clean_photo(body.data))


# --- план ------------------------------------------------------------

@router.post("/plans")
def create_plan(body: PlanIn, ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    return ctx.city.create_plan(body.crews, body.hours, body.ice)


@router.post("/plans/auto")
def create_plan_auto(ctx: Ctx = Depends(get_ctx)):
    """Автоплан: параметры берутся из прогноза погоды."""
    need(ctx, "akimat")
    f = fc.get_forecast(ctx.city)
    if not f.get("available"):
        raise ApiError(503, "no_forecast", "Прогноз недоступен — автоплан не построить")
    plan = ctx.city.create_plan(crews=len(ctx.city.crews), hours=8, ice=bool(f.get("ice_risk")))
    plan["auto"] = {
        "level": f.get("level"),
        "snow_cm_24h": f.get("snow_cm_24h"),
        "temp_min_c": f.get("temp_min_c"),
        "ice_risk": bool(f.get("ice_risk")),
        "note": "Режим гололёда включён по прогнозу" if f.get("ice_risk")
                else "Обычный режим, гололёда по прогнозу не ожидается",
    }
    return plan


@router.post("/plans/{pid}/approve")
def approve_plan(pid: int, ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    return ctx.city.approve_plan(pid)


@router.get("/plans/current")
def current_plan(ctx: Ctx = Depends(get_ctx)):
    plan = ctx.city.active_plan()
    if not plan:
        return {"active": False}
    base = {"active": True, "id": plan["id"], "status": plan["status"], "approved_at": plan["approved_at"]}
    if ctx.role == "akimat":
        return {"active": True, **plan}
    if ctx.role == "contractor":
        return {**base, "routes": [r for r in plan["routes"] if r["crew_id"] == ctx.crew_id]}
    return {**base, "covered": plan["covered"]}


# --- уборка и приёмка -------------------------------------------------

@router.post("/clearing")
def clearing(body: ClearIn, ctx: Ctx = Depends(get_ctx)):
    need(ctx, "contractor", "akimat")
    c = ctx.city
    if body.street_id not in c.streets:
        raise ApiError(404, "street_not_found", "Улица не найдена")
    crew_id = None
    if ctx.role == "contractor":
        plan = c.active_plan()
        if not plan or not on_active_route(plan, ctx.crew_id, body.street_id):
            raise ApiError(403, "not_your_street", "Улица не входит в маршрут вашей бригады")
        crew_id = ctx.crew_id
    photo = clean_photo(body.photo)
    return c.submit_clearing(body.street_id, body.reagent_kg, crew_id, ctx.role, photo=photo)


@router.get("/clearing/pending")
def clearing_pending(ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    return ctx.city.pending_acceptances()


@router.post("/clearing/accept")
def clearing_accept(body: AcceptIn, ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    return ctx.city.accept_clearing(body.event_id, ctx.role)


# --- трекеры -----------------------------------------------------------

@router.get("/tracker")
def tracker_state(ctx: Ctx = Depends(get_ctx)):
    need(ctx, "contractor", "akimat")
    plan = ctx.city.active_plan()
    if not plan:
        return {"active": False, "running": False, "positions": [], "suggestions": []}
    elapsed = ctx.city.tracker_elapsed_min(TRACKER_SPEED)
    state = tracker.fleet_state(plan, elapsed)
    state["running"] = ctx.city.tracker_running
    state["elapsed_min"] = round(elapsed, 1)
    if ctx.role == "contractor":
        state["positions"] = [p for p in state["positions"] if p["crew_id"] == ctx.crew_id]
        state["suggestions"] = []
    return {"active": True, **state}


class RunIn(BaseModel):
    run: bool


@router.post("/tracker/run")
def tracker_run(body: RunIn, ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    if not ctx.city.active_plan():
        raise ApiError(404, "no_plan", "Сначала утвердите план")
    ctx.city.tracker_run(body.run)
    return {"running": ctx.city.tracker_running}


@router.post("/tracker/reset")
def tracker_reset(ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    ctx.city.tracker_reset()
    return {"running": False}


@router.post("/tracker/confirm")
def tracker_confirm(body: StreetIn, ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    plan = ctx.city.active_plan()
    if not plan or not any(
        st["street_id"] == body.street_id and not st["done"]
        for r in plan["routes"] for st in r["stops"]
    ):
        raise ApiError(404, "not_in_plan", "Улицы нет в активном плане или она уже выполнена")
    return ctx.city.submit_clearing(body.street_id, None, None, "tracker-confirmed")


# --- районы и ресурсы ---------------------------------------------------

@router.get("/districts")
def districts(ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    return ctx.city.districts()


@router.get("/districts/hint")
def district_hint(ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    return ctx.city.district_hint()


@router.get("/eco/report")
def eco_report(ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    return ctx.city.eco_report()


@router.get("/eco/dashboard")
def eco_dashboard(ctx: Ctx = Depends(get_ctx)):
    need(ctx, "akimat")
    return ctx.city.dashboard()
