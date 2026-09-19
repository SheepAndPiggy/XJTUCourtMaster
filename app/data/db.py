"""
数据库，保存用户信息，爬取记录等
"""

import json
from dataclasses import asdict
from datetime import date, datetime
from functools import cached_property
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import pymysql
from pymysql.connections import Connection
from pymysql.cursors import DictCursor

from app.config.env import env_int, env_str

from .data import Field


class _ReconnectMixin:
    """MySQL 连接保活：每次取 cursor 前先 ping(reconnect=True)，
    让长生命周期 Store 在连接被 MySQL 断开（wait_timeout 等）后自动重建，
    避免运行一段时间后所有查询静默失败。"""

    def cursor(self, *args, **kwargs):
        try:
            self.conn.ping(reconnect=True)
        except Exception:
            # ping 失败（如连接已死且无法重建）时，尝试重新连接一次
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = self._connect()
        return self.conn.cursor(*args, **kwargs)


def _default_db_host() -> str:
    return env_str("DB_HOST", "127.0.0.1")


def _default_db_port() -> int:
    return env_int("DB_PORT", 3306)


def _default_db_user() -> str:
    return env_str("DB_USER", "root")


def _default_db_password() -> str:
    return env_str("DB_PASSWORD", "password")


def _default_db_name() -> str:
    return env_str("DB_NAME", "xjtu_court_credict")


class UserCredictStore(_ReconnectMixin):
    """用户凭证数据库（user_cred 表）"""

    def __init__(self):
        self.conn: Connection = self._connect()

    def _connect(self) -> Connection:
        return pymysql.connect(
            host=_default_db_host(),
            port=_default_db_port(),
            user=_default_db_user(),
            password=_default_db_password(),
            database=_default_db_name(),
            charset="utf8mb4",
            cursorclass=DictCursor,
            autocommit=True,
        )

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def load(self, user_key: str) -> Optional[Dict[str, Any]]:
        """
        返回结构：
        {
          "username": "...",
          "password": "...",
          "device_id": "...",
          "id_token": "...",
          "refresh_token": "..."
        }
        查不到则返回 None
        """
        sql = """
            SELECT username, password, device_id, id_token, refresh_token
            FROM user_cred
            WHERE username = %s
            LIMIT 1
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (user_key,))
            row = cur.fetchone()

        if not row:
            return None

        return row

    def save(
        self,
        user_key: str,
        password: str,
        device_id: str,
        id_token: str = "",
        refresh_token: str = "",
    ) -> None:
        """
        插入或更新同一 username 的凭证。
        """
        sql = """
            INSERT INTO user_cred (username, password, device_id, id_token, refresh_token)
            VALUES (%s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                password = VALUES(password),
                device_id = VALUES(device_id),
                id_token = VALUES(id_token),
                refresh_token = VALUES(refresh_token)
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(
                    sql, (user_key, password, device_id, id_token, refresh_token)
                )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def delete(self, user_key: str) -> None:
        sql = "DELETE FROM user_cred WHERE username = %s"
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, (user_key,))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def update_tokens(
        self,
        user_key: str,
        id_token: str,
        refresh_token: str,
    ) -> bool:
        """
        仅更新指定用户的 token。
        返回值：
          - True: 更新成功（用户存在）
          - False: 用户不存在（没有更新到任何行）
        """
        sql = """
            UPDATE user_cred
            SET id_token = %s,
                refresh_token = %s
            WHERE username = %s
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, (id_token, refresh_token, user_key))
                affected = cur.rowcount
            self.conn.commit()
            return affected > 0
        except Exception:
            self.conn.rollback()
            raise

    @cached_property
    def user_keys(self):
        """
        获取所有 user_key（username）列表。
        """
        sql = """
            SELECT username
            FROM user_cred
            ORDER BY username
        """
        with self.conn.cursor() as cur:
            cur.execute(sql)
            rows = cur.fetchall()  # List[Dict[str, Any]] because DictCursor

        return [row["username"] for row in rows]


def _normalize_for_json(obj: Any) -> Any:
    """
    尽量把常见不可 JSON 序列化对象转成可序列化形式。
    - dict/list/str/int/float/bool/None: 原样
    - bytes: 转 utf-8 或 repr
    - set/tuple: 转 list
    - cookiejar / requests.cookies: 尝试 get_dict() / items() 转 dict
    - 其他对象：转 str(obj)
    """
    if obj is None:
        return None
    if isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, bytes):
        try:
            return obj.decode("utf-8")
        except Exception:
            return repr(obj)
    if isinstance(obj, dict):
        return {str(k): _normalize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_normalize_for_json(x) for x in obj]

    # cookies 常见：RequestsCookieJar / http.cookiejar.CookieJar
    # 尝试 get_dict()
    get_dict = getattr(obj, "get_dict", None)
    if callable(get_dict):
        try:
            return _normalize_for_json(get_dict())
        except Exception:
            pass

    # 尝试 items()
    items = getattr(obj, "items", None)
    if callable(items):
        try:
            return _normalize_for_json(dict(items()))
        except Exception:
            pass

    # 兜底：字符串化
    return str(obj)


class UserSessionStore(_ReconnectMixin):
    """
    MySQL 实现：把 state 序列化为 JSON 存到 user_session.state_json
    """

    def __init__(self):
        self.conn: Connection = self._connect()

    def _connect(self) -> Connection:
        return pymysql.connect(
            host=_default_db_host(),
            port=_default_db_port(),
            user=_default_db_user(),
            password=_default_db_password(),
            database=_default_db_name(),
            charset="utf8mb4",
            cursorclass=DictCursor,
            autocommit=True,
        )

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def load(self, user_key: str) -> Optional[Dict[str, Any]]:
        sql = """
            SELECT state_json
            FROM user_session
            WHERE user_key = %s
            LIMIT 1
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (user_key,))
            row = cur.fetchone()

        if not row:
            return None

        try:
            state = json.loads(row["state_json"])
        except Exception:
            # 数据损坏或历史格式不一致时兜底
            return None

        # 确保返回类型是 dict
        return state if isinstance(state, dict) else None

    def save(self, user_key: str, state: Dict[str, Any]) -> None:
        normalized = _normalize_for_json(state)
        state_json = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))

        sql = """
            INSERT INTO user_session (user_key, state_json)
            VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE
                state_json = VALUES(state_json)
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, (user_key, state_json))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def delete(self, user_key: str) -> None:
        sql = "DELETE FROM user_session WHERE user_key = %s"
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, (user_key,))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise


def _to_int(x: Any) -> Optional[int]:
    try:
        if x is None:
            return None
        return int(x)
    except Exception:
        return None


def _to_str(x: Any) -> Optional[str]:
    if x is None:
        return None
    s = str(x)
    return s if s != "" else None


def _parse_datetime(s: Any) -> Optional[datetime]:
    """
    解析类似 '2026-01-10 18:22:22' 的时间字符串。
    解析失败返回 None。
    """
    if not s:
        return None
    if isinstance(s, datetime):
        return s
    try:
        return datetime.strptime(str(s), "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


class VenueStore(_ReconnectMixin):
    """
    场馆数据仓库（venue 表）
    - 单表设计：核心字段 + raw_json（完整保留原始响应）
    """

    def __init__(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        user: str | None = None,
        password: str | None = None,
        database: str | None = None,
        charset: str = "utf8mb4",
        autocommit: bool = True,
    ):
        self._db_params = dict(
            host=host or _default_db_host(),
            port=_default_db_port() if port is None else port,
            user=user or _default_db_user(),
            password=_default_db_password() if password is None else password,
            database=database or _default_db_name(),
            charset=charset,
            cursorclass=DictCursor,
            autocommit=autocommit,
        )
        self.conn: Connection = self._connect()

    def _connect(self) -> Connection:
        return pymysql.connect(**self._db_params)

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def ensure_table(self) -> None:
        """
        创建单表 venue（如果不存在）。
        注意：MySQL 5.7+ 支持 JSON 类型；MySQL 8.0 推荐。
        """
        sql = """
        CREATE TABLE IF NOT EXISTS venue (
            venue_id        BIGINT UNSIGNED NOT NULL COMMENT '原始字段 id',
            merccode        VARCHAR(32)      NULL COMMENT '原始字段 merccode',
            name            VARCHAR(255)     NULL COMMENT '原始字段 name',
            address         VARCHAR(255)     NULL COMMENT '原始字段 address',

            servicetype_id  INT              NULL COMMENT '原始字段 servicetype',
            status          TINYINT          NULL COMMENT '原始字段 status',
            remain          INT              NULL COMMENT '原始字段 remain',

            advanceday      INT              NULL COMMENT '原始字段 advanceday',
            advancenum      INT              NULL COMMENT '原始字段 advancenum',
            maxpeople       INT              NULL COMMENT '原始字段 maxpeople',
            minpeople       INT              NULL COMMENT '原始字段 minpeople',

            coordinatedes   TEXT             NULL COMMENT '原始字段 coordinatedes（逗号分隔）',
            image           TEXT             NULL COMMENT '原始字段 image（逗号分隔）',
            memo            TEXT             NULL COMMENT '原始字段 memo',
            flag            VARCHAR(64)      NULL COMMENT '原始字段 flag',

            icon            VARCHAR(128)     NULL COMMENT '原始字段 icon',
            firstchart       CHAR(2)         NULL COMMENT '原始字段 firstchart',
            view_name       VARCHAR(32)      NULL COMMENT '原始字段 view_name',
            xy              VARCHAR(32)      NULL COMMENT '原始字段 xy',
            remark          VARCHAR(32)      NULL COMMENT '原始字段 remark',

            api_updated_at  DATETIME         NULL COMMENT '原始字段 newDate（接口更新时间）',
            raw_json        JSON             NOT NULL COMMENT '原始整条 dict（完整保留）',

            ingested_at     TIMESTAMP        NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at      TIMESTAMP        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,

            PRIMARY KEY (venue_id),
            KEY idx_status_remain (status, remain),
            KEY idx_merccode (merccode),
            KEY idx_servicetype (servicetype_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """
        with self.conn.cursor() as cur:
            cur.execute(sql)
        self.conn.commit()

    def _extract_row(self, venue: Mapping[str, Any]) -> Dict[str, Any]:
        """
        从原始 venue dict 中抽取单表字段 + raw_json。
        缺失字段允许为 None。
        """
        venue_id = _to_int(venue.get("id"))
        if venue_id is None:
            raise ValueError("venue['id'] 缺失或不可转为整数，无法入库。")

        row: Dict[str, Any] = {
            "venue_id": venue_id,
            "merccode": _to_str(venue.get("merccode")),
            "name": _to_str(venue.get("name")),
            "address": _to_str(venue.get("address")),
            "servicetype_id": _to_int(venue.get("servicetype")),
            "status": _to_int(venue.get("status")),
            "remain": _to_int(venue.get("remain")),
            "advanceday": _to_int(venue.get("advanceday")),
            "advancenum": _to_int(venue.get("advancenum")),
            "maxpeople": _to_int(venue.get("maxpeople")),
            "minpeople": _to_int(venue.get("minpeople")),
            "coordinatedes": _to_str(venue.get("coordinatedes")),
            "image": _to_str(venue.get("image")),
            "memo": _to_str(venue.get("memo")),
            "flag": _to_str(venue.get("flag")),
            "icon": _to_str(venue.get("icon")),
            "firstchart": _to_str(venue.get("firstchart")),
            "view_name": _to_str(venue.get("view_name")),
            "xy": _to_str(venue.get("xy")),
            "remark": _to_str(venue.get("remark")),
            "api_updated_at": _parse_datetime(venue.get("newDate")),
            "raw_json": json.dumps(venue, ensure_ascii=False),
        }
        return row

    def save(self, venue: Mapping[str, Any]) -> None:
        """
        插入或更新同一 venue_id 的场馆数据（UPSERT）。
        """
        row = self._extract_row(venue)

        sql = """
        INSERT INTO venue (
            venue_id, merccode, name, address,
            servicetype_id, status, remain,
            advanceday, advancenum, maxpeople, minpeople,
            coordinatedes, image, memo, flag,
            icon, firstchart, view_name, xy, remark,
            api_updated_at, raw_json
        ) VALUES (
            %(venue_id)s, %(merccode)s, %(name)s, %(address)s,
            %(servicetype_id)s, %(status)s, %(remain)s,
            %(advanceday)s, %(advancenum)s, %(maxpeople)s, %(minpeople)s,
            %(coordinatedes)s, %(image)s, %(memo)s, %(flag)s,
            %(icon)s, %(firstchart)s, %(view_name)s, %(xy)s, %(remark)s,
            %(api_updated_at)s, CAST(%(raw_json)s AS JSON)
        )
        ON DUPLICATE KEY UPDATE
            merccode       = VALUES(merccode),
            name           = VALUES(name),
            address        = VALUES(address),
            servicetype_id = VALUES(servicetype_id),
            status         = VALUES(status),
            remain         = VALUES(remain),
            advanceday     = VALUES(advanceday),
            advancenum     = VALUES(advancenum),
            maxpeople      = VALUES(maxpeople),
            minpeople      = VALUES(minpeople),
            coordinatedes  = VALUES(coordinatedes),
            image          = VALUES(image),
            memo           = VALUES(memo),
            flag           = VALUES(flag),
            icon           = VALUES(icon),
            firstchart     = VALUES(firstchart),
            view_name      = VALUES(view_name),
            xy             = VALUES(xy),
            remark         = VALUES(remark),
            api_updated_at = VALUES(api_updated_at),
            raw_json       = VALUES(raw_json);
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, row)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def save_many(
        self, venues: Sequence[Mapping[str, Any]], *, batch_size: int = 200
    ) -> int:
        """
        批量入库（分批 executemany），返回成功处理的条数（尝试条数）。
        """
        if not venues:
            return 0

        sql = """
        INSERT INTO venue (
            venue_id, merccode, name, address,
            servicetype_id, status, remain,
            advanceday, advancenum, maxpeople, minpeople,
            coordinatedes, image, memo, flag,
            icon, firstchart, view_name, xy, remark,
            api_updated_at, raw_json
        ) VALUES (
            %(venue_id)s, %(merccode)s, %(name)s, %(address)s,
            %(servicetype_id)s, %(status)s, %(remain)s,
            %(advanceday)s, %(advancenum)s, %(maxpeople)s, %(minpeople)s,
            %(coordinatedes)s, %(image)s, %(memo)s, %(flag)s,
            %(icon)s, %(firstchart)s, %(view_name)s, %(xy)s, %(remark)s,
            %(api_updated_at)s, CAST(%(raw_json)s AS JSON)
        )
        ON DUPLICATE KEY UPDATE
            merccode       = VALUES(merccode),
            name           = VALUES(name),
            address        = VALUES(address),
            servicetype_id = VALUES(servicetype_id),
            status         = VALUES(status),
            remain         = VALUES(remain),
            advanceday     = VALUES(advanceday),
            advancenum     = VALUES(advancenum),
            maxpeople      = VALUES(maxpeople),
            minpeople      = VALUES(minpeople),
            coordinatedes  = VALUES(coordinatedes),
            image          = VALUES(image),
            memo           = VALUES(memo),
            flag           = VALUES(flag),
            icon           = VALUES(icon),
            firstchart     = VALUES(firstchart),
            view_name      = VALUES(view_name),
            xy             = VALUES(xy),
            remark         = VALUES(remark),
            api_updated_at = VALUES(api_updated_at),
            raw_json       = VALUES(raw_json);
        """

        rows: List[Dict[str, Any]] = [self._extract_row(v) for v in venues]

        try:
            with self.conn.cursor() as cur:
                for i in range(0, len(rows), batch_size):
                    cur.executemany(sql, rows[i : i + batch_size])
            self.conn.commit()
            return len(rows)
        except Exception:
            self.conn.rollback()
            raise

    def load(self, venue_id: int, *, with_raw: bool = True) -> Optional[Dict[str, Any]]:
        """
        根据 venue_id 获取一条记录。
        with_raw=True 时，会把 raw_json 解析回 dict 放到返回值的 raw 字段里。
        """
        sql = """
        SELECT *
        FROM venue
        WHERE venue_id = %s
        LIMIT 1
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (venue_id,))
            row = cur.fetchone()

        if not row:
            return None

        if with_raw:
            try:
                row["raw"] = json.loads(row["raw_json"])
            except Exception:
                row["raw"] = None

        return row

    def delete(self, venue_id: int) -> None:
        sql = "DELETE FROM venue WHERE venue_id = %s"
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, (venue_id,))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def venue_ids(self) -> List[int]:
        """
        获取所有 venue_id 列表。
        """
        sql = "SELECT venue_id FROM venue ORDER BY venue_id"
        with self.conn.cursor() as cur:
            cur.execute(sql)
            rows = cur.fetchall()
        return [int(r["venue_id"]) for r in rows]

    def query_available(
        self,
        *,
        servicetype_id: Optional[int] = None,
        keyword: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        """
        查询“可用”的场馆：status=1 且 remain>0
        - servicetype_id: 可选过滤
        - keyword: name/address 模糊匹配
        """
        where = ["status = 1", "remain > 0"]
        params: List[Any] = []

        if servicetype_id is not None:
            where.append("servicetype_id = %s")
            params.append(servicetype_id)

        if keyword:
            where.append("(name LIKE %s OR address LIKE %s)")
            kw = f"%{keyword}%"
            params.extend([kw, kw])

        sql = f"""
        SELECT venue_id, name, address, remain, servicetype_id, merccode, api_updated_at
        FROM venue
        WHERE {' AND '.join(where)}
        ORDER BY remain DESC, venue_id ASC
        LIMIT %s
        """
        params.append(limit)

        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return cur.fetchall()

    @staticmethod
    def _to_dict(raw_json_value: Any) -> Dict[str, Any]:
        """把 raw_json 字段转回 dict，兼容 JSON/TEXT/bytes/dict。"""
        if raw_json_value is None:
            return {}
        if isinstance(raw_json_value, dict):
            return raw_json_value
        if isinstance(raw_json_value, (bytes, bytearray)):
            raw_json_value = raw_json_value.decode("utf8", errors="replace")
        if isinstance(raw_json_value, str):
            try:
                v = json.loads(raw_json_value)
                return v if isinstance(v, dict) else {"_raw": v}
            except json.JSONDecodeError:
                return {"_raw_text": raw_json_value}
        return {"_raw_unknown": raw_json_value}

    def load_all_raw(
        self,
        *,
        status: Optional[int] = None,
        servicetype: Optional[int] = None,
        order_by: str = "venue_id",
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """
        获取所有场馆 raw_dict 列表（一次性加载到内存）。
        """
        where = []
        params: List[Any] = []

        if status is not None:
            where.append("status = %s")
            params.append(status)
        if servicetype is not None:
            where.append("servicetype = %s")
            params.append(servicetype)

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        limit_sql = ""
        if limit is not None:
            limit_sql = "LIMIT %s OFFSET %s"
            params.extend([limit, offset])

        sql = f"""
            SELECT raw_json
            FROM venue
            {where_sql}
            ORDER BY {order_by}
            {limit_sql}
        """

        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()

        return [self._to_dict(row.get("raw_json")) for row in rows]


def _parse_date(v: Any) -> Optional[date]:
    """
    把常见输入解析为 date：
    - date      -> 原样返回
    - datetime  -> 取 .date()
    - 'YYYY-MM-DD'
    - 'YYYY-MM-DD HH:MM:SS'
    - ISO datetime 字符串，如 '2026-03-19T08:00:00'
    解析失败返回 None
    """
    if v is None:
        return None

    if isinstance(v, date) and not isinstance(v, datetime):
        return v

    if isinstance(v, datetime):
        return v.date()

    s = str(v).strip()
    if not s:
        return None

    # 先尝试最常见的纯日期
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        pass

    # 常见日期时间格式
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d",
        "%Y/%m/%d %H:%M:%S",
    ):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue

    # ISO 8601：2026-03-19T08:00:00 / 带时区也尽量兼容
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        return None


class FieldStore(_ReconnectMixin):
    """
    场地时段数据仓库（field_slot 表）
    - 单表设计：一条记录 = 一个场地在某一天某个 time_no 的一个时段库存
    - 核心扁平字段 + raw_json（完整保留原始响应）
    """

    def __init__(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        user: str | None = None,
        password: str | None = None,
        database: str | None = None,
        charset: str = "utf8mb4",
        autocommit: bool = True,
    ):
        self._db_params = dict(
            host=host or _default_db_host(),
            port=_default_db_port() if port is None else port,
            user=user or _default_db_user(),
            password=_default_db_password() if password is None else password,
            database=database or _default_db_name(),
            charset=charset,
            cursorclass=DictCursor,
            autocommit=autocommit,
        )
        self.conn: Connection = self._connect()

    def _connect(self) -> Connection:
        return pymysql.connect(**self._db_params)

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def ensure_table(self) -> None:
        """
        创建单表 field_slot（如果不存在）。
        一条记录对应一个“场地 + 日期 + 时间段”。
        """
        sql = """
        CREATE TABLE IF NOT EXISTS field_slot (
            slot_key        VARCHAR(128)     NOT NULL COMMENT '稳定主键：优先 field_id:stock_id，否则 field_id:day:time_no',

            field_id        VARCHAR(64)      NOT NULL COMMENT '外层字段 id',
            code_name       VARCHAR(128)     NULL COMMENT '外层字段 name',
            display_name    VARCHAR(128)     NULL COMMENT '外层字段 sname',
            num             INT              NULL COMMENT '外层字段 num',
            field_status    TINYINT          NULL COMMENT '外层字段 status',
            outer_stock_id  BIGINT           NULL COMMENT '外层字段 stockid',

            service_id      INT              NULL COMMENT '内层 stock.serviceid',
            stock_id        BIGINT           NULL COMMENT '内层 stock.id（为空时回退 outer_stock_id）',
            day             DATE             NULL COMMENT '内层 stock.s_date',
            time_no         VARCHAR(32)      NULL COMMENT '内层 stock.time_no',

            total_count     INT              NULL COMMENT '内层 stock.all_count',
            used_count      INT              NULL COMMENT '内层 stock.using_num',
            remain          INT              NULL COMMENT '计算字段 total_count - used_count',
            advance_num     INT              NULL COMMENT '内层 stock.advancenum',

            price           INT              NULL COMMENT '内层 stock.price',
            original_price  INT              NULL COMMENT '内层 stock.original_price',
            stock_status    TINYINT          NULL COMMENT '内层 stock.status',
            in_expiry       TINYINT          NULL COMMENT '内层 stock.timeinexpiry 解析后的 bool(0/1)',

            raw_json        JSON             NOT NULL COMMENT '原始整条 dict（完整保留）',

            ingested_at     TIMESTAMP        NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at      TIMESTAMP        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,

            PRIMARY KEY (slot_key),
            KEY idx_field_day (field_id, day),
            KEY idx_day_time (day, time_no),
            KEY idx_available (field_status, stock_status, remain),
            KEY idx_stock_id (stock_id),
            KEY idx_service_id (service_id),
            KEY idx_code_name (code_name)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """
        with self.conn.cursor() as cur:
            cur.execute(sql)
        self.conn.commit()

    @staticmethod
    def _json_default(obj: Any) -> str:
        """json.dumps 的默认序列化器，兼容 date/datetime。"""
        if isinstance(obj, (date, datetime)):
            return obj.isoformat()
        return str(obj)

    @staticmethod
    def _make_slot_key(
        *,
        field_id: str,
        stock_id: Optional[int],
        day: Optional[date],
        time_no: Optional[str],
    ) -> str:
        """
        构造稳定主键：
        - 有 stock_id：field_id:stock_id
        - 无 stock_id：field_id:YYYY-MM-DD:08:00-09:00
        """
        field_id = (field_id or "").strip()
        if not field_id:
            raise ValueError("field_id 为空，无法生成 slot_key。")

        if stock_id is not None:
            return f"{field_id}:{stock_id}"

        day_s = day.isoformat() if isinstance(day, date) else ""
        time_s = (time_no or "").strip()
        return f"{field_id}:{day_s}:{time_s}"

    def _extract_row(
        self, field_like: Union[Mapping[str, Any], "Field"]
    ) -> Dict[str, Any]:
        """
        从原始 field dict 或 Field 对象中抽取单表字段 + raw_json。
        """
        if isinstance(field_like, Mapping):
            raw_dict: Dict[str, Any] = dict(field_like)
            field_obj = Field.from_dict(raw_dict)
        elif isinstance(field_like, Field):
            field_obj = field_like
            raw_dict = asdict(field_like)
        else:
            raise TypeError("field_like 必须是 Mapping[str, Any] 或 Field 对象。")

        field_id = (field_obj.field_id or "").strip()
        if not field_id:
            raise ValueError("field.field_id 缺失，无法入库。")

        stock = field_obj.stock
        slot_key = self._make_slot_key(
            field_id=field_id,
            stock_id=stock.stock_id if stock else field_obj.stock_id,
            day=field_obj.day,
            time_no=field_obj.time_no,
        )

        remain = stock.remain if stock else None

        row: Dict[str, Any] = {
            "slot_key": slot_key,
            "field_id": field_id,
            "code_name": field_obj.code_name,
            "display_name": field_obj.display_name,
            "num": field_obj.num,
            "field_status": field_obj.status,
            "outer_stock_id": field_obj.stock_id,
            "service_id": field_obj.service_id,
            "stock_id": stock.stock_id if stock else field_obj.stock_id,
            "day": field_obj.day,
            "time_no": field_obj.time_no,
            "total_count": stock.total_count if stock else None,
            "used_count": stock.used_count if stock else None,
            "remain": remain,
            "advance_num": stock.advance_num if stock else None,
            "price": stock.price if stock else None,
            "original_price": stock.original_price if stock else None,
            "stock_status": stock.status if stock else None,
            "in_expiry": (
                int(stock.in_expiry)
                if (stock and stock.in_expiry is not None)
                else None
            ),
            "raw_json": json.dumps(
                raw_dict, ensure_ascii=False, default=self._json_default
            ),
        }
        return row

    def save(self, field_like: Union[Mapping[str, Any], "Field"]) -> None:
        """
        插入或更新同一 slot_key 的场地时段数据（UPSERT）。
        """
        row = self._extract_row(field_like)

        sql = """
        INSERT INTO field_slot (
            slot_key,
            field_id, code_name, display_name, num, field_status, outer_stock_id,
            service_id, stock_id, day, time_no,
            total_count, used_count, remain, advance_num,
            price, original_price, stock_status, in_expiry,
            raw_json
        ) VALUES (
            %(slot_key)s,
            %(field_id)s, %(code_name)s, %(display_name)s, %(num)s, %(field_status)s, %(outer_stock_id)s,
            %(service_id)s, %(stock_id)s, %(day)s, %(time_no)s,
            %(total_count)s, %(used_count)s, %(remain)s, %(advance_num)s,
            %(price)s, %(original_price)s, %(stock_status)s, %(in_expiry)s,
            CAST(%(raw_json)s AS JSON)
        )
        ON DUPLICATE KEY UPDATE
            field_id       = VALUES(field_id),
            code_name      = VALUES(code_name),
            display_name   = VALUES(display_name),
            num            = VALUES(num),
            field_status   = VALUES(field_status),
            outer_stock_id = VALUES(outer_stock_id),

            service_id     = VALUES(service_id),
            stock_id       = VALUES(stock_id),
            day            = VALUES(day),
            time_no        = VALUES(time_no),

            total_count    = VALUES(total_count),
            used_count     = VALUES(used_count),
            remain         = VALUES(remain),
            advance_num    = VALUES(advance_num),

            price          = VALUES(price),
            original_price = VALUES(original_price),
            stock_status   = VALUES(stock_status),
            in_expiry      = VALUES(in_expiry),

            raw_json       = VALUES(raw_json);
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, row)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def save_many(
        self,
        fields: Sequence[Union[Mapping[str, Any], "Field"]],
        *,
        batch_size: int = 200,
    ) -> int:
        """
        批量入库（分批 executemany），返回成功处理的条数（尝试条数）。
        """
        if not fields:
            return 0

        sql = """
        INSERT INTO field_slot (
            slot_key,
            field_id, code_name, display_name, num, field_status, outer_stock_id,
            service_id, stock_id, day, time_no,
            total_count, used_count, remain, advance_num,
            price, original_price, stock_status, in_expiry,
            raw_json
        ) VALUES (
            %(slot_key)s,
            %(field_id)s, %(code_name)s, %(display_name)s, %(num)s, %(field_status)s, %(outer_stock_id)s,
            %(service_id)s, %(stock_id)s, %(day)s, %(time_no)s,
            %(total_count)s, %(used_count)s, %(remain)s, %(advance_num)s,
            %(price)s, %(original_price)s, %(stock_status)s, %(in_expiry)s,
            CAST(%(raw_json)s AS JSON)
        )
        ON DUPLICATE KEY UPDATE
            field_id       = VALUES(field_id),
            code_name      = VALUES(code_name),
            display_name   = VALUES(display_name),
            num            = VALUES(num),
            field_status   = VALUES(field_status),
            outer_stock_id = VALUES(outer_stock_id),

            service_id     = VALUES(service_id),
            stock_id       = VALUES(stock_id),
            day            = VALUES(day),
            time_no        = VALUES(time_no),

            total_count    = VALUES(total_count),
            used_count     = VALUES(used_count),
            remain         = VALUES(remain),
            advance_num    = VALUES(advance_num),

            price          = VALUES(price),
            original_price = VALUES(original_price),
            stock_status   = VALUES(stock_status),
            in_expiry      = VALUES(in_expiry),

            raw_json       = VALUES(raw_json);
        """

        rows: List[Dict[str, Any]] = [self._extract_row(f) for f in fields]

        try:
            with self.conn.cursor() as cur:
                for i in range(0, len(rows), batch_size):
                    cur.executemany(sql, rows[i : i + batch_size])
            self.conn.commit()
            return len(rows)
        except Exception:
            self.conn.rollback()
            raise

    def load(self, slot_key: str, *, with_raw: bool = True) -> Optional[Dict[str, Any]]:
        """
        根据 slot_key 获取一条记录。
        with_raw=True 时，会把 raw_json 解析回 dict 放到返回值的 raw 字段里。
        """
        sql = """
        SELECT *
        FROM field_slot
        WHERE slot_key = %s
        LIMIT 1
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (slot_key,))
            row = cur.fetchone()

        if not row:
            return None

        if with_raw:
            try:
                row["raw"] = json.loads(row["raw_json"])
            except Exception:
                row["raw"] = None

        return row

    def load_by_field_time(
        self,
        *,
        field_id: Union[str, int],
        day: Union[str, date],
        time_no: str,
        with_raw: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        根据 field_id + day + time_no 获取一条记录。
        """
        if isinstance(day, str):
            day = _parse_date(day)

        sql = """
        SELECT *
        FROM field_slot
        WHERE field_id = %s AND day = %s AND time_no = %s
        LIMIT 1
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (str(field_id).strip(), day, (time_no or "").strip()))
            row = cur.fetchone()

        if not row:
            return None

        if with_raw:
            try:
                row["raw"] = json.loads(row["raw_json"])
            except Exception:
                row["raw"] = None

        return row

    def delete(self, slot_key: str) -> None:
        sql = "DELETE FROM field_slot WHERE slot_key = %s"
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, (slot_key,))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def slot_keys(self) -> List[str]:
        """
        获取所有 slot_key 列表。
        """
        sql = "SELECT slot_key FROM field_slot ORDER BY day, time_no, field_id"
        with self.conn.cursor() as cur:
            cur.execute(sql)
            rows = cur.fetchall()
        return [str(r["slot_key"]) for r in rows]

    def query_available(
        self,
        *,
        day: Optional[Union[str, date]] = None,
        time_no: Optional[str] = None,
        service_id: Optional[int] = None,
        keyword: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        """
        查询“可预约”的场地时段：
        - field_status = 1
        - stock_status = 1
        - remain > 0
        """
        where = ["field_status = 1", "stock_status = 1", "remain > 0"]
        params: List[Any] = []

        if day is not None:
            if isinstance(day, str):
                day = _parse_date(day)
            where.append("day = %s")
            params.append(day)

        if time_no:
            where.append("time_no = %s")
            params.append((time_no or "").strip())

        if service_id is not None:
            where.append("service_id = %s")
            params.append(service_id)

        if keyword:
            where.append("(display_name LIKE %s OR code_name LIKE %s)")
            kw = f"%{keyword}%"
            params.extend([kw, kw])

        sql = f"""
        SELECT
            slot_key, field_id, code_name, display_name,
            day, time_no, remain, price, service_id,
            stock_id, field_status, stock_status
        FROM field_slot
        WHERE {' AND '.join(where)}
        ORDER BY day ASC, time_no ASC, remain DESC, field_id ASC
        LIMIT %s
        """
        params.append(limit)

        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return cur.fetchall()

    def query_by_time(
        self,
        *,
        day: Union[str, date],
        time_no: str,
        only_available: bool = False,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """
        查询某一天某个时段下的所有场地。
        """
        if isinstance(day, str):
            day = _parse_date(day)

        where = ["day = %s", "time_no = %s"]
        params: List[Any] = [day, (time_no or "").strip()]

        if only_available:
            where.extend(["field_status = 1", "stock_status = 1", "remain > 0"])

        sql = f"""
        SELECT
            slot_key, field_id, code_name, display_name,
            day, time_no, remain, price, stock_id,
            total_count, used_count, field_status, stock_status
        FROM field_slot
        WHERE {' AND '.join(where)}
        ORDER BY CAST(num AS SIGNED) ASC, field_id ASC
        LIMIT %s
        """
        params.append(limit)

        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return cur.fetchall()

    def query_by_field(
        self,
        *,
        field: Union["Field", str, int],
        day: Optional[Union[str, date]] = None,
        only_available: bool = False,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """
        查询某个场地的时间列表。
        这里按 code_name 匹配，和你 Field.times_by_field 的逻辑保持一致。
        """
        field_code_name = (
            field.code_name if isinstance(field, Field) else str(field).strip()
        )

        where = ["code_name = %s"]
        params: List[Any] = [field_code_name]

        if day is not None:
            if isinstance(day, str):
                day = _parse_date(day)
            where.append("day = %s")
            params.append(day)

        if only_available:
            where.extend(["field_status = 1", "stock_status = 1", "remain > 0"])

        sql = f"""
        SELECT
            slot_key, field_id, code_name, display_name,
            day, time_no, remain, price, stock_id,
            total_count, used_count, field_status, stock_status
        FROM field_slot
        WHERE {' AND '.join(where)}
        ORDER BY day ASC, time_no ASC, field_id ASC
        LIMIT %s
        """
        params.append(limit)

        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return cur.fetchall()

    @staticmethod
    def _to_dict(raw_json_value: Any) -> Dict[str, Any]:
        """把 raw_json 字段转回 dict，兼容 JSON/TEXT/bytes/dict。"""
        if raw_json_value is None:
            return {}
        if isinstance(raw_json_value, dict):
            return raw_json_value
        if isinstance(raw_json_value, (bytes, bytearray)):
            raw_json_value = raw_json_value.decode("utf8", errors="replace")
        if isinstance(raw_json_value, str):
            try:
                v = json.loads(raw_json_value)
                return v if isinstance(v, dict) else {"_raw": v}
            except json.JSONDecodeError:
                return {"_raw_text": raw_json_value}
        return {"_raw_unknown": raw_json_value}

    def load_all_raw(
        self,
        *,
        day: Optional[Union[str, date]] = None,
        time_no: Optional[str] = None,
        field_status: Optional[int] = None,
        stock_status: Optional[int] = None,
        service_id: Optional[int] = None,
        order_by: str = "day, time_no, field_id",
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """
        获取所有场地时段 raw_dict 列表（一次性加载到内存）。
        """
        self.conn.ping(reconnect=True)
        where = []
        params: List[Any] = []

        if day is not None:
            if isinstance(day, str):
                day = _parse_date(day)
            where.append("day = %s")
            params.append(day)

        if time_no:
            where.append("time_no = %s")
            params.append((time_no or "").strip())

        if field_status is not None:
            where.append("field_status = %s")
            params.append(field_status)

        if stock_status is not None:
            where.append("stock_status = %s")
            params.append(stock_status)

        if service_id is not None:
            where.append("service_id = %s")
            params.append(service_id)

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        limit_sql = ""
        if limit is not None:
            limit_sql = "LIMIT %s OFFSET %s"
            params.extend([limit, offset])

        sql = f"""
            SELECT raw_json
            FROM field_slot
            {where_sql}
            ORDER BY {order_by}
            {limit_sql}
        """

        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()

        return [self._to_dict(row.get("raw_json")) for row in rows]

    def delete_expired(self, *, before_day: Optional[date] = None) -> int:
        """
        删除指定日期之前的所有场地时段数据。

        - before_day 不传时，默认使用今天
        - 删除条件：day < before_day

        返回：
            实际删除的记录数
        """
        if before_day is None:
            before_day = date.today()

        sql = """
        DELETE FROM field_slot
        WHERE day IS NOT NULL
          AND day < %s
        """

        try:
            with self.conn.cursor() as cur:
                affected = cur.execute(sql, (before_day,))
            self.conn.commit()
            return int(affected)
        except Exception:
            self.conn.rollback()
            raise
