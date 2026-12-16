import os
import unittest
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from api import app
from constants import (
    CAFES,
    compute_period_stats,
    get_period_date_bounds,
    infer_shift_year,
    normalize_cafe_name,
)
from keyboards import get_cafe_kb
from models import Shift
from monitoring import reset_alert_throttle, should_send_alert
from schemas import ShiftCreateItem, ShiftUpdate
from security import get_current_tg_user_id
from session import get_db
from text_parser import (
    looks_like_shift_summary,
    mark_duplicate_shifts,
    parse_text_summary_hybrid,
    parse_text_summary_regex,
)


class FakeAsyncDB:
    """Лёгкая in-memory фейковая сессия для тестирования CRUD эндпоинтов FastAPI без внешней БД."""

    def __init__(self, shifts: list[Shift]):
        self.shifts = {s.id: s for s in shifts}
        self.added = []
        self.deleted = []
        self.committed = False

    async def execute(self, stmt):
        params = stmt.compile().params
        shift_id = next((v for k, v in params.items() if "id" in k), None)
        found = self.shifts.get(shift_id)

        class _Res:
            def scalar_one_or_none(self_inner):
                return found

            def scalars(self_inner):
                class _Sc:
                    def all(self_sc):
                        return list(self.shifts.values())

                return _Sc()

        return _Res()

    def add(self, obj):
        self.added.append(obj)

    async def delete(self, obj):
        self.deleted.append(obj)
        self.shifts.pop(obj.id, None)

    async def flush(self):
        pass

    async def commit(self):
        self.committed = True

    async def refresh(self, obj):
        pass


class TestCafesAndAliases(unittest.TestCase):
    def test_only_three_cafes_configured(self):
        self.assertEqual(CAFES, ("Бауманка", "Покровка", "Павелецкая"))
        self.assertNotIn("Даунка", CAFES)

        kb = get_cafe_kb()
        btn_texts = [
            btn.text
            for row in kb.inline_keyboard
            for btn in row
            if not btn.text.startswith("❌")
        ]
        self.assertEqual(btn_texts, ["Бауманка", "Покровка", "Павелецкая"])

    def test_slang_and_inflections_normalization(self):
        # Бауманка + Старокирочный + Баум + старое название Даунка
        for variant in (
            "Бауманка",
            "на Бауманке",
            "бауманку",
            "бауманкой",
            "Бауманская",
            "на бауманской",
            "баум",
            "на бауме",
            "Старокирочный",
            "на старокирочном",
            "старокирочного",
            "старокирка",
            "на старокирке",
            "кирочный",
            "на кирочном",
            "Даунка",
            "на даунке",
        ):
            self.assertEqual(
                normalize_cafe_name(variant),
                "Бауманка",
                msg=f"Не распознан вариант Бауманки/Старокирочного: {variant}",
            )

        # Павелецкая + сленг "пава" + старое название "стремянный"
        for variant in (
            "Павелецкая",
            "павелецкой",
            "на Павелецкую",
            "пава",
            "на паве",
            "паву",
            "павой",
            "павы",
            "павеляга",
            "Стремянный",
            "на стремянке",
        ):
            self.assertEqual(
                normalize_cafe_name(variant),
                "Павелецкая",
                msg=f"Не распознан вариант Павелецкой: {variant}",
            )

        # Покровка + сленг "покра" / "покрой"
        for variant in (
            "Покровка",
            "на Покровке",
            "покровку",
            "покровкой",
            "покра",
            "на покре",
            "покру",
            "покрой",
            "покры",
            "покр",
        ):
            self.assertEqual(
                normalize_cafe_name(variant),
                "Покровка",
                msg=f"Не распознан вариант Покровки: {variant}",
            )

        # Ложные срабатывания не должны происходить на именах и обычных словах
        self.assertIsNone(normalize_cafe_name("Павел"))
        self.assertIsNone(normalize_cafe_name("покрытие"))
        self.assertIsNone(normalize_cafe_name("Арбат"))

    def test_schema_validation_normalizes_slang_and_rejects_unknown(self):
        item = ShiftCreateItem(
            cafe="старокирочный",
            start_time="08:00",
            end_time="16:00",
            duration=8.0,
            rate=380,
        )
        self.assertEqual(item.cafe, "Бауманка")

        upd = ShiftUpdate(cafe="баум")
        self.assertEqual(upd.cafe, "Бауманка")

        with self.assertRaises(ValueError):
            ShiftCreateItem(
                cafe="Арбат",
                start_time="08:00",
                end_time="16:00",
                duration=8.0,
                rate=380,
            )


class TestTextSummaryParser(unittest.IsolatedAsyncioTestCase):
    def test_topic_chat_multiline_summary_with_slang_and_totals_ignored(self):
        sample = """
        Старокирочный
        08.12 06:30-15:00 (8,5ч) 3230р
        09.12 06:30-15:00 (8,5ч) 3230

        Покрой:
        10.12 08:00-16:00 (8ч) 2240р

        Пава
        11.12 с 9 до 17:30

        Итого часов старокирочный: 17ч
        Итого зп Бауманка: 6460р
        Итого зп Покровка: 2240р
        Общая зп: 9227819237р
        """
        res = parse_text_summary_regex(
            sample, default_rate=380, ref_date=date(2026, 12, 16)
        )
        self.assertEqual(len(res.shifts), 4)
        self.assertEqual(res.unparsed_lines, [])

        s0, s1, s2, s3 = res.shifts
        self.assertEqual(
            (s0.date, s0.cafe, s0.duration, s0.rate),
            ("2026-12-08", "Бауманка", 8.5, 380),
        )
        self.assertEqual(
            (s1.date, s1.cafe, s1.duration, s1.rate),
            ("2026-12-09", "Бауманка", 8.5, 380),
        )
        self.assertEqual(
            (s2.date, s2.cafe, s2.duration, s2.rate),
            ("2026-12-10", "Покровка", 8.0, 280),
        )
        self.assertEqual(
            (s3.date, s3.cafe, s3.start_time, s3.end_time, s3.duration, s3.rate),
            ("2026-12-11", "Павелецкая", "09:00", "17:30", 8.5, 380),
        )

    def test_forwarded_work_chat_inline_messages(self):
        msg = "12 декабря на старокирочном с 8 до 16:30\nБаум 13.12 09:00-21:00"
        self.assertTrue(looks_like_shift_summary(msg))
        res = parse_text_summary_regex(
            msg, default_rate=280, ref_date=date(2026, 12, 16)
        )
        self.assertEqual(len(res.shifts), 2)
        self.assertEqual(res.shifts[0].cafe, "Бауманка")
        self.assertEqual(res.shifts[0].date, "2026-12-12")
        self.assertEqual(res.shifts[0].duration, 8.5)
        self.assertEqual(res.shifts[1].cafe, "Бауманка")
        self.assertEqual(res.shifts[1].duration, 12.0)

    def test_december_january_year_rollover(self):
        self.assertEqual(infer_shift_year(29, 12, ref_date=date(2027, 1, 5)), 2026)
        self.assertEqual(infer_shift_year(3, 1, ref_date=date(2026, 12, 28)), 2027)

    def test_duplicate_detection_including_legacy_daunka_and_stremyanny(self):
        existing = [
            SimpleNamespace(
                created_at=datetime(2026, 12, 8, 12, 0),
                cafe="Даунка",  # старое название Бауманки/Старокирочного в БД
                start_time="06:30",
                end_time="15:00",
            )
        ]
        parsed = parse_text_summary_regex(
            "Старокирочный\n08.12 06:30-15:00 (8,5ч) 3230р\n09.12 06:30-15:00 (8,5ч) 3230р",
            ref_date=date(2026, 12, 16),
        ).shifts

        marked = mark_duplicate_shifts(existing, parsed)
        self.assertTrue(marked[0].is_duplicate)
        self.assertFalse(marked[1].is_duplicate)

    async def test_hybrid_parser_falls_back_to_gemini_on_freeform_text(self):
        freeform = "Ребят, запишите мне позапрошлую пятницу на старокирочном восемь часов плиз"
        mock_gemini = AsyncMock(
            return_value=[
                {
                    "date": "2026-12-04",
                    "cafe": "Бауманка",
                    "start_time": "—",
                    "end_time": "—",
                    "duration": 8.0,
                    "amount": None,
                    "rate": 380,
                }
            ]
        )
        with patch("text_parser.parse_text_summary_with_gemini", mock_gemini):
            res = await parse_text_summary_hybrid(freeform, default_rate=380)
            self.assertEqual(res.method, "gemini")
            self.assertEqual(len(res.shifts), 1)
            self.assertEqual(res.shifts[0].cafe, "Бауманка")
            mock_gemini.assert_awaited_once()


class TestHalfMonthSalaryPeriods(unittest.TestCase):
    def test_period_bounds_no_overlap_on_15th(self):
        s1, e1 = get_period_date_bounds(2026, 12, "first_half")
        s2, e2 = get_period_date_bounds(2026, 12, "second_half")
        sf, ef = get_period_date_bounds(2026, 12, "full")

        self.assertEqual((s1, e1), (date(2026, 12, 1), date(2026, 12, 15)))
        self.assertEqual((s2, e2), (date(2026, 12, 16), date(2026, 12, 31)))
        self.assertEqual((sf, ef), (date(2026, 12, 1), date(2026, 12, 31)))
        self.assertEqual(
            get_period_date_bounds(2026, 2, "second_half"),
            (date(2026, 2, 16), date(2026, 2, 28)),
        )
        self.assertEqual(
            get_period_date_bounds(2028, 2, "second_half"),
            (date(2028, 2, 16), date(2028, 2, 29)),
        )

    def test_period_stats_breakdown_and_sum_consistency(self):
        shifts = [
            SimpleNamespace(
                created_at=datetime(2026, 12, 15, 12),
                cafe="Покровка",
                duration=Decimal("8.0"),
                rate=380,
            ),
            SimpleNamespace(
                created_at=datetime(2026, 12, 16, 12),
                cafe="Стремянный",  # должен агрегироваться в Павелецкую
                duration=Decimal("8.5"),
                rate=380,
            ),
            SimpleNamespace(
                created_at=datetime(2026, 12, 20, 12),
                cafe="Даунка",  # старое название в БД -> агрегируется в Бауманку
                duration=Decimal("10.0"),
                rate=280,
            ),
        ]
        s1, e1 = get_period_date_bounds(2026, 12, "first_half")
        s2, e2 = get_period_date_bounds(2026, 12, "second_half")

        first_half = [s for s in shifts if s1 <= s.created_at.date() <= e1]
        second_half = [s for s in shifts if s2 <= s.created_at.date() <= e2]

        st1 = compute_period_stats(first_half)
        st2 = compute_period_stats(second_half)
        st_full = compute_period_stats(shifts)

        self.assertEqual(
            st1["total_salary"] + st2["total_salary"], st_full["total_salary"]
        )
        self.assertEqual(
            st1["total_hours"] + st2["total_hours"], st_full["total_hours"]
        )
        self.assertEqual(st_full["by_cafe"]["Павелецкая"]["hours"], 8.5)
        self.assertEqual(st_full["by_cafe"]["Покровка"]["salary"], 3040)
        self.assertEqual(st_full["by_cafe"]["Бауманка"]["salary"], 2800)


class TestAlertThrottling(unittest.TestCase):
    def setUp(self):
        reset_alert_throttle()

    def test_throttle_per_user_and_error_type(self):
        self.assertTrue(should_send_alert(111, "ValueError", now_monotonic=1000.0))
        self.assertFalse(should_send_alert(111, "ValueError", now_monotonic=1030.0))
        self.assertTrue(should_send_alert(111, "RuntimeError", now_monotonic=1030.0))
        self.assertTrue(should_send_alert(222, "ValueError", now_monotonic=1030.0))
        self.assertTrue(should_send_alert(111, "ValueError", now_monotonic=1121.0))


class TestFastAPISingleShiftCRUD(unittest.TestCase):
    def setUp(self):
        self.shift = Shift(
            id=42,
            user_id=1001,
            cafe="Покровка",
            start_time="08:00",
            end_time="16:00",
            duration=Decimal("8.00"),
            rate=280,
            created_at=datetime(2026, 12, 8, 12, 0),
            created_by=1001,
            source="manual",
        )
        self.fake_db = FakeAsyncDB([self.shift])

    def tearDown(self):
        app.dependency_overrides.clear()

    def test_owner_can_patch_shift_with_auto_duration_recalc(self):
        async def _override_db():
            yield self.fake_db

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_current_tg_user_id] = lambda: 1001

        client = TestClient(app)
        resp = client.patch(
            "/shifts/42",
            json={
                "cafe": "старокирочный",
                "start_time": "06:30",
                "end_time": "15:00",
                "rate": 380,
                "shift_date": "09.12.2026",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["cafe"], "Бауманка")
        self.assertEqual(body["duration"], 8.5)
        self.assertEqual(body["rate"], 380)
        self.assertTrue(body["created_at"].startswith("2026-12-09"))
        self.assertEqual(len(self.fake_db.added), 1)
        self.assertEqual(self.fake_db.added[0].action, "edit")

    def test_stranger_forbidden_but_admin_allowed_to_delete(self):
        async def _override_db():
            yield self.fake_db

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_current_tg_user_id] = lambda: 9999

        client = TestClient(app)
        with patch.dict(os.environ, {"ADMIN_TG_ID": "7777"}):
            resp_forbidden = client.delete("/shifts/42")
            self.assertEqual(resp_forbidden.status_code, 403)

            app.dependency_overrides[get_current_tg_user_id] = lambda: 7777
            resp_ok = client.delete("/shifts/42")
            self.assertEqual(resp_ok.status_code, 204)
            self.assertNotIn(42, self.fake_db.shifts)
            self.assertEqual(self.fake_db.added[-1].action, "delete")


if __name__ == "__main__":
    unittest.main()
