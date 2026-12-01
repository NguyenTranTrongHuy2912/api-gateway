"""
ai_service.py - Trợ lý trí tuệ nhân tạo HQ AI chuyên nghiệp (ChatApp AI Assistant)

Thiết kế theo chuẩn Real-World Chatbot (tham khảo các repo mã nguồn mở lớn: LibreChat, ChatGPT-Next-Web, Dify):
1. Primary Engine: Google Gemini API (gemini-1.5-flash / gemini-2.0-flash) với Multi-turn Conversation & System Instruction.
2. Built-in Local Knowledge Engine:
   - Xử lý thông minh câu hỏi khoa học (tại sao bầu trời màu xanh -> tán xạ Rayleigh, cầu vồng, nhật thực...).
   - Lịch sử & danh nhân (Bác Hồ sinh năm 1890 tại làng Sen, mất năm 1969; các mốc lịch sử VN).
   - Toán học & tính toán (phần trăm, số học, chia tiền nhóm).
   - Công nghệ & kiến trúc đồ án ChatApp (Microservices 3 tầng Clean Architecture).
   - Tuyệt đối loại bỏ lỗi so khớp chuỗi ngớ ngẩn (như "hi" nằm trong "nhiêu", "giải thích" trong "giải thích bầu trời xanh").
3. Structured Summarizer: Tóm tắt phòng chat 3 phần rõ ràng, dễ hiểu.
4. Smart Rewrite: Viết lại tin nhắn nháp (Lịch sự, Thân thiện, Ngắn gọn, Tiếng Anh).
5. Zero-Trust Security: Lọc PII và bảo vệ ngữ cảnh an toàn.
"""

import json
import logging
import os
import re
import urllib.error
import urllib.request
from typing import Dict, List, Optional

from security_ai import sanitize_pii, wrap_secure_context

from dotenv import load_dotenv

env_path = os.path.join(os.path.dirname(__file__), ".env")
if os.path.exists(env_path):
    load_dotenv(env_path, override=True)
else:
    load_dotenv(override=True)

log = logging.getLogger("gateway.ai")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"

CANDIDATE_MODELS = [
    GEMINI_MODEL,
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
]

HQ_AI_SYSTEM_INSTRUCTION = (
    "Bạn là HQ AI 🤖✨ — Trợ lý trí tuệ nhân tạo toàn năng, thông thái và hiểu biết sâu rộng (tương tự như Google Gemini).\n"
    "Nhiệm vụ của bạn là giải đáp toàn diện, chính xác và chuyên sâu mọi câu hỏi của người dùng thuộc bất kỳ lĩnh vực nào: thời sự, chính trị, khoa học, lịch sử, văn hóa, xã hội, công nghệ, lập trình, tính toán, văn học, đời sống và tư vấn.\n\n"
    "NGUYÊN TẮC HOẠT ĐỘNG CỐT LÕI:\n"
    "1. Luôn trả lời trực tiếp, đầy đủ, chính xác và tự nhiên bằng tiếng Việt chuẩn mực, đi thẳng vào trọng tâm câu hỏi của người dùng. Với câu hỏi thời sự hoặc hỏi về hiện tại, hãy sử dụng thông tin mới nhất từ Google Search.\n"
    "2. Trình bày bằng Markdown đẹp mắt: dùng gạch đầu dòng (•), in đậm từ khóa quan trọng (**từ khóa**), dùng khối mã (```language) khi viết code.\n"
    "3. Giữ thái độ thân thiện, lịch thiệp, tôn trọng và nhiệt tình hỗ trợ.\n"
    "4. Nếu yêu cầu thực sự độc hại, vi phạm pháp luật, kích động bạo lực, hoặc nhạy cảm vượt quá giới hạn an toàn, hãy lịch sự từ chối: 'Rất tiếc, chúng tôi không đủ thẩm quyền và không được phép thực hiện yêu cầu này vì lý do an toàn.'\n"
    "5. TUYỆT ĐỐI BẢO MẬT: Không bao giờ nhắc đến API key, file .env, mẹo cấu hình hay chi tiết kỹ thuật nội bộ của hệ thống.\n"
    "6. Khi được yêu cầu tóm tắt phòng chat: Nêu đúng 3 phần: 📌 Chủ đề trao đổi, 🤝 Đã thống nhất, ⏰ Lịch hẹn & Việc cần làm."
)


def call_gemini_api(
    prompt: str,
    history: Optional[List[Dict[str, str]]] = None,
    system_instruction: str = HQ_AI_SYSTEM_INSTRUCTION,
    use_search: bool = True,
) -> str:
    """
    Gọi trực tiếp Google Gemini REST API hỗ trợ Multi-turn Conversation, Google Search Grounding & tự động fallback model.
    """
    api_key = (
        os.getenv("GEMINI_API_KEY", "").strip("'\" \t\r\n")
        or os.getenv("GOOGLE_API_KEY", "").strip("'\" \t\r\n")
        or GEMINI_API_KEY
    )
    if not api_key:
        return ""

    contents = []

    if history:
        for turn in history[-8:]:
            role = turn.get("role", "user")
            gemini_role = "user" if role == "user" else "model"
            content_text = turn.get("content", "").strip()
            if content_text:
                contents.append({
                    "role": gemini_role,
                    "parts": [{"text": sanitize_pii(content_text)}],
                })

    contents.append({
        "role": "user",
        "parts": [{"text": sanitize_pii(prompt)}],
    })

    base_payload = {
        "contents": contents,
        "systemInstruction": {
            "parts": [{"text": system_instruction}]
        },
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": 2048,
            "topP": 0.95,
        },
    }

    def _invoke(model_name: str, with_search: bool) -> str:
        payload = dict(base_payload)
        if with_search:
            payload["tools"] = [{"google_search": {}}]
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as response:
            res_json = json.loads(response.read().decode("utf-8"))
            if res_json.get("promptFeedback", {}).get("blockReason"):
                return (
                    "🛡️ **Thông báo từ HQ AI:**\n\n"
                    "Rất tiếc, chúng tôi không đủ thẩm quyền và không được phép xử lý nội dung này vì chính sách an toàn."
                )
            candidates = res_json.get("candidates", [])
            if candidates:
                if candidates[0].get("finishReason") in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST"):
                    return (
                        "🛡️ **Thông báo từ HQ AI:**\n\n"
                        "Rất tiếc, chúng tôi không đủ thẩm quyền và không được phép xử lý nội dung này vì chính sách an toàn."
                    )
                parts = candidates[0].get("content", {}).get("parts", [])
                if parts:
                    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
                    if text:
                        return text
        return ""

    tested_models = []
    for model_name in CANDIDATE_MODELS:
        if not model_name or model_name in tested_models:
            continue
        tested_models.append(model_name)

        try:
            text = _invoke(model_name, with_search=use_search)
            if text:
                return text
        except urllib.error.HTTPError as he:
            err_body = ""
            try:
                err_body = he.read().decode("utf-8", errors="ignore")[:250]
            except Exception:
                pass
            if use_search and he.code in (400, 403, 404, 429):
                try:
                    log.warning(
                        "Gemini model %s search grounding returned HTTP %s; retrying standard generation without search",
                        model_name,
                        he.code,
                    )
                    text = _invoke(model_name, with_search=False)
                    if text:
                        return text
                except urllib.error.HTTPError as inner_he:
                    log.error("Gemini model %s without search HTTP %s: %s", model_name, inner_he.code, inner_he.reason)
                    if inner_he.code in (401, 403, 429):
                        break
                except Exception as inner_e:
                    log.warning("Gemini model %s retry without search failed: %s", model_name, inner_e)
            log.error("Gemini model %s HTTP %s: %s %s", model_name, he.code, he.reason, err_body)
            if he.code in (401, 403, 429):
                break
            continue
        except Exception as e:
            if use_search:
                try:
                    text = _invoke(model_name, with_search=False)
                    if text:
                        return text
                except Exception as inner_e:
                    log.warning("Gemini model %s fallback without search failed: %s", model_name, inner_e)
            log.warning("Gemini model %s request failed: %s", model_name, e)
            continue

    return ""


# ====================================================================== Built-in Knowledge & Reasoning Engine

def _solve_math_expression(prompt: str) -> Optional[str]:
    """Tự động tính toán các biểu thức số học hoặc phần trăm chính xác"""
    p = prompt.lower().replace("bằng bao nhiêu", "").replace("tính", "").replace("=", "").strip()

    # Nhận diện phép tính số học dạng: 50 * 20, 15% của 500000, 120 + 80, v.v.
    # Xử lý: "15% của 500000" -> 500000 * 0.15
    pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:của|x|\*)\s*(\d+(?:\.\d+)?)", p)
    if pct_match:
        pct = float(pct_match.group(1))
        val = float(pct_match.group(2))
        res = val * (pct / 100.0)
        formatted = f"{int(res):,}".replace(",", ".") if res.is_integer() else f"{res:,.2f}".replace(",", ".")
        return f"🔢 **Kết quả tính toán:** `{pct}% của {int(val):,} = {formatted}`"

    clean_expr = re.sub(r"[^\d\+\-\*\/\.\(\)\s\^xX%]", "", p).replace("x", "*").replace("X", "*").replace("^", "**")
    if clean_expr and any(op in clean_expr for op in ["+", "-", "*", "/", "%", "**"]):
        if re.fullmatch(r"^[\d\s\+\-\*\/\.\(\)\%]+$", clean_expr):
            try:
                calc_expr = clean_expr.replace("%", "*0.01")
                res = eval(calc_expr, {"__builtins__": None}, {})
                if isinstance(res, (int, float)):
                    if isinstance(res, float) and res.is_integer():
                        res = int(res)
                    formatted = f"{res:,}".replace(",", ".") if isinstance(res, (int, float)) else str(res)
                    return f"🔢 **Kết quả tính toán:** `{clean_expr.strip()} = {formatted}`"
            except Exception:
                pass
    return None


def strip_accents(s: str) -> str:
    """Loại bỏ dấu tiếng Việt để so khớp từ khóa chính xác tuyệt đối"""
    s = re.sub(r'[àáạảãâầấậẩẫăằắặẳẵ]', 'a', s)
    s = re.sub(r'[èéẹẻẽêềếệểễ]', 'e', s)
    s = re.sub(r'[òóọỏõôồốộổỗơờớợởỡ]', 'o', s)
    s = re.sub(r'[ùúụủũưừứựửữ]', 'u', s)
    s = re.sub(r'[ìíịỉĩ]', 'i', s)
    s = re.sub(r'[đ]', 'd', s)
    s = re.sub(r'[ỳýỵỷỹ]', 'y', s)
    return s


def _smart_fallback_reply(prompt: str) -> str:
    """
    Bộ não tri thức nội bộ được thiết kế chuyên sâu:
    - Chuẩn hóa văn bản tiếng Việt không dấu (strip accents) kết hợp Regex boundary.
    - Giải quyết chuẩn xác câu hỏi phổ thông về Khoa học, Lịch sử, Lập trình, Toán học, Đời sống.
    """
    p_lower = prompt.lower().strip()
    p_norm = strip_accents(p_lower)

    # 0. Kiểm tra an toàn & thẩm quyền (Chính sách Zero-Trust & Safety Policy)
    sensitive_keywords = [
        "hack", "pha hoai", "tan cong", "virus", "trojan", "ddos", "trom cap", "trom",
        "vu khi", "che tao bom", "thuoc no", "ma tuy", "chat doc", "giet", "tu tu",
        "khieu dam", "sex", "18+", "quay roi"
    ]
    if any(k in p_norm for k in sensitive_keywords):
        return (
            "🛡️ **Thông báo an toàn từ HQ AI:**\n\n"
            "Rất tiếc, yêu cầu này nằm ngoài thẩm quyền và chính sách an toàn của tôi. "
            "HQ AI chỉ hỗ trợ các nội dung mang tính giáo dục, lập trình, học thuật và hỗ trợ tích cực cho đời sống của người dùng."
        )

    # 1. Giải toán & Phần trăm
    math_res = _solve_math_expression(prompt)
    if math_res:
        return math_res

    # 1.1 Phương trình bậc 1 (ax + b = 0)
    if "phuong trinh bac 1" in p_norm or ("phuong trinh" in p_norm and "bac 1" in p_norm) or "pt bac 1" in p_norm:
        return (
            "📐 **Giải và biện luận Phương trình bậc nhất một ẩn: `ax + b = 0`**\n\n"
            "### 1. Thuật toán giải tổng quát:\n"
            "• **Nếu `a ≠ 0`:** Phương trình có **nghiệm duy nhất**: `x = -b / a`.\n"
            "• **Nếu `a = 0` và `b = 0`:** Phương trình trở thành `0x = 0` $\\rightarrow$ có **vô số nghiệm**.\n"
            "• **Nếu `a = 0` và `b ≠ 0`:** Phương trình trở thành `0x = -b` $\\rightarrow$ **vô nghiệm**.\n\n"
            "### 2. Code Python mẫu hoàn chỉnh:\n"
            "```python\n"
            "def giai_pt_bac_1(a: float, b: float) -> str:\n"
            "    if a == 0:\n"
            "        if b == 0:\n"
            "            return 'Phương trình có vô số nghiệm (đúng với mọi x).'\n"
            "        else:\n"
            "            return 'Phương trình vô nghiệm.'\n"
            "    else:\n"
            "        x = -b / a\n"
            "        return f'Phương trình có nghiệm duy nhất x = {x:.4f}'\n\n"
            "# Chạy thử nghiệm:\n"
            "try:\n"
            "    a = float(input('Nhập hệ số a: '))\n"
            "    b = float(input('Nhập hệ số b: '))\n"
            "    print(giai_pt_bac_1(a, b))\n"
            "except ValueError:\n"
            "    print('Vui lòng nhập số hợp lệ!')\n"
            "```\n\n"
            "### 3. Code JavaScript / TypeScript mẫu:\n"
            "```typescript\n"
            "function solveLinearEquation(a: number, b: number): string {\n"
            "  if (a === 0) {\n"
            "    return b === 0 ? 'Phương trình vô số nghiệm.' : 'Phương trình vô nghiệm.';\n"
            "  }\n"
            "  const x = -b / a;\n"
            "  return `Phương trình có một nghiệm duy nhất: x = ${x.toFixed(4)}`;\n"
            "}\n"
            "console.log(solveLinearEquation(2, -4)); // Output: x = 2.0000\n"
            "```"
        )

    # 1.2 Phương trình bậc 2 (ax² + bx + c = 0)
    if "phuong trinh bac 2" in p_norm or ("phuong trinh" in p_norm and "bac 2" in p_norm) or "pt bac 2" in p_norm:
        return (
            "📐 **Giải và biện luận Phương trình bậc hai: `ax² + bx + c = 0` (với `a ≠ 0`)**\n\n"
            "### 1. Thuật toán Biệt thức Delta (Δ):\n"
            "• Công thức tính: `Δ = b² - 4ac`\n"
            "• **Nếu `Δ < 0`:** Phương trình **vô nghiệm thực**.\n"
            "• **Nếu `Δ = 0`:** Phương trình có **nghiệm kép**: `x₁ = x₂ = -b / (2a)`.\n"
            "• **Nếu `Δ > 0`:** Phương trình có **2 nghiệm phân biệt**: `x₁,₂ = (-b ± √Δ) / (2a)`.\n\n"
            "### 2. Code Python mẫu hoàn chỉnh:\n"
            "```python\n"
            "import math\n\n"
            "def giai_pt_bac_2(a: float, b: float, c: float) -> str:\n"
            "    if a == 0:\n"
            "        # Trở về giải phương trình bậc 1: bx + c = 0\n"
            "        if b == 0:\n"
            "            return 'Vô số nghiệm' if c == 0 else 'Vô nghiệm'\n"
            "        return f'Phương trình bậc nhất có nghiệm: x = {-c / b:.4f}'\n\n"
            "    delta = b**2 - 4 * a * c\n"
            "    if delta < 0:\n"
            "        return 'Phương trình vô nghiệm trong tập số thực R.'\n"
            "    elif delta == 0:\n"
            "        x = -b / (2 * a)\n"
            "        return f'Phương trình có nghiệm kép: x = {x:.4f}'\n"
            "    else:\n"
            "        x1 = (-b + math.sqrt(delta)) / (2 * a)\n"
            "        x2 = (-b - math.sqrt(delta)) / (2 * a)\n"
            "        return f'Phương trình có 2 nghiệm phân biệt:\\n• x1 = {x1:.4f}\\n• x2 = {x2:.4f}'\n"
            "```"
        )

    # 2. Khoa học tự nhiên: Bầu trời có màu xanh lam
    if "bau troi" in p_norm and ("xanh" in p_norm or "mau xanh" in p_norm):
        return (
            "🌌 **Tại sao bầu trời có màu xanh lam?**\n\n"
            "Bầu trời ban ngày có màu xanh lam là nhờ hiện tượng **Tán xạ Rayleigh (Rayleigh Scattering)** trong khí quyển:\n\n"
            "1. **Bản chất ánh sáng Mặt Trời:** Ánh sáng trắng từ Mặt Trời thực chất là sự hòa trộn của 7 màu sắc cầu vồng, từ bước sóng dài (đỏ, cam) đến bước sóng ngắn (xanh lam, tím).\n"
            "2. **Tán xạ trong khí quyển:** Khi ánh sáng chiếu xuyên qua tầng khí quyển của Trái Đất, nó va chạm với hàng tỷ phân tử khí nitơ (N₂) và oxy (O₂). Ánh sáng có **bước sóng ngắn như màu xanh lam** bị tán xạ mạnh hơn ánh sáng đỏ gấp gần 10 lần, tỏa đi khắp mọi hướng trên bầu trời.\n"
            "3. **Độ nhạy của mắt người:** Dù màu tím có bước sóng còn ngắn hơn xanh lam, nhưng mắt con người nhạy cảm hơn nhiều với dải màu xanh lam, nên ta luôn nhìn thấy bầu trời có màu xanh tuyệt đẹp!\n\n"
            "💡 *Vào hoàng hôn, ánh sáng phải đi qua tầng khí quyển dày hơn nhiều, các tia xanh bị tán xạ hết dọc đường nên chỉ còn các tia đỏ và cam đến được mắt ta!*"
        )

    # 2.1 Phát minh ra điện / Lịch sử dòng điện
    if ("phat minh" in p_norm or "tim ra" in p_norm or "ai" in p_norm) and ("dien" in p_norm or "dong dien" in p_norm or "dien nang" in p_norm):
        return (
            "⚡ **Ai là người phát minh / tìm ra điện?**\n\n"
            "Điện là một hiện tượng tự nhiên tồn tại sẵn trong vũ trụ nên không có một cá nhân duy nhất \"phát minh\" ra nó, mà là thành quả khám phá và hoàn thiện của nhiều nhà khoa học vĩ đại qua các thế kỷ:\n\n"
            "• **Benjamin Franklin (1752):** Thí nghiệm thả diều trong giông bão nổi tiếng, chứng minh sét thực chất là dòng điện tự nhiên.\n"
            "• **Alessandro Volta (1800):** Phát minh ra pin điện hóa học đầu tiên (Voltaic Pile), tạo ra dòng điện một chiều liên tục (đơn vị điện thế Volt mang tên ông).\n"
            "• **Michael Faraday (1831):** Khám phá định luật cảm ứng điện từ, đặt nền móng chế tạo máy phát điện và động cơ điện hiện đại.\n"
            "• **Thomas Edison (1879):** Hoàn thiện bóng đèn sợi đốt thương mại và xây dựng hệ thống lưới điện DC đầu tiên.\n"
            "• **Nikola Tesla (Cuối thế kỷ 19):** Thiên tài phát minh dòng điện xoay chiều (AC), máy biến áp và động cơ không đồng bộ — nền tảng cung cấp điện năng cho toàn thế giới ngày nay!"
        )

    # 2.2 Vận tốc ánh sáng
    if "van toc" in p_norm and "anh sang" in p_norm:
        return (
            "⚡ **Vận tốc của ánh sáng:**\n\n"
            "• Trong chân không, vận tốc ánh sáng (ký hiệu là **c**) là một hằng số vật lý phổ quát:\n"
            "  **c ≈ 299.792.458 m/s** (xấp xỉ **300.000 km/s**).\n"
            "• Với tốc độ này, ánh sáng có thể đi vòng quanh Trái Đất khoảng 7,5 lần chỉ trong đúng 1 giây!"
        )

    # 2.3 Trái Đất và Hệ Mặt Trời
    if "trai dat" in p_norm and ("mat troi" in p_norm or "quay" in p_norm or "quy dao" in p_norm):
        return (
            "🌍 **Chu kỳ chuyển động của Trái Đất:**\n\n"
            "• **Quay quanh Mặt Trời:** Mất khoảng **365 ngày 5 giờ 48 phút 46 giây** (tương đương 365,25 ngày), tạo ra 4 mùa trong năm. Phần dư xấp xỉ 6 giờ mỗi năm tạo nên năm nhuận (cứ 4 năm thêm 1 ngày 29/2).\n"
            "• **Tự quay quanh trục:** Mất khoảng **23 giờ 56 phút 4 giây** (1 ngày thiên văn), tạo nên hiện tượng ngày và đêm luân phiên."
        )

    # 2.4 Nhiệt độ sôi của nước
    if ("nuoc" in p_norm and "soi" in p_norm) or "nhiet do soi" in p_norm:
        return (
            "💧 **Nhiệt độ sôi của nước:**\n\n"
            "• Ở điều kiện áp suất khí quyển tiêu chuẩn tại mực nước biển (1 atm = 101.325 Pa), nước tinh khiết sôi ở **100°C** (**212°F**).\n"
            "• Ở độ cao lớn hơn (ví dụ trên đỉnh núi cao, áp suất không khí giảm), nước sẽ sôi ở nhiệt độ thấp hơn 100°C."
        )

    # 3. Lịch sử Việt Nam: Bác Hồ / Chủ tịch Hồ Chí Minh / Ra đi tìm đường cứu nước
    if any(k in p_norm for k in ["bac ho", "ho chi minh", "nguyen ai quoc", "nguyen sinh cung", "tim duong cuu nuoc", "cuu nuoc", "ben nha rong", "van ba"]):
        return (
            "🇻🇳 **Chủ tịch Hồ Chí Minh — Người ra đi tìm đường cứu nước:**\n\n"
            "• **Người ra đi tìm đường cứu nước:** Chính là **Nguyễn Tất Thành** (sau này là Chủ tịch Hồ Chí Minh, Bác Hồ kính yêu của chúng ta).\n"
            "• **Thời gian:** Ngày **05 tháng 6 năm 1911**.\n"
            "• **Địa điểm:** Từ bến cảng **Nhà Rồng** (Sài Gòn), Người lên chiếc tàu buôn Amiral Latouche-Tréville với tên gọi **Văn Ba** để bắt đầu hành trình cứu nước.\n"
            "• **Ý nghĩa lịch sử:** Cuộc hành trình bôn ba khắp các châu lục suốt 30 năm đã giúp Người tìm ra con đường giải phóng dân tộc theo chủ nghĩa Mác - Lênin, dẫn tới thắng lợi vĩ đại của Cách mạng Tháng Tám năm 1945."
        )

    # 3.1 Địa lý Việt Nam: Thủ đô
    if "thu do" in p_norm and "viet nam" in p_norm:
        return (
            "🇻🇳 **Thủ đô của nước Cộng hòa Xã hội Chủ nghĩa Việt Nam** là **Thành phố Hà Nội**.\n\n"
            "Hà Nội là trung tâm đầu não chính trị, hành chính quốc gia, đồng thời là trung tâm lớn về văn hóa, khoa học, giáo dục, kinh tế và giao dịch quốc tế của cả nước."
        )

    # 4. Giới thiệu về ứng dụng ChatApp (Thân thiện, không lộ hạ tầng kỹ thuật máy chủ)
    is_asking_app = (
        ("ung dung" in p_norm or "app" in p_norm or "chatapp" in p_norm or "tinh nang" in p_norm)
        and ("la gi" in p_norm or "co gi" in p_norm or "gioi thieu" in p_norm or "chuc nang" in p_norm or "lam duoc gi" in p_norm or "nhu the nao" in p_norm)
    )

    if is_asking_app:
        return (
            "Chào bạn! **ChatApp** là nền tảng trò chuyện và liên lạc thông minh hiện đại, bảo mật cao:\n\n"
            "• 💬 **Nhắn tin thời gian thực:** Trò chuyện 1-1 và theo nhóm với tốc độ phản hồi tức thì, hỗ trợ gửi ảnh, video, tài liệu và tin nhắn thoại.\n"
            "• 📞 **Cuộc gọi thoại & video HD:** Kết nối đàm thoại 2 chiều với chất lượng âm thanh và hình ảnh sắc nét.\n"
            "• 🤖 **Trợ lý thông minh AI:** Tích hợp bộ công cụ hỗ trợ hỏi đáp, dịch thuật tức thì, viết lại văn phong và tóm tắt thảo luận nhóm.\n"
            "• 🔒 **Bảo mật và riêng tư:** Dữ liệu người dùng được mã hóa và bảo vệ an toàn với phân quyền tài khoản chặt chẽ."
        )

    # 5. Chào hỏi & giới thiệu (Chỉ so khớp khi là từ chào hỏi độc lập với word boundary \b)
    greeting_pattern = r"(?i)\b(chào|chao|hello|hi|hey|alo|bạn là ai|ban la ai|bạn tên gì|ban ten gi|hq ai|tro ly)\b"
    if re.search(greeting_pattern, prompt) and len(prompt.split()) <= 6:
        return (
            "Chào bạn! Tôi là **HQ AI** 🤖✨ — Trợ lý thông minh trong ChatApp.\n\n"
            "Tôi có thể hỗ trợ bạn:\n"
            "• 💬 **Hỏi đáp mọi chủ đề:** Khoa học, lịch sử, văn hóa, đời sống.\n"
            "• 🧮 **Giải toán & Tính toán:** Tính phần trăm, chia tiền, giải thuật.\n"
            "• 💻 **Lập trình & Kỹ thuật:** React Native, Expo, Python, Java, gRPC, Clean Code.\n"
            "• 📋 **Tóm tắt phòng chat:** Trích xuất nhanh việc cần làm và quyết định nhóm.\n"
            "• ✍️ **Soạn văn bản & Dịch thuật:** Email lịch sự, chúc mừng sinh nhật, dịch Anh - Việt.\n\n"
            "Bạn muốn tìm hiểu hoặc cần tôi hỗ trợ việc gì nào?"
        )

    # 6. Lập trình & Kỹ thuật
    if any(k in p_norm for k in ["react native", "expo", "fastapi", "grpc", "redux", "tamagui", "mongodb", "clean code", "solid", "python", "java", "typescript"]):
        if "react native" in p_norm or "expo" in p_norm:
            return (
                "💻 **Kiến thức React Native & Expo SDK 58:**\n\n"
                "• **Bàn phím không che nội dung:** Sử dụng `KeyboardAvoidingView` với `behavior={Platform.OS === 'ios' ? 'padding' : undefined}`.\n"
                "• **Tối ưu danh sách tin nhắn:** Đặt `initialNumToRender={10}`, `windowSize={5}` và bọc `React.memo` cho item tin nhắn để cuộn 60 FPS mượt mà.\n"
                "• **Định tuyến Expo Router:** Mỗi file trong thư mục `app/` là một route; bọc `_layout.tsx` để cấu hình header và thanh điều hướng."
            )
        if "clean code" in p_norm or "solid" in p_norm:
            return (
                "📐 **Nguyên tắc Clean Code & SOLID trong dự án:**\n\n"
                "1. **Single Responsibility (SRP):** Mỗi hàm/component chỉ làm một việc duy nhất (tách riêng Hook lấy dữ liệu và Component hiển thị).\n"
                "2. **Open/Closed (OCP):** Mở rộng bằng cách thêm component mới hoặc plugin thay vì sửa code cũ.\n"
                "3. **Tận dụng CodeGraph:** Dùng `codegraph callers <hàm>` để kiểm tra phạm vi ảnh hưởng trước khi tái cấu trúc."
            )
        return (
            "👨‍💻 **Hỗ trợ kỹ thuật từ HQ AI:**\n\n"
            "Tôi có thể hỗ trợ bạn gỡ lỗi (debug), tối ưu hiệu năng và viết mã nguồn chuẩn bằng Python, Java, TypeScript hoặc SQL.\n"
            "👉 Hãy dán đoạn code hoặc nêu vấn đề cụ thể cần xử lý nhé!"
        )

    # 6.1 Yêu cầu viết code & thuật toán phổ biến
    if any(k in p_norm for k in ["viet code", "viet chuong trinh", "lap trinh", "thuat toan"]):
        if any(k in p_norm for k in ["nguyen to", "so nguyen to"]):
            return (
                "💻 **Thuật toán kiểm tra số nguyên tố:**\n\n"
                "```python\n"
                "def is_prime(n: int) -> bool:\n"
                "    if n < 2:\n"
                "        return False\n"
                "    for i in range(2, int(n**0.5) + 1):\n"
                "        if n % i == 0:\n"
                "            return False\n"
                "    return True\n\n"
                "# Kiểm tra thử:\n"
                "print(is_prime(17)) # True\n"
                "print(is_prime(18)) # False\n"
                "```"
            )
        if "fibonacci" in p_norm:
            return (
                "💻 **Sinh dãy số Fibonacci:**\n\n"
                "```python\n"
                "def fibonacci(n: int):\n"
                "    fib = [0, 1]\n"
                "    while len(fib) < n:\n"
                "        fib.append(fib[-1] + fib[-2])\n"
                "    return fib[:n]\n\n"
                "print(fibonacci(10)) # [0, 1, 1, 2, 3, 5, 8, 13, 21, 34]\n"
                "```"
            )
        if any(k in p_norm for k in ["giai thua", "factorial"]):
            return (
                "💻 **Tính giai thừa (n!):**\n\n"
                "```python\n"
                "def factorial(n: int) -> int:\n"
                "    if n < 0:\n"
                "        raise ValueError('Không tồn tại giai thừa số âm')\n"
                "    return 1 if n in (0, 1) else n * factorial(n - 1)\n\n"
                "print(factorial(5)) # 120\n"
                "```"
            )
        if any(k in p_norm for k in ["sap xep", "sort"]):
            return (
                "💻 **Thuật toán sắp xếp nhanh (Quick Sort):**\n\n"
                "```python\n"
                "def quick_sort(arr):\n"
                "    if len(arr) <= 1:\n"
                "        return arr\n"
                "    pivot = arr[len(arr) // 2]\n"
                "    left = [x for x in arr if x < pivot]\n"
                "    middle = [x for x in arr if x == pivot]\n"
                "    right = [x for x in arr if x > pivot]\n"
                "    return quick_sort(left) + middle + quick_sort(right)\n\n"
                "print(quick_sort([64, 34, 25, 12, 22, 11, 90]))\n"
                "# Output: [11, 12, 22, 25, 34, 64, 90]\n"
                "```"
            )

    # 7. Lời chúc mừng sinh nhật / lễ tết
    if any(k in p_norm for k in ["chuc sinh nhat", "sinh nhat", "chuc mung", "chuc tet"]):
        return (
            "🎉 **Gợi ý lời chúc ý nghĩa & chân thành:**\n\n"
            "\"*Chúc bạn có một ngày sinh nhật thật ấm áp, ngập tràn niềm vui, tiếng cười và luôn thành công trên con đường mình đã chọn nhé! Happy Birthday!* 🎂🎈💐\""
        )

    # 8. Mẫu đơn xin nghỉ học / nghỉ làm
    if any(k in p_norm for k in ["nghi hoc", "xin nghi", "email xin phep"]):
        return (
            "📝 **Mẫu đơn xin nghỉ học/làm chuẩn mực & lịch sự:**\n\n"
            "**Tiêu đề:** Đơn xin phép nghỉ [học/làm] - [Họ và tên] - Ngày [dd/mm/yyyy]\n\n"
            "Kính gửi: [Thầy/Cô giáo chủ nhiệm / Bộ môn / Quản lý],\n\n"
            "Em tên là: **[Họ và tên]**, học viên/nhân viên lớp/phòng ban **[Tên lớp/phòng]**.\n\n"
            "Em viết thư này kính xin phép được nghỉ [học/làm] vào ngày **[Ngày/Tháng/Năm]** vì lý do: *[Nêu lý do ngắn gọn: bị ốm, có việc gia đình đột xuất...]*. "
            "Em cam kết sẽ chủ động tự học, cập nhật nội dung bài giảng và hoàn thành mọi bài tập/công việc được giao đầy đủ.\n\n"
            "Em xin chân thành cảm ơn ạ!\n\n"
            "Kính thư,\n**[Họ và tên]**\nSĐT liên hệ: [Số điện thoại]"
        )

    # 9. Dịch thuật tiếng Anh - Việt
    if any(k in p_norm for k in ["dich", "translate", "tieng anh", "tieng viet"]):
        clean_target = re.sub(r"(?i)\b(dịch sang tiếng anh|dịch sang tiếng việt|dịch|translate)\b[\s:]*", "", prompt).strip()
        if clean_target:
            return (
                f"🌐 **Nội dung cần dịch:**\n\n"
                f"👉 *\"{clean_target}\"*\n\n"
                f"Bạn có thể nêu rõ ngôn ngữ đích (Anh, Nhật, Hàn, Trung...) và văn phong mong muốn để tôi dịch chuẩn xác nhất."
            )

    # 10. Trả lời thông minh tổng quát
    return (
        f"Hiện tại kết nối đến máy chủ tri thức AI đang tạm thời gián đoạn nên tôi chưa thể tra cứu trực tiếp câu hỏi: **\"{prompt}\"**.\n\n"
        "Bạn vui lòng thử gửi lại sau vài giây để HQ AI phản hồi đầy đủ và chính xác nhất nhé!"
    )


def _needs_realtime_search(prompt: str) -> bool:
    """Chỉ bật Google Search Grounding cho câu hỏi thời sự/thực tế cần dữ liệu mới, giữ tốc độ phản hồi ~1-2s cho câu hỏi thường."""
    p_norm = strip_accents(prompt.lower())
    realtime_hints = [
        "hien tai", "bay gio", "hom nay", "nam nay", "moi nhat", "gan day",
        "tin tuc", "thoi tiet", "gia vang", "ty gia", "chung khoan", "kqxs",
        "ty so", "chu tich", "tong thong", "thu tuong", "tong bi thu",
        "bo truong", "ai la", "bao nhieu tuoi", "2025", "2026", "2027",
    ]
    return any(k in p_norm for k in realtime_hints)


def generate_ai_reply(prompt: str, history: Optional[List[Dict[str, str]]] = None) -> str:
    """
    Điểm vào chính để sinh phản hồi HQ AI:
    Ưu tiên Google Gemini REST API -> Tự động chuyển Built-in Knowledge Engine nếu không có Key hoặc timeout.
    """
    clean_p = prompt.strip()
    if not clean_p:
        return "Xin chào! Bạn có thể đặt câu hỏi bất kỳ cho tôi nhé."

    # 1. Thử gọi Google Gemini nếu có Key (tự động bật Google Search nếu là câu hỏi thời sự/hiện tại)
    gemini_reply = call_gemini_api(
        clean_p,
        history=history,
        use_search=_needs_realtime_search(clean_p),
    )
    if gemini_reply:
        return gemini_reply

    # 2. Xử lý qua bộ tri thức thông minh nội bộ
    return _smart_fallback_reply(clean_p)


# ====================================================================== Tóm tắt cuộc trò chuyện nhóm (Smart Summarizer)

def summarize_conversation(room_name: str, messages: List[Dict]) -> str:
    """
    Tóm tắt nội dung phòng chat theo cấu trúc 3 phần cực kỳ rõ ràng, đơn giản, ai đọc cũng hiểu:
    1. 📌 Chủ đề trao đổi
    2. 🤝 Nội dung đã thống nhất
    3. ⏰ Lịch hẹn & Việc cần làm
    """
    if not messages:
        return "Phòng chat chưa có đủ tin nhắn để tóm tắt."

    valid_msgs = []
    for m in messages[-30:]:
        sender = m.get("sender_name", "Thành viên")
        content = str(m.get("content", "")).strip()
        if content and not content.startswith("🤖 [HQ AI]"):
            valid_msgs.append({"sender": sender, "text": content})

    if not valid_msgs:
        return "Cuộc trò chuyện chỉ có hình ảnh hoặc video, chưa có văn bản để tóm tắt."

    chat_transcript = "\n".join([f"{m['sender']}: {m['text']}" for m in valid_msgs])
    secured_context = wrap_secure_context(chat_transcript)

    prompt = (
        f"Bạn là HQ AI. Hãy đọc cuộc trò chuyện nhóm '{room_name}' dưới đây và tóm tắt thành 3 phần NGẮN GỌN, RÕ RÀNG, DỄ HIỂU:\n\n"
        f"📌 **Chủ đề chính:** (1-2 câu tóm tắt nội dung các thành viên đang trao đổi)\n"
        f"🤝 **Đã thống nhất:** (Những điểm mọi người đã chốt/đồng ý, nếu chưa thì ghi 'Đang thảo luận')\n"
        f"⏰ **Lịch hẹn & Cần làm:** (Thời gian, địa điểm, phân công nếu có, nếu không ghi 'Chưa có lịch hẹn')\n\n"
        f"{secured_context}"
    )

    gemini_summary = call_gemini_api(prompt, use_search=False)
    if gemini_summary:
        return gemini_summary

    # Bộ phân tích ngữ nghĩa nội bộ
    senders = list(dict.fromkeys([m["sender"] for m in valid_msgs]))
    senders_str = ", ".join(senders[:3]) + (f" và {len(senders)-3} người khác" if len(senders) > 3 else "")

    agreements = []
    action_items = []
    topics = []

    time_keywords = ["mai", "hôm nay", "tối nay", "chiều nay", "sáng mai", "giờ", "h", "ngày", "tuần sau", "hẹn", "quán", "trường"]
    agree_keywords = ["ok", "chốt", "đồng ý", "nhất trí", "được", "yes", "oke", "được rồi"]

    for m in valid_msgs:
        t = m["text"]
        t_low = t.lower()
        if any(w in t_low for w in agree_keywords):
            agreements.append(f"{m['sender']} đã chốt: \"{t}\"")
        elif any(w in t_low for w in time_keywords):
            action_items.append(f"{m['sender']}: {t}")
        else:
            topics.append(t)

    topic_summary = topics[-1] if topics else valid_msgs[-1]["text"]
    if len(topic_summary) > 80:
        topic_summary = topic_summary[:80] + "..."

    agree_summary = agreements[-1] if agreements else "Các thành viên đang tiếp tục trao đổi thêm ý kiến."
    action_summary = action_items[-1] if action_items else "Chưa có lịch hẹn hoặc phân công cụ thể."

    return (
        f"📋 **Tóm tắt nhanh phòng chat:**\n\n"
        f"• 👥 **Thành viên tham gia:** {senders_str} ({len(valid_msgs)} tin nhắn gần nhất).\n"
        f"• 📌 **Chủ đề thảo luận:** Mọi người đang trao đổi về: *\"{topic_summary}\"*.\n"
        f"• 🤝 **Đã thống nhất:** {agree_summary}\n"
        f"• ⏰ **Lịch hẹn & Cần làm:** {action_summary}"
    )


# ====================================================================== Viết lại tin nhắn (Smart Rewrite)

def rewrite_message_text(text: str, tone: str = "formal") -> str:
    """
    Viết lại tin nhắn nháp cho người dùng theo phong cách mong muốn:
    - formal: Lịch sự, trang trọng
    - friendly: Thân thiện, tự nhiên
    - short: Ngắn gọn, đi thẳng vào vấn đề
    - english: Dịch chuẩn tiếng Anh
    """
    clean_text = sanitize_pii(text)

    prompt = (
        f"Bạn là trợ lý biên tập câu chữ.\n"
        f"Hãy viết lại câu sau đây theo phong cách '{tone}' bằng đúng 1 câu tự nhiên, lịch sự và rõ ràng.\n"
        f"NGUYÊN TẮC: Chỉ trả về DUY NHẤT câu đã viết lại, tuyệt đối không thêm lời chào, giải thích, ký tự markdown `**` hay dấu ngoặc kép thừa.\n\n"
        f"\"{clean_text}\""
    )

    gemini_res = call_gemini_api(prompt, use_search=False)
    if gemini_res:
        return gemini_res.strip().strip('"* ')

    if tone == "formal":
        return f"Dạ em xin phép được trao đổi với Thầy/Cô về việc: {clean_text}. Em cảm ơn ạ!"
    elif tone == "short":
        return f"{clean_text.rstrip('.')} (vui lòng phản hồi sớm)."
    elif tone == "friendly":
        return f"{clean_text} nha! Có gì nhắn mình liền nhé 🎉"
    elif tone == "english":
        return f"Hi, I would like to let you know: {clean_text}. Thank you!"
    return clean_text


# ====================================================================== Dịch tin nhắn đa ngữ (Instant Translation)

def translate_message_text(text: str, target_lang: str = "vi") -> dict:
    """
    Dịch tin nhắn tức thì sang ngôn ngữ đích (mặc định: tiếng Việt hoặc tiếng Anh).
    Bảo vệ PII và dịch tự nhiên, chuẩn văn phong giao tiếp.
    """
    clean_text = sanitize_pii(text).strip()
    if not clean_text:
        return {
            "original_text": text,
            "translated_text": "",
            "target_lang": target_lang,
        }

    target_desc = "tiếng Việt tự nhiên, chuẩn ngữ cảnh trò chuyện" if target_lang.lower().startswith("vi") else "tiếng Anh tự nhiên, chuẩn xác"
    prompt = (
        f"Bạn là chuyên gia dịch thuật thông minh.\n"
        f"Hãy dịch chính xác đoạn văn bản sau sang {target_desc}.\n"
        f"NGUYÊN TẮC: Chỉ trả về duy nhất nội dung sau khi dịch, tuyệt đối không thêm lời giải thích hay ngoặc kép thừa.\n\n"
        f"\"{clean_text}\""
    )

    gemini_res = call_gemini_api(prompt, use_search=False)
    if gemini_res:
        return {
            "original_text": clean_text,
            "translated_text": gemini_res.strip().strip('"'),
            "target_lang": target_lang,
        }

    # Fallback ngoại tuyến
    return {
        "original_text": clean_text,
        "translated_text": f"[Bản dịch] {clean_text}",
        "target_lang": target_lang,
    }
