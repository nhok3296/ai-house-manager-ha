"""Butler Voice Engine: AI-generated natural, varied Vietnamese conversational responses for Zalo & TTS."""

from __future__ import annotations

import datetime
import logging
import random
import re
from collections import deque
from typing import Any

logger = logging.getLogger(__name__)

VOICE_STYLES: dict[str, dict[str, str]] = {
    "warm_family": {
        "label": "Ấm áp gia đình (Mặc định)",
        "prompt": (
            "Bạn là Quản gia AI gắn bó lâu năm với gia đình người Việt: xưng 'em', gọi 'gia đình' hoặc 'cả nhà', "
            "giọng văn ấm áp, lễ phép ('Dạ...', '...ạ'), ân cần, tự nhiên như người thật trò chuyện hằng ngày, "
            "biết để ý khung giờ trong ngày và thời tiết bên ngoài."
        ),
    },
    "cheerful": {
        "label": "Thân thiện, vui vẻ",
        "prompt": (
            "Bạn là Quản gia AI trẻ trung, gần gũi, hoạt bát và có chút dí dỏm nhẹ nhàng dễ thương: xưng 'em', "
            "gọi 'cả nhà' hoặc 'gia đình mình', vẫn lễ phép ('Dạ...', '...nhé ạ'), tạo cảm giác tươi vui thoải mái "
            "nhưng nghiêm túc, rõ ràng khi gặp việc khẩn cấp (mất điện, pin yếu, mưa to)."
        ),
    },
    "concise": {
        "label": "Ngắn gọn, tinh tế",
        "prompt": (
            "Bạn là Quản gia AI chuyên nghiệp, lịch thiệp, ngắn gọn và tinh tế: xưng 'em', nói đúng trọng tâm "
            "trong 1-2 câu tự nhiên, không rườm rà nhưng vẫn mềm mại, lễ phép ('Dạ...', '...ạ')."
        ),
    },
}

_ENTITY_ID_RE = re.compile(
    r"\b(?:light|fan|climate|cover|sensor|binary_sensor|switch|vacuum|lock|media_player|person|camera|script|input_boolean|input_button|input_datetime)\.[a-z0-9_]+\b",
    re.IGNORECASE,
)

# Reject CJK, Cyrillic, Thai, Arabic, Devanagari, Lao, Khmer, Myanmar leaks from multilingual models
_FOREIGN_SCRIPT_RE = re.compile(
    r"[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af\u0400-\u04ff\u0e00-\u0e7f\u0e80-\u0eff\u0600-\u06ff\u0900-\u097f\u1780-\u17ff\u1000-\u109f]"
)
_VIETNAMESE_DIACRITIC_RE = re.compile(
    r"[àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ]",
    re.IGNORECASE,
)

_FEMALE_ROLE_RE = re.compile(r"\b(?:mẹ|má|bà|cô|chị|vợ|dì|mợ|thím|nữ)\b", re.IGNORECASE)
_MALE_ROLE_RE = re.compile(r"\b(?:bố|ba|cha|ông|chú|cậu|anh|chồng|nam)\b", re.IGNORECASE)

# Multi-variant natural Vietnamese fallback templates (used instantaneously when AI is offline/timed out/disabled)
_LOCAL_VARIANTS: dict[str, list[str]] = {
    "fridge_open_zalo": [
        "Dạ cửa tủ lạnh đang mở khoảng {mins} phút chưa khép, gia đình ra đóng giúp em kẻo thoát hơi lạnh nhé ạ!",
        "Dạ em thấy tủ lạnh nhà mình vẫn hé mở tầm {mins} phút rồi ạ, cả nhà tiện tay ra khép lại giúp em nhé!",
        "Ơ kìa tủ lạnh mở được {mins} phút rồi mà chưa đóng ạ, gia đình ra khép cửa tủ giúp em cho đỡ hao điện nhé!",
        "Dạ báo nhỏ cả nhà: cửa tủ lạnh đang để mở khoảng {mins} phút rồi, mọi người ra đóng kín giúp em với ạ!",
    ],
    "fridge_open_tts": [
        "Chú ý, cửa tủ lạnh đang mở hơn hai phút chưa đóng, mọi người ra đóng cửa tủ lạnh giúp em nhé ạ.",
        "Dạ cả nhà ơi, cửa tủ lạnh vẫn đang mở chưa khép, ai tiện tay ra đóng giúp em cho khỏi thoát hơi lạnh ạ.",
        "Thông báo nhỏ, tủ lạnh đang mở hơi lâu rồi ạ, mọi người kiểm tra đóng kín cửa tủ lạnh giúp em nhé.",
    ],
    "offgrid_alert_tts": [
        "Chú ý, nhà vừa mất điện lưới và đang chạy bằng pin lưu trữ. Mọi người vui lòng giảm bớt thiết bị công suất lớn để bảo vệ hệ thống điện ạ.",
        "Thông báo khẩn, nhà mình vừa mất điện lưới và đã chuyển sang dùng pin lưu trữ. Cả nhà tắt bớt thiết bị công suất lớn giúp em để pin dùng được lâu hơn nhé ạ.",
        "Dạ chú ý, khu vực vừa mất điện lưới, hệ thống đang cấp điện từ pin lưu trữ. Mọi người hạn chế bật máy công suất cao giúp em ạ.",
    ],
    "robot_warn_tts": [
        "Robot chuẩn bị dọn nhà sau năm phút nữa! Chú ý mở cửa phòng và dọn đồ gọn gàng nhé ạ.",
        "Dạ cả nhà ơi, năm phút nữa robot sẽ ra dọn dẹp sàn nhà, mọi người mở hé cửa phòng và cất dây sạc gọn giúp em nhé ạ.",
        "Thông báo nhỏ, khoảng năm phút nữa robot hút bụi bắt đầu chạy, cả nhà dọn gọn đồ dưới sàn giúp em nha.",
    ],
    "robot_start_tts": [
        "Robot bắt đầu đi dọn nhà! Chú ý dọn dẹp đồ gọn gàng nhé ạ.",
        "Dạ đến giờ rồi, robot hút bụi đang bắt đầu đi lau dọn nhà mình rồi ạ.",
        "Robot đã xuất phát dọn sàn rồi ạ, cả nhà nhường đường cho em ấy làm việc nhé.",
    ],
    "robot_start_zalo": [
        "Dạ đến giờ dọn nhà, em đã cho robot hút bụi bắt đầu chạy rồi ạ!",
        "Dạ em vừa cho robot hút bụi ra quân dọn dẹp sàn nhà giúp gia đình rồi nhé ạ!",
        "Dạ đúng lịch chiều, robot hút bụi đã bắt đầu đi làm việc rồi ạ!",
    ],
    "robot_done_tts": [
        "Robot đã dọn xong rồi ạ!",
        "Dạ robot hút bụi vừa dọn xong nhà mình và đang về trạm sạc rồi ạ.",
        "Nhà mình đã sạch sẽ, robot vừa hoàn thành xong lượt dọn và quay về dock rồi ạ.",
    ],
    "robot_done_zalo": [
        "Dạ robot hút bụi đã dọn dẹp xong và đang quay về dock sạc rồi ạ!",
        "Dạ nhà mình sạch sẽ rồi, robot hút bụi vừa hoàn tất lượt dọn và đang tự về trạm sạc ạ!",
        "Dạ báo gia đình là robot hút bụi đã hoàn thành nhiệm vụ và đang quay về sạc pin rồi nhé ạ!",
    ],
    "rain_forecast_tts": [
        "Thông báo: khu vực đang có mưa hoặc chuyển mưa, chú ý khi ra ngoài nhớ mang áo mưa và kiểm tra cửa sổ nhé ạ!",
        "Dạ ngoài trời sắp chuyển mưa rồi ạ, cả nhà có việc ra ngoài nhớ mang áo mưa và để ý khép cửa sổ giúp em nhé!",
        "Chú ý thời tiết đang chuyển mưa, mọi người ra đường nhớ mang theo áo mưa và kiểm tra đồ phơi, cửa sổ ạ.",
    ],
    "zalo_test": [
        "Dạ em đã sẵn sàng trông coi ngôi nhà và sẽ báo cáo tự nhiên bằng tiếng Việt mỗi khi có việc cần lưu ý ạ.",
        "Dạ Quản gia AI xin chào gia đình! Em đang túc trực 24/7 theo dõi nhà cửa và sẽ nhắn báo nhẹ nhàng khi có việc cần ạ.",
        "Dạ em đây ạ! Mọi cảm biến và hệ thống trong nhà vẫn đang được em để mắt trông nom cẩn thận cho cả nhà yên tâm ạ.",
    ],
    "tts_test": [
        "Xin chào cả nhà, Quản gia AI đã kết nối loa thành công và sẵn sàng phục vụ gia đình ạ.",
        "Dạ em Quản gia xin chào gia đình mình, loa thông báo đã sẵn sàng hoạt động rồi ạ.",
    ],
}

# Preview samples for the Web UI "Thử tạo câu nói AI" button
PREVIEW_SCENARIOS: dict[str, dict[str, Any]] = {
    "curtain_open": {
        "label": "Mở rèm buổi sáng (08:00)",
        "channel": "zalo",
        "base": "Dạ em vừa mở Rèm phòng Nguyễn rồi ạ.\nLý do: Mở rèm sáng đón ánh sáng tự nhiên (08:00).",
        "required": ["Rèm phòng Nguyễn"],
    },
    "fridge_open": {
        "label": "Nhắc đóng cửa tủ lạnh (Zalo)",
        "channel": "zalo",
        "base": "Dạ cửa tủ lạnh đang mở khoảng 2 phút chưa đóng, gia đình ra khép giúp em kẻo thoát hơi lạnh nhé ạ!",
        "required": ["tủ lạnh", "2"],
    },
    "morning_weather": {
        "label": "Đọc dự báo thời tiết sáng trên loa (nhiệt độ, gió, AQI, cây cối)",
        "channel": "tts",
        "base": "Chào buổi sáng! Dự báo thời tiết hôm nay: nhiệt độ hiện tại 24 phẩy 5 độ xê, thấp nhất 21 độ xê, cao nhất 28 độ xê, độ ẩm 78 phần trăm, Nhiều mây. Gió hướng Đông Bắc, gió nhẹ đến vừa cấp 3, khoảng 15 ki lô mét một giờ. Chất lượng không khí ở mức tốt, chỉ số AQI là 34, bụi mịn PM 2 phẩy 5 là 8. Thời tiết khá dễ chịu, thuận lợi để mở cửa đón gió, phơi đồ và chăm sóc tưới cây ngoài trời ạ. Chúc cả nhà một ngày tốt lành!",
        "required": ["Chào buổi sáng", "24", "78", "34"],
    },
    "appliance_on": {
        "label": "Báo máy bơm nước đã bật",
        "channel": "zalo",
        "base": "Dạ máy bơm nước tầng tum vừa được bật (PV 1.85 kW, pin 82%). Hệ thống an toàn sẽ tự tắt sau 60 phút ạ.",
        "required": ["máy bơm", "60"],
    },
    "solar_summary": {
        "label": "Tổng kết điện mặt trời 17:15",
        "channel": "zalo",
        "base": "Dạ hết giờ nắng, em gửi tổng kết điện mặt trời hôm nay ạ:\n• Mặt trời thu được: 24.60 kWh | Nhà đã dùng: 15.20 kWh.\n• Pin lưu trữ đầu tối: 91% (ổn định). Pin đầy tốt, thoải mái dùng cho buổi tối ạ.",
        "required": ["24.60", "15.20", "91%"],
    },
    "robot_start": {
        "label": "Loa báo robot sắp dọn nhà (TTS)",
        "channel": "tts",
        "base": "Robot chuẩn bị dọn nhà sau năm phút nữa! Chú ý mở cửa phòng và dọn đồ gọn gàng nhé ạ.",
        "required": ["robot"],
    },
    "daily_briefing": {
        "label": "Bản tin Quản gia buổi tối (21:30)",
        "channel": "zalo",
        "base": "Dạ em xin gửi bản tin buổi tối của ngôi nhà ạ:\n• Pin lưu trữ: còn 76% (đang xả).\n• An ninh: Khóa cửa chính đã khóa an toàn; đã đóng kín cả 7 cửa ngoài.\n• Thiết bị đang bật: 2 đèn, 1 quạt, 1 điều hòa.\n• Thành viên ở nhà: Nguyễn, Thư.\nChúc cả nhà buổi tối thật thoải mái và ngủ ngon ạ!",
        "required": ["76%", "2", "1"],
    },
}


class ButlerVoiceEngine:
    """Generates warm, context-aware, non-repetitive Vietnamese butler messages using AI + varied fallbacks."""

    def __init__(
        self,
        ai_brain: Any | None = None,
        context_engine: Any | None = None,
        cfg: dict[str, Any] | None = None,
    ) -> None:
        self._ai_brain = ai_brain
        self._context = context_engine
        self._cfg: dict[str, Any] = dict(cfg or {})
        self.enabled: bool = bool(self._cfg.get("enabled", True))
        self.use_ai_generation: bool = bool(self._cfg.get("use_ai_generation", True))
        self.style: str = self._normalize_style(self._cfg.get("style", "warm_family"))
        self.ai_timeout_sec: float = float(self._cfg.get("ai_timeout_sec", 8.0))
        self.vary_templates: bool = bool(self._cfg.get("vary_templates", True))

        # Per-scenario recent phrasing history for anti-repetition
        self._recent_phrases: dict[str, deque[str]] = {}
        self._last_template_idx: dict[str, int] = {}
        self._stats = {"ai_generated": 0, "template_fallback": 0}

    @staticmethod
    def _normalize_style(raw: Any) -> str:
        s = str(raw or "warm_family").strip().lower()
        return s if s in VOICE_STYLES else "warm_family"

    def reload_config(self, cfg: dict[str, Any] | None) -> None:
        self._cfg = dict(cfg or {})
        self.enabled = bool(self._cfg.get("enabled", True))
        self.use_ai_generation = bool(self._cfg.get("use_ai_generation", True))
        self.style = self._normalize_style(self._cfg.get("style", "warm_family"))
        self.ai_timeout_sec = float(self._cfg.get("ai_timeout_sec", 8.0))
        self.vary_templates = bool(self._cfg.get("vary_templates", True))

    def set_options(self, *, use_ai_generation: bool | None = None, style: str | None = None) -> dict[str, Any]:
        if use_ai_generation is not None:
            self.use_ai_generation = bool(use_ai_generation)
        if style is not None:
            if style not in VOICE_STYLES:
                raise ValueError(f"Phong cách không hợp lệ: {style}. Hợp lệ: {sorted(VOICE_STYLES.keys())}")
            self.style = style
        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "use_ai_generation": self.use_ai_generation,
            "style": self.style,
            "styles": {k: v["label"] for k, v in VOICE_STYLES.items()},
            "ai_timeout_sec": self.ai_timeout_sec,
            "ai_ready": bool(self._ai_brain is not None and getattr(self._ai_brain, "has_healthy_provider", False)),
            "stats": dict(self._stats),
            "preview_scenarios": {k: v["label"] for k, v in PREVIEW_SCENARIOS.items()},
        }

    def pick_local_variant(self, key: str, default: str, **fmt_kwargs: Any) -> str:
        """Pick a non-repeating natural local template variant for a given scenario key."""
        variants = _LOCAL_VARIANTS.get(key)
        if not variants or not self.vary_templates:
            return default
        last_idx = self._last_template_idx.get(key, -1)
        indices = [i for i in range(len(variants)) if i != last_idx] or [0]
        chosen = random.choice(indices)
        self._last_template_idx[key] = chosen
        try:
            return variants[chosen].format(**fmt_kwargs)
        except Exception:
            return default

    @staticmethod
    def _time_of_day_label(hour: int) -> str:
        if 4 <= hour < 7:
            return "sáng sớm"
        if 7 <= hour < 11:
            return "buổi sáng"
        if 11 <= hour < 14:
            return "buổi trưa"
        if 14 <= hour < 18:
            return "buổi chiều"
        if 18 <= hour < 22:
            return "buổi tối"
        return "đêm khuya"

    def _gather_live_context(self, now_dt: datetime.datetime | None = None) -> dict[str, Any]:
        dt = now_dt or datetime.datetime.now()
        ctx_info: dict[str, Any] = {
            "time_of_day": self._time_of_day_label(dt.hour),
            "clock": dt.strftime("%H:%M"),
        }
        if self._context is None:
            return ctx_info
        try:
            snap = self._context.build_snapshot()
            season = (snap.get("season") or {}).get("name")
            if season:
                ctx_info["season"] = season
            weather = (snap.get("climate_details") or {}).get("weather") or {}
            if weather.get("temperature") is not None:
                ctx_info["outdoor_temp_c"] = weather.get("temperature")
            if weather.get("condition"):
                ctx_info["weather"] = weather.get("condition")
            home_members: list[str] = []
            member_records: list[dict[str, str]] = []
            for p in snap.get("presence") or []:
                if not str(p.get("entity_id", "")).startswith("person."):
                    continue
                name = str(p.get("name") or "").strip()
                role = str(p.get("role") or "").strip()
                note = str(p.get("note") or "").strip()
                if name:
                    member_records.append({"name": name, "role": role, "note": note})
                if p.get("state") == "home" and name:
                    meta_parts = [x for x in (role, note) if x]
                    home_members.append(f"{name} ({', '.join(meta_parts)})" if meta_parts else name)
            if home_members:
                ctx_info["members_home"] = "; ".join(home_members)
            if member_records:
                ctx_info["member_records"] = member_records
        except Exception:
            pass
        return ctx_info

    @staticmethod
    def _sanitize_output(raw: str, channel: str) -> str:
        text = (raw or "").strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if len(lines) >= 2 and lines[-1].strip().startswith("```"):
                text = "\n".join(lines[1:-1]).strip()
        # Strip wrapping quotation marks emitted by some LLMs
        if len(text) >= 2 and ((text[0] == '"' and text[-1] == '"') or (text[0] == "'" and text[-1] == "'")):
            text = text[1:-1].strip()
        # Strip accidental prefixes like "Tin nhắn:" or "Quản gia:"
        text = re.sub(r"^(?:tin nhắn|nội dung|quản gia|trả lời)\s*:\s*", "", text, flags=re.IGNORECASE).strip()

        if channel == "tts":
            # Remove trailing Zalo clock footer if present (e.g. "🕒 08:00 26/12")
            text = re.sub(r"\n?🕒\s*\d{1,2}:\d{2}(?:\s+\d{1,2}/\d{1,2})?\s*$", "", text).strip()
            # Convert technical units & decimals into natural spoken Vietnamese for Google Home TTS
            text = re.sub(r"(\d+)\.(\d+)", r"\1 phẩy \2", text)
            text = re.sub(r"\s*kWh\b", " ki lô oát giờ", text, flags=re.IGNORECASE)
            text = re.sub(r"\s*kW\b", " ki lô oát", text, flags=re.IGNORECASE)
            text = re.sub(r"(\d)\s*W\b", r"\1 oát", text)
            text = re.sub(r"\s*°C\b", " độ xê", text, flags=re.IGNORECASE)
            text = re.sub(r"\s*%", " phần trăm", text)
            text = re.sub(r"\bPV\b", "điện mặt trời", text)
            # Strip emojis, markdown & bullet glyphs so Google Home TTS speaks smoothly
            text = re.sub(r"[*_`#~•▪●◆▶►➤→←—–|()]", " ", text)
            text = re.sub(
                r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]+",
                "",
                text,
            )
            text = re.sub(r"\s*\n+\s*", ". ", text)
            text = re.sub(r"\.\s*\.", ".", text)
            text = re.sub(r"\s{2,}", " ", text).strip()
        return text

    @staticmethod
    def _extract_key_numbers(text: str) -> list[str]:
        """Extract key measurement values with units (e.g. '18.50 kWh', '91%', '26.5°C') so AI never drops facts."""
        return re.findall(r"\b\d+(?:[.,]\d+)?\s?(?:%|°C|kWh|kW|W)", text)

    @staticmethod
    def _has_wrong_member_title(candidate: str, member_records: list[dict[str, str]] | None) -> bool:
        """Detect inverted Vietnamese gender/kinship titles (e.g. calling 'Mẹ Thuận' 'anh Thuận')."""
        if not candidate or not member_records:
            return False
        for rec in member_records:
            name = (rec.get("name") or "").strip()
            if not name:
                continue
            parts = [w for w in re.split(r"\s+", name) if w]
            given = parts[-1] if parts else ""
            if len(given) < 2 or not given.isalpha():
                continue
            info_text = f"{name} {rec.get('role', '')} {rec.get('note', '')}"
            is_female = bool(_FEMALE_ROLE_RE.search(info_text))
            is_male = bool(_MALE_ROLE_RE.search(info_text))
            if is_female and not is_male:
                if re.search(rf"\b(?:anh|ông|chú|cậu|bố|ba|cha)\s+{re.escape(given)}\b", candidate, re.IGNORECASE):
                    return True
            elif is_male and not is_female:
                if re.search(rf"\b(?:chị|cô|mẹ|má|bà|dì|mợ|thím)\s+{re.escape(given)}\b", candidate, re.IGNORECASE):
                    return True
        return False

    def _validate_candidate(
        self,
        candidate: str,
        base_message: str,
        channel: str,
        required_substrings: list[str] | None = None,
        member_records: list[dict[str, str]] | None = None,
    ) -> bool:
        if not candidate or len(candidate) < 12:
            return False
        max_len = min(680, max(420, int(len(base_message) * 1.45) + 80)) if channel == "tts" else max(700, len(base_message) * 2 + 120)
        if len(candidate) > max_len:
            return False
        if _ENTITY_ID_RE.search(candidate):
            return False
        if _FOREIGN_SCRIPT_RE.search(candidate):
            return False
        if len(candidate) >= 15 and not _VIETNAMESE_DIACRITIC_RE.search(candidate):
            return False
        if self._has_wrong_member_title(candidate, member_records):
            return False
        cand_lower = candidate.lower()
        for req in required_substrings or []:
            req_s = str(req or "").strip()
            if req_s and req_s.lower() not in cand_lower:
                return False
        # Verify that significant numbers in base_message aren't hallucinated away (for Zalo data reports)
        if channel == "zalo":
            for num in self._extract_key_numbers(base_message):
                pure_num = re.match(r"\d+(?:[.,]\d+)?", num)
                if pure_num and pure_num.group(0) not in candidate:
                    return False
        return True

    def _remember(self, scenario: str, phrase: str) -> None:
        buf = self._recent_phrases.setdefault(scenario, deque(maxlen=5))
        buf.append(phrase)

    async def compose(
        self,
        *,
        scenario: str,
        base_message: str,
        channel: str = "zalo",
        required_substrings: list[str] | None = None,
        now_dt: datetime.datetime | None = None,
        force_ai: bool = False,
        target_person: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Rewrite base_message into fresh, natural, context-aware Vietnamese via AI, with fast safe fallback."""
        base = (base_message or "").strip()
        if not base or not self.enabled:
            return base, {"source": "base", "model": None}

        can_call_ai = (
            self.use_ai_generation
            and self._ai_brain is not None
            and hasattr(self._ai_brain, "generate_text")
            and (force_ai or getattr(self._ai_brain, "has_healthy_provider", False))
        )
        if not can_call_ai:
            self._stats["template_fallback"] += 1
            fallback_out = self._sanitize_output(base, channel) if channel == "tts" else base
            self._remember(scenario, fallback_out)
            return fallback_out, {"source": "template", "model": None}

        style_prompt = VOICE_STYLES.get(self.style, VOICE_STYLES["warm_family"])["prompt"]
        ctx = self._gather_live_context(now_dt)
        recent = list(self._recent_phrases.get(scenario, ()))[-3:]

        if channel == "tts":
            sentence_guide = "2-4 câu trôi chảy như bản tin dự báo thời tiết" if scenario == "morning_weather" else "1-2 câu trôi chảy"
            channel_rule = (
                "KÊNH PHÁT: Loa thông minh Google Home (đọc thành tiếng bằng giọng Việt). "
                f"Viết {sentence_guide}, dễ nghe khi đọc to; KHÔNG dùng emoji, KHÔNG dùng gạch đầu dòng hay ký hiệu đặc biệt (*, #, •); "
                "giữ nguyên cách đọc chữ tiếng Việt cho đơn vị (ví dụ 'độ xê', 'phần trăm', 'ki lô mét một giờ')."
            )
        else:
            channel_rule = (
                "KÊNH PHÁT: Tin nhắn Zalo cho gia đình. "
                "Viết tự nhiên, đa dạng câu mở đầu/kết thúc theo khung giờ và ngữ cảnh; "
                "nếu bản gốc là bản tin nhiều mục (có dấu '•'), hãy giữ bố cục gọn gàng dễ đọc nhưng làm lời chào mở đầu và lời chúc cuối tự nhiên, sinh động hơn."
            )

        sys_prompt = (
            f"{style_prompt} {channel_rule} "
            "QUY TẮC BẮT BUỘC: "
            "1) Giữ chính xác 100% mọi con số (%, kWh, kW, W, °C, phút, giờ) và tên riêng (tên cửa, tên phòng, tên thiết bị, tên thành viên, tên ngày lễ). "
            "2) KHÔNG thêm thông tin bịa đặt, KHÔNG viết mã kỹ thuật (light.*, sensor.*, cover.*). "
            "3) BẮT BUỘC viết 100% bằng tiếng Việt (chữ Quốc ngữ), TUYỆT ĐỐI KHÔNG trộn chữ Trung Quốc (Hán tự) hay ký tự ngoại ngữ nào. "
            "4) XƯNG HÔ THÀNH VIÊN: Ưu tiên gọi chung 'cả nhà' hoặc 'gia đình'. Nếu nhắc tên riêng thành viên đang ở nhà, "
            "BẮT BUỘC tuân theo đúng danh xưng và vai vế trong ngữ cảnh (ví dụ 'Mẹ Thuận (Mẹ chủ nhà)' thì gọi 'Mẹ Thuận' / 'Cô Thuận' / 'Bác Thuận', "
            "'Chị Uyên' thì gọi 'Chị Uyên'); TUYỆT ĐỐI KHÔNG tự đoán giới tính hay gọi sai vai vế (không bao giờ gọi 'anh' với người có vai vế Mẹ/Bà/Cô/Chị/Vợ). "
            "5) Chỉ trả về DUY NHẤT nội dung câu nói/tin nhắn tiếng Việt hoàn chỉnh, không giải thích, không đặt trong dấu ngoặc kép."
        )

        ctx_parts = [f"Thời điểm: {ctx['time_of_day']} ({ctx['clock']})"]
        if ctx.get("season"):
            ctx_parts.append(f"Mùa: {ctx['season']}")
        if ctx.get("outdoor_temp_c") is not None:
            ctx_parts.append(f"Ngoài trời: {ctx['outdoor_temp_c']}°C ({ctx.get('weather', '')})")
        if ctx.get("members_home"):
            ctx_parts.append(f"Đang ở nhà: {ctx['members_home']}")
        if target_person:
            ctx_parts.append(
                f"Người nhận nhắc nhở: {target_person} (CHỈ nhắc đúng người này, tuyệt đối không đổi sang thành viên khác)"
            )

        recent_block = ""
        if recent:
            recent_lines = "\n".join(f"- {r[:160]}" for r in recent)
            recent_block = (
                "\nCác cách diễn đạt gần đây (HÃY VIẾT KHÁC ĐI, sáng tạo lời mở đầu và cách nói mới để tránh lặp khuôn):\n"
                f"{recent_lines}\n"
            )

        req_block = ""
        if required_substrings:
            req_block = f"\nBắt buộc giữ nguyên các cụm từ/số sau: {', '.join(required_substrings)}\n"

        user_prompt = (
            f"Ngữ cảnh nhà hiện tại: {' | '.join(ctx_parts)}\n"
            f"Tình huống: {scenario}\n"
            f"{req_block}"
            f"{recent_block}"
            f"Nội dung gốc cần truyền đạt:\n{base}\n\n"
            "Hãy viết lại thật tự nhiên, sinh động bằng tiếng Việt:"
        )

        try:
            raw_text, model_used = await self._ai_brain.generate_text(
                sys_prompt,
                user_prompt,
                temperature=0.78,
                max_tokens=320 if channel == "zalo" else (280 if scenario == "morning_weather" else 180),
                timeout_sec=self.ai_timeout_sec,
            )
            cleaned = self._sanitize_output(raw_text, channel)
            if self._validate_candidate(
                cleaned,
                base,
                channel,
                required_substrings,
                member_records=ctx.get("member_records"),
            ):
                self._stats["ai_generated"] += 1
                self._remember(scenario, cleaned)
                return cleaned, {"source": "ai", "model": model_used}
            logger.debug("AI voice output rejected by fact validator for %s; falling back to template.", scenario)
        except Exception as exc:
            logger.debug("AI voice generation failed for %s (%s); falling back to template.", scenario, exc)

        self._stats["template_fallback"] += 1
        fallback_out = self._sanitize_output(base, channel) if channel == "tts" else base
        self._remember(scenario, fallback_out)
        return fallback_out, {"source": "template", "model": None}
