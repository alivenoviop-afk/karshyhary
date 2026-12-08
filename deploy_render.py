"""Деплой Karshyhary на Render через API.

Использование:
    $env:RENDER_API_KEY = "<ключ>"
    python deploy_render.py

Ключ: Render Dashboard -> Account Settings -> API Keys (+ Create API Key).
Требуется установленный Render GitHub App на репозитории (первый запуск может
попросить подтверждение на github.com/alivenoviop-afk/karshyhary/settings/installations).
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

API = "https://api.render.com/v1"
REPO = "alivenoviop-afk/karshyhary"
NAME = "karshyhary"
KEY = os.environ.get("RENDER_API_KEY", "").strip()

if not KEY:
    sys.exit("Нет RENDER_API_KEY")


def call(method, path, body=None):
    req = urllib.request.Request(
        API + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode()[:600]
        sys.exit(f"Render API {e.code}: {detail}")


def as_list(resp, *keys):
    """Render API: список элементов вида {cursor, <key>: {...}} либо объект с ключом."""
    if isinstance(resp, dict):
        for k in keys:
            if k in resp:
                v = resp[k]
                return v if isinstance(v, list) else [v]
        return []
    out = []
    for item in resp:
        if isinstance(item, dict):
            for k in keys:
                if k in item:
                    out.append(item[k])
                    break
            else:
                out.append(item)
    return out


# 1. владелец аккаунта
owners = as_list(call("GET", "/owners"), "owner", "owners")
if not owners:
    sys.exit("Не найден владелец аккаунта Render: проверьте ключ")
owner_id = owners[0]["id"]
print("owner:", owners[0].get("name") or owner_id)

# 2. уже есть сервис?
services = as_list(call("GET", f"/services?ownerId={owner_id}&name={NAME}"), "service", "services")
if services:
    svc = services[0]
    print("сервис уже существует:", svc["id"])
else:
    payload = {
        "type": "web_service",
        "name": NAME,
        "ownerId": owner_id,
        "repo": "https://github.com/" + REPO,
        "branch": "main",
        "envVars": [{"key": "TRACKER_SPEED", "value": "60"}],
        "serviceDetails": {
            "runtime": "docker",
            "plan": "free",
            "healthCheckPath": "/api/health",
            "envSpecificDetails": {"dockerfilePath": "./Dockerfile"},
        },
    }
    print("создаю сервис...")
    resp = call("POST", "/services", payload)
    svc = resp.get("service", resp)
    if "deployId" in resp:
        print("deployId:", resp["deployId"])
    print("создан:", svc.get("id"))

svc_id = svc["id"]

# 3. запуск деплоя (если сервис есть, но деплой не идёт)
deploys = as_list(call("GET", f"/services/{svc_id}/deploys?limit=1"), "deploy", "deploys")
if not deploys or (deploys[0].get("status") or deploys[0].get("state")) not in ("build_in_progress", "update_in_progress"):
    print("запускаю первый деплой...")
    call("POST", f"/services/{svc_id}/deploys", {"clearCache": "do_not_clear"})

# 4. ждём готовности (build ~3-7 минут)
print("ждём сборку (до 10 минут)...")
for i in range(60):
    time.sleep(10)
    deploys = as_list(call("GET", f"/services/{svc_id}/deploys?limit=1"), "deploy", "deploys")
    if not deploys:
        print(f"  [{i * 10}s] деплоев нет")
        continue
    d = deploys[0]
    status = d.get("status") or d.get("state") or str(d)[:80]
    print(f"  [{i * 10}s] {status}")
    if status == "live":
        break
    if status in ("build_failed", "update_failed", "canceled"):
        sys.exit(f"Деплой не прошёл: {status}")

svc = call("GET", f"/services/{svc_id}")
if "service" in svc:
    svc = svc["service"]
url = (svc.get("serviceDetails") or {}).get("url") or svc.get("url")
print("\nГОТОВО, постоянная ссылка:", url)

# 5. проверка
try:
    with urllib.request.urlopen(url + "/api/health", timeout=30) as r:
        print("health:", r.status, r.read().decode()[:80])
except Exception as e:
    print("health-check:", e)
