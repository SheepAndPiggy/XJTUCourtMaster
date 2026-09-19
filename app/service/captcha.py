"""
验证码处理算法实现
"""

import base64
import json
import math
import random
import sqlite3
from typing import Dict, List, Optional

import cv2
import numpy as np
import requests

from app import logger_set_up
from app.config.env import env_path
from app.config.sys_config import Urls

logger = logger_set_up(__name__)


class CaptchaDatabase:
    CAPTCHA_COLS = [
        "backgroundImage",
        "sliderImage",
        "backgroundImageWidth",
        "backgroundImageHeight",
        "sliderImageWidth",
        "sliderImageHeight",
        "data",
    ]

    @staticmethod
    def get_captcha_data():
        response = requests.get(Urls.CAPTCHA_URL.value)
        result = response.json()
        return result

    @staticmethod
    def init_db(db_path: str = env_path("CAPTCHA_DB_PATH", "captchas.data")):
        sql = """
        CREATE TABLE IF NOT EXISTS captchas (
          id TEXT PRIMARY KEY,
          backgroundImage TEXT,
          sliderImage TEXT,
          backgroundImageWidth INTEGER,
          backgroundImageHeight INTEGER,
          sliderImageWidth INTEGER,
          sliderImageHeight INTEGER,
          data TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_captchas_bg_wh
          ON captchas (backgroundImageWidth, backgroundImageHeight);
        CREATE INDEX IF NOT EXISTS idx_captchas_slider_wh
          ON captchas (sliderImageWidth, sliderImageHeight);
        """
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(sql)
        finally:
            conn.close()

    @staticmethod
    def _row_from_item(item: dict):
        cid = item.get("id")
        c = item.get("captcha", {}) or {}

        # data 字段统一转为 JSON 文本（None 保持为 None）
        data_val = c.get("data")
        if data_val is not None and not isinstance(data_val, (str, bytes)):
            data_val = json.dumps(data_val, ensure_ascii=False)

        row = [
            cid,
            c.get("backgroundImage"),
            c.get("sliderImage"),
            c.get("backgroundImageWidth"),
            c.get("backgroundImageHeight"),
            c.get("sliderImageWidth"),
            c.get("sliderImageHeight"),
            data_val,
        ]
        return row

    @classmethod
    def insert_many(
        cls, items: list, db_path: str = env_path("CAPTCHA_DB_PATH", "captchas.data")
    ):
        """
        批量插入；当 id 冲突时不插入（忽略）。
        """
        if not items:
            return 0

        conn = sqlite3.connect(db_path)
        try:
            with conn:
                sql = """
                INSERT OR IGNORE INTO captchas (
                  id, backgroundImage, sliderImage,
                  backgroundImageWidth, backgroundImageHeight,
                  sliderImageWidth, sliderImageHeight, data
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """
                rows = [cls._row_from_item(it) for it in items]
                cur = conn.executemany(sql, rows)
                return cur.rowcount
        finally:
            conn.close()

    @staticmethod
    def load_many(db_path: str = env_path("CAPTCHA_DB_PATH", "captchas.data")):
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                cur = conn.execute(f"SELECT * FROM captchas")
                while True:
                    rows = cur.fetchmany(100)
                    if not rows:
                        break
                    for row in rows:
                        yield row
        finally:
            conn.close()


class CaptchaLoader:
    @staticmethod
    def _change_to_cv2(img):
        img = img.split(",")[-1]
        img_data = base64.b64decode(img)
        np_arr = np.frombuffer(img_data, np.uint8)
        img = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
        return img

    @staticmethod
    def to_float(gray):
        g = gray.astype(np.float32)
        # 全局零均值/单位方差（可换成局部CLAHE）
        g = (g - g.mean()) / (g.std() + 1e-6)
        return g

    @classmethod
    def features(cls, gray, mode="grad"):
        """把灰度图转成更稳健的特征图：raw / edge / grad"""
        if mode == "raw":
            return cls.to_float(gray)
        if mode == "edge":
            e = cv2.Canny(gray, 50, 150)
            return cls.to_float(e)
        if mode == "grad":
            gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
            gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
            mag = cv2.magnitude(gx, gy)
            return cls.to_float(mag)
        raise ValueError("mode must be raw/edge/grad")

    @classmethod
    def find_slider_pos(cls, captcha_img, slider_img):
        captcha_img = cls._change_to_cv2(captcha_img)
        slider_img = cls._change_to_cv2(slider_img)

        c_hsv = cv2.cvtColor(captcha_img, cv2.COLOR_BGR2HSV)
        _, _, bg = cv2.split(c_hsv)

        s_hsv = cv2.cvtColor(slider_img, cv2.COLOR_BGR2HSV)
        _, _, sl = cv2.split(s_hsv)
        mask = sl > 10
        coords = np.column_stack(np.where(mask))
        if coords.shape[0] > 0:
            y_min, x_min = coords.min(axis=0)
            y_max, x_max = coords.max(axis=0)
            sl = sl[y_min : y_max + 1, x_min : x_max + 1]
        # 滑块图全空白（如纯色/全透明）时不裁剪，直接用整张滑块匹配，
        # 避免 np.min/np.max 在空数组上抛错导致验证码识别崩溃。

        bg = cls.features(bg)
        sl = cls.features(sl)

        res = cv2.matchTemplate(bg, sl, method=cv2.TM_CCOEFF_NORMED)
        minVal, maxVal, minLoc, maxLoc = cv2.minMaxLoc(res)
        x, y = maxLoc
        return x, x + sl.shape[1]

    @classmethod
    def show_captcha(cls, captcha_img, slider_img):
        bx, hx = cls.find_slider_pos(captcha_img, slider_img)
        captcha_img = cls._change_to_cv2(captcha_img)

        h, w = captcha_img.shape[:2]
        cv2.line(captcha_img, (bx, 0), (bx, h), (0, 0, 255), 2)
        cv2.line(captcha_img, (hx, 0), (hx, h), (0, 0, 255), 2)
        cv2.imshow("Captcha_S", captcha_img)

        cv2.waitKey(0)
        cv2.destroyAllWindows()


class CaptchaHandler(object):
    def __init__(self, captcha_json_data):
        self.background_image_width = captcha_json_data["backgroundImageWidth"]
        self.background_image_height = captcha_json_data["backgroundImageHeight"]
        self.slider_image_width = captcha_json_data["sliderImageWidth"]
        self.slider_image_height = captcha_json_data["sliderImageHeight"]

        self.bx, self.hx = CaptchaLoader.find_slider_pos(
            captcha_json_data["backgroundImage"], captcha_json_data["sliderImage"]
        )

    def get_track_old(self):
        logger.warning("⚠️警告！此方法已经弃用")
        center_x = (self.bx + self.hx) // 2
        distance = center_x - self.slider_image_width // 2

        distance = int(260 / self.background_image_width * distance)  # 缩放窗口宽度
        track = []
        current_x = 0  # 设置滑动起始位置
        current_v = 0  # 设置初始速度
        current_t = random.randint(1000, 2500)  # 设置滑动起始时间
        low_speed_threshold = distance * random.uniform(
            3 / 4, 4 / 5
        )  # 开始减速的距离阈值
        start_sep_time = random.randint(
            50, 100
        )  # 设置开始的间隔时间，模拟人手开始滑动的慢速
        current_sep_time = random.randint(10, 30)  # 设置滑动过程的间隔时间
        end_sep_time = random.randint(5, 10)  # 设置结束的间隔时间

        track.append({"x": current_x, "y": 0, "type": "down", "t": current_t})
        if_first = True
        while current_x < distance:
            if if_first:
                sep_time = start_sep_time
                if_first = False
            else:
                sep_time = current_sep_time

            if current_x < low_speed_threshold:
                a = random.uniform(1500, 3000)  # 设置加速阶段加速度
            else:
                a = random.uniform(-2000, -1500)  # 设置减速阶段加速度
            current_t += sep_time
            current_x += 1 / 2 * a * (sep_time / 1000) ** 2 + current_v * (
                sep_time / 1000
            )
            current_v += a * sep_time / 1000
            track.append({"x": int(current_x), "y": 0, "type": "move", "t": current_t})
        track.append(
            {"x": int(current_x), "y": 0, "type": "up", "t": current_t + end_sep_time}
        )
        return track

    @staticmethod
    def _ease_in_out_cubic(p: float) -> float:
        """平滑的 S 型进度曲线，p ∈ [0, 1]"""
        if p < 0.5:
            return 4 * p * p * p
        return 1 - pow(-2 * p + 2, 3) / 2

    @staticmethod
    def _clamp(v: float, lo: float, hi: float) -> float:
        return max(lo, min(hi, v))

    def generate_drag_track(
        self,
        target_x: float,
        source_width: float,
        display_width: float = 260.0,
        total_time_ms: Optional[int] = None,
        sample_interval_ms: tuple[int, int] = (12, 22),
        y_amplitude: float = 1.5,
        seed: Optional[int] = None,
    ) -> List[Dict[str, int | str]]:
        """
        通用拖拽轨迹生成函数（课程实验版）

        参数
        ----
        target_x:
            原始坐标系中的目标横坐标
        source_width:
            原始坐标系宽度
        display_width:
            映射后的显示宽度
        total_time_ms:
            总拖拽时长；若为 None，则按距离自动估计
        sample_interval_ms:
            相邻采样点时间间隔范围
        y_amplitude:
            y 方向微小扰动幅度
        seed:
            随机种子，便于复现实验

        返回
        ----
        [
            {"x": ..., "y": ..., "type": "down"/"move"/"up", "t": ...},
            ...
        ]
        """
        rng = random.Random(seed)

        if source_width <= 0:
            raise ValueError("source_width 必须大于 0")
        if display_width <= 0:
            raise ValueError("display_width 必须大于 0")

        # 1) 坐标缩放：从原始坐标系映射到显示坐标系
        distance = target_x * display_width / source_width
        distance = max(0.0, float(distance))

        # 2) 根据距离估计总时长（只是实验参数，不是物理真值）
        if total_time_ms is None:
            total_time_ms = int(600 + 2.2 * distance + rng.uniform(80, 180))

        total_time_ms = max(250, total_time_ms)

        # 3) 起始按下事件
        current_t = rng.randint(800, 1600)
        track: List[Dict[str, int | str]] = [
            {"x": 0, "y": 0, "type": "down", "t": current_t}
        ]

        # 4) 用平滑进度曲线生成拖拽过程
        elapsed = 0
        float_x_prev = 0.0

        while elapsed < total_time_ms:
            dt = rng.randint(*sample_interval_ms)
            elapsed += dt
            progress = self._clamp(elapsed / total_time_ms, 0.0, 1.0)

            # 平滑主运动
            s = self._ease_in_out_cubic(progress)
            float_x = distance * s

            # 小幅波动：仅作为通用实验中的微扰，不改变终点
            # 中段稍微有一点扰动，起点和终点自动衰减到接近 0
            wobble_scale = math.sin(math.pi * progress)
            noise_x = rng.uniform(-0.4, 0.4) * wobble_scale
            float_x = self._clamp(float_x + noise_x, float_x_prev, distance)

            # y 方向微小变化
            float_y = math.sin(progress * math.pi * rng.uniform(0.8, 1.2)) * y_amplitude
            float_y += rng.uniform(-0.3, 0.3)

            current_t += dt
            track.append(
                {
                    "x": int(round(float_x)),
                    "y": int(round(float_y)),
                    "type": "move",
                    "t": current_t,
                }
            )
            float_x_prev = float_x

        # 5) 强制精确落到终点
        if track[-1]["x"] != int(round(distance)) or track[-1]["y"] != 0:
            current_t += rng.randint(8, 18)
            track.append(
                {
                    "x": int(round(distance)),
                    "y": 0,
                    "type": "move",
                    "t": current_t,
                }
            )

        # 6) 抬起事件
        current_t += rng.randint(10, 25)
        track.append(
            {
                "x": int(round(distance)),
                "y": 0,
                "type": "up",
                "t": current_t,
            }
        )

        return track

    def get_track(self, seed: Optional[int] = None):
        center_x = (self.bx + self.hx) / 2
        target_x = center_x - self.slider_image_width / 2

        return self.generate_drag_track(
            target_x=target_x,
            source_width=self.background_image_width,
            display_width=260.0,
            seed=seed,
        )

    def track_position(self) -> Dict[str, float]:
        """返回本验证码的滑块定位参数（供提交时同落点重打时间轴）。

        返回的 target_x 在原始坐标系下，source_width/display_width 为坐标缩放
        所需的宽度。提交时用同一组参数重新采样时间轴，可保证滑块落点不变、
        但每次提交的时间轴都不同。
        """
        center_x = (self.bx + self.hx) / 2
        target_x = center_x - self.slider_image_width / 2
        return {
            "target_x": float(target_x),
            "source_width": float(self.background_image_width),
            "display_width": 260.0,
        }

    @staticmethod
    def regenerate_track_timing(
        track_position: Optional[Dict[str, float]] = None,
        *,
        seed: Optional[int] = None,
    ) -> List[Dict[str, int | str]]:
        """用与预取时相同的滑块落点，重新采样时间轴生成一条全新轨迹。

        预取时图片已下载、滑块位置已解出，但轨迹时间轴是随机生成的；若预取
        轨迹被直接复用，同一 `captcha_id` 会被多次提交完全相同的时间轴，这是
        强风控指纹。本方法在提交瞬间以同一落点（track_position）重打时间轴：
        `captcha_id` 不变（验证码仍有效）、落点不变（识别结果一致）、时间轴
        每次不同（杜绝同一轨迹重复提交）。纯 CPU 计算，不进网络。
        """
        handler = CaptchaHandler.__new__(CaptchaHandler)
        position = track_position or {}
        return handler.generate_drag_track(
            target_x=float(position.get("target_x") or 0.0),
            source_width=float(position.get("source_width") or 260.0),
            display_width=float(position.get("display_width") or 260.0),
            seed=seed,
        )


if __name__ == "__main__":
    database = CaptchaDatabase()
    for pos, i in enumerate(database.load_many("../../data/captcha.db")):
        print(list(i))
        if pos == 1:
            break
