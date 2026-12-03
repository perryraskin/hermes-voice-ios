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
