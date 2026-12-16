from datetime import datetime, timedelta
from math import isfinite
from zoneinfo import ZoneInfo


# Fields present in the signed phone's WeatherReadings payload. Only direct
# measurements belong here. Do not infer derived values or answer advice.
CURRENT_FIELDS = {
    'humidity': ('humidity_pct', 'percent', 0, 100),
    'cloud_cover': ('cloud_pct', 'percent', 0, 100),
    'wind_speed': ('wind_mph', 'miles per hour', 0, 400),
    'visibility': ('visibility_miles', 'miles', 0, 500),
    'uv_index': ('uv_index', '', 0, 100),
    'feels_like': ('feels_F', 'degrees Fahrenheit', -200, 250),
    'dew_point': ('dewpoint_F', 'degrees Fahrenheit', -200, 250),
}
SOLAR_FIELDS = {'sunrise', 'sunset'}


def direct_fields(value):
    """Restrict direct display to a single place and unqualified data retrieval."""
    if (value.get('direct') is not True or value.get('units', True) is not None
            or value.get('time_detail', True) is not None
            or not isinstance(value.get('places'), list) or len(value['places']) != 1):
        return None
    period, metrics = value.get('period'), value.get('metrics')
    if not isinstance(metrics, list) or not metrics or not all(isinstance(m, str) for m in metrics):
        return None
    if ((period == 'now' and set(metrics) <= CURRENT_FIELDS.keys())
            or (period in ('today', 'tomorrow') and set(metrics) <= SOLAR_FIELDS)):
        return dict(period=period, metrics=list(dict.fromkeys(metrics)))


def direct_reading(request, readings):
    """Use the phone's local clock and column names. Missing evidence needs full interpretation."""
    fields = request.get('direct_fields')
    if not fields or len(readings) != 1:
        return None
    data = readings[0]
    try:
        zone = ZoneInfo(data['timezone'])

        def local(raw):
            stamp = datetime.fromisoformat(raw.replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                raise ValueError('No time zone')
            return stamp.astimezone(zone)

        now = local(data['local_now'])
        period = fields['period']
        parts = []
        if period == 'now':
            current = data['current']
            if abs((now - local(current['time'])).total_seconds()) > 3600:
                return None
            for name in fields['metrics']:
                key, unit, low, high = CURRENT_FIELDS[name]
                value = current[key]
                if type(value) not in (float, int) or not isfinite(value) or not low <= value <= high:
                    return None
                parts.append(f"{name.replace('_', ' ')} {value:g} {unit}".rstrip())
        else:
            day = now.date() + timedelta(days={'today': 0, 'tomorrow': 1}[period])
            cols = data['daily_columns']
            if not isinstance(cols, list) or len(set(cols)) != len(cols):
                return None
            rows = [row for row in data['daily'] if isinstance(row, list) and len(row) == len(cols)
                    and local(row[cols.index('time')]).date() == day]
            if len(rows) != 1:
                return None
            for name in fields['metrics']:
                if name not in SOLAR_FIELDS:
                    return None
                event = local(rows[0][cols.index(name)])
                if event.date() != day:
                    return None
                parts.append(f"{name} {event.strftime('%I:%M %p').lstrip('0')} local time")
        place = data['place']
        if not parts or not isinstance(place, str) or not place.strip():
            return None
        answer = f"{place}, {period}: " + ', '.join(parts) + '.'
        return answer if len(answer) <= 500 else None
    except (KeyError, IndexError, TypeError, ValueError, OverflowError, AttributeError):
        return None


WEATHER_INTENT_PROMPT = (
    'This phone also supports Apple Weather. For a request about actual current or future weather, '
    'including whether it will rain or whether to bring a jacket, output '
    '{"intent":"weather","place":null,"period":"now","question":"forecast"}. '
    'Use null for here, or the place wording the owner actually gave, keeping any city, state or '
    'country qualifiers. Use period now, today, tonight, tomorrow, or weekend. '
    'Use now for current conditions and unqualified jacket questions, and today for unqualified '
    'rain questions. Use question forecast, rain, or jacket according to what the owner asked. '
    'If your last reply asked which city for weather, treat a city-only answer as supplying that place. '
    'Do not map dates or times outside those periods to a different period. '
    'Use the existing directions rules for directions, even when the destination contains a weather word.'
)

WEATHER_UNDELIVERED = "I couldn't reach your iPhone for Apple Weather. Please ask again."


def parse_weather_intent(value):
    if value.get('intent') != 'weather' or 'place' not in value:
        return None
    place, period, question = value['place'], value.get('period'), value.get('question')
    if place is not None:
        if not isinstance(place, str) or not 0 < len(place.strip()) <= 200:
            return None
        place = ' '.join(place.split())
    if period not in ('now', 'today', 'tonight', 'tomorrow', 'weekend'):
        return None
    if question not in ('forecast', 'rain', 'jacket'):
        return None
    return {'intent': 'weather', 'place': place, 'period': period, 'question': question}
