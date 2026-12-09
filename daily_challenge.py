"""Daily Challenge / 每日思维挑战 核心逻辑。

职责：
- 出题：当天题包（全站一致）生成、校验、二次质量审查、重试、防重复、并发安全。
- 评分：按 rubric 严格评分（部分分）、幂等提交、保存 raw 供调试。
- 排行榜：从 attempt 表聚合。

AI 客户端复用 app.extensions["ai_client"]（DeepSeek-V4-Flash，纯文本模型）。
所有 AI 输出都当作 data，绝不 eval / 绝不执行。
"""
from __future__ import annotations

import hashlib
import json
import logging
import queue
import re
import threading
import time
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger("daily_challenge")

# 四题各 25 分，总分 100
SCORE_PER_QUESTION = 25
TOTAL_QUESTIONS = 4
CATEGORY_REQUIREMENT = {"math": 2, "programming": 1, "algorithm": 1}
MAX_GENERATION_RETRIES = 3
MAX_GRADING_RETRIES = 2

# 单次 LLM 调用的总超时（秒）。客户端已带超时（见 llm_model/tools.py），
# 这里再加一层护栏：即使 SDK 底层卡死，也绝不让业务请求被永久阻塞。
LLM_CALL_TIMEOUT = 90.0

# 进程级出题锁：并发请求同时发现"今天没题包"时，只让一个线程去调 LLM，
# 其余线程等待后直接复用，避免 gunicorn 多 worker 同时轰炸 LLM 网关。
_question_set_lock = threading.Lock()
_question_set_in_flight: Dict[str, Dict[str, Any]] = {}


class ChallengeError(Exception):
    pass


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _local_now(tz_name: str = "Asia/Shanghai") -> datetime:
    return datetime.now(ZoneInfo(tz_name))


def _today_str(tz_name: str = "Asia/Shanghai") -> str:
    return _local_now(tz_name).strftime("%Y-%m-%d")


def _extract_json(text: str) -> Any:
    """从模型输出中稳健提取 JSON 对象（容忍 markdown 代码块包裹）。"""
    if not text:
        raise ChallengeError("模型返回为空")
    t = str(text).strip()
    # 去掉 ```json ... ``` 包裹
    fence = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if fence:
        t = fence.group(1).strip()
    # 找到第一个 { 和最后一个 } 之间的内容
    start = t.find("{")
    end = t.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ChallengeError("模型返回中未找到 JSON 对象")
    t = t[start : end + 1]
    return json.loads(t)


def _fingerprint(text: str) -> str:
    """对文本做归一化指纹，用于重复检测（忽略空白/大小写）。"""
    normalized = re.sub(r"\s+", "", str(text or "")).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _call_llm(client: Any, *, system: str, user: str, temperature: float = 0.4) -> str:
    """调用 DeepSeek chat.completions，返回 assistant 文本内容。

    关键配置（诊断得出，缺一不可）：
    - 必须 stream=True（流式），否则网关等全部生成完才返回，思考极慢。
    - 绝不设 max_tokens：设了会被 reasoning 占满，content 永远为空
      （实测 max_tokens=8000/16000 都只出 reasoning、content=0）。
    - 必须 extra_body={"thinking": {"type": "disabled"}, "reasoning_effort": "low"}
      压低思考，让 content 尽早出现（实测 33s 出 7848 字符，6.6s 首 token）。
      这正是 AI 助手（llm_model/service.py）能正常出内容的原因。

    带总超时护栏：LLM 网关无响应时，即使 SDK 底层卡死，
    也会在 LLM_CALL_TIMEOUT 秒后抛 ChallengeError，绝不永久阻塞业务请求。
    """
    result_q: "queue.Queue[Any]" = queue.Queue(maxsize=1)

    def _worker() -> None:
        try:
            kwargs: Dict[str, Any] = dict(
                model="ds4.1f-1017",
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=temperature,
                stream=True,
                extra_body={
                    "thinking": {"type": "disabled"},
                    "reasoning_effort": "low",
                },
            )
            stream = client.chat.completions.create(**kwargs)
            content = ""
            for chunk in stream:
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                delta = getattr(choices[0], "delta", None)
                if delta is None:
                    continue
                c = getattr(delta, "content", None)
                if c:
                    content += c
            result_q.put(("ok", content))
        except Exception as exc:  # noqa: BLE001
            # 网关不接受 extra_body 的 thinking/reasoning_effort 时去掉重试
            try:
                kwargs.pop("extra_body", None)
                stream = client.chat.completions.create(**kwargs)
                content = ""
                for chunk in stream:
                    choices = getattr(chunk, "choices", None) or []
                    if not choices:
                        continue
                    delta = getattr(choices[0], "delta", None)
                    if delta is None:
                        continue
                    c = getattr(delta, "content", None)
                    if c:
                        content += c
                result_q.put(("ok", content))
            except Exception as exc2:  # noqa: BLE001
                result_q.put(("error", exc2))

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    try:
        status, payload = result_q.get(timeout=LLM_CALL_TIMEOUT)
    except queue.Empty:
        # 超时：线程继续在后台运行，但业务请求立即返回，绝不阻塞。
        logger.error("daily_challenge: LLM 调用超时（>%ss），已放弃等待", LLM_CALL_TIMEOUT)
        raise ChallengeError(f"AI 调用超时（>{int(LLM_CALL_TIMEOUT)}s）") from None
    if status == "error":
        raise ChallengeError(f"AI 调用失败: {payload}") from payload
    content = str(payload or "")
    if not content:
        raise ChallengeError("AI 返回内容为空")
    return content


# ---------------------------------------------------------------------------
# 出题校验
# ---------------------------------------------------------------------------
def validate_question_set(data: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """结构校验。返回 (ok, errors)。"""
    errors: List[str] = []
    questions = data.get("questions")
    if not isinstance(questions, list) or len(questions) != TOTAL_QUESTIONS:
        errors.append(f"必须严格 {TOTAL_QUESTIONS} 题，当前 {len(questions) if isinstance(questions, list) else 0}")
        return False, errors

    cat_count: Dict[str, int] = {}
    total_points = 0
    seen_ids = set()
    for idx, q in enumerate(questions):
        if not isinstance(q, dict):
            errors.append(f"第 {idx + 1} 题不是对象")
            continue
        qid = str(q.get("id") or f"q{idx + 1}")
        if qid in seen_ids:
            errors.append(f"题目 id 重复: {qid}")
        seen_ids.add(qid)

        category = str(q.get("category") or "")
        cat_count[category] = cat_count.get(category, 0) + 1

        qtype = str(q.get("type") or "")
        if qtype not in {"single_choice", "multiple_choice", "judgment", "blank"}:
            errors.append(f"{qid}: 未知题型 {qtype}（不允许 text_answer 解答题）")

        if not str(q.get("question") or "").strip():
            errors.append(f"{qid}: 题干为空")
        if "![" in str(q.get("question") or "") or "```image" in str(q.get("question") or "").lower():
            errors.append(f"{qid}: 依赖图片，不允许")

        # rubric 校验：criterion points 之和必须 = 25
        rubric = q.get("grading_rubric")
        if not isinstance(rubric, list) or not rubric:
            errors.append(f"{qid}: 缺少 grading_rubric")
        else:
            pts = 0
            for cr in rubric:
                try:
                    pts += int(cr.get("points") or 0)
                except (TypeError, ValueError):
                    errors.append(f"{qid}: rubric points 非整数")
            if pts != SCORE_PER_QUESTION:
                errors.append(f"{qid}: rubric 总分 {pts} ≠ {SCORE_PER_QUESTION}")
            total_points += pts

        # 各题型校验
        options = q.get("options")
        if qtype in {"single_choice", "multiple_choice"}:
            if not isinstance(options, list) or not (4 <= len(options) <= 6):
                errors.append(f"{qid}: 选择题选项数量应为 4~6，当前 {len(options) if isinstance(options, list) else 0}")
            ref = str(q.get("reference_answer") or "").strip()
            if not ref:
                errors.append(f"{qid}: 选择题缺少 reference_answer")
            opt_texts = [str(o.get("text") or "") for o in (options or [])]
            for otext in opt_texts:
                if "以上都对" in otext or "以上都错" in otext or "以上均" in otext:
                    errors.append(f"{qid}: 选项包含'以上都对/以上都错'，不允许")
        elif qtype == "judgment":
            # 判断题：两个选项 正确/错误（或 true/false）
            if not isinstance(options, list) or len(options) != 2:
                errors.append(f"{qid}: 判断题 options 必须恰好 2 项（正确/错误）")
            ref = str(q.get("reference_answer") or "").strip()
            if not ref or not str(ref).lower().startswith(("正确", "错误", "true", "false")):
                errors.append(f"{qid}: 判断题 reference_answer 必须是 正确/错误 判定")
        elif qtype == "blank":
            ref = str(q.get("reference_answer") or "").strip()
            if not ref:
                errors.append(f"{qid}: 填空题缺少 reference_answer")
            if len(ref) > 80:
                errors.append(f"{qid}: 填空题答案过长({len(ref)}字符)，应为短填空(<=40字符)")
        else:
            if not str(q.get("reference_answer") or "").strip():
                errors.append(f"{qid}: 缺少 reference_answer")

        if not str(q.get("reference_reasoning") or "").strip():
            errors.append(f"{qid}: 缺少 reference_reasoning")
        if not isinstance(q.get("concept_tags"), list) or not q.get("concept_tags"):
            errors.append(f"{qid}: 缺少 concept_tags")

    if cat_count.get("math", 0) != 2:
        errors.append(f"数学题应为 2 道，当前 {cat_count.get('math', 0)}")
    if cat_count.get("programming", 0) != 1:
        errors.append(f"编程题应为 1 道，当前 {cat_count.get('programming', 0)}")
    if cat_count.get("algorithm", 0) != 1:
        errors.append(f"算法题应为 1 道，当前 {cat_count.get('algorithm', 0)}")
    if total_points != TOTAL_QUESTIONS * SCORE_PER_QUESTION:
        errors.append(f"四题 rubric 总分 {total_points} ≠ 100")

    return (len(errors) == 0), errors


def _build_history_context(db: Any) -> str:
    """构造给 AI 的最近 30 天历史题目摘要，用于防重复。"""
    try:
        history = db.get_question_history(days=30)
    except Exception:
        history = []
    if not history:
        return "（无历史题目）"
    lines = []
    for h in history[:30]:
        tags = []
        try:
            tags = json.loads(h.get("concept_tags_json") or "[]")
        except Exception:
            pass
        fps = []
        try:
            fps = json.loads(h.get("question_fingerprints_json") or "[]")
        except Exception:
            pass
        lines.append(
            f"- {h.get('challenge_date')}: {str(h.get('title') or '')[:60]} | "
            f"tags={tags} | fingerprints={fps}"
        )
    return "\n".join(lines)


def _build_quality_context(db: Any) -> str:
    return _build_history_context(db)


# ---------------------------------------------------------------------------
# 出题主流程（含质量审查 + 重试 + 并发安全）
# ---------------------------------------------------------------------------
def ensure_question_set(db: Any, client: Any, *, date_str: str, tz_name: str = "Asia/Shanghai") -> Dict[str, Any]:
    """确保今天存在一份全站一致的题包。并发安全、失败重试、防重复。

    返回题包 dict（含数据库行 + questions 列表）。

    并发安全：进程内用 _question_set_lock + _question_set_in_flight 保证
    同一时刻只有一个线程在调 LLM 出题，其余并发线程等待后直接复用结果；
    进程间靠数据库 UNIQUE 约束兜底。超时/失败都会降级到内置题包，绝不阻塞业务。
    """
    def _is_fallback(existing: Any) -> bool:
        """库里的题包是降级兜底题包（AI 生成失败时的临时题包）吗？"""
        return bool(existing and str(existing.get("model") or "") == "fallback-builtin")

    existing = db.get_question_set_by_date(date_str)
    if existing and not _is_fallback(existing):
        return existing

    # 已有线程正在生成该日题包 → 等待其完成并复用结果
    if date_str in _question_set_in_flight:
        deadline = time.monotonic() + LLM_CALL_TIMEOUT * (MAX_GENERATION_RETRIES + 1) + 15
        while time.monotonic() < deadline:
            existing = db.get_question_set_by_date(date_str)
            if existing and not _is_fallback(existing):
                return existing
            # 正在生成的线程已结束但没有成功写入 → 由当前线程接管重试
            if date_str not in _question_set_in_flight:
                break
            time.sleep(0.2)
        # 等待超时仍没有结果 → 由当前线程接管
        logger.warning("daily_challenge: 等待其它线程出题超时 date=%s，由当前线程接管", date_str)

    # 只有一个线程进入生成区（进程级互斥）
    with _question_set_lock:
        existing = db.get_question_set_by_date(date_str)
        if existing and not _is_fallback(existing):
            return existing
        was_fallback = _is_fallback(existing)
        _question_set_in_flight[date_str] = {}
        try:
            return _generate_question_set(
                db, client, date_str=date_str, tz_name=tz_name,
                overwrite_existing=was_fallback,
            )
        finally:
            _question_set_in_flight.pop(date_str, None)


def _generate_question_set(
    db: Any, client: Any, *, date_str: str, tz_name: str,
    overwrite_existing: bool = False,
) -> Dict[str, Any]:
    """真正执行出题（含质量审查 + 重试 + 降级）。调用方需持有进程级锁。"""
    # 并发/多进程下可能有多个线程同时发现"不存在"，靠数据库 UNIQUE 约束兜底：
    # 只有 insert 成功的一方继续生成；其它方重新读取。
    history_context = _build_history_context(db)
    last_error: Optional[str] = None

    for attempt in range(1, MAX_GENERATION_RETRIES + 1):
        try:
            logger.info("daily_challenge: 生成题包 date=%s attempt=%s/%s", date_str, attempt, MAX_GENERATION_RETRIES)
            raw = _call_llm(
                client,
                system=_gen_system_prompt(date_str, history_context),
                user="请为今天生成一套严格 JSON 的 4 道思维挑战题。",
                temperature=0.7,
            )
            data = _extract_json(raw)
            ok, errors = validate_question_set(data)
            if not ok:
                logger.warning("daily_challenge: 结构校验失败 attempt=%s: %s", attempt, errors)
                last_error = "结构校验失败: " + "; ".join(errors[:5])
                continue

            # 二次质量审查（第二次 AI 调用）
            qa_ok, qa_reason = _quality_review(
                db, client, date_str=date_str, questions=data, history_context=history_context
            )
            if not qa_ok:
                logger.warning("daily_challenge: 质量审查未通过 attempt=%s: %s", attempt, qa_reason)
                last_error = f"质量审查未通过: {qa_reason}"
                continue

            # 写入数据库（INSERT IGNORE，UNIQUE 约束防并发重复）
            questions_json = json.dumps(data, ensure_ascii=False)
            title = str(data.get("title") or f"{date_str} 每日思维挑战")
            meta = {
                "attempt": attempt,
                "generated_at": _local_now(tz_name).isoformat(),
                "quality_review": qa_reason,
            }
            new_id = db.insert_question_set(
                challenge_date=date_str,
                title=title,
                questions_json=questions_json,
                model="ds4.1f-1017",
                generation_metadata=meta,
                overwrite_existing=overwrite_existing,
            )
            # 防重复记录（fingerprint + concept tags）
            try:
                fps = [_fingerprint(str(q.get("question") or "")) for q in data.get("questions", [])]
                all_tags: List[str] = []
                for q in data.get("questions", []):
                    all_tags.extend(q.get("concept_tags") or [])
                db.insert_question_history(
                    challenge_date=date_str,
                    title=title,
                    concept_tags=list(dict.fromkeys(all_tags)),
                    question_fingerprints=fps,
                )
            except Exception:
                logger.warning("daily_challenge: 写入历史防重复记录失败", exc_info=True)

            final = db.get_question_set_by_date(date_str)
            if final:
                logger.info("daily_challenge: 题包生成成功 date=%s id=%s", date_str, final.get("id"))
                return final
            # 并发下被其它进程先写入：重新读取即可
            existing = db.get_question_set_by_date(date_str)
            if existing:
                return existing
            last_error = "写入后未能读取到题包"
            continue
        except ChallengeError as exc:
            logger.warning("daily_challenge: 生成异常 attempt=%s: %s", attempt, exc)
            last_error = str(exc)
        except Exception as exc:
            logger.exception("daily_challenge: 生成未知异常 attempt=%s", attempt)
            last_error = str(exc)

    # 所有重试失败 → 降级：使用内置兜底题包，绝不阻塞网站
    logger.error("daily_challenge: 出题重试全部失败，使用降级题包. last=%s", last_error)
    return _fallback_question_set(db, date_str=date_str)


def _gen_system_prompt(date_str: str, history_context: str) -> str:
    from llm_model.daily_challenge_prompts import build_generation_prompt
    return build_generation_prompt(date_str, history_context)


def _quality_review(
    db: Any, client: Any, *, date_str: str, questions: Dict[str, Any], history_context: str
) -> Tuple[bool, str]:
    """二次质量审查。返回 (通过?, 一句话原因)。"""
    try:
        from llm_model.daily_challenge_prompts import build_quality_prompt
        qa_raw = _call_llm(
            client,
            system=build_quality_prompt(date_str, json.dumps(questions, ensure_ascii=False), history_context),
            user="请严格审查这套题，返回 JSON 结论。",
            temperature=0.2,
        )
        qa = _extract_json(qa_raw)
        overall = str(qa.get("overall") or "fail")
        if overall != "pass":
            return False, str(qa.get("overall_reason") or "未通过")
        reviews = qa.get("questions_review") or []
        for rev in reviews:
            if str(rev.get("verdict") or "fail") != "pass":
                return False, f"{rev.get('id')}: {rev.get('reason')}"
        return True, str(qa.get("overall_reason") or "通过")
    except Exception as exc:
        logger.warning("daily_challenge: 质量审查异常，视为不通过: %s", exc)
        return False, f"质量审查调用失败: {exc}"


def _fallback_question_set(db: Any, *, date_str: str) -> Dict[str, Any]:
    """AI 出题彻底失败时的降级题包（确保网站不卡死，仍可正常答题体验）。"""
    fallback = {
        "title": f"{date_str} 每日思维挑战",
        "questions": [
            {
                "id": "q1",
                "category": "math",
                "domain": "Functional Analysis",
                "type": "single_choice",
                "difficulty": 4,
                "question": (
                    r"设 $X$ 是 Banach 空间，$\{x_n\}$ 满足 $\sum_{n=1}^{\infty}\|x_{n+1}-x_n\| < \infty$。"
                    r"下列哪个结论最准确？"
                ),
                "options": [
                    {"id": "A", "text": r"$\{x_n\}$ 必然最终恒定"},
                    {"id": "B", "text": r"$\{x_n\}$ 是 Cauchy 列，因此在 $X$ 中收敛"},
                    {"id": "C", "text": r"$\|x_n\|$ 必然单调递减"},
                    {"id": "D", "text": r"只能推出存在收敛子列"},
                ],
                "reference_answer": "B",
                "reference_reasoning": "级数收敛意味着尾和趋于 0，故对任意 ε>0 存在 N 使 m>n≥N 时 ||x_m-x_n||≤Σ_{k=n}^{m-1}||x_{k+1}-x_k||<ε，即 {x_n} 是 Cauchy 列；Banach 空间完备所以收敛。A 太强，C 无依据，D 太弱。",
                "grading_rubric": [
                    {"criterion": "核心判断", "points": 10, "description": "选出正确结论"},
                    {"criterion": "关键理由", "points": 10, "description": "级数收敛⇒Cauchy 的论证"},
                    {"criterion": "严谨性", "points": 5, "description": "说明其它选项为何错"},
                ],
                "common_mistakes": ["误以为收敛级数的项必须趋于恒定"],
                "concept_tags": ["banach-space", "cauchy", "convergence"],
            },
            {
                "id": "q2",
                "category": "math",
                "domain": "Measure Theory",
                "type": "judgment",
                "difficulty": 4,
                "question": (
                    r"设 $f_n\ge 0$ 且 $f_n\to f$ 几乎处处成立。"
                    r"命题：必有 $\int f_n \to \int f$（Lebesgue 积分）。"
                    r"判断该命题是否正确，并说明理由（若错误给出反例思路或缺失条件）。"
                ),
                "options": [
                    {"id": "true", "text": "正确"},
                    {"id": "false", "text": "错误"},
                ],
                "reference_answer": "错误",
                "reference_reasoning": "几乎处处收敛只保证 Fatou：∫f ≤ liminf∫f_n，得不到极限穿过积分。需要控制收敛定理的条件（存在可积控制函数 g，f_n≤g），或至少一致可积。反例：f_n = n·1_{[0,1/n]} 于 [0,1]，f_n→0 a.e. 但 ∫f_n = 1 不趋于 0。",
                "grading_rubric": [
                    {"criterion": "判断正确", "points": 10, "description": "正确判定命题为错误"},
                    {"criterion": "理由/反例", "points": 12, "description": "指出需要控制收敛条件或给反例"},
                    {"criterion": "严谨性", "points": 3, "description": "表述清晰准确"},
                ],
                "common_mistakes": ["误以为几乎处处收敛足以交换极限与积分", "混淆 Fatou 与等号"],
                "concept_tags": ["dominated-convergence", "fatou", "measure"],
            },
            {
                "id": "q3",
                "category": "programming",
                "domain": "C++ / RAII",
                "type": "multiple_choice",
                "difficulty": 4,
                "question": (
                    "关于 C++ RAII 与资源所有权，下列哪些说法正确？（多选，选择所有正确的）"
                ),
                "options": [
                    {"id": "A", "text": "RAII 的核心是让资源的获取与对象构造绑定、释放与析构绑定，异常安全时自动释放。"},
                    {"id": "B", "text": "std::unique_ptr 是只允许唯一所有权的智能指针，拷贝被禁止，但可移动。"},
                    {"id": "C", "text": "裸 new/delete 与 RAII 在异常安全上是等价的，只是风格不同。"},
                    {"id": "D", "text": "移动语义（move）把资源所有权转移给目标对象，源对象进入有效但未指定状态。"},
                ],
                "reference_answer": "A,B,D",
                "reference_reasoning": "A 是 RAII 定义；B unique_ptr 唯一所有权正确；C 错——裸指针在异常路径会泄漏；D move 转移所有权正确。",
                "grading_rubric": [
                    {"criterion": "正确识别选项", "points": 15, "description": "选出 A/B/D，排除 C"},
                    {"criterion": "理由", "points": 10, "description": "说明 C 为何错（异常安全）"},
                ],
                "common_mistakes": ["误以为 C 正确（忽略异常路径泄漏）"],
                "concept_tags": ["raii", "ownership", "c++", "move-semantics"],
            },
            {
                "id": "q4",
                "category": "algorithm",
                "domain": "Algorithm Correctness",
                "type": "single_choice",
                "difficulty": 4,
                "question": (
                    "在证明 Dijkstra 算法正确性的归纳过程中，设 $S$ 为已确定最短距离的顶点集合，"
                    "$u$ 是 $V\\setminus S$ 中 $dist$ 值最小的顶点。"
                    "证明【当 $u$ 加入 $S$ 时 $dist(u)$ 即为从源点到 $u$ 的真正最短距离】的关键一步是：\n\n"
                    "已知：对任意 $v\\in V\\setminus S$，$dist(v)$ 是【只经过 $S$ 内顶点的路径】中的最短距离；"
                    "且所有边权非负。\n\n"
                    "证明 $dist(u)$ 已是全局最短距离，需要用到的最关键条件是：\n\n______"
                ),
                "options": [
                    {"id": "A", "text": r"从源点到 $u$ 的任何路径，若首次离开 $S$ 的边是 $(x, y)$，则其长度 $\ge dist(u)$，因为 $dist(y)\ge dist(u)$ 且边权非负。"},
                    {"id": "B", "text": r"因为 $u$ 是 $dist$ 最小的顶点，所以 $dist(u)$ 一定等于 $\min_{e=(x,u)}w(e)$。"},
                    {"id": "C", "text": r"因为图是无向的，所以 $dist(u)$ 自动是全局最短距离，无需证明。"},
                    {"id": "D", "text": r"因为边权非负，所以任何路径的长度都 $\ge$ 它的第一条边的权值，从而 $\ge dist(u)$。"},
                ],
                "reference_answer": "A",
                "reference_reasoning": "Dijkstra 正确性的核心：设 P 是到 u 的任意最短路径，P 上首个离开 S 的顶点为 y（前驱 x∈S）。则 len(P) ≥ dist(x)+w(x,y) = dist(y) ≥ dist(u)（u 是 dist 最小者）。所以 dist(u) 不超过任何真正路径长，即 dist(u) 已是全局最短。选项 B 只考虑直连边（错误），C 无根据，D 忽略中间路径。",
                "grading_rubric": [
                    {"criterion": "选出正确关键步骤", "points": 15, "description": "选中 A（首次离开 S 的论证）"},
                    {"criterion": "理解依据", "points": 10, "description": "能说明为何 B/C/D 不构成关键条件"},
                ],
                "common_mistakes": ["误选 D（把'边权非负'当成充分论证）", "误选 B（以为只看直连边）"],
                "concept_tags": ["dijkstra", "invariant", "correctness", "shortest-path"],
            },
        ],
    }
    questions_json = json.dumps(fallback, ensure_ascii=False)
    db.insert_question_set(
        challenge_date=date_str,
        title=str(fallback["title"]),
        questions_json=questions_json,
        model="fallback-builtin",
        generation_metadata={"fallback": True},
    )
    # 不写 history（降级题不参与防重复统计）
    return db.get_question_set_by_date(date_str)


# ---------------------------------------------------------------------------
# 评分
# ---------------------------------------------------------------------------
def _parse_grading_result(text: str) -> Dict[str, Any]:
    data = _extract_json(text)
    if not isinstance(data, dict):
        raise ChallengeError("评分返回不是对象")
    return data


def _normalize_score(data: Dict[str, Any], rubric_max: int) -> Dict[str, Any]:
    """对评分结果做 clamp 与重求和，防止 AI 评分漂移/越界。"""
    data = dict(data)
    try:
        score = int(round(float(data.get("score") or 0)))
    except (TypeError, ValueError):
        score = 0
    score = max(0, min(score, rubric_max))

    criteria = data.get("criteria") or []
    earned_sum = 0
    for cr in criteria:
        if isinstance(cr, dict):
            try:
                earned = int(round(float(cr.get("earned") or 0)))
            except (TypeError, ValueError):
                earned = 0
            try:
                cmax = int(round(float(cr.get("max") or 0)))
            except (TypeError, ValueError):
                cmax = 0
            earned = max(0, min(earned, cmax))
            cr["earned"] = earned
            cr["max"] = cmax
            earned_sum += earned
    # 服务端重求和：以各 criterion 之和为准（若一致则用 score）
    if criteria:
        score = min(score, earned_sum) if earned_sum <= rubric_max else score
        # 保证 0<=score<=rubric_max 且与 criterion 和一致：取 criterion 和
        score = earned_sum
    data["score"] = score
    data["max_score"] = rubric_max
    return data


_REASON_LIKE_CRITERION_RE = re.compile(
    r"理由|表达|论证|解释|严谨|过程|推导|书写|语言", re.IGNORECASE
)


def _sanitize_rubric_for_choice(question: Dict[str, Any]) -> Dict[str, Any]:
    """选择题（single_choice/multiple_choice）用户只选选项、不写理由，
    评分时把 rubric 中需要文本的"理由/表达/论证"类 criterion 合并到"判断"类，
    避免 AI 因用户没写理由而扣分。返回浅拷贝后的 question。"""
    qtype = str(question.get("type") or "")
    if qtype not in {"single_choice", "multiple_choice"}:
        return question
    rubric = question.get("grading_rubric") or []
    if not isinstance(rubric, list) or not rubric:
        return question
    kept = []
    merged_points = 0
    for cr in rubric:
        if not isinstance(cr, dict):
            continue
        name = str(cr.get("criterion") or "")
        pts = int(cr.get("points") or 0)
        if _REASON_LIKE_CRITERION_RE.search(name):
            # 需要写文本才能判断的项 → 不能因缺理由扣分，分值并入判断项
            merged_points += pts
        else:
            kept.append(dict(cr))
    if merged_points > 0:
        if kept:
            kept[0]["points"] = int(kept[0].get("points") or 0) + merged_points
        else:
            kept.append({"criterion": "选项判断", "points": merged_points, "description": "正确选项判断"})
    q = dict(question)
    q["grading_rubric"] = kept
    return q


def grade_answer(
    client: Any,
    *,
    question: Dict[str, Any],
    user_answer: str,
) -> Dict[str, Any]:
    """对单题评分。返回规范化后的评分结果。"""
    question = _sanitize_rubric_for_choice(question)
    rubric = question.get("grading_rubric") or []
    rubric_max = sum(int(cr.get("points") or 0) for cr in rubric)
    from llm_model.daily_challenge_prompts import build_grading_prompt

    last_error = ""
    for attempt in range(1, MAX_GRADING_RETRIES + 1):
        try:
            raw = _call_llm(
                client,
                system=build_grading_prompt(question, user_answer),
                user="请严格按 rubric 给这道题评分，返回 JSON。",
                temperature=0.2,
            )
            data = _parse_grading_result(raw)
            data = _normalize_score(data, rubric_max)
            return data
        except ChallengeError as exc:
            last_error = str(exc)
            logger.warning("daily_challenge: 评分失败 attempt=%s/%s: %s", attempt, MAX_GRADING_RETRIES, exc)
        except Exception as exc:
            last_error = str(exc)
            logger.exception("daily_challenge: 评分异常 attempt=%s", attempt)
    raise ChallengeError(f"评分多次失败: {last_error}")


def grade_all(
    client: Any,
    *,
    question_set: Dict[str, Any],
    answers: Dict[str, Any],
) -> Tuple[Dict[str, Any], int]:
    """对 4 题全部评分，返回 (grading dict, total_score)。"""
    questions = question_set.get("questions") or []
    per_question: List[Dict[str, Any]] = []
    total = 0
    for q in questions:
        qid = str(q.get("id") or "")
        user_ans = str(answers.get(qid) or answers.get(str(q.get("id"))) or "")
        display_ans = user_ans
        if q.get("type") == "judgment":
            # 判断题：合并判定 + 理由，供评分与展示
            reason = str(answers.get(qid + "_reason") or "").strip()
            verdict = "正确" if str(user_ans).strip() == "true" else ("错误" if str(user_ans).strip() == "false" else "")
            if verdict:
                display_ans = f"{verdict}。理由：{reason}" if reason else verdict
            else:
                display_ans = reason
        grade = grade_answer(client, question=dict(q), user_answer=display_ans)
        total += int(grade.get("score") or 0)
        per_question.append(
            {
                "question_id": qid,
                "category": q.get("category"),
                "domain": q.get("domain"),
                "type": q.get("type"),
                "question": q.get("question"),
                "options": q.get("options"),
                "user_answer": display_ans,
                "reference_answer": q.get("reference_answer"),
                "reference_reasoning": q.get("reference_reasoning"),
                "common_mistakes": q.get("common_mistakes"),
                "grading": grade,
            }
        )
    grading = {"per_question": per_question, "total_score": total}
    return grading, total
