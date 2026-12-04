from datetime import datetime
from unittest import TestCase
from zoneinfo import ZoneInfo

from voice_actions import validate_action
from voice_lights import Light


class ContextualActionsTests(TestCase):
    now = datetime(2026, 12, 3, 20, tzinfo=ZoneInfo("America/New_York"))

    def check(self, value, **kwargs):
        return validate_action(value, "yeah make it quarter to nine instead",
                               now=self.now, reminder=True, weather=True, **kwargs)

    def test_structured_reminder_survives_nonverbatim_follow_up(self):
        due = dict(year=2026, month=12, day=4, hour=8, minute=45, timezone="America/New_York")
        verdict = self.check(dict(intent="reminder", title="Call the dentist", due=due))
        self.assertEqual(verdict["due"], due)
        self.assertEqual(verdict["title"], "Call the dentist")

    def test_compact_calendar_fields_expand_to_the_validated_phone_contract(self):
        actual = self.check(dict(intent="reminder", title="Call", due=[2026, 12, 4, 9, 0]))
        self.assertEqual(actual["due"], dict(year=2026, month=12, day=4, hour=9,
                                             minute=0, timezone="America/New_York"))

    def test_bad_calendars_and_old_wire_format_never_create_reminders(self):
        base = dict(year=2026, month=12, day=4, hour=8, minute=45, timezone="America/New_York")
        for invalid in (dict(day=32), dict(hour=True), dict(timezone="bad/zone"),
                        dict(hour=None), dict(day=1)):
            self.assertEqual(self.check(dict(intent="reminder", title="Call", due=base | invalid))["intent"],
                             "reminder_unsupported")
        self.assertEqual(self.check(dict(intent="reminder", title="Call", timing="Friday"))["intent"],
                         "reminder_unsupported")

    def test_all_day_model_result_can_report_null_time_fields(self):
        due = dict(year=2026, month=12, day=4, hour=None, minute=None, timezone="America/New_York")
        self.assertEqual(self.check(dict(intent="reminder", title="Call", due=due))["due"], due)

    def test_revision_requires_a_verified_session_reminder(self):
        request = dict(intent="reminder", title="Call", due=None, revise="prior")
        self.assertEqual(self.check(request)["intent"], "reminder_unsupported")
        self.assertEqual(self.check(request, prior={"id": "prior"})["revise"], "prior")

    def test_weather_understands_arbitrary_question_and_multiple_places(self):
        request = dict(intent="weather", places=["Paris, France", "Lisbon, Portugal"],
                       question="Which city has less wind next Thursday after lunch?")
        self.assertEqual(self.check(request)["places"], request["places"])

    def test_weather_local_summary_is_validated_and_only_applies_to_one_place(self):
        summary = {"period": "tomorrow", "question": "rain"}
        request = dict(intent="weather", places=["Boston"], question="Will it rain tomorrow?", summary=summary)
        self.assertEqual(self.check(request)["summary"], summary)
        self.assertNotIn("summary", self.check(request | dict(places=["Boston", None])))
        self.assertNotIn("summary", self.check(request | dict(summary={"period": "last month", "question": "rain"})))

    def test_a_lighting_write_cannot_invert_the_requested_operation(self):
        lamp = Light("light.side", "Side lamp", "Lounge", "off", ("onoff",))
        request = dict(intent="lights", action="off", requested_action="on", entities=[lamp.entity_id])
        self.assertEqual(self.check(request, catalog=[lamp])["intent"], "clarify")
        self.assertEqual(self.check(request | {"action": "on"}, catalog=[lamp])["action"], "on")

    def test_navigation_verdict_is_bound_to_the_owner_turn(self):
        verdict = self.check(dict(intent="directions", destination="Library on Main Street"))
        self.assertEqual(verdict["owner_turn"], "yeah make it quarter to nine instead")
