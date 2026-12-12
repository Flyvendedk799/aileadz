"""Cross-page handoffs use the same order facts and the current learner's evidence."""
from unittest.mock import patch

import order_lifecycle as lc
from tests.sqlite_platform import PlatformDB
from tests.test_learner_orders import Base


class ConnectedLearningTests(Base):
    DB_CLASS = PlatformDB

    def test_attendance_is_actionable_from_home_and_explained_on_both_sides(self):
        learner = self.client_as("ada", 1)
        hr = self.client_as("hr", 3, "hr_manager")
        message = lc.case_state("booked", taken_place=True)["next_step"]
        for client, url in [(learner, "/min-laering"), (learner, "/min-tidslinje"),
                            (learner, "/min-ordre/ord-1"), (hr, "/hr/order/ord-1/details")]:
            response = client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn(message, response.get_data(as_text=True), url)
        self.assertIn("/min-ordre/ord-1#deltagelse", learner.get("/min-laering").get_data(as_text=True))

    def test_personal_path_surfaces_real_topics_choices_and_only_own_active_order(self):
        steps = [{"topic": "Styr projekter", "reason": "Planlæg første sprint",
                  "courses": [{"handle": "prince2", "title": "PRINCE2"}, {"handle": "scrum", "title": "Scrum"}]}]
        with patch("app1.user_profile_db.get_learning_paths", return_value=[
                dict(id=19, title="Projektleder", status="aktiv", steps=steps)]):
            for name, uid in [("ada", 1), ("bo", 2)]:
                page = self.client_as(name, uid).get("/min-laering/forloeb").get_data(as_text=True)
                self.assertIn("Styr projekter", page)
                self.assertIn("Planlæg første sprint", page)
                self.assertIn("Scrum", page)
                self.assertEqual("/min-ordre/ord-1" in page, uid == 1)

    def test_vendor_request_requires_customer_response_even_after_course_date(self):
        self.db.execute("INSERT INTO course_order_changes (order_id, company_id, user_id, kind, requested_kind, status) "
                        "VALUES ('ord-1', 7, 1, 'cancel', 'vendor', 'pending')")
        learner = self.client_as("ada", 1)
        home = learner.get("/min-laering").get_data(as_text=True)
        self.assertIn("/min-ordre/ord-1#aendring", home)
        detail = learner.get("/min-ordre/ord-1").get_data(as_text=True)
        self.assertNotIn("Din afbestilling afventer svar fra udbyderen", detail)
        self.assertIn('href="#aendring"', detail)

    def test_completed_course_recovers_profile_level_and_next_path_step(self):
        self.db.execute("UPDATE course_orders SET status='completed', completion_date='2026-11-04'")
        moment = dict(skill_proposals=[dict(name="Python", level="mellem")], next_steps=[])
        path = dict(id=19, title="Projektleder", status="aktiv", steps=[
            dict(topic="Planlæg", done=True, courses=[dict(handle="prince2")]),
            dict(topic="Led et team")])
        with patch("completion_service.completion_moment", return_value=moment), \
                patch("app1.user_profile_db.get_skills", return_value=[dict(skill_name="python", skill_level="ekspert")]), \
                patch("app1.user_profile_db.get_learning_paths", return_value=[path]):
            learner = self.client_as("ada", 1)
            page = learner.get("/min-ordre/ord-1").get_data(as_text=True)
            self.assertIn("På profilen · Ekspert", page)
            self.assertIn("Projektleder · Led et team", page)
            self.assertIn("/min-laering/forloeb#personal-19", page)
            self.assertIn("/min-ordre/ord-1#completion", learner.get("/min-laering").get_data(as_text=True))
