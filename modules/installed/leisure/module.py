"""Модуль «Досуг»: погода и окна для моноколеса (Open-Meteo, без ключа), коллекция настолок.

Всё — обычный код; модель получает готовые данные через контекст.
Данные: data/modules/leisure/{config.json, games.json, forecast.json, nudges.json}
"""
import datetime as dt
import json
import re
import time
import urllib.parse
from xml.sax.saxutils import escape

# min_temp is air temperature, min_feels accounts for headwind. Empirically calibrated (Nov 4 ride at +5.7C,
# 3.8 m/s wind, feels ~+3C felt fine). Custom thresholds via /ride or config.json 'ride'.
RIDE = {"min_temp": 5.0, "min_feels": 1.0, "max_wind": 8.0, "max_gust": 14.0, "max_precip_prob": 25,
        "hours": (10, 21), "min_len": 2}
HOURLY = "temperature_2m,precipitation_probability,precipitation,wind_speed_10m,wind_gusts_10m"
DAILY = ("temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max,"
         "wind_speed_10m_max,wind_gusts_10m_max")
GEO = "https://geocoding-api.open-meteo.com/v1/search?"
FORECAST = "https://api.open-meteo.com/v1/forecast?"
DUSTY_DAYS = 30
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def validate_config(config):
    if not all(isinstance(config.get(key, ""), str) for key in ("city", "country")):
        return "city and country must be text"
    lat, lon = (config.get(key) for key in ("lat", "lon"))
    if lat not in (None, "") or lon not in (None, ""):
        try:
            if (isinstance(lat, bool) or isinstance(lon, bool) or
                    not -90 <= float(lat) <= 90 or not -180 <= float(lon) <= 180):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            return "Enter both coordinates (latitude −90…90, longitude −180…180) or leave both blank."
    vehicles = config.get("vehicles", [])
    if not isinstance(vehicles, list) or not all(isinstance(v, str) for v in vehicles):
        return "vehicles must be a list of names"
    ride = config.get("ride", {})
    if not isinstance(ride, dict):
        return "ride must be an object"
    rules = {**RIDE, **ride}
    hours = rules["hours"]
    if (not isinstance(hours, (list, tuple)) or len(hours) != 2 or
            not all(type(h) is int for h in hours) or not 0 <= hours[0] < hours[1] <= 24):
        return "ride.hours must contain a start and end hour (0–24)"
    for key in RIDE.keys() - {"hours"}:
        v = rules[key]
        if type(v) not in (int, float) or not -float("inf") < v < float("inf"):
            return f"ride.{key} must be a finite number"
    if (rules["max_wind"] < 0 or rules["max_gust"] < 0 or
            not 0 <= rules["max_precip_prob"] <= 100 or not 0 < rules["min_len"] <= 24):
        return "Check the ride limits for wind, rain probability (0–100%) and duration (up to 24 h)."
    return None


def feels_like(temp, wind_ms) -> float | None:
    """Ощущаемая температура (охлаждение ветром, формула Environment Canada) при встречном ветре wind_ms м/с.
    Работает при t ≤ 10° и ветре > 4.8 км/ч, иначе возвращает temp."""
    if temp is None:
        return None
    v = (wind_ms or 0) * 3.6
    if temp > 10 or v <= 4.8:
        return temp
    p = v ** 0.16
    return 13.12 + 0.6215 * temp - 11.37 * p + 0.3965 * temp * p


def ride_windows(hourly: dict, rules=RIDE) -> list[tuple[str, int, int, float]]:
    """[(дата, час_начала, час_конца, средняя_темп)] — сухо, тепло (с учётом ветра: ощущаемая ≥ min_temp),
    не ветрено; после дождя ждём 2 часа. Температура в результате — фактическая."""
    times = hourly["time"]
    ok = []
    for i, t in enumerate(times):
        h = int(t[11:13])
        recent_rain = any((hourly["precipitation"][j] or 0) > 0.1 for j in range(max(0, i - 2), i + 1))
        temp = hourly["temperature_2m"][i]
        feels = feels_like(temp, hourly["wind_speed_10m"][i])
        gusts = (hourly.get("wind_gusts_10m") or [None] * len(times))[i]
        good = (rules["hours"][0] <= h < rules["hours"][1]
                and (temp if temp is not None else -99) >= rules["min_temp"]
                and (feels if feels is not None else -99) >= rules.get("min_feels", rules["min_temp"])
                and (gusts is None or gusts <= rules.get("max_gust", 14.0))
                and (hourly["wind_speed_10m"][i] or 99) <= rules["max_wind"]
                and (hourly["precipitation_probability"][i] or 0) <= rules["max_precip_prob"]
                and not recent_rain)
        ok.append(good)
    out, i = [], 0
    while i < len(times):
        if ok[i]:
            j = i
            while j + 1 < len(times) and ok[j + 1] and times[j + 1][:10] == times[i][:10]:
                j += 1
            if j - i + 1 >= rules["min_len"]:
                temps = hourly["temperature_2m"][i:j + 1]
                out.append((times[i][:10], int(times[i][11:13]), int(times[j][11:13]) + 1, sum(temps) / len(temps)))
            i = j + 1
        else:
            i += 1
    return out


def day_label(iso: str, today: dt.date | None = None, lang="ru") -> str:
    today = today or dt.date.today()
    d = dt.date.fromisoformat(iso)
    delta = (d - today).days
    if lang == "en":
        weekday = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[d.weekday()]
        return {0: "today", 1: "tomorrow"}.get(delta, f"{weekday} {d.month:02d}/{d.day:02d}")
    return {0: "сегодня", 1: "завтра"}.get(delta, f"{WEEKDAYS[d.weekday()]} {d.day:02d}.{d.month:02d}")


CARD_W, CARD_H = 1080, 1212  # CARD_H is the height for 4 days


def _deg(v) -> str:
    return "—" if v is None else f"{v:.0f}°"


def wind_line(daily: dict, i: int, lang="ru") -> str | None:
    """«ветер 5 м/с, порывы 9» для дня i; None, если в кэше прогноза ветра нет (старый forecast.json)."""
    w = (daily.get("wind_speed_10m_max") or [None] * (i + 1))[i]
    if w is None:
        return None
    g = (daily.get("wind_gusts_10m_max") or [None] * (i + 1))[i]
    if lang == "en":
        return f"wind up to {w:.0f} m/s" + (f", gusts {g:.0f} m/s" if g is not None else "")
    return f"ветер до {w:.0f} м/с" + (f", порывы {g:.0f}" if g is not None else "")


def feels_note(daily: dict, i: int, lang="ru") -> str | None:
    """«ощущается ~2°», если встречный ветер заметно (≥2°) холоднее дневного максимума."""
    t = daily["temperature_2m_max"][i]
    w = (daily.get("wind_speed_10m_max") or [None] * (i + 1))[i]
    f = feels_like(t, w)
    if f is not None and t is not None and t - f >= 2:
        return f"feels like ~{f:.0f}°" if lang == "en" else f"ощущается ~{f:.0f}°"
    return None


FONT = "Segoe UI Variable Display, Segoe UI, Inter, Arial, sans-serif"
TILE_H, TILE_GAP, CARD_TOP = 208, 24, 252


def _t(v) -> str:
    """Температура для карточки: настоящий минус «−1°», без «-0°»."""
    n = round(v)
    return f"{'−' if n < 0 else ''}{abs(n)}°"


def _text(x, y, size, fill, txt, weight=400, anchor="start") -> str:
    a = "" if anchor == "start" else f' text-anchor="{anchor}"'
    return f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" fill="{fill}"{a}>{escape(str(txt))}</text>'


def _icon(kind: str, cx: float, cy: float) -> str:
    """Нарисованная иконка ~96 px: sun / cloud / rain / snow / wind."""
    g = f'<g transform="translate({cx} {cy})" fill="none" stroke-width="7" stroke-linecap="round" stroke-linejoin="round">'
    cloud = '<path d="M-30 10 H22 A16 16 0 0 0 24 -22 A24 24 0 0 0 -22 -14 A14 14 0 0 0 -30 10 Z" stroke="#94A3B8"/>'
    if kind == "sun":
        rays = "".join(f'<line x1="0" y1="-32" x2="0" y2="-44" transform="rotate({a})"/>' for a in range(0, 360, 45))
        return f'{g}<g stroke="#FBBF24"><circle r="19"/>{rays}</g></g>'
    if kind == "cloud":
        return f'{g}{cloud}</g>'
    if kind == "rain":
        drops = "".join(f'<line x1="{x}" y1="22" x2="{x - 6}" y2="38"/>' for x in (-18, 2, 22))
        return f'{g}<g transform="translate(0 -12)">{cloud}</g><g stroke="#38BDF8">{drops}</g></g>'
    if kind == "snow":
        arms = "".join(f'<line x1="0" y1="-40" x2="0" y2="40" transform="rotate({a})"/>' for a in (0, 60, 120))
        return f'{g}<g stroke="#A5B4FC">{arms}</g></g>'
    waves = ('<path d="M-44 -14 H12 A12 12 0 1 0 0 -26"/><path d="M-44 8 H34 A12 12 0 1 1 22 20"/>'
             '<path d="M-44 30 H0 A10 10 0 1 1 -10 40"/>')
    return f'{g}<g stroke="#5EEAD4">{waves}</g></g>'


def _day_kind(tmax, prob, wind, rules) -> str:
    if (prob or 0) >= 50:
        return "snow" if tmax is not None and tmax <= 0 else "rain"
    if wind is not None and wind > rules["max_wind"]:
        return "wind"
    return "cloud" if (prob or 0) >= 30 else "sun"


def _win_text(wins: list) -> str:
    return ", ".join(f"{a:02d}–{b:02d}" for a, b, _ in wins[:2])


def _headline(days: list, by_day: dict, today: dt.date, lang="ru") -> tuple[str, str]:
    """(текст, цвет): главный вывод словами — когда катаем или что окон нет."""
    for date in days:
        wins = by_day.get(date)
        if wins:
            a, b, _t = max(wins, key=lambda w: w[1] - w[0])
            day = day_label(date, today, lang)
            if lang == "en":
                return f"Ride {day} {a:02d}–{b:02d}", "#34D399"
            return f"{day[:1].upper()}{day[1:]} {a:02d}–{b:02d} — катаем", "#34D399"
    if lang == "en":
        return f"No ride windows ({len(days)}d)", "#F87171"
    return f"Окон нет: {len(days)} дн.", "#F87171"


def weather_rich_card(city: str, daily: dict, hourly: dict, windows: list,
                      vehicles: list[str] | None = None, rules=RIDE,
                      today: dt.date | None = None) -> dict:
    """Структурированная карточка погоды для нативных клиентов (Flutter и др.)."""
    today = today or dt.date.today()
    days = daily["time"][:4]
    by_day: dict[str, list] = {}
    for d, a, b, t in windows:
        by_day.setdefault(d, []).append((a, b, t))
    headline, _ = _headline(days, by_day, today)

    hourly_by_day: dict[str, list[dict]] = {}
    times = hourly.get("time") or []
    temps = hourly.get("temperature_2m") or []
    probs = hourly.get("precipitation_probability") or []
    winds = hourly.get("wind_speed_10m") or []
    for idx, ts in enumerate(times):
        iso = ts[:10]
        if iso not in days:
            continue
        hour = int(ts[11:13])
        if hour not in (6, 9, 12, 15, 18, 21):
            continue
        temp = temps[idx] if idx < len(temps) else None
        wind = winds[idx] if idx < len(winds) else None
        prob = probs[idx] if idx < len(probs) else None
        fl = feels_like(temp, wind)
        hourly_by_day.setdefault(iso, []).append({
            "hour": hour,
            "temp": round(temp, 1) if temp is not None else None,
            "feels": round(fl, 1) if fl is not None else None,
            "precip_prob": int(prob or 0),
            "wind": round(wind, 1) if wind is not None else None,
        })

    day_items = []
    for i, iso in enumerate(days):
        tmin = daily["temperature_2m_min"][i]
        tmax = daily["temperature_2m_max"][i]
        prob = int(daily["precipitation_probability_max"][i] or 0)
        precip = round(float(daily["precipitation_sum"][i] or 0), 1)
        wind = (daily.get("wind_speed_10m_max") or [None] * (i + 1))[i]
        gust = (daily.get("wind_gusts_10m_max") or [None] * (i + 1))[i]
        fl = feels_like(tmax, wind)
        day_items.append({
            "date": iso,
            "label": day_label(iso, today),
            "label_en": day_label(iso, today, "en"),
            "kind": _day_kind(tmax, prob, wind, rules),
            "tmin": round(tmin, 1) if tmin is not None else None,
            "tmax": round(tmax, 1) if tmax is not None else None,
            "feels_max": round(fl, 1) if fl is not None else None,
            "precip_mm": precip,
            "precip_prob": prob,
            "wind_max": round(wind, 1) if wind is not None else None,
            "gust_max": round(gust, 1) if gust is not None else None,
            "windows": [
                {"from": a, "to": b, "temp": round(t, 1)}
                for a, b, t in by_day.get(iso, [])
            ],
            "hourly": hourly_by_day.get(iso, []),
        })

    return {
        "type": "weather_forecast",
        "city": city,
        "headline": headline,
        "headline_en": _headline(days, by_day, today, "en")[0],
        "has_windows": any(by_day.get(d) for d in days),
        "vehicles": list(vehicles or []),
        "days": day_items,
    }


def weather_card(city: str, daily: dict, windows: list, today: dt.date | None = None, rules=RIDE, *, lang="ru") -> str:
    """SVG-карточка 1080 px, тёмная тема: вывод сверху словами, до 4 дней плитками с иконками.
    Только данные кэша (нет поля — нет элемента), без внешних ссылок."""
    today = today or dt.date.today()
    by_day: dict[str, list] = {}
    for date, a, b, t in windows:
        by_day.setdefault(date, []).append((a, b, t))
    n = min(4, len(daily["time"]))
    days = daily["time"][:n]
    height = CARD_TOP + n * (TILE_H + TILE_GAP) - TILE_GAP + 56
    en = lang == "en"
    head, head_color = _headline(days, by_day, today, lang)
    head_size = int(min(92, 960 / (len(head) * 0.56)))
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{CARD_W}" height="{height}" viewBox="0 0 {CARD_W} {height}" '
           f'font-family="{FONT}">',
           '<defs><linearGradient id="bg" x1="0" y1="0" x2="0.4" y2="1"><stop offset="0" stop-color="#0B1220"/>'
           '<stop offset="1" stop-color="#18233A"/></linearGradient></defs>',
           f'<rect width="{CARD_W}" height="{height}" fill="url(#bg)"/>',
           _text(64, 104, 32, "#94A3B8", f"{'Weather' if en else 'Погода'} · {city}", 500),
           _text(64, 128 + head_size, head_size, head_color, head, 700)]
    for i, date in enumerate(days):
        tmax, tmin = daily["temperature_2m_max"][i], daily["temperature_2m_min"][i]
        prob = daily["precipitation_probability_max"][i]
        wind = (daily.get("wind_speed_10m_max") or [None] * n)[i]
        gust = (daily.get("wind_gusts_10m_max") or [None] * n)[i]
        x, y = 56, CARD_TOP + i * (TILE_H + TILE_GAP)
        sub = []
        if tmin is not None:
            sub.append(f"overnight {_t(tmin)}" if en else f"ночью {_t(tmin)}")
        feels = feels_like(tmax, wind)
        if feels is not None and tmax is not None and tmax - feels >= 2:
            sub.append(f"feels like {_t(feels)}" if en else f"днём как {_t(feels)}")
        out.append(f'<rect x="{x}" y="{y}" width="968" height="{TILE_H}" rx="32" fill="#FFFFFF" fill-opacity="0.07"/>')
        out.append(_text(x + 36, y + 70, 48, "#F1F5F9", day_label(date, today, lang).capitalize(), 600))
        if sub:
            out.append(_text(x + 36, y + 114, 28, "#94A3B8", ", ".join(sub)))
        if tmax is not None:
            out.append(_icon(_day_kind(tmax, prob, wind, rules), x + 620, y + 84))
            out.append(_text(x + 932, y + 112, 104, "#A5B4FC" if tmax < 0 else "#F1F5F9", _t(tmax), 700, "end"))
        wins = by_day.get(date, [])
        if wins:
            action = "ride" if en else "катаем"
            out.append(_text(x + 36, y + 176, 32, "#34D399", f"{action} {_win_text(wins)}", 600))
        else:
            out.append(_text(x + 36, y + 176, 32, "#F87171", "no ride windows" if en else "окон нет", 600))
        info = []
        if (prob or 0) >= 30:
            info.append(f"precip. {prob}%" if en else f"осадки {prob}%")
        if wind is not None:
            if en:
                info.append(f"wind {wind:.0f} m/s" + (f", gusts {gust:.0f}" if gust is not None else ""))
            else:
                info.append(f"ветер {wind:.0f} м/с" + (f", порывы {gust:.0f}" if gust is not None else ""))
        if info:
            out.append(_text(x + 932, y + 176, 28, "#94A3B8", " · ".join(info), 400, "end"))
    out.append('</svg>')
    return "".join(out)


def _ride_title(vehicles: list[str] | None, *, plural: bool = True) -> str:
    clean = [str(v).strip() for v in (vehicles or ()) if str(v).strip()]
    base = "Окна для поездок" if plural else "Окно для поездок"
    return f"{base} ({', '.join(clean)})" if clean else base


def build(windows: list[tuple], today: dt.date, now_hour: int = 0, vehicles: list[str] | None = None) -> str | None:
    """Текст сводки или None, если сказать нечего. windows — [(дата, с, по, темп)] из ride_windows."""
    lines = []
    soon = []
    for date, h1, h2, temp in windows:
        delta = (dt.date.fromisoformat(date) - today).days
        if delta == 0 and h2 <= now_hour + 1:
            continue  # Today's window has already ended
        if 0 <= delta <= 1:
            soon.append(f"• {day_label(date, today)} {max(h1, now_hour + 1) if delta == 0 else h1:02d}–{h2:02d}, ~{temp:.0f}°")
    if soon:
        title = _ride_title(vehicles, plural=True) + ":"
        lines.append(title if not lines else "\n" + title)
        lines += soon[:4]
    return "\n".join(lines) or None


def window_events(windows: list[tuple], today: dt.date, now_hour: int, vehicles: list[str] | None = None) -> list[tuple]:
    """События «окно открылось» для подписок: [(ключ, текст)]. Сегодняшние — только ещё не закончившиеся,
    дальше завтра. Ключ дата+часы: одно и то же окно подписки показывают один раз."""
    out = []
    prefix = _ride_title(vehicles, plural=False)
    for date, h1, h2, temp in windows:
        delta = (dt.date.fromisoformat(date) - today).days
        if delta < 0 or delta > 1 or (delta == 0 and h2 <= now_hour + 1):
            continue
        start = max(h1, now_hour + 1) if delta == 0 else h1
        out.append((f"{date}:{h1}-{h2}", f"{prefix}: {day_label(date, today)} {start:02d}–{h2:02d}, ~{temp:.0f}°"))
    return out


def setup(api):
    cfg_path = api.data_dir / "config.json"
    games_path = api.data_dir / "games.json"
    fc_path = api.data_dir / "forecast.json"
    nudges_path = api.data_dir / "nudges.json"

    def load(p, default):
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

    def save(p, data):
        p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

    def settings():
        saved = load(cfg_path, {})
        config = {"city": "", "country": "", "lat": "", "lon": "", "vehicles": [], **saved}
        config["ride"] = {**RIDE, "hours": list(RIDE["hours"]), **(saved.get("ride") or {})}
        # Optional text fields let the app clear an explicit coordinate pair.
        for key in ("lat", "lon"):
            config[key] = "" if config[key] is None else str(config[key])
        return config

    api.provide("config:leisure", settings)
    api.expose("leisure.validate_config", validate_config)

    # --- weather ---
    def get_json(url):
        status, body = api.http("GET", url, timeout=20)
        if status != 200:
            raise RuntimeError(f"HTTP {status}")
        return json.loads(body)

    def lookup_city(name):
        res = get_json(GEO + urllib.parse.urlencode({"name": name, "count": 1, "language": "ru"}))
        return next(iter(res.get("results") or []), None)

    def location(c):
        city = (c.get("city") or "").strip()
        lat, lon = c.get("lat"), c.get("lon")
        return [city, "" if lat is None else str(lat), "" if lon is None else str(lon)]

    def same_location(fc, loc):
        if "location" in fc:
            return fc["location"] == loc
        # Older forecasts predate location keys. A later settings edit invalidates them.
        return not any(loc) or (cfg_path.exists() and cfg_path.stat().st_mtime_ns <= fc_path.stat().st_mtime_ns)

    def forecast(c=None, max_age_s=3 * 3600):
        if c is None:
            c = load(cfg_path, {})
        loc = location(c)
        city, lat, lon = loc
        if not (lat and lon) and not city:
            return None
        fc = load(fc_path, None)
        # Cache with a different schema (older module version) expires immediately so new fields appear without waiting 3 h
        if fc and same_location(fc, loc) and fc.get("fields") == [HOURLY, DAILY] and time.time() - fc["ts"] < max_age_s:
            return fc
        if not (lat and lon):
            hit = lookup_city(city)
            if not hit:
                raise ValueError(f"Не нашёл город «{city}».")
            lat, lon = hit["latitude"], hit["longitude"]
        q = urllib.parse.urlencode({
            "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": 4,
            "wind_speed_unit": "ms", "hourly": HOURLY, "daily": DAILY})
        data = get_json(FORECAST + q)
        fc = {"ts": time.time(), "location": loc, "fields": [HOURLY, DAILY],
              "utc_offset_seconds": data.get("utc_offset_seconds"), "hourly": data["hourly"], "daily": data["daily"]}
        save(fc_path, fc)
        return fc

    def vehicles() -> list[str]:
        raw = load(cfg_path, {}).get("vehicles")
        if not isinstance(raw, list):
            return []
        return [str(v).strip() for v in raw if str(v).strip()]

    def ride_label() -> str:
        vs = vehicles()
        return f"поездок ({', '.join(vs)})" if vs else "поездок на открытом транспорте"

    def forecast_day(fc):
        offset = fc.get("utc_offset_seconds")
        if isinstance(offset, int):
            return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=offset)).date()
        return dt.date.fromisoformat(fc["daily"]["time"][0])

    def forecast_place(c):
        return c.get("city") or (f"{c['lat']}, {c['lon']}" if c.get("lat") not in (None, "") else "")

    def weather_text(place, fc, today, r, wins, lang):
        d = fc["daily"]
        en = lang == "en"
        lines = [f"Weather for {place}:" if en else f"Погода, {place}:"]
        for i, day in enumerate(d["time"]):
            label = day_label(day, today, lang)
            precipitation = "precipitation" if en else "осадки"
            unit = "mm" if en else "мм"
            lines.append(f"• **{label}**: **{_deg(d['temperature_2m_min'][i])}…{_deg(d['temperature_2m_max'][i])}**, "
                         f"{precipitation} {(d['precipitation_sum'][i] or 0):.1f} {unit} ({d['precipitation_probability_max'][i] or 0}%)"
                         + "".join(f", {n}" for n in (wind_line(d, i, lang), feels_note(d, i, lang)) if n))
        if wins:
            if en:
                modes = ", ".join(vehicles())
                title = f"Ride windows ({modes})" if modes else "Ride windows"
                lines.append(f"_{title}: dry, at least {r['min_temp']:g}° (feels like {r['min_feels']:g}° or warmer), "
                             f"wind up to {r['max_wind']:g} m/s:_")
            else:
                lines.append(f"_Окна для {ride_label()} (сухо, от {r['min_temp']:.0f}°, ощущается от {r['min_feels']:.0f}°, "
                             f"ветер до {r['max_wind']:.0f} м/с):_")
            lines += [f"• {day_label(w[0], today, lang)} {w[1]:02d}–{w[2]:02d}, ~{w[3]:.0f}°" for w in wins[:5]]
        else:
            lines.append("_No suitable ride windows in the forecast._" if en else
                         f"_Хороших окон для {ride_label()} в ближайшие дни нет._")
        return "\n".join(lines)

    def rules() -> dict:
        r = {**RIDE, **(load(cfg_path, {}).get("ride") or {})}
        r["hours"] = tuple(r["hours"])
        return r

    def ride_snapshot():
        fc = load(fc_path, None)
        if fc is None or not same_location(fc, location(load(cfg_path, {}))):
            return None
        r = rules()
        return {"ts": fc["ts"], "windows": ride_windows(fc["hourly"], r), "rules": r,
                "city": load(cfg_path, {}).get("city", ""), "vehicles": vehicles()}

    api.provide("ride_snapshot", ride_snapshot)

    def collect(now: dt.datetime) -> tuple[str | None, list[str]]:
        """(текст, замечания по источникам). Замечания — чтобы тишина не выдавала сломанный источник за «нечего сказать»."""
        notes, windows, vehicles = [], [], []
        snap = ride_snapshot()
        if snap is None:
            notes.append("leisure: нет прогноза")
        elif time.time() - snap.get("ts", 0) > 12 * 3600:
            notes.append("leisure: прогноз старше 12 часов")
        else:
            windows = snap.get("windows") or []
            vehicles = snap.get("vehicles") or []
        return build(windows, now.date(), now.hour, vehicles=vehicles), notes

    api.expose("leisure.ride_briefing", collect)

    @api.every(1800, "windows")
    def windows_watch():
        """Для подписки ride_window: новые окна — событием. Без подписки ничего не читает."""
        if "ride_window" not in (api.provided("events_wanted") or []):
            return
        snap = ride_snapshot()
        if snap is None or time.time() - snap.get("ts", 0) > 12 * 3600:
            return  # Stale forecast must not emit events
        now = api.now()
        for key, text in window_events(snap.get("windows") or [], now.date(), now.hour, vehicles=snap.get("vehicles")):
            api.emit("ride_window", text, key)

    if hasattr(api, "directive"):
        @api.directive(
            "weathercard",
            r"^@weathercard(?:[ \t]+(.*))?[ \t]*$",
            """## Карточка погоды
Если владелец спрашивает про погоду и картинка уместна, добавь в самый конец ответа отдельной строкой
@weathercard
(без параметров, не больше одной за ответ). Код сам соберёт ту же карточку на 4 дня, что и /weather, и
пришлёт её владельцу картинкой вместе с твоим ответом. Для вопроса без названия города используй место
и прогноз из данных модуля «Досуг». Если владелец явно спросил о другом городе, не прикладывай карточку
настроенного города. Если прогноза нет, сообщи об этом или уточни город.""",
            no_card_log=True,
        )
        def weathercard_directive(matches):
            if not matches or matches[0].strip():
                return None
            return api.run_command("weather", "")

        @api.directive(
            "transport",
            r"^@transport[ \t]+(add|remove)[ \t]+(\S[^\n]*?)[ \t]*$",
            """## Открытый транспорт
Когда владелец упоминает, на каком открытом транспорте катается (велосипед, моноколесо, самокат, мотоцикл и т. п.),
добавь в конец ответа строку `@transport add <название>` (или `@transport remove <название>`), чтобы модуль погоды
и утренняя сводка учитывали этот транспорт при подборе погодных окон.""",
        )
        def transport_directive(matches):
            c = load(cfg_path, {})
            cur = vehicles()
            notes = []
            for action, raw_name in matches[:4]:
                name = " ".join(raw_name.split())[:40]
                if not name:
                    continue
                if action == "add" and not any(v.casefold() == name.casefold() for v in cur):
                    cur.append(name)
                    notes.append(f"транспорт добавлен: {name}")
                elif action == "remove":
                    nxt = [v for v in cur if v.casefold() != name.casefold()]
                    if len(nxt) != len(cur):
                        cur = nxt
                        notes.append(f"транспорт убран: {name}")
            if notes:
                c["vehicles"] = cur
                save(cfg_path, c)
            return notes

    @api.command("ride", "пороги окон и транспорт: /ride · /ride min_feels 0 · /ride vehicles велосипед, самокат · /ride reset")
    def ride_cmd(args):
        parts = args.split()
        c = load(cfg_path, {})
        if parts[:1] == ["reset"]:
            c.pop("ride", None)
            save(cfg_path, c)
            parts = []
        elif parts[:1] == ["vehicles"]:
            rest = args.strip()[len("vehicles"):].strip()
            if rest.lower() in ("clear", "reset", "-"):
                c["vehicles"] = []
            elif rest:
                c["vehicles"] = [x.strip() for x in rest.split(",") if x.strip()][:10]
            save(cfg_path, c)
            parts = []
        elif len(parts) == 2:
            key, val = parts
            if key not in RIDE or key == "hours":
                return "Можно менять: " + ", ".join(k for k in RIDE if k != "hours")
            try:
                c.setdefault("ride", {})[key] = float(val.replace(",", "."))
            except ValueError:
                return f"Нужно число: /ride {key} 3"
            save(cfg_path, c)
        elif parts:
            return "Пример: /ride min_feels 0 · /ride vehicles велосипед, моноколесо"
        r = rules()
        vs = vehicles()
        v_line = f"Транспорт: {', '.join(vs)}. " if vs else "Транспорт не задан (/ride vehicles ...). "
        return (f"{v_line}Окна для {ride_label()}: {r['hours'][0]:02d}–{r['hours'][1]:02d} ч, от {r['min_len']:.0f} ч подряд; "
                f"min_temp {r['min_temp']:g}° (градусник), min_feels {r['min_feels']:g}° (с ветром), "
                f"max_wind {r['max_wind']:g} м/с, max_gust {r['max_gust']:g} м/с, "
                f"max_precip_prob {r['max_precip_prob']:g}%.")

    @api.command("city", "город для погоды: /city <название>")
    def city(args):
        name = args.strip()
        if not name:
            c = load(cfg_path, {})
            return f"Город: {c.get('city', 'не задан')}"
        h = lookup_city(name)
        if not h:
            return f"Не нашёл город «{name}»."
        c = load(cfg_path, {})
        c.update(city=h["name"], country=h.get("country", ""), lat=h["latitude"], lon=h["longitude"])
        save(cfg_path, c)
        if fc_path.exists():
            fc_path.unlink()
        return f"Город: {h['name']}, {h.get('country', '')}."

    def forecast_reply(lang, *, day_offset=None):
        c = load(cfg_path, {})
        fc = forecast(c)
        if fc is None:
            return "Set a forecast city first: /city <name>" if lang == "en" else "Сначала задай город: /city <название>"
        place, today, r = forecast_place(c), forecast_day(fc), rules()
        wins = ride_windows(fc["hourly"], r)
        text = weather_text(place, fc, today, r, wins, lang)
        if day_offset is not None:
            target = (today + dt.timedelta(days=day_offset)).isoformat()
            daily = fc["daily"]
            if target in daily["time"]:
                i = daily["time"].index(target)
                lo, hi = _deg(daily["temperature_2m_min"][i]), _deg(daily["temperature_2m_max"][i])
                rain = daily["precipitation_probability_max"][i]
                when = day_label(target, today, lang)
                text = (f"{place} {when}: {lo} to {hi}C." if lang == "en" else f"{place}, {when}: от {lo} до {hi}C.")
                if rain is not None:
                    text += (f" Chance of precipitation: {rain}%." if lang == "en" else f" Вероятность осадков: {rain}%.")
                wind = wind_line(daily, i, lang)
                if wind:
                    text += f" {wind.capitalize()}."
        try:  # Card is optional: if rendering fails, keep the text reply
            card = api.card(text, "weather.svg",
                            weather_card(place, fc["daily"], wins, today, r, lang=getattr(api, "ui_language", "ru")))
            card.rich_cards = [weather_rich_card(place, fc["daily"], fc["hourly"], wins, vehicles(), r, today)]
            return card
        except Exception as e:
            detail = "Unable to render card" if lang == "en" else "карточка не собралась"
            return f"{text}\n({detail}: {type(e).__name__})"

    @api.command("weather", "погода на 4 дня и окна для покатушек")
    def weather(_args):
        return forecast_reply(getattr(api, "ui_language", "ru"))

    def default_forecast(query, assistant_name):
        # Match a standalone request only. Named locations, quotes and compound questions stay in chat.
        q = query.casefold().strip().replace("’", "'")
        if "weather" not in q and "forecast" not in q and "погод" not in q and "прогноз" not in q:
            return None
        greeting = r"(?:good (?:morning|afternoon|evening)|hello|hi|hey|доброе утро|добрый (?:день|вечер)|привет)"
        name = re.escape(assistant_name.casefold())
        q = re.sub(rf"^(?:{greeting}\b[\s,!.:–—-]*)?(?:{name}\b[\s,!.:–—-]*)?", "", q)
        q = q.strip(" \t\n?!.,")
        en = re.fullmatch(r"(?:(?:what(?:'s| is| will) |how(?:'s| is) )(?:the )?)?"
                          r"(?:weather|forecast)(?: (?:be )?like)?(?: (?:for )?(today|tomorrow))?", q)
        ru = re.fullmatch(r"(?:(?:какая|какой) (?:будет )?)?(?:(сегодня|завтра) )?"
                          r"(?:погода|прогноз(?: погоды)?)(?: (?:на )?(сегодня|завтра))?", q)
        if not (en or ru) or not forecast_place(load(cfg_path, {})):
            return None
        tomorrow = en.group(1) == "tomorrow" if en else "завтра" in ru.groups()
        try:
            return forecast_reply("en" if en else "ru", day_offset=int(tomorrow))
        except Exception as exc:
            api.log(f"forecast unavailable: {type(exc).__name__}")
            place = forecast_place(load(cfg_path, {}))
            return f"I couldn't get the forecast for {place}." if en else f"Не удалось получить прогноз для {place}."

    api.expose("leisure.default_forecast", default_forecast)

    # --- board games ---
    def games():
        return load(games_path, [])

    def find_game(name):
        n = name.lower().strip()
        gs = games()
        exact = [g for g in gs if g["name"].lower() == n]
        return exact[0] if exact else next((g for g in gs if n in g["name"].lower()), None)

    def game_line(g):
        p = f"{g['min_p']}–{g['max_p']} игр." if g.get("min_p") else ""
        m = f"{g['minutes']} мин" if g.get("minutes") else ""
        last = g.get("last_played") or "не играли"
        return f"{g['name']} ({', '.join(x for x in (p, m) if x) or 'без данных'}; последний раз: {last})"

    def parse_add(args):
        """«Каркассон 2-5 45» → имя, 2, 5, 45. Числа в конце необязательны."""
        parts = args.split()
        minp = maxp = minutes = None
        while parts and any(ch.isdigit() for ch in parts[-1]):
            tok = parts.pop()
            if "-" in tok or "–" in tok:
                a, b = tok.replace("–", "-").split("-", 1)
                minp, maxp = int(a), int(b)
            elif minutes is None and minp is None:
                minutes = int(tok)
            else:
                minp = maxp = int(tok)
        return " ".join(parts), minp, maxp, minutes

    @api.command("games", "настолки: /games, add <имя> [2-4] [60], played <имя>, pick <игроков> [минут], del <имя>")
    def games_cmd(args):
        sub, _, rest = args.strip().partition(" ")
        gs = games()
        if not sub:
            if not gs:
                return "Коллекция пуста. Добавь: /games add Каркассон 2-5 45"
            return f"Коллекция ({len(gs)}):\n" + "\n".join(f"• {game_line(g)}" for g in sorted(gs, key=lambda g: g['name']))
        if sub == "add":
            try:
                name, minp, maxp, minutes = parse_add(rest)
            except ValueError:
                return "Пример: /games add Каркассон 2-5 45"
            if not name:
                return "Пример: /games add Каркассон 2-5 45"
            g = find_game(name)
            if g and g["name"].lower() == name.lower():
                g.update({k: v for k, v in (("min_p", minp), ("max_p", maxp), ("minutes", minutes)) if v})
            else:
                gs.append({"name": name, "min_p": minp, "max_p": maxp, "minutes": minutes, "last_played": ""})
            save(games_path, gs)
            return "Записал: " + game_line(find_game(name))
        if sub in ("played", "del"):
            g = find_game(rest)
            if not g:
                return f"Нет в коллекции: «{rest}»"
            if sub == "del":
                save(games_path, [x for x in gs if x["name"] != g["name"]])
                return f"Убрал {g['name']}."
            for x in gs:
                if x["name"] == g["name"]:
                    x["last_played"] = dt.date.today().isoformat()
            save(games_path, gs)
            return f"Отметил партию в {g['name']}."
        if sub == "pick":
            nums = [int(x) for x in rest.split() if x.isdigit()]
            if not nums:
                return "Пример: /games pick 3 60 (игроков, минут)"
            players, minutes = nums[0], (nums[1] if len(nums) > 1 else None)
            fit = [g for g in gs if (not g.get("min_p") or g["min_p"] <= players <= g["max_p"])
                   and (not minutes or not g.get("minutes") or g["minutes"] <= minutes)]
            if not fit:
                return "Под такие условия в коллекции ничего нет."
            fit.sort(key=lambda g: g.get("last_played") or "")  # Least recently played first
            return "Подойдёт (давно не играли — выше):\n" + "\n".join(f"• {game_line(g)}" for g in fit[:5])
        return "Подкоманды: add, played, pick, del"

    # --- initiative: at most one message per day; core limits govern the rest ---
    @api.daily(12, "forecast_refresh", every_s=1800, state_file="forecast_schedule.json")
    def forecast_refresh(now):
        fc = forecast()  # Refresh forecast and emit a signal for tomorrow's window
        if fc and hasattr(api, "signal"):
            tomorrow = (now.date() + dt.timedelta(days=1)).isoformat()
            wins = [w for w in ride_windows(fc["hourly"], rules()) if w[0] == tomorrow]
            if wins:
                w = max(wins, key=lambda x: x[2] - x[1])
                api.signal(
                    "ride",
                    f"Завтра {w[1]:02d}–{w[2]:02d} сухо и ~{w[3]:.0f}° — окно для {ride_label()}.",
                    key=f"ride:{tomorrow}",
                )

    @api.weekly(4, 15, "games_nudge", every_s=1800, state_file="games_schedule.json")
    def games_nudge(now):
        if not api.suggestions_allowed():
            return False
        dusty = [g for g in games() if not g.get("last_played") or
                 (now.date() - dt.date.fromisoformat(g["last_played"])).days > DUSTY_DAYS]
        if dusty:
            g = sorted(dusty, key=lambda g: g.get("last_played") or "")[0]
            api.notify(f"Пятница. {g['name']} давно не доставали — может, на выходных?")

    KEYS_WEATHER = ("погод", "прогноз", "покат", "колес", "велосип", "самокат", "мотоцикл", "транспорт", "выходн", "вечер", "прогул", "дожд", "улиц")
    english_weather = re.compile(
        r"\b(weather|forecast|temperatures?|rains?|raining|rainy|snow|snowing|snowy|sunny|windy|"
        r"umbrella|how (?:hot|cold|warm)|(?:hot|cold|warm) (?:outside|today|tomorrow))\b"
    )
    KEYS_GAMES = ("настол", "сыгра", "поигра", "игр на", "партию", "компани", "выходн", "вечер")

    @api.context
    def leisure_context(query):
        q = query.lower()
        parts = []
        english = english_weather.search(q)
        if english or any(k in q for k in KEYS_WEATHER):
            c = load(cfg_path, {})
            place = forecast_place(c)
            try:
                fc = forecast(c)
                if fc is None:
                    w = "Forecast location is unset. Ask the owner for a city (/city)."
                else:
                    r = rules()
                    w = weather_text(place, fc, forecast_day(fc), r, ride_windows(fc["hourly"], r), "en" if english else "ru")
            except Exception as e:  # Network unavailable — do not break the dialog
                w = f"Forecast unavailable for {place}: {type(e).__name__}."
            parts.append("For a weather question without an explicit city, use the owner's configured forecast "
                         "location and the Open-Meteo data below. The device timezone does not select a city.\n" + w)
        if any(k in q for k in KEYS_GAMES):
            gs = games()
            parts.append("Настолки владельца:\n" + "\n".join(f"- {game_line(g)}" for g in gs)
                         if gs else "Коллекция настолок пока не заведена (/games add).")
        return "\n\n".join(parts) or None
