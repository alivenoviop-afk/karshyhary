# Модель данных: Karshyhary

СУБД: PostgreSQL 16 + PostGIS. Все геометрии в EPSG:4326 (WGS 84). Длины считаются через `geography`.

## Принципы

1. **Нет булева флага «расчищено».** Состояние улицы вычисляется из событий: последняя уборка (`clearing_event`) сравнивается с началом последнего снегопада (`snow_event`). Так улица сама «снова становится грязной» после нового снега.
2. **Жалобы и уборка разделены.** `report` описывает проблему от жителя или инспектора, `clearing_event` описывает факт работы техники. Жалоба закрывается, когда есть подтверждённая уборка.
3. **План неизменяем после запуска.** `plan` и `plan_stop` фиксируют, что было запланировано. Фактическое исполнение пишется в `clearing_event`, поэтому план и факт можно сравнить.
4. **Экологические коэффициенты в таблице, а не в коде.** Отчёт для акимата можно пересчитать при смене нормы.

---

## ER-диаграмма

```mermaid
erDiagram
    district ||--o{ street_segment : contains
    street_segment ||--o{ facility : "критичный объект рядом"
    depot ||--o{ vehicle : houses
    depot ||--o{ crew : based_at
    depot ||--o{ warehouse_stock : stores
    crew ||--o{ plan_route : runs
    vehicle ||--o{ plan_route : uses
    plan ||--o{ plan_route : contains
    plan_route ||--o{ plan_stop : visits
    street_segment ||--o{ plan_stop : planned_on
    street_segment ||--o{ report : about
    street_segment ||--o{ clearing_event : cleared_by
    plan_stop |o--o{ clearing_event : executed_as
    snow_event ||--o{ plan : triggers
    weather_snapshot ||--o{ snow_event : detected_in
    app_user ||--o{ report : submits
    app_user ||--o{ plan : creates
```

---

## Справочники

### district
Районы города (для отчётов акимату).

| Поле | Тип | Описание |
|---|---|---|
| id | serial PK | |
| name_ru | text not null | |
| name_kk | text | Казахское название |
| geom | geometry(MultiPolygon, 4326) | Граница района |

### depot
Места базирования техники (ПЧ, гаражи).

| Поле | Тип | Описание |
|---|---|---|
| id | serial PK | |
| name | text not null | |
| geom | geometry(Point, 4326) not null | Точка выезда |

### vehicle
Единица техники.

| Поле | Тип | Описание |
|---|---|---|
| id | serial PK | |
| depot_id | int FK → depot | |
| kind | vehicle_kind not null | `plow`, `salt_spreader`, `combi`, `loader` |
| plate | text unique | Госномер |
| speed_kmh | numeric(4,1) not null | Рабочая скорость |
| fuel_l_per_km | numeric(5,3) not null | Расход в работе |
| reagent_capacity_kg | int | 0 для плуга без распределителя |
| status | vehicle_status not null default 'active' | `active`, `maintenance`, `offline` |

### crew
Бригада (водитель и помощник) на смене.

| Поле | Тип | Описание |
|---|---|---|
| id | serial PK | |
| depot_id | int FK → depot | |
| name | text not null | |
| shift_hours | numeric(4,1) not null default 8 | |

### warehouse_stock
Остатки реагентов на складе депо.

| Поле | Тип | Описание |
|---|---|---|
| depot_id | int FK → depot | PK вместе с reagent |
| reagent | reagent_kind | `salt`, `sand`, `brine` |
| quantity_kg | numeric(12,1) not null | |
| updated_at | timestamptz not null | |

**PK:** (depot_id, reagent).

### facility
Критичные объекты, которые поднимают приоритет улицы.

| Поле | Тип | Описание |
|---|---|---|
| id | serial PK | |
| kind | facility_kind not null | `hospital`, `school`, `kindergarten`, `bus_stop`, `other` |
| name | text | |
| geom | geometry(Point, 4326) not null | |

Приоритет улицы складывается из критичных объектов в радиусе 50 м, см. раздел «Приоритет».

---

## Улично-дорожная сеть

### street_segment
Участок улицы. Источник: OpenStreetMap, при необходимости вручную.

| Поле | Тип | Описание |
|---|---|---|
| id | bigserial PK | |
| osm_id | bigint unique | Для синхронизации с OSM |
| name_ru | text | |
| name_kk | text | |
| district_id | int FK → district | |
| geom | geometry(LineString, 4326) not null | |
| length_m | numeric(9,1) not null | Вычисляется при загрузке: `ST_Length(geom::geography)` |
| base_priority | smallint not null default 1 | 1 местная, 2 основная, 3 критичная (CHECK 1..3) |
| surface | surface_kind default 'asphalt' | `asphalt`, `gravel`, `yard`, `pedestrian` |
| last_cleared_at | timestamptz | Обновляется триггером или сервисом по `clearing_event` |
| updated_at | timestamptz not null default now() | |

**Индексы:** GIST по `geom`, btree по `district_id`, `base_priority`.

### Приоритет (вычисляется, не хранится)

```
effective_priority = min(3,
    base_priority
    + 1  если есть facility в радиусе 50 м (hospital/school/kindergarten)
    + 0.5 если есть открытые report в статусе open за последние 6 часов
)
```

Реализуется как представление `v_segment_priority`, чтобы не дублировать логику в коде.

### Состояние улицы (вычисляется)

```
needs_clearing = (last_cleared_at IS NULL OR last_cleared_at < current_snow_start)
                 OR EXISTS (open report on segment)
```

`current_snow_start` берётся из последнего `snow_event`. Представление `v_segment_state` отдаёт `needs_clearing` и причину.

---

## Погода и события

### weather_snapshot
Запись прогноза или факта, полученная из Open-Meteo.

| Поле | Тип | Описание |
|---|---|---|
| id | bigserial PK | |
| point | geometry(Point, 4326) | Точка запроса (центр города или район) |
| fetched_at | timestamptz not null | Когда получен |
| valid_from | timestamptz not null | Начало прогнозного окна |
| horizon_h | smallint not null | Горизонт прогноза, часов |
| snowfall_cm | numeric(5,2) | Сумма за окно |
| temp_min_c | numeric(4,1) | |
| source | text not null default 'open-meteo' | |

**Индекс:** (point, valid_from desc). Нужен для кэша: повторный запрос в пределах 30 минут не идёт в API.

### snow_event
Непрерывный период снегопада или гололёда. Главный триггер для пересчёта состояния улиц.

| Поле | Тип | Описание |
|---|---|---|
| id | bigserial PK | |
| started_at | timestamptz not null | |
| ended_at | timestamptz | NULL, пока идёт |
| level | alert_level not null | `low`, `medium`, `high` |
| ice_risk | boolean not null default false | Влияет на норму соли |
| weather_snapshot_id | bigint FK → weather_snapshot | Из какого прогноза создано |

Правило: новый `snow_event` открывается, если предыдущий закрыт более 6 часов назад или уровень вырос.

---

## Жалобы и ввод данных

### app_user
Минимальная модель ролей.

| Поле | Тип | Описание |
|---|---|---|
| id | serial PK | |
| role | user_role not null | `citizen`, `inspector`, `dispatcher`, `admin` |
| login | text unique | Для инспекторов и диспетчеров |
| telegram_hash | text unique | Для граждан: хэш ID Telegram, без телефона |
| created_at | timestamptz not null default now() | |

### report
Жалоба на непрочищенный участок или проблему.

| Поле | Тип | Описание |
|---|---|---|
| id | bigserial PK | |
| created_at | timestamptz not null default now() | |
| created_by | int FK → app_user | NULL для анонимного ввода с карты |
| source | report_source not null | `citizen`, `inspector`, `system` |
| kind | report_kind not null | `not_cleared`, `ice`, `blocked` |
| geom | geometry(Point, 4326) not null | Где поставлена точка |
| segment_id | bigint FK → street_segment | Вычисляется `ST_ClosestPoint` в радиусе 30 м |
| note | text | Комментарий |
| photo_path | text | Путь в хранилище, EXIF удалён |
| status | report_status not null default 'open' | `open`, `resolved`, `rejected` |
| resolved_at | timestamptz | |
| resolved_by_event_id | bigint FK → clearing_event | Закрывается фактом уборки |

**Индексы:** GIST по `geom`, btree по `(segment_id, status)`.

**Приватность:** фото без EXIF, телефон не хранится, координата хранится только для построения адреса, а не для персонального профиля.

---

## Планирование и факт

### plan
Один план работ на смену или на снегопад.

| Поле | Тип | Описание |
|---|---|---|
| id | bigserial PK | |
| created_at | timestamptz not null default now() | |
| created_by | int FK → app_user | |
| snow_event_id | bigint FK → snow_event | Для какого снегопада построен |
| crews_count | smallint not null | |
| shift_hours | numeric(4,1) not null | |
| ice_mode | boolean not null default false | Норма соли 25 г/м вместо 10 |
| status | plan_status not null default 'draft' | `draft`, `active`, `completed`, `cancelled` |
| recommended_crews | smallint | Рассчитано системой |
| uncovered_count | int | Улиц, которые не вошли в план |
| km_total | numeric(9,2) | |
| fuel_l | numeric(9,2) | |
| co2_kg | numeric(10,2) | |
| salt_kg | numeric(10,2) | |

### plan_route
Маршрут одной бригады с одной техникой внутри плана.

| Поле | Тип | Описание |
|---|---|---|
| id | bigserial PK | |
| plan_id | bigint FK → plan | ON DELETE CASCADE |
| crew_id | int FK → crew | |
| vehicle_id | int FK → vehicle | |
| total_km | numeric(8,2) | |
| total_hours | numeric(5,2) | |

### plan_stop
Одна улица в маршруте.

| Поле | Тип | Описание |
|---|---|---|
| id | bigserial PK | |
| plan_route_id | bigint FK → plan_route | ON DELETE CASCADE |
| seq | smallint not null | Порядок |
| segment_id | bigint FK → street_segment | |
| reversed | boolean not null default false | Направление обхода |
| priority_at_plan | numeric(3,1) not null | Зафиксированный приоритет |
| deadhead_km | numeric(6,2) | Холостой пробег до улицы |
| service_km | numeric(6,2) | Длина обработки |
| planned_start | timestamptz | |
| planned_end | timestamptz | |

**UNIQUE:** (plan_route_id, seq). Правило «улица в одном плане встречается один раз» через UNIQUE в БД не выразить (связь через plan_route), поэтому проверяет сервис при сохранении плана.

### clearing_event
Факт уборки. Единственный источник правды для «расчищено».

| Поле | Тип | Описание |
|---|---|---|
| id | bigserial PK | |
| segment_id | bigint FK → street_segment not null | |
| plan_stop_id | bigint FK → plan_stop | NULL, если уборка внеплановая |
| vehicle_id | int FK → vehicle | |
| crew_id | int FK → crew | |
| started_at | timestamptz not null | |
| finished_at | timestamptz not null | |
| completed | boolean not null default true | false, если бригада не завершила участок |
| reagent_kg | numeric(8,2) | Фактически распределено |
| recorded_by | int FK → app_user | |

**Правило:** при вставке `completed = true` сервис обновляет `street_segment.last_cleared_at` и закрывает связанные `report` (`status = 'resolved'`).

---

## Конфигурация

### eco_factor
Коэффициенты для расчёта. Все допущения из README попадают сюда.

| Поле | Тип | Описание |
|---|---|---|
| key | text PK | Например `co2_per_l_diesel`, `salt_g_per_m_snow` |
| value | numeric not null | |
| unit | text not null | `kg/l`, `g/m`, `km/h` |
| source | text | Откуда взято или «оценка» |
| valid_from | date not null default current_date | Для версионирования норм |

Стартовые значения:

| key | value | unit | source |
|---|---|---|---|
| co2_per_l_diesel | 2.68 | kg/l | стандартный коэффициент |
| salt_g_per_m_snow | 10 | g/m | оценка, уточнить по регламенту |
| salt_g_per_m_ice | 25 | g/m | оценка, уточнить по регламенту |
| overhead_factor | 1.3 | — | учёт разворотов и перерывов |

---

## DDL: основные таблицы

```sql
CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TYPE vehicle_kind   AS ENUM ('plow', 'salt_spreader', 'combi', 'loader');
CREATE TYPE vehicle_status AS ENUM ('active', 'maintenance', 'offline');
CREATE TYPE reagent_kind   AS ENUM ('salt', 'sand', 'brine');
CREATE TYPE facility_kind  AS ENUM ('hospital', 'school', 'kindergarten', 'bus_stop', 'other');
CREATE TYPE surface_kind   AS ENUM ('asphalt', 'gravel', 'yard', 'pedestrian');
CREATE TYPE alert_level    AS ENUM ('low', 'medium', 'high');
CREATE TYPE user_role      AS ENUM ('citizen', 'inspector', 'dispatcher', 'admin');
CREATE TYPE report_source  AS ENUM ('citizen', 'inspector', 'system');
CREATE TYPE report_kind    AS ENUM ('not_cleared', 'ice', 'blocked');
CREATE TYPE report_status  AS ENUM ('open', 'resolved', 'rejected');
CREATE TYPE plan_status    AS ENUM ('draft', 'active', 'completed', 'cancelled');

CREATE TABLE district (
  id       serial PRIMARY KEY,
  name_ru  text NOT NULL,
  name_kk  text,
  geom     geometry(MultiPolygon, 4326)
);

CREATE TABLE depot (
  id    serial PRIMARY KEY,
  name  text NOT NULL,
  geom  geometry(Point, 4326) NOT NULL
);

CREATE TABLE vehicle (
  id                   serial PRIMARY KEY,
  depot_id             int REFERENCES depot(id),
  kind                 vehicle_kind NOT NULL,
  plate                text UNIQUE,
  speed_kmh            numeric(4,1) NOT NULL,
  fuel_l_per_km        numeric(5,3) NOT NULL,
  reagent_capacity_kg  int NOT NULL DEFAULT 0,
  status               vehicle_status NOT NULL DEFAULT 'active'
);

CREATE TABLE crew (
  id           serial PRIMARY KEY,
  depot_id     int REFERENCES depot(id),
  name         text NOT NULL,
  shift_hours  numeric(4,1) NOT NULL DEFAULT 8
);

CREATE TABLE warehouse_stock (
  depot_id     int REFERENCES depot(id),
  reagent      reagent_kind,
  quantity_kg  numeric(12,1) NOT NULL,
  updated_at   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (depot_id, reagent)
);

CREATE TABLE facility (
  id    serial PRIMARY KEY,
  kind  facility_kind NOT NULL,
  name  text,
  geom  geometry(Point, 4326) NOT NULL
);
CREATE INDEX facility_geom_idx ON facility USING GIST (geom);

CREATE TABLE street_segment (
  id               bigserial PRIMARY KEY,
  osm_id           bigint UNIQUE,
  name_ru          text,
  name_kk          text,
  district_id      int REFERENCES district(id),
  geom             geometry(LineString, 4326) NOT NULL,
  length_m         numeric(9,1) NOT NULL,
  base_priority    smallint NOT NULL DEFAULT 1 CHECK (base_priority BETWEEN 1 AND 3),
  surface          surface_kind NOT NULL DEFAULT 'asphalt',
  last_cleared_at  timestamptz,
  updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX street_segment_geom_idx ON street_segment USING GIST (geom);
CREATE INDEX street_segment_district_idx ON street_segment (district_id);

CREATE TABLE weather_snapshot (
  id          bigserial PRIMARY KEY,
  point       geometry(Point, 4326) NOT NULL,
  fetched_at  timestamptz NOT NULL,
  valid_from  timestamptz NOT NULL,
  horizon_h   smallint NOT NULL,
  snowfall_cm numeric(5,2),
  temp_min_c  numeric(4,1),
  source      text NOT NULL DEFAULT 'open-meteo'
);
CREATE INDEX weather_snapshot_valid_idx ON weather_snapshot (valid_from DESC);

CREATE TABLE snow_event (
  id                  bigserial PRIMARY KEY,
  started_at          timestamptz NOT NULL,
  ended_at            timestamptz,
  level               alert_level NOT NULL,
  ice_risk            boolean NOT NULL DEFAULT false,
  weather_snapshot_id bigint REFERENCES weather_snapshot(id)
);

CREATE TABLE app_user (
  id             serial PRIMARY KEY,
  role           user_role NOT NULL,
  login          text UNIQUE,
  telegram_hash  text UNIQUE,
  created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE report (
  id                    bigserial PRIMARY KEY,
  created_at            timestamptz NOT NULL DEFAULT now(),
  created_by            int REFERENCES app_user(id),
  source                report_source NOT NULL,
  kind                  report_kind NOT NULL,
  geom                  geometry(Point, 4326) NOT NULL,
  segment_id            bigint REFERENCES street_segment(id),
  note                  text,
  photo_path            text,
  status                report_status NOT NULL DEFAULT 'open',
  resolved_at           timestamptz,
  resolved_by_event_id  bigint
);
CREATE INDEX report_geom_idx ON report USING GIST (geom);
CREATE INDEX report_segment_status_idx ON report (segment_id, status);

CREATE TABLE plan (
  id                  bigserial PRIMARY KEY,
  created_at          timestamptz NOT NULL DEFAULT now(),
  created_by          int REFERENCES app_user(id),
  snow_event_id       bigint REFERENCES snow_event(id),
  crews_count         smallint NOT NULL,
  shift_hours         numeric(4,1) NOT NULL,
  ice_mode            boolean NOT NULL DEFAULT false,
  status              plan_status NOT NULL DEFAULT 'draft',
  recommended_crews   smallint,
  uncovered_count     int,
  km_total            numeric(9,2),
  fuel_l              numeric(9,2),
  co2_kg              numeric(10,2),
  salt_kg             numeric(10,2)
);

CREATE TABLE plan_route (
  id           bigserial PRIMARY KEY,
  plan_id      bigint NOT NULL REFERENCES plan(id) ON DELETE CASCADE,
  crew_id      int REFERENCES crew(id),
  vehicle_id   int REFERENCES vehicle(id),
  total_km     numeric(8,2),
  total_hours  numeric(5,2)
);

CREATE TABLE plan_stop (
  id              bigserial PRIMARY KEY,
  plan_route_id   bigint NOT NULL REFERENCES plan_route(id) ON DELETE CASCADE,
  seq             smallint NOT NULL,
  segment_id      bigint NOT NULL REFERENCES street_segment(id),
  reversed        boolean NOT NULL DEFAULT false,
  priority_at_plan numeric(3,1) NOT NULL,
  deadhead_km     numeric(6,2),
  service_km      numeric(6,2),
  planned_start   timestamptz,
  planned_end     timestamptz,
  UNIQUE (plan_route_id, seq)
);

CREATE TABLE clearing_event (
  id            bigserial PRIMARY KEY,
  segment_id    bigint NOT NULL REFERENCES street_segment(id),
  plan_stop_id  bigint REFERENCES plan_stop(id),
  vehicle_id    int REFERENCES vehicle(id),
  crew_id       int REFERENCES crew(id),
  started_at    timestamptz NOT NULL,
  finished_at   timestamptz NOT NULL,
  completed     boolean NOT NULL DEFAULT true,
  reagent_kg    numeric(8,2),
  recorded_by   int REFERENCES app_user(id),
  CHECK (finished_at >= started_at)
);
CREATE INDEX clearing_event_segment_idx ON clearing_event (segment_id, finished_at DESC);

ALTER TABLE report
  ADD CONSTRAINT report_resolved_fk FOREIGN KEY (resolved_by_event_id) REFERENCES clearing_event(id);

CREATE TABLE eco_factor (
  key         text PRIMARY KEY,
  value       numeric NOT NULL,
  unit        text NOT NULL,
  source      text,
  valid_from  date NOT NULL DEFAULT current_date
);
```

---

## Что меняется относительно текущего кода

| Сейчас в `main.py` | В модели |
|---|---|
| `cleared: bool` у улицы | `street_segment.last_cleared_at` + `snow_event` |
| `REPORTS` список с `closed` | таблица `report` со статусом |
| `effective_priority` в коде | представление `v_segment_priority` |
| Коэффициенты в константах | таблица `eco_factor` |
| Нет плана в БД | `plan`, `plan_route`, `plan_stop` |
| Нет факта | `clearing_event` |

---

## Открытые решения

1. **Один город или несколько?** Если несколько, `district` нужно будет привязать к `city`. Сейчас заложен один город.
2. **Нужна ли история техники** (ТО, поломки)? Сейчас `vehicle.status` достаточно. Отдельная таблица `maintenance` понадобится позже.
3. **Фото жалоб в БД или в S3-совместимом хранилище?** Сейчас хранится путь. Для хакатона достаточно локальной папки.
4. **Хранение `weather_snapshot`:** сейчас кэш на 30 минут. Если нужна аналитика по сезонам, таблица будет расти, и понадобится партиционирование по месяцу.
