"""
爬虫相关对象、函数
"""

import json
import random
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.cookiejar import Cookie
from json import JSONDecodeError
from threading import Lock, RLock
from typing import Any, Callable, Dict, Mapping, Optional

import requests
from requests import RequestException
from requests.adapters import HTTPAdapter
from requests.cookies import RequestsCookieJar
from urllib3.util.retry import Retry

from app import logger_set_up

from ..config.env import env_bool, env_float, env_int, env_str
from ..config.sys_config import Urls
from ..data.data import BookingResult, Field, UserManagedSession, Venue
from ..data.db import FieldStore, UserCredictStore, UserSessionStore, VenueStore
from ..service.captcha import CaptchaHandler
from .utils import encrypt_with_rsa, gen_device_id

logger = logger_set_up(__name__)
DEFAULT_USER_AGENT = env_str(
    "COURT_CLIENT_USER_AGENT",
    "Dalvik/2.1.0 (Linux; U; Android 13; Pixel 7 Build/TQ3A.230805.001)",
)
DEFAULT_TIMEOUT = env_float("COURT_DEFAULT_TIMEOUT", 10.0)
DEFAULT_RETRIES = env_int("COURT_REQUEST_RETRIES", 5)
DEFAULT_BACKOFF = env_float("COURT_REQUEST_BACKOFF", 0.3)
DEFAULT_VERIFY_SSL = env_bool("COURT_VERIFY_SSL", True)
COURT_CLIENT_APP_ID = env_str("COURT_CLIENT_APP_ID", "com.supwisdom.xjtu")
COURT_BOOKING_APP_ID = env_int("COURT_BOOKING_APP_ID", 1659)
COURT_REDIRECT_URI = env_str(
    "COURT_REDIRECT_URI",
    f"{env_str('XJTU_APP_HOST', 'http://202.117.17.144:8080').rstrip('/')}/web/cas/oauth2url.html",
)
COURT_X_REQUESTED_WITH = env_str("COURT_X_REQUESTED_WITH", COURT_CLIENT_APP_ID)
COURT_PAY_TOKEN_SUFFIX = env_str(
    "COURT_PAY_TOKEN_SUFFIX",
    "synjoneshttp://202.117.17.144:8071",
)


class MFARequiredError(Exception):
    def __init__(
        self, username: str, mfa_state: str, gid: str, phone: str, device_id: str
    ):
        super().__init__(f"用户 {username} 登录需要短信验证码")
        self.username = username
        self.mfa_state = mfa_state
        self.gid = gid
        self.phone = phone
        self.device_id = device_id


class UserSession(requests.Session):
    def __init__(
        self,
        *,
        default_timeout: float = DEFAULT_TIMEOUT,
        user_agent: str = DEFAULT_USER_AGENT,
        retries: int = DEFAULT_RETRIES,
        backoff: float = DEFAULT_BACKOFF,
        verify: bool = DEFAULT_VERIFY_SSL,
        proxies: Optional[Mapping[str, str]] = None,
    ):
        super().__init__()

        self.default_timeout = default_timeout
        self.verify = verify
        if proxies:
            self.proxies.update(proxies)

        self.headers.update(
            {
                "User-Agent": user_agent,
                "Accept": "application/json",
                "Content-Type": "application/json; charset=utf-8",
                "Accept-Encoding": "gzip",
                "Connection": "keep-alive",
            }
        )

        # 重试
        retry = Retry(
            total=retries,
            connect=retries,
            read=retries,
            status=retries,
            backoff_factor=backoff,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.mount("http://", adapter)
        self.mount("https://", adapter)

        self._retries = retries
        self._backoff = backoff

    @staticmethod
    def _url(u: Any) -> str:
        # 兼容Enum类型的网址
        return getattr(u, "value", u)

    def request(self, method: str, url: Any, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", self.default_timeout)
        kwargs.setdefault("verify", self.verify)

        return super().request(method, self._url(url), **kwargs)

    @staticmethod
    def _cookie_to_dict(c: Cookie) -> Dict[str, Any]:
        return {
            "name": c.name,
            "value": c.value,
            "domain": c.domain,
            "path": c.path,
            "secure": c.secure,
            "expires": c.expires,
            "rest": c._rest,  # 可能包含 HttpOnly 等
            "version": c.version,
        }

    @staticmethod
    def _dict_to_cookie(d: Dict[str, Any]) -> Cookie:
        domain = d.get("domain", "")
        return Cookie(
            version=int(d.get("version", 0)),
            name=d["name"],
            value=d["value"],
            port=None,
            port_specified=False,
            domain=domain,
            domain_specified=bool(domain),
            domain_initial_dot=domain.startswith("."),
            path=d.get("path", "/"),
            path_specified=True,
            secure=bool(d.get("secure", False)),
            expires=d.get("expires"),
            discard=d.get("expires") is None,
            comment=None,
            comment_url=None,
            rest=d.get("rest", {}),
            rfc2109=False,
        )

    def export_state(self) -> Dict[str, Any]:
        """
        返回一个可 JSON 序列化的 dict，用于持久化与恢复 session。
        """
        cookies = [self._cookie_to_dict(c) for c in self.cookies]

        state = {
            "default_timeout": self.default_timeout,
            "verify": self.verify,
            "proxies": dict(self.proxies) if self.proxies else {},
            "headers": dict(self.headers),
            "cookies": cookies,
            "retries": getattr(self, "_retries", None),
            "backoff": getattr(self, "_backoff", None),
        }
        return state

    @classmethod
    def from_state(cls, state: Dict[str, Any]) -> "UserSession":
        """
        根据 export_state() 得到的 dict 恢复一个新的 UserSession 实例。
        """
        sess = cls(
            default_timeout=float(state.get("default_timeout", 10.0)),
            user_agent=str(state.get("headers", {}).get("User-Agent", ""))
            or "Dalvik/2.1.0 (Linux; U; Android 13; Pixel 7 Build/TQ3A.230805.001)",
            retries=(
                int(state.get("retries") or 0)
                if state.get("retries") is not None
                else 5
            ),
            backoff=float(state.get("backoff") or 0.3),
            verify=bool(state.get("verify", True)),
            proxies=state.get("proxies") or None,
        )

        # 恢复 headers
        headers = state.get("headers")
        if isinstance(headers, dict):
            sess.headers.clear()
            sess.headers.update(headers)

        # 恢复 cookies（包含 domain/path/expires）
        jar = RequestsCookieJar()
        for cd in state.get("cookies", []) or []:
            try:
                jar.set_cookie(cls._dict_to_cookie(cd))
            except Exception:
                # 避免个别 cookie 字段异常导致整体无法恢复
                continue
        sess.cookies = jar

        return sess

    def get_msa_state(self, username: str, password: str, device_id: str):
        # TODO: 需要判断什么时候需要MFA验证
        """
        获取MFA验证码（多半为手机验证码）
        MFA验证码：除了用户名和密码之外，需要提供的第二种或更多种验证因素中的一种临时代码
        :return: MFA验证码
        """
        try:
            response = self.post(
                Urls.MFA_URL.value,
                params={
                    "username": username,
                    "password": password,
                    "deviceId": device_id,
                },
            )
        except RequestException as e:
            logger.error("❌ MFA验证码请求失败！")
            raise e

        try:
            mfa_state = response.json().get("data", {}).get("state")
            secure_phone = response.json().get("data", {}).get("need", False)
        except (JSONDecodeError, AttributeError) as e:
            logger.error("❌ 无法解析MFA验证码！")
            raise e
        return mfa_state, secure_phone

    def get_secure_phone(self, mfa_state):
        try:
            response = self.get(Urls.STATE_URL.value, params={"state": mfa_state})
            gid = response.json().get("data", {}).get("gid", None)
            phone = response.json().get("data", {}).get("securePhone", None)
            response = self.post(Urls.SEND_URL.value, json={"gid": gid})
            if response.json().get("code") != 0:
                logger.error("❌发送手机验证码失败！")
                raise ValueError
            return gid, phone
        except Exception as e:
            logger.error("❌发送手机验证码失败！")
            raise e

    def _do_login_request(
        self,
        username: str,
        password: str,
        device_id: str,
        mfa_state: str,
        credict_store,
    ):
        cry_username = encrypt_with_rsa(username)
        cry_password = encrypt_with_rsa(password)

        response = self.post(
            Urls.LOGIN_URL.value,
            params={
                "username": cry_username,
                "password": cry_password,
                "deviceId": device_id,
                "appId": COURT_CLIENT_APP_ID,
                "mfaState": mfa_state,
            },
            timeout=DEFAULT_TIMEOUT,
        )

        if response.status_code == 200:
            logger.info(f"🎉用户{username}登录成功！")
        elif response.status_code == 400:
            logger.error("❌未通过MFA认证！")
            raise ValueError("未通过MFA认证")
        elif response.status_code == 401:
            logger.error("❌用户名或密码错误！")
            raise ValueError("用户名或密码错误")
        elif response.status_code == 403:
            logger.error("❌访问被拒绝！IP可能被服务器封禁！")
            raise requests.RequestException("访问被拒绝")
        elif response.status_code >= 500:
            logger.error("❌服务器内部错误！")
            raise requests.RequestException("服务器内部错误")
        else:
            logger.error(f"❌HTTP错误！[{response.status_code}]")
            raise requests.RequestException(f"HTTP错误 {response.status_code}")

        try:
            id_token = response.json()["data"]["idToken"]
            refresh_token = response.json()["data"].get("refreshToken")
        except (JSONDecodeError, AttributeError, KeyError) as e:
            logger.error("❌解析登录返回信息失败！")
            raise e

        # 成功后再保存凭证
        credict_store.save(username, password, device_id, id_token, refresh_token)
        return self

    def begin_web_login(self, username: str, password: str, device_id: str):
        cry_username = encrypt_with_rsa(username)
        cry_password = encrypt_with_rsa(password)

        mfa_state, secure_phone = self.get_msa_state(
            cry_username, cry_password, device_id
        )

        if secure_phone:
            gid, phone = self.get_secure_phone(mfa_state)
            raise MFARequiredError(
                username=username,
                mfa_state=mfa_state,
                gid=gid,
                phone=phone,
                device_id=device_id,
            )

        return {
            "mfa_required": False,
            "mfa_state": mfa_state,
        }

    def finish_web_login(
        self,
        username: str,
        password: str,
        device_id: str,
        mfa_state: str,
        gid: str,
        phone_code: str,
        credict_store,
    ):
        try:
            resp = self.post(
                Urls.VALID_URL.value, json={"code": phone_code, "gid": gid}
            )
            data = resp.json()
        except Exception as e:
            logger.error("❌验证码验证失败！")
            raise e

        if resp.status_code != 200:
            raise ValueError(f"验证码校验接口 HTTP {resp.status_code}")

        # 这里按你学校接口真实返回格式调整
        if data.get("code") != 0:
            msg = data.get("message") or data.get("msg") or "验证码校验失败"
            raise ValueError(msg)

        return self._do_login_request(
            username=username,
            password=password,
            device_id=device_id,
            mfa_state=mfa_state,
            credict_store=credict_store,
        )

    def login(self, username: str, credict_store):
        user_dict = credict_store.load(username)
        if not user_dict:
            raise ValueError(f"user_cred 中不存在用户 {username}")

        password = user_dict["password"]
        device_id = user_dict["device_id"]

        try:
            step1 = self.begin_web_login(username, password, device_id)
        except MFARequiredError:
            # 后台任务/非网页上下文无法处理短信验证码，不再阻塞 input
            raise RuntimeError(
                f"用户 {username} 本次登录需要短信验证码，请先在网页端完成验证"
            )

        return self._do_login_request(
            username=username,
            password=password,
            device_id=device_id,
            mfa_state=step1["mfa_state"],
            credict_store=credict_store,
        )

    def if_login(self, user_key, credict_store):
        user_credict_dict = credict_store.load(user_key)
        params = {
            "appId": COURT_CLIENT_APP_ID,
            "deviceId": user_credict_dict["device_id"],
            "username": user_credict_dict["username"],
        }
        if id_token := user_credict_dict.get("id_token"):
            headers = {
                "x-id-token": id_token,
            }
            try:
                response = self.post(
                    Urls.IF_LOGIN_URL.value, headers=headers, params=params
                )
                alive = response.json().get("data", {}).get("isAlive")
                if alive:
                    return True
            except:
                return False
        else:
            return False

    def get_time_sep(self):
        """获取当前系统和学校服务器的时间差，结果为后者减去前者，单位为秒"""
        try:
            before_ts = time.time()
            response = self.get(Urls.TIME_URL.value)
            after_ts = time.time()
            current_ts = int((before_ts + after_ts) / 2)
            server_ts = int(parsedate_to_datetime(response.headers["Date"]).timestamp())
            return server_ts - current_ts
        except:
            return None

    def jump_to_app(self, user_key, credict_store):
        user_credict_dict = credict_store.load(user_key)

        params = {
            "responseType": "code",
            "scope": "user_info",
            "appId": COURT_BOOKING_APP_ID,  # 体育场馆预约的appId
            "state": 1234,
            "redirectUri": COURT_REDIRECT_URI,
        }
        if id_token := user_credict_dict.get("id_token"):
            headers = {
                "connection": "keep-alive",
                "x-id-token": id_token,
                "X-Requested-With": COURT_X_REQUESTED_WITH,
            }
            try:
                self.get(
                    Urls.JUMP_URL.value,
                    headers=headers,
                    params=params,
                    allow_redirects=True,
                )  # 允许自动跳转
            except:
                logger.error("❌跳转到体育场馆预约应用失败！")
                return False
            return True
        else:
            return False


class UserSessionManager:
    def __init__(
        self,
        credict_store: Optional[UserCredictStore] = UserCredictStore(),
        *,
        store: Optional[UserSessionStore] = UserSessionStore(),
        venue_store: Optional[VenueStore] = VenueStore(),
        field_store: Optional[FieldStore] = FieldStore(),
        default_ttl_seconds: Optional[int] = 3600,
        validator: Optional[
            Callable[["UserSession", str, "UserCredictStore"], bool]
        ] = UserSession.if_login,
    ):
        """
        store: 可选持久化（FileSessionStore / MySQLSessionStore）
        default_ttl_seconds: 默认 TTL（None 表示不基于时间过期，只靠 validator/业务返回判定）
        validator: 会话有效性验证函数，签名 (session, user_key) -> bool
        """
        if store is None:
            logger.warning(f"⚠️没有提供用户session数据库！")

        self._credict_store = credict_store
        self._store = store

        self._venue_store = venue_store
        self._venue_store.ensure_table()

        self._field_store = field_store
        self._field_store.ensure_table()
        self._field_store.delete_expired()

        self._default_ttl = default_ttl_seconds
        self._validator = validator

        self._lock = RLock()
        self._sessions: Dict[str, UserManagedSession] = {}
        self._user_locks: Dict[str, Lock] = {}

    def _get_user_lock(self, user_key: str) -> Lock:
        with self._lock:
            if user_key not in self._user_locks:
                self._user_locks[user_key] = Lock()
            return self._user_locks[user_key]

    def set(
        self,
        user_key: str,
        session: "UserSession",
        *,
        ttl_seconds: Optional[int] = None,
        persist: bool = True,
    ) -> None:
        now = datetime.now()
        ttl = self._default_ttl if ttl_seconds is None else ttl_seconds
        expires_at = now + timedelta(seconds=ttl) if ttl is not None else None

        with self._lock:
            self._sessions[user_key] = UserManagedSession(
                user_key=user_key,
                session=session,
                updated_at=now,
                expires_at=expires_at,
            )

        if persist and self._store:
            self._store.save(user_key, session.export_state())

    def get(self, user_key: str, *, validate: bool = True) -> Optional["UserSession"]:
        with self._lock:
            ms = self._sessions.get(user_key)

        if not ms:
            return None

        # TTL 过期
        if ms.expires_at and datetime.now() >= ms.expires_at:
            self.invalidate(user_key, delete_persist=False)
            return None

        # 业务验证
        if validate and self._validator:
            try:
                if not self._validator(ms.session, user_key, self._credict_store):
                    logger.error(f"❌用户{user_key}登录验证失败！")
                    self.invalidate(user_key, delete_persist=False)
                    return None
            except Exception:
                # 验证异常：按无效处理更安全
                self.invalidate(user_key, delete_persist=False)
                return None

        return ms.session

    def load(
        self,
        user_key: str,
        *,
        ttl_seconds: Optional[int] = None,
        validate: bool = False,
    ) -> Optional["UserSession"]:
        """从持久化恢复到内存。"""
        if not self._store:
            return None
        state = self._store.load(user_key)
        if not state:
            return None

        sess = UserSession.from_state(state)
        self.set(user_key, sess, ttl_seconds=ttl_seconds, persist=False)

        # 是否立刻验证
        if validate:
            s = self.get(user_key, validate=True)
            if s is None:
                return None
        return sess

    def invalidate(self, user_key: str, *, delete_persist: bool = False) -> None:
        with self._lock:
            self._sessions.pop(user_key, None)
        if delete_persist and self._store:
            self._store.delete(user_key)

    def get_or_login(
        self,
        user_key: str,
        password: str = None,
        *,
        force_relogin: bool = False,
        ttl_seconds: Optional[int] = None,
        validate: bool = True,
    ) -> "UserSession":
        lock = self._get_user_lock(user_key)
        with lock:
            # 如果密码不存在则从store中获取
            if password is None:
                user = self._credict_store.load(user_key)
                if user is None:
                    logger.warning(f"❌用户凭证数据库中不存在名为{user_key}的用户！")
                    raise ValueError(
                        f"user_cred 中不存在用户 {user_key}，且未提供 password"
                    )
            else:
                if self._credict_store.load(user_key):
                    logger.warning(f"⚠️不可以在login中设置用户{user_key}的密码！")
                else:
                    device_id = gen_device_id()  # 如果是新用户则创建一个新的device_id
                    self._credict_store.save(user_key, password, device_id)

            if not force_relogin:
                # 先用内存
                sess = self.get(user_key, validate=validate)
                if sess:
                    logger.info(f"🎉用户{user_key}登录成功！(内存中读取)")
                    return sess

                # 再尝试从持久化恢复
                sess = self.load(user_key, ttl_seconds=ttl_seconds, validate=validate)
                if sess:
                    logger.info(f"🎉用户{user_key}登录成功！(数据库恢复)")
                    return sess

            # 需要重登：创建新会话并登录
            new_sess = UserSession()
            new_sess = new_sess.login(user_key, self._credict_store)
            self.set(user_key, new_sess, ttl_seconds=ttl_seconds, persist=True)
            return new_sess

    def get_courts(self, user_key=None, *, random_choice=True, save=False):
        """
        获取所有体育场馆的数据信息
        :return: 场馆数据对象
        """
        if random_choice:
            session_mana = random.choice(list(self._sessions.values()))
            session = session_mana.session
        else:
            if user_key:
                session = self.get(user_key, validate=False)
                if session is None:
                    logger.warning(f"⚠️{user_key}不在当前内存中")
            else:
                logger.warning("⚠️非随机模式下应传入session")
                return []

        params = {
            "page": 1,
            "rows": 100,  # 一次性获取所有的场馆
            "merccode": 100001,
            "remark": "defaultProList",
        }

        if not save and self._venue_store.venue_ids():
            raw_places = self._venue_store.load_all_raw()
            places = [Venue.from_dict(d) for d in raw_places]
            logger.info("🏸成功获取场馆信息！(数据库恢复)")
            return places

        try:
            response = session.get(
                Urls.PLACE_URL.value, params=params, headers={"Accept": "*/*"}
            )
        except RequestException as e:
            logger.error("❌获取场馆信息失败！")
            return None
        try:
            raw_places = response.json()
            places = [Venue.from_dict(d) for d in raw_places]
            logger.info("🏸成功获取场馆信息！(网络请求)")
            if save:
                self._venue_store.save_many(raw_places)
                logger.info("🏸成功保存场馆信息！")
            return places
        except JSONDecodeError as e:  # TODO: 此处异常处理逻辑有待完善
            logger.error(
                "❌获取场馆信息失败！可能是由于当前时间系统未开放（开放时间：08:40-21:40）或"
                "系统故障（可能是由于请求次数过多暂时封禁）！"
            )
            return None

    def get_fields(self, user_key, date, court_id, save=False, use_cache=True):
        """
        获取 id 为 court_id 的场馆在 date 的所有场次
        """
        if use_cache:
            try:
                raw_rows = self._field_store.load_all_raw(
                    day=date,
                    service_id=int(court_id),
                )
                if raw_rows:
                    fields = [
                        Field.from_dict(i) for i in raw_rows if isinstance(i, dict)
                    ]
                    if fields:
                        logger.info(
                            f"🏸获取{date}时间{court_id}场馆的场次信息成功！(数据库缓存)"
                        )
                        return fields
            except Exception as e:
                logger.warning(f"⚠️查询数据库缓存失败，改为网络请求：{e}")

        session = self.get(user_key, validate=False)
        pattern = r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$"
        if not bool(re.match(pattern, str(date))):
            logger.error("❌日期格式错误！应为YYYY-MM-DD")
            return None

        params = {"s_date": date, "serviceid": court_id}
        try:
            response = session.get(
                Urls.FIELD_URL, params=params, headers={"Accept": "*/*"}
            )
        except RequestException:
            logger.error(f"❌获取{date}时间{court_id}场馆的场次信息失败！(请求失败)")
            return None

        try:
            field_data = response.json()
            objects = field_data.get("object")
            if objects is None:
                return None

            if save:
                try:
                    self._field_store.save_many(objects)
                    logger.info(f"🏸保存{date}时间{court_id}场馆的场次信息成功！")
                except Exception as e:
                    logger.warning(
                        f"⚠️场次信息保存数据库失败，但本次网络请求已成功：{e}"
                    )

            fields = [Field.from_dict(i) for i in objects]
            logger.info(f"🏸获取{date}时间{court_id}场馆的场次信息成功！(网络请求)")
            return fields

        except JSONDecodeError:
            response.encoding = "utf-8"
            html_text = response.text
            if "<title>未到可预订时间</title>" in html_text:
                logger.warning(
                    "⚠️未到可预订时间(08:40-21:40)！无法获取场馆和场次信息！"
                )
                return None
            logger.error(
                f"❌获取{date}时间{court_id}场馆的场次信息失败！(无法解析返回数据)"
            )
            return None

    def get_captcha_result(self, user_key):
        """
        获取验证码
        :return: 验证码id和验证码背景图片，滑块图片
        """
        session = self.get(user_key, validate=False)
        if session is None:
            logger.error(f"❌获取验证码失败：用户{user_key}没有可用session")
            return None, None

        response = session.get(Urls.CAPTCHA_URL)
        try:
            captcha_result = response.json()
        except JSONDecodeError as e:
            logger.error("❌获取验证码失败！")
            raise e
        captcha_id = captcha_result["id"]
        h = CaptchaHandler(captcha_result["captcha"])
        track_list = h.get_track()
        return captcha_id, track_list

    def pay_field(self, user_key, court_id, field_id, stock_id, *, do_jump=True):
        session = self.get(user_key, validate=False)
        if session is None:
            logger.error(
                f"❌预定场馆{court_id}-场地{field_id}-场次{stock_id}失败！"
                f"message[用户{user_key}没有可用session]"
            )
            return BookingResult.from_dict(
                {"result": "0", "message": "USERNOTLOGINYET"}
            )

        timing = {}

        if do_jump:
            t0 = time.perf_counter()
            if not self.jump_to_booking_app(user_key):
                return BookingResult.from_dict(
                    {"result": "0", "message": "USERNOTLOGINYET"}
                )
            timing["jump_to_app"] = time.perf_counter() - t0

        try:
            t0 = time.perf_counter()
            captcha_id, track_list = self.get_captcha_result(user_key)
            timing["captcha"] = time.perf_counter() - t0
        except Exception:
            return None, "100"

        if not captcha_id or not track_list:
            return None, "100"

        start_time = datetime.now(timezone.utc)
        slide_duration = track_list[-1]["t"] / 1000
        end_time = start_time + timedelta(seconds=slide_duration)

        # 转换为ISO格式
        start_iso = start_time.isoformat(timespec="milliseconds")
        end_iso = end_time.isoformat(timespec="milliseconds")

        # 生成paytoken
        pay_token = "synjones" + str(captcha_id) + COURT_PAY_TOKEN_SUFFIX
        stock_detail = {str(stock_id): str(field_id)}
        param = {
            "stockdetail": stock_detail,
            "venueReason": "",
            "fileUrl": "",
            "address": str(court_id),
        }

        yzm = {
            "bgImageWidth": 260,
            "bgImageHeight": 0,
            "sliderImageWidth": 0,
            "sliderImageHeight": 159,
            "startSlidingTime": start_iso,
            "endSlidingTime": end_iso,
            "trackList": track_list,
        }
        yzm = json.dumps(yzm) + pay_token

        data = {"param": json.dumps(param), "yzm": yzm, "json": "true"}
        headers = {
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        }

        try:
            t0 = time.perf_counter()
            response = session.post(
                Urls.PAY_URL, data=data, headers=headers, timeout=(0.8, 2.0)
            )
            timing["submit"] = time.perf_counter() - t0
        except RequestException:
            logger.error(
                f"❌预定场馆{court_id}-场地{field_id}-场次{stock_id}失败！"
                f"message[未知网络请求问题]"
            )
            return None

        try:
            result = response.json()
            result = BookingResult.from_dict(result)
            result_id = result.result
            message = result.message

            if result_id == "1":
                logger.info(
                    f"🎉预定场馆{court_id}-场地{field_id}-场次{stock_id}成功！"
                    f"message[{message}]"
                )
            else:
                if message == "未支付":  # 未支付也算预定成功
                    logger.info(
                        f"🎉预定场馆{court_id}-场地{field_id}-场次{stock_id}成功！"
                        f"message[{message}](未支付)"
                    )
                elif message == "USERNOTLOGINYET":  # 用户未登录
                    logger.error(
                        f"❌预定场馆{court_id}-场地{field_id}-场次{stock_id}失败！"
                        f"message[用户{user_key}未登录！]"
                    )
                else:
                    logger.error(
                        f"❌预定场馆{court_id}-场地{field_id}-场次{stock_id}失败！"
                        f"message[{message}]"
                    )

            if timing:
                logger.info(
                    "⏱️预约请求耗时："
                    + ", ".join(f"{k}={v:.3f}s" for k, v in timing.items())
                )

            return result

        except JSONDecodeError:
            logger.error(
                f"❌预定场馆{court_id}-场地{field_id}-场次{stock_id}失败！"
                f"message[解析json数据失败]"
            )
            return None

    def jump_to_booking_app(self, user_key):
        """
        进入体育场馆预约应用。

        抢场阶段会在循环前先调用一次，避免每次 pay_field 都重复跳转；
        当接口返回 USERNOTLOGINYET 或重登后，再按需重新调用。
        """
        session = self.get(user_key, validate=False)
        if session is None:
            logger.error(f"❌跳转体育场馆应用失败：用户{user_key}没有可用session")
            return False

        return bool(session.jump_to_app(user_key, self._credict_store))
