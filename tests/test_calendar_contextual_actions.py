"""Calendar routing, durable selections, and real execution with mocked Google IO."""
import io
import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest import mock

_workspace = tempfile.TemporaryDirectory(prefix="apollo-calendar-tests-")
os.environ.setdefault("APOLLO_BASE_DIR", _workspace.name)
import server


def event(index, title, calendar="school@example.com", recurring=True):
    return {
        "id": f"event-{index}", "calendarId": calendar, "summary": title,
        "start": {"dateTime": "2026-09-07T10:00:00-06:00", "timeZone": "America/Monterrey"},
        "end": {"dateTime": "2026-09-07T11:00:00-06:00", "timeZone": "America/Monterrey"},
        **({"recurringEventId": f"series-{index}"} if recurring else {}),
    }


class ContextualCalendarActionsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = mock.patch.object(server, "DB_PATH", Path(self.temp.name) / "calendar.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.capability = mock.patch.object(server, "google_calendar_connection_status",
            return_value={"connected": True, "can_read": True, "can_write": True})
        self.capability.start()
        self.addCleanup(self.capability.stop)
        self.events = [event(i, title) for i, title in enumerate(
            ("Psychology", "French", "Yo y el Tec", "Cena"))]
        self.client = {"time_zone": "America/Monterrey", "local_time": "2026-12-15T10:00:00-06:00"}
        self.reply = ("I found recurring Psychology, French, and Yo y el Tec classes, "
                      "plus a recurring Cena event. Should I delete all four series, or leave Cena?")

    def discovery(self, **extra):
        return {"intent": "clarify", "reply": self.reply, "_events": deepcopy(self.events), **extra}

    def discover(self, chat_id=42):
        with mock.patch.object(server, "calendar_interpret_message", return_value=self.discovery()):
            reply = server.apollo_calendar_chat(chat_id,
                "Remove all the classes from my calendar since they're over.", self.client)
        self.assertEqual(reply, self.reply)
        return server.calendar_pending_get(chat_id)

    def test_exact_reported_conversation(self):
        pending = self.discover()
        self.assertEqual(pending["intent"], "delete")
        self.assertEqual(len(pending["action"]["targets"]), 4)
        for index, target in enumerate(pending["action"]["targets"]):
            self.assertEqual(target["calendar_id"], "school@example.com")
            self.assertEqual(target["series_id"], f"series-{index}")
            self.assertEqual(target["scope"], "series")
        with mock.patch.object(server, "google_calendar_delete_event", return_value=True) as delete, \
             mock.patch.object(server, "ask_hermes", side_effect=AssertionError("No model needed for confirmation")):
            reply = server.apollo_calendar_chat(42, "Delete all.", self.client)
            self.assertIn("Deleted 4", reply)
            self.assertEqual(delete.call_count, 4)
            self.assertIsNone(server.calendar_pending_get(42))
            repeat = server.apollo_calendar_chat(42, "The four recurring events you mentioned.", self.client)
            self.assertIn("already deleted", repeat)
            self.assertEqual(delete.call_count, 4)

    def test_bounded_plural_references_and_exclusion(self):
        for text, count in (("the ones you said", 4), ("all except Cena", 3), ("both", 2)):
            with self.subTest(text=text):
                self.events = self.events[:2] if text == "both" else self.events
                self.discover()
                with mock.patch.object(server, "google_calendar_delete_event", return_value=True) as delete:
                    reply = server.apollo_calendar_chat(42, text, self.client)
                self.assertEqual(delete.call_count, count)
                self.assertIn(f"Deleted {count}", reply)
                if count == 3:
                    self.assertNotIn("Cena", reply)

    def test_unknown_exclusion_does_not_approve_whole_selection(self):
        self.discover()
        with mock.patch.object(server, "google_calendar_delete_event") as delete, \
             mock.patch.object(server, "calendar_interpret_pending_reply", return_value={"decision": "unclear"}):
            server.apollo_calendar_chat(42, "all except a missing event", self.client)
        delete.assert_not_called()
        self.assertIsNotNone(server.calendar_pending_get(42))

    def test_partial_failure_is_reported_and_remaining_events_are_attempted(self):
        self.discover()
        def delete(event_id, **kwargs):
            if event_id == "event-1":
                raise server.GoogleCalendarReadOnlyError("calendar is read-only")
            return True
        with mock.patch.object(server, "google_calendar_delete_event", side_effect=delete) as mutation:
            reply = server.apollo_calendar_chat(42, "delete all", self.client)
        self.assertEqual(mutation.call_count, 4)
        self.assertIn("Deleted 3", reply)
        self.assertIn("Failed: French: calendar is read-only", reply)

    def test_pending_actions_and_selections_are_isolated_between_chats(self):
        self.discover(42)
        self.assertIsNone(server.calendar_pending_get(43))
        self.assertEqual(server.calendar_context_events_get(43), [])
        self.assertFalse(server.calendar_context_followup(43, "delete all"))
        self.assertTrue(server.calendar_context_followup(42, "delete all"))
        with mock.patch.object(server, "calendar_interpret_pending_reply", return_value={"decision": "cancel"}):
            server.calendar_handle_pending(42, "cancel")
        self.assertIsNone(server.calendar_pending_get(42))

    def test_bulk_scope_is_saved_and_answer_executes_without_another_confirmation(self):
        action = {"targets": [{"event_id": e["id"], "calendar_id": e["calendarId"]} for e in self.events]}
        reply = server.calendar_prepare_action(42, {"intent": "delete", "action": action, "_events": self.events}, client_context=self.client)
        self.assertIn("preserving history", reply)
        self.assertEqual(server.calendar_pending_get(42)["stage"], "bulk_scope")
        with mock.patch.object(server, "google_calendar_delete_event", return_value=True) as delete:
            reply = server.calendar_handle_pending(42, "whole series")
        self.assertEqual(delete.call_count, 4)
        self.assertIn("Deleted 4", reply)

    def test_duplicate_series_occurrences_are_deleted_once_per_calendar(self):
        items = [self.events[0], {**self.events[0], "id": "another-instance"},
                 {**self.events[0], "calendarId": "another@example.com"}]
        targets = server.calendar_mutation_targets({"targets": [
            {"event_id": e["id"], "calendar_id": e["calendarId"], "scope": "series"} for e in items]}, items)
        self.assertEqual(len(targets), 2)

    def test_forged_series_ids_are_replaced_by_real_google_ids(self):
        targets = server.calendar_mutation_targets({"targets": [{"event_id": "event-0",
            "series_id": "forged", "scope": "series"}]}, self.events)
        self.assertEqual(targets[0]["series_id"], "series-0")

    def test_calendar_collisions_require_qualified_identity(self):
        items = [self.events[0], {**self.events[0], "calendarId": "other"}]
        with self.assertRaisesRegex(ValueError, "uniquely"):
            server.calendar_mutation_targets({"event_ids": ["event-0"]}, items)
        targets = server.calendar_mutation_targets({"targets": [
            {"event_id": "event-0", "calendar_id": "other", "scope": "single"}]}, items)
        self.assertEqual(targets[0]["calendar_id"], "other")

    def test_contextual_multi_update_uses_both_stored_events(self):
        items = self.events[:2]
        server.calendar_context_events_set(42, items)
        def interpret(message, client_context, **kwargs):
            self.assertEqual(kwargs["context_events"], items)
            return {"intent": "update", "action": {"location": "New campus", "targets": [
                {"event_id": e["id"], "calendar_id": e["calendarId"], "scope": "series"} for e in items]}, "_events": items}
        with mock.patch.object(server, "calendar_interpret_message", side_effect=interpret), \
             mock.patch.object(server, "google_calendar_update_event", side_effect=lambda identifier, *_a, **_k: {"id": identifier}) as update:
            server.apollo_calendar_chat(42, "update both to New campus", self.client)
            # One confirmation for the complete update, then no re-interpretation.
            reply = server.apollo_calendar_chat(42, "both", self.client)
        self.assertEqual(update.call_count, 2)
        self.assertIn("Updated 2", reply)
        self.assertTrue(all(call.args[1]["location"] == "New campus" for call in update.call_args_list))

    def test_bulk_creates_retain_all_successful_google_events_and_partial_failures(self):
        items = [{"summary": title, "start": "2026-12-16T10:00", "end": "2026-12-16T11:00"}
                 for title in ("Math", "French", "Psychology")]
        with mock.patch.object(server, "google_calendar_create_event", side_effect=[
            event(0, "Math"), RuntimeError("503 unavailable"), event(2, "Psychology")]):
            reply = server.calendar_prepare_action(42, {"intent": "create", "action": {"events": items}})
        self.assertIn("Added 2", reply)
        self.assertIn("French: 503", reply)
        self.assertEqual(len(server.calendar_context_events_get(42)), 2)

    def test_empty_google_create_or_update_response_is_never_success(self):
        for intent in ("create", "update"):
            with self.subTest(intent=intent), mock.patch.object(server, f"google_calendar_{intent}_event", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "returned no"):
                    server.calendar_execute_pending({"intent": intent, "action": {"event_id": "event-0"}})

    def test_unexecuted_mutation_cannot_use_a_model_success_reply(self):
        for intent in ("create", "update", "delete"):
            reply = server.calendar_prepare_action(42, {"intent": intent, "action": None,
                "reply": "Done — I changed your calendar."})
            self.assertIn("valid calendar action", reply)
            self.assertNotIn("Done", reply)

    def test_capability_checked_before_proposal_and_again_before_execution(self):
        with mock.patch.object(server, "google_calendar_connection_status", return_value={"can_write": False, "reconnect": True}):
            reply = self.discover_unavailable()
            self.assertIn("reconnect", reply)
            self.assertIsNone(server.calendar_pending_get(42))
        self.discover()
        with mock.patch.object(server, "google_calendar_connection_status", return_value={"can_write": False}), \
             mock.patch.object(server, "google_calendar_delete_event") as delete:
            reply = server.apollo_calendar_chat(42, "delete all", self.client)
        delete.assert_not_called()
        self.assertIn("write access", reply)

    def discover_unavailable(self):
        with mock.patch.object(server, "calendar_interpret_message", return_value=self.discovery()):
            return server.apollo_calendar_chat(42, "Remove classes from my calendar", self.client)

    def test_routines_cannot_consume_calendar_pending_actions(self):
        self.discover()
        self.assertFalse(server.calendar_context_followup(42, "delete all routines"))
        self.assertIsNone(server.apollo_calendar_chat(42, "make it a routine", self.client))
        self.assertIsNone(server.calendar_pending_get(42))

    def test_real_interpreter_keeps_multiple_google_events_in_model_context(self):
        server.calendar_context_events_set(42, self.events[:2])
        with mock.patch.object(server, "calendar_chat_events", return_value=[]), \
             mock.patch.object(server, "ask_hermes", return_value=json.dumps({"intent": "query", "reply": "Psychology and French"})) as hermes:
            result = server.calendar_interpret_for_chat(42, "the ones you said", self.client)
        prompt = json.loads(hermes.call_args.args[0][1]["content"])
        self.assertEqual(len(prompt["contextual_calendar_events"]), 2)
        self.assertEqual(len(prompt["upcoming_calendar_events"]), 2)
        self.assertTrue(prompt["calendar_capability"]["can_write"])
        self.assertEqual(len(result["_events"]), 2)

    def test_http_pending_confirmation_bypasses_ambiguous_general_planner(self):
        server.init_db()
        conn = server.db()
        conn.execute("INSERT INTO chats(id,title) VALUES (42,'Calendar regression')")
        conn.commit()
        conn.close()
        self.discover()
        payload = json.dumps({"content": "Delete all.", "client_context": self.client}).encode()
        handler = object.__new__(server.ApolloHandler)
        handler.path = "/api/chats/42/messages"
        handler.headers = {"Content-Length": str(len(payload))}
        handler.rfile, handler.wfile = io.BytesIO(payload), io.BytesIO()
        handler.send_response = lambda status: None
        handler.send_header = lambda *_args: None
        handler.end_headers = lambda: None
        with mock.patch.object(server, "apollo_plan_turn", return_value={
            "intent": "ambiguous_action", "primary_domain": "general", "clarification": "Delete what?"}), \
             mock.patch.object(server.apollo_intelligence, "enrich", return_value=None), \
             mock.patch.object(server, "google_calendar_delete_event", return_value=True) as delete, \
             mock.patch.object(server, "ask_hermes", return_value='{"decision":"unclear"}'):
            handler.do_POST()
        responses = [json.loads(line[5:]) for line in handler.wfile.getvalue().decode().splitlines() if line.startswith("data:")]
        self.assertEqual(delete.call_count, 4)
        self.assertIn("Deleted 4", responses[-1]["message"]["content"])
        conn = server.db()
        saved = conn.execute("SELECT content FROM messages WHERE chat_id=42 AND role='assistant'").fetchall()
        conn.close()
        self.assertTrue(any("Deleted 4" in row["content"] for row in saved))

    def test_both_cannot_silently_approve_four_targets(self):
        self.assertIsNone(server.calendar_context_selection("both", self.events))

    def test_changed_mutation_verb_does_not_approve_pending_delete(self):
        self.discover()
        with mock.patch.object(server, "google_calendar_delete_event") as delete:
            reply = server.calendar_handle_pending(42, "update all")
        self.assertIsNone(reply)
        delete.assert_not_called()
        self.assertIsNone(server.calendar_pending_get(42))
        self.assertEqual(len(server.calendar_context_events_get(42)), 4)

    def test_end_all_preserves_history_even_after_a_series_delete_proposal(self):
        self.discover()
        with mock.patch.object(server, "google_calendar_end_series", return_value={"id": "parent"}) as end, \
             mock.patch.object(server, "google_calendar_delete_event") as delete:
            reply = server.calendar_handle_pending(42, "end all")
        self.assertEqual(end.call_count, 4)
        delete.assert_not_called()
        self.assertIn("Historical occurrences were preserved", reply)

    def test_future_only_bulk_delete_uses_parent_patch_and_preserves_history(self):
        with mock.patch.object(server, "calendar_context_now", return_value=("2026-12-15T10:00:00-06:00", "America/Monterrey")):
            server.calendar_prepare_action(42, {"intent": "delete", "action": {"targets": [
                {"event_id": e["id"], "scope": "future"} for e in self.events]}, "_events": self.events}, client_context=self.client)
        def parent(identifier, **kwargs):
            return {**self.events[0], "id": identifier, "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO,WE"]}
        with mock.patch.object(server, "google_calendar_get_event", side_effect=parent), \
             mock.patch.object(server, "google_calendar_api_request", side_effect=lambda *_a, **kw: {"id": kw["event_id"]}) as api:
            reply = server.apollo_calendar_chat(42, "delete all", self.client)
        self.assertEqual(api.call_count, 4)
        self.assertTrue(all(c.args[0] == "PATCH" for c in api.call_args_list))
        self.assertTrue(all("UNTIL=20261215T155959Z" in c.kwargs["body"]["recurrence"][0] for c in api.call_args_list))
        self.assertIn("Historical occurrences were preserved", reply)

    def test_ending_count_rdate_and_all_day_recurrence(self):
        cases = [
            (["RRULE:FREQ=WEEKLY;COUNT=2"], None, "20260914T160000Z"),
            (["RRULE:FREQ=WEEKLY;UNTIL=20261001T160000Z"], None, "20261001T160000Z"),
            (["RRULE:FREQ=WEEKLY", "RDATE:20260909T160000Z,20261220T160000Z"], None, "20261215T155959Z"),
            (["RRULE:FREQ=WEEKLY"], {"date": "2026-09-07"}, "20261215"),
        ]
        for rules, start, expected in cases:
            with self.subTest(rules=rules, start=start):
                parent = {**self.events[0], "recurrence": rules}
                if start:
                    parent["start"] = start
                with mock.patch.object(server, "google_calendar_get_event", return_value=parent), \
                     mock.patch.object(server, "google_calendar_api_request", return_value=parent) as api:
                    server.google_calendar_end_series("series-0", "2026-12-15T10:00:00-06:00", time_zone="America/Monterrey")
                recurrence = api.call_args.kwargs["body"]["recurrence"]
                self.assertIn("UNTIL=" + expected, recurrence[0])
                self.assertNotIn("COUNT=", recurrence[0])
                self.assertNotIn("20261220", " ".join(recurrence))


if __name__ == "__main__":
    unittest.main()
