from datetime import date
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.data.data import Field, StockSlot
from services import LegacyBookingBridge


DAY = date(2026, 10, 23)
TIME_NO = "19:00-20:00"


def _raw_field(num: int, stock_id: int) -> dict:
    return {
        "id": str(stock_id),
        "name": f"code-{num}",
        "sname": f"{num}号场",
        "num": num,
        "status": 1,
        "stockid": stock_id,
        "stock": {
            "serviceid": 42,
            "id": stock_id,
            "s_date": DAY.isoformat(),
            "time_no": TIME_NO,
            "all_count": 1,
            "using_num": 0,
            "status": 1,
        },
    }


class FakeFieldStore:
    def load_all_raw(self, *, day, service_id):
        assert day == DAY
        assert service_id == 42
        return [_raw_field(1, 11), _raw_field(2, 12), _raw_field(3, 13)]


class FakeRuntime:
    field_store = FakeFieldStore()


def test_parse_field_priority_keeps_order_and_deduplicates():
    payload = {"field_priority": "3号场，1, 2, 3"}
    assert LegacyBookingBridge._parse_field_priority(payload) == [3, 1, 2]


def test_priority_hint_orders_selected_fields_and_keeps_rest():
    payload = {
        "target_day": DAY.isoformat(),
        "court_id": 42,
        "time_no": TIME_NO,
        "field_priority": "3,1",
    }
    result = LegacyBookingBridge(Path.cwd())._load_target_fields_from_db(FakeRuntime(), payload)
    assert [field.num for field in result] == [3, 1, 2]


def test_priority_only_selects_exact_candidate_set_in_user_order():
    payload = {
        "target_day": DAY.isoformat(),
        "court_id": 42,
        "time_no": TIME_NO,
        "field_priority": "3,1",
        "field_priority_only": True,
    }
    result = LegacyBookingBridge(Path.cwd())._load_target_fields_from_db(FakeRuntime(), payload)
    assert [field.num for field in result] == [3, 1]


def test_priority_only_overrides_accidental_single_field_lock():
    payload = {
        "target_day": DAY.isoformat(),
        "court_id": 42,
        "time_no": TIME_NO,
        "field_priority": "3,1",
        "field_priority_only": True,
        "field_id": "12",
        "display_name": "2号场",
    }
    result = LegacyBookingBridge(Path.cwd())._load_target_fields_from_db(FakeRuntime(), payload)
    assert [field.num for field in result] == [3, 1]


def test_candidate_number_prefers_code_name_over_shared_num():
    fields = [
        _raw_field(1, 11),
        _raw_field(2, 12),
        _raw_field(3, 13),
    ]
    field = Field.from_dict(fields[2])
    assert LegacyBookingBridge._field_candidate_num(field) == 3


def test_field_ids_select_exact_candidates_in_submission_order():
    payload = {
        "target_day": DAY.isoformat(),
        "court_id": 42,
        "time_no": TIME_NO,
        "field_ids": ["13", "11", "12"],
    }
    result = LegacyBookingBridge(Path.cwd())._load_target_fields_from_db(FakeRuntime(), payload)
    assert [field.field_id for field in result] == ["13", "11", "12"]
