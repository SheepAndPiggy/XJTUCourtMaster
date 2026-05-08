"""
配置文件
"""

import enum

from app.config.env import env_str


class Urls(str, enum.Enum):
    _LOGIN_HOST = env_str("XJTU_LOGIN_HOST", "https://login.xjtu.edu.cn")
    _ORG_HOST = env_str("XJTU_ORG_HOST", "http://org.xjtu.edu.cn")
    _APP_HOST = env_str("XJTU_APP_HOST", "http://202.117.17.144:8080")

    # 获取客户端公钥的网址（防止公钥改变，虽然一般不会）
    PUBLIC_KEY_URL = f"{_LOGIN_HOST}/token/jwt/publicKey"
    # 获取MFA多因素认证的验证码的网址
    MFA_URL = f"{_LOGIN_HOST}/token/mfa/detect"
    # 获取手机验证码gid的网址
    STATE_URL = f"{_LOGIN_HOST}/token/mfa/initByType/securephone"
    # 发送验证码的网址
    SEND_URL = f"{_LOGIN_HOST}/attest/api/guard/securephone/send"
    # 验证验证码的网址
    VALID_URL = f"{_LOGIN_HOST}/attest/api/guard/securephone/valid"
    # 进行登录验证的网址
    LOGIN_URL = f"{_LOGIN_HOST}/token/password/passwordLogin"
    # 跳转到场馆预定应用的网址
    JUMP_URL = f"{_ORG_HOST}/openplatform/oauth/authorize"
    # 获取不同场馆数据的网址
    PLACE_URL = f"{_APP_HOST}/web/product/productData.html"
    # 获取指定场馆不同场次数据的网址
    FIELD_URL = f"{_APP_HOST}/web/product/findOkArea.html"
    # 获取指定场馆不可预定的场次的网址
    LOCKED_FIELD_URL = f"{_APP_HOST}/web/product/findLockArea.html"
    # 获取验证码的网址
    CAPTCHA_URL = f"{_APP_HOST}/gen"
    # 预定指定场次的网址
    PAY_URL = f"{_APP_HOST}/web/order/tobook.html"
    # 获取预订成功场次列表的网址
    RESULT_URL = f"{_APP_HOST}/web/yyuser/searchorder.html"
    # 判断用户是否登录成功
    IF_LOGIN_URL = f"{_LOGIN_HOST}/token/login/userOnlineDetect"
    # 获取学校服务器时间
    TIME_URL = f"{_APP_HOST}/web/index.html"
