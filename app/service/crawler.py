"""
爬虫相关对象、函数
"""

import json
import random
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.cookiejar import Cookie
from json import JSONDecodeError
from threading import Lock, RLock
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

import requests
from requests import RequestException
from requests.adapters import HTTPAdapter
from requests.cookies import RequestsCookieJar
from urllib.parse import parse_qs, urljoin, urlparse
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
PAY_CONNECT_TIMEOUT = env_float("COURT_PAY_CONNECT_TIMEOUT", 0.5)
PAY_READ_TIMEOUT = env_float("COURT_PAY_READ_TIMEOUT", 0.5)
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
BOOKING_LOGIN_CONNECT_TIMEOUT = env_float("BOOKING_LOGIN_CONNECT_TIMEOUT", 2.5)
BOOKING_LOGIN_READ_TIMEOUT = env_float("BOOKING_LOGIN_READ_TIMEOUT", 5.0)


@dataclass
class CaptchaBundle:
    captcha_id: str
    track_list: list
    fetched_at: datetime
    expire_at: datetime
    # S1: 滑块定位参数（target_x/source_width/display_width），供提交时同落点
    # 重打时间轴，避免同一轨迹被多次提交。
    track_position: Optional[Dict[str, float]] = None
    # S3: 出池消费时刻；release 归还时若已消费则丢弃而非复用。
    consumed_at: Optional[datetime] = None


class BookingAuthUnavailable(RuntimeError):
    """无法可靠判断认证状态，保留已有会话供下次校验。"""


class MFARequiredError(Exception):
    def __init__(
        self,
        username: str,
        mfa_state: str,
        gid: str,
        phone: str,
        device_id: str,
        session_state: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(f"用户 {username} 登录需要短信验证码")
        self.username = username
        self.mfa_state = mfa_state
        self.gid = gid
        self.phone = phone
        self.device_id = device_id
        self.session_state = session_state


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

    def configure_fast_auth(self) -> None:
        """Use short, no-retry requests for the booking-window login path."""
        if not hasattr(self, "_fast_auth_original"):
            self._fast_auth_original = (self.default_timeout, getattr(self, "_retries", None))
        self.default_timeout = (
            max(0.2, float(BOOKING_LOGIN_CONNECT_TIMEOUT)),
            max(0.5, float(BOOKING_LOGIN_READ_TIMEOUT)),
        )
        self._retries = 0
        retry = Retry(
            total=0,
            connect=0,
            read=0,
            redirect=0,
            status=0,
            raise_on_status=False,
        )
        for adapter in self.adapters.values():
            adapter.max_retries = retry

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
        default_timeout = self.default_timeout
        retries = getattr(self, "_retries", None)
        if hasattr(self, "_fast_auth_original"):
            default_timeout, retries = self._fast_auth_original

        state = {
            "default_timeout": (
                list(default_timeout)
                if isinstance(default_timeout, tuple)
                else default_timeout
            ),
            "verify": self.verify,
            "proxies": dict(self.proxies) if self.proxies else {},
            "headers": dict(self.headers),
            "cookies": cookies,
            "retries": retries,
            "backoff": getattr(self, "_backoff", None),
        }
        return state

    @classmethod
    def from_state(cls, state: Dict[str, Any]) -> "UserSession":
        """
        根据 export_state() 得到的 dict 恢复一个新的 UserSession 实例。
        """
        raw_timeout = state.get("default_timeout", 10.0)
        if isinstance(raw_timeout, (list, tuple)) and len(raw_timeout) == 2:
            default_timeout = (float(raw_timeout[0]), float(raw_timeout[1]))
        else:
            default_timeout = float(raw_timeout)
        sess = cls(
            default_timeout=default_timeout,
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
            timeout=self.default_timeout,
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
        except MFARequiredError as e:
            e.session_state = self.export_state()
            raise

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
        id_token = user_credict_dict.get("id_token")
        if not id_token:
            return False
        try:
            response = self.post(Urls.IF_LOGIN_URL.value, headers={"x-id-token": id_token}, params=params)
            if response.status_code == 401:
                return False
            response.raise_for_status()
            alive = response.json().get("data", {}).get("isAlive")
        except (RequestException, ValueError, AttributeError) as exc:
            raise BookingAuthUnavailable(f"统一认证状态校验失败（{type(exc).__name__}），请检查认证服务连通性") from None
        if alive in (True, False, "true", "false"):
            return alive in (True, "true")
        raise BookingAuthUnavailable("统一认证未返回有效的登录状态")

    def probe_booking_app_session_strict(self) -> bool:
        """Check an endpoint that redirects to login when the app session is missing."""
        adapter = self.get_adapter(Urls.RESULT_URL.value)
        old_retries = getattr(adapter, "max_retries", None)
        if old_retries is not None:
            adapter.max_retries = Retry(
                total=0,
                connect=0,
                read=0,
                redirect=0,
                status=0,
                raise_on_status=False,
            )
        try:
            response = self.get(
                Urls.RESULT_URL.value,
                params={
                    "page": 1,
                    "rows": 1,
                    "status": "",
                    "iscomment": "",
                    "stockSDate": "",
                    "stockEDate": "",
                },
                headers={
                    "Accept": "application/json, text/plain, */*",
                    "X-Requested-With": COURT_X_REQUESTED_WITH,
                    "Referer": f"{Urls.TIME_URL.value.rsplit('/', 1)[0]}/order/orderlist.html",
                },
                allow_redirects=False,
                timeout=(1.0, 3.0),
            )
        except RequestException as exc:
            logger.warning(f"⚠️预约应用严格登录态探测失败：{type(exc).__name__}: {exc}")
            return False
        finally:
            if old_retries is not None:
                adapter.max_retries = old_retries

        if response.status_code in (301, 302, 303, 307, 308):
            return False
        try:
            payload = response.json()
        except Exception:
            return False
        return response.status_code == 200 and isinstance(payload, list)

    def _has_booking_app_cookie(self) -> bool:
        """
        粗略判断当前 session 是否已经拿到体育场馆预约应用相关 cookie。
        这不是最终判据，只是一个辅助信号。
        """
        try:
            for c in self.cookies:
                domain = str(getattr(c, "domain", "") or "").lstrip(".").lower()
                if (
                    "202.117.17.144" in domain
                    or "org.xjtu.edu.cn" in domain
                    or "login.xjtu.edu.cn" in domain
                ):
                    return True
        except Exception:
            return False
        return False

    def probe_booking_app_login(self) -> bool:
        """
        探测“体育场馆预约应用”是否已经真正建立登录态。
        这里不再只看统一认证是否存活，而是直接访问预约应用接口判断。
        """
        params = {
            "page": 1,
            "rows": 1,
            "merccode": 100001,
            "remark": "defaultProList",
        }
        try:
            response = self.get(
                Urls.PLACE_URL.value,
                params=params,
                headers={
                    "Accept": "*/*",
                    "X-Requested-With": COURT_X_REQUESTED_WITH,
                    "Referer": Urls.TIME_URL.value,
                },
                allow_redirects=True,
                timeout=(1.0, 3.0),
            )
        except RequestException as e:
            logger.warning(f"⚠️预约应用登录态探测失败：请求异常：{e}")
            return False

        final_url = str(getattr(response, "url", "") or "")
        content_type = str(response.headers.get("Content-Type", "") or "").lower()

        # 如果最后跳回统一登录/开放平台，说明预约应用态并未建立
        if (
            "login.xjtu.edu.cn" in final_url
            or "openplatform/oauth/authorize" in final_url
            or "oauth" in final_url
            and "org.xjtu.edu.cn" in final_url
        ):
            logger.warning(f"⚠️预约应用登录态探测失败：被重定向到 {final_url}")
            return False

        # 先尝试按正常 JSON 解析
        try:
            payload = response.json()
            # 场馆列表接口正常一般返回 list
            if isinstance(payload, list):
                return True

            # 某些情况下也可能返回 dict，但只要不是登录页，也认为预约子系统已进来
            if isinstance(payload, dict):
                return True
        except Exception:
            pass

        # 非 JSON 时，再看页面内容是否明显是登录页/认证页
        text = ""
        try:
            response.encoding = "utf-8"
            text = response.text or ""
        except Exception:
            text = ""

        login_markers = (
            "统一身份认证",
            "login.xjtu.edu.cn",
            "CAS",
            "用户登录",
        )
        if any(marker in text for marker in login_markers):
            logger.warning("⚠️预约应用登录态探测失败：返回了登录页面")
            return False

        # 如果已经拿到预约相关 cookie，且没有明显跳回认证，也可视为成功
        if self._has_booking_app_cookie():
            return True

        logger.warning(
            f"⚠️预约应用登录态探测失败：无法确认有效登录态，final_url={final_url}, content_type={content_type}"
        )
        return False

    def get_time_offset_precise(self, *, samples: int = 30):
        """高精度测量学校时钟偏移（NTP 区间交集法）。

        原理：HTTP Date 头只有秒级精度（向下截断），单次请求只能给出一个
        宽 1s 的区间 [s - t_mid, s - t_mid + 1)。NTP 的 Marzullo 简化版思路：
        发多个请求，每个样本的区间都必然包含真实偏移，取所有区间的**交集**，
        交集宽度远小于 1s（实测 30 样本可锁到 ±30ms）。

        返回 (offset_seconds, precision_seconds)；失败返回 (None, None)。
        offset = school_now - local_now，正值表示学校时钟比本机快。
        """
        intervals = []
        for _ in range(max(4, int(samples or 4))):
            try:
                before_ts = time.time()
                adapter = self.get_adapter(Urls.TIME_URL.value)
                old_retries = getattr(adapter, "max_retries", None)
                if old_retries is not None:
                    adapter.max_retries = Retry(
                        total=0, connect=0, read=0, redirect=0, status=0,
                        raise_on_status=False,
                    )
                try:
                    response = self.get(
                        Urls.TIME_URL.value,
                        timeout=(0.5, 1.2),
                        headers={
                            "Accept": "*/*",
                            "Cache-Control": "no-cache",
                            "Pragma": "no-cache",
                        },
                    )
                finally:
                    if old_retries is not None:
                        adapter.max_retries = old_retries
                after_ts = time.time()
                date_header = response.headers.get("Date")
                if not date_header:
                    continue
                server_dt = parsedate_to_datetime(date_header)
                if server_dt.tzinfo is None:
                    server_dt = server_dt.replace(tzinfo=timezone.utc)
                server_ts = server_dt.timestamp()
                # Date 头向下截断到整秒：真实服务器时刻 ∈ [server_ts, server_ts+1)
                # 真实偏移 = 真实服务器时刻 − 本机时刻，本机时刻取往返中点附近，
                # 保守用 [server_ts - after, server_ts + 1 - before] 覆盖整个区间
                intervals.append((server_ts - after_ts, server_ts + 1.0 - before_ts))
            except Exception:
                continue
            # 采样间隔 60ms：既快又不至于让连接池压力成为风控特征
            time.sleep(0.06)

        if len(intervals) < 4:
            return None, None

        lo = max(i[0] for i in intervals)
        hi = min(i[1] for i in intervals)
        if lo < hi:
            offset = (lo + hi) / 2.0
            precision = (hi - lo) / 2.0
            logger.info(
                f"⏱️学校时钟高精度校准成功：offset={offset:+.3f}s "
                f"±{precision * 1000:.0f}ms（区间交集法, 样本={len(intervals)}）"
            )
            return offset, precision

        # 区间不相交（时钟在测量期间被调整，或个别样本 RTT 异常）：
        # 退化为中位数中点，精度约 ±0.5s
        import statistics as _stats
        mids = sorted((a + b) / 2.0 for a, b in intervals)
        offset = _stats.median(mids)
        logger.warning(
            f"⚠️学校时钟校准区间不相交（时钟可能被调整），退化中点估计："
            f"offset={offset:+.3f}s ±500ms（样本={len(intervals)}）"
        )
        return offset, 0.5

    def get_time_sep(self, *, samples: int = 3):
        """获取当前系统和学校服务器的时间差，结果为后者减去前者，单位为秒。"""
        results = []
        for _ in range(max(1, int(samples or 1))):
            try:
                before_ts = time.time()
                adapter = self.get_adapter(Urls.TIME_URL.value)
                old_retries = getattr(adapter, "max_retries", None)
                if old_retries is not None:
                    adapter.max_retries = Retry(
                        total=0,
                        connect=0,
                        read=0,
                        redirect=0,
                        status=0,
                        raise_on_status=False,
                    )
                try:
                    response = self.get(
                        Urls.TIME_URL.value,
                        timeout=(0.5, 1.2),
                        headers={
                            "Accept": "*/*",
                            "Cache-Control": "no-cache",
                            "Pragma": "no-cache",
                        },
                    )
                finally:
                    if old_retries is not None:
                        adapter.max_retries = old_retries
                after_ts = time.time()
                date_header = response.headers.get("Date")
                if not date_header:
                    continue
                server_dt = parsedate_to_datetime(date_header)
                if server_dt.tzinfo is None:
                    server_dt = server_dt.replace(tzinfo=timezone.utc)
                midpoint_ts = (before_ts + after_ts) / 2.0
                sep = server_dt.timestamp() - midpoint_ts
                rtt = after_ts - before_ts
                if abs(sep) <= 120:
                    results.append((rtt, sep, date_header))
            except Exception:
                continue

        if not results:
            return None

        rtt, sep, date_header = min(results, key=lambda item: item[0])
        logger.info(
            "⏱️学校服务器时间校准："
            f"sep={sep:.3f}s, rtt={rtt:.3f}s, date={date_header}"
        )
        return sep

    def jump_to_app(self, user_key, credict_store):
        user_credict_dict = credict_store.load(user_key)

        if not user_credict_dict:
            logger.error(f"❌跳转到体育场馆预约应用失败：找不到用户{user_key}凭证")
            return False

        id_token = user_credict_dict.get("id_token")
        if not id_token:
            logger.error(f"❌跳转到体育场馆预约应用失败：用户{user_key}缺少 id_token")
            return False

        username = str(user_credict_dict.get("username") or user_key)
        raw_password = user_credict_dict.get("password")
        encrypted_password = None
        if raw_password:
            try:
                encrypted_password = encrypt_with_rsa(raw_password)
            except Exception as exc:
                logger.warning(f"⚠️为 CAS 表单登录准备加密密码失败：{exc}")

        state = secrets.token_hex(16)
        app_callback = COURT_REDIRECT_URI
        parsed_callback_base = urlparse(app_callback)
        app_host = parsed_callback_base.netloc
        app_home_prefix = app_callback.rsplit("/web/cas/oauth2url.html", 1)[0]

        common_headers = {
            "Connection": "keep-alive",
            "X-Requested-With": COURT_X_REQUESTED_WITH,
            "x-id-token": id_token,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 12; Mobile) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/114.0.0.0 Mobile Safari/537.36 SuperApp"
            ),
        }

        params = {
            "responseType": "code",
            "scope": "user_info",
            "appId": COURT_BOOKING_APP_ID,
            "state": state,
            "redirectUri": app_callback,
        }

        def _extract_input_value(html: str, name: str, default: str = "") -> str:
            if not html:
                return default

            patterns = [
                rf"<input[^>]*name=[\"']{re.escape(name)}[\"'][^>]*value=[\"']([^\"']*)[\"']",
                rf"<input[^>]*value=[\"']([^\"']*)[\"'][^>]*name=[\"']{re.escape(name)}[\"']",
            ]
            for pattern in patterns:
                m = re.search(pattern, html, flags=re.IGNORECASE)
                if m:
                    return m.group(1)
            return default

        def _collect_chain_urls(resp):
            urls = []
            for r in list(getattr(resp, 'history', []) or []) + [resp]:
                if getattr(r, 'url', None):
                    urls.append(r.url)
            return urls

        def _parse_codes_from_chain(resp):
            cas_code = None
            app_code = None
            matched_state = False

            for u in _collect_chain_urls(resp):
                p = urlparse(u)
                qs = parse_qs(p.query)
                cur_state = (qs.get("state") or [None])[0]
                if cur_state == state:
                    matched_state = True

                if p.netloc == "org.xjtu.edu.cn" and p.path.endswith(
                    "/openplatform/oauth/authorizesw"
                ):
                    cas_code = qs.get("code", [cas_code])[0] or cas_code

                if p.netloc == app_host and p.path.endswith("/web/cas/oauth2url.html"):
                    app_code = qs.get("code", [app_code])[0] or app_code

            return cas_code, app_code, matched_state

        def _ensure_app_session(final_resp):
            final_url = str(getattr(final_resp, "url", "") or "")
            if app_host not in final_url:
                raise RuntimeError(f"未成功进入体育场馆系统，当前页面：{final_url}")

            app_domain_cookies = [
                c
                for c in self.cookies
                if c.domain and "202.117.17.144" in str(c.domain)
            ]
            has_app_session = any(
                str(getattr(c, "name", "") or "").upper() == "SESSION"
                for c in app_domain_cookies
            )

            if not app_domain_cookies:
                raise RuntimeError("跳转已完成，但没有拿到业务系统域名下的任何 Cookie。")

            if not has_app_session:
                raise RuntimeError("跳转已完成，但没有拿到业务系统 SESSION。")

            cas_code, app_code, matched_state = _parse_codes_from_chain(final_resp)
            if not matched_state:
                logger.warning("⚠️预约应用跳转链中未观测到预期 state，可能存在中间页兜底跳转")
            if not app_code:
                logger.warning("⚠️预约应用跳转完成，但未在历史链路中解析到 app callback code")

            logger.info(
                f"🏸预约应用跳转完成：cas_code={cas_code}, app_code={app_code}, final_url={final_url}"
            )
            return True

        def _redirect_once(url, *, params=None, referer=None, expected_hosts=None):
            headers = dict(common_headers)
            if referer:
                headers["Referer"] = referer

            response = self.get(
                url,
                params=params,
                headers=headers,
                allow_redirects=False,
                timeout=(1.0, 5.0),
            )
            if response.status_code not in (302, 303):
                body = ""
                try:
                    body = (response.text or "")[:200].replace("\n", " ")
                except Exception:
                    body = ""
                raise RuntimeError(
                    f"GET {response.url} 返回 {response.status_code}，未进入预期跳转链。响应片段：{body}"
                )

            location = response.headers.get("Location")
            if not location:
                raise RuntimeError(f"GET {response.url} 未返回 Location")

            next_url = urljoin(response.url, location)
            next_host = urlparse(next_url).netloc
            if expected_hosts and next_host not in expected_hosts:
                # 官方授权页也可能要求重新走 CAS 登录，此时转入已有的统一认证流程。
                if (_is_login_authorize_url(url) and urlparse(next_url).scheme == "https"
                        and _is_login_cas_url(next_url) and urlparse(next_url).path == "/cas/login"):
                    raise RuntimeError("学校要求通过 CAS 登录")
                raise BookingAuthUnavailable(
                    f"预约入口跳转到非预期主机（{urlparse(next_url).hostname}），请检查网络与官方入口"
                )
            return response, next_url

        def _is_login_authorize_url(url: str) -> bool:
            parsed = urlparse(url)
            return parsed.netloc == "login.xjtu.edu.cn" and parsed.path.startswith(
                "/cas/oauth2.0/authorize"
            )

        def _is_login_cas_url(url: str) -> bool:
            parsed = urlparse(url)
            return parsed.netloc == "login.xjtu.edu.cn" and parsed.path.startswith(
                "/cas/login"
            )

        def _is_org_authorize_url(url: str) -> bool:
            parsed = urlparse(url)
            return parsed.netloc == "org.xjtu.edu.cn" and parsed.path.startswith(
                "/openplatform/oauth/authorize"
            )

        def _is_expected_auth_entry(url: str) -> bool:
            parsed = urlparse(url)
            if parsed.netloc == app_host and parsed.path.startswith("/web/"):
                return True
            return _is_login_authorize_url(url) or _is_login_cas_url(url) or _is_org_authorize_url(url)

        try:
            # 先尝试旧版纯 OAuth 直跳链路：login oauth authorize -> authorizesw -> app callback
            # 若学校改成 org/openplatform/oauth/authorize 作为第一跳，则自动切到兼容模式。
            try:
                r1, auth_url = _redirect_once(
                    Urls.JUMP_URL.value,
                    params=params,
                    expected_hosts={"login.xjtu.edu.cn", "org.xjtu.edu.cn", app_host},
                )

                if not _is_login_authorize_url(auth_url):
                    raise RuntimeError(
                        f"第一跳进入的是新统一认证入口而非旧 login oauth authorize：{auth_url}"
                    )

                r2, sw_url = _redirect_once(
                    auth_url,
                    referer=r1.url,
                    expected_hosts={"org.xjtu.edu.cn"},
                )

                parsed_sw = urlparse(sw_url)
                sw_qs = parse_qs(parsed_sw.query)
                cas_code = (sw_qs.get("code") or [None])[0]
                sw_state = (sw_qs.get("state") or [None])[0]
                if (
                    not cas_code
                    or sw_state != state
                    or not parsed_sw.path.endswith("/openplatform/oauth/authorizesw")
                ):
                    raise RuntimeError("CAS 返回的 authorizesw 地址非法，未拿到有效授权码")

                r3, callback_url = _redirect_once(
                    sw_url,
                    referer=auth_url,
                    expected_hosts={app_host},
                )

                parsed_callback = urlparse(callback_url)
                callback_qs = parse_qs(parsed_callback.query)
                app_code = (callback_qs.get("code") or [None])[0]
                callback_state = (callback_qs.get("state") or [None])[0]
                if (
                    not app_code
                    or callback_state != state
                    or not parsed_callback.path.endswith("/web/cas/oauth2url.html")
                ):
                    raise RuntimeError("开放平台回调地址非法，未进入业务系统 callback")

                callback_resp = self.get(
                    callback_url,
                    headers=common_headers,
                    allow_redirects=False,
                    timeout=(1.0, 5.0),
                )
                if callback_resp.status_code not in (200, 302, 303):
                    raise RuntimeError(
                        f"业务系统 callback 返回异常 HTTP {callback_resp.status_code}"
                    )

                final_response = callback_resp
                if callback_resp.status_code in (302, 303):
                    location = callback_resp.headers.get("Location")
                    if not location:
                        raise RuntimeError("业务系统 callback 未返回首页跳转地址")
                    index_url = urljoin(callback_resp.url, location)
                    final_response = self.get(
                        index_url,
                        headers=common_headers,
                        allow_redirects=True,
                        timeout=(1.0, 5.0),
                    )

                _ensure_app_session(final_response)
            except (BookingAuthUnavailable, RequestException):
                raise
            except Exception as direct_exc:
                logger.warning(f"⚠️纯 OAuth 直跳失败，改用兼容统一认证链路：{direct_exc}")

                # 兼容链路：允许第一跳先落到 org/openplatform/oauth/authorize，
                # 再根据最终结果决定是直接进业务系统，还是补做 CAS 表单登录。
                r1, auth_url = _redirect_once(
                    Urls.JUMP_URL.value,
                    params=params,
                    expected_hosts={"login.xjtu.edu.cn", "org.xjtu.edu.cn", app_host},
                )

                if not _is_expected_auth_entry(auth_url):
                    raise RuntimeError(f"第一跳不是预期认证入口：{auth_url}")

                auto_headers = dict(common_headers)
                auto_headers["Referer"] = r1.url

                r2 = self.get(
                    auth_url,
                    headers=auto_headers,
                    allow_redirects=True,
                    timeout=(1.0, 8.0),
                )

                final_url_2 = str(getattr(r2, "url", "") or "")
                parsed_r2 = urlparse(final_url_2)

                if app_host in final_url_2:
                    _ensure_app_session(r2)
                else:
                    if not (
                        parsed_r2.netloc == "login.xjtu.edu.cn"
                        and parsed_r2.path.startswith("/cas/login")
                    ):
                        body = (r2.text or "")[:300].replace("\n", " ")
                        chain_urls = " -> ".join(_collect_chain_urls(r2))
                        raise RuntimeError(
                            f"统一认证跟跳后未进入业务系统，也未落到 CAS 登录页。final_url={final_url_2}，"
                            f"chain={chain_urls}，响应片段={body}"
                        )

                    if not encrypted_password:
                        raise RuntimeError("进入了 CAS 登录页，但当前无法构造表单登录所需加密密码")

                    login_page_html = r2.text or ""
                    service = parse_qs(parsed_r2.query).get("service", [None])[0]
                    if not service:
                        service = _extract_input_value(login_page_html, "service", "")

                    execution = _extract_input_value(login_page_html, "execution", "")
                    mfa_state = _extract_input_value(login_page_html, "mfaState", "")
                    fp_visitor_id = _extract_input_value(login_page_html, "fpVisitorId", "")
                    current_menu = _extract_input_value(login_page_html, "currentMenu", "1")
                    fail_n = _extract_input_value(login_page_html, "failN", "0")
                    geolocation = _extract_input_value(login_page_html, "geolocation", "")
                    trust_agent = _extract_input_value(login_page_html, "trustAgent", "")
                    submit1 = _extract_input_value(login_page_html, "submit1", "Login1")

                    if not service:
                        raise RuntimeError("CAS 登录页中未找到 service 参数。")
                    if not execution:
                        raise RuntimeError("CAS 登录页中未找到 execution 字段，无法提交表单登录。")

                    form_data = {
                        "service": service,
                        "username": username,
                        "password": encrypted_password,
                        "captcha": "",
                        "currentMenu": current_menu or "1",
                        "failN": fail_n or "0",
                        "mfaState": mfa_state,
                        "execution": execution,
                        "_eventId": "submit",
                        "geolocation": geolocation,
                        "fpVisitorId": fp_visitor_id,
                        "trustAgent": trust_agent,
                        "submit1": submit1 or "Login1",
                    }

                    post_headers = dict(common_headers)
                    post_headers.update(
                        {
                            "Referer": r2.url,
                            "Origin": "https://login.xjtu.edu.cn",
                            "Content-Type": "application/x-www-form-urlencoded",
                        }
                    )

                    r3 = self.post(
                        r2.url,
                        headers=post_headers,
                        data=form_data,
                        allow_redirects=True,
                        timeout=(1.0, 15.0),
                    )

                    final_url_3 = str(getattr(r3, "url", "") or "")
                    parsed_r3 = urlparse(final_url_3)

                    if parsed_r3.netloc == "login.xjtu.edu.cn" and parsed_r3.path.startswith(
                        "/cas/login"
                    ):
                        body = (r3.text or "")[:500].replace("\n", " ")
                        raise RuntimeError(
                            "CAS 表单登录后仍停留在登录页，可能原因：execution/mfaState 已失效、密码加密不匹配、需要验证码，"
                            f"响应片段={body}"
                        )

                    if app_host in final_url_3:
                        _ensure_app_session(r3)
                    else:
                        home_resp = self.get(
                            f"{app_home_prefix}/web/index.html",
                            headers=common_headers,
                            allow_redirects=True,
                            timeout=(1.0, 8.0),
                        )
                        _ensure_app_session(home_resp)

        except BookingAuthUnavailable:
            raise
        except RequestException as exc:
            raise BookingAuthUnavailable(f"预约入口连接失败（{type(exc).__name__}）") from None
        except Exception as e:
            logger.error(f"❌跳转到体育场馆预约应用失败：{type(e).__name__}")
            return False

        ok = self.probe_booking_app_session_strict()
        if not ok:
            logger.warning(
                f"⚠️预约应用跳转后仍未建立有效登录态：user={user_key}"
            )
            return False

        return True



class UserSessionManager:
    def __init__(
        self,
        credict_store: Optional[UserCredictStore] = None,
        *,
        store: Optional[UserSessionStore] = None,
        venue_store: Optional[VenueStore] = None,
        field_store: Optional[FieldStore] = None,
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
        # 默认值在 __init__ 签名里用 None 而非实例，避免模块导入时立即建库连接，
        # 也避免所有实例共享同一个 store。调用方显式传入时保持不变。
        if credict_store is None:
            credict_store = UserCredictStore()
        if store is None:
            store = UserSessionStore()
            logger.warning(f"⚠️没有提供用户session数据库！")
        if venue_store is None:
            venue_store = VenueStore()
        if field_store is None:
            field_store = FieldStore()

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
        self._captcha_pools: Dict[str, deque[CaptchaBundle]] = {}
        self._captcha_pool_locks: Dict[str, Lock] = {}
        self._captcha_stats: Dict[str, Dict[str, Any]] = {}
        # S2: 学校 Date 响应头测得的时钟偏移样本（秒），供诊断/可选补偿。
        self._clock_offset_samples: deque = deque(maxlen=24)

    def _get_user_lock(self, user_key: str) -> Lock:
        with self._lock:
            if user_key not in self._user_locks:
                self._user_locks[user_key] = Lock()
            return self._user_locks[user_key]

    def _get_captcha_lock(self, user_key: str) -> Lock:
        with self._lock:
            if user_key not in self._captcha_pool_locks:
                self._captcha_pool_locks[user_key] = Lock()
            return self._captcha_pool_locks[user_key]

    def _ensure_captcha_stats(self, user_key: str) -> Dict[str, Any]:
        with self._lock:
            stats = self._captcha_stats.get(user_key)
            if stats is None:
                stats = {
                    "prefetched": 0,
                    "acquired": 0,
                    "hit": 0,
                    "miss": 0,
                    "returned": 0,
                    "expired": 0,
                    "cleared": 0,
                    "last_prefetched_at": None,
                    "last_acquired_at": None,
                }
                self._captcha_stats[user_key] = stats
            return stats

    def _drop_expired_captcha_locked(self, user_key: str) -> int:
        pool = self._captcha_pools.setdefault(user_key, deque())
        now = datetime.now(timezone.utc)
        removed = 0
        while pool and (pool[0].expire_at <= now):
            pool.popleft()
            removed += 1
        if removed:
            stats = self._ensure_captcha_stats(user_key)
            stats["expired"] = int(stats.get("expired") or 0) + removed
        return removed

    def clear_captcha_pool(self, user_key: str, *, reset_stats: bool = False) -> None:
        lock = self._get_captcha_lock(user_key)
        with lock:
            self._captcha_pools[user_key] = deque()
            if reset_stats:
                with self._lock:
                    self._captcha_stats[user_key] = {
                        "prefetched": 0,
                        "acquired": 0,
                        "hit": 0,
                        "miss": 0,
                        "returned": 0,
                        "expired": 0,
                        "cleared": 1,
                        "last_prefetched_at": None,
                        "last_acquired_at": None,
                    }
            else:
                stats = self._ensure_captcha_stats(user_key)
                stats["cleared"] = int(stats.get("cleared") or 0) + 1

    def get_captcha_pool_snapshot(self, user_key: str) -> Dict[str, Any]:
        lock = self._get_captcha_lock(user_key)
        with lock:
            self._drop_expired_captcha_locked(user_key)
            pool = self._captcha_pools.setdefault(user_key, deque())
            stats = dict(self._ensure_captcha_stats(user_key))
            return {
                "user_key": user_key,
                "pool_size": len(pool),
                "next_expire_at": (pool[0].expire_at.isoformat() if pool else None),
                "captcha_stats": stats,
            }

    def prefetch_captcha_once(
        self,
        user_key: str,
        *,
        max_age_seconds: float = 6.0,
        clone_session: bool = False,
    ) -> Optional[CaptchaBundle]:
        session_override = None
        if clone_session:
            base_session = self.get(user_key, validate=False)
            if base_session is not None:
                session_override = base_session.__class__.from_state(
                    base_session.export_state()
                )
        captcha_id, track_list, track_position = self.get_captcha_result(
            user_key, session_override=session_override
        )
        if not captcha_id or not track_list:
            return None

        now = datetime.now(timezone.utc)
        bundle = CaptchaBundle(
            captcha_id=str(captcha_id),
            track_list=list(track_list),
            fetched_at=now,
            expire_at=now + timedelta(seconds=max(1.0, float(max_age_seconds))),
            track_position=dict(track_position) if track_position else None,
        )
        stats = self._ensure_captcha_stats(user_key)
        stats["prefetched"] = int(stats.get("prefetched") or 0) + 1
        stats["last_prefetched_at"] = now.isoformat()
        return bundle

    def fill_captcha_pool(
        self,
        user_key: str,
        *,
        low_watermark: int = 1,
        high_watermark: int = 2,
        max_age_seconds: float = 6.0,
        clone_session: bool = False,
    ) -> Dict[str, Any]:
        low_watermark = max(0, int(low_watermark))
        high_watermark = max(low_watermark, int(high_watermark))
        lock = self._get_captcha_lock(user_key)
        with lock:
            self._drop_expired_captcha_locked(user_key)
            pool = self._captcha_pools.setdefault(user_key, deque())
            before = len(pool)

        if before >= low_watermark:
            return self.get_captcha_pool_snapshot(user_key)

        # 每个 bundle 生成后立即入池，提交线程不等待整批网络请求完成。
        for _ in range(high_watermark - before):
            bundle = self.prefetch_captcha_once(
                user_key,
                max_age_seconds=max_age_seconds,
                clone_session=clone_session,
            )
            if bundle is None:
                break
            with lock:
                self._drop_expired_captcha_locked(user_key)
                pool = self._captcha_pools.setdefault(user_key, deque())
                if len(pool) < high_watermark and bundle.expire_at > datetime.now(timezone.utc):
                    pool.append(bundle)

        return self.get_captcha_pool_snapshot(user_key)

    def acquire_captcha_bundle(
        self,
        user_key: str,
        *,
        max_age_seconds: float = 6.0,
        prefer_newest: bool = False,
    ) -> Optional[CaptchaBundle]:
        lock = self._get_captcha_lock(user_key)
        with lock:
            self._drop_expired_captcha_locked(user_key)
            pool = self._captcha_pools.setdefault(user_key, deque())
            stats = self._ensure_captcha_stats(user_key)
            while pool:
                bundle = pool.pop() if prefer_newest else pool.popleft()
                if bundle.expire_at <= datetime.now(timezone.utc):
                    stats["expired"] = int(stats.get("expired") or 0) + 1
                    continue
                fetched_age = (
                    datetime.now(timezone.utc) - bundle.fetched_at
                ).total_seconds()
                if fetched_age > max(1.0, float(max_age_seconds)):
                    stats["expired"] = int(stats.get("expired") or 0) + 1
                    continue

                now = datetime.now(timezone.utc)
                bundle.consumed_at = now
                stats["acquired"] = int(stats.get("acquired") or 0) + 1
                stats["hit"] = int(stats.get("hit") or 0) + 1
                stats["last_acquired_at"] = now.isoformat()
                return bundle

            stats["miss"] = int(stats.get("miss") or 0) + 1
            return None

    def release_captcha_bundle(
        self, user_key: str, bundle: Optional[CaptchaBundle]
    ) -> None:
        """把未消费的验证码 bundle 归还到池中，避免提交失败/异常时白白浪费预取验证码。

        仅在 bundle 仍有效（未过期）时归还，过期直接丢弃并计入 expired。
        若 bundle 已出池消费过（consumed_at 已设置，即已作为 yzm 提交过），
        直接丢弃而非复用，杜绝同一轨迹被多次提交（S3）。
        """
        if bundle is None:
            return
        lock = self._get_captcha_lock(user_key)
        with lock:
            self._drop_expired_captcha_locked(user_key)
            now = datetime.now(timezone.utc)
            if bundle.expire_at <= now:
                stats = self._ensure_captcha_stats(user_key)
                stats["expired"] = int(stats.get("expired") or 0) + 1
                return
            if bundle.consumed_at is not None:
                # 已消费过（轨迹可能已提交给学校），不允许再进池复用。
                stats = self._ensure_captcha_stats(user_key)
                stats["returned"] = int(stats.get("returned") or 0) + 1
                return
            pool = self._captcha_pools.setdefault(user_key, deque())
            pool.appendleft(bundle)
            stats = self._ensure_captcha_stats(user_key)
            stats["returned"] = int(stats.get("returned") or 0) + 1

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

        self.clear_captcha_pool(user_key, reset_stats=True)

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
            except BookingAuthUnavailable:
                raise
            except Exception as exc:
                raise BookingAuthUnavailable(f"认证状态暂时无法校验（{type(exc).__name__}）") from None

        return ms.session

    def probe_booking_app_session(self, user_key: str) -> bool:
        session = self.get(user_key, validate=False)
        if session is None:
            return False
        try:
            return bool(session.probe_booking_app_session_strict())
        except Exception:
            return False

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
        self.clear_captcha_pool(user_key, reset_stats=True)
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
        fast_auth: bool = False,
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
                sess = self.get(user_key, validate=False)
                if sess and fast_auth:
                    sess.configure_fast_auth()
                if sess and validate:
                    sess = self.get(user_key, validate=True)
                if sess:
                    logger.info(f"🎉用户{user_key}登录成功！(内存中读取)")
                    return sess

                # 再尝试从持久化恢复
                sess = self.load(user_key, ttl_seconds=ttl_seconds, validate=False)
                if sess and fast_auth:
                    sess.configure_fast_auth()
                if sess and validate:
                    sess = self.get(user_key, validate=True)
                if sess:
                    logger.info(f"🎉用户{user_key}登录成功！(数据库恢复)")
                    return sess

            # 需要重登：创建新会话并登录
            new_sess = UserSession()
            if fast_auth:
                new_sess.configure_fast_auth()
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
                Urls.PLACE_URL.value,
                params=params,
                headers={
                    "Accept": "*/*",
                    "X-Requested-With": COURT_X_REQUESTED_WITH,
                    "Referer": Urls.TIME_URL.value,
                },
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

    def _record_clock_offset_sample(self, response: "requests.Response") -> None:
        """复用已有请求的整秒 Date，只记录可能的 HTTP 时差范围。"""
        try:
            end = time.time()
            start = response._xjt_recorded_before_ts
            if (response.status_code != 200 or response.history
                    or not 0 <= end - start <= 0.5 or response.headers.get("Age", "0") != "0"):
                return
            stamp = parsedate_to_datetime(response.headers["Date"])
            if stamp.tzinfo is None:
                return
            second = stamp.timestamp()
            if abs(second - end) > 120:
                return
            # 生成响应的时刻位于 [start,end]，Date 的秒内小数未知。
            with self._lock:
                self._clock_offset_samples.append((end, second - end, second + 1 - start))
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
            return

    def clock_observation(self):
        """HTTP 网关可能与放号系统不同步；不把响应头当作业务时钟。"""
        now = time.time()
        with self._lock:
            recent = [(lo, hi) for end, lo, hi in self._clock_offset_samples if 0 <= now - end <= 30]
        if len(recent) < 4:
            return None
        lower = max(lo for lo, _ in recent)
        upper = min(hi for _, hi in recent)
        if lower >= upper:
            return None
        return {"lower_ms": round(lower * 1000, 1), "upper_ms": round(upper * 1000, 1),
                "samples": len(recent)}

    def get_clock_offset_seconds(self) -> Optional[float]:
        observation = self.clock_observation()
        if observation is None:
            return None
        return (observation["lower_ms"] + observation["upper_ms"]) / 2000

    def get_captcha_result(self, user_key, *, session_override: Optional[UserSession] = None):
        """
        获取验证码
        :return: (验证码id, 轨迹列表, 滑块定位参数)
        第三个返回值 track_position 供提交瞬间同落点重打时间轴（S1）。
        """
        session = session_override or self.get(user_key, validate=False)
        if session is None:
            logger.error(f"❌获取验证码失败：用户{user_key}没有可用session")
            return None, None, None

        before_ts = time.time()
        response = session.get(Urls.CAPTCHA_URL)
        response._xjt_recorded_before_ts = before_ts
        try:
            self._record_clock_offset_sample(response)
        except Exception:
            pass
        try:
            captcha_result = response.json()
        except JSONDecodeError as e:
            logger.error("❌获取验证码失败！")
            raise e
        captcha_id = captcha_result["id"]
        h = CaptchaHandler(captcha_result["captcha"])
        track_list = h.get_track()
        track_position = h.track_position()
        return captcha_id, track_list, track_position

    def pay_field(
        self,
        user_key,
        court_id,
        field_id,
        stock_id,
        *,
        do_jump=True,
        captcha_bundle: Optional[CaptchaBundle] = None,
        session_override: Optional[UserSession] = None,
        pay_timeout: Optional[Tuple[float, float]] = None,
        transport: Optional[dict] = None,
    ):
        session = session_override or self.get(user_key, validate=False)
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
            if not self.jump_to_booking_app(user_key, force=False, verify=True):
                logger.error(
                    f"❌预定场馆{court_id}-场地{field_id}-场次{stock_id}失败！"
                    f"message[预约子系统登录态未建立]"
                )
                return BookingResult.from_dict(
                    {"result": "0", "message": "USERNOTLOGINYET"}
                )
            timing["jump_to_app"] = time.perf_counter() - t0

        try:
            t0 = time.perf_counter()
            if captcha_bundle is not None:
                captcha_id = captcha_bundle.captcha_id
                # S1：不在预取时刻就固定轨迹；提交瞬间用同一滑块落点重新采样
                # 时间轴，使每次提交的轨迹时间轴都不同，杜绝同一轨迹重复提交。
                track_list = CaptchaHandler.regenerate_track_timing(
                    captcha_bundle.track_position
                )
                timing["captcha"] = 0.0
                timing["captcha_source"] = "prefetched"
            else:
                captcha_id, track_list, _track_position = self.get_captcha_result(
                    user_key
                )
                timing["captcha"] = time.perf_counter() - t0
                timing["captcha_source"] = "sync"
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
        # 风控审计(2026-10-19): 原 headers 只有 Accept/Content-Type,缺 App WebView
        # 必带的 X-Requested-With 与 Referer —— 与同会话其他请求不一致,是可聚类
        # 的脚本特征。补齐为与真实 App 一致的最小集合。
        headers = {
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": COURT_X_REQUESTED_WITH,
            "Referer": f"{Urls.TIME_URL.value.rsplit('/', 1)[0]}/index.html",
        }
        connect_timeout = PAY_CONNECT_TIMEOUT
        read_timeout = PAY_READ_TIMEOUT
        if pay_timeout is not None:
            connect_timeout = max(0.05, float(pay_timeout[0]))
            read_timeout = max(0.05, float(pay_timeout[1]))

        old_retries = None
        try:
            t0 = time.perf_counter()
            adapter = session.get_adapter(Urls.PAY_URL)
            old_retries = getattr(adapter, "max_retries", None)
            if old_retries is not None:
                adapter.max_retries = Retry(
                    total=0,
                    connect=0,
                    read=0,
                    redirect=0,
                    status=0,
                    raise_on_status=False,
                )

            # Retry decisions belong to the scheduler, which knows the remaining window.
            response = session.post(
                Urls.PAY_URL, data=data, headers=headers,
                timeout=(connect_timeout, read_timeout), allow_redirects=False,
            )
            timing["submit"] = time.perf_counter() - t0
            if transport is not None:
                # requests.elapsed ends when response headers have been parsed.
                # It is not a measurement of school queue time or exact first byte.
                transport.update(http_status=response.status_code,
                                 headers_ms=round(response.elapsed.total_seconds() * 1000, 2),
                                 total_ms=round(timing["submit"] * 1000, 2),
                                 body_bytes=len(response.content or b""),
                                 content_type=response.headers.get("Content-Type", "").split(";")[0][:64])
        except RequestException as exc:
            submit_elapsed = time.perf_counter() - t0
            if transport is not None:
                transport["total_ms"] = round(submit_elapsed * 1000, 2)
            logger.error(
                f"❌预定场馆{court_id}-场地{field_id}-场次{stock_id}失败！"
                f"message[未知网络请求问题] "
                f"submit_elapsed={submit_elapsed:.3f}s, "
                f"timeout=({connect_timeout:.3f}s,{read_timeout:.3f}s), "
                f"error[{type(exc).__name__}: {exc}]"
            )
            # 返回带 network_error 标记的结果，供抢场主循环区分
            # "网络超时/不可达"（不应计入黄金窗口放弃计数）与
            # "服务器真实返回空响应"（计入）。BookingResult 容忍额外字段。
            return BookingResult.from_dict(
                {
                    "result": "0",
                    "message": f"__network_error__:{type(exc).__name__}",
                }
            )

        finally:
            if old_retries is not None:
                adapter.max_retries = old_retries

        def invalid_receipt(kind):
            logger.warning(
                f"预约回执异常 court={court_id} field={field_id} stock={stock_id} "
                f"kind={kind} http={response.status_code} bytes={len(response.content or b'')}"
            )
            return BookingResult.from_dict({"result":"0", "message":"__network_error__:" + kind})

        try:
            if not 200 <= response.status_code < 300:
                return invalid_receipt(f"HTTP{response.status_code}")
            if not response.content:
                return invalid_receipt("EmptyBody")
            result = response.json()
            if not isinstance(result, dict) or not any(result.get(k) for k in ("result", "message", "object")):
                return invalid_receipt("InvalidStructure")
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
                    + ", ".join(
                        (f"{k}={v:.3f}s" if isinstance(v, (int, float)) else f"{k}={v}")
                        for k, v in timing.items()
                    )
                )

            return result

        except (ValueError, TypeError, AttributeError, KeyError):
            return invalid_receipt("InvalidJSON")

    def jump_to_booking_app(
        self, user_key, *, force: bool = False, verify: bool = True
    ):
        """
        进入体育场馆预约应用，并可选择是否强制重新跳转、是否校验预约子系统登录态。

        force=False:
            如果当前 session 已经探测到预约应用态有效，则直接复用，不重复跳转。

        verify=True:
            跳转后必须通过 probe_booking_app_login() 校验成功才算真正成功。
        """
        session = self.get(user_key, validate=False)
        if session is None:
            logger.error(f"❌跳转体育场馆应用失败：用户{user_key}没有可用session")
            return False

        if verify and not force:
            try:
                if session.probe_booking_app_session_strict():
                    return True
            except Exception:
                pass

        ok = bool(session.jump_to_app(user_key, self._credict_store))
        if not ok:
            return False

        if verify:
            try:
                ok = bool(session.probe_booking_app_session_strict())
            except Exception as e:
                logger.warning(f"⚠️预约应用登录态校验异常：{e}")
                return False
            if not ok:
                return False

        if self._store:
            try:
                self._store.save(user_key, session.export_state())
            except Exception:
                logger.warning(
                    f"⚠️保存用户{user_key}预约应用登录态失败，后续任务可能需要重新跳转",
                    exc_info=True,
                )

        return True
