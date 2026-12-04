from datetime import datetime
from unittest import TestCase
from zoneinfo import ZoneInfo

from voice_actions import validate_action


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

    def test_navigation_verdict_is_bound_to_the_owner_turn(self):
        verdict = self.check(dict(intent="directions", destination="Library on Main Street"))
        self.assertEqual(verdict["owner_turn"], "yeah make it quarter to nine instead")
