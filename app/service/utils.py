"""
一些常用的工具函数
"""

import base64
import os
import secrets
import string
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding

from app import logger_set_up
from app.config.env import env_int, env_path
from app.config.sys_config import Urls
from app.service.captcha import CaptchaDatabase, CaptchaLoader

logger = logger_set_up(__name__)


def get_public_key():
    try:
        response = requests.get(Urls.PUBLIC_KEY_URL.value)
    except requests.RequestException as e:
        logger.error("❌获取XJTU APP公钥失败！")
        raise e
    logger.info("✅成功获取XJTU APP公钥！")

    public_key_pem = response.content
    return public_key_pem


def encrypt_with_rsa(user_data: str, save_path=None):
    """
    对用户名和密码使用公钥进行加密
    :param user_data: 待加密的用户名或者密码
    :return: 加密后的字符串
    """
    if save_path is None:
        save_path = env_path("XJTU_PUBLIC_KEY_PATH", "data/public_key.txt")

    os.makedirs(os.path.dirname(save_path) or ".", exist_ok=True)

    if os.path.exists(save_path):
        with open(save_path, "rb") as file:
            public_key_pem = file.read()
    else:
        public_key_pem = get_public_key()
        with open(save_path, "wb") as file:
            file.write(public_key_pem)
        logger.info(f"✅成功保存XJTU APP公钥至{save_path}")

    public_key = serialization.load_pem_public_key(
        public_key_pem, backend=default_backend()
    )
    encrypted = public_key.encrypt(user_data.encode("utf-8"), padding.PKCS1v15())
    return "__RSA__" + base64.b64encode(encrypted).decode("utf-8")


def gen_device_id(length: int = 24) -> str:
    """
    生成类似 'YSmx0xA4NGYDALXeG11BophG' 的 deviceId（字母数字混合，默认 24 位）。
    使用 secrets，适合做安全随机标识。
    """
    _ALPHABET = string.ascii_letters + string.digits
    if length <= 0:
        raise ValueError("length must be positive")

    s = "".join(secrets.choice(_ALPHABET) for _ in range(length))
    # 让首字符为大写字母
    first = secrets.choice(string.ascii_uppercase)
    return first + s[1:]


def download_captcha(num=100, db_path=None, show=False):
    if db_path is None:
        db_path = env_path("CAPTCHA_DB_PATH", "data/captcha.db")
    d = CaptchaDatabase()
    items = range(num)

    with ThreadPoolExecutor(max_workers=env_int("CAPTCHA_FETCH_WORKERS", 8)) as ex:
        results = list(ex.map(lambda i: d.get_captcha_data(), items))
    d.insert_many(results, db_path=db_path)

    if show:
        images = d.load_many(db_path)
        for i in images:
            CaptchaLoader.show_captcha(i["backgroundImage"], i["sliderImage"])
