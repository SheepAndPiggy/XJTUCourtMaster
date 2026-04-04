"""
一些结构化数据对象
"""
import re
from typing import Any, Dict, List, Optional, Sequence, Union
from dataclasses import dataclass
from datetime import datetime, date, time


import requests


@dataclass
class UserManagedSession:
    user_key: str
    session: requests.Session
    updated_at: datetime
    expires_at: Optional[datetime] = None


def _split_csv_field(value: Any) -> List[str]:
    """把 'a,b,c' -> ['a','b','c']；None/'' -> []"""
    if not value:
        return []
    if isinstance(value, str):
        return [x.strip() for x in value.split(",") if x.strip()]
    return []


def _parse_dt(value: Any) -> Optional[datetime]:
    """把 '2026-01-10 18:22:22' -> datetime；解析失败 -> None"""
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


@dataclass(frozen=True, slots=True)
class Venue:
    """场馆/场地对象：从接口返回的单条 dict 解析出常用字段"""

    venue_id: str
    name: str
    address: str

    service_type_id: Optional[int]          # servicetype 或 yyServiceTypeBean.id
    service_type_name: Optional[str]        # yyServiceTypeBean.name

    max_people: Optional[int]
    min_people: Optional[int]

    advance_day: Optional[int]              # advanceday
    advance_num: Optional[int]              # advancenum

    remain: Optional[int]                   # remain
    status: Optional[int]                   # status

    coordinate_descriptions: List[str]      # coordinatedes -> list
    images: List[str]                       # image -> list

    memo: Optional[str]
    updated_at: Optional[datetime]          # newDate

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Venue":
        venue_id = str(d.get("id", "")).strip()
        name = (d.get("name") or "").strip()
        address = (d.get("address") or "").strip()

        # servicetype：有的字段在根上，有的在 yyServiceTypeBean/yyservicetype 里
        st_id = d.get("servicetype")
        st_name = None
        st_bean = d.get("yyServiceTypeBean") or d.get("yyservicetype") or {}
        if isinstance(st_bean, dict):
            st_id = st_id if st_id is not None else st_bean.get("id")
            st_name = st_bean.get("name") or st_bean.get("ename")

        max_people = d.get("maxpeople")
        min_people = d.get("minpeople")
        advance_day = d.get("advanceday")
        advance_num = d.get("advancenum")
        remain = d.get("remain")
        status = d.get("status")

        coordinate_descriptions = _split_csv_field(d.get("coordinatedes"))
        images = _split_csv_field(d.get("image"))

        memo = d.get("memo")
        updated_at = _parse_dt(d.get("newDate"))

        return cls(
            venue_id=venue_id,
            name=name,
            address=address,
            service_type_id=int(st_id) if st_id is not None else None,
            service_type_name=str(st_name).strip() if st_name else None,
            max_people=int(max_people) if max_people is not None else None,
            min_people=int(min_people) if min_people is not None else None,
            advance_day=int(advance_day) if advance_day is not None else None,
            advance_num=int(advance_num) if advance_num is not None else None,
            remain=int(remain) if remain is not None else None,
            status=int(status) if status is not None else None,
            coordinate_descriptions=coordinate_descriptions,
            images=images,
            memo=str(memo).strip() if memo else None,
            updated_at=updated_at,
        )

    @property
    def is_available(self) -> bool:
        """是否可用：status==1 且 remain>0"""
        return (self.status == 1) and (self.remain is not None) and (self.remain > 0)

    @property
    def court_count(self) -> int:
        """根据 coordinatedes 推测场地/球台数量"""
        return len(self.coordinate_descriptions)

    def brief(self) -> str:
        """给日志/打印用的简要描述"""
        return (
            f"[{self.venue_id}] {self.name} | {self.address} | "
            f"remain={self.remain} | courts={self.court_count}"
        )


def _to_str(v: Any, default: str = "") -> str:
    if v is None:
        return default
    s = str(v).strip()
    return s if s else default


def _to_int(v: Any) -> Optional[int]:
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None


def _parse_date(v: Any) -> Optional[date]:
    """
    支持 'YYYY-MM-DD' 或 datetime/date；解析失败返回 None
    """
    if v is None or v == "":
        return None
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    if isinstance(v, datetime):
        return v.date()
    s = _to_str(v)
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _extract_first_int(s: str) -> Optional[int]:
    """从字符串中提取第一个整数（用于“场地1/2/10”等排序）。"""
    m = re.search(r"\d+", s or "")
    return int(m.group()) if m else None


def _field_order_key(f: "Field"):
    """
    场地排序键：优先 num，其次从 display_name / code_name / field_id 抽数字，
    再退化成字符串。
    """
    if f.num is not None:
        return (0, f.num, f.field_id)

    n = _extract_first_int(f.display_name) or _extract_first_int(f.code_name) or _extract_first_int(f.field_id)
    if n is not None:
        return (1, n, f.field_id)

    return (2, 10**9, f.display_name or f.code_name or f.field_id)


def _parse_time_range_start(time_no: str) -> Optional[time]:
    """
    解析 '08:00-09:00' 的开始时间，用于时间排序。
    解析失败返回 None（会排到最后）。
    """
    if not time_no:
        return None
    s = str(time_no).strip()
    # 兼容 '08:00-09:00' 或 '08:00~09:00'
    parts = re.split(r"[-~–—]", s)
    if not parts:
        return None
    start = parts[0].strip()
    try:
        hh, mm = start.split(":")
        return time(int(hh), int(mm))
    except Exception:
        return None


def _time_order_key(field):
    t = _parse_time_range_start(field.stock.time_no)
    # None 的排后面
    return (0, t) if t is not None else (1, time(23, 59))


@dataclass(frozen=True, slots=True)
class StockSlot:
    """库存/时段信息：来自字段 d['stock']"""

    service_id: Optional[int]          # serviceid
    stock_id: Optional[int]            # id（有时为空），外层也可能给 stockid
    day: Optional[date]                # s_date
    time_no: str                       # time_no: '08:00-09:00'

    total_count: Optional[int]         # all_count
    used_count: Optional[int]          # using_num
    advance_num: Optional[int]         # advancenum

    price: Optional[int]               # price（有时是 0）
    original_price: Optional[int]      # original_price
    status: Optional[int]              # status

    in_expiry: Optional[bool]          # timeinexpiry: '1'/'0'（接口语义不一，先按 bool 解析）

    @classmethod
    def from_dict(cls, d: Dict[str, Any], *, fallback_stock_id: Any = None) -> "StockSlot":
        service_id = _to_int(d.get("serviceid"))
        stock_id = _to_int(d.get("id"))
        if stock_id is None:
            stock_id = _to_int(fallback_stock_id)

        day = _parse_date(d.get("s_date"))
        time_no = _to_str(d.get("time_no"))

        total_count = _to_int(d.get("all_count"))
        used_count = _to_int(d.get("using_num"))
        advance_num = _to_int(d.get("advancenum"))

        price = _to_int(d.get("price"))
        original_price = _to_int(d.get("original_price"))
        status = _to_int(d.get("status"))

        # 常见：'1'/'0'；也可能是 None
        expiry_raw = d.get("timeinexpiry")
        in_expiry = None if expiry_raw is None else (_to_str(expiry_raw) == "1")

        return cls(
            service_id=service_id,
            stock_id=stock_id,
            day=day,
            time_no=time_no,
            total_count=total_count,
            used_count=used_count,
            advance_num=advance_num,
            price=price,
            original_price=original_price,
            status=status,
            in_expiry=in_expiry,
        )

    @property
    def remain(self) -> Optional[int]:
        """剩余量：total - used（任一缺失则返回 None）"""
        if self.total_count is None or self.used_count is None:
            return None
        return self.total_count - self.used_count

    @property
    def is_available(self) -> bool:
        """可用：status==1 且 remain>0（remain未知则按不可用处理）"""
        r = self.remain
        return (self.status == 1) and (r is not None) and (r > 0)


@dataclass(frozen=True, slots=True)
class Field:
    """场地/场地时段对象：解析外层 dict + 内层 stock"""

    field_id: str                      # id
    code_name: str                     # name（有时是编号/短名）
    display_name: str                  # sname（例如“场地1”）

    num: Optional[int]                 # num
    status: Optional[int]              # status（场地状态）

    stock_id: Optional[int]            # stockid（外层）
    stock: Optional[StockSlot]         # stock（内层时段/库存）

    service_id: Optional[int]          # stock.service_id（方便外层直接用）
    day: Optional[date]                # stock.day
    time_no: Optional[str]             # stock.time_no

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Field":
        field_id = _to_str(d.get("id"))
        code_name = _to_str(d.get("name"))
        display_name = _to_str(d.get("sname"))  # 中文展示名

        num = _to_int(d.get("num"))
        status = _to_int(d.get("status"))

        stock_id = _to_int(d.get("stockid"))

        stock_obj: Optional[StockSlot] = None
        stock_raw = d.get("stock")
        if isinstance(stock_raw, dict):
            stock_obj = StockSlot.from_dict(stock_raw, fallback_stock_id=stock_id)

        service_id = stock_obj.service_id if stock_obj else None
        day = stock_obj.day if stock_obj else None
        time_no = stock_obj.time_no if stock_obj else None

        return cls(
            field_id=field_id,
            code_name=code_name,
            display_name=display_name,
            num=num,
            status=status,
            stock_id=stock_id,
            stock=stock_obj,
            service_id=service_id,
            day=day,
            time_no=time_no,
        )

    @property
    def is_active(self) -> bool:
        """场地是否启用：status==1"""
        return self.status == 1

    @property
    def remain(self) -> Optional[int]:
        """快捷访问 remain"""
        return self.stock.remain if self.stock else None

    @property
    def is_available(self) -> bool:
        """
        场地时段是否可预约：
        - 场地启用(status==1)
        - stock 存在且可用
        """
        return self.is_active and (self.stock is not None) and self.stock.is_available

    def brief(self) -> str:
        """给日志/打印用的简要描述"""
        day_s = self.day.isoformat() if self.day else "?"
        time_s = self.time_no or "?"
        remain_s = str(self.remain) if self.remain is not None else "?"
        stock_id = self.stock.stock_id if self.stock else self.stock_id
        return (
            f"[Field {self.field_id} Stock {stock_id}] {self.display_name or self.code_name} | "
            f"{day_s} {time_s} | remain={remain_s} | status={self.status}"
        )

    @staticmethod
    def fields_by_time(
        fields: Sequence["Field"],
        *,
        time_no: str,
        day: Optional[Union[str, date]] = None,
        only_available: bool = False,
    ) -> List["Field"]:
        """
        根据输入 time_no（可选 day）返回匹配的场地列表，并按“场地号”排序。

        - day: 可传 'YYYY-MM-DD' 或 date；不传则只按 time_no 过滤
        - only_available: True 时只返回可预约的 is_available==True
        """
        # day 归一化
        if isinstance(day, str) and day.strip():
            day_norm = _parse_date(day)
        elif isinstance(day, date):
            day_norm = day
        else:
            day_norm = None

        time_no = (time_no or "").strip()

        out: List[Field] = []
        for f in fields:
            if not f.stock:
                continue
            if (f.stock.time_no or "").strip() != time_no:
                continue
            if day_norm is not None and f.stock.day != day_norm:
                continue
            if only_available and not f.is_available:
                continue
            out.append(f)

        out.sort(key=_field_order_key)
        return out

    @staticmethod
    def times_by_field(
        fields: Sequence["Field"],
        *,
        field: Union["Field", str, int],
        day: Optional[Union[str, date]] = None,
        only_available: bool = False,
        unique: bool = True,
    ) -> List["Field"]:
        """
        输入场地（Field 对象 / field_id / 场地号字符串等）返回时间列表，
        时间按先后顺序排列（按 time_no 的开始时间排序）。

        - field: 可传 Field 实例，或 field_id（str/int）
        - day: 可选，限制日期
        - only_available: True 时只返回可预约时段
        - unique: True 时去重（同一 time_no 只保留一次）
        """
        # day 归一化
        if isinstance(day, str) and day.strip():
            day_norm = _parse_date(day)
        elif isinstance(day, date):
            day_norm = day
        else:
            day_norm = None

        field_code_name = field.code_name if isinstance(field, Field) else str(field).strip()

        results: List[Field] = []
        for f in fields:
            if f.code_name != field_code_name:
                continue
            if not f.stock:
                continue
            if day_norm is not None and f.stock.day != day_norm:
                continue
            if only_available and not f.is_available:
                continue
            if f.stock.time_no:
                results.append(f)

        results.sort(key=_time_order_key)
        if unique:
            # 保持排序后去重
            seen = set()
            dedup = []
            for r in results:
                if r not in seen:
                    seen.add(r)
                    dedup.append(r)
            return dedup
        return results


def _to_float(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class BookingOrder:
    """体育场次预订订单对象：从接口返回 object.order 的单条 dict 解析"""

    order_id: str
    user_id: Optional[str]

    merchant_code: Optional[str]            # merccode
    merchant_name: Optional[str]            # mercname
    merchant_tel: Optional[str]             # merctel

    booking_type: Optional[int]             # bookingtype
    order_form: Optional[str]               # orderform
    order_service_type: Optional[int]       # orderservicetype
    user_type: Optional[int]                # usertype
    subscriber: Optional[int]               # subscriber

    price: Optional[float]                  # price
    original_price: Optional[float]         # original_price

    status: Optional[int]                   # status
    created_at: Optional[datetime]          # createdate
    success_at: Optional[datetime]          # successdate
    pay_expire_at: Optional[datetime]       # payexpdate

    start_at: Optional[datetime]            # startdate
    end_at: Optional[datetime]              # enddate
    stock_start_at: Optional[datetime]      # stockSDate
    stock_end_at: Optional[datetime]        # stockEDate
    stock_date: Optional[datetime]          # stockDate
    delivery_time: Optional[datetime]       # delivery_time

    address: Optional[str]
    business_area: Optional[str]
    remark: Optional[str]

    pay_type: Optional[str]                 # paytype
    pay_id: Optional[str]                   # payid
    pay_card_id: Optional[str]              # paycardid
    pay_trade_no: Optional[str]             # paytrjnnum

    service_ids: Optional[str]
    service_names: Optional[str]
    service_detail_price: Optional[str]

    rule_name: Optional[str]
    rule_names: Optional[str]

    detail_status: Optional[str]
    distribution: Optional[str]
    interface_flag: Optional[str]
    is_comment: Optional[int]

    remark1: Optional[str]
    remark2: Optional[str]
    remark3: Optional[str]
    remark4: Optional[str]
    remark5: Optional[str]
    remark6: Optional[str]

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "BookingOrder":
        return cls(
            order_id=str(d.get("orderid", "")).strip(),
            user_id=str(d.get("userid")).strip() if d.get("userid") is not None else None,

            merchant_code=str(d.get("merccode")).strip() if d.get("merccode") else None,
            merchant_name=str(d.get("mercname")).strip() if d.get("mercname") else None,
            merchant_tel=str(d.get("merctel")).strip() if d.get("merctel") else None,

            booking_type=_to_int(d.get("bookingtype")),
            order_form=str(d.get("orderform")).strip() if d.get("orderform") else None,
            order_service_type=_to_int(d.get("orderservicetype")),
            user_type=_to_int(d.get("usertype")),
            subscriber=_to_int(d.get("subscriber")),

            price=_to_float(d.get("price")),
            original_price=_to_float(d.get("original_price")),

            status=_to_int(d.get("status")),
            created_at=_parse_dt(d.get("createdate")),
            success_at=_parse_dt(d.get("successdate")),
            pay_expire_at=_parse_dt(d.get("payexpdate")),

            start_at=_parse_dt(d.get("startdate")),
            end_at=_parse_dt(d.get("enddate")),
            stock_start_at=_parse_dt(d.get("stockSDate")),
            stock_end_at=_parse_dt(d.get("stockEDate")),
            stock_date=_parse_dt(d.get("stockDate")),
            delivery_time=_parse_dt(d.get("delivery_time")),

            address=str(d.get("address")).strip() if d.get("address") else None,
            business_area=str(d.get("businessArea")).strip() if d.get("businessArea") else None,
            remark=str(d.get("remark")).strip() if d.get("remark") else None,

            pay_type=str(d.get("paytype")).strip() if d.get("paytype") else None,
            pay_id=str(d.get("payid")).strip() if d.get("payid") else None,
            pay_card_id=str(d.get("paycardid")).strip() if d.get("paycardid") else None,
            pay_trade_no=str(d.get("paytrjnnum")).strip() if d.get("paytrjnnum") else None,

            service_ids=str(d.get("serviceids")).strip() if d.get("serviceids") else None,
            service_names=str(d.get("servicenames")).strip() if d.get("servicenames") else None,
            service_detail_price=str(d.get("servicedetailprice")).strip() if d.get("servicedetailprice") else None,

            rule_name=str(d.get("rulename")).strip() if d.get("rulename") else None,
            rule_names=str(d.get("rulenames")).strip() if d.get("rulenames") else None,

            detail_status=str(d.get("detail_status")).strip() if d.get("detail_status") else None,
            distribution=str(d.get("distribution")).strip() if d.get("distribution") else None,
            interface_flag=str(d.get("interfaceflag")).strip() if d.get("interfaceflag") else None,
            is_comment=_to_int(d.get("iscomment")),

            remark1=str(d.get("remark1")).strip() if d.get("remark1") else None,
            remark2=str(d.get("remark2")).strip() if d.get("remark2") else None,
            remark3=str(d.get("remark3")).strip() if d.get("remark3") else None,
            remark4=str(d.get("remark4")).strip() if d.get("remark4") else None,
            remark5=str(d.get("remark5")).strip() if d.get("remark5") else None,
            remark6=str(d.get("remark6")).strip() if d.get("remark6") else None,
        )

    @property
    def is_success(self) -> bool:
        """订单是否成功：通常 status == 1 视为成功"""
        return self.status == 1

    @property
    def needs_payment(self) -> bool:
        """是否仍处于待支付窗口"""
        return (self.price is not None) and (self.price > 0) and (self.pay_expire_at is not None)

    @property
    def is_free_order(self) -> bool:
        """是否为 0 元订单"""
        return (self.price is not None) and (self.price == 0)

    def brief(self) -> str:
        """给日志/打印用的简要描述"""
        return (
            f"[{self.order_id}] merchant={self.merchant_code or '-'} | "
            f"price={self.price} | status={self.status} | "
            f"created_at={self.created_at} | success={self.is_success}"
        )


@dataclass(frozen=True, slots=True)
class BookingResult:
    """体育场次预订接口返回对象"""

    result: str
    message: Optional[str]
    reason: Optional[str]

    order_id: Optional[str]                 # object.orderid
    back_object: Optional[Any]              # backObject 原样保留
    order: Optional[BookingOrder]           # object.order

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "BookingResult":
        obj = d.get("object") or {}
        order_dict = obj.get("order") if isinstance(obj, dict) else None

        return cls(
            result=str(d.get("result", "")).strip(),
            message=str(d.get("message")).strip() if d.get("message") else None,
            reason=str(d.get("reason")).strip() if d.get("reason") else None,

            order_id=str(obj.get("orderid")).strip() if isinstance(obj, dict) and obj.get("orderid") else None,
            back_object=d.get("backObject"),
            order=BookingOrder.from_dict(order_dict) if isinstance(order_dict, dict) else None,
        )

    @property
    def ok(self) -> bool:
        """接口是否返回成功"""
        return self.result == "1"

    @property
    def booking_success(self) -> bool:
        """预订是否成功：接口成功 + 订单成功"""
        return self.ok and (self.order is not None) and self.order.is_success

    def brief(self) -> str:
        """给日志/打印用的简要描述"""
        order_part = self.order.brief() if self.order else "order=None"
        return (
            f"result={self.result} | message={self.message or '-'} | "
            f"order_id={self.order_id or '-'} | {order_part}"
        )


if __name__ == '__main__':
    pass