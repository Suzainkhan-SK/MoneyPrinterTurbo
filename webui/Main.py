import hashlib
import html
import json
import math
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
import webbrowser
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

import requests
import streamlit as st
from loguru import logger
from streamlit_tour import Tour

# WebUI 作为独立入口运行时，需要让项目根目录优先于第三方依赖，
# 避免依赖中的同名 app 包遮蔽 MoneyPrinterTurbo 自己的 app 包。
root_dir = "/root" if (os.path.isdir("/root/storage") or os.environ.get("MODAL_IMAGE_ID") or os.environ.get("MODAL_SERVE")) else os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if root_dir in sys.path:
    sys.path.remove(root_dir)
sys.path.insert(0, root_dir)

from app.config import config
from app.models import const
from app.models.llm_provider import (
    DEFAULT_LLM_PROVIDER_ID,
    LLM_PROVIDER_REGISTRY,
    get_llm_provider,
    normalize_provider_override,
)
from app.models.schema import (
    MaterialInfo,
    VideoAspect,
    VideoConcatMode,
    VideoFitMode,
    VideoParams,
    VideoTransitionMode,
)
from app.services import bgm as bgm_service
from app.services import (
    cache_manager,
    llm,
    loomloom,
    material,
    metaso_minimax,
    muapi,
    ofox,
    subtitle,
    video,
    volcengine_seedance,
    voice,
    webui_task,
    youtube_oauth,
)
from app.services import elevenlabs_music as elevenlabs_music_service
from app.services import sonilo as sonilo_service
from app.services import state as sm
from app.services import task as tm
from app.services import version_checker
from app.utils.logging_utils import configure_terminal_logger
from app.utils import utils

st.set_page_config(
    page_title="Bang AI",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="auto",
    menu_items={
        "About": "# Bang AI\nSimply provide a topic or keyword for a video, and it will automatically generate the video copy, video materials, video subtitles, and video background music before synthesizing a high-definition short video.",
    },
)


# Streamlit 1.59 会在页面右上角默认展示 Deploy、skills nudge 等平台入口。
# MoneyPrinterTurbo 是面向终端用户的本地工具，这些入口会造成顶部大块空白，
# 也会让新用户误以为需要安装额外组件。这里统一隐藏 Streamlit 平台工具栏，
# 并压缩主容器顶部留白，只保留项目自己的标题、语言选择和业务设置区域。
style_file = Path(__file__).with_name("styles.css")
streamlit_style = f"<style>{style_file.read_text(encoding='utf-8')}</style>"
st.markdown(streamlit_style, unsafe_allow_html=True)

# 动态清除浏览器标签与元数据中的 Streamlit 标识
import streamlit.components.v1 as _components
_components.html(
    """
<script>
(function() {
    function sanitize(val) {
        if (!val || typeof val !== 'string') return val;
        return val.replace(/\\s*[·•\\-]\\s*Streamlit/gi, '').replace(/Streamlit/gi, 'Bang AI').trim();
    }
    function cleanParent() {
        try {
            var doc = window.parent.document;
            if (!doc) return;
            if (doc.title && doc.title.includes('Streamlit')) {
                doc.title = sanitize(doc.title) || '⚡ Bang AI';
            }
            doc.querySelectorAll('meta').forEach(function(m) {
                ['content', 'name', 'property'].forEach(function(attr) {
                    var v = m.getAttribute(attr);
                    if (v && v.includes('Streamlit')) {
                        m.setAttribute(attr, sanitize(v));
                    }
                });
                if (m.getAttribute('name') === 'generator') {
                    m.setAttribute('content', 'Bang AI Engine');
                }
            });
        } catch (e) {}
    }
    cleanParent();
    try {
        var pDoc = window.parent.document;
        if (pDoc) {
            var obs = new MutationObserver(cleanParent);
            obs.observe(pDoc.head || pDoc.documentElement, { subtree: true, childList: true, characterData: true });
        }
    } catch(e) {}
    setInterval(cleanParent, 300);
})();
</script>
""",
    height=0,
    width=0,
)


# ─────────────────────────────────────────────────────────────────────────────
# BangAI SaaS Authentication & Multi-Tenant Isolation
# ─────────────────────────────────────────────────────────────────────────────
import base64
import hashlib
import hmac

BANG_AI_JWT_SECRET = os.environ.get(
    "BANG_AI_JWT_SECRET", "bang-ai-jwt-production-secret-9a8b7c6d5e4f3a2b1c0"
)


def _verify_bangai_token(token_str: str) -> dict | None:
    if not token_str or not isinstance(token_str, str):
        return None
    parts = token_str.strip().split(".")
    if len(parts) != 3:
        return None
    header_b64, body_b64, sig_b64 = parts
    try:
        key = BANG_AI_JWT_SECRET.encode("utf-8")
        msg = f"{header_b64}.{body_b64}".encode("utf-8")
        expected_sig = (
            base64.urlsafe_b64encode(hmac.new(key, msg, hashlib.sha256).digest())
            .decode("utf-8")
            .rstrip("=")
        )
        clean_sig = sig_b64.rstrip("=")
        if not hmac.compare_digest(expected_sig, clean_sig):
            return None
        padding = 4 - (len(body_b64) % 4)
        padded_b64 = body_b64 + ("=" * (padding % 4))
        payload = json.loads(base64.urlsafe_b64decode(padded_b64).decode("utf-8"))
        if "exp" in payload:
            exp_val = payload["exp"]
            now_ts = time.time()
            if (exp_val > 1e11 and now_ts * 1000 > exp_val) or (exp_val <= 1e11 and now_ts > exp_val):
                return None
        return payload
    except Exception as e:
        logger.warning(f"BangAI token verification error: {e}")
        return None


# 1. Resolve token, user & theme from query param or session state
query_token = st.query_params.get("token", "")
query_user_id = st.query_params.get("user_id", "") or st.query_params.get("uid", "")
query_email = st.query_params.get("email", "")
query_theme = st.query_params.get("theme", "light")
query_embedded = st.query_params.get("embedded", "0")
is_embedded = query_embedded in ("1", "true")

auth_user = None
if query_token:
    auth_user = _verify_bangai_token(query_token)
    if not auth_user:
        unverified = youtube_oauth.youtube_oauth_service.decode_jwt_unverified(query_token)
        if unverified.get("userId"):
            auth_user = {
                "userId": unverified.get("userId"),
                "email": unverified.get("email") or query_email or "creator@bangai.com",
                "name": unverified.get("name") or (unverified.get("email") or "Creator").split("@")[0],
            }
    if not auth_user and query_user_id:
        auth_user = {
            "userId": query_user_id,
            "email": query_email or "creator@bangai.com",
            "name": query_email.split("@")[0] if query_email else "Creator",
        }
    if auth_user:
        st.session_state["bangai_auth_user"] = auth_user
        st.session_state["bangai_token"] = query_token
        st.session_state["bangai_user_id"] = auth_user.get("userId", "")
        st.session_state["bangai_email"] = auth_user.get("email", "")
elif query_user_id:
    auth_user = {
        "userId": query_user_id,
        "email": query_email or "creator@bangai.com",
        "name": query_email.split("@")[0] if query_email else "Creator",
    }
    st.session_state["bangai_auth_user"] = auth_user
    st.session_state["bangai_user_id"] = query_user_id
    st.session_state["bangai_email"] = query_email or ""
elif "bangai_auth_user" in st.session_state:
    auth_user = st.session_state["bangai_auth_user"]

# Provide seamless access on direct visits (unique isolated session guest ID so settings persist across reloads without cross-user leakage)
if not auth_user:
    if "guest_user_id" not in st.session_state:
        import uuid
        st.session_state["guest_user_id"] = f"guest_{uuid.uuid4().hex[:10]}"
    guest_uid = st.session_state["guest_user_id"]
    auth_user = {
        "userId": guest_uid,
        "name": "Guest Creator",
        "email": "",
    }
    st.session_state["bangai_auth_user"] = auth_user

# 2. Multi-tenant isolation: isolate user storage & config
current_uid = str(auth_user.get("userId") or auth_user.get("id") or "guest").strip()
utils.set_current_user_id(current_uid)
config.switch_user_config(current_uid)

# Persist user authentication credentials for background rendering workers
if current_uid and not current_uid.startswith("guest_") and current_uid != "default_user":
    youtube_oauth.youtube_oauth_service.save_user_credentials(
        user_id=current_uid,
        token=query_token or st.session_state.get("bangai_token", ""),
        email=auth_user.get("email", "") or query_email or "",
    )

# 2.1 Apply any pending widget session_state updates scheduled by other panels before widgets render
if "_pending_widget_sync" in st.session_state:
    pending = st.session_state.pop("_pending_widget_sync", {})
    for alias, val in pending.items():
        try:
            st.session_state[alias] = val
        except Exception:
            pass

# 3. Dynamic theme synchronization (Light / Dark) - Zapier Design System
if query_theme == "light":
    st.markdown(
        """<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600&family=Material+Symbols+Rounded:opsz,wght,FILL,GRAD@20..48,100..700,0..1,-50..200&display=block');

/* Material Symbols Icon Font Support */
[data-testid="stIconMaterial"],
.material-symbols-rounded,
span[data-testid="stIconMaterial"],
i[data-testid="stIconMaterial"],
button [data-testid="stIconMaterial"] {
    font-family: 'Material Symbols Rounded' !important;
    font-weight: normal !important;
    font-style: normal !important;
    font-size: 1.25rem !important;
    line-height: 1 !important;
    letter-spacing: normal !important;
    text-transform: none !important;
    display: inline-block !important;
    white-space: nowrap !important;
    word-wrap: normal !important;
    direction: ltr !important;
    -webkit-font-smoothing: antialiased !important;
}

/* Zapier Warm Cream Canvas (#fffefb) */
:root, [data-testid="stAppViewContainer"], .main, body, [data-testid="stMainBlockContainer"] {
    background-color: #fffefb !important;
    color: #201515 !important;
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif !important;
}
header[data-testid="stHeader"], #MainMenu, footer {
    display: none !important;
}
.block-container {
    padding-top: 0.5rem !important;
    padding-bottom: 2rem !important;
    max-width: 100% !important;
}

/* Zapier Warm Content Cards (card-content: #f8f4f0, rounded 12px) */
div[data-testid="stVerticalBlockBorderWrapper"] > div {
    background: #f8f4f0 !important;
    border: 1.5px solid #c5c0b1 !important;
    border-radius: 12px !important;
    box-shadow: 0 2px 8px rgba(32, 21, 21, 0.04) !important;
    padding: 22px !important;
    transition: transform 0.22s cubic-bezier(0.16, 1, 0.3, 1), box-shadow 0.22s ease, border-color 0.22s ease !important;
}
div[data-testid="stVerticalBlockBorderWrapper"] > div:hover {
    border-color: #201515 !important;
    transform: translateY(-2px) !important;
    box-shadow: 0 8px 24px rgba(32, 21, 21, 0.08) !important;
}

/* Zapier Warm Hairline Rules - 100% VISIBLE */
hr, div[data-testid="stDivider"], div[data-testid="stDivider"] hr {
    border: none !important;
    border-top: 1px solid #c5c0b1 !important;
    margin: 1.25rem 0 !important;
    opacity: 1 !important;
}

/* Zapier Typography */
h1, h2, h3, h4, h5, h6 {
    font-family: 'Inter', sans-serif !important;
    color: #201515 !important;
    font-weight: 600 !important;
    letter-spacing: -0.02em !important;
}
label, p, span:not([data-testid="stIconMaterial"]):not(.material-symbols-rounded):not([class*="material-symbols"]) {
    font-family: 'Inter', sans-serif;
    color: #201515;
}
[data-testid="stWidgetLabel"] p {
    font-family: 'Inter', sans-serif !important;
    color: #201515 !important;
    font-weight: 600 !important;
    font-size: 13.5px !important;
    letter-spacing: -0.01em !important;
}
.stCaption, small, [data-testid="stCaptionContainer"] p {
    color: #605d52 !important;
    font-size: 12px !important;
}

/* Zapier Form Inputs */
.stTextInput input,
.stTextArea textarea {
    background-color: #fffefb !important;
    color: #201515 !important;
    border: 1px solid #c5c0b1 !important;
    border-radius: 8px !important;
    font-size: 13.5px !important;
    font-family: 'Inter', sans-serif !important;
    transition: border-color 0.15s ease, box-shadow 0.15s ease !important;
}
.stTextInput input:focus,
.stTextArea textarea:focus {
    border-color: #ff4f00 !important;
    box-shadow: 0 0 0 3px rgba(255, 79, 0, 0.18) !important;
}

/* Zapier Selectboxes (BaseWeb Select) */
div[data-baseweb="select"] > div:first-child {
    background-color: #fffefb !important;
    border: 1px solid #c5c0b1 !important;
    border-radius: 8px !important;
    box-shadow: 0 1px 2px rgba(32, 21, 21, 0.04) !important;
    transition: all 0.15s ease !important;
}
div[data-baseweb="select"] > div:first-child:hover {
    border-color: #201515 !important;
}
div[data-baseweb="select"] [role="combobox"],
div[data-baseweb="select"] [aria-haspopup="listbox"] {
    color: #201515 !important;
    font-size: 13.5px !important;
    font-weight: 500 !important;
}
div[data-baseweb="select"] svg {
    fill: #605d52 !important;
    color: #605d52 !important;
}

/* Zapier Dropdown Popovers */
div[data-baseweb="popover"] > div,
div[data-baseweb="menu"],
ul[role="listbox"] {
    background-color: #fffefb !important;
    border: 1px solid #c5c0b1 !important;
    box-shadow: 0 12px 32px rgba(32, 21, 21, 0.12) !important;
    border-radius: 12px !important;
}
li[role="option"],
li[data-baseweb="menu-item"] {
    background-color: #fffefb !important;
    color: #201515 !important;
    font-size: 13.5px !important;
    font-family: 'Inter', sans-serif !important;
}
li[role="option"]:hover,
li[data-baseweb="menu-item"]:hover,
li[aria-selected="true"],
li[data-highlighted="true"] {
    background-color: #f8f4f0 !important;
    color: #ff4f00 !important;
    font-weight: 600 !important;
}

/* Zapier Saturated Orange Primary Button (button-primary, rounded 12px) */
button[kind="primary"],
button[data-testid="baseButton-primary"] {
    background: #ff4f00 !important;
    color: #fffefb !important;
    border: none !important;
    box-shadow: 0 4px 14px rgba(255, 79, 0, 0.35) !important;
    border-radius: 12px !important;
    font-family: 'Inter', sans-serif !important;
    font-weight: 600 !important;
    padding: 12px 24px !important;
    transition: all 0.2s cubic-bezier(0.16, 1, 0.3, 1) !important;
}
button[kind="primary"]:hover,
button[data-testid="baseButton-primary"]:hover {
    background: #e04500 !important;
    box-shadow: 0 8px 24px rgba(255, 79, 0, 0.45) !important;
    transform: translateY(-2px) !important;
}
button[kind="primary"]:active,
button[data-testid="baseButton-primary"]:active {
    transform: translateY(0) !important;
}
button[kind="primary"] *,
button[data-testid="baseButton-primary"] * {
    color: #fffefb !important;
}

/* Zapier Tertiary/Outline Button (rounded 12px) */
button[kind="secondary"],
.stButton > button:not([kind="primary"]):not([data-testid="baseButton-primary"]),
div[data-testid="stPopover"] > div > button,
button[data-testid="baseButton-secondary"],
button[data-testid="baseButton-tertiary"] {
    background-color: #fffefb !important;
    color: #201515 !important;
    border: 1px solid #c5c0b1 !important;
    border-radius: 12px !important;
    font-family: 'Inter', sans-serif !important;
    font-weight: 600 !important;
    box-shadow: 0 1px 3px rgba(32, 21, 21, 0.04) !important;
    transition: all 0.18s ease !important;
}
button[kind="secondary"]:hover,
.stButton > button:not([kind="primary"]):not([data-testid="baseButton-primary"]):hover,
div[data-testid="stPopover"] > div > button:hover,
button[data-testid="baseButton-secondary"]:hover {
    background-color: #f8f4f0 !important;
    border-color: #201515 !important;
    color: #201515 !important;
    transform: translateY(-1px) !important;
}
button[kind="secondary"] *,
.stButton > button:not([kind="primary"]):not([data-testid="baseButton-primary"]) *,
div[data-testid="stPopover"] > div > button *,
button[data-testid="baseButton-secondary"] * {
    color: #201515 !important;
}

/* Zapier ⚡ Automate Button in Top Toolbar (Light Mode) */
.st-key-open_automation_dialog_button button,
div[class*="st-key-open_automation_dialog_button"] button {
    background-color: #fffefb !important;
    color: #ff4f00 !important;
    border: 1.5px solid #ff4f00 !important;
    border-radius: 8px !important;
    height: 38px !important;
    min-height: 38px !important;
    max-height: 38px !important;
    padding: 0 10px !important;
    font-size: 12.5px !important;
    font-weight: 700 !important;
    box-shadow: 0 1px 3px rgba(255, 79, 0, 0.12) !important;
    white-space: nowrap !important;
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    gap: 5px !important;
}
.st-key-open_automation_dialog_button button p,
.st-key-open_automation_dialog_button button span,
.st-key-open_automation_dialog_button button * {
    color: #ff4f00 !important;
    font-weight: 700 !important;
    white-space: nowrap !important;
}
.st-key-open_automation_dialog_button button:hover,
div[class*="st-key-open_automation_dialog_button"] button:hover {
    background-color: #fff5ee !important;
    border-color: #e04500 !important;
    color: #e04500 !important;
    transform: translateY(-1px) !important;
}
.st-key-open_automation_dialog_button button:hover * {
    color: #e04500 !important;
}

/* Zapier Segmented Controls */
[role="radiogroup"],
div[class*="st-key-voice_mode_control"] [role="radiogroup"] {
    background-color: #fffefb !important;
    border: 1px solid #c5c0b1 !important;
    border-radius: 8px !important;
    padding: 3px !important;
}
[role="radiogroup"] > button {
    background-color: transparent !important;
    color: #605d52 !important;
    border: none !important;
    border-radius: 6px !important;
    font-family: 'Inter', sans-serif !important;
    font-weight: 500 !important;
    font-size: 12.5px !important;
}
[role="radiogroup"] > button[aria-checked="true"],
[role="radiogroup"] > button[data-checked="true"] {
    background-color: #201515 !important;
    color: #fffefb !important;
    font-weight: 600 !important;
    box-shadow: 0 1px 4px rgba(32, 21, 21, 0.15) !important;
}
[role="radiogroup"] > button * {
    color: inherit !important;
}

/* Zapier Orange Slider */
div[data-baseweb="slider"] [role="slider"] {
    background-color: #ff4f00 !important;
    border: 2px solid #fffefb !important;
    box-shadow: 0 2px 6px rgba(255, 79, 0, 0.4) !important;
}

/* Expanders */
div[data-testid="stExpander"],
details[data-testid="stExpander"] {
    border: 1px solid #c5c0b1 !important;
    border-radius: 12px !important;
    background-color: #f8f4f0 !important;
}
div[data-testid="stExpander"] summary,
details[data-testid="stExpander"] summary {
    display: flex !important;
    flex-direction: row !important;
    align-items: center !important;
    justify-content: flex-start !important;
    flex-wrap: nowrap !important;
    gap: 8px !important;
    font-family: 'Inter', sans-serif !important;
    color: #201515 !important;
    font-weight: 600 !important;
    padding: 0.65rem 0.85rem !important;
    cursor: pointer !important;
    list-style: none !important;
}
div[data-testid="stExpander"] summary::-webkit-details-marker,
details[data-testid="stExpander"] summary::-webkit-details-marker {
    display: none !important;
}
div[data-testid="stExpander"] summary svg,
details[data-testid="stExpander"] summary svg,
div[data-testid="stExpander"] summary [data-testid="stExpanderToggleIcon"],
details[data-testid="stExpander"] summary [data-testid="stExpanderToggleIcon"] {
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    flex-shrink: 0 !important;
    margin: 0 !important;
    align-self: center !important;
    width: 18px !important;
    height: 18px !important;
}
div[data-testid="stExpander"] summary [data-testid="stMarkdownContainer"],
details[data-testid="stExpander"] summary [data-testid="stMarkdownContainer"],
div[data-testid="stExpander"] summary div,
details[data-testid="stExpander"] summary div {
    display: inline-flex !important;
    align-items: center !important;
    flex: 1 1 auto !important;
    margin: 0 !important;
    padding: 0 !important;
}
div[data-testid="stExpander"] summary p,
details[data-testid="stExpander"] summary p {
    margin: 0 !important;
    padding: 0 !important;
    font-size: 0.9rem !important;
    font-weight: 600 !important;
    line-height: 1.3 !important;
    white-space: nowrap !important;
    display: inline !important;
}
div[data-testid="stExpanderDetails"] {
    border-top: 1px solid #c5c0b1 !important;
    background-color: #fffefb !important;
}

/* Tooltip help (?) button must NEVER be styled as an action button */
[data-testid="stTooltipIcon"] button,
button[data-testid="stTooltipHoverTarget"] {
    background: transparent !important;
    border: none !important;
    box-shadow: none !important;
    padding: 0 !important;
    margin: 0 !important;
    min-height: 0 !important;
    min-width: 0 !important;
    height: auto !important;
    width: auto !important;
    color: inherit !important;
    transform: none !important;
}

/* Neutral Configure AI Model Button */
div[class*="st-key-video_subject_field"] {
    gap: 0.35rem !important;
}

div[class*="st-key-video_subject_field"] div[data-testid="stHorizontalBlock"] {
    align-items: center !important;
    gap: 6px !important;
}

div[class*="st-key-video_subject_field"] div[data-testid="stColumn"] {
    min-width: 0 !important;
    overflow: visible !important;
}

div[class*="st-key-video_subject_field"] div[data-testid="stColumn"]:first-child {
    flex: 0 0 auto !important;
    width: auto !important;
    max-width: 45% !important;
}

div[class*="st-key-video_subject_field"] div[data-testid="stColumn"]:last-child {
    flex: 1 1 auto !important;
    width: auto !important;
}

div[class*="st-key-video_subject_field"] div[data-testid="stMarkdownContainer"] p {
    margin: 0 !important;
    line-height: 1.3 !important;
    font-size: 13px !important;
    font-weight: 600 !important;
    white-space: nowrap !important;
}

div[class*="st-key-video_subject_field"] [data-testid="stTooltipIcon"] {
    display: inline-flex !important;
    align-items: center !important;
    vertical-align: middle !important;
}

.st-key-open_llm_settings_from_subject {
    display: flex !important;
    justify-content: flex-end !important;
    align-items: center !important;
    width: 100% !important;
    margin: 0 !important;
}

.st-key-open_llm_settings_from_subject button {
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    gap: 4px !important;
    min-height: 25px !important;
    height: 25px !important;
    padding: 2px 10px !important;
    border-radius: 6px !important;
    background-color: #fffefb !important;
    border: 1px solid #c5c0b1 !important;
    color: #201515 !important;
    font-family: 'Inter', sans-serif !important;
    font-size: 0.74rem !important;
    font-weight: 500 !important;
    cursor: pointer !important;
    margin-left: auto !important;
    box-shadow: 0 1px 2px rgba(32, 21, 21, 0.05) !important;
    transition: all 0.15s ease !important;
    white-space: nowrap !important;
}

.st-key-open_llm_settings_from_subject button p {
    margin: 0 !important;
    padding: 0 !important;
    color: #201515 !important;
    font-size: 0.74rem !important;
    font-weight: 500 !important;
    line-height: 1.2 !important;
    white-space: nowrap !important;
}

.st-key-open_llm_settings_from_subject button:hover {
    background-color: #f2eee8 !important;
    border-color: #8c887b !important;
    color: #000000 !important;
    box-shadow: 0 2px 5px rgba(32, 21, 21, 0.1) !important;
    transform: translateY(-0.5px) !important;
}

.st-key-open_llm_settings_from_subject button:active {
    background-color: #eae5dc !important;
    border-color: #7a766a !important;
    transform: translateY(0) !important;
}

/* json2video Settings Gear Button */
div[class*="st-key-open_voice_settings_btn"] {
    display: flex !important;
    align-items: flex-end !important;
    justify-content: center !important;
    width: 100% !important;
    margin-bottom: 0 !important;
    padding-bottom: 0 !important;
}
div[class*="st-key-open_voice_settings_btn"] button {
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    width: 40px !important;
    height: 40px !important;
    min-width: 40px !important;
    max-width: 40px !important;
    min-height: 40px !important;
    max-height: 40px !important;
    padding: 0 !important;
    margin: 0 auto 1px auto !important;
    border-radius: 8px !important;
    border: 1px solid #c5c0b1 !important;
    background-color: #fffefb !important;
    box-shadow: 0 1px 2px rgba(32, 21, 21, 0.04) !important;
    cursor: pointer !important;
    transition: all 0.15s ease !important;
}
div[class*="st-key-open_voice_settings_btn"] button p {
    font-size: 1.15rem !important;
    line-height: 1 !important;
    margin: 0 !important;
    padding: 0 !important;
    display: flex !important;
    align-items: center !important;
    justify-content: center !important;
}
div[class*="st-key-open_voice_settings_btn"] button:hover {
    border-color: #ff4f00 !important;
    background-color: rgba(255, 79, 0, 0.08) !important;
    box-shadow: 0 2px 6px rgba(255, 79, 0, 0.25) !important;
    transform: translateY(-1px) !important;
}
div[class*="st-key-open_voice_settings_btn"] button:active {
    transform: translateY(0) !important;
}

/* Popover & Modal Dialogs (Light) */
div[data-testid="stPopoverBody"],
div[data-testid="stDialog"] > div,
div.stDialog > div,
.react-aria-Modal,
div[class*="e1mymz5c1"],
div[data-testid="stDialog"] [class*="e1mymz5c1"],
div[data-testid="stDialog"] div[role="dialog"],
div[data-testid="stDialog"] [role="dialog"],
div[data-testid="stModal"] div[role="dialog"],
div[data-baseweb="modal"] div[role="dialog"],
div[data-baseweb="modal"] > div:last-child {
    background-color: #fffefb !important;
    border: 1.5px solid #c5c0b1 !important;
    box-shadow: 0 16px 40px rgba(32, 21, 21, 0.12) !important;
    border-radius: 14px !important;
    color: #201515 !important;
}
div[data-testid="stDialog"] h1,
div[data-testid="stDialog"] h2,
div[data-testid="stDialog"] h3 {
    color: #201515 !important;
}
div[data-baseweb="tab-list"] {
    border-bottom: 1.5px solid #c5c0b1 !important;
    gap: 6px !important;
}
button[data-baseweb="tab"] {
    color: #605d52 !important;
    font-size: 13.5px !important;
    font-weight: 500 !important;
}
button[data-baseweb="tab"] p {
    color: #605d52 !important;
}
button[data-baseweb="tab"]:hover {
    color: #201515 !important;
    background: rgba(32, 21, 21, 0.04) !important;
}
button[data-baseweb="tab"]:hover p {
    color: #201515 !important;
}
button[data-baseweb="tab"][aria-selected="true"] {
    color: #ff4f00 !important;
    font-weight: 700 !important;
}
button[data-baseweb="tab"][aria-selected="true"] p {
    color: #ff4f00 !important;
    font-weight: 700 !important;
}
div[data-baseweb="tab-highlight"] {
    background-color: #ff4f00 !important;
    height: 2.5px !important;
    border-radius: 2px !important;
}
div[data-testid="stPopoverBody"] {
    max-width: 96vw !important;
    width: max-content !important;
}
div[data-testid="stPopoverBody"] > div {
    max-width: 100% !important;
}

/* Action button nowrap and YouTube Shorts link button styling */
div.stLinkButton a,
.stLinkButton a,
div[data-testid="stColumn"] div.stLinkButton a,
div[data-testid="stColumn"] div.stButton button {
    white-space: nowrap !important;
    min-width: max-content !important;
    padding-left: 8px !important;
    padding-right: 8px !important;
    font-size: 0.82rem !important;
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    gap: 4px !important;
}

div.stLinkButton a:has(p:contains("Shorts")),
div[class*="link_yt"] a,
a[href*="youtube.com/shorts"] {
    background: #ff0000 !important;
    color: #ffffff !important;
    font-weight: 700 !important;
    border: none !important;
    border-radius: 8px !important;
    box-shadow: 0 1px 4px rgba(255, 0, 0, 0.25) !important;
}
div.stLinkButton a:has(p:contains("Shorts")) *,
div[class*="link_yt"] a *,
a[href*="youtube.com/shorts"] * {
    color: #ffffff !important;
}
</style>""",
        unsafe_allow_html=True,
    )
else:
    st.markdown(
        """<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600&family=Material+Symbols+Rounded:opsz,wght,FILL,GRAD@20..48,100..700,0..1,-50..200&display=block');

/* Material Symbols Icon Font Support */
[data-testid="stIconMaterial"],
.material-symbols-rounded,
span[data-testid="stIconMaterial"],
i[data-testid="stIconMaterial"],
button [data-testid="stIconMaterial"] {
    font-family: 'Material Symbols Rounded' !important;
    font-weight: normal !important;
    font-style: normal !important;
    font-size: 1.25rem !important;
    line-height: 1 !important;
    letter-spacing: normal !important;
    text-transform: none !important;
    display: inline-block !important;
    white-space: nowrap !important;
    word-wrap: normal !important;
    direction: ltr !important;
    -webkit-font-smoothing: antialiased !important;
}

/* Zapier Dark Coffee Canvas (#1a1313) */
:root, [data-testid="stAppViewContainer"], .main, body, [data-testid="stMainBlockContainer"] {
    background-color: #1a1313 !important;
    color: #fffefb !important;
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif !important;
}
header[data-testid="stHeader"], #MainMenu, footer {
    display: none !important;
}
.block-container {
    padding-top: 0.5rem !important;
    padding-bottom: 2rem !important;
    max-width: 100% !important;
}

/* Zapier Dark Product Panels (#251c1c, rounded 12px) - Visible Clean Border */
div[data-testid="stVerticalBlockBorderWrapper"] > div {
    background: #251c1c !important;
    border: 1.5px solid rgba(255, 255, 255, 0.22) !important;
    border-radius: 12px !important;
    box-shadow: 0 4px 16px rgba(0, 0, 0, 0.35) !important;
    padding: 22px !important;
    transition: transform 0.22s cubic-bezier(0.16, 1, 0.3, 1), box-shadow 0.22s ease, border-color 0.22s ease !important;
}
div[data-testid="stVerticalBlockBorderWrapper"] > div:hover {
    border-color: #ff4f00 !important;
    transform: translateY(-2px) !important;
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.5) !important;
}

/* Zapier Hairline Rules */
hr, div[data-testid="stDivider"], div[data-testid="stDivider"] hr {
    border: none !important;
    border-top: 1px solid rgba(255, 255, 255, 0.12) !important;
    margin: 1.25rem 0 !important;
    opacity: 1 !important;
}

/* Zapier Dark Typography */
h1, h2, h3, h4, h5, h6 {
    font-family: 'Inter', sans-serif !important;
    color: #fffefb !important;
    font-weight: 600 !important;
    letter-spacing: -0.02em !important;
}
label, p, span:not([data-testid="stIconMaterial"]):not(.material-symbols-rounded):not([class*="material-symbols"]) {
    font-family: 'Inter', sans-serif;
    color: #fffefb;
}
[data-testid="stWidgetLabel"] p {
    font-family: 'Inter', sans-serif !important;
    color: #fffefb !important;
    font-weight: 600 !important;
    font-size: 13.5px !important;
    letter-spacing: -0.01em !important;
}
.stCaption, small, [data-testid="stCaptionContainer"] p {
    color: #c5c0b1 !important;
    font-size: 12px !important;
}

/* Zapier Dark Inputs */
.stTextInput input,
.stTextArea textarea {
    background-color: #201717 !important;
    color: #fffefb !important;
    border: 1px solid rgba(255, 255, 255, 0.15) !important;
    border-radius: 8px !important;
    font-size: 13.5px !important;
    font-family: 'Inter', sans-serif !important;
    transition: border-color 0.15s ease, box-shadow 0.15s ease !important;
}
.stTextInput input:focus,
.stTextArea textarea:focus {
    border-color: #ff4f00 !important;
    box-shadow: 0 0 0 3px rgba(255, 79, 0, 0.25) !important;
}

/* Zapier Dark Selectboxes */
div[data-baseweb="select"] > div:first-child {
    background-color: #201717 !important;
    border: 1px solid rgba(255, 255, 255, 0.15) !important;
    border-radius: 8px !important;
    transition: all 0.15s ease !important;
}
div[data-baseweb="select"] > div:first-child:hover {
    border-color: rgba(255, 255, 255, 0.35) !important;
}
div[data-baseweb="select"] [role="combobox"],
div[data-baseweb="select"] [aria-haspopup="listbox"] {
    color: #fffefb !important;
    font-size: 13.5px !important;
    font-weight: 500 !important;
}
div[data-baseweb="select"] svg {
    fill: #c5c0b1 !important;
    color: #c5c0b1 !important;
}

/* Zapier Dark Dropdown Popovers */
div[data-baseweb="popover"] > div,
div[data-baseweb="menu"],
ul[role="listbox"] {
    background-color: #251c1c !important;
    border: 1px solid rgba(255, 255, 255, 0.15) !important;
    box-shadow: 0 16px 40px rgba(0, 0, 0, 0.6) !important;
    border-radius: 12px !important;
}
li[role="option"],
li[data-baseweb="menu-item"] {
    background-color: #251c1c !important;
    color: #fffefb !important;
    font-size: 13.5px !important;
    font-family: 'Inter', sans-serif !important;
}
li[role="option"]:hover,
li[data-baseweb="menu-item"]:hover,
li[aria-selected="true"],
li[data-highlighted="true"] {
    background-color: #332727 !important;
    color: #ff4f00 !important;
    font-weight: 600 !important;
}

/* Zapier Saturated Orange Primary Button on Dark */
button[kind="primary"],
button[data-testid="baseButton-primary"] {
    background: #ff4f00 !important;
    color: #fffefb !important;
    border: none !important;
    box-shadow: 0 4px 18px rgba(255, 79, 0, 0.45) !important;
    border-radius: 12px !important;
    font-family: 'Inter', sans-serif !important;
    font-weight: 600 !important;
    padding: 12px 24px !important;
    transition: all 0.2s cubic-bezier(0.16, 1, 0.3, 1) !important;
}
button[kind="primary"]:hover,
button[data-testid="baseButton-primary"]:hover {
    background: #ff6a26 !important;
    box-shadow: 0 8px 26px rgba(255, 79, 0, 0.55) !important;
    transform: translateY(-2px) !important;
}
button[kind="primary"]:active,
button[data-testid="baseButton-primary"]:active {
    transform: translateY(0) !important;
}
button[kind="primary"] *,
button[data-testid="baseButton-primary"] * {
    color: #fffefb !important;
}

/* Zapier Secondary Button on Dark */
button[kind="secondary"],
.stButton > button:not([kind="primary"]):not([data-testid="baseButton-primary"]),
div[data-testid="stPopover"] > div > button,
button[data-testid="baseButton-secondary"],
button[data-testid="baseButton-tertiary"] {
    background-color: #251c1c !important;
    color: #fffefb !important;
    border: 1px solid rgba(255, 255, 255, 0.18) !important;
    border-radius: 12px !important;
    font-family: 'Inter', sans-serif !important;
    font-weight: 600 !important;
    transition: all 0.18s ease !important;
}
button[kind="secondary"]:hover,
.stButton > button:not([kind="primary"]):not([data-testid="baseButton-primary"]):hover,
div[data-testid="stPopover"] > div > button:hover,
button[data-testid="baseButton-secondary"]:hover {
    background-color: #332727 !important;
    border-color: rgba(255, 255, 255, 0.35) !important;
    color: #fffefb !important;
    transform: translateY(-1px) !important;
}
button[kind="secondary"] *,
.stButton > button:not([kind="primary"]):not([data-testid="baseButton-primary"]) *,
div[data-testid="stPopover"] > div > button *,
button[data-testid="baseButton-secondary"] * {
    color: #fffefb !important;
}

/* Zapier ⚡ Automate Button in Top Toolbar (Dark Mode) */
.st-key-open_automation_dialog_button button,
div[class*="st-key-open_automation_dialog_button"] button {
    background-color: #251c1c !important;
    color: #ff7733 !important;
    border: 1.5px solid #ff5500 !important;
    border-radius: 8px !important;
    height: 38px !important;
    min-height: 38px !important;
    max-height: 38px !important;
    padding: 0 10px !important;
    font-size: 12.5px !important;
    font-weight: 700 !important;
    box-shadow: 0 1px 4px rgba(255, 79, 0, 0.25) !important;
    white-space: nowrap !important;
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    gap: 5px !important;
}
.st-key-open_automation_dialog_button button p,
.st-key-open_automation_dialog_button button span,
.st-key-open_automation_dialog_button button * {
    color: #ff7733 !important;
    font-weight: 700 !important;
    white-space: nowrap !important;
}
.st-key-open_automation_dialog_button button:hover,
div[class*="st-key-open_automation_dialog_button"] button:hover {
    background-color: #332727 !important;
    border-color: #ff7733 !important;
    color: #ff9955 !important;
    transform: translateY(-1px) !important;
}
.st-key-open_automation_dialog_button button:hover * {
    color: #ff9955 !important;
}

/* Zapier Segmented Controls Dark */
[role="radiogroup"],
div[class*="st-key-voice_mode_control"] [role="radiogroup"] {
    background-color: #1a1313 !important;
    border: 1px solid rgba(255, 255, 255, 0.12) !important;
    border-radius: 8px !important;
    padding: 3px !important;
}
[role="radiogroup"] > button {
    background-color: transparent !important;
    color: #c5c0b1 !important;
    border: none !important;
    border-radius: 6px !important;
    font-family: 'Inter', sans-serif !important;
    font-weight: 500 !important;
    font-size: 12.5px !important;
}
[role="radiogroup"] > button[aria-checked="true"],
[role="radiogroup"] > button[data-checked="true"] {
    background-color: #332727 !important;
    color: #fffefb !important;
    font-weight: 600 !important;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.4) !important;
}
[role="radiogroup"] > button * {
    color: inherit !important;
}

/* Dark Sliders */
div[data-baseweb="slider"] [role="slider"] {
    background-color: #ff4f00 !important;
    border: 2px solid #fffefb !important;
    box-shadow: 0 2px 6px rgba(255, 79, 0, 0.5) !important;
}

/* Dark Expanders */
div[data-testid="stExpander"],
details[data-testid="stExpander"] {
    border: 1px solid rgba(255, 255, 255, 0.12) !important;
    border-radius: 12px !important;
    background-color: #251c1c !important;
}
div[data-testid="stExpander"] summary,
details[data-testid="stExpander"] summary {
    display: flex !important;
    flex-direction: row !important;
    align-items: center !important;
    justify-content: flex-start !important;
    flex-wrap: nowrap !important;
    gap: 8px !important;
    font-family: 'Inter', sans-serif !important;
    color: #fffefb !important;
    font-weight: 600 !important;
    padding: 0.65rem 0.85rem !important;
    cursor: pointer !important;
    list-style: none !important;
}
div[data-testid="stExpander"] summary::-webkit-details-marker,
details[data-testid="stExpander"] summary::-webkit-details-marker {
    display: none !important;
}
div[data-testid="stExpander"] summary svg,
details[data-testid="stExpander"] summary svg,
div[data-testid="stExpander"] summary [data-testid="stExpanderToggleIcon"],
details[data-testid="stExpander"] summary [data-testid="stExpanderToggleIcon"] {
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    flex-shrink: 0 !important;
    margin: 0 !important;
    align-self: center !important;
    width: 18px !important;
    height: 18px !important;
}
div[data-testid="stExpander"] summary [data-testid="stMarkdownContainer"],
details[data-testid="stExpander"] summary [data-testid="stMarkdownContainer"],
div[data-testid="stExpander"] summary div,
details[data-testid="stExpander"] summary div {
    display: inline-flex !important;
    align-items: center !important;
    flex: 1 1 auto !important;
    margin: 0 !important;
    padding: 0 !important;
}
div[data-testid="stExpander"] summary p,
details[data-testid="stExpander"] summary p {
    margin: 0 !important;
    padding: 0 !important;
    font-size: 0.9rem !important;
    font-weight: 600 !important;
    line-height: 1.3 !important;
    white-space: nowrap !important;
    display: inline !important;
}
div[data-testid="stExpanderDetails"] {
    border-top: 1px solid rgba(255, 255, 255, 0.08) !important;
    background-color: #1a1313 !important;
}

/* Neutral Configure AI Model Button (Dark) */
.st-key-open_llm_settings_from_subject button {
    background-color: #251c1c !important;
    border: 1px solid rgba(255, 255, 255, 0.16) !important;
    color: #fffefb !important;
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.3) !important;
}
.st-key-open_llm_settings_from_subject button p {
    color: #fffefb !important;
}
.st-key-open_llm_settings_from_subject button:hover {
    background-color: #332727 !important;
    border-color: rgba(255, 255, 255, 0.3) !important;
    color: #ffffff !important;
    box-shadow: 0 2px 6px rgba(0, 0, 0, 0.45) !important;
}

/* json2video Settings Gear Button (Dark) */
div[class*="st-key-open_voice_settings_btn"] {
    display: flex !important;
    align-items: flex-end !important;
    justify-content: center !important;
    width: 100% !important;
    margin-bottom: 0 !important;
    padding-bottom: 0 !important;
}
div[class*="st-key-open_voice_settings_btn"] button {
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    width: 40px !important;
    height: 40px !important;
    min-width: 40px !important;
    max-width: 40px !important;
    min-height: 40px !important;
    max-height: 40px !important;
    padding: 0 !important;
    margin: 0 auto 1px auto !important;
    border-radius: 8px !important;
    border: 1px solid rgba(255, 255, 255, 0.16) !important;
    background-color: #251c1c !important;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.3) !important;
    cursor: pointer !important;
    transition: all 0.15s ease !important;
}
div[class*="st-key-open_voice_settings_btn"] button p {
    font-size: 1.15rem !important;
    line-height: 1 !important;
    margin: 0 !important;
    padding: 0 !important;
    display: flex !important;
    align-items: center !important;
    justify-content: center !important;
}
div[class*="st-key-open_voice_settings_btn"] button:hover {
    border-color: #ff4f00 !important;
    background-color: rgba(255, 79, 0, 0.15) !important;
    box-shadow: 0 2px 8px rgba(255, 79, 0, 0.35) !important;
    transform: translateY(-1px) !important;
}

/* Dark Popover & Modal Dialogs (Settings, Prompt Preview, Restore, YouTube OAuth) */
div[data-testid="stPopoverBody"],
div[data-testid="stDialog"] > div,
div.stDialog > div,
.react-aria-Modal,
div[class*="e1mymz5c1"],
div[data-testid="stDialog"] [class*="e1mymz5c1"],
div[data-testid="stDialog"] div[role="dialog"],
div[data-testid="stDialog"] [role="dialog"],
div[data-testid="stDialog"] section,
div[data-testid="stModal"] div[role="dialog"],
div[data-baseweb="modal"] div[role="dialog"],
div[data-baseweb="modal"] > div:last-child {
    background-color: #201717 !important;
    border: 1.5px solid rgba(255, 255, 255, 0.18) !important;
    box-shadow: 0 24px 64px rgba(0, 0, 0, 0.85) !important;
    border-radius: 14px !important;
    color: #fffefb !important;
}

/* Modal Backdrop */
div[data-testid="stDialog"],
div.stDialog,
.react-aria-ModalOverlay,
div[class*="e1mymz5c0"] {
    background-color: rgba(0, 0, 0, 0.75) !important;
    backdrop-filter: blur(4px) !important;
    -webkit-backdrop-filter: blur(4px) !important;
}

div[data-testid="stDialog"] h1,
div[data-testid="stDialog"] h2,
div[data-testid="stDialog"] h3,
div[data-testid="stDialog"] h4,
div[data-testid="stDialog"] [data-testid="stHeadingWithActionElements"],
.react-aria-Modal h1,
.react-aria-Modal h2,
.react-aria-Modal h3,
[class*="e1mymz5c1"] h1,
[class*="e1mymz5c1"] h2,
[class*="e1mymz5c1"] h3 {
    color: #fffefb !important;
}

div[data-testid="stDialog"] p,
div[data-testid="stDialog"] span,
div[data-testid="stDialog"] label,
.react-aria-Modal p,
.react-aria-Modal span,
.react-aria-Modal label,
[class*="e1mymz5c1"] p,
[class*="e1mymz5c1"] span,
[class*="e1mymz5c1"] label {
    color: #fffefb !important;
}

div[data-testid="stDialog"] [data-testid="stWidgetLabel"] p,
div[data-testid="stDialog"] [data-testid="stWidgetLabel"] span,
.react-aria-Modal [data-testid="stWidgetLabel"] p,
.react-aria-Modal [data-testid="stWidgetLabel"] span {
    color: #fffefb !important;
    font-weight: 600 !important;
    font-size: 13.5px !important;
}

/* Close Button across React-Aria, BaseWeb, Emotion */
div[data-testid="stDialog"] button[aria-label="Close"],
.react-aria-Modal button[aria-label="Close"],
[class*="e1mymz5c1"] button[aria-label="Close"],
[class*="e1mymz5c3"],
div[data-baseweb="modal"] button[aria-label="Close"],
div[data-testid="stDialogCloseButton"] {
    color: #c5c0b1 !important;
    background: transparent !important;
    border: none !important;
}
div[data-testid="stDialog"] button[aria-label="Close"]:hover,
.react-aria-Modal button[aria-label="Close"]:hover,
[class*="e1mymz5c3"]:hover,
div[data-baseweb="modal"] button[aria-label="Close"]:hover {
    color: #fffefb !important;
    background: rgba(255, 255, 255, 0.1) !important;
}
div[data-testid="stDialog"] button[aria-label="Close"] svg,
.react-aria-Modal button[aria-label="Close"] svg,
[class*="e1mymz5c3"] svg,
div[data-baseweb="modal"] button[aria-label="Close"] svg {
    fill: #c5c0b1 !important;
    stroke: #c5c0b1 !important;
    color: #c5c0b1 !important;
}
div[data-testid="stDialog"] button[aria-label="Close"] svg path,
.react-aria-Modal button[aria-label="Close"] svg path,
[class*="e1mymz5c3"] svg path {
    stroke: #c5c0b1 !important;
}

/* Dropdowns & Inputs inside Modal */
div[data-testid="stDialog"] div[data-baseweb="select"] > div:first-child,
.react-aria-Modal div[data-baseweb="select"] > div:first-child,
[class*="e1mymz5c1"] div[data-baseweb="select"] > div:first-child {
    background-color: #1a1313 !important;
    border: 1px solid rgba(255, 255, 255, 0.2) !important;
    border-radius: 8px !important;
}
div[data-testid="stDialog"] div[data-baseweb="select"] [role="combobox"],
.react-aria-Modal div[data-baseweb="select"] [role="combobox"],
[class*="e1mymz5c1"] div[data-baseweb="select"] [role="combobox"] {
    color: #fffefb !important;
}
div[data-testid="stDialog"] div[data-baseweb="select"] svg,
.react-aria-Modal div[data-baseweb="select"] svg {
    fill: #c5c0b1 !important;
    color: #c5c0b1 !important;
}
div[data-testid="stDialog"] input,
div[data-testid="stDialog"] textarea,
.react-aria-Modal input,
.react-aria-Modal textarea,
[class*="e1mymz5c1"] input,
[class*="e1mymz5c1"] textarea {
    background-color: #1a1313 !important;
    color: #fffefb !important;
    border: 1px solid rgba(255, 255, 255, 0.2) !important;
    border-radius: 8px !important;
}
div[data-testid="stDialog"] button[kind="secondary"],
div[data-testid="stDialog"] button[data-testid="stBaseButton-secondary"],
.react-aria-Modal button[kind="secondary"],
.react-aria-Modal button[data-testid="stBaseButton-secondary"] {
    background-color: #251c1c !important;
    color: #fffefb !important;
    border: 1px solid rgba(255, 255, 255, 0.2) !important;
}

/* Dark Mode Tabs (Settings Dialog & Task Manager Status Tabs) */
div[data-baseweb="tab-list"] {
    background-color: transparent !important;
    border-bottom: 1.5px solid rgba(255, 255, 255, 0.14) !important;
    gap: 6px !important;
    overflow-x: auto !important;
    -webkit-overflow-scrolling: touch !important;
    scrollbar-width: none !important;
}
div[data-baseweb="tab-list"]::-webkit-scrollbar {
    display: none !important;
}

button[data-baseweb="tab"] {
    background: transparent !important;
    color: #c5c0b1 !important;
    font-size: 13.5px !important;
    font-weight: 500 !important;
    padding: 8px 14px !important;
    border: none !important;
    transition: color 0.15s ease, background-color 0.15s ease !important;
    white-space: nowrap !important;
}
button[data-baseweb="tab"] p {
    color: #c5c0b1 !important;
    font-weight: 500 !important;
}

button[data-baseweb="tab"]:hover {
    color: #fffefb !important;
    background: rgba(255, 255, 255, 0.06) !important;
}
button[data-baseweb="tab"]:hover p {
    color: #fffefb !important;
}

button[data-baseweb="tab"][aria-selected="true"] {
    color: #ff4f00 !important;
    font-weight: 700 !important;
}
button[data-baseweb="tab"][aria-selected="true"] p {
    color: #ff4f00 !important;
    font-weight: 700 !important;
}

div[data-baseweb="tab-highlight"] {
    background-color: #ff4f00 !important;
    height: 2.5px !important;
    border-radius: 2px !important;
}
div[data-baseweb="tab-border"] {
    background-color: rgba(255, 255, 255, 0.14) !important;
}

/* Dark Mode Callout Alerts (st.info, st.warning, st.error, st.success) */
div[data-testid="stAlert"] {
    border-radius: 10px !important;
    padding: 12px 16px !important;
    background-color: #152436 !important;
    border: 1px solid rgba(56, 189, 248, 0.35) !important;
    color: #e0f2fe !important;
}
div[data-testid="stAlert"] [data-testid="stMarkdownContainer"] p,
div[data-testid="stAlert"] [data-testid="stMarkdownContainer"] li,
div[data-testid="stAlert"] [data-testid="stMarkdownContainer"] span {
    color: #e0f2fe !important;
    font-size: 13px !important;
    line-height: 1.5 !important;
}
div[data-testid="stAlert"] a {
    color: #38bdf8 !important;
    text-decoration: underline !important;
    font-weight: 600 !important;
}
div[data-testid="stAlert"] strong,
div[data-testid="stAlert"] b {
    color: #ffffff !important;
}
div[data-testid="stAlert"] code {
    background-color: rgba(0, 0, 0, 0.3) !important;
    color: #7dd3fc !important;
    padding: 1px 5px !important;
    border-radius: 4px !important;
}

div[data-testid="stAlert"]:has([data-testid="stAlertContentWarning"]) {
    background-color: #2b1f0c !important;
    border: 1px solid rgba(245, 158, 11, 0.4) !important;
    color: #fef3c7 !important;
}
div[data-testid="stAlert"]:has([data-testid="stAlertContentWarning"]) [data-testid="stMarkdownContainer"] p,
div[data-testid="stAlert"]:has([data-testid="stAlertContentWarning"]) [data-testid="stMarkdownContainer"] li {
    color: #fef3c7 !important;
}

div[data-testid="stAlert"]:has([data-testid="stAlertContentError"]) {
    background-color: #321212 !important;
    border: 1px solid rgba(239, 68, 68, 0.4) !important;
    color: #fee2e2 !important;
}
div[data-testid="stAlert"]:has([data-testid="stAlertContentError"]) [data-testid="stMarkdownContainer"] p,
div[data-testid="stAlert"]:has([data-testid="stAlertContentError"]) [data-testid="stMarkdownContainer"] li {
    color: #fee2e2 !important;
}

div[data-testid="stAlert"]:has([data-testid="stAlertContentSuccess"]) {
    background-color: #0d2818 !important;
    border: 1px solid rgba(34, 197, 94, 0.4) !important;
    color: #dcfce7 !important;
}
div[data-testid="stAlert"]:has([data-testid="stAlertContentSuccess"]) [data-testid="stMarkdownContainer"] p,
div[data-testid="stAlert"]:has([data-testid="stAlertContentSuccess"]) [data-testid="stMarkdownContainer"] li {
    color: #dcfce7 !important;
}

/* Dark Mode Dropdown Lists */
div[data-baseweb="popover"],
ul[role="listbox"] {
    background-color: #201717 !important;
    border: 1px solid rgba(255, 255, 255, 0.18) !important;
    border-radius: 10px !important;
    color: #fffefb !important;
    box-shadow: 0 16px 40px rgba(0, 0, 0, 0.7) !important;
}
li[role="option"] {
    background-color: transparent !important;
    color: #fffefb !important;
    font-size: 13.5px !important;
}
li[role="option"]:hover,
li[role="option"][aria-selected="true"] {
    background-color: rgba(255, 79, 0, 0.22) !important;
    color: #fffefb !important;
}

div[data-testid="stPopoverBody"] {
    max-width: 96vw !important;
    width: max-content !important;
}
div[data-testid="stPopoverBody"] > div {
    max-width: 100% !important;
}

/* Action button nowrap and YouTube Shorts link button styling */
div.stLinkButton a,
.stLinkButton a,
div[data-testid="stColumn"] div.stLinkButton a,
div[data-testid="stColumn"] div.stButton button {
    white-space: nowrap !important;
    min-width: max-content !important;
    padding-left: 8px !important;
    padding-right: 8px !important;
    font-size: 0.82rem !important;
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    gap: 4px !important;
}

div.stLinkButton a:has(p:contains("Shorts")),
div[class*="link_yt"] a,
a[href*="youtube.com/shorts"] {
    background: #ff0000 !important;
    color: #ffffff !important;
    font-weight: 700 !important;
    border: none !important;
    border-radius: 8px !important;
    box-shadow: 0 1px 4px rgba(255, 0, 0, 0.35) !important;
}
div.stLinkButton a:has(p:contains("Shorts")) *,
div[class*="link_yt"] a *,
a[href*="youtube.com/shorts"] * {
    color: #ffffff !important;
}
</style>""",
        unsafe_allow_html=True,
    )

# 4. In Full Window Mode: render Zapier Command Bar
if not is_embedded:
    user_name = (
        auth_user.get("name")
        or (auth_user.get("email") or "").split("@")[0]
        or "Creator"
    ) if auth_user else "Creator"
    toggle_theme_target = "dark" if query_theme == "light" else "light"
    toggle_theme_icon = "🌙" if query_theme == "light" else "☀️"
    toggle_theme_title = (
        "Switch to Dark Mode" if query_theme == "light" else "Switch to Light Mode"
    )

    import urllib.parse
    toggle_params = {"theme": toggle_theme_target}
    if query_token:
        toggle_params["token"] = query_token
    if query_user_id:
        toggle_params["user_id"] = query_user_id
    if query_email:
        toggle_params["email"] = query_email
    if query_embedded in ("1", "true"):
        toggle_params["embedded"] = query_embedded
    theme_toggle_url = "?" + urllib.parse.urlencode(toggle_params)

    is_light = query_theme == "light"
    nav_bg = "rgba(255, 254, 251, 0.96)" if is_light else "rgba(26, 19, 19, 0.94)"
    nav_border = "1px solid #c5c0b1" if is_light else "1px solid rgba(255, 255, 255, 0.12)"
    nav_text = "#201515" if is_light else "#fffefb"
    pill_bg = "#f8f4f0" if is_light else "#201717"
    pill_border = "1px solid #c5c0b1" if is_light else "1px solid rgba(255, 255, 255, 0.14)"
    pill_color = "#605d52" if is_light else "#c5c0b1"
    pill_active_bg = "#201515" if is_light else "#ff4f00"
    pill_active_color = "#fffefb"
    badge_bg = "rgba(255, 79, 0, 0.15)"
    badge_color = "#ff4f00"

    navbar_markup = (
        f'<style>'
        f'.zapier-cmd-bar {{'
        f'position: fixed !important;'
        f'top: 0 !important;'
        f'left: 0 !important;'
        f'right: 0 !important;'
        f'width: 100% !important;'
        f'z-index: 999999 !important;'
        f'margin: 0 !important;'
        f'padding: 0 18px;'
        f'height: 58px;'
        f'background: {nav_bg};'
        f'border-bottom: {nav_border};'
        f'backdrop-filter: blur(20px);'
        f'-webkit-backdrop-filter: blur(20px);'
        f'display: flex;'
        f'align-items: center;'
        f'justify-content: space-between;'
        f'box-sizing: border-box;'
        f'font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;'
        f'pointer-events: auto !important;'
        f'}}'
        f'.zapier-cmd-header-row {{ display: contents; }}'
        f'.zapier-cmd-left {{ order: 1; display: flex; align-items: center; gap: 8px; flex-shrink: 0; }}'
        f'.zapier-cmd-brand {{ display: flex; align-items: center; gap: 8px; text-decoration: none !important; user-select: none; }}'
        f'.zapier-cmd-icon {{ width: 28px; height: 28px; border-radius: 8px; background: #ff4f00; display: flex; align-items: center; justify-content: center; box-shadow: 0 2px 8px rgba(255,79,0,0.35); flex-shrink: 0; }}'
        f'.zapier-cmd-title {{ font-family: "Inter", sans-serif; font-weight: 700; font-size: 18px; letter-spacing: -0.02em; color: {nav_text} !important; }}'
        f'.zapier-cmd-center {{ order: 2; display: flex; align-items: center; gap: 3px; background: {pill_bg}; padding: 3px 4px; border-radius: 10px; border: {pill_border}; }}'
        f'.zapier-cmd-pill {{ display: inline-flex; align-items: center; gap: 5px; padding: 5px 14px; border-radius: 8px; font-size: 13px; font-weight: 500; color: {pill_color} !important; text-decoration: none !important; transition: all 0.15s ease; white-space: nowrap; }}'
        f'.zapier-cmd-pill:hover {{ color: {nav_text} !important; background: rgba(0,0,0,0.03); }}'
        f'.zapier-cmd-pill-active {{ display: inline-flex; align-items: center; gap: 5px; padding: 5px 14px; border-radius: 8px; font-size: 13px; font-weight: 600; background: {pill_active_bg}; color: {pill_active_color} !important; text-decoration: none !important; box-shadow: 0 1px 4px rgba(0,0,0,0.15); white-space: nowrap; }}'
        f'.zapier-pill-badge {{ font-size: 9.5px; font-weight: 700; padding: 1px 5px; border-radius: 6px; background: {badge_bg}; color: {badge_color} !important; letter-spacing: 0.02em; }}'
        f'.zapier-cmd-right {{ order: 3; display: flex; align-items: center; gap: 8px; flex-shrink: 0; }}'
        f'.zapier-theme-btn {{ width: 32px; height: 32px; border-radius: 8px; display: flex; align-items: center; justify-content: center; text-decoration: none !important; background: {pill_bg}; border: {pill_border}; font-size: 14px; cursor: pointer; transition: all 0.15s ease; }}'
        f'.zapier-exit-btn {{ display: inline-flex; align-items: center; gap: 6px; padding: 7px 16px; border-radius: 10px; background: #ff4f00; color: #fffefb !important; font-size: 13px; font-weight: 600; text-decoration: none !important; box-shadow: 0 2px 10px rgba(255,79,0,0.3); white-space: nowrap; transition: all 0.2s cubic-bezier(0.16, 1, 0.3, 1); }}'
        f'.zapier-exit-btn:hover {{ background: #e04500; transform: translateY(-1px); box-shadow: 0 4px 16px rgba(255,79,0,0.45); }}'
        f'.zapier-exit-label-short {{ display: none; }}'
        f'.zapier-tmpl-short {{ display: none; }}'
        f'@media (max-width: 768px) {{'
        f'.zapier-cmd-bar {{ display: flex !important; flex-direction: column !important; height: auto !important; padding: 6px 10px 5px 10px !important; margin: 0 !important; gap: 5px !important; }}'
        f'.zapier-cmd-header-row {{ display: flex !important; align-items: center !important; justify-content: space-between !important; width: 100% !important; }}'
        f'.zapier-cmd-left {{ display: flex !important; align-items: center !important; gap: 6px !important; }}'
        f'.zapier-cmd-title {{ font-size: 15.5px !important; }}'
        f'.zapier-cmd-icon {{ width: 24px !important; height: 24px !important; border-radius: 6px !important; }}'
        f'.zapier-cmd-right {{ display: flex !important; align-items: center !important; gap: 6px !important; }}'
        f'.zapier-theme-btn {{ width: 28px !important; height: 28px !important; font-size: 12.5px !important; border-radius: 7px !important; }}'
        f'.zapier-exit-btn {{ padding: 4px 10px !important; font-size: 11.5px !important; border-radius: 7px !important; gap: 4px !important; }}'
        f'.zapier-exit-label-full {{ display: none !important; }}'
        f'.zapier-exit-label-short {{ display: inline !important; }}'
        f'.zapier-tmpl-full {{ display: none !important; }}'
        f'.zapier-tmpl-short {{ display: inline !important; }}'
        f'.zapier-cmd-center {{ display: flex !important; width: 100% !important; box-sizing: border-box !important; overflow-x: auto !important; -webkit-overflow-scrolling: touch !important; scrollbar-width: none !important; background: {pill_bg} !important; border: {pill_border} !important; border-radius: 8px !important; padding: 2px !important; gap: 2px !important; justify-content: space-between !important; }}'
        f'.zapier-cmd-center::-webkit-scrollbar {{ display: none !important; }}'
        f'.zapier-cmd-pill, .zapier-cmd-pill-active {{ padding: 4px 7px !important; font-size: 11px !important; flex: 1 1 auto !important; text-align: center !important; justify-content: center !important; white-space: nowrap !important; border-radius: 6px !important; }}'
        f'.zapier-pill-badge {{ font-size: 9px !important; padding: 1px 4px !important; }}'
        f'}}'
        f'</style>'
        f'<div class="zapier-cmd-bar">'
        f'<div class="zapier-cmd-header-row">'
        f'<div class="zapier-cmd-left">'
        f'<a href="https://bangai.netlify.app/#/dashboard" target="_top" class="zapier-cmd-brand">'
        f'<div class="zapier-cmd-icon"><span style="font-size:13px;line-height:1;color:#fffefb;">⚡</span></div>'
        f'<span class="zapier-cmd-title">Bang AI</span>'
        f'</a>'
        f'</div>'
        f'<div class="zapier-cmd-right">'
        f'<a href="{theme_toggle_url}" title="{toggle_theme_title}" class="zapier-theme-btn">{toggle_theme_icon}</a>'
        f'<a href="https://bangai.netlify.app/#/basic-templates" target="_top" class="zapier-exit-btn"><span class="zapier-exit-label-full">Exit Full Window</span><span class="zapier-exit-label-short">Exit</span> <span>↗</span></a>'
        f'</div>'
        f'</div>'
        f'<div class="zapier-cmd-center">'
        f'<a href="https://bangai.netlify.app/#/dashboard" target="_top" class="zapier-cmd-pill">Dashboard</a>'
        f'<a href="https://bangai.netlify.app/#/templates" target="_top" class="zapier-cmd-pill"><span class="zapier-tmpl-full">AI Templates</span><span class="zapier-tmpl-short">Templates</span> <span class="zapier-pill-badge">75S</span></a>'
        f'<a href="https://bangai.netlify.app/#/basic-templates" target="_top" class="zapier-cmd-pill-active">Stock Studio</a>'
        f'<a href="https://bangai.netlify.app/#/chat" target="_top" class="zapier-cmd-pill"><span>Chat</span> <span class="zapier-pill-badge">4.0</span></a>'
        f'</div>'
        f'</div>'
    )
    st.markdown(navbar_markup, unsafe_allow_html=True)
else:
    embedded_style = (
        "<style>"
        "div[data-testid='stMainBlockContainer'],"
        ".block-container {"
        "    padding-top: 2px !important;"
        "    margin-top: 0px !important;"
        "}"
        "div[class*='st-key-top_bar'] {"
        "    margin-top: 0px !important;"
        "    padding-top: 0px !important;"
        "}"
        ".mpt-brand {"
        "    margin-top: 0px !important;"
        "    padding-top: 0px !important;"
        "    margin-bottom: 2px !important;"
        "}"
        "div[data-testid='stMainBlockContainer'] > div[data-testid='stVerticalBlock'] {"
        "    gap: 0.35rem !important;"
        "}"
        "@media (max-width: 768px) {"
        "    div[data-testid='stMainBlockContainer'],"
        "    .block-container {"
        "        padding-top: 2px !important;"
        "        margin-top: 0px !important;"
        "    }"
        "    div[class*='st-key-top_bar'] {"
        "        margin-top: 0px !important;"
        "        padding-top: 0px !important;"
        "        margin-bottom: 2px !important;"
        "    }"
        "    .mpt-brand {"
        "        margin-top: 0px !important;"
        "        padding-top: 0px !important;"
        "        margin-bottom: 2px !important;"
        "    }"
        "}"
        "</style>"
    )
    st.markdown(embedded_style, unsafe_allow_html=True)

# 定义资源目录
font_dir = os.path.join(root_dir, "resource", "fonts")
song_dir = os.path.join(root_dir, "resource", "songs")
i18n_dir = os.path.join(root_dir, "webui", "i18n")
config_file = os.path.join(root_dir, "webui", ".streamlit", "webui.toml")
# 语言列表必须在会话状态初始化前可用，首次访问时才能把浏览器 locale 映射到
# 项目真正支持的语言；自动识别结果只进入当前会话，不修改全局配置。
locales = utils.load_locales(i18n_dir)
DEFAULT_CHATTERBOX_BASE_URL = "http://127.0.0.1:4123/v1"
DEFAULT_CHATTERBOX_MODEL = "chatterbox"
DEFAULT_CHATTERBOX_VOICES = ["default-Female"]
DEFAULT_KOKORO_BASE_URL = "http://127.0.0.1:8880/v1"
DEFAULT_KOKORO_MODEL = "kokoro"
# empty = ask the server for its voice list (GET {base_url}/audio/voices)
DEFAULT_KOKORO_VOICES: list[str] = []
DEFAULT_VOXCPM_BASE_URL = voice.VOXCPM_DEFAULT_BASE_URL
DEFAULT_VOXCPM_VOICE = voice.VOXCPM_DEFAULT_VOICE
VOXCPM_REFERENCE_AUDIO_SESSION_KEY = "voxcpm_reference_audio"
VOXCPM_REFERENCE_AUDIO_ERROR_SESSION_KEY = "voxcpm_reference_audio_error"
VOXCPM_PROMPT_AUDIO_SESSION_KEY = "voxcpm_prompt_audio"
VOXCPM_PROMPT_AUDIO_ERROR_SESSION_KEY = "voxcpm_prompt_audio_error"
VOXCPM_PROMPT_TEXT_SESSION_KEY = "voxcpm_prompt_text_input"
VOXCPM_HIGH_FIDELITY_SESSION_KEY = "voxcpm_high_fidelity_enabled"
VOXCPM_SEPARATE_PROMPT_AUDIO_SESSION_KEY = "voxcpm_separate_prompt_audio_enabled"
VOXCPM_PROMPT_EXAMPLE_MODE_SESSION_KEY = "voxcpm_prompt_example_mode"
ONBOARDING_TOUR_KEY = "bangai-onboarding-v2"
CUSTOM_LLM_ENDPOINT_ID = "custom"
VOICE_MODE_TTS = "tts"
VOICE_MODE_UPLOAD = "upload"
VOICE_MODE_NONE = "none"
LOOMLOOM_MAX_POLL_FAILURES = 5
# WebUI 按素材能力分组展示视频来源，但底层仍保存原有 video_source 值。
# AI 视频组与设置页共用同一业务顺序：合作服务商优先，并按秘塔、OFox、
# 胜算云、火山引擎排列；其余服务随后展示。这样两个入口的顺序一致，同时
# 不改变 config.toml、历史任务和 API 请求中的字段语义，旧用户无需迁移配置。
VIDEO_SOURCE_GROUPS = {
    "stock_video": ("pexels", "pixabay", "coverr"),
    "ai_video": (
        "metaso_minimax",
        "ofox",
        "loomloom",
        "volcengine_seedance",
        "wavespeed",
        "muapi",
    ),
    "ai_image": ("openai_image",),
    "local": ("local",),
}
# Upload-Post 的 API Key 与发布用户分别在两个页面管理，并且发布用户名称
# 不等于登录邮箱。集中维护入口可以避免多语言文案各自硬编码 URL 后发生偏差，
# 也方便用户从 WebUI 直接完成首次配置和后续账号维护。
UPLOAD_POST_API_KEYS_URL = "https://app.upload-post.com/api-keys"
UPLOAD_POST_MANAGE_USERS_URL = "https://app.upload-post.com/manage-users"
# 素材设置与视频来源说明共用推广入口，避免两个位置的链接参数不一致。
OFOX_REFERRAL_URL = (
    "https://ofox.ai/?utm_source=github"
    "&utm_medium=sponsorship&utm_content=moneyprinterturbo"
)
# “默认”是 WebUI 专用哨兵，不会写入 config.toml，也不会传给 FFmpeg。
# 后端在 video_codec 未配置时继续采用稳定的 libx264；单独保留该哨兵可以区分
# “跟随项目默认策略”和“用户明确固定 libx264”，便于未来安全调整默认策略。
DEFAULT_VIDEO_CODEC_OPTION = "__default__"
# LoomLoom 的能力接口只返回模型 ID 和展示名，不提供价格。这里仅维护用户确认过
# 的参考价，用于帮助选择模型；最终费用按实际模型调用结算。别名同时覆盖
# 当前展示名和常见模型 ID，未收录的新模型会自然返回空价格，不影响选择或报价。
LOOMLOOM_VIDEO_MODEL_PRICES = (
    (("veo31fast", "googleveo31fastpreview"), "￥0.700/秒", "￥0.700/秒"),
    (
        (
            "通义万相22图生视频fastlora",
            "通义万相22文生视频fastlora",
            "tongyiwanxiang22i2vfastlora",
            "tongyiwanxiang22t2vfastlora",
            "wanx22i2vfastlora",
            "wanx22t2vfastlora",
        ),
        "￥0.350–0.770/条",
        "￥0.350/条（480P）；￥0.770/条（720P）",
    ),
    (("即梦30文生视频720p", "jimeng30t2v720p"), "￥0.230/秒", "￥0.230/秒"),
    (("即梦30pro视频", "jimeng30pro视频", "jimeng30provideo"), "￥1.000/秒", "￥1.000/秒"),
    (("veo3", "googleveo3"), "￥1.400/秒", "￥1.400/秒"),
    (("veo31", "googleveo31"), "￥1.400/秒", "￥1.400/秒"),
    (
        ("klingv2", "可灵v2"),
        "￥10.00–20.00/条",
        "￥10.00/条（5 秒）；￥20.00/条（10 秒）",
    ),
    (
        ("klingv21master", "可灵v21master"),
        "￥10.00–20.00/条",
        "￥10.00/条（5 秒）；￥20.00/条（10 秒）",
    ),
    (
        ("viduq3pro",),
        "￥0.440–1.000/秒",
        "￥0.440/秒（540P）；￥0.940/秒（720P）；￥1.000/秒（1080P）",
    ),
)
DEFAULT_SUBTITLE_SETTINGS = {
    "subtitle_enabled": True,
    "font_name": "MicrosoftYaHeiBold.ttc",
    "subtitle_position": "bottom",
    "subtitle_display_mode": "sentence",
    "subtitle_animation": "none",
    "custom_position": 70.0,
    "text_fore_color": "#FFFFFF",
    "font_size": 60,
    "stroke_color": "#000000",
    "stroke_width": 1.5,
    "subtitle_background_enabled": False,
    "subtitle_background_color": "#000000",
    "rounded_subtitle_background": False,
}
LOCAL_MATERIAL_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".avi",
    ".flv",
    ".mkv",
    ".jpg",
    ".jpeg",
    ".png",
}
CUSTOM_AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
_FINAL_VIDEO_PATTERN = re.compile(
    r"^final-(?P<index>\d+)\.(?P<extension>mp4|mov|mkv|webm)$",
    re.IGNORECASE,
)
_DOWNLOAD_FILENAME_INVALID_PATTERN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_FILENAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {
        f"{prefix}{number}"
        for prefix in ("COM", "LPT")
        for number in range(1, 10)
    }
    # Win32 还会把 Latin-1 上标数字 ¹、²、³ 识别为设备编号。虽然这类主题
    # 很少见，但仍会导致 Windows 下载失败，因此与普通数字保留名统一处理。
    | {
        f"{prefix}{number}"
        for prefix in ("COM", "LPT")
        for number in ("¹", "²", "³")
    }
)
_RUNTIME_CONFIG_SECTIONS = {
    "app": config.app,
    "azure": config.azure,
    "chatterbox": config.chatterbox,
    "kokoro": config.kokoro,
    "elevenlabs": config.elevenlabs,
    "minimax_tts": config.minimax_tts,
    "siliconflow": config.siliconflow,
    "fish_audio": config.fish_audio,
    "voxcpm": config.voxcpm,
    "json2video": config.json2video,
    "ui": config.ui,
    "youtube_oauth": config.youtube_oauth,
    "bangai_credits": config.bangai_credits,
}
# 设置预设与密钥备份使用各自的文件标识。导入时先校验 schema 和版本，
# 避免把任务记录、config.toml 或其它 JSON 误当成本功能的导出文件。
SETTINGS_PRESET_SCHEMA = "moneyprinterturbo.settings-preset"
SETTINGS_PRESET_VERSION = 1
SETTINGS_PRESET_FILE_NAME = "moneyprinterturbo-settings.json"
KEY_BACKUP_SCHEMA = "moneyprinterturbo.key-backup"
KEY_BACKUP_VERSION = 1
KEY_BACKUP_FILE_NAME = "moneyprinterturbo-keys.json"
# 预设只描述生成参数。素材、配音和配乐都是本机文件路径，预设通常要在另一台
# 机器或另一个容器里导入，带上这些路径只会指向不存在的文件。
PRESET_EXCLUDED_PARAM_KEYS = frozenset(
    {
        "video_materials",
        "custom_audio_file",
        "bgm_file",
    }
)
# 密钥按配置项名称后缀识别。新增 Provider 只要沿用现有命名，就会自动进入
# 备份，不需要再维护第二份密钥清单。
CREDENTIAL_KEY_SUFFIXES = (
    "api_key",
    "api_keys",
    "api_token",
    "access_key",
    "secret_key",
    "speech_key",
)
# 只恢复密钥而不恢复配套配置项时，凭据仍然不可用。这些配套项与密钥一起备份。
CREDENTIAL_COMPANION_KEYS = {
    # Azure 语音必须同时知道区域。
    "azure": ("speech_region",),
    "json2video": ("split_long_audio", "use_cloudconvert", "cloudconvert_api_key"),
    # Provider 的额外字段由 Registry 声明，例如 Cloudflare AI Gateway 的
    # Account ID 和 Gateway ID。只恢复 API Key 而丢掉这些字段时，换到另一台
    # 机器后该 Provider 仍然无法调用。从 Registry 读取可以让以后新增的
    # Provider 自动进入备份，不需要在这里维护第二份字段清单。
    "app": tuple(
        provider.config_key(field.config_suffix)
        for provider in LLM_PROVIDER_REGISTRY
        for field in provider.extra_fields
    ),
}

NON_LLM_COMPANION_KEYS = {
    "app": ("upload_post_username",),
    "youtube_oauth": ("selected_channel_id", "default_privacy_status", "upload_mode"),
}
# 同一个密钥在不同面板可能使用各自的控件 key：音频面板直接编辑 Gemini 和
# MiMo 的 LLM 密钥。恢复备份时必须清除每一个别名，否则遗留的旧值
# 会在下一次 rerun 覆盖刚刚恢复的密钥。
CREDENTIAL_WIDGET_STATE_ALIASES = {
    ("app", "gemini_api_key"): ("gemini_api_key_input", "gemini_tts_api_key_input"),
    ("app", "mimo_api_key"): ("mimo_api_key_input", "mimo_tts_api_key_input"),
    ("json2video", "api_key"): ("json2video_api_key_input", "settings_json2video_api_key_input"),
    ("elevenlabs", "api_key"): ("elevenlabs_api_key_input", "settings_elevenlabs_api_key_input"),
    ("azure", "speech_key"): ("azure_speech_key_input", "settings_azure_speech_key_input"),
    ("azure", "speech_region"): ("azure_speech_region_input", "settings_azure_speech_region_input"),
}
# ui 分区只保存界面偏好，不含任何凭据，备份时整体跳过。
KEY_BACKUP_EXCLUDED_SECTIONS = frozenset({"ui", "bangai_credits"})


# -----------------------------------------------------------------------------
# 启动配置、会话状态与本地化
# -----------------------------------------------------------------------------


def _set_runtime_config(section_name, key, value):
    """
    更新 WebUI 配置，但不等待正在生成视频的后台任务。
    自动同步所有 widget alias 在 st.session_state 中的值，避免面板间互相覆盖。
    """
    config_section = _RUNTIME_CONFIG_SECTIONS.get(section_name)
    if config_section is None:
        if hasattr(config, section_name):
            config_section = getattr(config, section_name)
            _RUNTIME_CONFIG_SECTIONS[section_name] = config_section
        else:
            logger.warning(f"Unknown config section: {section_name}")
            return False
    updated = config.update_config_nonblocking(config_section, key, value)

    # 同步该配置项关联的所有前端控件输入框，防止切页或整页 rerun 时因残留旧值而覆盖新密钥
    aliases = CREDENTIAL_WIDGET_STATE_ALIASES.get((section_name, key), ())
    for alias in aliases:
        if isinstance(value, str):
            st.session_state[f"_synced_{alias}"] = None
            try:
                if st.session_state.get(alias) != value:
                    st.session_state[alias] = value
            except Exception:
                # Streamlit 不允许在已实例化的 widget 上修改 session_state，加入待同步队列在下次 rerun 渲染前生效
                pending = st.session_state.setdefault("_pending_widget_sync", {})
                pending[alias] = value

    if not updated:
        logger.debug(f"deferred WebUI config update: section={section_name}, key={key}")
    else:
        try:
            _save_runtime_config()
        except Exception:
            pass
    return updated


def _delete_runtime_config(section_name, key):
    """删除 WebUI 配置项；后台任务占用配置时延后执行。"""
    config_section = _RUNTIME_CONFIG_SECTIONS.get(section_name)
    if config_section is None:
        if hasattr(config, section_name):
            config_section = getattr(config, section_name)
            _RUNTIME_CONFIG_SECTIONS[section_name] = config_section
        else:
            logger.warning(f"Unknown config section: {section_name}")
            return False
    deleted = config.delete_config_nonblocking(config_section, key)
    if not deleted:
        logger.debug(f"deferred WebUI config delete: section={section_name}, key={key}")
    return deleted


def _save_runtime_config():
    """请求保存 WebUI 配置；后台任务占用配置时立即返回。"""
    saved = config.try_save_config()
    if not saved:
        logger.debug("deferred WebUI config save until active task completes")
    return saved


def _saved_ui_choice(key, options, default):
    """读取一个持久化选择，并把旧配置或手工编辑的非法值降级为默认值。"""
    options = list(options)
    saved = config.ui.get(key, default)
    numeric_default = isinstance(default, (int, float)) and not isinstance(
        default, bool
    )
    # bool 是 int 的子类，``True == 1``。手工把数值选项写成 TOML
    # 布尔值时必须拒绝，不能让它伪装成第一个数值 option。
    if numeric_default and isinstance(saved, bool):
        return default
    for option in options:
        if saved == option:
            # 返回 options 中的真实值，顺便把 TOML 1.0 等价归一化为
            # 整数选项 1，避免下游参数类型随配置写法漂移。
            return option

    # TOML 中的数值通常保留原类型；仍兼容用户手工写成字符串的情况。
    if numeric_default and isinstance(saved, str):
        try:
            converted = type(default)(saved)
        except (TypeError, ValueError):
            converted = None
        for option in options:
            if converted == option:
                return option
    return default


def _saved_ui_number(key, default, minimum, maximum, number_type=float):
    """读取并限幅持久化数值，避免非法配置破坏 Streamlit slider。"""
    try:
        saved = config.ui.get(key, default)
        if isinstance(saved, bool):
            raise ValueError("boolean is not a numeric setting")
        value = number_type(saved)
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("non-finite value")
    except (TypeError, ValueError, OverflowError):
        value = default
    return min(maximum, max(minimum, value))


def _saved_ui_bool(key, default):
    """兼容 TOML 布尔值和常见手工字符串，拒绝含义不明的旧值。"""
    value = config.ui.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def _saved_ui_color(key, default):
    """只把标准六位十六进制颜色传给 Streamlit color picker。"""
    value = str(config.ui.get(key, default) or "").strip()
    if re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        return value
    return default


def _saved_ui_text(key, default="", max_length=None):
    """读取持久化文本并遵守对应 WebUI 控件的长度上限。"""
    value = str(config.ui.get(key, default) or default)
    if max_length is not None:
        value = value[:max_length]
    return value


def _run_llm_read_operation(operation_name, operation):
    """
    使用稳定的当前 LLM 配置执行只读请求，并避免等待视频生成任务。

    能立即取得配置锁时继续沿用原来的互斥保护；锁已被后台视频任务持有时，
    全局配置在任务结束前不会发生变化，因此可以安全复制当前配置，并叠加页面
    尚未落盘的 Provider、模型和密钥。这样新文案使用界面中的最新选择，同时
    不会改变正在生成的视频任务。
    """
    with config.try_runtime_config_lock() as lock_acquired:
        # 配置层在复制全局值和叠加待更新值期间持有队列锁，因此快照只能看到
        # 更新前或更新后的完整状态，不会混用两组 Provider 参数。
        app_config_snapshot = config.snapshot_config_with_pending(config.app)
        if lock_acquired:
            return operation(app_config_snapshot)

    logger.info(
        f"run read-only LLM operation with active task configuration: "
        f"operation={operation_name}"
    )
    return operation(app_config_snapshot)


def _parse_chatterbox_voices(voices):
    # Chatterbox 是自托管服务，音色列表由用户在 WebUI 中手动输入。
    # 这里统一兼容 TOML 数组和输入框里的逗号分隔字符串，避免下拉框、
    # 试听按钮和后续生成流程使用不同格式导致状态不一致。
    if isinstance(voices, str):
        return [v.strip() for v in voices.split(",") if v.strip()]
    return [str(v).strip() for v in voices or [] if str(v).strip()]


def _sync_chatterbox_config_from_session_state():
    # Streamlit 的按钮会触发整页 rerun，而 Chatterbox 配置输入框位于
    # “试听语音合成”按钮之后。如果试听时只读取 config.chatterbox，可能拿不到
    # 用户刚在输入框里填入的 base_url/model/voices。先从 session_state 同步一次，
    # 可以保证按钮逻辑和输入框显示逻辑使用同一份最新配置。
    _set_runtime_config(
        "chatterbox",
        "base_url",
        (
            st.session_state.get(
                "chatterbox_base_url_input",
                config.chatterbox.get("base_url") or DEFAULT_CHATTERBOX_BASE_URL,
            )
            or ""
        ).strip(),
    )
    _set_runtime_config(
        "chatterbox",
        "api_key",
        st.session_state.get(
            "chatterbox_api_key_input", config.chatterbox.get("api_key", "")
        ),
    )
    _set_runtime_config(
        "chatterbox",
        "model_id",
        (
            st.session_state.get(
                "chatterbox_model_input",
                config.chatterbox.get("model_id") or DEFAULT_CHATTERBOX_MODEL,
            )
            or DEFAULT_CHATTERBOX_MODEL
        ).strip(),
    )
    _set_runtime_config(
        "chatterbox",
        "voices",
        _parse_chatterbox_voices(
            st.session_state.get(
                "chatterbox_voices_input",
                config.chatterbox.get("voices") or DEFAULT_CHATTERBOX_VOICES,
            )
        ),
    )


def _sync_kokoro_config_from_session_state():
    # 音色目录先于设置输入框渲染，先同步浏览器状态，确保本次 rerun 就使用
    # 新端点和手工音色配置，不必再操作一次控件。
    _set_runtime_config(
        "kokoro",
        "base_url",
        (
            st.session_state.get(
                "kokoro_base_url_input",
                config.kokoro.get("base_url") or DEFAULT_KOKORO_BASE_URL,
            )
            or ""
        ).strip(),
    )
    _set_runtime_config(
        "kokoro",
        "api_key",
        st.session_state.get(
            "kokoro_api_key_input", config.kokoro.get("api_key", "")
        ),
    )
    _set_runtime_config(
        "kokoro",
        "model_id",
        (
            st.session_state.get(
                "kokoro_model_input",
                config.kokoro.get("model_id") or DEFAULT_KOKORO_MODEL,
            )
            or DEFAULT_KOKORO_MODEL
        ).strip(),
    )
    _set_runtime_config(
        "kokoro",
        "voices",
        _parse_chatterbox_voices(
            st.session_state.get(
                "kokoro_voices_input",
                config.kokoro.get("voices") or DEFAULT_KOKORO_VOICES,
            )
        ),
    )


def _get_kokoro_voice_options(saved_voice_name: str) -> list[str]:
    """会话内短缓存远端目录，断线时保留上次选择，不把故障当成用户改音色。"""
    if config.kokoro.get("voices"):
        return voice.get_kokoro_voices()

    # 仅保留当前服务的一条缓存。更换端点/凭据立即重查，缓存不保存明文 Key；
    # 30 秒内的其他 UI 操作不重复阻塞 5 秒等待一个已知离线的服务。
    signature = (
        (config.kokoro.get("base_url") or "").strip().rstrip("/"),
        _credential_signature(config.kokoro.get("api_key", "")),
    )
    catalog = st.session_state.get("kokoro_voice_catalog", {})
    if catalog.get("signature") != signature:
        catalog = {"signature": signature, "voices": [], "checked_at": None}
    now = time.monotonic()
    if catalog["checked_at"] is None or now - catalog["checked_at"] >= 30:
        fetched = voice.get_kokoro_voices(fallback=False)
        catalog.update(checked_at=now, available=bool(fetched))
        if fetched:
            catalog["voices"] = fetched
        st.session_state["kokoro_voice_catalog"] = catalog

    options = list(catalog["voices"])
    if not catalog["available"]:
        st.warning(tr("Kokoro Voices Unavailable"))
        # 首次打开时可能没有缓存，仍保留配置文件中的真实选择；恢复连接后
        # 只有成功返回的新目录才能判定某个旧音色确实已被服务器删除。
        if voice.is_kokoro_voice(saved_voice_name) and saved_voice_name not in options:
            options.insert(0, saved_voice_name)
    return options or [f"kokoro:{voice.KOKORO_DEFAULT_VOICE}"]


def _detect_audio_mime(audio_file: str, audio_bytes: bytes) -> str:
    # 有些 OpenAI-compatible TTS 服务，例如 travisvn/chatterbox-tts-api，
    # 即使请求 response_format=mp3，也会返回 WAV 内容。WebUI 试听如果固定
    # 使用 audio/mp3，浏览器可能无法播放，因此这里按文件头识别真实格式。
    header = audio_bytes[:12]
    if header.startswith(b"RIFF") and header[8:12] == b"WAVE":
        return "audio/wav"
    if header.startswith(b"ID3") or header[:2] in (
        b"\xff\xfb",
        b"\xff\xf3",
        b"\xff\xf2",
    ):
        return "audio/mp3"
    if header.startswith(b"OggS"):
        return "audio/ogg"
    ext = os.path.splitext(audio_file)[1].lower()
    return {
        ".wav": "audio/wav",
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
        ".ogg": "audio/ogg",
        ".flac": "audio/flac",
    }.get(ext, "audio/mp3")


def _build_uploaded_file_path(uploaded_file, target_dir, allowed_extensions, prefix):
    """为浏览器上传文件生成受控的服务端保存路径。"""
    original_name = os.path.basename(str(uploaded_file.name or ""))
    extension = os.path.splitext(original_name)[1].lower()
    if extension not in allowed_extensions:
        logger.warning(
            f"reject unsupported uploaded file extension: {original_name or '<empty>'}"
        )
        raise ValueError("unsupported uploaded file type")

    normalized_target_dir = os.path.realpath(target_dir)
    utils.safe_makedirs(normalized_target_dir, exist_ok=True)
    # 不复用浏览器传入的文件名，避免路径分隔符、控制字符或同名覆盖。UUID 只用于
    # 服务端落盘，不改变用户在上传控件中看到的原始名称。
    file_path = os.path.realpath(
        os.path.join(normalized_target_dir, f"{prefix}-{uuid4().hex}{extension}")
    )
    if os.path.commonpath([normalized_target_dir, file_path]) != normalized_target_dir:
        logger.warning(f"invalid uploaded file path: {file_path}")
        raise ValueError("invalid uploaded file path")
    return file_path


def _initialize_session_state():
    """集中初始化跨 rerun 保留的页面状态。"""
    if not st.session_state.get("cross_post_recovery_checked"):
        # WebUI 可以不经过 FastAPI 独立运行，因此也需要在首次会话初始化时处理
        # 进程重启留下的发布状态。恢复失败时不写标记，后续 rerun 会再次尝试。
        recovered = tm.recover_interrupted_cross_posts()
        if recovered is not None:
            st.session_state["cross_post_recovery_checked"] = True

    saved_ui_language = config.ui.get("language", "")
    browser_locale = st.context.locale
    initial_ui_language = utils.resolve_ui_language(
        saved_language=saved_ui_language,
        browser_locale=browser_locale,
        supported_languages=locales.keys(),
    )

    defaults = {
        "video_subject": "",
        "video_script": "",
        "video_terms": "",
        "paragraph_number_input": _saved_ui_number(
            "paragraph_number",
            1,
            llm.MIN_SCRIPT_PARAGRAPH_NUMBER,
            llm.MAX_SCRIPT_PARAGRAPH_NUMBER,
            int,
        ),
        "video_script_prompt": _saved_ui_text(
            "video_script_prompt",
            max_length=llm.MAX_SCRIPT_PROMPT_LENGTH,
        ),
        "custom_system_prompt": _saved_ui_text(
            "custom_system_prompt",
            llm.DEFAULT_SCRIPT_SYSTEM_PROMPT,
            llm.MAX_SCRIPT_SYSTEM_PROMPT_LENGTH,
        ),
        "match_materials_to_script": bool(
            config.app.get("match_materials_to_script", False)
        ),
        "auto_timeline_sync": bool(
            config.app.get("auto_timeline_sync", True)
        ),
        "custom_bgm_file_input": _saved_ui_text("custom_bgm_file"),
        "sonilo_bgm_prompt_input": _saved_ui_text(
            "sonilo_bgm_prompt",
            max_length=sonilo_service.MAX_PROMPT_LENGTH,
        ),
        "elevenlabs_music_prompt_input": _saved_ui_text(
            "elevenlabs_music_prompt",
            max_length=elevenlabs_music_service.MAX_PROMPT_LENGTH,
        ),
        "subtitle_enabled_checkbox": _saved_ui_bool("subtitle_enabled", True),
        "stroke_color_picker": _saved_ui_color("stroke_color", "#000000"),
        "stroke_width_slider": _saved_ui_number(
            "stroke_width", 1.5, 0.0, 10.0
        ),
        "loomloom_candidate_count": _saved_ui_number(
            "loomloom_candidate_count",
            3,
            1,
            loomloom.MAX_SCRIPT_CANDIDATES,
            int,
        ),
        "loomloom_script_duration_seconds": _saved_ui_number(
            "loomloom_script_duration_seconds", 60, 10, 600, int
        ),
        "ui_language": initial_ui_language,
        # 已落盘的本地素材允许用户只修改文案后继续复用。
        "local_video_materials": [],
        # 生成按钮回调先登记任务，使顶部入口能立即显示运行中数量。
        "active_generation_tasks": {},
        # 最近一次从当前页面提交的任务。生成改为后台执行后，页面 Fragment
        # 通过这个 ID 查询状态；刷新时不再依赖正在执行的旧页面脚本。
        "current_generation_task_id": "",
        # LoomLoom 询价与执行必须跨 Streamlit rerun 保留完全相同的输入和
        # clientRequestId，避免网络重试产生重复付费任务。
        "loomloom_script_batch": None,
        "loomloom_script_quote": None,
        "loomloom_script_input_signature": "",
        "loomloom_client_request_id": "",
        "loomloom_run_id": "",
        "loomloom_run_status": "",
        "loomloom_run_error": "",
        "loomloom_poll_failure_count": 0,
        "loomloom_poll_retry_after": 0.0,
        "loomloom_poll_paused": False,
        "loomloom_script_candidates": (),
        "loomloom_candidate_errors": (),
        "loomloom_selected_candidate": 0,
        "loomloom_video_batch": None,
        "loomloom_video_quote": None,
        "loomloom_video_input_signature": "",
        "loomloom_video_client_request_id": "",
        "loomloom_video_confirm_charge": False,
        "loomloom_video_quote_error_signature": "",
        "loomloom_video_quote_error": "",
        "loomloom_video_capability": None,
        "loomloom_video_capability_fingerprint": "",
        "loomloom_video_capability_load_attempt": "",
        "loomloom_video_capability_error": "",
        "loomloom_video_model_id": "",
        # 文案或完整配音刚生成时，在视频数量控件创建前消费这个摘要并自动
        # 填入推荐素材数；消费后即清空，避免覆盖用户后续手动调整。
        "loomloom_video_scene_autofill_digest": "",
        "wavespeed_confirm_charge": False,
        "volcengine_seedance_confirm_charge": False,
        "ofox_confirm_charge": False,
        "metaso_minimax_confirm_charge": False,
        "muapi_confirm_charge": False,
        # AI 视频按素材段计费，默认只生成一段，用户确认效果后再主动增加数量。
        "loomloom_video_scene_count": _saved_ui_number(
            "loomloom_video_scene_count",
            1,
            1,
            loomloom.MAX_VIDEO_SCENES,
            int,
        ),
    }
    for key, value in defaults.items():
        st.session_state.setdefault(key, value)


_initialize_session_state()


def tr(key):
    loc = locales.get(st.session_state["ui_language"], {})
    value = loc.get("Translation", {}).get(key)
    if value is not None:
        return value
    # 新功能优先维护中英文。其它语言缺少单项翻译时统一回退英文，避免在多个
    # locale 中复制相同英文后长期失去同步；英文也没有该键时才显示原始 key。
    return locales.get("en", {}).get("Translation", {}).get(key, key)


# -----------------------------------------------------------------------------
# 任务管理：历史扫描、运行状态、参数恢复与列表交互
# -----------------------------------------------------------------------------


def _format_task_time(timestamp):
    if not timestamp:
        return "-"
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")


def _format_task_subject(subject, max_length=30):
    subject = str(subject or "").replace("\n", " ").strip()
    if len(subject) <= max_length:
        return subject or "-"
    return f"{subject[:max_length]}..."


def _safe_load_task_script(task_path):
    script_file = os.path.join(task_path, "script.json")
    if not os.path.isfile(script_file):
        return {}

    try:
        with open(script_file, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"failed to read task script data: {script_file}, {e}")
        return {}


def _find_final_task_video(task_path: str) -> str:
    """
    返回任务目录中序号最小的最终成片。
    """
    try:
        files = os.listdir(task_path)
    except OSError:
        return ""

    candidates = []
    for file_name in files:
        match = _FINAL_VIDEO_PATTERN.fullmatch(file_name)
        if match:
            # Must be a real final-X video, not a MoviePy audio temp file
            if "TEMP_MPY" not in file_name and not file_name.endswith(".tmp"):
                file_full = os.path.join(task_path, file_name)
                try:
                    if os.path.getsize(file_full) > 1024:
                        candidates.append((int(match.group("index")), file_name))
                except OSError:
                    pass

    if not candidates:
        return ""

    _, file_name = min(candidates, key=lambda item: item[0])
    return os.path.join(task_path, file_name)


def _build_restore_upload_requirements(params: Mapping) -> dict:
    """
    记录历史任务中无法由 Streamlit 自动恢复的上传文件依赖。

    浏览器不允许程序重新填充 file_uploader，因此恢复任务时需要单独记录本地
    素材和自定义音频依赖，并在用户重新生成前检查是否已经主动补充或替换。
    """
    return {
        "local_materials": params.get("video_source") == "local",
        "custom_audio": bool(params.get("custom_audio_file")),
        "original_voice_name": params.get("voice_name") or "",
    }


def _get_unmet_restore_upload_requirements(
    requirements: Mapping | None,
    *,
    video_source: str,
    voice_name: str,
    has_local_materials: bool,
    has_custom_audio: bool,
    voice_mode: str | None = None,
) -> set[str]:
    """返回当前表单仍未满足的历史上传文件依赖。"""
    requirements = requirements or {}
    unmet = set()

    if (
        requirements.get("local_materials")
        and video_source == "local"
        and not has_local_materials
    ):
        unmet.add("local_materials")

    if requirements.get("custom_audio") and not has_custom_audio:
        if voice_mode is not None:
            # 新版 WebUI 使用显式配音方式。用户切换到自动配音或无配音，表示
            # 已主动替换历史上传音频；只有继续选择上传模式时才要求重新上传。
            if voice_mode == VOICE_MODE_UPLOAD:
                unmet.add("custom_audio")
        elif voice_name == requirements.get("original_voice_name", ""):
            # 保留旧调用方按音色判断的兼容行为，避免影响 API 和已有测试工具。
            unmet.add("custom_audio")

    return unmet


def _queue_task_restore(task_id):
    # 任务列表运行在 fragment 中，不能直接修改已经创建的主表单控件状态。
    # 这里只记录候选任务并触发整页 rerun，确认和参数恢复由主页面统一处理。
    st.session_state["task_restore_candidate_id"] = task_id
    st.session_state["task_manager_popover_nonce"] = (
        st.session_state.get("task_manager_popover_nonce", 0) + 1
    )
    st.rerun(scope="app")


def _normalize_task_state(state):
    if state in (
        const.TASK_STATE_COMPLETE,
        const.TASK_STATE_FAILED,
        const.TASK_STATE_PROCESSING,
    ):
        return state
    str_s = str(state or "").strip().lower()
    if str_s in ("complete", "success", "done", "finished", "1"):
        return const.TASK_STATE_COMPLETE
    if str_s in ("failed", "error", "-1"):
        return const.TASK_STATE_FAILED
    if str_s in ("processing", "running", "started", "2"):
        return const.TASK_STATE_PROCESSING
    if str_s in ("queued", "waiting", "pending"):
        return "queued"
    try:
        return int(state)
    except (TypeError, ValueError):
        return state


def _active_generation_tasks():
    tasks = st.session_state.setdefault("active_generation_tasks", {})
    if not isinstance(tasks, dict):
        tasks = {}
        st.session_state["active_generation_tasks"] = tasks
    return tasks


def _add_active_generation_task(task_id, subject=None):
    tasks = _active_generation_tasks()
    task = tasks.setdefault(task_id, {})
    task["subject"] = subject or task.get("subject") or task_id
    task["mtime"] = task.get("mtime") or datetime.now().timestamp()


def _remove_active_generation_task(task_id):
    tasks = _active_generation_tasks()
    if task_id in tasks:
        del tasks[task_id]
    if st.session_state.get("pending_generation_task_id") == task_id:
        del st.session_state["pending_generation_task_id"]


def _prepare_generation_task():
    # st.button 的 on_click 会在页面脚本重新执行前触发。这里提前生成任务 ID，
    # 顶部任务管理入口就能在同一次 rerun 中显示“生成中”数量。
    task_id = str(uuid4())
    st.session_state["pending_generation_task_id"] = task_id
    subject = st.session_state.get("video_subject") or st.session_state.get(
        "video_script"
    )
    _add_active_generation_task(task_id, subject=subject)


def _task_state_label(state, has_video):
    normalized_state = _normalize_task_state(state)
    if normalized_state == const.TASK_STATE_COMPLETE:
        return tr("Task Status Complete")
    if normalized_state == const.TASK_STATE_FAILED:
        return tr("Task Status Failed")
    if normalized_state == const.TASK_STATE_PROCESSING:
        return tr("Task Status Processing")
    if normalized_state == "queued":
        return "Queued"
    if has_video:
        return tr("Task Status Complete")
    return tr("Task Status History")


def _task_state_filter_key(task):
    normalized_state = _normalize_task_state(task.get("state"))
    if normalized_state in (const.TASK_STATE_PROCESSING, "queued"):
        return "processing"
    if normalized_state == const.TASK_STATE_FAILED:
        return "failed"
    if normalized_state == const.TASK_STATE_COMPLETE or task["video_file"]:
        return "complete"
    return "history"


_history_task_meta_cache = {}
_last_volume_reload_ts = 0.0


def _maybe_reload_cloud_volume(min_interval=30.0):
    global _last_volume_reload_ts
    import time
    # NEVER reload volume if a generation task is actively running or queued in this process!
    # Reloading during active generation wipes uncommitted local files, causes FUSE EPERM,
    # and corrupts audio/video render pipelines.
    try:
        from app.services import webui_task
        if webui_task.has_active_tasks():
            return
    except Exception:
        pass

    now = time.time()
    if now - _last_volume_reload_ts < min_interval:
        return
    _last_volume_reload_ts = now
    if os.path.exists("/root/storage"):
        try:
            import modal
            modal.Volume.from_name("bangai-storage").reload()
        except Exception as e:
            logger.debug(f"modal volume reload skipped: {e}")


def _maybe_commit_cloud_volume():
    if os.path.exists("/root/storage"):
        try:
            import modal
            modal.Volume.from_name("bangai-storage").commit()
        except Exception as e:
            logger.debug(f"modal volume commit skipped: {e}")


def _scan_history_tasks(limit=30):
    tasks_root = utils.task_dir()
    if not os.path.isdir(tasks_root):
        return []

    # 任务管理 fragment 定时刷新。先只读取低成本的目录元数据并截取最近
    # 的任务，使用缓存避免反复解析已完成任务的 script.json 和视频列表。
    task_entries = []
    try:
        with os.scandir(tasks_root) as entries:
            for entry in entries:
                try:
                    if entry.name.startswith(".") or not entry.is_dir(
                        follow_symlinks=False
                    ):
                        continue
                    task_entries.append(
                        (
                            entry.stat(follow_symlinks=False).st_mtime,
                            entry.name,
                            entry.path,
                        )
                    )
                except OSError as e:
                    logger.debug(f"skip unavailable task directory: {entry.path}, {e}")
    except OSError as e:
        logger.warning(f"failed to scan task directory: {tasks_root}, {e}")
        return []

    task_entries.sort(key=lambda item: item[0], reverse=True)
    active_uid = utils.get_current_user_id()
    tasks = []
    for mtime, name, task_path in task_entries[:limit]:
        cache_key = (active_uid, task_path, mtime)
        cached_info = _history_task_meta_cache.get(cache_key)
        # Only use cached metadata if task is completed or failed; processing tasks must always query live state
        if cached_info is not None and cached_info.get("state") not in (const.TASK_STATE_PROCESSING, "processing", "queued"):
            tasks.append(cached_info)
            continue

        script_data = _safe_load_task_script(task_path)
        params_data = script_data.get("params", {}) if script_data else {}
        video_file = _find_final_task_video(task_path)
        subject = (
            params_data.get("video_subject")
            or script_data.get("script", "")[:40]
            or name
        )
        state_data = {}
        state_file = os.path.join(task_path, "state.json")
        if os.path.isfile(state_file):
            try:
                with open(state_file, "r", encoding="utf-8") as sf:
                    state_data = json.load(sf)
            except Exception:
                pass

        # Strict multi-tenant isolation: verify task belongs to active_uid
        task_user_id = str(params_data.get("user_id") or state_data.get("user_id") or "").strip()
        if task_user_id and active_uid and task_user_id != active_uid:
            continue

        # Determine actual state from video_file and state.json
        disk_raw_state = state_data.get("state")
        raw_error = str(state_data.get("error") or "").strip()
        now_ts = time.time()
        task_updated_at = mtime
        raw_updated = state_data.get("updated_at")
        if raw_updated:
            try:
                task_updated_at = float(raw_updated)
            except (ValueError, TypeError):
                task_updated_at = mtime
        task_age = now_ts - task_updated_at

        # Watchdog: tasks inactive for over 15 mins without video must not be stuck in processing
        is_stuck_zombie = (
            not video_file
            and disk_raw_state in (const.TASK_STATE_PROCESSING, "processing", "queued")
            and task_age > 900
        )
        is_failed = bool(
            disk_raw_state in (const.TASK_STATE_FAILED, "failed", -1)
            or (raw_error and not video_file)
            or is_stuck_zombie
        )

        if video_file:
            task_state = const.TASK_STATE_COMPLETE
            task_progress = 100
        elif is_failed:
            task_state = const.TASK_STATE_FAILED
            task_progress = 0
            if not raw_error and is_stuck_zombie:
                raw_error = "Task timed out: worker container terminated or stalled. Please retry or click Remake."
        elif disk_raw_state in (const.TASK_STATE_PROCESSING, "processing", "queued"):
            task_state = const.TASK_STATE_PROCESSING
            task_progress = max(5, int(state_data.get("progress", 5) or 5))
        elif disk_raw_state in (const.TASK_STATE_COMPLETE, "complete"):
            task_state = const.TASK_STATE_COMPLETE
            task_progress = 100
        else:
            task_state = None
            task_progress = 0

        task_item = {
            "task_id": name,
            "subject": subject,
            "state": task_state,
            "progress": task_progress,
            "error": raw_error,
            "mtime": mtime,
            "task_path": task_path,
            "video_file": video_file,
            "source": "history",
            "youtube_url": state_data.get("youtube_url", ""),
            "youtube_channel_title": state_data.get("youtube_channel_title", ""),
        }
        if task_state in (const.TASK_STATE_COMPLETE, const.TASK_STATE_FAILED):
            _history_task_meta_cache[cache_key] = task_item
        tasks.append(task_item)

    return tasks


def _collect_task_summaries(limit=20):
    history_tasks = {task["task_id"]: task for task in _scan_history_tasks(limit=50)}

    try:
        runtime_tasks, _ = sm.state.get_all_tasks(1, 50)
    except Exception as e:
        logger.warning(f"failed to load runtime tasks: {e}")
        runtime_tasks = []

    active_uid = utils.get_current_user_id()
    for task in runtime_tasks:
        task_id = task.get("task_id", "")
        if not task_id:
            continue
        # Multi-tenant isolation: Only display runtime tasks that belong to the active user
        task_uid = str(task.get("user_id") or "").strip()
        if not task_uid or not active_uid or task_uid != active_uid:
            continue

        task_path = os.path.join(utils.task_dir(), task_id)
        history_task = history_tasks.get(task_id, {})
        video_files = task.get("videos") or []
        video_file = (
            video_files[0] if video_files else history_task.get("video_file", "")
        )
        subject = (
            task.get("video_subject")
            or history_task.get("subject")
            or (task.get("script", "")[:40] if task.get("script") else "")
            or task_id
        )

        history_tasks[task_id] = {
            "task_id": task_id,
            "subject": subject,
            "state": task.get("state"),
            "cross_post_state": task.get("cross_post_state"),
            "progress": int(task.get("progress", 0) or 0),
            "error": task.get("error", "") or history_task.get("error", ""),
            "mtime": os.path.getmtime(task_path)
            if os.path.isdir(task_path)
            else history_task.get("mtime", 0),
            "task_path": task_path,
            "video_file": video_file,
            "source": "runtime",
            "youtube_url": task.get("youtube_url") or history_task.get("youtube_url", ""),
            "youtube_channel_title": task.get("youtube_channel_title") or history_task.get("youtube_channel_title", ""),
        }

    for task_id, active_task in _active_generation_tasks().items():
        history_task = history_tasks.get(task_id, {})
        if history_task and _task_state_filter_key(history_task) in {
            "complete",
            "failed",
        }:
            # 会话中的 active 标记只负责覆盖任务刚提交到状态存储前的极短窗口。
            # 后台任务结束后必须以真实终态为准，不能把失败任务重新显示为生成中。
            continue

        live_t = None
        try:
            live_t = sm.state.get_task(task_id)
        except Exception:
            pass

        live_prog = 5
        if live_t and live_t.get("progress") is not None:
            live_prog = int(live_t.get("progress"))
        elif history_task.get("progress"):
            live_prog = int(history_task.get("progress"))

        task_path = os.path.join(utils.task_dir(), task_id)
        history_tasks[task_id] = {
            "task_id": task_id,
            "subject": active_task.get("subject")
            or history_task.get("subject")
            or task_id,
            "state": const.TASK_STATE_PROCESSING,
            "progress": max(5, live_prog),
            "error": (live_t or {}).get("error", "") or history_task.get("error", ""),
            "mtime": active_task.get("mtime")
            or history_task.get("mtime", datetime.now().timestamp()),
            "task_path": task_path,
            "video_file": history_task.get("video_file", ""),
            "source": "active",
            "youtube_url": history_task.get("youtube_url", ""),
            "youtube_channel_title": history_task.get("youtube_channel_title", ""),
        }

    # Sync live state and real-time progress for all tasks currently marked as processing
    for t_id, item in history_tasks.items():
        if _task_state_filter_key(item) == "processing":
            live_entry = sm.state.get_task(t_id)
            if live_entry:
                if live_entry.get("progress") is not None:
                    item["progress"] = max(item.get("progress", 0), int(live_entry["progress"]))
                if live_entry.get("state") in (const.TASK_STATE_COMPLETE, const.TASK_STATE_FAILED):
                    item["state"] = live_entry["state"]
                    if live_entry.get("error"):
                        item["error"] = live_entry["error"]
                videos_list = live_entry.get("videos")
                if isinstance(videos_list, (list, tuple)) and len(videos_list) > 0:
                    item["video_file"] = str(videos_list[0])

    tasks = list(history_tasks.values())
    return sorted(tasks, key=lambda item: item.get("mtime", 0), reverse=True)[:limit]


def _is_headless_server():
    # Docker 或无桌面的服务器部署中，WebUI 进程接触不到用户的桌面环境：
    # xdg-open / webbrowser 只会在容器内静默失败。此时应改为浏览器内预览
    # 视频、以路径提示代替打开目录。macOS/Windows 桌面部署不受影响。
    if sys.platform == "darwin" or sys.platform.startswith("win"):
        return False
    return not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _open_task_path(task_path):
    tasks_root = os.path.abspath(utils.task_dir())
    normalized_path = os.path.abspath(task_path)
    if not normalized_path.startswith(tasks_root + os.sep):
        logger.warning(f"invalid task folder path: {normalized_path}")
        return
    if not os.path.isdir(normalized_path):
        return
    if _is_headless_server():
        # storage 目录通常以卷挂载映射回宿主机，提示相对路径即可定位文件。
        rel_path = os.path.relpath(normalized_path, os.path.dirname(tasks_root))
        st.toast(f"{tr('Open Task Folder')}: ./storage/{rel_path}", icon="📂")
        return
    webbrowser.open(f"file://{normalized_path}")


def _open_task_video(video_file, task=None):
    tasks_root = os.path.abspath(utils.task_dir())
    normalized_file = os.path.abspath(video_file)

    # 视频路径来自任务目录扫描或运行期状态。这里仍然限制只能打开任务目录
    # 内的文件，避免 UI 操作被异常路径扩展成任意本地文件打开能力。
    if not normalized_file.startswith(tasks_root + os.sep):
        logger.warning(f"invalid task video path: {normalized_file}")
        return
    if not os.path.isfile(normalized_file):
        logger.warning(f"task video does not exist: {normalized_file}")
        return

    task_id = os.path.basename(os.path.dirname(normalized_file))
    subject = (task or {}).get("subject") or task_id

    # 统一在网页端触发置顶内嵌播放和全局弹窗预览，确保用户无需向下滚动查找
    st.session_state["task_preview_video_file"] = normalized_file
    st.session_state["active_video_preview_dialog"] = {
        "video_file": normalized_file,
        "task_id": task_id,
        "subject": subject,
        "task": task or {},
    }


def _delete_task(task_id, task_path=None, task_state=None):
    """一键彻底删除任务，支持强制取消卡住或正在生成的任务，并清理云持久化卷及本地磁盘。"""
    try:
        if task_id in st.session_state.get("_active_generation_tasks", {}):
            _remove_active_generation_task(task_id)
        if st.session_state.get("current_generation_task_id") == task_id:
            st.session_state.pop("current_generation_task_id", None)
        if st.session_state.get(f"handled_generation_task_id") == task_id:
            st.session_state.pop("handled_generation_task_id", None)
    except Exception:
        pass

    try:
        if hasattr(sm.state, "delete_task"):
            sm.state.delete_task(task_id)
    except Exception as e:
        logger.debug(f"sm.state.delete_task note: {e}")

    # Remove all cached entries for this task from metadata cache
    to_evict = [k for k in list(_history_task_meta_cache.keys()) if task_id in str(k)]
    for k in to_evict:
        _history_task_meta_cache.pop(k, None)

    storage_root = os.path.abspath(os.path.join(utils.root_dir(), "storage"))
    normalized_path = os.path.abspath(task_path) if task_path else ""

    # Locate and delete all candidate task directories across storage partitions
    import glob
    candidates = []
    if normalized_path and os.path.isdir(normalized_path):
        candidates.append(normalized_path)
    candidates += glob.glob(os.path.join(storage_root, "users", "*", "tasks", str(task_id)))
    candidates += glob.glob(os.path.join(storage_root, "tasks", str(task_id)))

    deleted = False
    for c_dir in set(candidates):
        if os.path.isdir(c_dir):
            try:
                shutil.rmtree(c_dir)
                deleted = True
            except Exception as rm_e:
                logger.warning(f"failed to rmtree {c_dir}: {rm_e}")

    try:
        import modal
        modal.Volume.from_name("bangai-storage").commit()
    except Exception:
        pass

    logger.info(f"Permanently deleted task: {task_id}")
    return True


def _count_processing_tasks(tasks):
    # 顶部任务管理入口只需要展示“生成中”任务数量。
    # 这里复用内部状态 key 判断，避免依赖多语言展示文案导致不同语言下统计不一致。
    processing_task_ids = {
        task["task_id"]
        for task in tasks
        if _task_state_filter_key(task) == "processing"
    }
    return len(processing_task_ids)


def _task_manager_label(processing_count):
    label = tr("Task Manager")
    if processing_count <= 0:
        return label
    return f"{label} · {processing_count}"


def _build_video_download_name(subject, index, total):
    """根据视频主题生成跨平台安全的下载文件名。"""
    safe_subject = _DOWNLOAD_FILENAME_INVALID_PATTERN.sub(" ", str(subject or ""))
    safe_subject = re.sub(r"\s+", " ", safe_subject).strip(" .")[:80].rstrip(" .")
    if not safe_subject:
        safe_subject = "video"
    # Win32 在识别设备名时会忽略扩展名前的尾随空格和句点。与背景音乐上传
    # 的现有规则保持一致，避免 ``CON .topic`` 绕过保留名保护。
    windows_basename = safe_subject.split(".", 1)[0].rstrip(" .").upper()
    if windows_basename in _WINDOWS_RESERVED_FILENAMES:
        safe_subject = f"_{safe_subject}"

    suffix = f"-{index}" if total > 1 else ""
    return f"{safe_subject}{suffix}.mp4"


def _dismiss_youtube_upload_dialog():
    st.session_state.pop("active_yt_task_dialog", None)


@st.dialog(tr("Upload to YouTube"), width="large", on_dismiss=_dismiss_youtube_upload_dialog)
def _render_youtube_upload_dialog(task):
    task_id = task["task_id"]
    subject = task.get("subject", task_id)
    video_file = task.get("video_file", "")
    task_path = task.get("task_path", "")

    current_uid = (
        st.session_state.get("bangai_user_id", "")
        or utils.get_current_user_id()
        or config.get_active_user_id()
    )
    current_token = st.session_state.get("bangai_token", "")
    current_email = st.session_state.get("bangai_email", "")

    if current_uid:
        youtube_oauth.youtube_oauth_service.save_user_credentials(
            user_id=current_uid, token=current_token, email=current_email
        )

    st.markdown(f"### 🎬 {tr('Upload to YouTube')}")
    st.caption(f"Task ID: `{task_id}` · Subject: **{subject}**")

    # 1. Preview Player
    if video_file and os.path.isfile(video_file):
        st.video(video_file)
    else:
        st.error("Video file is missing or not yet generated.")
        return

    # 2. Channel Selector
    channels = youtube_oauth.youtube_oauth_service.fetch_connected_channels(user_id=current_uid)
    if not channels:
        st.warning("⚠️ No connected YouTube channels found for your account.")
        st.info("Please connect your YouTube channel in your [BangAI Profile](https://bangai.netlify.app/#/profile). Once connected, return here and click refresh.")
        if st.button("🔄 Refresh Channels", key=f"yt_dlg_refresh_{task_id}"):
            youtube_oauth.youtube_oauth_service.fetch_connected_channels(force_refresh=True, user_id=current_uid)
            st.rerun()
        return

    channel_ids = [c["channelId"] for c in channels]
    saved_cid = config.youtube_oauth.get("selected_channel_id", "")
    if not saved_cid or saved_cid not in channel_ids:
        default_ch = next((c for c in channels if c.get("isDefault")), channels[0])
        saved_cid = default_ch["channelId"]

    def _dlg_ch_format(cid):
        for c in channels:
            if c["channelId"] == cid:
                t = c.get("channelTitle", "Channel")
                s = c.get("subscriberCount", "0")
                d = " ★ [Default]" if c.get("isDefault") else ""
                w = " ⚠️ (Expired)" if c.get("needsReconnect") else ""
                return f"{t} ({s} subs){d}{w}"
        return cid

    target_cid = st.selectbox(
        "Target YouTube Channel",
        options=channel_ids,
        index=channel_ids.index(saved_cid) if saved_cid in channel_ids else 0,
        format_func=_dlg_ch_format,
        key=f"yt_dlg_channel_{task_id}",
    )

    # 3. Editable Fields
    script_data = _safe_load_task_script(task_path)
    params_data = script_data.get("params", {}) if script_data else {}
    initial_title = params_data.get("video_subject") or subject or "AI Generated Video"
    initial_desc = script_data.get("script", "") if script_data else ""
    initial_terms = params_data.get("video_terms", "") or ""
    if isinstance(initial_terms, list):
        initial_terms = ", ".join(initial_terms)

    yt_title = st.text_input("Title (max 100 characters)", value=initial_title[:100], max_chars=100, key=f"yt_dlg_inp_title_{task_id}")
    yt_desc = st.text_area("Description (automatic #Shorts tag will be appended)", value=initial_desc, height=100, key=f"yt_dlg_inp_desc_{task_id}")
    yt_tags = st.text_input("Tags (comma separated)", value=initial_terms, key=f"yt_dlg_inp_tags_{task_id}")

    col_p, col_k = st.columns(2)
    with col_p:
        saved_p = config.youtube_oauth.get("default_privacy_status", "public")
        p_opts = ["public", "unlisted", "private"]
        yt_privacy = st.selectbox(
            "Privacy",
            options=p_opts,
            index=p_opts.index(saved_p) if saved_p in p_opts else 0,
            key=f"yt_dlg_inp_privacy_{task_id}",
        )
    with col_k:
        saved_k = config.youtube_oauth.get("made_for_kids", False)
        yt_kids = st.checkbox("Made for Kids", value=saved_k, key=f"yt_dlg_inp_kids_{task_id}")

    dlg_res = st.session_state.get(f"yt_dlg_res_{task_id}")
    is_already_uploaded = bool(dlg_res and dlg_res.get("success"))

    col_btn_upload, col_btn_cancel = st.columns([1, 1])
    with col_btn_upload:
        if not is_already_uploaded:
            if st.button("🚀 Upload Now", type="primary", use_container_width=True, key=f"yt_dlg_submit_{task_id}"):
                with st.spinner("Publishing directly to YouTube via Google OAuth..."):
                    tags_list = [t.strip() for t in yt_tags.split(",") if t.strip()]
                    res = youtube_oauth.youtube_oauth_service.upload_video_oauth(
                        video_path=video_file,
                        title=yt_title,
                        description=yt_desc,
                        tags=tags_list,
                        privacy_status=yt_privacy,
                        made_for_kids=yt_kids,
                        channel_id=target_cid,
                        task_id=task_id,
                        user_id=current_uid,
                    )
                    st.session_state[f"yt_dlg_res_{task_id}"] = res
                    if res.get("success"):
                        task["youtube_url"] = res.get("videoUrl")
                        task["youtube_status"] = "uploaded"
                        task["youtube_channel_title"] = res.get("channelTitle")
                        st.rerun()

    # Prominently display outcome
    if dlg_res:
        if dlg_res.get("success"):
            st.success("🎉 **Successfully published to YouTube!**")
            st.markdown(f"🔗 **[Watch on YouTube Shorts]({dlg_res.get('videoUrl')})**")
            st.caption(f"Channel: **{dlg_res.get('channelTitle')}** · Privacy: **{dlg_res.get('privacy')}**")
            st.info("Task status updated. Click Close when done.")
        else:
            st.error(f"❌ **Upload Failed:** {dlg_res.get('error')}")

    with col_btn_cancel:
        if st.button("Close", use_container_width=True, key=f"yt_dlg_close_{task_id}"):
            st.session_state.pop("active_yt_task_dialog", None)
            st.session_state.pop(f"yt_dlg_res_{task_id}", None)
            st.rerun(scope="app")


def _render_task_table(filtered_tasks, key_prefix):
    if not filtered_tasks:
        st.info(tr("No Tasks Match Filter"))
        return

    visible_tasks = filtered_tasks[:20]
    for task in visible_tasks:
        task_id = task["task_id"]
        has_video = bool(task["video_file"] and os.path.isfile(task["video_file"]))
        is_processing = _task_state_filter_key(task) == "processing"
        is_busy = is_processing or tm.is_task_busy(task)
        has_restore_data = os.path.isfile(
            os.path.join(task["task_path"], "script.json")
        )
        safe_task_key = "".join(ch if ch.isalnum() else "_" for ch in task_id)[:40]

        with st.container(
            key=f"task_row_{key_prefix}_{safe_task_key}", border=True
        ):
            # Responsive 2-column card layout with generous action column width
            info_col, action_col = st.columns([2.5, 3.5], vertical_alignment="center")
            with info_col:
                state_badge = _task_state_label(task["state"], has_video)
                time_str = _format_task_time(task["mtime"])
                subject_str = _format_task_subject(task["subject"], max_length=40)
                st.markdown(f"**{subject_str}**")
                meta_parts = [f"`{state_badge}`", f"`{task['progress']}%`", time_str]
                yt_channel = task.get("youtube_channel_title")
                if yt_channel:
                    meta_parts.append(f"📺 {yt_channel}")
                st.caption(" · ".join(meta_parts))
                if task.get("error") and not has_video:
                    err_txt = str(task["error"]).strip()
                    err_snippet = err_txt[:60] + ("..." if len(err_txt) > 60 else "")
                    st.caption(f":red[⚠️ {err_snippet}]")

            with action_col:
                if is_processing:
                    p_cols = st.columns([3.2, 0.8], vertical_alignment="center")
                    with p_cols[0]:
                        st.progress(max(5, min(100, int(task.get("progress", 0)))))
                    with p_cols[1]:
                        if st.button("✕", key=f"cancel_task_{key_prefix}_{task_id}", help=tr("Delete Task"), use_container_width=True):
                            _delete_task(task_id, task.get("task_path"), task.get("state"))
                            st.rerun()
                elif has_video:
                    act_cols = st.columns([1.0, 1.0, 1.35, 1.15, 0.65], vertical_alignment="center", gap="small")
                    with act_cols[0]:
                        play_label = tr("Play")
                        if st.button(
                            play_label,
                            key=f"play_task_{key_prefix}_{task_id}",
                            use_container_width=True,
                            icon=":material/play_arrow:",
                            help=play_label,
                        ):
                            _open_task_video(task["video_file"])
                            st.rerun()

                    with act_cols[1]:
                        download_name = _build_video_download_name(
                            task.get("subject"),
                            1,
                            1,
                        )
                        try:
                            with open(task["video_file"], "rb") as vf:
                                st.download_button(
                                    "Save",
                                    data=vf,
                                    file_name=download_name,
                                    mime="video/mp4",
                                    key=f"download_task_{key_prefix}_{task_id}",
                                    use_container_width=True,
                                    icon=":material/download:",
                                    help=tr("Download Video"),
                                )
                        except Exception:
                            st.button(
                                "Save",
                                key=f"download_disabled_{key_prefix}_{task_id}",
                                use_container_width=True,
                                icon=":material/download:",
                                disabled=True,
                            )

                    with act_cols[2]:
                        yt_url = task.get("youtube_url")
                        if yt_url:
                            st.link_button(
                                "Shorts",
                                yt_url,
                                key=f"link_yt_{key_prefix}_{task_id}",
                                use_container_width=True,
                                icon=":material/smart_display:",
                                help=f"Published on YouTube Shorts: {yt_url}",
                            )
                        else:
                            if st.button(
                                "Upload",
                                key=f"upload_yt_btn_{key_prefix}_{task_id}",
                                use_container_width=True,
                                icon=":material/upload:",
                                help="Publish to YouTube via Google OAuth",
                            ):
                                st.session_state["active_yt_task_dialog"] = task
                                st.rerun(scope="app")

                    with act_cols[3]:
                        remake_label = tr("Regenerate Task")
                        if st.button(
                            "Remake",
                            key=f"restore_task_{key_prefix}_{task_id}",
                            use_container_width=True,
                            icon=":material/replay:",
                            help=remake_label,
                            disabled=is_busy or not has_restore_data,
                        ):
                            _queue_task_restore(task_id)

                    with act_cols[4]:
                        if st.button(
                            "🗑️",
                            key=f"delete_task_{key_prefix}_{task_id}",
                            use_container_width=True,
                            help=tr("Delete Task"),
                        ):
                            _delete_task(task_id, task.get("task_path"), task.get("state"))
                            st.toast(tr("Task Deleted"))
                            st.rerun()
                else:
                    fail_cols = st.columns([1.5, 0.65], vertical_alignment="center", gap="small")
                    with fail_cols[0]:
                        restore_label = tr("Regenerate Task")
                        if st.button(
                            "Remake",
                            key=f"restore_task_{key_prefix}_{task_id}",
                            use_container_width=True,
                            icon=":material/replay:",
                            help=restore_label,
                            disabled=is_processing or not has_restore_data,
                        ):
                            _queue_task_restore(task_id)
                    with fail_cols[1]:
                        if st.button(
                            "🗑️",
                            key=f"delete_task_{key_prefix}_{task_id}",
                            use_container_width=True,
                            help=tr("Delete Task"),
                        ):
                            _delete_task(task_id, task.get("task_path"), task.get("state"))
                            st.toast(tr("Task Deleted"))
                            st.rerun()


def _format_quick_voice_label(v: str) -> str:
    if not v:
        return tr("Default Voice")
    if voice.is_json2video_voice(v):
        parts = v.split(":", 2)
        label = parts[2] if len(parts) >= 3 else v
        return f"✨ {label} [ElevenLabs]"
    if voice.is_elevenlabs_voice(v):
        parts = v.split(":", 2)
        label = parts[2] if len(parts) >= 3 else v
        return f"✨ {label} [ElevenLabs]"
    if voice.is_kokoro_voice(v):
        return f"🎙️ {v.replace('kokoro:', '')} [Kokoro]"
    if voice.is_gemini_voice(v):
        return f"💎 {v.replace('gemini:', '')} [Gemini]"
    if voice.is_minimax_voice(v):
        return f"⚡ {v.replace('minimax:', '')} [MiniMax]"
    clean = (
        v.replace("Neural-Female", " (Female)")
        .replace("Neural-Male", " (Male)")
        .replace("Neural", "")
    )
    return f"🌐 {clean} [Edge TTS]"


def _render_quick_restyle_voice_selector(curr_voice: str, task_id: str) -> str:
    default_provider = "Edge TTS (Free Multi-lingual)"
    if voice.is_json2video_voice(curr_voice):
        default_provider = "ElevenLabs Premium (json2video)"
    elif curr_voice.startswith("kokoro:"):
        default_provider = "Kokoro TTS"
    elif voice.is_gemini_voice(curr_voice):
        default_provider = "Gemini TTS"
    elif voice.is_minimax_voice(curr_voice):
        default_provider = "MiniMax TTS"

    providers = [
        "Edge TTS (Free Multi-lingual)",
        "ElevenLabs Premium (json2video)",
        "Kokoro TTS",
        "Gemini TTS",
        "MiniMax TTS",
        "All Voices",
    ]
    prov_idx = providers.index(default_provider) if default_provider in providers else 0

    p_cols = st.columns([1.1, 1.1], gap="small")
    with p_cols[0]:
        selected_provider = st.selectbox(
            tr("TTS Provider"),
            options=providers,
            index=prov_idx,
            key=f"restyle_prov_{task_id}",
        )

    with p_cols[1]:
        if selected_provider == "ElevenLabs Premium (json2video)":
            j2v_langs = voice.get_json2video_languages()
            selected_lang = st.selectbox(
                tr("Filter Language"),
                options=j2v_langs,
                index=0,
                key=f"restyle_j2v_lang_{task_id}",
            )
        elif selected_provider == "Edge TTS (Free Multi-lingual)":
            edge_langs = [
                "All Languages", "English (US)", "English (UK)", "English (IN)", "Hindi (IN)",
                "Spanish", "French", "German", "Japanese", "Chinese", "Arabic", "Portuguese", "Russian",
                "Italian", "Korean", "Turkish"
            ]
            selected_lang = st.selectbox(
                tr("Filter Language"),
                options=edge_langs,
                index=0,
                key=f"restyle_edge_lang_{task_id}",
            )
        else:
            selected_lang = "All"

    # Build comprehensive voice list
    voice_options = []
    if selected_provider == "ElevenLabs Premium (json2video)":
        voice_options = voice.get_json2video_voices(filter_language=selected_lang)
    elif selected_provider == "Edge TTS (Free Multi-lingual)":
        all_edge = voice.get_all_azure_voices()
        if selected_lang == "English (US)":
            voice_options = [v for v in all_edge if v.startswith("en-US-")]
        elif selected_lang == "English (UK)":
            voice_options = [v for v in all_edge if v.startswith("en-GB-")]
        elif selected_lang == "English (IN)":
            voice_options = [v for v in all_edge if v.startswith("en-IN-")]
        elif selected_lang == "Hindi (IN)":
            voice_options = [v for v in all_edge if v.startswith("hi-IN-")]
        elif selected_lang == "Spanish":
            voice_options = [v for v in all_edge if v.startswith("es-")]
        elif selected_lang == "French":
            voice_options = [v for v in all_edge if v.startswith("fr-")]
        elif selected_lang == "German":
            voice_options = [v for v in all_edge if v.startswith("de-")]
        elif selected_lang == "Japanese":
            voice_options = [v for v in all_edge if v.startswith("ja-")]
        elif selected_lang == "Chinese":
            voice_options = [v for v in all_edge if v.startswith("zh-")]
        elif selected_lang == "Arabic":
            voice_options = [v for v in all_edge if v.startswith("ar-")]
        elif selected_lang == "Portuguese":
            voice_options = [v for v in all_edge if v.startswith("pt-")]
        elif selected_lang == "Russian":
            voice_options = [v for v in all_edge if v.startswith("ru-")]
        elif selected_lang == "Italian":
            voice_options = [v for v in all_edge if v.startswith("it-")]
        elif selected_lang == "Korean":
            voice_options = [v for v in all_edge if v.startswith("ko-")]
        elif selected_lang == "Turkish":
            voice_options = [v for v in all_edge if v.startswith("tr-")]
        else:
            voice_options = all_edge
    elif selected_provider == "Kokoro TTS":
        try:
            voice_options = voice.get_kokoro_voices()
        except Exception:
            voice_options = []
    elif selected_provider == "Gemini TTS":
        voice_options = [f"gemini:{name}" for name, _ in voice.GEMINI_TTS_VOICES]
    elif selected_provider == "MiniMax TTS":
        voice_options = [f"minimax:{m}" for m in voice.MINIMAX_TTS_MODELS]
    else:  # All Voices
        voice_options = voice.get_all_azure_voices() + voice.get_json2video_voices()

    if not voice_options:
        voice_options = [curr_voice] if curr_voice else ["en-US-JennyNeural-Female"]

    # Prepend curr_voice if not in options list so it is always selected
    if curr_voice and curr_voice not in voice_options:
        voice_options.insert(0, curr_voice)

    v_idx = voice_options.index(curr_voice) if curr_voice in voice_options else 0
    selected_voice = st.selectbox(
        tr("Voice Name"),
        options=voice_options,
        index=v_idx,
        format_func=_format_quick_voice_label,
        key=f"restyle_voice_{task_id}",
        help="Select any voice from all available voice models to re-render in ~30s",
    )

    if voice.is_json2video_voice(selected_voice):
        cur_j2v_key = str(config.json2video.get("api_key", "") or "").strip()
        use_bang_j2v = bool(config.bangai_credits.get("use_bang_j2v_credits", False)) or bool(config.bangai_credits.get("use_bang_voice_credits", False))
        if not cur_j2v_key and not use_bang_j2v:
            j2v_key_input = st.text_input(
                "🔑 json2video API Key (Required for ElevenLabs voices)",
                value=cur_j2v_key,
                type="password",
                key=f"restyle_j2v_key_input_{task_id}",
                help="Enter your json2video API key to use ElevenLabs voices",
            )
            if j2v_key_input and j2v_key_input.strip():
                config.json2video["api_key"] = j2v_key_input.strip()

    return selected_voice


def _render_task_status_tabs(tasks):
    status_tabs = [
        ("all", tr("All Tasks")),
        ("processing", tr("Task Status Processing")),
        ("complete", tr("Task Status Complete")),
        ("failed", tr("Task Status Failed")),
    ]
    tabs = st.tabs(
        [label for _, label in status_tabs],
        key="task_manager_status_tabs",
        on_change="rerun",
    )
    for (status_key, _), tab in zip(status_tabs, tabs):
        if not tab.open:
            continue
        with tab:
            filtered_tasks = [
                task
                for task in tasks
                if status_key == "all" or _task_state_filter_key(task) == status_key
            ]
            _render_task_table(filtered_tasks, status_key)


def _render_task_manager_panel(tasks=None):
    tasks = tasks if tasks is not None else _collect_task_summaries()
    if not tasks:
        st.info(tr("No Tasks Yet"))
        return

    preview_file = st.session_state.get("task_preview_video_file")
    tasks_root = os.path.abspath(utils.task_dir())
    has_preview = bool(
        preview_file
        and preview_file.startswith(tasks_root + os.sep)
        and os.path.isfile(preview_file)
    )

    if has_preview:
        col_tasks, col_preview = st.columns([1.0, 1.25], gap="large")
        with col_tasks:
            _render_task_status_tabs(tasks)
        with col_preview:
            with st.container(border=True):
                _render_task_video_preview()
    else:
        _render_task_status_tabs(tasks)


def _render_task_video_preview():
    # 浏览器内置播放器：在任务管理器右侧渲染播放器与快速换音色/字幕编辑
    preview_file = st.session_state.get("task_preview_video_file")
    if not preview_file:
        return

    tasks_root = os.path.abspath(utils.task_dir())
    if not (
        preview_file.startswith(tasks_root + os.sep) and os.path.isfile(preview_file)
    ):
        st.session_state.pop("task_preview_video_file", None)
        return

    preview_cols = st.columns([5, 1], vertical_alignment="center")
    task_name = os.path.basename(os.path.dirname(preview_file))
    preview_cols[0].caption(f"{os.path.basename(preview_file)} · {task_name}")
    closed = preview_cols[1].button(
        "✕",
        key="close_task_video_preview",
        use_container_width=True,
        help=tr("Close Preview"),
    )
    if closed:
        st.session_state.pop("task_preview_video_file", None)
        st.rerun(scope="app")
        return

    # Pass bytes directly to st.video for 100% reliable cache-busting
    if os.path.isfile(preview_file):
        with open(preview_file, "rb") as vf:
            st.video(vf.read())
    else:
        st.video(preview_file)

    task_dir_path = os.path.dirname(preview_file)
    task_id = os.path.basename(task_dir_path)
    download_name = os.path.basename(preview_file)

    btn_cols = st.columns([1, 1], gap="small")
    with btn_cols[0]:
        try:
            with open(preview_file, "rb") as vf:
                file_bytes = vf.read()
                st.download_button(
                    label=f"⬇️ {tr('Download Video')}",
                    data=file_bytes,
                    file_name=download_name,
                    mime="video/mp4",
                    key=f"download_preview_btn_{task_id}",
                    use_container_width=True,
                )
        except Exception as exc:
            logger.warning(f"failed to render preview download button: {exc}")

    with btn_cols[1]:
        task_meta = {}
        try:
            task_meta = sm.state.get_task(task_id) or {}
        except Exception:
            pass
        if not task_meta:
            state_file = os.path.join(task_dir_path, "state.json")
            if os.path.isfile(state_file):
                try:
                    with open(state_file, "r", encoding="utf-8") as f:
                        task_meta = json.load(f)
                except Exception:
                    pass
        raw_yt_url = task_meta.get("youtube_url")
        yt_url = str(raw_yt_url).strip() if raw_yt_url else ""
        if yt_url:
            st.link_button(
                "🎬 View on YouTube",
                yt_url,
                key=f"view_yt_btn_{task_id}",
                use_container_width=True,
                icon=":material/smart_display:",
                help=f"Published on YouTube: {yt_url}",
            )
        else:
            if st.button(
                "🚀 Upload to YouTube",
                key=f"preview_yt_upload_btn_{task_id}",
                use_container_width=True,
                icon=":material/upload:",
                help="Publish this video directly to your connected YouTube channel via Google OAuth",
            ):
                st.session_state["active_yt_task_dialog"] = {
                    "task_id": task_id,
                    "video_file": preview_file,
                    "task_path": task_dir_path,
                    "subject": task_meta.get("subject", task_id),
                }
                st.rerun(scope="app")

    combined_path = os.path.join(task_dir_path, "combined-1.mp4")
    if not os.path.isfile(combined_path):
        c_cand = [os.path.join(task_dir_path, f) for f in os.listdir(task_dir_path) if f.startswith("combined") and f.endswith(".mp4")]
        if c_cand:
            combined_path = sorted(c_cand)[0]

    audio_path = os.path.join(task_dir_path, "audio.mp3")
    subtitle_path = os.path.join(task_dir_path, "subtitle.srt")

    if os.path.isfile(combined_path) and os.path.isfile(audio_path) and os.path.isfile(subtitle_path):
        with st.expander("⚡ Quick Re-style & Fast Re-render (30s)", expanded=False):
            st.caption(tr("Tweak voiceover, subtitle font, colors, position, or text and re-render the video in ~30 seconds without starting over."))

            current_script = _safe_load_task_script(task_dir_path)
            c_params = current_script.get("params", {}) if current_script else {}
            curr_voice = c_params.get("voice_name") or "en-US-JennyNeural-Female"
            try:
                curr_rate = float(c_params.get("voice_rate", 1.0))
            except (TypeError, ValueError):
                curr_rate = 1.0
            curr_rate = max(0.7, min(1.5, curr_rate))

            curr_narration = current_script.get("script") or c_params.get("video_script", "")

            st.markdown(f"**🎙️ {tr('Voice & Narration')}**")
            selected_voice = _render_quick_restyle_voice_selector(curr_voice, task_id)

            rate_and_speech_cols = st.columns([1, 1])
            with rate_and_speech_cols[0]:
                selected_rate = st.slider(
                    tr("Speech Rate"),
                    min_value=0.7,
                    max_value=1.5,
                    value=curr_rate,
                    step=0.05,
                    format="%.2fx",
                    key=f"restyle_rate_{task_id}",
                )

            edited_narration = st.text_area(
                tr("Voiceover Script"),
                value=curr_narration,
                height=90,
                key=f"restyle_narration_{task_id}",
                help=tr("Edit narration script to synthesize new audio."),
            )

            st.markdown(f"**🎨 {tr('Subtitles & Styling')}**")
            restyle_cols = st.columns(2)
            all_fonts = get_all_fonts() or ["Nirmala.ttc", "MicrosoftYaHeiBold.ttc"]
            curr_font = c_params.get("font_name", "Nirmala.ttc")
            font_idx = all_fonts.index(curr_font) if (curr_font and curr_font in all_fonts) else 0

            with restyle_cols[0]:
                selected_font = st.selectbox(
                    tr("Font"),
                    options=all_fonts,
                    index=font_idx,
                    key=f"restyle_font_{task_id}",
                )
                try:
                    c_size_val = int(c_params.get("font_size", 60))
                except (TypeError, ValueError):
                    c_size_val = 60
                c_size_val = max(30, min(100, c_size_val))

                selected_size = st.slider(
                    tr("Font Size"),
                    min_value=30,
                    max_value=100,
                    value=c_size_val,
                    key=f"restyle_size_{task_id}",
                )
                pos_options = [
                    ("bottom", tr("Bottom")),
                    ("center", tr("Center")),
                    ("top", tr("Top")),
                    ("two_thirds_bottom", tr("2/3 from Bottom")),
                ]
                pos_dict = dict(pos_options)
                curr_pos = c_params.get("subtitle_position", "bottom")
                pos_idx = next((i for i, (val, _) in enumerate(pos_options) if val == curr_pos), 0)
                selected_pos = st.selectbox(
                    tr("Position"),
                    options=[val for val, _ in pos_options],
                    index=pos_idx,
                    format_func=lambda v: pos_dict.get(v, str(v)),
                    key=f"restyle_pos_{task_id}",
                )

            with restyle_cols[1]:
                raw_text_color = str(c_params.get("text_fore_color", "#FFE600") or "#FFE600").strip()
                if not raw_text_color.startswith("#"):
                    raw_text_color = f"#{raw_text_color}"
                selected_color = st.color_picker(
                    tr("Font Color"),
                    value=raw_text_color,
                    key=f"restyle_color_{task_id}",
                )

                raw_stroke_color = str(c_params.get("stroke_color", "#000000") or "#000000").strip()
                if not raw_stroke_color.startswith("#"):
                    raw_stroke_color = f"#{raw_stroke_color}"
                selected_outline_color = st.color_picker(
                    tr("Stroke Color"),
                    value=raw_stroke_color,
                    key=f"restyle_stroke_col_{task_id}",
                )

                try:
                    c_width_val = float(c_params.get("stroke_width", 2.5))
                except (TypeError, ValueError):
                    c_width_val = 2.5
                c_width_val = max(0.0, min(10.0, c_width_val))

                selected_outline_width = st.slider(
                    tr("Stroke Width"),
                    min_value=0.0,
                    max_value=10.0,
                    value=c_width_val,
                    step=0.5,
                    key=f"restyle_outline_width_{task_id}",
                )

            # Subtitle Background Toggle and Color
            bg_cols = st.columns([0.5, 0.5])
            curr_bg_enabled = bool(c_params.get("text_background_color") or c_params.get("subtitle_background_enabled", False))
            curr_bg_color = str(c_params.get("subtitle_background_color", "#000000") or "#000000").strip()
            if not curr_bg_color.startswith("#"):
                curr_bg_color = f"#{curr_bg_color}"

            with bg_cols[0]:
                selected_bg_enabled = st.checkbox(
                    tr("Enable Subtitle Background"),
                    value=curr_bg_enabled,
                    key=f"restyle_bg_enabled_{task_id}",
                )
            with bg_cols[1]:
                selected_bg_color = st.color_picker(
                    tr("Background Color"),
                    value=curr_bg_color,
                    key=f"restyle_bg_col_{task_id}",
                    disabled=not selected_bg_enabled,
                )

            bg_style = f"background-color:{selected_bg_color};" if selected_bg_enabled else "background:rgba(128,128,128,0.1);"
            st.markdown(
                f"""
                <div style="display:flex;align-items:center;gap:10px;margin-top:2px;padding:6px 10px;border-radius:6px;border:1px solid rgba(128,128,128,0.2);{bg_style}">
                  <span style="font-size:14px;font-weight:700;color:{selected_color};text-shadow:1px 1px 2px {selected_outline_color};">Sample Subtitle Style</span>
                </div>
                """,
                unsafe_allow_html=True,
            )

            sub_content = ""
            try:
                with open(subtitle_path, "r", encoding="utf-8") as sf:
                    sub_content = sf.read()
            except Exception:
                pass

            edited_subs = st.text_area(
                tr("Subtitle Content (SRT)"),
                value=sub_content,
                height=110,
                key=f"restyle_srt_{task_id}",
                help=tr("You can fix any typos in the subtitles directly here."),
            )

            if st.button("⚡ Fast Re-render (~30s)", key=f"restyle_btn_{task_id}", type="primary", use_container_width=True):
                # Ensure json2video api key is synced from session state
                _sync_json2video_api_key_input("json2video_api_key_input")
                _sync_json2video_api_key_input("settings_json2video_api_key_input")

                is_voice_changed = (selected_voice != curr_voice)
                is_rate_changed = abs(selected_rate - curr_rate) > 0.04
                is_script_changed = bool(edited_narration.strip() and edited_narration.strip() != curr_narration.strip())
                need_tts = is_voice_changed or is_rate_changed or is_script_changed

                tts_ok = True
                if need_tts:
                    with st.spinner("🎙️ Synthesizing new voiceover audio..."):
                        try:
                            tts_script = edited_narration.strip() or curr_narration.strip()
                            new_sub_maker = voice.tts(
                                text=tts_script,
                                voice_name=voice.parse_voice_name(selected_voice),
                                voice_rate=selected_rate,
                                voice_file=audio_path,
                            )
                            if new_sub_maker is None:
                                tts_ok = False
                                st.error("Audio synthesis returned empty result. Please verify your selected voice and API key connectivity.")
                            else:
                                is_word_level = (c_params.get("subtitle_display_mode") == "word_by_word")
                                voice.create_subtitle(
                                    text=tts_script,
                                    sub_maker=new_sub_maker,
                                    subtitle_file=subtitle_path,
                                    word_level=is_word_level,
                                )
                                try:
                                    with open(subtitle_path, "r", encoding="utf-8") as sf:
                                        edited_subs = sf.read()
                                except Exception:
                                    pass
                        except Exception as tts_exc:
                            tts_ok = False
                            st.error(f"Voice synthesis failed: {tts_exc}")

                if tts_ok:
                    with st.spinner(tr("Re-rendering video with fast hardware FFmpeg...")):
                        from app.services.fast_render import fast_restyle_task
                        ok, msg = fast_restyle_task(
                            task_path=task_dir_path,
                            font_name=selected_font,
                            font_size=selected_size,
                            text_color=selected_color,
                            outline_color=selected_outline_color,
                            outline_width=selected_outline_width,
                            position=selected_pos,
                            bg_enabled=selected_bg_enabled,
                            bg_color=selected_bg_color,
                            updated_subtitles_text=edited_subs,
                            voice_name=selected_voice,
                            voice_rate=selected_rate,
                            video_file=preview_file,
                        )
                        if ok:
                            # 1. Update script.json
                            try:
                                script_file = os.path.join(task_dir_path, "script.json")
                                if os.path.isfile(script_file):
                                    with open(script_file, "r", encoding="utf-8") as sf:
                                        sdata = json.load(sf)
                                    if is_script_changed:
                                        sdata["script"] = edited_narration.strip()
                                        sdata.setdefault("params", {})["video_script"] = edited_narration.strip()
                                    sparams = sdata.setdefault("params", {})
                                    sparams["voice_name"] = selected_voice
                                    sparams["voice_rate"] = selected_rate
                                    sparams["font_name"] = selected_font
                                    sparams["font_size"] = selected_size
                                    sparams["text_fore_color"] = selected_color
                                    sparams["stroke_color"] = selected_outline_color
                                    sparams["stroke_width"] = selected_outline_width
                                    sparams["subtitle_position"] = selected_pos
                                    sparams["text_background_color"] = selected_bg_color if selected_bg_enabled else False
                                    sparams["subtitle_background_enabled"] = selected_bg_enabled
                                    sparams["subtitle_background_color"] = selected_bg_color
                                    with open(script_file, "w", encoding="utf-8") as sf:
                                        json.dump(sdata, sf, ensure_ascii=False, indent=2)
                            except Exception as e:
                                logger.warning(f"failed to update script text in script.json: {e}")

                            # 2. Update state.json & sm.state
                            now_ts = time.time()
                            task_subject = c_params.get("video_subject") or current_script.get("script") or task_id
                            try:
                                state_file = os.path.join(task_dir_path, "state.json")
                                stdata = {}
                                if os.path.isfile(state_file):
                                    with open(state_file, "r", encoding="utf-8") as sf:
                                        stdata = json.load(sf)
                                stdata["state"] = const.TASK_STATE_COMPLETE
                                stdata["progress"] = 100
                                stdata["videos"] = [preview_file]
                                stdata["voice_name"] = selected_voice
                                stdata["voice_rate"] = selected_rate
                                stdata["subject"] = task_subject
                                stdata["video_subject"] = task_subject
                                stdata["mtime"] = now_ts
                                with open(state_file, "w", encoding="utf-8") as sf:
                                    json.dump(stdata, sf, ensure_ascii=False, indent=2)
                            except Exception as e:
                                logger.warning(f"failed to update state.json: {e}")

                            try:
                                sm.state.update_task(
                                    task_id,
                                    state=const.TASK_STATE_COMPLETE,
                                    progress=100,
                                    videos=[preview_file],
                                    video_subject=task_subject,
                                    mtime=now_ts,
                                )
                            except Exception as e:
                                logger.warning(f"failed to update sm.state: {e}")

                            # 3. Synchronize canvas and task preview state
                            st.session_state["current_generation_task_id"] = task_id
                            st.session_state["task_preview_video_file"] = preview_file
                            st.session_state["task_preview_nonce"] = now_ts
                            st.session_state["handled_generation_task_id"] = None
                            st.toast("🎉 Video re-rendered successfully!", icon="✅")
                            st.rerun(scope="app")
                        else:
                            st.error(f"Re-render failed: {msg}")


@st.fragment
def _render_task_manager_entry():
    task_summaries = _collect_task_summaries()
    processing_task_count = _count_processing_tasks(task_summaries)
    if processing_task_count > 0:
        _maybe_reload_cloud_volume(min_interval=15.0)

    preview_file = st.session_state.get("task_preview_video_file")
    tasks_root = os.path.abspath(utils.task_dir())
    has_preview = bool(
        preview_file
        and preview_file.startswith(tasks_root + os.sep)
        and os.path.isfile(preview_file)
    )
    popover_width = 1450 if has_preview else 950

    with st.container(key="task_manager_entry"):
        with st.popover(
            _task_manager_label(processing_task_count),
            width=popover_width,
            key=(
                "task_manager_popover_"
                f"{st.session_state.get('task_manager_popover_nonce', 0)}"
            ),
        ):
            _render_task_manager_panel(task_summaries)


def _load_task_restore_payload(task_id):
    tasks_root = os.path.realpath(utils.task_dir())
    task_path = os.path.realpath(os.path.join(tasks_root, str(task_id)))
    try:
        if os.path.commonpath([tasks_root, task_path]) != tasks_root:
            raise ValueError("task path is outside the task directory")
    except ValueError as e:
        logger.warning(f"invalid task restore path: {task_id}, {e}")
        return None

    script_data = _safe_load_task_script(task_path)
    raw_params = script_data.get("params")
    if not isinstance(raw_params, dict):
        logger.warning(f"task has no restorable parameters: {task_id}")
        return None

    params_input = dict(raw_params)
    if script_data.get("script"):
        params_input["video_script"] = script_data["script"]
    if script_data.get("search_terms"):
        params_input["video_terms"] = script_data["search_terms"]

    try:
        params = VideoParams.model_validate(params_input).model_dump(mode="json")
    except Exception as e:
        logger.warning(f"failed to validate task restore parameters: {task_id}, {e}")
        return None

    return {
        "task_id": str(task_id),
        "subject": params.get("video_subject") or script_data.get("script") or task_id,
        "params": params,
    }


def _infer_tts_server_from_voice(voice_name):
    if voice.is_no_voice(voice_name):
        return voice.NO_VOICE_NAME
    if voice.is_siliconflow_voice(voice_name):
        return "siliconflow"
    if voice.is_gemini_voice(voice_name):
        return "gemini-tts"
    if voice.is_mimo_voice(voice_name):
        return "mimo-tts"
    if voice.is_minimax_voice(voice_name):
        return "minimax-tts"
    if voice.is_json2video_voice(voice_name):
        return "json2video"
    if voice.is_elevenlabs_voice(voice_name):
        return "elevenlabs"
    if voice.is_chatterbox_voice(voice_name):
        return "chatterbox"
    if voice.is_kokoro_voice(voice_name):
        return "kokoro"
    if voice.is_fish_audio_voice(voice_name):
        return "fish_audio"
    if voice.is_voxcpm_voice(voice_name):
        return "voxcpm"
    if voice.is_azure_v2_voice(voice_name):
        return "azure-tts-v2"
    return "azure-tts-v1"


def _set_stable_widget_value(key, value):
    if value is not None:
        st.session_state[localized_widget_key(key)] = value


def _apply_pending_task_restore():
    payload = st.session_state.pop("task_restore_payload", None)
    if not payload:
        return False

    _apply_restored_params(payload["params"])
    st.session_state["task_restore_succeeded"] = True
    logger.info(f"restored task configuration: {payload['task_id']}")
    return True


def _apply_restored_params(params):
    """
    把一份完整的生成参数写回页面控件状态。

    历史任务恢复和设置预设导入使用同一份参数模型，因此共用同一个实现，避免
    新增字段时只更新其中一条路径。调用方必须在渲染任何控件之前执行，否则
    Streamlit 会拒绝修改已经实例化的控件状态。
    """
    video_terms = params.get("video_terms") or ""
    if isinstance(video_terms, list):
        video_terms = ", ".join(str(term) for term in video_terms)

    # 文案与高级脚本设置。
    st.session_state["video_subject"] = params.get("video_subject") or ""
    st.session_state["video_script"] = params.get("video_script") or ""
    st.session_state["video_terms"] = str(video_terms)
    _set_stable_widget_value(
        "script_language_select", params.get("video_language") or ""
    )
    st.session_state["paragraph_number_input"] = params.get("paragraph_number", 1)
    st.session_state["video_script_prompt"] = params.get("video_script_prompt") or ""
    st.session_state["custom_system_prompt"] = (
        params.get("custom_system_prompt") or llm.DEFAULT_SCRIPT_SYSTEM_PROMPT
    )

    # 视频设置。素材上传控件不能由服务端写入，因此本地素材需要用户重新选择。
    video_source = params.get("video_source") or "pexels"
    _set_stable_widget_value("video_source_select", video_source)
    _set_stable_widget_value(
        "video_concat_mode_select", params.get("video_concat_mode") or "random"
    )
    _set_stable_widget_value(
        "video_transition_mode_select",
        params.get("video_transition_mode") or VideoTransitionMode.none.value,
    )
    _set_stable_widget_value(
        f"video_aspect_for_{video_source}",
        params.get("video_aspect") or VideoAspect.portrait.value,
    )
    _set_stable_widget_value(
        "video_fit_mode_select",
        params.get("video_fit_mode") or VideoFitMode.cover.value,
    )
    _set_stable_widget_value(
        "video_clip_duration_select", params.get("video_clip_duration", 3)
    )
    _set_stable_widget_value(
        "video_clip_speed_slider",
        # API 可以写入超过 WebUI 范围的速度，任务生成阶段会安全归一化，但
        # 历史记录仍可能保留原值。恢复任务前再次归一化，避免给 Streamlit
        # slider 注入越界值、NaN 或无穷值导致控件状态异常。
        utils.normalize_clip_speed(params.get("video_clip_speed", 1.0)),
    )
    _set_stable_widget_value("video_count_select", params.get("video_count", 1))
    st.session_state["match_materials_to_script"] = bool(
        params.get("match_materials_to_script", False)
    )
    st.session_state["auto_timeline_sync"] = bool(
        params.get("auto_timeline_sync", True)
    )

    # 音频设置。TTS server 未写入旧任务，根据历史 voice_name 推断。
    voice_name = params.get("voice_name") or voice.NO_VOICE_NAME
    tts_server = _infer_tts_server_from_voice(voice_name)
    if params.get("custom_audio_file"):
        voice_mode = VOICE_MODE_UPLOAD
    elif voice.is_no_voice(voice_name):
        voice_mode = VOICE_MODE_NONE
    else:
        voice_mode = VOICE_MODE_TTS
    _set_stable_widget_value("voice_mode_control", voice_mode)
    if tts_server != voice.NO_VOICE_NAME:
        _set_stable_widget_value("tts_server_select", tts_server)
        _set_stable_widget_value(f"speech_synthesis_select_{tts_server}", voice_name)
    _set_stable_widget_value("voice_volume_select", params.get("voice_volume", 1.0))
    _set_stable_widget_value("voice_rate_select", params.get("voice_rate", 1.0))
    bgm_type = params.get("bgm_type") or ""
    _set_stable_widget_value("bgm_type_select", bgm_type)
    _set_stable_widget_value("bgm_volume_select", params.get("bgm_volume", 0.2))
    if bgm_type == "preset" and params.get("bgm_file"):
        # 预设歌曲控件使用文件名作为稳定业务值。历史任务可能保存绝对路径或
        # 相对路径，统一取 basename 后即可匹配当前安全枚举出的歌曲列表。
        _set_stable_widget_value(
            "preset_song_select", os.path.basename(str(params["bgm_file"]))
        )
    st.session_state["custom_bgm_file_input"] = params.get("bgm_file") or ""
    st.session_state["sonilo_bgm_prompt_input"] = (
        params.get("video_music_prompt") or params.get("sonilo_bgm_prompt") or ""
    )
    st.session_state["elevenlabs_music_prompt_input"] = (
        params.get("video_music_prompt") or ""
    )

    # 字幕设置。对旧任务中的越界数值做最小限幅，避免 Slider 无法初始化。
    st.session_state["subtitle_enabled_checkbox"] = bool(
        params.get("subtitle_enabled", True)
    )
    _set_stable_widget_value("font_name_select", params.get("font_name") or "")
    _set_stable_widget_value(
        "subtitle_position_select", params.get("subtitle_position") or "bottom"
    )
    _set_stable_widget_value(
        "subtitle_display_mode_select", params.get("subtitle_display_mode") or "sentence"
    )
    _set_stable_widget_value(
        "subtitle_animation_select", params.get("subtitle_animation") or "none"
    )
    custom_position = min(100.0, max(0.0, float(params.get("custom_position", 70.0))))
    st.session_state["custom_position_input"] = str(custom_position)
    st.session_state["font_color_picker"] = params.get("text_fore_color") or "#FFFFFF"
    st.session_state["font_size_slider"] = min(
        100, max(30, int(params.get("font_size", 60)))
    )
    st.session_state["stroke_color_picker"] = params.get("stroke_color") or "#000000"
    st.session_state["stroke_width_slider"] = min(
        10.0, max(0.0, float(params.get("stroke_width", 1.5)))
    )
    background_color = params.get("text_background_color")
    background_enabled = bool(background_color)
    st.session_state["subtitle_background_enabled_checkbox"] = background_enabled
    if isinstance(background_color, str):
        st.session_state["subtitle_background_color_picker"] = background_color
    st.session_state["rounded_subtitle_background_checkbox"] = bool(
        params.get("rounded_subtitle_background", False) and background_enabled
    )

    st.session_state.pop("local_video_materials_uploader", None)
    # 历史任务只保存素材路径，不能保证这些文件在当前环境仍然存在。
    # 同时清空当前页面已缓存的上传素材，避免恢复后误用另一个任务的文件。
    st.session_state["local_video_materials"] = []
    st.session_state.pop("custom_audio_file_uploader", None)
    st.session_state.pop("voxcpm_reference_audio_uploader", None)
    st.session_state.pop(VOXCPM_REFERENCE_AUDIO_SESSION_KEY, None)
    st.session_state.pop(VOXCPM_REFERENCE_AUDIO_ERROR_SESSION_KEY, None)
    st.session_state.pop("voxcpm_prompt_audio_uploader", None)
    st.session_state.pop(VOXCPM_PROMPT_AUDIO_SESSION_KEY, None)
    st.session_state.pop(VOXCPM_PROMPT_AUDIO_ERROR_SESSION_KEY, None)
    st.session_state.pop(VOXCPM_PROMPT_TEXT_SESSION_KEY, None)
    st.session_state.pop(VOXCPM_HIGH_FIDELITY_SESSION_KEY, None)
    st.session_state.pop(VOXCPM_SEPARATE_PROMPT_AUDIO_SESSION_KEY, None)
    st.session_state.pop(VOXCPM_PROMPT_EXAMPLE_MODE_SESSION_KEY, None)
    st.session_state.pop("custom_bgm_uploader", None)
    st.session_state.pop("custom_bgm_validation", None)
    st.session_state["task_restore_upload_requirements"] = (
        _build_restore_upload_requirements(params)
    )

    return True


def _dismiss_task_restore_dialog():
    st.session_state.pop("task_restore_candidate_id", None)


@st.dialog(
    tr("Regenerate Task"),
    width="small",
    on_dismiss=_dismiss_task_restore_dialog,
)
def _render_task_restore_dialog(task_id):
    payload = _load_task_restore_payload(task_id)
    if payload is None:
        st.error(tr("Task Restore Failed"))
        if st.button(tr("Cancel"), key="cancel_invalid_task_restore"):
            st.session_state.pop("task_restore_candidate_id", None)
            st.rerun(scope="app")
        return

    st.write(tr("Regenerate Task Confirmation"))
    st.caption(_format_task_subject(payload["subject"], max_length=80))
    cancel_col, load_col = st.columns(2)
    if cancel_col.button(
        tr("Cancel"),
        key="cancel_task_restore",
        use_container_width=True,
    ):
        st.session_state.pop("task_restore_candidate_id", None)
        st.rerun(scope="app")
    if load_col.button(
        tr("Load Task Configuration"),
        key="confirm_task_restore",
        type="primary",
        use_container_width=True,
    ):
        st.session_state["task_restore_payload"] = payload
        st.session_state.pop("task_restore_candidate_id", None)
        st.rerun(scope="app")


def _dismiss_settings_dialog():
    """关闭设置弹窗，并确保落盘最新配置与云端卷同步。"""
    st.session_state["settings_dialog_open"] = False
    current_dialog_j2v = str(st.session_state.get("settings_json2video_api_key_input", "") or "").strip()
    configured = str(config.json2video.get("api_key", "") or "").strip()
    if current_dialog_j2v and current_dialog_j2v != configured:
        _set_runtime_config("json2video", "api_key", current_dialog_j2v)
        st.session_state["json2video_api_key_input"] = current_dialog_j2v
    _save_runtime_config()


def _open_settings_dialog(target_tab=None):
    """打开设置弹窗，并可直接定位到指定业务标签页。"""
    st.session_state["settings_dialog_open"] = True
    if target_tab:
        # 这里只保存稳定的业务 ID，不保存翻译文本；真正创建 tabs 前再根据
        # 当前界面语言解析 label，避免用户切换语言后旧文案成为非法选项。
        st.session_state["settings_dialog_target_tab"] = target_tab


def _open_material_settings_dialog():
    """供视频来源组件回调使用：直接打开素材服务设置。"""
    _open_settings_dialog("material")


def _open_voice_settings_dialog():
    """供语音组件使用：直接打开语音与音频设置。"""
    _open_settings_dialog("voice")


def _dismiss_automation_dialog():
    """Dismiss 24-Hour Autonomous Autopilot dialog."""
    st.session_state["automation_dialog_open"] = False
    st.session_state.pop("auto_topics_textarea", None)
    st.session_state.pop("auto_topics_input", None)


def _open_automation_dialog():
    """Open 24-Hour Autonomous Autopilot dialog."""
    st.session_state["automation_dialog_open"] = True
    st.session_state["automation_data_stale"] = True
    st.session_state.pop("auto_topics_textarea", None)
    st.session_state.pop("auto_topics_input", None)


def _fetch_stock_studio_automation(user_email, user_id="", token=""):
    """Fetch automation config from Netlify backend or fall back to local config."""
    import urllib.parse
    try:
        clean_email = urllib.parse.quote(str(user_email or "").strip())
        clean_uid = urllib.parse.quote(str(user_id or "").strip())
        url = f"https://bangai.netlify.app/.netlify/functions/stock-studio-automation?email={clean_email}&userId={clean_uid}"
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        resp = requests.get(url, headers=headers, timeout=8)
        if resp.status_code == 200:
            return resp.json()
    except Exception as exc:
        logger.warning(f"[_fetch_stock_studio_automation] Error: {exc}")
    return {"success": False, "automation": None, "channels": []}


def _save_stock_studio_automation(payload, token=""):
    """Save automation config to Netlify backend."""
    try:
        url = "https://bangai.netlify.app/.netlify/functions/stock-studio-automation"
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        resp = requests.post(url, json=payload, headers=headers, timeout=12)
        if resp.status_code == 200:
            return resp.json()
        return {"success": False, "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}
    except Exception as exc:
        logger.warning(f"[_save_stock_studio_automation] Error: {exc}")
        return {"success": False, "error": str(exc)}


def _render_brand(available_update: str | None = None):
    """渲染项目名称、当前版本和可选的更新入口。"""
    update_link = ""
    if available_update:
        update_label = html.escape(
            tr("Update Available").format(version=available_update)
        )
        # Streamlit 会继续用 Markdown 解析传入的 HTML。这里保持链接为单行，
        # 避免多行字符串的缩进被识别成代码块，导致页面直接显示 HTML 源码。
        update_link = (
            '<a class="mpt-brand__update" '
            f'href="{version_checker.LATEST_RELEASE_PAGE_URL}" '
            'target="_blank" rel="noopener noreferrer" '
            f'aria-label="{update_label}" title="{update_label}">'
            f"{update_label}</a>"
        )
    st.markdown(
        f"""
        <h1 class="mpt-brand">
            <span class="mpt-brand__name">Bang AI</span>
            {update_link}
        </h1>
        """,
        unsafe_allow_html=True,
    )


@st.fragment(run_every="1s")
def _render_pending_version_check():
    """检查未完成时只刷新品牌区域，避免阻塞或反复执行整页表单。"""
    snapshot = version_checker.poll_available_update(config.project_version)
    if snapshot.complete:
        # 检查完成后刷新一次整页，让顶部栏改为静态渲染并停止 fragment 轮询。
        # 该刷新发生在后台请求完成之后，不会延迟初始页面的其它内容。
        st.rerun(scope="app")
    _render_brand()


def _render_top_bar():
    """渲染品牌、任务管理、设置和语言切换组成的页面顶部栏。"""
    # 顶部栏分为品牌区和操作区两个独立区域。窄屏下由 Streamlit
    # 将两个区域整体换行，操作区内部再根据剩余宽度自动换行。
    with st.container(key="top_bar"):
        brand_col, actions_col = st.columns(
            [3.5, 2.0],
            vertical_alignment="center",
            gap="small",
        )

    with brand_col:
        update_snapshot = version_checker.poll_available_update(config.project_version)
        if update_snapshot.complete:
            _render_brand(update_snapshot.available_version)
        else:
            _render_pending_version_check()

    with actions_col:
        with st.container(
            key="top_bar_actions",
            horizontal=True,
            horizontal_alignment="right",
            vertical_alignment="center",
            gap="small",
            width="stretch",
        ):
            _render_task_manager_entry()

            st.button(
                "⚡ Automate",
                key="open_automation_dialog_button",
                type="secondary",
                width="content",
                on_click=_open_automation_dialog,
                help="24-Hour Autonomous Video Autopilot & Topic Queue"
            )

            st.button(
                tr("Settings"),
                key="open_settings_dialog_button",
                type="secondary",
                icon=":material/settings:",
                width="content",
                on_click=_open_settings_dialog,
            )

            language_codes = list(locales.keys())
            selected_index = 0
            for i, code in enumerate(language_codes):
                if code == st.session_state.get("ui_language", ""):
                    selected_index = i

            selected_language_code = st.selectbox(
                "Language / 语言",
                options=language_codes,
                index=selected_index,
                format_func=lambda code: locales[code].get("Language", code),
                key="top_language_code_selector",
                label_visibility="collapsed",
                width=180,
            )
            if selected_language_code:
                previous_language = st.session_state.get("ui_language", "")
                if selected_language_code != previous_language:
                    logger.info(
                        "UI language changed by user: "
                        f"previous_language={previous_language or '<empty>'}, "
                        f"selected_language={selected_language_code}"
                    )
                    st.session_state["ui_language"] = selected_language_code
                    # 浏览器自动识别只影响当前会话；只有用户主动切换下拉框时才
                    # 写入 config.toml，后续新会话将优先使用该明确选择。
                    _set_runtime_config("ui", "language", selected_language_code)
                    _save_runtime_config()
                    # 切换语言会先重跑顶部栏，正文控件尚未渲染就触发 rerun。
                    # 显式保留本次创作内容，防止 Streamlit 清理旧控件状态后，
                    # 新语言页面把已经输入的主题、文案和关键词重置为空。
                    for content_key in ("video_subject", "video_script", "video_terms"):
                        if content_key in st.session_state:
                            st.session_state[content_key] = st.session_state[content_key]
                    # 切换语言后强制刷新，避免 selectbox 继续展示旧语言文案。
                    st.rerun()


support_locales = [
    "hi-IN",
    "en-IN",
    "en-US",
    "ca-ES",
    "zh-CN",
    "zh-HK",
    "zh-TW",
    "de-DE",
    "es-ES",
    "fr-FR",
    "it-IT",
    "ru-RU",
    "vi-VN",
    "th-TH",
    "tr-TR",
]


# -----------------------------------------------------------------------------
# 通用 UI 组件、资源缓存与日志
# -----------------------------------------------------------------------------


@st.cache_data(ttl=30, show_spinner=False)
def get_all_fonts():
    # 字体目录很少变化，但 Streamlit 每次控件交互都会 rerun 页面。短周期缓存
    # 可以避免连续重复 os.walk，同时保证新增字体后最多 30 秒即可被发现。
    fonts = []
    for root, dirs, files in os.walk(font_dir):
        for file in files:
            if file.endswith(".ttf") or file.endswith(".ttc"):
                fonts.append(file)
    fonts.sort()
    return fonts


@st.cache_data(ttl=30, show_spinner=False)
def get_all_songs():
    # 背景音乐与字体使用相同的短周期策略，不做永久缓存，兼顾 rerun 性能和
    # 用户运行期间手动添加音乐文件的场景。
    songs = []
    for root, dirs, files in os.walk(song_dir):
        for file in files:
            if file.endswith(".mp3"):
                songs.append(file)
    return songs


def open_task_folder(task_id):
    try:
        # task_id 应始终是服务端生成的 UUID。这里先做格式校验，避免异常值
        # 通过路径拼接访问任务目录之外的位置，也避免后续打开目录时触发
        # 平台 shell 对特殊字符的解释。
        normalized_task_id = str(UUID(str(task_id)))
        tasks_root = os.path.abspath(os.path.join(root_dir, "storage", "tasks"))
        path = os.path.abspath(os.path.join(tasks_root, normalized_task_id))

        # 即使 UUID 校验通过，也再次确认最终路径仍在任务根目录内，避免
        # 未来调用方调整 task_id 来源时引入路径穿越风险。
        if not path.startswith(tasks_root + os.sep):
            logger.warning(f"invalid task folder path: {path}")
            return

        if os.path.isdir(path):
            webbrowser.open(f"file://{path}")
    except Exception as e:
        logger.exception(f"failed to open task folder: task_id={task_id}, error={e}")


@st.cache_resource
def init_log():
    # 基础日志 Handler 属于进程级资源，而不是页面会话状态。Streamlit 每次组件
    # 交互都会 rerun 页面脚本，代码热重载也可能让缓存失效。日志初始化只能
    # 精确替换终端 Handler，不能清空正在生成任务使用的 WebUI 临时 Handler。
    _lvl = "DEBUG"

    return configure_terminal_logger(
        sys.stdout,
        level=_lvl,
        colorize=True,
    )


init_log()


def tr_optional(key, fallback_language=""):
    loc = locales.get(st.session_state["ui_language"], {})
    value = loc.get("Translation", {}).get(key, "")
    if not value and fallback_language:
        fallback_loc = locales.get(fallback_language, {})
        value = fallback_loc.get("Translation", {}).get(key, "")
    return value if value else ""


def _get_user_tour_identifier() -> str:
    """Resolves a consistent identifier for tracking onboarding tour views per user.
    Guarantees unified view counts across both Normal (embedded) mode and Full Window mode.
    """
    uid = str(st.session_state.get("bangai_user_id", "")).strip()
    if not uid or uid == "guest":
        try:
            qp = st.query_params
            uid = str(qp.get("user_id", "") or qp.get("uid", "")).strip()
        except Exception:
            pass
    if not uid or uid == "guest":
        email = str(st.session_state.get("bangai_email", "")).strip()
        if not email or email == "guest@bangai.local":
            try:
                email = str(st.query_params.get("email", "")).strip()
            except Exception:
                pass
        if email and email != "guest@bangai.local":
            uid = f"email_{email.replace('@', '_at_').replace('.', '_')}"
    if not uid or uid == "guest":
        auth_u = st.session_state.get("bangai_auth_user", {})
        uid = str(auth_u.get("userId") or auth_u.get("id") or "").strip()
    if not uid or uid == "guest":
        try:
            if hasattr(st, "context") and hasattr(st.context, "cookies"):
                c_uid = st.context.cookies.get("bangai_tour_uid")
                if c_uid:
                    uid = str(c_uid).strip()
        except Exception:
            pass
    if not uid or uid == "guest":
        uid = st.session_state.get("guest_user_id", "guest")
    safe_uid = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", str(uid))
    return safe_uid or "guest"


def get_onboarding_view_count(user_id: str) -> int:
    """Reads onboarding tour view count from persistent storage for this user."""
    try:
        central_path = os.path.join(root_dir, "storage", "onboarding_tour_views.json")
        if os.path.exists(central_path):
            with open(central_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if user_id in data:
                    user_entry = data[user_id]
                    if isinstance(user_entry, dict):
                        return int(user_entry.get("views", 0))
                    return int(user_entry)

        user_file = os.path.join(root_dir, "storage", "users", user_id, "tour_views.json")
        if os.path.exists(user_file):
            with open(user_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                return int(data.get("views", 0))
    except Exception as e:
        logger.warning(f"Failed to read onboarding view count for '{user_id}': {e}")
    return 0


def increment_onboarding_view_count(user_id: str) -> int:
    """Increments the view count, writes to disk, and commits cloud volume."""
    current_count = get_onboarding_view_count(user_id)
    new_count = current_count + 1
    try:
        # Save to user-specific directory
        user_dir = os.path.join(root_dir, "storage", "users", user_id)
        utils.safe_makedirs(user_dir, exist_ok=True)
        user_file = os.path.join(user_dir, "tour_views.json")
        with open(user_file, "w", encoding="utf-8") as f:
            json.dump({"views": new_count, "last_viewed": time.time()}, f)

        # Save to centralized registry
        storage_dir = os.path.join(root_dir, "storage")
        utils.safe_makedirs(storage_dir, exist_ok=True)
        central_path = os.path.join(storage_dir, "onboarding_tour_views.json")
        data = {}
        if os.path.exists(central_path):
            try:
                with open(central_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        data[user_id] = {"views": new_count, "last_viewed": time.time()}
        with open(central_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

        _maybe_commit_cloud_volume()
        return new_count
    except Exception as e:
        logger.warning(f"Failed to increment onboarding view count for '{user_id}': {e}")
        return new_count


def render_onboarding_tour():
    user_id = _get_user_tour_identifier()
    session_evaluated_key = f"{ONBOARDING_TOUR_KEY}-session-evaluated"

    # Only evaluate once per Streamlit browser session
    if session_evaluated_key not in st.session_state:
        st.session_state[session_evaluated_key] = True
        _maybe_reload_cloud_volume(min_interval=10.0)
        current_views = get_onboarding_view_count(user_id)
        if current_views >= 2:
            st.session_state[f"{ONBOARDING_TOUR_KEY}-should-run"] = False
            logger.info(f"Onboarding tour skipped for user '{user_id}' (already viewed {current_views} times, max 2)")
        else:
            new_views = increment_onboarding_view_count(user_id)
            st.session_state[f"{ONBOARDING_TOUR_KEY}-should-run"] = True
            logger.info(f"Onboarding tour started for user '{user_id}' (display #{new_views} of 2)")

    if not st.session_state.get(f"{ONBOARDING_TOUR_KEY}-should-run", False):
        return

    # 引导覆盖三个核心入口：设置模型、配置视频主题、生成视频
    steps = [
        Tour.bind(
            "open_settings_dialog_button",
            title=tr("Onboarding Model Settings Title"),
            desc=tr("Onboarding Model Settings Description"),
            side="bottom",
            align="end",
        ),
        Tour.bind(
            "video_subject_field",
            title=tr("Onboarding Creation Settings Title"),
            desc=tr("Onboarding Creation Settings Description"),
            side="bottom",
            align="center",
        ),
        Tour.bind(
            "generate_video_button",
            title=tr("Onboarding Generate Video Title"),
            desc=tr("Onboarding Generate Video Description"),
            side="top",
            align="center",
        ),
    ]

    # 统一注入本地化导航文案并转义
    previous_text = html.escape(tr("Onboarding Previous"))
    next_text = html.escape(tr("Onboarding Next"))
    done_text = html.escape(tr("Onboarding Done"))
    for index, step in enumerate(steps):
        step.popover["prevBtnText"] = f"&larr; {previous_text}"
        step.popover["progressText"] = f"{index + 1} / {len(steps)}"
        if index == len(steps) - 1:
            step.popover["doneBtnText"] = done_text
        else:
            step.popover["nextBtnText"] = f"{next_text} &rarr;"

    tour = Tour(
        steps=steps,
        key=ONBOARDING_TOUR_KEY,
        show_progress=True,
        animate=True,
        overlay_opacity=0.55,
        one_time_tour=False,  # 由 Python 跨模式跨会话精确限制每位用户最多展示 2 次
    )

    # 若当前步骤已结束或被用户手动跳过，立即停止该会话后续的多余渲染
    if tour.result and (tour.result.finished or tour.result.dismissed):
        st.session_state[f"{ONBOARDING_TOUR_KEY}-should-run"] = False
        return

    # 每个 Streamlit 会话只主动启动一次
    auto_start_key = f"{ONBOARDING_TOUR_KEY}-auto-started"
    if not st.session_state.get(auto_start_key, False):
        st.session_state[auto_start_key] = True
        tour.start()


def _render_generation_logs(task_id, task_data=None):
    """渲染后台任务日志快照，保证点击生成按钮后终端控制台立刻可见并实时显示全部真实日志。"""
    if config.ui.get("hide_log", False):
        return

    log_records = webui_task.get_task_logs(task_id)
    if not log_records:
        now_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_records = [
            f"[{now_time}] [INFO] Initializing video generation pipeline for task: {task_id}",
            f"[{now_time}] [INFO] Setting up AI scriptwriter, neural voice, and GPU render workers...",
            f"[{now_time}] [INFO] Streaming live real-time execution logs...",
        ]

    # If task has recorded error, append prominently to terminal log output
    if task_data and isinstance(task_data, dict) and task_data.get("error"):
        err_msg = str(task_data.get("error")).strip()
        now_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        err_entry = f"[{now_time}] [ERROR] Task Failure: {err_msg}"
        if not any(err_msg in line for line in log_records):
            log_records.append(err_entry)

    st.markdown(
        f"""
        <div style="display: flex; align-items: center; justify-content: space-between; margin-top: 1rem; margin-bottom: 0.35rem;">
            <div style="font-weight: 600; font-size: 0.88rem; color: #f0883e; display: flex; align-items: center; gap: 6px;">
                <span style="display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: #22c55e; box-shadow: 0 0 8px #22c55e;"></span>
                <span>Live Generation Terminal Output</span>
            </div>
            <div style="font-size: 0.75rem; color: #8b949e; font-family: monospace;">
                task_id: {task_id}
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    st.code("\n".join(log_records), language="log")


def _render_generation_task_snapshot(task_id, task):
    """根据状态存储中的快照渲染进度、失败原因或最终成片。"""
    if not task:
        st.info(tr("Generating Video"))
        _render_generation_logs(task_id, task)
        return

    state = _normalize_task_state(task.get("state"))
    progress = max(0, min(100, int(task.get("progress", 0) or 0)))
    queue_pos = int(task.get("queue_position", 0) or 0)
    est_wait = task.get("estimated_wait", "")

    if state == "queued" or queue_pos > 0:
        st.warning(
            f"⏳ **In Cloud Render Queue: Position #{queue_pos}** "
            f"| Estimated wait: ~{est_wait or '1-2 mins'}"
        )
        st.info(
            "⚡ **Cloud Parallel Rendering**: 20 active video rendering slots are running in parallel. "
            "Your video will automatically start rendering the moment a slot opens!"
        )
        _render_generation_logs(task_id, task)
        return

    if state == const.TASK_STATE_PROCESSING:
        st.info(tr("Generating Video"))
        st.progress(
            progress,
            text=f"{tr('Task Progress')}: {progress}%",
        )
        _render_generation_logs(task_id, task)
        return

    if state == const.TASK_STATE_FAILED:
        error = str(task.get("error") or "").strip()
        message = tr("Video Generation Failed")
        st.error(f"{message}: {error}" if error else message)
        _render_generation_logs(task_id, task)
        return

    video_files = task.get("videos") or []
    if state != const.TASK_STATE_COMPLETE or not video_files:
        st.error(tr("Video Generation Failed"))
        _render_generation_logs(task_id, task)
        return

    st.success(tr("Video Generation Completed"))
    for warning in task.get("warnings") or []:
        if isinstance(warning, Mapping) and warning.get("code") == "batch_materials_reused":
            st.warning(
                tr("Batch Material Reuse Warning").format(
                    index=warning.get("video_index", ""), count=warning.get("count", 0)
                )
            )
        elif isinstance(warning, Mapping) and warning.get("code") == "sonilo_bgm_failed":
            st.warning(
                tr("Sonilo BGM Fallback Warning").format(
                    index=warning.get("video_index", "")
                )
            )
        elif (
            isinstance(warning, Mapping)
            and warning.get("code") == "elevenlabs_bgm_failed"
        ):
            st.warning(
                tr("ElevenLabs BGM Fallback Warning").format(
                    index=warning.get("video_index", "")
                )
            )
        else:
            st.warning(str(warning))

    try:
        player_cols = st.columns(len(video_files) * 2 + 1)
        for i, url in enumerate(video_files):
            with player_cols[i * 2 + 1]:
                # Modal Cloud HTTP 206 Partial Content range-streaming URL
                # Avoids loading 40MB raw bytes into memory which fails on reverse-proxy
                stream_url = ""
                if task_id:
                    fname = os.path.basename(url) or "final-1.mp4"
                    stream_url = f"https://cmpunktg--bangai-stock-studio-serve.modal.run/api/bangai/download/{task_id}/{fname}"

                played = False
                if stream_url:
                    try:
                        st.video(stream_url)
                        played = True
                    except Exception:
                        played = False

                if not played:
                    if os.path.isfile(url):
                        try:
                            st.video(url)
                            played = True
                        except Exception:
                            try:
                                with open(url, "rb") as vf:
                                    st.video(vf.read())
                                played = True
                            except Exception:
                                pass
                if not played:
                    st.video(url)

                if not os.path.isfile(url) and not stream_url:
                    logger.warning(
                        f"generated video is unavailable for download: "
                        f"task_id={task_id}, video_file={url}"
                    )
                    continue

                download_label = tr("Download Video")
                if len(video_files) > 1:
                    download_label = f"{download_label} {i + 1}"
                download_name = _build_video_download_name(
                    task.get("video_subject"),
                    i + 1,
                    len(video_files),
                )
                snap_btn_cols = st.columns(2)
                with snap_btn_cols[0]:
                    if os.path.isfile(url):
                        with open(url, "rb") as video_file:
                            st.download_button(
                                download_label,
                                data=video_file,
                                file_name=download_name,
                                mime=mimetypes.guess_type(url)[0] or "video/mp4",
                                key=f"download_generated_video_{task_id}_{i}",
                                icon=":material/download:",
                                on_click="ignore",
                                use_container_width=True,
                            )
                    elif stream_url:
                        st.link_button(
                            download_label,
                            stream_url,
                            key=f"download_generated_video_link_{task_id}_{i}",
                            icon=":material/download:",
                            use_container_width=True,
                        )

                with snap_btn_cols[1]:
                    try:
                        task_meta = {}
                        if "sm" in globals() and hasattr(sm, "state"):
                            try:
                                task_meta = sm.state.get_task(task_id) or {}
                            except Exception:
                                pass
                        if not task_meta:
                            snap_task_path = task.get("task_path") or os.path.dirname(url)
                            state_file = os.path.join(snap_task_path, "state.json")
                            if os.path.isfile(state_file):
                                try:
                                    import json
                                    with open(state_file, "r", encoding="utf-8") as f:
                                        task_meta = json.load(f)
                                except Exception:
                                    pass

                        yt_url = task_meta.get("youtube_url") or task.get("youtube_url") or ""
                        if not yt_url:
                            snap_task_path = task.get("task_path") or os.path.dirname(url)
                            params_file = os.path.join(snap_task_path, "params.json")
                            if os.path.isfile(params_file):
                                try:
                                    import json
                                    with open(params_file, "r", encoding="utf-8") as pf:
                                        p_data = json.load(pf)
                                        yt_url = p_data.get("youtube_url") or ""
                                except Exception:
                                    pass

                        yt_url_str = str(yt_url).strip() if yt_url else ""
                        if yt_url_str:
                            if hasattr(st, "link_button"):
                                st.link_button(
                                    "🎬 View on YouTube",
                                    yt_url_str,
                                    key=f"snapshot_view_yt_btn_{task_id}_{i}",
                                    use_container_width=True,
                                    icon=":material/smart_display:",
                                    help=f"Published on YouTube: {yt_url_str}",
                                )
                        else:
                            if hasattr(st, "button") and st.button(
                                "🚀 Upload to YouTube",
                                key=f"snapshot_yt_upload_btn_{task_id}_{i}",
                                use_container_width=True,
                                icon=":material/upload:",
                                help="Publish this video directly to your connected YouTube channel via Google OAuth",
                            ):
                                snap_task_path = task.get("task_path") or os.path.dirname(url)
                                st.session_state["active_yt_task_dialog"] = {
                                    "task_id": task_id,
                                    "video_file": url,
                                    "task_path": snap_task_path,
                                    "subject": task.get("video_subject") or task.get("subject", task_id),
                                }
                                if hasattr(st, "rerun"):
                                    st.rerun(scope="app")
                    except Exception as yt_exc:
                        logger.warning(f"failed to render snapshot YouTube upload button: {yt_exc}")
    except Exception as exc:
        logger.exception(
            f"failed to render generated video preview: task_id={task_id}, "
            f"video_files={video_files}, error={exc}"
        )

    _render_generation_logs(task_id, task)
    if st.session_state.get("handled_generation_task_id") != task_id:
        # Fragment 可能重复渲染同一个完成任务。无论是否开启自动打开目录，
        # 每个任务都只处理一次完成事件，避免重复弹出资源管理器或重复写入日志。
        st.session_state["handled_generation_task_id"] = task_id
        if config.ui.get("open_task_folder_on_completion", True):
            open_task_folder(task_id)
        logger.info(f"{tr('Video Generation Completed')}: task_id={task_id}")


@st.fragment(run_every=webui_task.TASK_LOG_REFRESH_INTERVAL_SECONDS)
def _render_running_generation_task(task_id):
    """只在任务运行期间轮询；结束后切回静态结果，停止不必要的定时刷新。"""
    task = None
    try:
        task = sm.state.get_task(task_id)
    except Exception as exc:
        logger.exception(
            f"failed to query WebUI generation task: task_id={task_id}, error={exc}"
        )

    # Fallback to state.json or disk inspection if sm.state is empty in this session
    if not task or not task.get("videos"):
        try:
            import glob
            tasks_root = os.path.realpath(utils.task_dir())
            task_path = os.path.realpath(os.path.join(tasks_root, str(task_id)))
            state_file = os.path.join(task_path, "state.json")
            if not os.path.isfile(state_file):
                base_storage = os.path.abspath(os.path.join(utils.root_dir(), "storage"))
                cand_states = glob.glob(os.path.join(base_storage, "users", "*", "tasks", str(task_id), "state.json"))
                cand_states += glob.glob(os.path.join(base_storage, "tasks", str(task_id), "state.json"))
                if cand_states:
                    state_file = cand_states[0]
                    task_path = os.path.dirname(state_file)

            if os.path.isfile(state_file):
                with open(state_file, "r", encoding="utf-8") as f:
                    disk_task = json.load(f)
                    if disk_task:
                        task = disk_task
            if not task or not task.get("videos"):
                final_vid = _find_final_task_video(task_path)
                if final_vid:
                    task = {
                        "task_id": task_id,
                        "state": const.TASK_STATE_COMPLETE,
                        "progress": 100,
                        "videos": [final_vid],
                    }
        except Exception:
            pass

    state = _normalize_task_state((task or {}).get("state"))
    if state in {const.TASK_STATE_COMPLETE, const.TASK_STATE_FAILED}:
        _remove_active_generation_task(task_id)
        # 完整页面脚本现在没有耗时生成逻辑，可以安全 rerun 并把结果改为静态
        # 渲染。这样任务结束后不会让浏览器永久保留一个两秒轮询的 Fragment。
        st.rerun(scope="app")

    _render_generation_task_snapshot(task_id, task)


def _render_current_generation_task():
    """在生成按钮下方恢复当前页面最近提交任务的可查询 UI。"""
    task_id = st.session_state.get("current_generation_task_id", "")
    if not task_id and not st.session_state.get("_task_reattach_checked", False):
        st.session_state["_task_reattach_checked"] = True
        # Check only once on initial session load, never on normal interaction reruns
        try:
            active_summaries = _collect_task_summaries(limit=5)
            for cand in active_summaries:
                c_state = _task_state_filter_key(cand)
                # Re-attach if it's currently processing/queued
                if c_state == "processing":
                    task_id = cand["task_id"]
                    st.session_state["current_generation_task_id"] = task_id
                    break
                # Or if it completed within the last 15 minutes and was not dismissed
                elif c_state == "complete" and (time.time() - cand.get("mtime", 0) < 900):
                    if not st.session_state.get(f"dismissed_task_{cand['task_id']}", False):
                        task_id = cand["task_id"]
                        st.session_state["current_generation_task_id"] = task_id
                        break
        except Exception as cand_exc:
            logger.debug(f"re-attach task scan note: {cand_exc}")

    if not task_id:
        return

    task = None
    try:
        task = sm.state.get_task(task_id)
    except Exception as exc:
        logger.exception(
            f"failed to query current WebUI task: task_id={task_id}, error={exc}"
        )
        st.error(tr("Video Generation Failed"))
        return

    # Fallback to state.json if sm.state doesn't have it or has missing videos
    if not task or not task.get("videos"):
        try:
            tasks_root = os.path.realpath(utils.task_dir())
            task_path = os.path.realpath(os.path.join(tasks_root, str(task_id)))
            state_file = os.path.join(task_path, "state.json")
            if os.path.isfile(state_file):
                with open(state_file, "r", encoding="utf-8") as f:
                    disk_task = json.load(f)
                    if disk_task and disk_task.get("videos"):
                        task = disk_task
        except Exception:
            pass

    state = _normalize_task_state((task or {}).get("state"))
    if state in {const.TASK_STATE_COMPLETE, const.TASK_STATE_FAILED}:
        _remove_active_generation_task(task_id)
        _render_generation_task_snapshot(task_id, task)
        return

    _render_running_generation_task(task_id)


def get_llm_provider_tips(provider_id, **kwargs):
    # LLM provider 说明文案统一使用 `llm_provider_tips.<provider_id>` 规则。
    # 这样新增 provider 时只需要在 locale 中补文案；没有文案时不展示提示块，
    # 避免 Main.py 里继续堆叠大量中英文硬编码说明。
    provider = get_llm_provider(provider_id)
    if provider is None:
        return ""

    # Provider 配置说明目前统一维护中文和英文两套规范模板；其它界面语言
    # 统一使用英文，避免在 locale 中复制英文后长期不同步。后续某个语种完成
    # 全量翻译后，再将它加入这里的独立维护范围。
    ui_language = st.session_state.get("ui_language", "en")
    tips_language = ui_language if ui_language in {"zh", "en"} else "en"
    tips = (
        locales.get(tips_language, {}).get("Translation", {}).get(provider.tips_key, "")
    )
    if not tips:
        return tips

    service_endpoint = provider.preferred_service_endpoint(
        prefer_international=tips_language == "en"
    )
    api_key_url = (
        service_endpoint.api_key_url
        if service_endpoint
        else provider.effective_api_key_url()
    )
    format_context = {
        "api_key_url": api_key_url,
        "default_model": provider.default_model,
        "default_base_url": (
            service_endpoint.base_url
            if service_endpoint
            else provider.effective_default_base_url
        ),
        "model_docs_url": (
            service_endpoint.model_docs_url
            if service_endpoint and service_endpoint.model_docs_url
            else provider.effective_model_docs_url(
                prefer_international=tips_language == "en"
            )
        ),
        **{
            f"default_{field.config_suffix}": field.default_value
            for field in provider.extra_fields
        },
        **kwargs,
    }
    try:
        return tips.format(**format_context)
    except Exception as e:
        logger.warning(f"format llm provider tips failed: {provider_id}, {e}")
        return tips


def format_llm_connection_error(provider_id, base_url, error):
    """为可明确定位的鉴权错误补充配置检查建议，同时保留原始响应。"""
    error_text = str(error or "").strip()
    normalized_error = error_text.lower()
    authentication_markers = (
        "401",
        "authentication",
        "invalid api key",
        "invalid_api_key",
        "unauthorized",
    )
    provider = get_llm_provider(provider_id)
    if provider is None or not provider.service_endpoints or not any(
        marker in normalized_error for marker in authentication_markers
    ):
        return error_text

    message = tr_optional(
        provider.authentication_error_key,
        fallback_language="en",
    )
    if not message:
        return error_text
    return message.format(base_url=base_url or "-", error=error_text)


def get_llm_provider_label(provider):
    return tr_optional(provider.label_key) or provider.default_label


def get_tts_provider_tips(provider_id):
    # TTS 配置说明与 LLM Provider 采用相同维护策略：只维护中英文，
    # 其它界面语言统一回退英文，避免复制后长期不同步。
    ui_language = st.session_state.get("ui_language", "en")
    tips_language = ui_language if ui_language in {"zh", "en"} else "en"
    return (
        locales.get(tips_language, {})
        .get("Translation", {})
        .get(f"tts_provider_tips.{provider_id}", "")
    )


def localized_widget_key(name, *parts):
    # 部分 Streamlit selectbox 使用稳定 key 记住选择状态，但展示文本来自 locale。
    # 语言切换时把语言也放进 key，可以强制重建控件，避免选中项仍显示旧语言。
    language = st.session_state.get("ui_language", config.ui.get("language", ""))
    suffix_parts = [name, language, *[str(part) for part in parts if part]]
    return "_".join(suffix_parts)


def stable_selectbox(label, options, default_value, key, format_func=None, **kwargs):
    # Streamlit 1.59 对 selectbox 的状态复用更敏感：如果控件没有固定 key，
    # 或者真实选项只是一组临时下标，页面 rerun 后容易被重新计算的 index 覆盖，
    # 表现为用户第一次选择不生效、需要再选一次。这个 helper 统一用稳定业务值
    # 作为真实选项，并在 session_state 里保存该值；展示文案只通过 format_func
    # 转换，避免翻译文案、选项顺序或上游配置变化影响选择状态。
    options = list(options)
    if not options:
        raise ValueError(f"selectbox options cannot be empty: {key}")

    if default_value not in options:
        default_value = options[0]

    widget_key = localized_widget_key(key)
    selected_value = st.session_state.get(widget_key)
    accepts_custom_value = bool(kwargs.get("accept_new_options"))
    has_valid_custom_value = (
        accepts_custom_value
        and isinstance(selected_value, str)
        and bool(selected_value.strip())
    )
    if selected_value not in options and not has_valid_custom_value:
        # 如果上游选项发生变化（例如切换 TTS provider 后声音列表变了），
        # 旧值已经不合法。控件创建前直接初始化 session_state，之后只让 key
        # 管理状态，不再同时传入 index。这样可以避免 Streamlit 在 rerun 时
        # 用重新计算的 index 覆盖用户刚选择的值，导致第一次选择不生效。
        st.session_state[widget_key] = default_value

    if format_func is None:
        format_func = str

    return st.selectbox(
        label,
        options=options,
        format_func=format_func,
        key=widget_key,
        **kwargs,
    )


# Streamlit 原生 selectbox 暂不支持 HTML optgroup。这里使用 1.59 自带的
# Components v2 封装原生 <select>/<optgroup>，无需引入前端依赖，同时保留浏览器
# 原生的键盘导航、无障碍语义和移动端选择体验。组件只传递固定业务值和翻译文本，
# 不接收任意 HTML，从边界上避免配置内容进入 innerHTML。
_GROUPED_SELECT_COMPONENT = st.components.v2.component(
    "mpt_grouped_select",
    html="""
        <div class="mpt-grouped-select">
            <div class="mpt-grouped-select__label-row">
                <label class="mpt-grouped-select__label"></label>
                <button class="mpt-grouped-select__settings" type="button"></button>
            </div>
            <div class="mpt-grouped-select__control">
                <select></select>
            </div>
        </div>
    """,
    css="""
        .mpt-grouped-select {
            width: 100%;
            color: var(--st-text-color);
            font-family: var(--st-font);
        }

        .mpt-grouped-select__label-row {
            display: flex;
            flex-wrap: wrap;
            align-items: baseline;
            gap: 0.45rem;
            margin-bottom: 0.35rem;
        }

        .mpt-grouped-select__label {
            font-size: 0.875rem;
            line-height: 1.25rem;
        }

        .mpt-grouped-select__settings {
            padding: 0;
            border: 0;
            background: transparent;
            color: var(--st-link-color);
            font: inherit;
            font-size: 0.8rem;
            line-height: 1.25rem;
            cursor: pointer;
        }

        .mpt-grouped-select__settings:hover {
            text-decoration: underline;
            text-underline-offset: 0.15rem;
        }

        .mpt-grouped-select__settings:focus-visible {
            border-radius: 0.2rem;
            outline: 2px solid var(--st-primary-color);
            outline-offset: 2px;
        }

        .mpt-grouped-select__control {
            position: relative;
        }

        .mpt-grouped-select__control::after {
            position: absolute;
            top: 50%;
            right: 1rem;
            width: 0.55rem;
            height: 0.55rem;
            border-right: 2px solid currentColor;
            border-bottom: 2px solid currentColor;
            content: "";
            pointer-events: none;
            transform: translateY(-70%) rotate(45deg);
        }

        .mpt-grouped-select select {
            width: 100%;
            min-height: 2.5rem;
            padding: 0.45rem 2.75rem 0.45rem 0.75rem;
            border: 1px solid color-mix(in srgb, currentColor 20%, transparent);
            border-radius: 0.5rem;
            outline: none;
            appearance: none;
            background: var(--st-secondary-background-color);
            color: inherit;
            font: inherit;
            cursor: pointer;
        }

        .mpt-grouped-select select:hover {
            border-color: color-mix(in srgb, currentColor 36%, transparent);
        }

        .mpt-grouped-select select:focus-visible {
            border-color: var(--st-primary-color);
            box-shadow: 0 0 0 1px var(--st-primary-color);
        }
    """,
    js="""
        export default function(component) {
            const { data, parentElement, setTriggerValue } = component;
            const label = parentElement.querySelector("label");
            const settings = parentElement.querySelector(".mpt-grouped-select__settings");
            const select = parentElement.querySelector("select");

            label.textContent = data.label;
            settings.textContent = data.settingsLabel;
            settings.hidden = !data.settingsLabel;
            select.id = data.controlId;
            label.htmlFor = data.controlId;
            select.setAttribute("aria-label", data.label);
            select.replaceChildren();

            for (const groupData of data.groups) {
                const group = document.createElement("optgroup");
                group.label = groupData.label;
                for (const optionData of groupData.options) {
                    const option = document.createElement("option");
                    option.value = optionData.value;
                    option.textContent = optionData.label;
                    group.appendChild(option);
                }
                select.appendChild(group);
            }

            select.value = data.value;
            const handleChange = () => {
                setTriggerValue("selected", select.value);
            };
            const handleSettings = () => {
                setTriggerValue("settings", true);
            };
            select.addEventListener("change", handleChange);
            settings.addEventListener("click", handleSettings);

            return () => {
                select.removeEventListener("change", handleChange);
                settings.removeEventListener("click", handleSettings);
            };
        }
    """,
)


def grouped_selectbox(
    label,
    groups,
    default_value,
    key,
    format_func=None,
    settings_label="",
    on_settings=None,
):
    """渲染带不可选分组标题的单个下拉框，并返回稳定业务值。"""
    if format_func is None:
        format_func = str

    normalized_groups = []
    valid_values = []
    for group_label, options in groups:
        normalized_options = []
        for option in options:
            valid_values.append(option)
            normalized_options.append(
                {"value": option, "label": str(format_func(option))}
            )
        if normalized_options:
            normalized_groups.append(
                {"label": str(group_label), "options": normalized_options}
            )

    if not valid_values:
        raise ValueError(f"grouped selectbox options cannot be empty: {key}")
    if len(set(valid_values)) != len(valid_values):
        raise ValueError(f"grouped selectbox options must be unique: {key}")
    if default_value not in valid_values:
        default_value = valid_values[0]

    # 业务选择保存在与旧 selectbox 相同的 session key 中，设置预设恢复和
    # 语言切换逻辑无需分叉；组件自身使用独立 key，避免与业务状态冲突。
    widget_key = localized_widget_key(key)
    if widget_key not in st.session_state:
        st.session_state[widget_key] = default_value
    selected_value = st.session_state[widget_key]
    if selected_value not in valid_values:
        selected_value = default_value
        st.session_state[widget_key] = selected_value

    result = _GROUPED_SELECT_COMPONENT(
        key=f"{widget_key}_component",
        data={
            "label": label,
            "settingsLabel": settings_label,
            # 显式关联可见 label 与原生 select。组件 key 由固定业务名称和
            # 语言代码组成，在页面内唯一，既方便鼠标点击标签聚焦控件，
            # 也不会引入随机 ID 导致每次 rerun 都重建前端状态。
            "controlId": f"{widget_key}_control",
            "value": selected_value,
            "groups": normalized_groups,
        },
        on_selected_change=lambda: None,
        on_settings_change=on_settings or (lambda: None),
    )
    changed_value = getattr(result, "selected", None)
    if changed_value in valid_values and changed_value != selected_value:
        st.session_state[widget_key] = changed_value
        # Components v2 在当前脚本轮次返回事件时，本轮传给前端的 data 仍是
        # 事件发生前的旧值。立即自动 rerun，让组件和依赖 video_source 的控件
        # 同时收到新值；否则下拉框会被旧 data 短暂覆盖，用户只能再选一次。
        st.rerun()

    return selected_value


def sync_script_order_concat_mode():
    """在文案顺序匹配开启时固定使用顺序拼接，并在关闭后恢复原选择。"""
    widget_key = localized_widget_key("video_concat_mode_select")
    previous_key = "video_concat_mode_before_script_order_match"
    match_script_order = bool(st.session_state.get("match_materials_to_script", False))

    if match_script_order:
        current_mode = st.session_state.get(widget_key, VideoConcatMode.random.value)
        if current_mode != VideoConcatMode.sequential.value:
            st.session_state[previous_key] = current_mode
        st.session_state[widget_key] = VideoConcatMode.sequential.value
        return

    previous_mode = st.session_state.pop(previous_key, None)
    if previous_mode in {
        VideoConcatMode.sequential.value,
        VideoConcatMode.random.value,
    }:
        st.session_state[widget_key] = previous_mode


def reset_script_system_prompt():
    """将高级脚本设置中的系统提示词恢复为当前版本的默认内容。"""
    st.session_state["custom_system_prompt"] = llm.DEFAULT_SCRIPT_SYSTEM_PROMPT


def reset_subtitle_settings():
    """恢复 WebUI 字幕控件和持久化配置中的默认值。"""
    defaults = DEFAULT_SUBTITLE_SETTINGS
    st.session_state["subtitle_enabled_checkbox"] = defaults["subtitle_enabled"]
    _set_stable_widget_value("font_name_select", defaults["font_name"])
    _set_stable_widget_value("subtitle_position_select", defaults["subtitle_position"])
    _set_stable_widget_value(
        "subtitle_display_mode_select", defaults["subtitle_display_mode"]
    )
    _set_stable_widget_value(
        "subtitle_animation_select", defaults["subtitle_animation"]
    )
    st.session_state["custom_position_input"] = str(defaults["custom_position"])
    st.session_state["font_color_picker"] = defaults["text_fore_color"]
    st.session_state["font_size_slider"] = defaults["font_size"]
    st.session_state["stroke_color_picker"] = defaults["stroke_color"]
    st.session_state["stroke_width_slider"] = defaults["stroke_width"]
    st.session_state["subtitle_background_enabled_checkbox"] = defaults[
        "subtitle_background_enabled"
    ]
    st.session_state["subtitle_background_color_picker"] = defaults[
        "subtitle_background_color"
    ]
    st.session_state["rounded_subtitle_background_checkbox"] = defaults[
        "rounded_subtitle_background"
    ]

    # 同步会持久化的 UI 选项，确保恢复后刷新页面仍保持默认设置。
    for key in (
        "subtitle_enabled",
        "font_name",
        "subtitle_position",
        "subtitle_display_mode",
        "subtitle_animation",
        "custom_position",
        "text_fore_color",
        "font_size",
        "stroke_color",
        "stroke_width",
        "subtitle_background_enabled",
        "subtitle_background_color",
        "rounded_subtitle_background",
    ):
        if key in defaults:
            _set_runtime_config("ui", key, defaults[key])


@st.dialog(tr("Final Prompt Preview"), width="large")
def render_script_prompt_preview(prompt):
    """展示将要发送给大模型的完整脚本生成提示词。"""
    st.code(prompt, language="markdown", wrap_lines=True)


def stable_segmented_control(
    label, options, default_value, key, format_func=None, **kwargs
):
    """使用稳定业务值创建单选分段控件，避免语言切换后状态被展示文案覆盖。"""
    options = list(options)
    if not options:
        raise ValueError(f"segmented control options cannot be empty: {key}")

    if default_value not in options:
        default_value = options[0]

    widget_key = localized_widget_key(key)
    if st.session_state.get(widget_key) not in options:
        st.session_state[widget_key] = default_value

    return st.segmented_control(
        label,
        options=options,
        selection_mode="single",
        required=True,
        format_func=format_func or str,
        key=widget_key,
        **kwargs,
    )


@st.cache_data(ttl=300, show_spinner=False)
def get_groq_model_ids(api_key: str, base_url: str) -> list[str]:
    if not api_key:
        return []

    normalized_base_url = (
        (base_url or "https://api.groq.com/openai/v1").strip().rstrip("/")
    )
    models_url = f"{normalized_base_url}/models"

    try:
        response = requests.get(
            models_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data", [])

        model_ids = []
        for item in data:
            if isinstance(item, dict):
                model_id = item.get("id")
                if isinstance(model_id, str) and model_id.strip():
                    model_ids.append(model_id.strip())

        return sorted(set(model_ids))
    except Exception as e:
        logger.warning(f"failed to fetch groq models: {e}")
        return []


def _get_material_api_keys(config_key):
    """将配置中的素材 API Key 统一转换为 WebUI 可编辑字符串。"""
    api_keys = config.app.get(config_key, [])
    if isinstance(api_keys, str):
        api_keys = [api_keys]
    return ", ".join(api_keys)


def _save_material_api_keys(config_key, value):
    """保存逗号分隔的素材 API Key，并允许用户显式清空旧配置。"""
    normalized_value = value.replace(" ", "")
    keys_list = [k for k in normalized_value.split(",") if k] if normalized_value else []
    _set_runtime_config(
        "app",
        config_key,
        keys_list,
    )
    _save_runtime_config()


def _format_file_size(size_bytes):
    """将字节数格式化为适合设置页展示的紧凑容量文本。"""
    size = float(max(0, size_bytes))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.0f} {unit}" if unit in ("B", "KB") else f"{size:.2f} {unit}"
        size /= 1024
    return f"{size_bytes} B"


@st.cache_data(ttl=30, show_spinner=False)
def _get_video_cache_stats_data(max_age_days=None):
    """
    短周期缓存目录统计，避免设置弹窗内普通控件交互反复扫描大量文件。

    缓存键包含清理天数，因此切换范围只会为每个范围扫描一次；主动刷新或清理
    完成后会显式清空，最多 30 秒的缓存不会影响实际删除时的二次扫描。

    这里只缓存纯 dict，而不是 VideoCacheStats 实例：st.cache_data 需要用 pickle
    序列化返回值，而 pickle 保存自定义类时按「模块名 + 类名」引用，并校验解析
    出来的类与实例的类是同一个对象。Streamlit 源码监视器在本地源码文件发生变化
    时（包含 Windows 上防病毒或索引器引起的偶发事件）会清空 sys.modules 中的
    被监视模块并重新导入；此时仍打开的设置弹窗（Dialog 继承 fragment 行为，
    内部交互不会重建 Main.py 顶层引用）持有的还是旧模块里的类，pickle 会抛
    PicklingError: it's not the same object as ...，并被 Streamlit 包装成
    UnserializableReturnValueError（对应 Streamlit 官方 issue #14593 的已知缺陷）。
    纯 dict 按值序列化、不含类引用，因此不受模块重新导入影响。
    """
    stats = cache_manager.get_video_cache_stats(max_age_days=max_age_days)
    # 字段名与 VideoCacheStats 完全一致，供下方 _get_video_cache_stats 直接展开
    # 还原；今后若 VideoCacheStats 增删字段，需要同步维护这里的字段映射。
    return {
        "file_count": stats.file_count,
        "total_size": stats.total_size,
        "oldest_mtime": stats.oldest_mtime,
        "newest_mtime": stats.newest_mtime,
    }


def _get_video_cache_stats(max_age_days=None) -> cache_manager.VideoCacheStats:
    """在缓存边界之外把纯数据还原为 VideoCacheStats，调用方属性访问方式不变。"""

    # 还原时使用当前生效的 cache_manager 模块；即使模块被重新导入，也只是重建
    # 一个轻量 dataclass，不会再触发 pickle 的「类引用身份」校验。
    return cache_manager.VideoCacheStats(
        **_get_video_cache_stats_data(max_age_days=max_age_days)
    )


def _render_cache_management_settings(panel):
    """渲染默认在线视频素材缓存的统计、预览和安全清理操作。"""
    with panel:
        cleanup_message = st.session_state.pop("video_cache_cleanup_message", None)
        if cleanup_message:
            message_type, message = cleanup_message
            if message_type == "success":
                st.success(message)
            else:
                st.warning(message)

        st.caption(tr("Video Cache Directory"))
        st.code(cache_manager.video_cache_dir(), language="text")

        total_stats = _get_video_cache_stats()
        metric_count, metric_size, metric_oldest = st.columns(3)
        metric_count.metric(tr("Cache File Count"), total_stats.file_count)
        metric_size.metric(
            tr("Cache Total Size"), _format_file_size(total_stats.total_size)
        )
        oldest_text = (
            datetime.fromtimestamp(total_stats.oldest_mtime).strftime("%Y-%m-%d")
            if total_stats.oldest_mtime is not None
            else "-"
        )
        metric_oldest.metric(tr("Oldest Cache Date"), oldest_text)

        st.caption(tr("Video Cache Management Help"))
        cleanup_options = (30, 7, 90, None)
        cleanup_labels = {
            30: tr("Cache Older Than 30 Days"),
            7: tr("Cache Older Than 7 Days"),
            90: tr("Cache Older Than 90 Days"),
            None: tr("All Video Cache"),
        }
        max_age_days = st.selectbox(
            tr("Cache Cleanup Range"),
            options=cleanup_options,
            format_func=lambda value: cleanup_labels[value],
            key="video_cache_cleanup_range",
        )
        cleanup_preview = _get_video_cache_stats(max_age_days=max_age_days)
        st.info(
            tr("Cache Cleanup Preview").format(
                count=cleanup_preview.file_count,
                size=_format_file_size(cleanup_preview.total_size),
            )
        )

        confirm_nonce = st.session_state.get("video_cache_cleanup_confirm_nonce", 0)
        confirmed = st.checkbox(
            tr("Confirm Cache Cleanup"),
            key=f"video_cache_cleanup_confirm_{confirm_nonce}",
        )
        refresh_col, open_col, cleanup_col = st.columns(3)
        if refresh_col.button(
            tr("Refresh Cache Stats"),
            key="refresh_video_cache_stats",
            use_container_width=True,
            icon=":material/refresh:",
        ):
            _get_video_cache_stats_data.clear()
            st.rerun(scope="fragment")

        if open_col.button(
            tr("Open Cache Directory"),
            key="open_video_cache_directory",
            use_container_width=True,
            icon=":material/folder_open:",
        ):
            webbrowser.open(Path(cache_manager.video_cache_dir()).as_uri())

        cleanup_disabled = not confirmed or cleanup_preview.file_count == 0
        if cleanup_col.button(
            tr("Clean Cache Now"),
            key="clean_video_cache_now",
            type="primary",
            disabled=cleanup_disabled,
            use_container_width=True,
            icon=":material/delete_sweep:",
        ):
            result = cache_manager.clean_video_cache(max_age_days=max_age_days)
            message_key = (
                "Cache Cleanup Completed With Failures"
                if result.failed_count
                else "Cache Cleanup Completed"
            )
            st.session_state["video_cache_cleanup_message"] = (
                "warning" if result.failed_count else "success",
                tr(message_key).format(
                    count=result.deleted_count,
                    size=_format_file_size(result.deleted_size),
                    failed=result.failed_count,
                ),
            )
            # Streamlit 不允许在控件实例化后修改同名 session_state。通过递增
            # nonce 让下一次 fragment rerun 创建未勾选的新控件，避免清理完成后
            # 危险确认状态被继续保留。
            st.session_state["video_cache_cleanup_confirm_nonce"] = confirm_nonce + 1
            _get_video_cache_stats_data.clear()
            st.rerun(scope="fragment")


# -----------------------------------------------------------------------------
# 设置预设导出导入与密钥备份
# -----------------------------------------------------------------------------


def _is_credential_config_key(key):
    """判断一个配置项名称是否表示凭据。"""
    return str(key).endswith(CREDENTIAL_KEY_SUFFIXES)


def _is_backup_config_key(section_name, key):
    """凭据本身及其配套配置项都属于密钥备份范围。"""
    if _is_credential_config_key(key):
        return True
    if key in CREDENTIAL_COMPANION_KEYS.get(section_name, ()):
        return True
    return key in NON_LLM_COMPANION_KEYS.get(section_name, ())


def _credential_widget_state_keys(section_name, key):
    """
    返回某个凭据配置项对应的全部 Streamlit 控件 key。

    密码输入框都带 key，Streamlit 中 session_state 的值优先于控件的 value
    参数。恢复备份后必须清除这些残留控件状态，否则页面会继续显示旧密钥，
    并在下一次 rerun 把旧值重新写回配置，让恢复看起来没有生效。多个面板
    共用同一个密钥时会各自持有控件状态，因此返回默认 key 和全部别名。
    """
    if section_name == "app":
        default_widget_key = f"{key}_input"
    else:
        default_widget_key = f"{section_name}_{key}_input"
    return (
        default_widget_key,
        *CREDENTIAL_WIDGET_STATE_ALIASES.get((section_name, key), ()),
    )


def _normalize_backup_value(value):
    """归一化备份值，丢弃空字符串和空列表，避免恢复时覆盖成空配置。"""
    if isinstance(value, list):
        items = [
            str(item).strip()
            for item in value
            if isinstance(item, (str, int, float)) and str(item).strip()
        ]
        return items or None
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        text = str(value).strip()
        return text or None
    return None


def _collect_key_backup(config_sections):
    """从运行期配置分区中收集所有已填写的密钥及其配套配置项。"""
    backup = {}
    for section_name, section in config_sections.items():
        if section_name in KEY_BACKUP_EXCLUDED_SECTIONS:
            continue
        entries = {}
        for key, value in section.items():
            if not _is_backup_config_key(section_name, key):
                continue
            normalized_value = _normalize_backup_value(value)
            if normalized_value is not None:
                entries[key] = normalized_value
        if entries:
            backup[section_name] = entries
    return backup


def _count_backup_keys(backup):
    """统计备份中的配置项数量，用于界面提示和禁用空导出。"""
    return sum(len(entries) for entries in backup.values())


def _build_key_backup_payload(config_sections, app_version):
    """构造密钥备份文件内容。"""
    return {
        "schema": KEY_BACKUP_SCHEMA,
        "version": KEY_BACKUP_VERSION,
        "app_version": str(app_version),
        "keys": _collect_key_backup(config_sections),
    }


def _load_transfer_payload(raw_bytes, schema, version):
    """
    解析导出文件，并校验它确实来自本功能的同一版本。

    用户可能上传任意 JSON。这里只接受声明了正确 schema 和版本的文件，让错误
    提示停留在导入入口，而不是把无法识别的内容写进配置或控件状态。
    Windows 编辑器可能保存带 BOM 的 JSON，因此按 utf-8-sig 解码。
    """
    payload = json.loads(raw_bytes.decode("utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("exported file must contain a JSON object")
    if payload.get("schema") != schema:
        raise ValueError(f"unexpected schema: {payload.get('schema')!r}")
    if payload.get("version") != version:
        raise ValueError(f"unsupported version: {payload.get('version')!r}")
    return payload


def _parse_key_backup(raw_bytes, config_sections):
    """
    解析密钥备份文件，只保留当前版本认识的分区和配置项。

    备份文件可以手工编辑，也可能来自更新的版本。未知分区或非密钥配置项一律
    忽略，避免通过导入功能改写与凭据无关的配置。
    """
    payload = _load_transfer_payload(raw_bytes, KEY_BACKUP_SCHEMA, KEY_BACKUP_VERSION)
    keys = payload.get("keys")
    if not isinstance(keys, dict):
        raise ValueError("key backup file has no keys object")

    restored = {}
    for section_name, entries in keys.items():
        if section_name not in config_sections:
            continue
        if section_name in KEY_BACKUP_EXCLUDED_SECTIONS:
            continue
        if not isinstance(entries, dict):
            continue
        section_entries = {}
        for key, value in entries.items():
            if not _is_backup_config_key(section_name, key):
                continue
            normalized_value = _normalize_backup_value(value)
            if normalized_value is not None:
                section_entries[key] = normalized_value
        if section_entries:
            restored[section_name] = section_entries

    if not restored:
        raise ValueError("key backup file contains no restorable keys")
    return restored


def _build_settings_preset_payload(params, app_version):
    """构造生成参数预设文件内容。"""
    preset_params = {
        key: value
        for key, value in params.items()
        if key not in PRESET_EXCLUDED_PARAM_KEYS
    }
    if params.get("bgm_type") == "preset" and params.get("bgm_file"):
        try:
            builtin_bgm_path = bgm_service.resolve_builtin_bgm_file(
                str(params["bgm_file"])
            )
        except ValueError:
            # 自定义文件属于本机资源，不能进入可移植的设置预设。异常场景下保持
            # 既有排除行为，避免导出文件包含绝对路径或另一台设备不存在的 UUID。
            pass
        else:
            preset_params["bgm_file"] = Path(builtin_bgm_path).name
    return {
        "schema": SETTINGS_PRESET_SCHEMA,
        "version": SETTINGS_PRESET_VERSION,
        "app_version": str(app_version),
        "params": preset_params,
    }


def _parse_settings_preset(raw_bytes):
    """
    解析预设文件并交给 VideoParams 校验。

    预设可以在其它机器上生成，也可能被手工编辑。统一走模型校验可以复用既有
    的取值范围约束，非法预设在导入时就被拒绝，而不是在生成任务时才失败。
    """
    payload = _load_transfer_payload(
        raw_bytes, SETTINGS_PRESET_SCHEMA, SETTINGS_PRESET_VERSION
    )
    preset_params = payload.get("params")
    if not isinstance(preset_params, dict):
        raise ValueError("settings preset file has no params object")

    params_input = {
        key: value
        for key, value in preset_params.items()
        if key not in PRESET_EXCLUDED_PARAM_KEYS
    }
    if preset_params.get("bgm_type") == "preset" and preset_params.get("bgm_file"):
        # 设置预设只能恢复当前版本真实存在的内置歌曲。服务层同时拒绝目录分隔符
        # 和用户上传文件，防止导入文件借试听功能读取任意本机路径。
        builtin_bgm_path = bgm_service.resolve_builtin_bgm_file(
            str(preset_params["bgm_file"])
        )
        params_input["bgm_file"] = Path(builtin_bgm_path).name
    # video_subject 是 VideoParams 的必填字段，但预设允许只保存风格设置。
    params_input.setdefault("video_subject", "")
    return VideoParams.model_validate(params_input).model_dump(mode="json")


def _apply_key_backup(restored_keys):
    """把解析后的密钥写回运行期配置，并清除对应控件的残留状态。"""
    restored_count = 0
    for section_name, entries in restored_keys.items():
        for key, value in entries.items():
            _set_runtime_config(section_name, key, value)
            for widget_key in _credential_widget_state_keys(section_name, key):
                st.session_state.pop(widget_key, None)
            restored_count += 1
    # ElevenLabs 音色列表按密钥缓存，换用另一份备份后必须重新拉取。
    for cache_key in list(st.session_state.keys()):
        if str(cache_key).startswith("elevenlabs_voices_"):
            del st.session_state[cache_key]
    return restored_count


def _apply_pending_settings_preset():
    """在渲染任何控件之前应用已导入的预设。"""
    preset_params = st.session_state.pop("settings_preset_payload", None)
    if not preset_params:
        return False

    _apply_restored_params(preset_params)
    logger.info("applied imported settings preset")
    return True


def _render_settings_transfer(params):
    """渲染生成参数预设的导出与导入入口。"""
    with st.expander(tr("Settings Preset"), expanded=False):
        st.caption(tr("Settings Preset Help"))
        preset_payload = _build_settings_preset_payload(
            params.model_dump(mode="json"), config.project_version
        )
        st.download_button(
            tr("Export Settings"),
            data=json.dumps(preset_payload, ensure_ascii=False, indent=2).encode(
                "utf-8"
            ),
            file_name=SETTINGS_PRESET_FILE_NAME,
            mime="application/json",
            use_container_width=True,
            key="export_settings_preset_button",
            icon=":material/download:",
        )
        uploaded_preset = st.file_uploader(
            tr("Import Settings"),
            type=["json"],
            key="settings_preset_uploader",
        )
        if uploaded_preset is None:
            return
        # 上传的文件在之后每次 rerun 都会重新出现。记录已处理的文件标识，
        # 避免用户改完控件后被同一个预设反复覆盖。
        if st.session_state.get("settings_preset_file_id") == uploaded_preset.file_id:
            return

        st.session_state["settings_preset_file_id"] = uploaded_preset.file_id
        try:
            preset_params = _parse_settings_preset(uploaded_preset.getvalue())
        except Exception as e:
            logger.warning(f"failed to import settings preset: {e}")
            st.error(tr("Settings Preset Import Failed"))
            return

        st.session_state["settings_preset_payload"] = preset_params
        st.rerun()


def _render_key_backup_settings(panel):
    """渲染密钥备份的导出与恢复入口。"""
    with panel:
        backup_message = st.session_state.pop("key_backup_message", None)
        if backup_message:
            message_type, message = backup_message
            if message_type == "success":
                st.success(message)
            else:
                st.error(message)

        st.caption(tr("Key Backup Help"))
        st.warning(tr("Key Backup Warning"))

        backup_payload = _build_key_backup_payload(
            _RUNTIME_CONFIG_SECTIONS, config.project_version
        )
        backup_key_count = _count_backup_keys(backup_payload["keys"])
        st.caption(tr("Key Backup Summary").format(count=backup_key_count))
        st.download_button(
            tr("Export Keys"),
            data=json.dumps(backup_payload, ensure_ascii=False, indent=2).encode(
                "utf-8"
            ),
            file_name=KEY_BACKUP_FILE_NAME,
            mime="application/json",
            disabled=backup_key_count == 0,
            use_container_width=True,
            key="export_key_backup_button",
            icon=":material/download:",
        )

        uploaded_backup = st.file_uploader(
            tr("Import Keys"),
            type=["json"],
            key="key_backup_uploader",
        )
        if uploaded_backup is None:
            return
        if st.session_state.get("key_backup_file_id") == uploaded_backup.file_id:
            return

        st.session_state["key_backup_file_id"] = uploaded_backup.file_id
        try:
            restored_keys = _parse_key_backup(
                uploaded_backup.getvalue(), _RUNTIME_CONFIG_SECTIONS
            )
        except Exception as e:
            logger.warning(f"failed to import key backup: {e}")
            st.session_state["key_backup_message"] = (
                "error",
                tr("Key Restore Failed"),
            )
        else:
            restored_count = _apply_key_backup(restored_keys)
            _save_runtime_config()
            logger.info(f"restored keys from backup file: count={restored_count}")
            st.session_state["key_backup_message"] = (
                "success",
                tr("Keys Restored").format(count=restored_count),
            )
        # 主页面上的 TTS 密钥输入框也需要读取恢复后的配置，因此整页刷新。
        # 设置弹窗的打开状态保存在 session_state 中，刷新后会重新展开。
        st.rerun(scope="app")


# -----------------------------------------------------------------------------
# 设置与提示词弹窗
# -----------------------------------------------------------------------------


def _sync_json2video_api_key_input(widget_key="json2video_api_key_input"):
    """
    同步 json2video 密钥在主页面和设置弹窗控件中的状态。
    纯 BYOK 模式：不加载任何平台预置密钥或环境变量。
    若 session_state 为空且持久化配置中有已保存密钥，则回填控件；
    切勿在预渲染同步阶段盲目用控件的旧 session 值反向覆盖配置，以防止多控件或切页时新保存的密钥被旧值回滚。
    """
    configured_key = str(config.json2video.get("api_key", "") or "").strip()
    if configured_key and (configured_key.startswith("5RBJDXZf") or configured_key.startswith("qGkUqZ4r")):
        configured_key = ""
        config.json2video["api_key"] = ""
        _save_runtime_config()

    current_val = str(st.session_state.get(widget_key, "") or "").strip()
    if current_val and (current_val.startswith("5RBJDXZf") or current_val.startswith("qGkUqZ4r")):
        current_val = ""
        st.session_state[widget_key] = ""

    # 只有首次渲染或会话重连导致控件状态为空时，才从持久化配置中回填
    if not current_val and configured_key:
        st.session_state[widget_key] = configured_key
    elif widget_key not in st.session_state:
        st.session_state[widget_key] = current_val

    return configured_key


def _render_voice_api_settings(panel):
    """渲染语音与音频 API 密钥设置（json2video ElevenLabs Premium、ElevenLabs 原生、Azure 语音等）。"""
    with panel:
        if config.bangai_credits.get("use_bang_voice_credits", False) or config.bangai_credits.get("use_bang_j2v_credits", False):
            st.info("✨ **Bang API Credits Active for Voice & Audio APIs.** Neural TTS and json2video will automatically utilize Bang AI's managed keys. Your custom keys below are preserved as backup.")

        with st.container(border=True):
            st.markdown(f"#### {tr('ElevenLabs Premium (json2video)')}")
            st.caption(
                "Configure your json2video API Key here to use 9,650+ ElevenLabs Premium voices across 31 languages. "
                "Get your key from [json2video.com](https://json2video.com). Once saved, it will be automatically reused."
            )
            saved_j2v_key = _sync_json2video_api_key_input("settings_json2video_api_key_input")
            j2v_api_key = st.text_input(
                tr("json2video API Key"),
                type="password",
                help="Your json2video API Key (from json2video.com dashboard). Stored permanently so you don't need to re-enter it.",
                key="settings_json2video_api_key_input",
            )
            entered_j2v = j2v_api_key.strip()
            if entered_j2v and (entered_j2v.startswith("5RBJDXZf") or entered_j2v.startswith("qGkUqZ4r")):
                entered_j2v = ""
                st.session_state["settings_json2video_api_key_input"] = ""

            current_config_key = str(config.json2video.get("api_key", "") or "").strip()
            if entered_j2v != current_config_key:
                new_key = entered_j2v
                _set_runtime_config("json2video", "api_key", new_key)
                _save_runtime_config()
                # 立即同步到主页面的音频设置控件状态，防止切页或整页 rerun 时因残留旧值而覆盖新密钥
                st.session_state["json2video_api_key_input"] = new_key
                saved_j2v_key = new_key
            else:
                saved_j2v_key = current_config_key

            if saved_j2v_key:
                st.caption(":green[✓ API Key saved & active]")
            else:
                st.caption("Tip: Enter your key above, or save it permanently in **Settings -> Voice & Audio APIs** so you never have to re-enter it.")

            split_col, cc_col = st.columns(2)
            with split_col:
                saved_split = config.json2video.get("split_long_audio", True)
                set_split = st.checkbox(
                    tr("Auto Multi-Chunk Splitter (>60s for 2m, 5m, 10m+ Audio)"),
                    value=saved_split,
                    key="settings_json2video_split_long_input",
                    help="Automatically splits scripts longer than 60s into consecutive parts and stitches them.",
                )
                if set_split != saved_split:
                    _set_runtime_config("json2video", "split_long_audio", set_split)
            with cc_col:
                saved_use_cc = config.json2video.get("use_cloudconvert", False)
                set_cc = st.checkbox(
                    tr("Use CloudConvert Service (.mp4 to .mp3)"),
                    value=saved_use_cc,
                    key="settings_json2video_use_cloudconvert_input",
                    help="Convert MP4 voiceover to MP3 via CloudConvert API. (Optional; local FFmpeg fallback is used if disabled)",
                )
                if set_cc != saved_use_cc:
                    _set_runtime_config("json2video", "use_cloudconvert", set_cc)

            if set_cc:
                saved_cc_key = str(config.json2video.get("cloudconvert_api_key", "") or "").strip()
                cc_key = st.text_input(
                    tr("CloudConvert API Key"),
                    value=saved_cc_key,
                    type="password",
                    key="settings_json2video_cc_key_input",
                )
                if cc_key.strip() != saved_cc_key:
                    _set_runtime_config("json2video", "cloudconvert_api_key", cc_key.strip())

        with st.container(border=True):
            st.markdown(f"#### {tr('ElevenLabs Direct API')}")
            st.caption("Direct ElevenLabs API from [elevenlabs.io](https://elevenlabs.io) for native voices.")
            saved_el_key = str(config.elevenlabs.get("api_key", "") or "").strip()
            el_api_key = st.text_input(
                tr("ElevenLabs API Key"),
                value=saved_el_key,
                type="password",
                help="Your ElevenLabs API key from elevenlabs.io.",
                key="settings_elevenlabs_api_key_input",
            )
            if el_api_key.strip() != saved_el_key:
                _set_runtime_config("elevenlabs", "api_key", el_api_key.strip())
                if "elevenlabs_api_key_input" in st.session_state:
                    st.session_state["elevenlabs_api_key_input"] = el_api_key.strip()

        with st.container(border=True):
            st.markdown(f"#### {tr('Azure Speech API')}")
            st.caption("Microsoft Azure Cognitive Services Speech API credentials.")
            az_col1, az_col2 = st.columns(2)
            with az_col1:
                saved_az_key = str(config.azure.get("speech_key", "") or "").strip()
                az_speech_key = st.text_input(
                    tr("Azure Speech Key"),
                    value=saved_az_key,
                    type="password",
                    key="settings_azure_speech_key_input",
                )
                if az_speech_key.strip() != saved_az_key:
                    _set_runtime_config("azure", "speech_key", az_speech_key.strip())
            with az_col2:
                saved_az_region = str(config.azure.get("speech_region", "") or "").strip()
                az_speech_region = st.text_input(
                    tr("Azure Speech Region"),
                    value=saved_az_region,
                    placeholder="eastus",
                    key="settings_azure_speech_region_input",
                )
                if az_speech_region.strip() != saved_az_region:
                    _set_runtime_config("azure", "speech_region", az_speech_region.strip())


def _collect_current_ui_applied_settings():
    saved_params = st.session_state.get("latest_ui_video_params") or {}
    lang = (
        st.session_state.get("script_language_select")
        or saved_params.get("video_language")
        or config.ui.get("video_language")
        or "hi-IN"
    )
    voice_name = (
        st.session_state.get("voice_name_select")
        or saved_params.get("voice_name")
        or config.app.get("voice_name", "json2video:jU6FDipvScsl0aEFyDoh:Aravinda - Mysteriou - 🇮🇳 Hindi (Male)")
    )
    voice_rate = float(
        st.session_state.get("voice_rate_slider")
        or saved_params.get("voice_rate")
        or config.app.get("voice_rate", 1.1)
    )
    return {
        "video_language": lang,
        "video_aspect": st.session_state.get("video_aspect_radio") or saved_params.get("video_aspect") or config.app.get("video_aspect", "9:16"),
        "video_source": st.session_state.get("video_source_select") or saved_params.get("video_source") or config.app.get("video_source", "pexels"),
        "voice_name": voice_name,
        "voice_speed": voice_rate,
        "voice_rate": voice_rate,
        "llm_provider": st.session_state.get("llm_provider_select") or saved_params.get("llm_provider") or config.app.get("llm_provider", "gemini"),
        "llm_model": st.session_state.get("llm_model_select") or saved_params.get("llm_model") or config.app.get("gemini_model", "gemini-2.5-flash"),
        "paragraph_number": int(st.session_state.get("paragraph_number_slider") or saved_params.get("paragraph_number") or config.app.get("paragraph_number", 2)),
        "subtitle_preset": st.session_state.get("subtitle_preset_select") or saved_params.get("subtitle_preset") or "mrbeast-viral",
        "font_name": st.session_state.get("font_name_select") or saved_params.get("font_name") or config.app.get("font_name", ""),
        "font_size": int(st.session_state.get("font_size_slider") or saved_params.get("font_size") or config.app.get("font_size", 50)),
        "text_fore_color": st.session_state.get("font_color_picker") or saved_params.get("text_fore_color") or config.app.get("text_fore_color", "#FFE600"),
        "stroke_color": st.session_state.get("stroke_color_picker") or saved_params.get("stroke_color") or config.app.get("stroke_color", "#000000"),
        "stroke_width": float(st.session_state.get("stroke_width_slider") or saved_params.get("stroke_width") or config.app.get("stroke_width", 2.0)),
        "bgm_type": st.session_state.get("bgm_type_select") or saved_params.get("bgm_type") or config.app.get("bgm_type", "random"),
        "bgm_volume": float(st.session_state.get("bgm_volume_slider") or saved_params.get("bgm_volume") or config.app.get("bgm_volume", 0.15)),
    }


# ── 24-HOUR AUTONOMOUS VIDEO ENGINE DIALOG ──
@st.dialog(
    "⚡ 24-Hour Autonomous Video Engine",
    width="large",
    on_dismiss=_dismiss_automation_dialog,
)
def _render_automation_dialog():
    user_email = st.session_state.get("bangai_email") or ""
    current_uid = utils.get_current_user_id() or ""
    token = st.session_state.get("bangai_token") or ""

    if "automation_data" not in st.session_state or st.session_state.get("automation_data_stale", True):
        with st.spinner("Loading autonomous configuration..."):
            res = _fetch_stock_studio_automation(user_email, current_uid, token)
            live_channels = []
            try:
                live_channels = youtube_oauth.youtube_oauth_service.fetch_connected_channels(user_id=current_uid)
            except Exception as e:
                logger.warning(f"[Automate Dialog] Error querying connected channels: {e}")
            if res.get("success"):
                st.session_state["automation_data"] = res.get("automation") or {}
                st.session_state["automation_channels"] = live_channels or res.get("channels") or []
                st.session_state["automation_data_stale"] = False
            else:
                st.session_state["automation_data"] = {
                    "status": "PAUSED",
                    "creditMode": "bang_credits",
                    "upcomingTopics": [],
                    "autoUploadToYouTube": True,
                    "youtubePrivacy": "public"
                }
                st.session_state["automation_channels"] = live_channels or []

    auto = st.session_state.get("automation_data", {})
    channels = st.session_state.get("automation_channels", [])
    current_status = auto.get("status", "PAUSED")
    is_active = (current_status == "ACTIVE")
    applied_settings = _collect_current_ui_applied_settings()

    if is_active:
        st.markdown(
            """
            <div style="background: rgba(16, 185, 129, 0.12); border: 1.5px solid rgba(16, 185, 129, 0.4); border-radius: 12px; padding: 14px 18px; margin-bottom: 16px;">
                <div style="display: flex; align-items: center; justify-content: space-between;">
                    <div style="display: flex; align-items: center; gap: 8px;">
                        <span style="display: inline-block; width: 10px; height: 10px; border-radius: 50%; background: #10b981; box-shadow: 0 0 8px #10b981;"></span>
                        <span style="font-weight: 800; color: #10b981; font-size: 15px;">24h Autopilot is ACTIVE</span>
                    </div>
                    <span style="font-size: 12px; color: #10b981; font-weight: 600;">Runs every 24 hours</span>
                </div>
                <div style="font-size: 12.5px; color: #a1a1aa; margin-top: 6px;">
                    Every 24 hours, the autonomous engine picks the top topic from your queue, generates high-definition stock video strictly with your applied studio settings, and uploads it directly to your YouTube channel.
                </div>
            </div>
            """,
            unsafe_allow_html=True
        )
    else:
        st.markdown(
            """
            <div style="background: rgba(245, 158, 11, 0.1); border: 1.5px solid rgba(245, 158, 11, 0.35); border-radius: 12px; padding: 14px 18px; margin-bottom: 16px;">
                <div style="display: flex; align-items: center; justify-content: space-between;">
                    <div style="display: flex; align-items: center; gap: 8px;">
                        <span style="display: inline-block; width: 10px; height: 10px; border-radius: 50%; background: #f59e0b;"></span>
                        <span style="font-weight: 800; color: #f59e0b; font-size: 15px;">24h Autopilot is PAUSED</span>
                    </div>
                    <span style="font-size: 12px; color: #f59e0b; font-weight: 600;">Currently Inactive</span>
                </div>
                <div style="font-size: 12.5px; color: #a1a1aa; margin-top: 6px;">
                    Enable 24h Autopilot to generate and publish videos automatically every 24 hours without manual review.
                </div>
            </div>
            """,
            unsafe_allow_html=True
        )

    # ── Applied UI Settings Preview Box ──
    applied_lang = applied_settings.get("video_language", "hi-IN")
    lang_disp = "🇮🇳 Hindi (हिन्दी / hi-IN)" if "hi" in str(applied_lang).lower() else str(applied_lang)
    v_name = applied_settings.get("voice_name", "")
    voice_disp = v_name.split(":")[-1] if ":" in v_name else (v_name or "Default Voice")
    st.markdown(
        f"""
        <div style="background: rgba(255, 255, 255, 0.035); border: 1px solid rgba(255, 255, 255, 0.09); border-radius: 10px; padding: 12px 16px; margin-bottom: 16px; font-size: 12px;">
            <div style="font-weight: 800; color: #06b6d4; margin-bottom: 8px; display: flex; align-items: center; gap: 6px;">
                <span>⚙️ Active Studio Settings (Applied to all Automated Videos):</span>
            </div>
            <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px; color: #e2e8f0;">
                <div>🌐 <strong>Script Language:</strong> <span style="color: #38bdf8; font-weight: 700;">{lang_disp}</span></div>
                <div>🎙️ <strong>Voice:</strong> <span style="color: #4ade80; font-weight: 700;">{voice_disp}</span></div>
                <div>📐 <strong>Aspect Ratio:</strong> {applied_settings.get('video_aspect', '9:16')}</div>
                <div>🎬 <strong>Video Source:</strong> {applied_settings.get('video_source', 'pexels').upper()}</div>
                <div>🎨 <strong>Subtitles:</strong> {applied_settings.get('font_size', 50)}px • {applied_settings.get('text_fore_color', '#FFE600')}</div>
                <div>🎵 <strong>BGM Volume:</strong> {applied_settings.get('bgm_volume', 0.15)}</div>
            </div>
        </div>
        """,
        unsafe_allow_html=True
    )

    btn_col1, btn_col2 = st.columns([1, 1], gap="medium")
    with btn_col1:
        if is_active:
            if st.button("⏸️ Pause 24h Autopilot", type="secondary", use_container_width=True, key="toggle_auto_btn"):
                toggle_res = _save_stock_studio_automation({"action": "toggle", "email": user_email, "userId": current_uid}, token)
                if toggle_res.get("success"):
                    st.session_state["automation_data"]["status"] = toggle_res.get("status")
                    st.toast("Autopilot paused.")
                    st.rerun()
        else:
            if st.button("▶️ Activate 24h Autopilot", type="primary", use_container_width=True, key="toggle_auto_btn"):
                toggle_res = _save_stock_studio_automation({"action": "toggle", "email": user_email, "userId": current_uid}, token)
                if toggle_res.get("success"):
                    st.session_state["automation_data"]["status"] = toggle_res.get("status")
                    st.toast("⚡ Autopilot activated!")
                    st.rerun()

    with btn_col2:
        if st.button("⚡ Run Today's Topic Now", type="secondary", use_container_width=True, key="run_now_auto_btn"):
            with st.spinner("⏳ Dispatching today's autonomous video task to Modal GPU..."):
                current_topics_raw = str(st.session_state.get("auto_topics_textarea", "") or "\n".join(auto.get("upcomingTopics") or [])).strip()
                current_topics = [t.strip() for t in current_topics_raw.split("\n") if t.strip()]
                cur_settings = _collect_current_ui_applied_settings()
                run_payload = {
                    "action": "run-now",
                    "email": user_email,
                    "userId": current_uid,
                    "upcomingTopics": current_topics if current_topics else None,
                    "settings": cur_settings,
                    "creditMode": auto.get("creditMode", "bang_credits"),
                    "autoUploadToYouTube": auto.get("autoUploadToYouTube", True),
                    "selectedChannelId": auto.get("selectedChannelId", "")
                }
                run_res = _save_stock_studio_automation(run_payload, token)
                if run_res.get("success"):
                    task_id = str(run_res.get("taskId") or "")
                    topic = run_res.get("topic") or "Autonomous Video"
                    st.session_state["current_generation_task_id"] = task_id
                    _add_active_generation_task(task_id, subject=topic)
                    st.session_state["automation_dialog_open"] = False
                    st.session_state["automation_data_stale"] = True
                    try:
                        import modal
                        modal.Volume.from_name("bangai-storage").reload()
                    except Exception:
                        pass
                    st.toast(f"🚀 Started! Task {task_id[:8]}", icon="⚡")
                    st.rerun()
                else:
                    st.error(f"Failed: {run_res.get('error')}")

    st.divider()

    st.markdown("#### ⚡ Video Rendering Credit Mode")
    credit_mode_options = [
        "⚡ Bang API Credits (System Rotated Keys)",
        "🔑 BYOK Keys (Your Personal Keys)"
    ]
    cur_mode_idx = 0 if auto.get("creditMode") == "bang_credits" else 1
    selected_mode = st.radio(
        "Credit Provider",
        options=credit_mode_options,
        index=cur_mode_idx,
        key="auto_credit_mode_radio",
        label_visibility="collapsed"
    )
    chosen_credit_mode = "bang_credits" if selected_mode.startswith("⚡") else "byok"
    if chosen_credit_mode == "bang_credits":
        st.caption("ℹ️ Uses platform managed rotated keys for Gemini 2.5 Flash, ElevenLabs Hindi/English voices, and Pexels stock footage.")
    else:
        st.caption("ℹ️ Uses your personal API keys configured in Stock Studio Settings.")

    st.divider()

    st.markdown("#### 📋 Upcoming Topics Queue")
    st.caption("Enter the video topics for the upcoming days (one topic per line). Every 24 hours, the top topic is processed and rendered.")

    q_col1, q_col2, q_col3 = st.columns(3)
    sample_text = None
    with q_col1:
        if st.button("+ Add Mysteries", use_container_width=True, key="add_mysteries_btn"):
            sample_text = ["Top 5 Unexplained Mysteries of Area 51", "Secrets of Bermuda Triangle Flight 19", "Deep Ocean Ancient Leviathan Legends"]
    with q_col2:
        if st.button("+ Add Tech", use_container_width=True, key="add_tech_btn"):
            sample_text = ["Quantum Computing Breakthroughs of 2026", "How Neuralink Brain Interfaces Work", "Deep Space Telescopes Revealing New Planets"]
    with q_col3:
        if st.button("+ Add Facts", use_container_width=True, key="add_facts_btn"):
            sample_text = ["3 Dark Psychological Facts About Human Behavior", "Mind-Blowing Space Scale Facts", "Ancient Inventions Way Ahead of Their Time"]

    existing_topics = auto.get("upcomingTopics") or []
    db_topics_str = "\n".join(existing_topics)
    if "auto_topics_textarea" not in st.session_state:
        st.session_state["auto_topics_textarea"] = db_topics_str

    if sample_text:
        current_topics_raw = str(st.session_state.get("auto_topics_textarea", db_topics_str)).strip()
        cur_t = [t.strip() for t in current_topics_raw.split("\n") if t.strip()]
        for s in sample_text:
            if s not in cur_t:
                cur_t.append(s)
        st.session_state["auto_topics_textarea"] = "\n".join(cur_t)
        st.rerun()

    topics_val = st.text_area(
        "Upcoming Topics",
        value=st.session_state.get("auto_topics_textarea", db_topics_str),
        height=140,
        placeholder="Enter topics (one per line)...\nExample:\nTop 5 Unexplained Mysteries of Area 51\nSecrets of Bermuda Triangle Flight 19\nDeep Ocean Ancient Leviathan Legends",
        key="auto_topics_textarea",
        label_visibility="collapsed"
    )
    current_raw_topics = str(st.session_state.get("auto_topics_textarea", "") or topics_val or "").strip()
    topics_list = [t.strip() for t in current_raw_topics.split("\n") if t.strip()]
    st.caption(f"📊 Total queued topics: **{len(topics_list)} topics**")

    st.divider()

    st.markdown("#### 📺 YouTube Auto-Upload Integration")
    auto_upload_enabled = st.checkbox(
        "Automatically upload rendered video to YouTube channel upon completion",
        value=auto.get("autoUploadToYouTube", True),
        key="auto_upload_yt_check"
    )

    selected_channel_id = auto.get("selectedChannelId", "")
    if auto_upload_enabled:
        channels = st.session_state.get("automation_channels")
        if not channels:
            try:
                channels = youtube_oauth.youtube_oauth_service.fetch_connected_channels(user_id=current_uid)
                if channels:
                    st.session_state["automation_channels"] = channels
            except Exception:
                channels = []

        if channels and len(channels) > 0:
            channel_ids = [c["channelId"] for c in channels if c.get("channelId")]
            if not selected_channel_id or selected_channel_id not in channel_ids:
                default_ch = next((c for c in channels if c.get("isDefault")), channels[0])
                selected_channel_id = default_ch.get("channelId", "")

            def _format_auto_ch(cid):
                for c in channels:
                    if c.get("channelId") == cid:
                        title = c.get("channelTitle") or c.get("title") or "YouTube Channel"
                        subs = c.get("subscriberCount", "0")
                        d_tag = " ★ [Default]" if c.get("isDefault") else ""
                        e_tag = " ⚠️ (Expired)" if c.get("needsReconnect") else " 🟢"
                        return f"{title} ({subs} subs){d_tag}{e_tag}"
                return cid

            sel_cid = st.selectbox(
                "Upload Channel",
                options=channel_ids,
                index=channel_ids.index(selected_channel_id) if selected_channel_id in channel_ids else 0,
                format_func=_format_auto_ch,
                key="auto_yt_channel_select",
                help="Select which connected YouTube channel autonomous videos will be uploaded to."
            )
            selected_channel_id = sel_cid

            cur_ch = next((c for c in channels if c.get("channelId") == sel_cid), None)
            if cur_ch:
                if cur_ch.get("needsReconnect"):
                    st.warning(f"⚠️ Channel connection expired: {cur_ch.get('reconnectReason') or 'Please reconnect your channel in BangAI Profile.'}")
                else:
                    st.success(f"Connected: **{cur_ch.get('channelTitle') or cur_ch.get('title') or 'YouTube Channel'}** (Subscribers: {cur_ch.get('subscriberCount', '0')})")
        else:
            st.info("ℹ️ Connect your YouTube channel in your [BangAI Profile](https://bangai.netlify.app/#/profile) to enable direct cloud uploads.")

        if st.button("🔄 Refresh Channels", key="auto_yt_refresh_channels_btn", use_container_width=True):
            with st.spinner("Refreshing connected channels..."):
                refreshed = youtube_oauth.youtube_oauth_service.fetch_connected_channels(force_refresh=True, user_id=current_uid)
                st.session_state["automation_channels"] = refreshed
                st.session_state["automation_data_stale"] = True
            st.rerun()

    st.divider()

    if st.button("💾 Save Autopilot Configuration", type="primary", use_container_width=True, key="save_auto_settings_btn"):
        with st.spinner("Saving..."):
            cur_settings = _collect_current_ui_applied_settings()
            save_topics_raw = str(st.session_state.get("auto_topics_textarea", "") or topics_val or "").strip()
            save_topics_list = [t.strip() for t in save_topics_raw.split("\n") if t.strip()]
            save_payload = {
                "action": "save",
                "email": user_email,
                "userId": current_uid,
                "upcomingTopics": save_topics_list,
                "settings": cur_settings,
                "creditMode": chosen_credit_mode,
                "autoUploadToYouTube": auto_upload_enabled,
                "selectedChannelId": selected_channel_id
            }
            res = _save_stock_studio_automation(save_payload, token)
            if res.get("success"):
                updated_auto = res.get("automation") or save_payload
                st.session_state["automation_data"] = updated_auto
                st.session_state["automation_data_stale"] = False
                st.session_state["auto_topics_textarea"] = "\n".join(updated_auto.get("upcomingTopics") or save_topics_list)
                st.success("✅ Autopilot configuration saved successfully!")
                time.sleep(1)
                st.session_state["automation_dialog_open"] = False
                st.rerun()
            else:
                st.error(f"Failed to save: {res.get('error')}")


# 设置属于低频操作，使用中等尺寸 Dialog 避免长期占用主页面纵向空间，
# 同时控制阅读行宽，避免弹窗在宽屏设备上显得过于松散。
# Dialog 继承 fragment 行为，内部控件交互只重绘弹窗；函数末尾单独保存配置，
# 关闭时通过回调触发整页同步，确保生成流程读取最新 Provider 和界面设置。
@st.dialog(
    tr("Settings"),
    width="medium",
    on_dismiss=_dismiss_settings_dialog,
)
def _render_settings_dialog():
    with st.container():
        # 历史 hide_config 只用于隐藏旧基础设置面板。改为固定设置入口后，该值
        # 不再有用户可见意义，统一迁移为 false，避免旧配置影响后续版本。
        _set_runtime_config("app", "hide_config", False)
        settings_tab_labels = [
            "🌐 Global Settings (Bang API Credits)",
            tr("LLM Settings Tab"),
            tr("Material API Tab"),
            tr("Voice & Audio API Tab"),
            tr("Auto-Publish Settings"),
            tr("Interface Settings Tab"),
            tr("Key Backup Tab"),
            tr("Cache Management Tab"),
        ]
        settings_tab_targets = {
            "global": "🌐 Global Settings (Bang API Credits)",
            "llm": tr("LLM Settings Tab"),
            "material": tr("Material API Tab"),
            "voice": tr("Voice & Audio API Tab"),
        }
        settings_tabs_key = localized_widget_key("settings_dialog_tabs")
        target_tab = st.session_state.pop("settings_dialog_target_tab", None)
        if target_tab in settings_tab_targets:
            # st.tabs 使用显示 label 作为状态值。入口按钮只保存稳定业务 ID，
            # 到这里再写入当前语言的 label，即可精确定位且兼容语言切换。
            st.session_state[settings_tabs_key] = settings_tab_targets[target_tab]

        (
            global_config_panel,
            middle_config_panel,
            right_config_panel,
            voice_config_panel,
            publish_config_panel,
            left_config_panel,
            key_backup_panel,
            cache_config_panel,
        ) = st.tabs(
            settings_tab_labels,
            key=settings_tabs_key,
            on_change="rerun",
        )

        if st.session_state.pop("settings_saved_dialog_banner", False):
            st.success("✅ **Settings Saved Successfully**: All API credentials and configuration options have been saved.")

        with global_config_panel:
            st.markdown(f"### 🌐 Global Settings — Bang API Credits")
            st.markdown(
                """
                <div style="background: rgba(6, 182, 212, 0.08); border: 1px solid rgba(6, 182, 212, 0.25); border-radius: 10px; padding: 14px 18px; margin-bottom: 20px;">
                    <div style="font-weight: 700; color: #06b6d4; font-size: 14px; margin-bottom: 4px;">
                        ⚡ Zero-Downtime Multi-Key Cloud Pool vs Bring Your Own Key (BYOK)
                    </div>
                    <div style="font-size: 12.5px; opacity: 0.9; line-height: 1.5;">
                        Toggle on <strong>Bang API Credits</strong> for any service below to utilize our website's high-speed, load-balanced system API keys with automatic rate-limit rotation and zero downtime. Leave toggled off to use your own personal API key.
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )

            from app.services.key_rotator import key_rotator
            key_rotator.ensure_fresh_keys(max_age_seconds=15.0)
            pool_stats = key_rotator.get_pool_status()

            # 1. LLM API Credits Card
            st.markdown("#### 🧠 1. AI LLM Script & Storyboard Engine")
            st.caption("Writes high-retention video scripts and visual B-roll keywords using Bang AI's rotated LLM pool.")
            col_l1, col_l2 = st.columns([2.5, 1])
            with col_l1:
                cur_llm_credit = bool(config.bangai_credits.get("use_bang_llm_credits", False))
                use_llm_credit = st.checkbox(
                    "Enable Bang API Credits for LLM (Gemini / OpenAI / DeepSeek / Groq)",
                    value=cur_llm_credit,
                    key="settings_bang_llm_credits_checkbox",
                    help="When enabled, script generation uses Bang AI's managed cloud API keys instead of your personal key.",
                )
                if use_llm_credit != cur_llm_credit:
                    _set_runtime_config("bangai_credits", "use_bang_llm_credits", use_llm_credit)
                    st.rerun()
            with col_l2:
                llm_keys_count = sum(pool_stats.get(p, {}).get("total", 0) for p in ["llm", "gemini", "openai", "deepseek", "groq"])
                if cur_llm_credit:
                    if llm_keys_count > 0:
                        st.success(f"● Bang Credits Active ({llm_keys_count} keys)")
                    else:
                        st.warning("⚠️ Active (0 keys in Atlas pool)")
                else:
                    st.info("○ Personal Key (BYOK)")

            st.divider()

            # 2. JSON2Video API Credits Card
            st.markdown("#### ⚡ 2. JSON2Video Cloud Render & Voice Engine")
            st.caption("Executes cloud composition and ElevenLabs premium voiceover via Bang AI's rotated JSON2Video keys.")
            col_j1, col_j2 = st.columns([2.5, 1])
            with col_j1:
                cur_j2v_credit = bool(config.bangai_credits.get("use_bang_j2v_credits", False))
                use_j2v_credit = st.checkbox(
                    "Enable Bang API Credits for JSON2Video API",
                    value=cur_j2v_credit,
                    key="settings_bang_j2v_credits_checkbox",
                    help="When enabled, JSON2Video rendering and voices will draw from our managed multi-key cluster.",
                )
                if use_j2v_credit != cur_j2v_credit:
                    _set_runtime_config("bangai_credits", "use_bang_j2v_credits", use_j2v_credit)
                    st.rerun()
            with col_j2:
                j2v_keys_count = pool_stats.get("json2video", {}).get("total", 0)
                if cur_j2v_credit:
                    if j2v_keys_count > 0:
                        st.success(f"● Bang Credits Active ({j2v_keys_count} keys)")
                    else:
                        st.warning("⚠️ Active (0 keys in Atlas pool)")
                else:
                    st.info("○ Personal Key (BYOK)")

            st.divider()

            # 3. Stock Footage API Credits Card
            st.markdown("#### 🎬 3. Stock Footage & Media Library (Pexels / Pixabay)")
            st.caption("Fetches HD vertical video clips and stock photography via Bang AI's load-balanced media keys.")
            col_m1, col_m2 = st.columns([2.5, 1])
            with col_m1:
                cur_mat_credit = bool(config.bangai_credits.get("use_bang_material_credits", False))
                use_mat_credit = st.checkbox(
                    "Enable Bang API Credits for Stock Footage API",
                    value=cur_mat_credit,
                    key="settings_bang_material_credits_checkbox",
                    help="When enabled, Pexels and Pixabay video queries will use Bang AI's rotated key pool.",
                )
                if use_mat_credit != cur_mat_credit:
                    _set_runtime_config("bangai_credits", "use_bang_material_credits", use_mat_credit)
                    st.rerun()
            with col_m2:
                mat_keys_count = sum(pool_stats.get(p, {}).get("total", 0) for p in ["stock_footage", "pexels", "pixabay"])
                if cur_mat_credit:
                    if mat_keys_count > 0:
                        st.success(f"● Bang Credits Active ({mat_keys_count} keys)")
                    else:
                        st.warning("⚠️ Active (0 keys in Atlas pool)")
                else:
                    st.info("○ Personal Key (BYOK)")

            st.divider()

            # 4. Voice & TTS API Credits Card
            st.markdown("#### 🎙️ 4. Neural Voice & TTS Audio Engine (Azure / ElevenLabs / SiliconFlow)")
            st.caption("Generates ultra-realistic voices via Bang AI's managed speech and audio API pool.")
            col_v1, col_v2 = st.columns([2.5, 1])
            with col_v1:
                cur_vox_credit = bool(config.bangai_credits.get("use_bang_voice_credits", False))
                use_vox_credit = st.checkbox(
                    "Enable Bang API Credits for Voice & TTS API",
                    value=cur_vox_credit,
                    key="settings_bang_voice_credits_checkbox",
                    help="When enabled, neural speech synthesis uses Bang AI's managed voice key pool.",
                )
                if use_vox_credit != cur_vox_credit:
                    _set_runtime_config("bangai_credits", "use_bang_voice_credits", use_vox_credit)
                    st.rerun()
            with col_v2:
                vox_keys_count = sum(pool_stats.get(p, {}).get("total", 0) for p in ["voice_tts", "azure_speech", "elevenlabs", "siliconflow"])
                if cur_vox_credit:
                    if vox_keys_count > 0:
                        st.success(f"● Bang Credits Active ({vox_keys_count} keys)")
                    else:
                        st.warning("⚠️ Active (0 keys in Atlas pool)")
                else:
                    st.info("○ Personal Key (BYOK)")

            st.markdown("<br>", unsafe_allow_html=True)
            if st.button("🔄 Refresh System Key Status & Cooldowns", key="refresh_bang_credits_btn"):
                key_rotator.reload_keys(force_remote=True)
                st.toast("⚡ System API key pools refreshed from Atlas cloud!")
                st.rerun()

        with publish_config_panel:
            st.markdown(f"### 🎬 {tr('BangAI Google OAuth YouTube Publishing')}")
            st.caption("Official Google YouTube Data API v3 integration with direct Resumable Upload streaming (Zero extra cost).")

            oauth_enabled = config.youtube_oauth.get("enabled", True)
            col_oe1, col_oe2 = st.columns([1, 1])
            with col_oe1:
                enable_yt_oauth = st.checkbox(
                    "Enable BangAI Google OAuth Publishing",
                    value=oauth_enabled,
                    key="settings_youtube_oauth_enabled_checkbox",
                )
                if enable_yt_oauth != oauth_enabled:
                    _set_runtime_config("youtube_oauth", "enabled", enable_yt_oauth)

            if enable_yt_oauth:
                saved_upload_mode = config.youtube_oauth.get("upload_mode", "manual")
                mode_options = ["manual", "auto"]
                mode_labels = {
                    "manual": "✋ Manual Review Mode (Review in Task Manager first before uploading)",
                    "auto": "⚡ Automatic Mode (Auto-upload to YouTube immediately when rendering finishes)",
                }
                upload_mode = st.radio(
                    "Publishing Mode",
                    options=mode_options,
                    index=mode_options.index(saved_upload_mode) if saved_upload_mode in mode_options else 0,
                    format_func=mode_labels.get,
                    key="settings_youtube_oauth_upload_mode_radio",
                    help="Choose whether videos should upload automatically or wait for manual review in the Task Manager.",
                )
                if upload_mode != saved_upload_mode:
                    _set_runtime_config("youtube_oauth", "upload_mode", upload_mode)

                channels = youtube_oauth.youtube_oauth_service.fetch_connected_channels()
                if channels:
                    channel_ids = [c["channelId"] for c in channels]
                    saved_cid = config.youtube_oauth.get("selected_channel_id", "")
                    if not saved_cid or saved_cid not in channel_ids:
                        default_ch = next((c for c in channels if c.get("isDefault")), channels[0])
                        saved_cid = default_ch["channelId"]
                        _set_runtime_config("youtube_oauth", "selected_channel_id", saved_cid)

                    def _format_ch(cid):
                        for c in channels:
                            if c["channelId"] == cid:
                                title = c.get("channelTitle", "Channel")
                                subs = c.get("subscriberCount", "0")
                                d_tag = " ★ [Default]" if c.get("isDefault") else ""
                                e_tag = " ⚠️ (Expired)" if c.get("needsReconnect") else " 🟢"
                                return f"{title} ({subs} subs){d_tag}{e_tag}"
                        return cid

                    sel_cid = st.selectbox(
                        "Target YouTube Channel",
                        options=channel_ids,
                        index=channel_ids.index(saved_cid) if saved_cid in channel_ids else 0,
                        format_func=_format_ch,
                        key="settings_youtube_oauth_channel_selectbox",
                        help="Select which connected YouTube channel videos will be uploaded to.",
                    )
                    if sel_cid != config.youtube_oauth.get("selected_channel_id"):
                        _set_runtime_config("youtube_oauth", "selected_channel_id", sel_cid)

                    cur_ch = next((c for c in channels if c["channelId"] == sel_cid), None)
                    if cur_ch:
                        if cur_ch.get("needsReconnect"):
                            st.warning(f"⚠️ Channel connection expired: {cur_ch.get('reconnectReason') or 'Please reconnect your channel in BangAI Profile.'}")
                        else:
                            st.success(f"Connected: **{cur_ch.get('channelTitle')}** (Subscribers: {cur_ch.get('subscriberCount', '0')})")
                else:
                    st.info("ℹ️ No YouTube channels found for your account. Please connect your YouTube channel in your [BangAI Profile](https://bangai.netlify.app/#/profile).")

                if st.button("🔄 Refresh Channels List", key="settings_yt_refresh_channels_btn"):
                    youtube_oauth.youtube_oauth_service.fetch_connected_channels(force_refresh=True)
                    st.rerun()

                col_y1, col_y2 = st.columns(2)
                with col_y1:
                    yt_priv_options = ["public", "unlisted", "private"]
                    saved_yt_priv = config.youtube_oauth.get("default_privacy_status", "public")
                    if saved_yt_priv not in yt_priv_options:
                        saved_yt_priv = "public"
                    selected_yt_priv = st.selectbox(
                        "Default YouTube Privacy Status",
                        options=yt_priv_options,
                        index=yt_priv_options.index(saved_yt_priv),
                        key="settings_youtube_oauth_privacy_selectbox",
                    )
                    if selected_yt_priv != saved_yt_priv:
                        _set_runtime_config("youtube_oauth", "default_privacy_status", selected_yt_priv)

                with col_y2:
                    saved_mfk = config.youtube_oauth.get("made_for_kids", False)
                    selected_mfk = st.selectbox(
                        "YouTube Audience (COPPA)",
                        options=[False, True],
                        index=1 if saved_mfk else 0,
                        format_func=lambda v: "Made for Kids" if v else "Not Made for Kids",
                        key="settings_youtube_oauth_made_for_kids_selectbox",
                    )
                    if selected_mfk != saved_mfk:
                        _set_runtime_config("youtube_oauth", "made_for_kids", selected_mfk)

            st.divider()

            st.markdown(f"### 🌐 {tr('Third-Party Social Syndication (Upload-Post.com)')}")
            st.write(tr("Automatically publish generated videos to social media using upload-post.com"))
            st.info(
                tr("Upload-Post Setup Guide").format(
                    api_keys_url=UPLOAD_POST_API_KEYS_URL,
                    manage_users_url=UPLOAD_POST_MANAGE_USERS_URL,
                )
            )

            is_enabled = config.app.get("upload_post_enabled", False)
            is_auto = config.app.get("upload_post_auto_upload", False)

            # 两个键各自独立:enabled 允许外部流程调用 Upload-Post,
            # auto_upload 才决定渲染完成后是否自动发布。合并成一个复选框会在
            # 两键不一致的配置下,仅打开设置对话框就把 enabled 改写为 False。
            upload_post_enabled = st.checkbox(
                tr("Enable Upload-Post Integration"),
                value=is_enabled,
                key="upload_post_enabled_checkbox"
            )
            if upload_post_enabled != is_enabled:
                _set_runtime_config("app", "upload_post_enabled", upload_post_enabled)

            upload_post_auto_upload = st.checkbox(
                tr("Enable Auto-Publish"),
                value=is_auto,
                key="upload_post_auto_upload_checkbox"
            )
            if upload_post_auto_upload != is_auto:
                _set_runtime_config("app", "upload_post_auto_upload", upload_post_auto_upload)

            upload_post_api_key = st.text_input(
                tr("Upload-Post API Key"),
                value=config.app.get("upload_post_api_key", ""),
                type="password",
                help=tr("Upload-Post API Key Help").format(
                    api_keys_url=UPLOAD_POST_API_KEYS_URL
                ),
                key="upload_post_api_key_input"
            )
            if upload_post_api_key != config.app.get("upload_post_api_key", ""):
                _set_runtime_config("app", "upload_post_api_key", upload_post_api_key)

            upload_post_username = st.text_input(
                tr("Upload-Post Profile Username"),
                value=config.app.get("upload_post_username", ""),
                help=tr("Upload-Post Profile Username Help").format(
                    manage_users_url=UPLOAD_POST_MANAGE_USERS_URL
                ),
                key="upload_post_username_input"
            )
            if upload_post_username != config.app.get("upload_post_username", ""):
                _set_runtime_config("app", "upload_post_username", upload_post_username)

            upload_post_platforms = st.multiselect(
                tr("Platforms"),
                options=["tiktok", "instagram", "youtube"],
                default=config.app.get("upload_post_platforms", ["tiktok", "instagram"]),
                help="Select platforms to publish to",
                key="upload_post_platforms_multiselect"
            )
            if upload_post_platforms != config.app.get("upload_post_platforms", ["tiktok", "instagram"]):
                _set_runtime_config("app", "upload_post_platforms", upload_post_platforms)

            if "youtube" in upload_post_platforms:
                yt_status_options = ["public", "private", "unlisted"]
                yt_saved = config.app.get("upload_post_youtube_privacy_status", "public")
                if yt_saved not in yt_status_options:
                    yt_saved = "public"
                upload_post_youtube_privacy_status = st.selectbox(
                    tr("YouTube Privacy Status"),
                    options=yt_status_options,
                    index=yt_status_options.index(yt_saved),
                    key="upload_post_youtube_privacy_status_selectbox"
                )
                if upload_post_youtube_privacy_status != config.app.get("upload_post_youtube_privacy_status", "public"):
                    _set_runtime_config("app", "upload_post_youtube_privacy_status", upload_post_youtube_privacy_status)

                # 受众声明只影响 YouTube 发布，不改变生成内容或其它平台的请求。
                # 使用真正的布尔选项，避免把展示文字或字符串当成 API 参数。
                saved_audience = config.app.get("upload_post_youtube_made_for_kids", False)
                audience_labels = {False: tr("Not Made for Kids"), True: tr("Made for Kids")}
                made_for_kids = st.selectbox(
                    tr("YouTube Audience"),
                    options=[False, True],
                    # 非法配置保持未选择，不在打开设置时擅自改成非儿童声明。
                    index=int(saved_audience) if isinstance(saved_audience, bool) else None,
                    format_func=lambda v: str(audience_labels.get(v, "")),
                    help=tr("YouTube Audience Help"),
                    key="upload_post_youtube_made_for_kids_selectbox",
                )
                if isinstance(made_for_kids, bool):
                    _set_runtime_config("app", "upload_post_youtube_made_for_kids", made_for_kids)

        # 左侧面板 - 日志设置
        with left_config_panel:
            hide_log = st.checkbox(
                tr("Hide Log"),
                value=bool(config.ui.get("hide_log", False)),
                key="hide_log_checkbox",
            )
            _set_runtime_config("ui", "hide_log", hide_log)

        _render_cache_management_settings(cache_config_panel)
        # 密钥恢复会写回配置并清除密码控件状态，必须在下面渲染这些控件之前执行。
        _render_key_backup_settings(key_backup_panel)

        # 中间面板 - LLM 设置

        with middle_config_panel:
            if config.bangai_credits.get("use_bang_llm_credits", False):
                st.info("✨ **Bang API Credits Active for LLM.** Script generation will automatically use Bang AI's load-balanced key pool. Your custom API key below is preserved as backup.")
            # 下拉顺序、默认 label 和稳定 provider id 全部来自 Registry；locale
            # 只覆盖展示文案，不再让 Main.py 维护第二份 Provider 列表。
            llm_provider_ids = [
                provider.provider_id for provider in LLM_PROVIDER_REGISTRY
            ]
            llm_provider_labels = {
                provider.provider_id: get_llm_provider_label(provider)
                for provider in LLM_PROVIDER_REGISTRY
            }
            saved_llm_provider = config.app.get(
                "llm_provider", DEFAULT_LLM_PROVIDER_ID
            ).lower()
            if saved_llm_provider not in llm_provider_ids:
                saved_llm_provider = DEFAULT_LLM_PROVIDER_ID

            llm_provider = stable_selectbox(
                tr("LLM Provider"),
                options=llm_provider_ids,
                default_value=saved_llm_provider,
                key="llm_provider_select",
                format_func=lambda provider_id: llm_provider_labels[provider_id],
            )
            # 配置表单和 Provider 说明并排展示，减少长说明在窄列中的换行，
            # 同时充分利用基础设置面板的横向空间。
            llm_form_panel, llm_help_panel = st.columns(
                [0.9, 1.1],
                gap="large",
                vertical_alignment="top",
            )
            llm_helper = llm_help_panel.container()
            _set_runtime_config("app", "llm_provider", llm_provider)
            llm_provider_spec = get_llm_provider(llm_provider)
            if llm_provider_spec is None:
                # 正常情况下下拉选项全部来自 Registry，不会进入该分支；保留
                # 明确错误用于诊断损坏的 session state 或后续接入遗漏。
                raise RuntimeError(f"unsupported llm provider: {llm_provider}")

            llm_api_key = config.app.get(llm_provider_spec.config_key("api_key"), "")
            configured_llm_base_url = config.app.get(
                llm_provider_spec.config_key("base_url"), ""
            )
            llm_default_base_url = llm_provider_spec.effective_default_base_url
            llm_base_url = configured_llm_base_url or llm_default_base_url
            llm_model_name = llm_provider_spec.resolve_model_name(
                config.app.get(llm_provider_spec.config_key("model_name"), "")
            )

            provider_tip_context = {}
            selected_service_endpoint = None
            if llm_provider_spec.service_endpoints:
                # Kimi 等 Provider 的中国站和国际站使用不同账号体系。只让用户
                # 选择服务区域，再由 Registry 同步 API 申请入口和 Base URL，
                # 避免手工组合错误。已有空 Base URL 配置继续沿用中国站，只有
                # 尚未填写 Key 的全新配置才根据界面语言推荐对应入口。
                selected_service_endpoint = (
                    llm_provider_spec.select_service_endpoint(
                        configured_llm_base_url,
                        has_api_key=bool(str(llm_api_key).strip()),
                        prefer_international=(
                            st.session_state.get("ui_language", "en") != "zh"
                        ),
                    )
                )
                endpoint_options = [
                    endpoint.endpoint_id
                    for endpoint in llm_provider_spec.service_endpoints
                ] + [CUSTOM_LLM_ENDPOINT_ID]
                default_endpoint_id = (
                    selected_service_endpoint.endpoint_id
                    if selected_service_endpoint
                    else CUSTOM_LLM_ENDPOINT_ID
                )
                endpoint_labels = {
                    endpoint.endpoint_id: (
                        tr_optional(
                            llm_provider_spec.endpoint_label_key(endpoint.endpoint_id),
                            fallback_language="en",
                        )
                        or endpoint.default_label
                    )
                    for endpoint in llm_provider_spec.service_endpoints
                }
                endpoint_labels[CUSTOM_LLM_ENDPOINT_ID] = (
                    tr_optional("Custom API Endpoint", fallback_language="en")
                    or "Custom API Endpoint"
                )
                with llm_form_panel:
                    selected_endpoint_id = stable_selectbox(
                        tr_optional(
                            llm_provider_spec.endpoint_selector_label_key,
                            fallback_language="en",
                        )
                        or tr("API Platform"),
                        options=endpoint_options,
                        default_value=default_endpoint_id,
                        key=f"{llm_provider}_service_endpoint_select",
                        format_func=lambda endpoint_id: endpoint_labels[endpoint_id],
                        help=(
                            tr_optional(
                                llm_provider_spec.endpoint_selector_help_key,
                                fallback_language="en",
                            )
                            or None
                        ),
                    )
                selected_service_endpoint = next(
                    (
                        endpoint
                        for endpoint in llm_provider_spec.service_endpoints
                        if endpoint.endpoint_id == selected_endpoint_id
                    ),
                    None,
                )
                if selected_service_endpoint:
                    llm_base_url = selected_service_endpoint.base_url
                    provider_tip_context.update(
                        {
                            "api_key_url": selected_service_endpoint.api_key_url,
                            "default_base_url": selected_service_endpoint.base_url,
                            "model_docs_url": selected_service_endpoint.model_docs_url,
                        }
                    )
                else:
                    # 自定义模式只保留用户明确保存的地址，不将某个标准区域伪装
                    # 成自定义值。输入为空时配置不会持久化，下一次仍回到兼容默认。
                    llm_base_url = str(configured_llm_base_url or "").strip()

            if llm_provider == "ollama":
                llm_default_base_url = config.get_default_ollama_base_url()
                if not llm_base_url:
                    llm_base_url = llm_default_base_url
                docker_hint = ""
                if config.is_running_in_container():
                    docker_hint = tr_optional(
                        "llm_provider_tips.ollama.docker_hint",
                        fallback_language="en",
                    )
                provider_tip_context["docker_hint"] = docker_hint

            tips = get_llm_provider_tips(llm_provider, **provider_tip_context)
            if tips:
                with llm_helper:
                    st.info(tips)

            st_llm_api_key = llm_api_key
            if llm_provider_spec.show_api_key:
                st_llm_api_key = llm_form_panel.text_input(
                    tr("API Key"),
                    value=llm_api_key,
                    type="password",
                    key=f"{llm_provider}_api_key_input",
                )

            st_llm_base_url = llm_base_url
            if llm_provider_spec.show_base_url:
                st_llm_base_url = llm_form_panel.text_input(
                    tr("Base Url"),
                    value=llm_base_url,
                    key=(
                        f"{llm_provider}_base_url_"
                        f"{selected_service_endpoint.endpoint_id}_input"
                        if selected_service_endpoint
                        else f"{llm_provider}_base_url_custom_input"
                    ),
                    disabled=selected_service_endpoint is not None,
                )
            st_llm_model_name = ""
            if llm_provider == "groq":
                effective_api_key = st_llm_api_key or llm_api_key
                effective_base_url = st_llm_base_url or llm_base_url
                groq_models = get_groq_model_ids(
                    api_key=effective_api_key,
                    base_url=effective_base_url,
                )

                if groq_models:
                    selected_index = 0
                    if llm_model_name in groq_models:
                        selected_index = groq_models.index(llm_model_name)

                    st_llm_model_name = llm_form_panel.selectbox(
                        tr("Model Name"),
                        options=groq_models,
                        index=selected_index,
                        key="groq_model_name_select",
                    )
                else:
                    st_llm_model_name = llm_form_panel.text_input(
                        tr("Model Name"),
                        value=llm_model_name,
                        key="groq_model_name_input",
                    )
                    if effective_api_key:
                        llm_form_panel.caption(tr("Groq Model List Load Failed"))
                    else:
                        llm_form_panel.caption(
                            tr("Groq API Key Required for Model List")
                        )
            else:
                st_llm_model_name = llm_form_panel.text_input(
                    tr("Model Name"),
                    value=llm_model_name,
                    key=f"{llm_provider}_model_name_input",
                )
            # 输入框展示 Registry 默认值，但配置只保存真实的用户覆盖值。
            # 这样默认模型、Base URL 更新后，未自定义的用户能够自动跟随。
            _set_runtime_config(
                "app",
                llm_provider_spec.config_key("api_key"),
                st_llm_api_key,
            )
            _set_runtime_config(
                "app",
                llm_provider_spec.config_key("base_url"),
                normalize_provider_override(
                    st_llm_base_url,
                    llm_default_base_url,
                ),
            )
            _set_runtime_config(
                "app",
                llm_provider_spec.config_key("model_name"),
                normalize_provider_override(
                    st_llm_model_name,
                    llm_provider_spec.default_model,
                ),
            )

            # Provider 专用字段也由 Registry 声明。例如 Cloudflare AI Gateway
            # 需要 Account ID；以后新增类似字段时无需再在 Main.py 增加判断。
            for field in llm_provider_spec.extra_fields:
                field_config_key = llm_provider_spec.config_key(field.config_suffix)
                field_value = llm_form_panel.text_input(
                    tr(field.label_key),
                    value=(config.app.get(field_config_key, "") or field.default_value),
                    type="password" if field.secret else "default",
                    key=f"{llm_provider}_{field.config_suffix}_input",
                )
                _set_runtime_config(
                    "app",
                    field_config_key,
                    normalize_provider_override(
                        field_value,
                        field.default_value,
                    ),
                )

            if llm_form_panel.button(
                tr("Test LLM Connection"),
                key="test_llm_connection_button",
                use_container_width=True,
                type="secondary",
                icon=":material/network_check:",
            ):
                connection_ok = False
                connection_error = ""
                connection_elapsed = 0.0
                with config.try_runtime_config_lock() as lock_acquired:
                    if not lock_acquired:
                        llm_form_panel.warning(tr("Runtime Configuration Busy"))
                    else:
                        with llm_form_panel.spinner(tr("Testing LLM Connection")):
                            connection_ok, connection_error, connection_elapsed = (
                                llm.test_connection()
                            )

                if not lock_acquired:
                    connection_ok = None
                elif connection_ok:
                    llm_form_panel.success(
                        tr("LLM Connection Test Succeeded").format(
                            provider=llm_provider_labels[llm_provider],
                            model=st_llm_model_name or "-",
                            elapsed=f"{connection_elapsed:.2f}",
                        )
                    )
                else:
                    connection_error = format_llm_connection_error(
                        llm_provider,
                        st_llm_base_url,
                        connection_error,
                    )
                    llm_form_panel.error(
                        tr("LLM Connection Test Failed").format(error=connection_error)
                    )

        # 右侧面板 - API 密钥设置
        with right_config_panel:
            if config.bangai_credits.get("use_bang_material_credits", False):
                st.info("✨ **Bang API Credits Active for Stock Footage.** Media search will automatically use Bang AI's load-balanced Pexels/Pixabay keys. Your personal keys below are preserved as backup.")
            # 素材 Provider 按「搜索库存素材 / AI 生成视频 / AI 生成图片」
            # 分组，避免随着 Provider 增多后所有字段在一个长列表中混排。
            # 分组只调整展示层级，不改动已有配置键，旧用户升级后
            # 会继续读取原有 config.toml 值。
            with st.container(border=True):
                st.markdown(f"#### {tr('Stock Video APIs')}")
                st.caption(tr("Stock Video APIs Help"))
                if bool(config.bangai_credits.get("use_bang_material_credits", False)):
                    st.info("⚡ **Bang API Credits Active for Stock Video**: Pexels and Pixabay queries draw directly from Bang AI's load-balanced key pool. Personal keys below are optional BYOK backups.")

                pexels_api_key = _get_material_api_keys("pexels_api_keys")
                pixabay_api_key = _get_material_api_keys("pixabay_api_keys")
                coverr_api_key = _get_material_api_keys("coverr_api_keys")
                pexels_api_key = st.text_input(
                    tr("Pexels API Key"),
                    value=pexels_api_key,
                    type="password",
                    key="pexels_api_keys_input",
                )
                _save_material_api_keys("pexels_api_keys", pexels_api_key)

                pixabay_api_key = st.text_input(
                    tr("Pixabay API Key"),
                    value=pixabay_api_key,
                    type="password",
                    key="pixabay_api_keys_input",
                )
                _save_material_api_keys("pixabay_api_keys", pixabay_api_key)

                coverr_api_key = st.text_input(
                    tr("Coverr API Key"),
                    value=coverr_api_key,
                    type="password",
                    key="coverr_api_keys_input",
                )
                _save_material_api_keys("coverr_api_keys", coverr_api_key)

            with st.container(border=True):
                st.markdown(f"#### {tr('AI Video Generation APIs')}")
                st.caption(tr("AI Video Generation APIs Help"))

                # 视频生成 Provider 按赞助商优先展示，赞助商内部顺序
                # 与 VIDEO_SOURCE_GROUPS 一致：秘塔、OFox、胜算云、火山引擎。
                st.markdown(f"**{tr('Metaso MiniMax H3')}**")
                metaso_api_key = st.text_input(
                    tr("Metaso MiniMax API Key"),
                    value=str(
                        config.app.get("metaso_minimax_api_key", "") or ""
                    ).strip(),
                    type="password",
                    help=tr("Metaso MiniMax API Key Help"),
                    key="metaso_minimax_api_key_input",
                )
                _set_runtime_config(
                    "app", "metaso_minimax_api_key", metaso_api_key.strip()
                )
                configured_metaso_base_url = str(
                    config.app.get(
                        "metaso_minimax_base_url",
                        metaso_minimax.DEFAULT_BASE_URL,
                    )
                    or metaso_minimax.DEFAULT_BASE_URL
                ).strip()
                metaso_base_url = st.text_input(
                    tr("Metaso MiniMax Base URL"),
                    value=(
                        ""
                        if configured_metaso_base_url == metaso_minimax.DEFAULT_BASE_URL
                        else configured_metaso_base_url
                    ),
                    placeholder=metaso_minimax.DEFAULT_BASE_URL,
                    key="metaso_minimax_base_url_input",
                )
                _set_runtime_config(
                    "app",
                    "metaso_minimax_base_url",
                    metaso_base_url.strip() or metaso_minimax.DEFAULT_BASE_URL,
                )
                configured_metaso_resolution = (
                    str(
                        config.app.get(
                            "metaso_minimax_resolution",
                            metaso_minimax.DEFAULT_RESOLUTION,
                        )
                    )
                    .strip()
                    .upper()
                )
                metaso_resolution_options = sorted(
                    metaso_minimax.SUPPORTED_RESOLUTIONS,
                    key=lambda value: value != metaso_minimax.DEFAULT_RESOLUTION,
                )
                resolution_is_valid = (
                    configured_metaso_resolution
                    in metaso_minimax.SUPPORTED_RESOLUTIONS
                )
                if not resolution_is_valid:
                    # 分辨率直接影响计费。手工配置错误时保留原值并要求用户
                    # 主动选择，不能在打开设置弹窗时静默改成价格更高的 2K。
                    st.error(
                        tr("Metaso MiniMax Invalid Resolution").format(
                            value=configured_metaso_resolution,
                            supported=", ".join(metaso_resolution_options),
                        )
                    )
                metaso_resolution = st.selectbox(
                    tr("Metaso MiniMax Resolution"),
                    options=metaso_resolution_options,
                    index=(
                        metaso_resolution_options.index(configured_metaso_resolution)
                        if resolution_is_valid
                        else None
                    ),
                    key="metaso_minimax_resolution_input",
                    help=tr("Metaso MiniMax Resolution Help"),
                    placeholder=tr("Select Metaso MiniMax Resolution"),
                )
                if metaso_resolution is not None:
                    _set_runtime_config(
                        "app", "metaso_minimax_resolution", metaso_resolution
                    )

                st.divider()
                st.markdown("**OfoxAI**")
                st.caption(f"[OfoxAI]({OFOX_REFERRAL_URL}) · {tr('OFox AI Video Help')}")
                ofox_api_key = st.text_input(
                    tr("OFox API Key"),
                    value=str(config.app.get("ofox_api_key", "") or ""),
                    type="password",
                    key="ofox_api_key_input",
                )
                _set_runtime_config("app", "ofox_api_key", ofox_api_key.strip())
                ofox_model = st.text_input(
                    tr("OFox Text-to-Video Model"),
                    value=str(
                        config.app.get(
                            "ofox_text_to_video_model",
                            ofox.DEFAULT_MODEL_ID,
                        )
                        or ofox.DEFAULT_MODEL_ID
                    ),
                    key="ofox_text_to_video_model_input",
                )
                _set_runtime_config(
                    "app", "ofox_text_to_video_model", ofox_model.strip()
                )
                configured_ofox_base_url = str(
                    config.app.get("ofox_base_url", ofox.DEFAULT_BASE_URL)
                    or ofox.DEFAULT_BASE_URL
                ).strip()
                ofox_base_url = st.text_input(
                    tr("OFox Base URL"),
                    value=(
                        ""
                        if configured_ofox_base_url == ofox.DEFAULT_BASE_URL
                        else configured_ofox_base_url
                    ),
                    placeholder=ofox.DEFAULT_BASE_URL,
                    key="ofox_base_url_input",
                )
                _set_runtime_config(
                    "app",
                    "ofox_base_url",
                    ofox_base_url.strip() or ofox.DEFAULT_BASE_URL,
                )
                ofox_vendor_options = [
                    (tr("OFox Vendor BytePlus"), "byteplus"),
                    (tr("OFox Vendor Volcengine"), "volcengine"),
                    (tr("OFox Vendor Auto"), ""),
                ]
                configured_ofox_vendor = str(
                    config.app.get("ofox_provider", ofox.DEFAULT_PROVIDER_TYPE)
                    or ""
                ).strip()
                if configured_ofox_vendor not in {
                    value for _, value in ofox_vendor_options
                }:
                    # 用户在 config.toml 手工钉定了其它厂商名时保留该选择，
                    # 避免打开设置页就被下拉框覆盖回默认值。
                    ofox_vendor_options.append(
                        (configured_ofox_vendor, configured_ofox_vendor)
                    )
                selected_ofox_vendor = stable_selectbox(
                    tr("OFox Upstream Vendor"),
                    options=[value for _, value in ofox_vendor_options],
                    default_value=configured_ofox_vendor,
                    key="ofox_provider_select",
                    format_func=lambda value: dict(
                        (v, label) for label, v in ofox_vendor_options
                    )[value],
                    help=tr("OFox Upstream Vendor Help"),
                )
                _set_runtime_config("app", "ofox_provider", selected_ofox_vendor)

                st.divider()
                st.markdown(f"**{tr('Shengsuan Cloud AI Video')}**")
                app_config_snapshot = config.snapshot_config_with_pending(config.app)
                if (
                    str(app_config_snapshot.get("llm_provider", "") or "").lower()
                    == "shengsuanyun"
                ):
                    # 大模型 Provider 已选胜算云时，视频生成直接复用
                    # 同一密钥，不再展示一个容易引起歧义的独立输入框。
                    st.caption(tr("Shengsuan Cloud API Key Reused"))
                else:
                    configured_loomloom_token = str(
                        app_config_snapshot.get("loomloom_api_token", "") or ""
                    ).strip()
                    loomloom_api_token = st.text_input(
                        tr("Shengsuan Cloud API Key"),
                        value=configured_loomloom_token,
                        type="password",
                        key="loomloom_api_token_input",
                        help=tr("Shengsuan Cloud API Key Help"),
                        placeholder=tr("Shengsuan Cloud API Key Placeholder"),
                    ).strip()
                    _set_runtime_config(
                        "app", "loomloom_api_token", loomloom_api_token
                    )

                st.divider()
                seedance_api_key_value = str(
                    config.app.get("volcengine_seedance_api_key", "") or ""
                ).strip()
                shared_ark_api_key = str(
                    config.app.get("volcengine_api_key", "") or ""
                ).strip()
                environment_ark_api_key = os.getenv(
                    "VOLCENGINE_ARK_API_KEY", ""
                ).strip()
                seedance_reuses_llm_key = bool(
                    not seedance_api_key_value
                    and not environment_ark_api_key
                    and shared_ark_api_key
                )
                seedance_title = f"**{tr('Volcano Engine Seedance')}**"
                if seedance_reuses_llm_key:
                    # 只有复用大模型密钥无法从当前输入框直接看出，保留该提示
                    # 可以避免用户误以为必须重复填写；普通配置状态不再赘述。
                    seedance_title += f" :blue[{tr('Reusing LLM API Key')}]"
                st.markdown(seedance_title)
                seedance_api_key = st.text_input(
                    tr("Volcano Engine Ark API Key"),
                    value=seedance_api_key_value,
                    type="password",
                    help=tr("Volcano Engine Ark API Key Help"),
                    key="volcengine_seedance_api_key_input",
                )
                _set_runtime_config(
                    "app", "volcengine_seedance_api_key", seedance_api_key.strip()
                )
                configured_seedance_model = str(
                    config.app.get(
                        "volcengine_seedance_model",
                        volcengine_seedance.DEFAULT_MODEL_ID,
                    )
                    or volcengine_seedance.DEFAULT_MODEL_ID
                ).strip()
                seedance_model = st.text_input(
                    tr("Volcano Engine Seedance Model"),
                    # 内置默认值通过 placeholder 展示，用户自定义的
                    # 模型或接入点 ID 仍作为真实值展示和保存。
                    value=(
                        ""
                        if configured_seedance_model
                        == volcengine_seedance.DEFAULT_MODEL_ID
                        else configured_seedance_model
                    ),
                    placeholder=volcengine_seedance.DEFAULT_MODEL_ID,
                    key="volcengine_seedance_model_input",
                )
                _set_runtime_config(
                    "app",
                    "volcengine_seedance_model",
                    seedance_model.strip() or volcengine_seedance.DEFAULT_MODEL_ID,
                )
                configured_seedance_base_url = str(
                    config.app.get(
                        "volcengine_seedance_base_url",
                        volcengine_seedance.DEFAULT_BASE_URL,
                    )
                    or volcengine_seedance.DEFAULT_BASE_URL
                ).strip()
                seedance_base_url = st.text_input(
                    tr("Volcano Engine Ark Base URL"),
                    value=(
                        ""
                        if configured_seedance_base_url
                        == volcengine_seedance.DEFAULT_BASE_URL
                        else configured_seedance_base_url
                    ),
                    placeholder=volcengine_seedance.DEFAULT_BASE_URL,
                    key="volcengine_seedance_base_url_input",
                )
                _set_runtime_config(
                    "app",
                    "volcengine_seedance_base_url",
                    seedance_base_url.strip() or volcengine_seedance.DEFAULT_BASE_URL,
                )

                st.divider()
                wavespeed_api_key = _get_material_api_keys("wavespeed_api_keys")
                st.markdown("**WaveSpeed**")
                wavespeed_api_key = st.text_input(
                    tr("WaveSpeed API Key"),
                    value=wavespeed_api_key,
                    type="password",
                    key="wavespeed_api_keys_input",
                )
                _save_material_api_keys("wavespeed_api_keys", wavespeed_api_key)

                st.divider()
                st.markdown(f"**{tr('MuAPI AI Video')}**")
                st.caption(tr("MuAPI AI Video Help"))
                muapi_api_key = st.text_input(
                    tr("MuAPI API Key"),
                    value=str(config.app.get("muapi_api_key", "") or ""),
                    type="password",
                    help=tr("MuAPI API Key Help"),
                    key="muapi_api_key_input",
                )
                _set_runtime_config("app", "muapi_api_key", muapi_api_key.strip())
                configured_muapi_base_url = str(
                    config.app.get("muapi_base_url", muapi.DEFAULT_BASE_URL)
                    or muapi.DEFAULT_BASE_URL
                ).strip()
                muapi_base_url = st.text_input(
                    tr("MuAPI Base URL"),
                    value=(
                        ""
                        if configured_muapi_base_url == muapi.DEFAULT_BASE_URL
                        else configured_muapi_base_url
                    ),
                    placeholder=muapi.DEFAULT_BASE_URL,
                    key="muapi_base_url_input",
                    help=tr("MuAPI Base URL Help"),
                )
                _set_runtime_config(
                    "app",
                    "muapi_base_url",
                    muapi_base_url.strip() or muapi.DEFAULT_BASE_URL,
                )
                configured_muapi_endpoint = str(
                    config.app.get("muapi_video_endpoint", muapi.DEFAULT_ENDPOINT)
                    or muapi.DEFAULT_ENDPOINT
                ).strip()
                muapi_endpoint = st.text_input(
                    tr("MuAPI Video Endpoint"),
                    value=(
                        ""
                        if configured_muapi_endpoint == muapi.DEFAULT_ENDPOINT
                        else configured_muapi_endpoint
                    ),
                    placeholder=muapi.DEFAULT_ENDPOINT,
                    key="muapi_video_endpoint_input",
                    help=tr("MuAPI Video Endpoint Help"),
                )
                _set_runtime_config(
                    "app",
                    "muapi_video_endpoint",
                    muapi_endpoint.strip() or muapi.DEFAULT_ENDPOINT,
                )
                configured_muapi_resolution = str(
                    config.app.get("muapi_resolution", muapi.DEFAULT_RESOLUTION)
                    or muapi.DEFAULT_RESOLUTION
                ).strip()
                muapi_resolution = st.text_input(
                    tr("MuAPI Resolution"),
                    value=(
                        ""
                        if configured_muapi_resolution == muapi.DEFAULT_RESOLUTION
                        else configured_muapi_resolution
                    ),
                    placeholder=muapi.DEFAULT_RESOLUTION,
                    key="muapi_resolution_input",
                    help=tr("MuAPI Resolution Help"),
                )
                _set_runtime_config(
                    "app",
                    "muapi_resolution",
                    muapi_resolution.strip() or muapi.DEFAULT_RESOLUTION,
                )


            with st.container(border=True):
                st.markdown(f"#### {tr('AI Image Generation APIs')}")
                st.caption(tr("AI Image Generation APIs Help"))
                st.markdown(f"**{tr('OpenAI Compatible Text-to-Image')}**")

                openai_image_base_url = st.text_input(
                    tr("OpenAI Image Base URL"),
                    value=str(config.app.get("openai_image_base_url", "") or ""),
                    placeholder="https://api.openai.com/v1",
                    key="openai_image_base_url_input",
                )
                _set_runtime_config(
                    "app", "openai_image_base_url", openai_image_base_url.strip()
                )

                openai_image_api_key = _get_material_api_keys(
                    "openai_image_api_keys"
                )
                openai_image_api_key = st.text_input(
                    tr("OpenAI Image API Key"),
                    value=openai_image_api_key,
                    type="password",
                    help=tr("OpenAI Image API Key Help"),
                    key="openai_image_api_keys_input",
                )
                _save_material_api_keys(
                    "openai_image_api_keys", openai_image_api_key
                )

                openai_image_model = st.text_input(
                    tr("OpenAI Image Model"),
                    value=str(config.app.get("openai_image_model", "") or ""),
                    placeholder="gpt-image-2",
                    key="openai_image_model_input",
                )
                _set_runtime_config(
                    "app", "openai_image_model", openai_image_model.strip()
                )
                # 只展示参考值，不将 OpenAI 官方端点写成默认配置。
                # 兼容服务的 Base URL 和模型 ID 没有统一值；留空不会让
                # 用户在未知情时误连官方付费接口，也不会覆盖旧配置。
                st.caption(tr("OpenAI Image Configuration Example"))

                with st.expander(
                    tr("OpenAI Image Advanced Settings"), expanded=False
                ):
                    openai_image_size = st.text_input(
                        tr("OpenAI Image Size"),
                        value=str(config.app.get("openai_image_size", "") or ""),
                        placeholder="1024x1536",
                        help=tr("OpenAI Image Size Help"),
                        key="openai_image_size_input",
                    )
                    _set_runtime_config(
                        "app", "openai_image_size", openai_image_size.strip()
                    )

                    openai_image_prompt_template = st.text_input(
                        tr("OpenAI Image Prompt Template"),
                        value=str(
                            config.app.get("openai_image_prompt_template", "") or ""
                        ),
                        placeholder="cinematic photo of {term}, photorealistic",
                        help=tr("OpenAI Image Prompt Template Help"),
                        key="openai_image_prompt_template_input",
                    )
                    _set_runtime_config(
                        "app",
                        "openai_image_prompt_template",
                        openai_image_prompt_template.strip(),
                    )

        _render_voice_api_settings(voice_config_panel)

        st.markdown("---")
        save_col1, save_col2 = st.columns([0.65, 0.35], vertical_alignment="center")
        with save_col1:
            st.caption("🔒 All API keys and settings are saved automatically in your isolated cloud volume.")
        with save_col2:
            if st.button(
                tr("Save Settings"),
                key="save_settings_dialog_button",
                type="primary",
                icon=":material/save:",
                use_container_width=True,
            ):
                current_dialog_j2v = str(st.session_state.get("settings_json2video_api_key_input", "") or "").strip()
                configured = str(config.json2video.get("api_key", "") or "").strip()
                if current_dialog_j2v != configured:
                    _set_runtime_config("json2video", "api_key", current_dialog_j2v)
                    st.session_state["json2video_api_key_input"] = current_dialog_j2v
                _save_runtime_config()
                st.session_state["settings_saved_dialog_banner"] = True
                st.toast(tr("Settings saved successfully!"), icon="✅")
                st.rerun()

    _save_runtime_config()


# -----------------------------------------------------------------------------
# 主生成表单：文案、视频、音频与字幕面板
# -----------------------------------------------------------------------------


def _create_loomloom_script_backend():
    """从当前 WebUI/config.toml 配置创建批量文案客户端。"""
    app_config_snapshot = config.snapshot_config_with_pending(config.app)
    settings = loomloom.LoomLoomSettings.from_mapping(app_config_snapshot)
    return loomloom.LoomLoomScriptBackend(settings)


def _create_loomloom_video_backend():
    """使用项目默认 SkillBot 和当前有效凭证创建视频客户端。"""
    app_config_snapshot = config.snapshot_config_with_pending(config.app)
    settings = loomloom.video_settings_from_mapping(app_config_snapshot)
    return loomloom.LoomLoomVideoBackend(settings)


def _effective_loomloom_api_token():
    """读取 WebUI 尚未落盘或 config.toml 中的胜算云 API Key。"""
    app_config_snapshot = config.snapshot_config_with_pending(config.app)
    return loomloom.resolve_api_token(app_config_snapshot)


def _effective_script_generation_backend():
    """读取包含 WebUI 待保存修改的文案生成方式。"""
    app_config_snapshot = config.snapshot_config_with_pending(config.app)
    backend = str(
        app_config_snapshot.get("script_generation_backend", "local") or "local"
    ).strip()
    return backend if backend in {"local", "loomloom"} else "local"




def _script_generation_method_help(selected_backend):
    """让“文案生成方式”的问号内容严格跟随当前选择。"""
    if selected_backend != "loomloom":
        return tr("Script Generation Method Help")

    app_config_snapshot = config.snapshot_config_with_pending(config.app)
    guidance = [tr("LoomLoom Batch Script Generation Help")]
    if (
        str(app_config_snapshot.get("llm_provider", "") or "").strip().lower()
        == "shengsuanyun"
    ):
        guidance.append(tr("Shengsuan Cloud API Key Reused"))
    guidance.append(tr("Shengsuan Cloud API Key Link"))
    return "\n\n".join(guidance)


def _loomloom_video_scene_prompts(video_terms, subject, scene_count):
    """按素材关键词生成有限数量的场景描述，供视频模型逐段生成素材。"""
    if isinstance(video_terms, str):
        terms = [
            term.strip() for term in re.split(r"[,，\n]", video_terms) if term.strip()
        ]
    elif isinstance(video_terms, list):
        terms = [
            str(term or "").strip() for term in video_terms if str(term or "").strip()
        ]
    else:
        terms = []
    fallback = str(subject or "").strip()
    if not terms and fallback:
        terms = [fallback]
    if not terms:
        return ()
    return tuple(
        (
            terms[index % len(terms)]
            if index < len(terms)
            else f"{terms[index % len(terms)]}; alternative camera angle {index + 1}"
        )
        for index in range(int(scene_count))
    )


def _loomloom_video_signature(batch, credential_fingerprint):
    """将全部计费输入和凭证摘要纳入签名，参数变化后强制重新报价。"""
    payload = {
        "inputRows": [dict(row) for row in batch.input_rows],
        "credentialFingerprint": str(credential_fingerprint or "").strip(),
    }
    serialized = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _loomloom_video_account_signature(token):
    """服务地址和凭据共同隔离模型目录及报价，不能跨端点复用已确认状态。"""
    values = config.snapshot_config_with_pending(config.app)
    base_url = str(values.get("loomloom_base_url") or loomloom.DEFAULT_BASE_URL).strip().rstrip("/")
    payload = json.dumps([base_url, str(token or "").strip()])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load_loomloom_video_capability(token, *, force=False):
    """按当前凭证缓存 Profile；刷新失败时保留同一凭证最近的成功结果。"""
    normalized_token = str(token or "").strip()
    if not normalized_token:
        return None

    fingerprint = _loomloom_video_account_signature(normalized_token)
    if st.session_state.get("loomloom_video_capability_fingerprint") != fingerprint:
        st.session_state["loomloom_video_capability"] = None
        st.session_state["loomloom_video_capability_fingerprint"] = fingerprint
        st.session_state["loomloom_video_capability_load_attempt"] = ""
        st.session_state["loomloom_video_capability_error"] = ""

    should_load = force or (
        st.session_state.get("loomloom_video_capability_load_attempt") != fingerprint
    )
    if should_load:
        st.session_state["loomloom_video_capability_load_attempt"] = fingerprint
        try:
            capability = _create_loomloom_video_backend().resolve_video_capability()
        except (loomloom.LoomLoomError, ValueError) as exc:
            logger.warning(
                f"failed to load LoomLoom video capability: error={type(exc).__name__}"
            )
            st.session_state["loomloom_video_capability_error"] = str(exc)
        else:
            st.session_state["loomloom_video_capability"] = capability
            st.session_state["loomloom_video_capability_error"] = ""

    capability = st.session_state.get("loomloom_video_capability")
    return (
        capability if isinstance(capability, loomloom.LoomLoomVideoCapability) else None
    )


def _normalize_loomloom_model_identifier(value):
    """统一展示名和模型 ID 的分隔符、大小写，供本地价格表安全匹配。"""
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", str(value or "").lower())


def _loomloom_video_model_price(model):
    """返回已知模型的（下拉框短价、选中后完整参考价）；未知模型返回空值。"""
    identifiers = {
        _normalize_loomloom_model_identifier(model.model_id),
        _normalize_loomloom_model_identifier(model.display_name),
    }
    for aliases, compact_price, detailed_price in LOOMLOOM_VIDEO_MODEL_PRICES:
        if identifiers.intersection(aliases):
            return compact_price, detailed_price
    return "", ""


def _format_loomloom_video_model_option(model):
    """在模型名右侧展示短价格，避免多档分辨率价格把下拉框撑得过宽。"""
    compact_price, _ = _loomloom_video_model_price(model)
    return f"{model.display_name} · {compact_price}" if compact_price else model.display_name


def _effective_voice_rate_before_audio_panel():
    """视频面板位于音频面板之前，需从现有控件状态或配置读取当前语速。"""
    raw_rate = st.session_state.get(
        localized_widget_key("voice_rate_select"),
        config.ui.get("voice_rate", 1.0),
    )
    try:
        rate = float(raw_rate)
    except (TypeError, ValueError, OverflowError):
        return 1.0
    return rate if math.isfinite(rate) and rate > 0 else 1.0


def _matching_full_voice_preview_duration(script, voice_rate):
    """仅在文案、Provider、音色和语速均未变化时采用完整试听的真实时长。"""
    cached = st.session_state.get("voice_preview_audio")
    if not isinstance(cached, dict) or cached.get("preview_type") != "full":
        return None
    script_digest = hashlib.sha256(str(script or "").encode("utf-8")).hexdigest()
    if cached.get("content_digest") != script_digest:
        return None

    current_tts_server = st.session_state.get(
        localized_widget_key("tts_server_select"),
        config.ui.get("tts_server", "azure-tts-v1"),
    )
    current_voice_name = st.session_state.get(
        localized_widget_key(f"speech_synthesis_select_{current_tts_server}"),
        config.ui.get("voice_name", ""),
    )
    try:
        cached_voice_rate = float(cached.get("voice_rate", 0))
    except (TypeError, ValueError, OverflowError):
        return None
    if (
        cached.get("tts_server") != current_tts_server
        or cached.get("voice_name") != current_voice_name
        or not math.isfinite(cached_voice_rate)
        or not math.isclose(cached_voice_rate, voice_rate)
    ):
        return None

    duration = cached.get("duration")
    if (
        not isinstance(duration, (int, float))
        or not math.isfinite(duration)
        or duration <= 0
    ):
        return None
    return float(duration)


def _loomloom_video_coverage_plan(params):
    """按真实或估算旁白时长推荐素材数；不足部分仍由原有循环逻辑补齐。"""
    script = str(params.video_script or "").strip()
    if not script:
        return None

    voice_rate = _effective_voice_rate_before_audio_panel()
    actual_duration = _matching_full_voice_preview_duration(script, voice_rate)
    if actual_duration is not None:
        duration_min = duration_max = actual_duration
        basis_key = "AI Video Duration Basis Actual"
    else:
        estimated = _estimate_voiceover_duration_range(script, voice_rate)
        if not estimated:
            return None
        duration_min, duration_max = estimated
        basis_key = "AI Video Duration Basis Estimated"

    clip_duration = max(float(params.video_clip_duration or 1), 1.0)
    needed_min = max(math.ceil(duration_min / clip_duration), 1)
    needed_max = max(math.ceil(duration_max / clip_duration), needed_min)
    return {
        "script_digest": hashlib.sha256(script.encode("utf-8")).hexdigest(),
        "basis_key": basis_key,
        "duration_min": float(duration_min),
        "duration_max": float(duration_max),
        "clip_duration": clip_duration,
        "needed_min": needed_min,
        "needed_max": needed_max,
        # 推荐值优先覆盖保守上界，但绝不突破服务端允许的付费任务上限。
        "recommended_count": min(needed_max, loomloom.MAX_VIDEO_SCENES),
    }


def _format_numeric_range(minimum, maximum, digits=1):
    if math.isclose(float(minimum), float(maximum)):
        return f"{float(maximum):.{digits}f}"
    return f"{float(minimum):.{digits}f}–{float(maximum):.{digits}f}"


def _selected_loomloom_video_model(capability):
    """返回仍在当前 Profile 候选中的用户选择，不做静默回退。"""
    selected_model_id = str(
        st.session_state.get("loomloom_video_model_id", "") or ""
    ).strip()
    eligible_model_ids = {model.model_id for model in capability.models}
    return selected_model_id if selected_model_id in eligible_model_ids else ""


def _current_loomloom_video_quote_context(params):
    """根据当前页面参数构建默认 SkillBot 的视频报价批次。"""
    token = _effective_loomloom_api_token()
    fingerprint = _loomloom_video_account_signature(token) if token else ""
    capability = st.session_state.get("loomloom_video_capability")
    if (
        not isinstance(capability, loomloom.LoomLoomVideoCapability)
        or st.session_state.get("loomloom_video_capability_fingerprint") != fingerprint
    ):
        return None, ""
    model_id = _selected_loomloom_video_model(capability)
    scene_count = int(st.session_state.get("loomloom_video_scene_count", 1) or 1)
    prompts = _loomloom_video_scene_prompts(
        params.video_terms,
        params.video_subject or params.video_script,
        scene_count,
    )
    aspect_ratio = str(
        params.video_aspect.value
        if isinstance(params.video_aspect, VideoAspect)
        else params.video_aspect
    )
    if (
        not token
        or not model_id
        or not prompts
        or aspect_ratio not in capability.aspect_ratios
    ):
        return None, ""
    try:
        batch = _create_loomloom_video_backend().prepare_video_batch(
            subject=params.video_subject or params.video_script,
            scene_prompts=prompts,
            model_id=model_id,
            aspect_ratio=aspect_ratio,
        )
    except (loomloom.LoomLoomError, ValueError):
        return None, ""
    return batch, _loomloom_video_signature(batch, fingerprint)


def _retry_loomloom_video_quote():
    """用户主动重试时解除失败锁；不沿用之前的付费确认。"""
    st.session_state["loomloom_video_quote_error_signature"] = ""
    st.session_state["loomloom_video_quote_error"] = ""
    st.session_state["loomloom_video_confirm_charge"] = False


def _render_loomloom_video_settings(params):
    """渲染默认视频 SkillBot 的报价、报价失效和付费确认流程。"""
    st.caption(tr("Shengsuan Cloud AI Video Help"))
    if (
        str(
            config.snapshot_config_with_pending(config.app).get("llm_provider", "")
            or ""
        ).lower()
        == "shengsuanyun"
    ):
        st.caption(tr("Shengsuan Cloud API Key Reused"))

    token = _effective_loomloom_api_token()

    refresh_models = st.button(
        tr("Refresh AI Video Models"),
        key="loomloom_refresh_video_models",
        use_container_width=True,
        disabled=not token,
    )
    capability = _load_loomloom_video_capability(token, force=refresh_models)
    capability_error = str(
        st.session_state.get("loomloom_video_capability_error", "") or ""
    ).strip()
    if capability_error:
        st.warning(tr("AI Video Model List Load Failed").format(error=capability_error))

    if capability is not None:
        models_by_id = {model.model_id: model for model in capability.models}
        selected_model_id = str(
            st.session_state.get("loomloom_video_model_id", "") or ""
        ).strip()
        if not selected_model_id:
            selected_model_id = capability.default_model_id
            st.session_state["loomloom_video_model_id"] = selected_model_id

        model_options = list(models_by_id)
        if selected_model_id not in models_by_id:
            # 保留已失效的原选择，让用户明确看到状态并主动重选。直接把控件
            # 改成新的默认模型会让旧报价与用户认知不一致。
            model_options.insert(0, selected_model_id)

        selected_model_id = stable_selectbox(
            tr("AI Video Model"),
            options=model_options,
            default_value=selected_model_id,
            key="loomloom_video_model_select",
            format_func=lambda model_id: (
                _format_loomloom_video_model_option(models_by_id[model_id])
                if model_id in models_by_id
                else tr("Unavailable AI Video Model").format(model=model_id)
            ),
        )
        st.session_state["loomloom_video_model_id"] = selected_model_id
        if selected_model_id not in models_by_id:
            st.error(tr("Selected AI Video Model Unavailable"))
        else:
            _, detailed_price = _loomloom_video_model_price(
                models_by_id[selected_model_id]
            )
            if detailed_price:
                st.caption(
                    tr("AI Video Model Reference Price").format(price=detailed_price)
                )

        current_aspect_ratio = str(
            params.video_aspect.value
            if isinstance(params.video_aspect, VideoAspect)
            else params.video_aspect
        )
        if current_aspect_ratio not in capability.aspect_ratios:
            st.error(tr("Selected AI Video Ratio Unavailable"))

    coverage_plan = _loomloom_video_coverage_plan(params)
    pending_autofill_digest = str(
        st.session_state.get("loomloom_video_scene_autofill_digest", "") or ""
    )
    if (
        coverage_plan is not None
        and pending_autofill_digest == coverage_plan["script_digest"]
    ):
        # 只在“刚生成文案”或“刚取得完整试听真实时长”时推荐一次。
        # 消费标记后不再覆盖，用户随后手动调整段数会被完整保留。
        st.session_state["loomloom_video_scene_count"] = coverage_plan[
            "recommended_count"
        ]
        st.session_state["loomloom_video_scene_autofill_digest"] = ""

    scene_count = st.number_input(
        tr("AI Video Scene Count"),
        min_value=1,
        max_value=loomloom.MAX_VIDEO_SCENES,
        step=1,
        key="loomloom_video_scene_count",
    )
    _set_runtime_config("ui", "loomloom_video_scene_count", int(scene_count))
    if coverage_plan is not None:
        clip_dur = float(coverage_plan["clip_duration"])
        coverage_seconds = float(int(scene_count) * clip_dur)
        shortfall_min = max(
            float(coverage_plan["duration_min"]) - coverage_seconds, 0.0
        )
        shortfall_max = max(
            float(coverage_plan["duration_max"]) - coverage_seconds, 0.0
        )
        duration_basis = tr(coverage_plan["basis_key"]).format(
            duration=_format_numeric_range(
                coverage_plan["duration_min"], coverage_plan["duration_max"]
            )
        )
        coverage_message = tr("AI Video Material Coverage").format(
            basis=duration_basis,
            clip=_format_numeric_range(
                coverage_plan["clip_duration"], coverage_plan["clip_duration"]
            ),
            needed=_format_numeric_range(
                coverage_plan["needed_min"], coverage_plan["needed_max"], digits=0
            ),
            count=int(scene_count),
            coverage=_format_numeric_range(coverage_seconds, coverage_seconds),
            shortfall=_format_numeric_range(shortfall_min, shortfall_max),
        )
        if shortfall_max > 0:
            st.warning(coverage_message)
        else:
            st.caption(coverage_message)

    batch, input_signature = _current_loomloom_video_quote_context(params)
    if not token:
        st.warning(tr("Shengsuan Cloud API Key Required"))

    quote_result = st.session_state.get("loomloom_video_quote")
    quoted_batch = st.session_state.get("loomloom_video_batch")
    quote_is_current = bool(
        quote_result is not None
        and quoted_batch is not None
        and st.session_state.get("loomloom_video_input_signature") == input_signature
    )
    # 同一组参数失败后暂停自动请求，避免普通页面交互反复等待服务超时。
    # 签名包含账号、端点与全部计费输入；参数变化或用户主动重试后再询价。
    if st.session_state.get("loomloom_video_quote_error_signature") != input_signature:
        st.session_state["loomloom_video_quote_error_signature"] = ""
        st.session_state["loomloom_video_quote_error"] = ""
    quote_failed = bool(st.session_state.get("loomloom_video_quote_error"))
    # Quote 不创建付费任务，真正执行仍需用户明确勾选确认。
    if token and batch is not None and not quote_is_current and not quote_failed:
        st.session_state["loomloom_video_confirm_charge"] = False
        try:
            quote_result = _create_loomloom_video_backend().quote(batch)
        except (loomloom.LoomLoomError, ValueError) as exc:
            logger.warning(f"failed to quote LoomLoom videos: error={exc}")
            st.session_state["loomloom_video_quote_error_signature"] = input_signature
            st.session_state["loomloom_video_quote_error"] = str(exc) or type(exc).__name__
        else:
            st.session_state["loomloom_video_batch"] = batch
            st.session_state["loomloom_video_quote"] = quote_result
            st.session_state["loomloom_video_input_signature"] = input_signature
            st.session_state["loomloom_video_client_request_id"] = (
                f"mpt-video-{uuid4()}"
            )
            st.session_state["loomloom_video_confirm_charge"] = False
            logger.info(
                "LoomLoom video quote ready: "
                f"tasks={quote_result.task_count}, currency={quote_result.currency}, "
                f"estimated_payable_t={quote_result.estimated_buyer_payable_t}"
            )

    if st.session_state.get("loomloom_video_quote_error"):
        st.error(st.session_state["loomloom_video_quote_error"])
        st.button(
            tr("Retry AI Video Quote"),
            key="loomloom_retry_video_quote",
            on_click=_retry_loomloom_video_quote,
        )

    quote_result = st.session_state.get("loomloom_video_quote")
    quoted_batch = st.session_state.get("loomloom_video_batch")
    if quote_result is not None and quoted_batch is not None:
        display_amount = (
            quote_result.estimated_buyer_payable_amount
            or f"{quote_result.estimated_buyer_payable_t} T"
        )
        if quote_result.estimated_buyer_payable_t == 0:
            st.warning(tr("AI Video Quote Estimate Incomplete"))
        else:
            st.success(
                tr(
                    "AI Video Quote Summary Singular"
                    if quote_result.task_count == 1
                    else "AI Video Quote Summary"
                ).format(
                    tasks=quote_result.task_count,
                    amount=display_amount,
                    currency=quote_result.currency,
                )
            )
        quote_is_current = (
            st.session_state.get("loomloom_video_input_signature") == input_signature
        )
        if not quote_is_current:
            st.warning(tr("LoomLoom Quote Changed Warning"))
        st.checkbox(
            tr("Confirm AI Video Charge"),
            key="loomloom_video_confirm_charge",
            help=tr("Confirm AI Video Charge Help"),
            disabled=not quote_is_current,
        )


def _loomloom_script_signature(
    *,
    subject,
    language,
    candidate_count,
    duration_seconds,
    style,
    credential_fingerprint,
):
    payload = {
        "subject": str(subject or "").strip(),
        "language": str(language or "auto").strip() or "auto",
        "candidateCount": int(candidate_count),
        "durationSeconds": int(duration_seconds),
        "style": str(style or "").strip(),
        "credentialFingerprint": str(credential_fingerprint or "").strip(),
    }
    serialized = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _render_local_script_generation(params):
    """保留 MoneyPrinterTurbo 原有的本地 LLM 脚本生成路径。"""
    if not st.button(
        tr("Generate Video Script and Keywords"),
        key="auto_generate_script",
        use_container_width=True,
        type="secondary",
        icon=":material/auto_awesome:",
    ):
        return

    if not params.video_subject:
        st.toast(tr("Please Enter the Video Subject First"))
        st.warning(tr("Please Enter the Video Subject First"))
        return

    with st.spinner(tr("Generating Video Script and Keywords")):

        def generate_script_and_terms(app_config_snapshot):
            script = llm.generate_script(
                video_subject=params.video_subject,
                language=params.video_language,
                paragraph_number=params.paragraph_number,
                video_script_prompt=params.video_script_prompt,
                custom_system_prompt=params.custom_system_prompt,
                app_config=app_config_snapshot,
            )
            terms = llm.generate_terms(
                params.video_subject,
                script,
                amount=8 if params.match_materials_to_script else 5,
                match_script_order=params.match_materials_to_script,
                app_config=app_config_snapshot,
            )
            return script, terms

        script, terms = _run_llm_read_operation(
            "generate_script_and_terms",
            generate_script_and_terms,
        )
        if "Error: " in script:
            st.error(tr(script))
        elif "Error: " in terms:
            st.error(tr(terms))
        else:
            st.session_state["video_script"] = script
            st.session_state["video_terms"] = ", ".join(terms)
            st.session_state["loomloom_video_scene_autofill_digest"] = (
                hashlib.sha256(script.strip().encode("utf-8")).hexdigest()
            )


def _render_loomloom_candidates():
    candidates = tuple(st.session_state.get("loomloom_script_candidates") or ())
    errors = tuple(st.session_state.get("loomloom_candidate_errors") or ())
    if errors:
        st.warning(
            tr("LoomLoom Candidate Errors").format(
                count=len(errors),
                details="; ".join(
                    f"#{error.row_index + 1}: {error.message}" for error in errors
                ),
            )
        )
    if not candidates:
        return

    selected_index = st.radio(
        tr("Choose Script Candidate"),
        options=list(range(len(candidates))),
        key="loomloom_selected_candidate",
        format_func=lambda index: (
            f"#{candidates[index].row_index + 1} {candidates[index].script[:80]}"
        ),
    )
    selected = candidates[selected_index]
    st.code(selected.script, language=None, wrap_lines=True)
    st.caption(", ".join(selected.video_terms))
    if st.button(
        tr("Use Selected Candidate"),
        key="loomloom_apply_candidate",
        type="primary",
        use_container_width=True,
    ):
        st.session_state["video_script"] = selected.script
        st.session_state["video_terms"] = ", ".join(selected.video_terms)
        # 与普通大模型生成文案保持一致：应用新候选后仅推荐一次素材数量。
        st.session_state["loomloom_video_scene_autofill_digest"] = (
            hashlib.sha256(selected.script.strip().encode("utf-8")).hexdigest()
        )
        st.toast(tr("LoomLoom Candidate Applied"))


def _handle_loomloom_poll_error(run_id, exc):
    """对脚本任务轮询错误做有限退避，确定性错误立即停止轮询。"""
    logger.warning(f"failed to poll LoomLoom run: run_id={run_id}, error={exc}")
    failure_count = int(st.session_state.get("loomloom_poll_failure_count", 0) or 0) + 1
    retryable = isinstance(exc, loomloom.LoomLoomAPIError) and exc.retryable
    if not retryable or failure_count >= LOOMLOOM_MAX_POLL_FAILURES:
        st.session_state["loomloom_run_error"] = str(exc)
        st.session_state["loomloom_poll_failure_count"] = 0
        st.session_state["loomloom_poll_retry_after"] = 0.0
        # 查询失败不等于远端付费任务失败。保留 run_id 并暂停自动轮询，让用户
        # 可以继续查询同一个任务；如果直接丢弃 ID 后重新提交，可能重复付费。
        st.session_state["loomloom_poll_paused"] = True
        st.rerun(scope="app")
        return

    retry_delay = min(2**failure_count, 30)
    st.session_state["loomloom_poll_failure_count"] = failure_count
    st.session_state["loomloom_poll_retry_after"] = time.monotonic() + retry_delay
    st.warning(
        tr("LoomLoom Poll Retry Warning").format(
            attempt=failure_count,
            max_attempts=LOOMLOOM_MAX_POLL_FAILURES,
        )
    )


@st.fragment(run_every="2s")
def _render_loomloom_run_progress():
    run_id = str(st.session_state.get("loomloom_run_id", "") or "").strip()
    if not run_id or st.session_state.get("loomloom_poll_paused", False):
        return
    retry_after = float(st.session_state.get("loomloom_poll_retry_after", 0.0) or 0.0)
    retry_wait_seconds = max(0, int(math.ceil(retry_after - time.monotonic())))
    if retry_wait_seconds > 0:
        st.info(
            tr("LoomLoom Poll Retry Pending").format(
                seconds=retry_wait_seconds,
            )
        )
        return
    try:
        backend = _create_loomloom_script_backend()
        run = backend.get_run(run_id)
    except loomloom.LoomLoomError as exc:
        _handle_loomloom_poll_error(run_id, exc)
        return

    st.session_state["loomloom_run_status"] = run.status
    if run.status == "completed":
        try:
            result = backend.get_script_results(run_id)
        except loomloom.LoomLoomError as exc:
            _handle_loomloom_poll_error(run_id, exc)
            return
        st.session_state["loomloom_poll_failure_count"] = 0
        st.session_state["loomloom_poll_retry_after"] = 0.0
        st.session_state["loomloom_poll_paused"] = False
        st.session_state["loomloom_script_candidates"] = result.candidates
        st.session_state["loomloom_candidate_errors"] = result.errors
        st.session_state["loomloom_selected_candidate"] = 0
        st.session_state["loomloom_run_id"] = ""
        st.rerun(scope="app")
        return
    if run.status in {"failed", "cancelled", "canceled"}:
        st.session_state["loomloom_run_error"] = run.first_error_message or run.status
        st.session_state["loomloom_run_id"] = ""
        st.session_state["loomloom_poll_paused"] = False
        st.rerun(scope="app")
        return

    st.session_state["loomloom_poll_failure_count"] = 0
    st.session_state["loomloom_poll_retry_after"] = 0.0
    st.info(
        tr("LoomLoom Run Progress").format(
            completed=run.completed_tasks,
            total=run.total_tasks,
        )
    )


def _render_loomloom_script_generation(params):
    st.caption(tr("LoomLoom Batch Script Generation Help"))
    effective_token = _effective_loomloom_api_token()
    if not effective_token:
        st.warning(tr("Shengsuan Cloud API Key Required"))

    candidate_col, duration_col = st.columns(2)
    candidate_count = candidate_col.number_input(
        tr("Script Candidate Count"),
        min_value=1,
        max_value=loomloom.MAX_SCRIPT_CANDIDATES,
        step=1,
        key="loomloom_candidate_count",
    )
    duration_seconds = duration_col.number_input(
        tr("Target Script Duration Seconds"),
        min_value=10,
        max_value=600,
        step=10,
        key="loomloom_script_duration_seconds",
    )
    _set_runtime_config("ui", "loomloom_candidate_count", int(candidate_count))
    _set_runtime_config(
        "ui", "loomloom_script_duration_seconds", int(duration_seconds)
    )
    input_signature = _loomloom_script_signature(
        subject=params.video_subject,
        language=params.video_language,
        candidate_count=candidate_count,
        duration_seconds=duration_seconds,
        style=params.video_script_prompt,
        credential_fingerprint=(
            hashlib.sha256(effective_token.encode("utf-8")).hexdigest()
            if effective_token
            else ""
        ),
    )

    if st.button(
        tr("Get LoomLoom Quote"),
        key="loomloom_quote_scripts",
        use_container_width=True,
        type="secondary",
        icon=":material/request_quote:",
        disabled=not effective_token or bool(st.session_state.get("loomloom_run_id")),
    ):
        if not params.video_subject:
            st.toast(tr("Please Enter the Video Subject First"))
            st.warning(tr("Please Enter the Video Subject First"))
        else:
            try:
                backend = _create_loomloom_script_backend()
                batch = backend.prepare_script_batch(
                    subject=params.video_subject,
                    candidate_count=int(candidate_count),
                    language=params.video_language,
                    duration_seconds=int(duration_seconds),
                    style=params.video_script_prompt,
                )
                quote_result = backend.quote(batch)
            except (loomloom.LoomLoomError, ValueError) as exc:
                logger.warning(f"failed to quote LoomLoom scripts: error={exc}")
                st.error(str(exc))
            else:
                st.session_state["loomloom_script_batch"] = batch
                st.session_state["loomloom_script_quote"] = quote_result
                st.session_state["loomloom_script_input_signature"] = input_signature
                st.session_state["loomloom_client_request_id"] = f"mpt-{uuid4()}"
                st.session_state["loomloom_run_id"] = ""
                st.session_state["loomloom_run_status"] = "quoted"
                st.session_state["loomloom_run_error"] = ""
                st.session_state["loomloom_poll_failure_count"] = 0
                st.session_state["loomloom_poll_retry_after"] = 0.0
                st.session_state["loomloom_poll_paused"] = False
                st.session_state["loomloom_script_candidates"] = ()
                st.session_state["loomloom_candidate_errors"] = ()
                st.session_state["loomloom_confirm_charge"] = False
                logger.info(
                    "LoomLoom script quote ready: "
                    f"tasks={quote_result.task_count}, currency={quote_result.currency}, "
                    f"estimated_payable_t={quote_result.estimated_buyer_payable_t}"
                )

    quote_result = st.session_state.get("loomloom_script_quote")
    batch = st.session_state.get("loomloom_script_batch")
    if quote_result is not None and batch is not None:
        display_amount = (
            quote_result.estimated_buyer_payable_amount
            or f"{quote_result.estimated_buyer_payable_t} T"
        )
        st.success(
            tr(
                "LoomLoom Quote Summary Singular"
                if quote_result.task_count == 1
                else "LoomLoom Quote Summary"
            ).format(
                tasks=quote_result.task_count,
                amount=display_amount,
                currency=quote_result.currency,
            )
        )
        quote_is_current = (
            st.session_state.get("loomloom_script_input_signature") == input_signature
        )
        if not quote_is_current:
            st.warning(tr("LoomLoom Quote Changed Warning"))
        confirm_charge = st.checkbox(
            tr("Confirm LoomLoom Charge"),
            key="loomloom_confirm_charge",
            disabled=not quote_is_current,
        )
        run_in_progress = bool(st.session_state.get("loomloom_run_id"))
        if st.button(
            tr("Run LoomLoom Batch"),
            key="loomloom_execute_scripts",
            use_container_width=True,
            type="primary",
            disabled=(not quote_is_current or not confirm_charge or run_in_progress),
        ):
            try:
                execution = _create_loomloom_script_backend().execute(
                    batch,
                    client_request_id=st.session_state["loomloom_client_request_id"],
                    listing_version_id=quote_result.listing_version_id,
                    confirm=True,
                )
            except (loomloom.LoomLoomError, ValueError) as exc:
                logger.warning(f"failed to execute LoomLoom scripts: error={exc}")
                st.error(str(exc))
            else:
                st.session_state["loomloom_run_id"] = execution.run_id
                st.session_state["loomloom_run_status"] = "running"
                st.session_state["loomloom_poll_paused"] = False
                # 一次报价只允许启动一次付费批次。后台状态只依赖 run_id，提交
                # 后即可丢弃报价与幂等请求 ID；失败后用户需要重新报价再重试。
                st.session_state["loomloom_script_batch"] = None
                st.session_state["loomloom_script_quote"] = None
                st.session_state["loomloom_script_input_signature"] = ""
                st.session_state["loomloom_client_request_id"] = ""
                logger.info(
                    f"LoomLoom script run submitted: run_id={execution.run_id}, "
                    f"tasks={len(batch.input_rows)}"
                )
                st.toast(tr("LoomLoom Run Submitted"))

    run_error = str(st.session_state.get("loomloom_run_error", "") or "").strip()
    if run_error:
        st.error(tr("LoomLoom Run Failed").format(error=run_error))
    run_id = str(st.session_state.get("loomloom_run_id", "") or "").strip()
    if run_id and st.session_state.get("loomloom_poll_paused", False):
        retry_col, stop_col = st.columns(2)
        if retry_col.button(
            tr("Resume LoomLoom Status Check"),
            key="loomloom_resume_status_check",
            use_container_width=True,
            type="secondary",
        ):
            st.session_state["loomloom_run_error"] = ""
            st.session_state["loomloom_poll_failure_count"] = 0
            st.session_state["loomloom_poll_retry_after"] = 0.0
            st.session_state["loomloom_poll_paused"] = False
            st.rerun(scope="app")
        if stop_col.button(
            tr("Stop Tracking LoomLoom Run"),
            key="loomloom_stop_tracking_run",
            use_container_width=True,
            type="secondary",
            help=tr("Stop Tracking LoomLoom Run Help"),
        ):
            # 这里只停止本地状态查询，不声称取消远端执行。用户确认放弃跟踪后
            # 才清理 run_id，下一次付费运行仍需重新报价和确认。
            st.session_state["loomloom_run_id"] = ""
            st.session_state["loomloom_run_error"] = ""
            st.session_state["loomloom_poll_paused"] = False
            st.rerun(scope="app")
    # 只有真实运行中的批次才启动两秒轮询，报价阶段和结果展示阶段不创建
    # 定时 fragment，避免用户停留在页面时产生无意义的网络请求和 rerun。
    if run_id and not st.session_state.get("loomloom_poll_paused", False):
        _render_loomloom_run_progress()
    _render_loomloom_candidates()


def _render_script_settings(panel, params):
    """渲染文案设置并更新生成参数。"""
    with panel:
        with st.container(border=True):
            st.write(tr("Video Script Settings"))
            if config.bangai_credits.get("use_bang_llm_credits", False):
                st.info("⚡ **Bang API Credits Active** (Personal key bypassed)")
            # 标签行需要容纳“配置大模型”入口，因此无法继续使用 text_area
            # 内置标签。把标签和输入框收进同一个字段容器后，可覆盖内部间距，
            # 同时让该字段与页面上的其它表单控件保持一致的外部节奏。
            with st.container(key="video_subject_field"):
                subj_col_label, subj_col_btn = st.columns([0.40, 0.60], gap="small", vertical_alignment="center")
                with subj_col_label:
                    st.markdown(
                        f"**{tr('Video Subject')}**",
                        help=tr("Video Subject Help"),
                    )
                with subj_col_btn:
                    st.button(
                        tr("Configure LLM"),
                        key="open_llm_settings_from_subject",
                        type="secondary",
                        on_click=_open_settings_dialog,
                        args=("llm",),
                    )
                params.video_subject = st.text_area(
                    tr("Video Subject"),
                    placeholder=tr("Video Subject Placeholder"),
                    height=96,
                    key="video_subject",
                    label_visibility="collapsed",
                ).strip()

            locale_names = {
                "hi-IN": "Hindi / हिन्दी (hi-IN)",
                "en-IN": "English (India / en-IN)",
                "en-US": "English (US / en-US)",
                "es-ES": "Spanish / Español",
                "fr-FR": "French / Français",
                "de-DE": "German / Deutsch",
                "it-IT": "Italian / Italiano",
                "ru-RU": "Russian / Русский",
                "zh-CN": "Chinese Simplified / 简体中文",
                "zh-TW": "Chinese Traditional / 繁體中文",
                "zh-HK": "Cantonese / 粵語",
                "vi-VN": "Vietnamese / Tiếng Việt",
                "th-TH": "Thai / ภาษาไทย",
                "tr-TR": "Turkish / Türkçe",
                "ca-ES": "Catalan / Català",
            }
            video_languages = [
                (tr("Auto Detect"), ""),
            ]
            for code in support_locales:
                label = locale_names.get(code, code)
                video_languages.append((label, code))

            selected_language_code = stable_selectbox(
                tr("Script Language"),
                options=[value for _, value in video_languages],
                default_value=_saved_ui_choice(
                    "video_language",
                    [value for _, value in video_languages],
                    "",
                ),
                key="script_language_select",
                format_func=lambda value: dict(
                    (v, label) for label, v in video_languages
                )[value],
            )
            params.video_language = selected_language_code
            _set_runtime_config("ui", "video_language", params.video_language)

            # 使用带 key 的局部容器限定折叠入口样式，保持 expander 的原生交互，
            # 同时避免样式误伤页面顶部的“基础设置”等其他折叠区域。
            with st.container(key="advanced_settings_script"):
                with st.expander(tr("Advanced Script Settings"), expanded=False):
                    script_backend_options = ["local", "loomloom"]
                    script_backend_labels = {
                        "local": tr("Local LLM Script Generation"),
                        "loomloom": tr("Shengsuan Cloud Batch Script Generation"),
                    }
                    script_backend_widget_key = localized_widget_key(
                        "script_generation_backend_select"
                    )
                    current_script_backend = st.session_state.get(
                        script_backend_widget_key,
                        _effective_script_generation_backend(),
                    )
                    script_generation_backend = stable_selectbox(
                        tr("Script Generation Method"),
                        options=script_backend_options,
                        default_value=_effective_script_generation_backend(),
                        key="script_generation_backend_select",
                        format_func=lambda value: script_backend_labels[value],
                        help=_script_generation_method_help(current_script_backend),
                    )
                    _set_runtime_config(
                        "app", "script_generation_backend", script_generation_backend
                    )

                    params.paragraph_number = st.slider(
                        tr("Script Paragraph Number"),
                        min_value=llm.MIN_SCRIPT_PARAGRAPH_NUMBER,
                        max_value=llm.MAX_SCRIPT_PARAGRAPH_NUMBER,
                        key="paragraph_number_input",
                    )
                    _set_runtime_config(
                        "ui", "paragraph_number", params.paragraph_number
                    )
                    params.video_script_prompt = st.text_area(
                        tr("Custom Script Requirements"),
                        height=100,
                        max_chars=llm.MAX_SCRIPT_PROMPT_LENGTH,
                        placeholder=tr("Custom Script Requirements Placeholder"),
                        key="video_script_prompt",
                    ).strip()
                    _set_runtime_config(
                        "ui", "video_script_prompt", params.video_script_prompt
                    )

                    system_prompt = st.text_area(
                        tr("Custom System Prompt"),
                        height=240,
                        max_chars=llm.MAX_SCRIPT_SYSTEM_PROMPT_LENGTH,
                        key="custom_system_prompt",
                    ).strip()
                    # 默认内容由服务层统一维护。界面虽然直接展示默认提示词，但只有
                    # 用户实际修改后才随任务传递，避免历史任务固化旧版本默认规则。
                    params.custom_system_prompt = (
                        ""
                        if system_prompt == llm.DEFAULT_SCRIPT_SYSTEM_PROMPT.strip()
                        else system_prompt
                    )
                    _set_runtime_config(
                        "ui", "custom_system_prompt", params.custom_system_prompt
                    )

                    restore_prompt_col, preview_prompt_col = st.columns(2)
                    if restore_prompt_col.button(
                        tr("Restore Default System Prompt"),
                        key="restore_default_system_prompt",
                        icon=":material/restart_alt:",
                        on_click=reset_script_system_prompt,
                        use_container_width=True,
                    ):
                        st.toast(tr("Default System Prompt Restored"))
                    if preview_prompt_col.button(
                        tr("Preview Final Prompt"),
                        key="preview_final_script_prompt",
                        icon=":material/preview:",
                        use_container_width=True,
                    ):
                        render_script_prompt_preview(
                            llm.build_script_prompt(
                                video_subject=params.video_subject,
                                language=params.video_language,
                                paragraph_number=params.paragraph_number,
                                video_script_prompt=params.video_script_prompt,
                                custom_system_prompt=params.custom_system_prompt,
                            )
                        )

            # 模型发现只增强视频素材，不改变用户明确选择的文案 Provider。
            if _effective_script_generation_backend() == "loomloom":
                _render_loomloom_script_generation(params)
            else:
                _render_local_script_generation(params)
            params.video_script = st.text_area(
                tr("Video Script"),
                help=tr("Video Script Help"),
                height=180,
                key="video_script",
            )
            if _effective_script_generation_backend() == "loomloom":
                st.caption(tr("LoomLoom Video Terms Reuse Help"))
            elif st.button(
                tr("Generate Video Keywords"),
                key="auto_generate_terms",
                use_container_width=True,
                type="secondary",
                icon=":material/auto_awesome:",
            ):
                if not params.video_script:
                    # 视频关键词需要基于文案提取，文案为空时提前提示并跳过模型调用。
                    st.toast(tr("Please Enter the Video Subject"))
                    st.warning(tr("Please Enter the Video Subject"))
                else:
                    with st.spinner(tr("Generating Video Keywords")):
                        terms = _run_llm_read_operation(
                            "generate_terms",
                            lambda app_config_snapshot: llm.generate_terms(
                                params.video_subject,
                                params.video_script,
                                amount=8 if params.match_materials_to_script else 5,
                                match_script_order=params.match_materials_to_script,
                                app_config=app_config_snapshot,
                            ),
                        )
                        if "Error: " in terms:
                            st.error(tr(terms))
                        else:
                            st.session_state["video_terms"] = ", ".join(terms)

            params.video_terms = st.text_area(
                tr("Video Keywords"),
                help=tr("Video Keywords Help"),
                key="video_terms",
            )


def _render_video_settings(panel, params):
    """渲染视频设置并返回本次选择的本地素材。"""
    uploaded_files = []
    with panel:
        with st.container(border=True):
            st.write(tr("Video Settings"))
            if config.bangai_credits.get("use_bang_material_credits", False):
                st.info("⚡ **Bang API Credits Active** (Personal key bypassed)")
            video_concat_modes = [
                (tr("Sequential"), "sequential"),
                (tr("Random"), "random"),
            ]
            video_source_labels = {
                "pexels": tr("Pexels"),
                "pixabay": tr("Pixabay"),
                "coverr": tr("Coverr"),
                "wavespeed": tr("WaveSpeed AI Video"),
                "volcengine_seedance": tr("Volcano Engine Seedance"),
                "ofox": tr("OFox AI Video"),
                "metaso_minimax": tr("Metaso MiniMax H3"),
                "muapi": tr("MuAPI AI Video"),
                "loomloom": tr("Shengsuan Cloud AI Video"),
                "openai_image": tr("OpenAI Compatible Text-to-Image"),
                "local": tr("Local file"),
            }
            saved_video_source_name = str(
                config.app.get("video_source", "pexels") or "pexels"
            )
            params.video_source = grouped_selectbox(
                tr("Video Source"),
                groups=(
                    (tr("Stock Video"), VIDEO_SOURCE_GROUPS["stock_video"]),
                    (tr("AI Video"), VIDEO_SOURCE_GROUPS["ai_video"]),
                    (tr("AI Image"), VIDEO_SOURCE_GROUPS["ai_image"]),
                    (tr("Local Material"), VIDEO_SOURCE_GROUPS["local"]),
                ),
                default_value=saved_video_source_name,
                key="video_source_select",
                format_func=video_source_labels.get,
                settings_label=tr("Configure Material Sources"),
                on_settings=_open_material_settings_dialog,
            )
            _set_runtime_config("app", "video_source", params.video_source)

            loomloom_video_capability = None
            if params.video_source == "loomloom":
                # 尽早读取缓存，使下方画面比例控件直接受当前 Profile 约束。
                # 首次输入 Key 后 Streamlit 会 rerun，此处随即加载一次。
                loomloom_video_capability = _load_loomloom_video_capability(
                    _effective_loomloom_api_token()
                )

            if params.video_source == "wavespeed":
                st.caption(tr("WaveSpeed AI Video Help"))
            if params.video_source == "volcengine_seedance":
                st.caption(tr("Volcano Engine Seedance Help"))
            if params.video_source == "ofox":
                st.caption(f"[OfoxAI]({OFOX_REFERRAL_URL}) · {tr('OFox AI Video Help')}")
            if params.video_source == "metaso_minimax":
                st.caption(tr("Metaso MiniMax H3 Help"))
            if params.video_source == "muapi":
                st.caption(tr("MuAPI AI Video Help"))
            if params.video_source == "local":
                # Streamlit 的文件类型校验对扩展名大小写敏感，这里同时放行大小写两种形式。
                local_file_types = sorted(
                    extension.removeprefix(".")
                    for extension in LOCAL_MATERIAL_EXTENSIONS
                )
                uploaded_files = st.file_uploader(
                    tr("Upload Local Files"),
                    type=local_file_types
                    + [file_type.upper() for file_type in local_file_types],
                    accept_multiple_files=True,
                    key="local_video_materials_uploader",
                )

            # 文案顺序匹配会从关键词生成到最终合成全程保持叙事顺序，因此开启时
            # 顺序拼接是唯一符合实际执行逻辑的选项。同步控件值可避免界面仍显示
            # “随机拼接”，同时保留用户原选择，关闭后自动恢复。
            sync_script_order_concat_mode()
            selected_concat_mode = stable_selectbox(
                tr("Video Concat Mode"),
                options=[value for _, value in video_concat_modes],
                default_value=_saved_ui_choice(
                    "video_concat_mode",
                    [value for _, value in video_concat_modes],
                    VideoConcatMode.random.value,
                ),
                key="video_concat_mode_select",
                format_func=lambda value: dict(
                    (v, label) for label, v in video_concat_modes
                )[value],
                disabled=bool(st.session_state.get("match_materials_to_script", False)),
            )
            params.video_concat_mode = VideoConcatMode(selected_concat_mode)

            params.match_materials_to_script = st.checkbox(
                tr("Match Materials to Script Order"),
                help=tr("Match Materials to Script Order Help"),
                key="match_materials_to_script",
                on_change=sync_script_order_concat_mode,
            )
            _set_runtime_config(
                "app",
                "match_materials_to_script",
                params.match_materials_to_script,
            )
            params.auto_timeline_sync = st.checkbox(
                tr("Auto-Synchronize Materials to Script Timeline"),
                help=tr("Allocates consecutive footage for each topic across the narration timeline instead of cycling back to the start. (Requires Match Materials to Script Order)"),
                key="auto_timeline_sync",
                value=st.session_state.get(
                    "auto_timeline_sync",
                    config.app.get("auto_timeline_sync", True),
                ) if params.match_materials_to_script else False,
                disabled=not params.match_materials_to_script,
            )
            _set_runtime_config(
                "app",
                "auto_timeline_sync",
                params.auto_timeline_sync,
            )

            # 顺序匹配开启时，sequential 是派生出的强制值，不应覆盖用户在关闭
            # 该功能时选择的拼接偏好；关闭后仍能恢复此前的 random/sequential。
            if not params.match_materials_to_script:
                _set_runtime_config(
                    "ui", "video_concat_mode", params.video_concat_mode.value
                )

            # 视频转场模式
            video_transition_modes = [
                (tr("None"), VideoTransitionMode.none.value),
                (tr("Shuffle"), VideoTransitionMode.shuffle.value),
                (tr("FadeIn"), VideoTransitionMode.fade_in.value),
                (tr("FadeOut"), VideoTransitionMode.fade_out.value),
                (tr("SlideIn"), VideoTransitionMode.slide_in.value),
                (tr("SlideOut"), VideoTransitionMode.slide_out.value),
                (tr("ZoomIn"), VideoTransitionMode.zoom_in.value),
                (tr("ZoomOut"), VideoTransitionMode.zoom_out.value),
            ]
            selected_transition_mode = stable_selectbox(
                tr("Video Transition Mode"),
                options=[value for _, value in video_transition_modes],
                default_value=_saved_ui_choice(
                    "video_transition_mode",
                    [value for _, value in video_transition_modes],
                    VideoTransitionMode.none.value,
                ),
                key="video_transition_mode_select",
                format_func=lambda value: dict(
                    (v, label) for label, v in video_transition_modes
                )[value],
            )
            params.video_transition_mode = VideoTransitionMode(selected_transition_mode)
            _set_runtime_config(
                "ui",
                "video_transition_mode",
                params.video_transition_mode.value,
            )

            video_aspect_ratios = [
                (tr("Portrait"), VideoAspect.portrait.value),
                (tr("Landscape"), VideoAspect.landscape.value),
            ]
            if loomloom_video_capability is not None:
                ratio_labels = {value: label for label, value in video_aspect_ratios}
                video_aspect_ratios = [
                    (ratio_labels[value], value)
                    for value in loomloom_video_capability.aspect_ratios
                ]
            # Coverr 库 99% 是 16:9 横屏,默认竖屏会让画面被大量黑边包围。
            # 用 source-specific widget key 让每个 source 各自记忆 aspect 选择:
            #   - 首次切到 coverr → 默认 Landscape(index=1)
            #   - 其他 source 沿用 Portrait(index=0)
            #   - 用户在某 source 下手动改过 aspect,session_state 会记住,
            #     下次回到同一 source 时尊重用户选择,不会再被强制覆盖。
            default_aspect_index = 1 if params.video_source == "coverr" else 0
            video_aspect_values = [value for _, value in video_aspect_ratios]
            video_aspect_config_key = f"video_aspect_{params.video_source}"
            selected_aspect_ratio = stable_selectbox(
                tr("Video Ratio"),
                options=video_aspect_values,
                default_value=_saved_ui_choice(
                    video_aspect_config_key,
                    video_aspect_values,
                    video_aspect_ratios[default_aspect_index][1],
                ),
                key=f"video_aspect_for_{params.video_source}",
                format_func=lambda value: dict(
                    (v, label) for label, v in video_aspect_ratios
                )[value],
            )
            params.video_aspect = VideoAspect(selected_aspect_ratio)
            _set_runtime_config(
                "ui", video_aspect_config_key, params.video_aspect.value
            )

            video_fit_modes = [
                (tr("Fill and Crop"), VideoFitMode.cover.value),
                (tr("Fit with Black Bars"), VideoFitMode.contain.value),
            ]
            selected_fit_mode = stable_selectbox(
                tr("Video Fit Mode"),
                options=[value for _, value in video_fit_modes],
                default_value=_saved_ui_choice(
                    "video_fit_mode",
                    [value for _, value in video_fit_modes],
                    VideoFitMode.cover.value,
                ),
                key="video_fit_mode_select",
                format_func=lambda value: dict(
                    (v, label) for label, v in video_fit_modes
                )[value],
                help=tr("Video Fit Mode Help"),
            )
            params.video_fit_mode = VideoFitMode(selected_fit_mode)
            _set_runtime_config(
                "ui", "video_fit_mode", params.video_fit_mode.value
            )

            # MiniMax H3 的远端时长范围是 4～15 秒。选择秘塔时使用完整能力
            # 范围，既避免 2/3 秒被按 4 秒计费，也让 WebUI 与 CLI、服务层一致。
            if params.video_source == "metaso_minimax":
                video_clip_durations = list(
                    range(
                        metaso_minimax.DEFAULT_MIN_DURATION_SECONDS,
                        metaso_minimax.DEFAULT_MAX_DURATION_SECONDS + 1,
                    )
                )
            elif params.video_source == "muapi":
                video_clip_durations = list(
                    range(
                        muapi.DEFAULT_MIN_DURATION_SECONDS,
                        muapi.DEFAULT_MAX_DURATION_SECONDS + 1,
                    )
                )
            else:
                video_clip_durations = [2, 3, 4, 5, 6, 7, 8, 9, 10]
            params.video_clip_duration = stable_selectbox(
                tr("Clip Duration"),
                options=video_clip_durations,
                default_value=_saved_ui_choice(
                    "video_clip_duration",
                    video_clip_durations,
                    5
                    if params.video_source in {"metaso_minimax", "muapi"}
                    else 3,
                ),
                key="video_clip_duration_select",
                help=tr("Clip Duration Help"),
            )
            _set_runtime_config(
                "ui", "video_clip_duration", params.video_clip_duration
            )
            clip_speed_key = localized_widget_key("video_clip_speed_slider")
            # session_state 可能来自旧任务、API 参数或旧版页面状态。控件创建前
            # 统一归一化，既保留合法选择，也确保 slider 始终收到 0.5～2.0
            # 范围内的有限浮点数。
            st.session_state[clip_speed_key] = utils.normalize_clip_speed(
                st.session_state.get(
                    clip_speed_key,
                    _saved_ui_number("video_clip_speed", 1.0, 0.5, 2.0),
                )
            )
            params.video_clip_speed = st.slider(
                tr("Clip Speed"),
                min_value=0.5,
                max_value=2.0,
                step=0.05,
                format="%.2fx",
                key=clip_speed_key,
                help=tr("Clip Speed Help"),
            )
            _set_runtime_config("ui", "video_clip_speed", params.video_clip_speed)
            video_count_options = [1, 2, 3, 4, 5]
            params.video_count = stable_selectbox(
                tr("Number of Videos Generated Simultaneously"),
                options=video_count_options,
                default_value=_saved_ui_choice(
                    "video_count", video_count_options, 1
                ),
                key="video_count_select",
            )
            _set_runtime_config("ui", "video_count", params.video_count)

            video_codec_options = [
                (tr("Default Video Encoder"), DEFAULT_VIDEO_CODEC_OPTION),
                ("libx264 (CPU)", "libx264"),
                ("NVIDIA NVENC (h264_nvenc)", "h264_nvenc"),
                ("AMD AMF (h264_amf)", "h264_amf"),
                ("Intel QSV (h264_qsv)", "h264_qsv"),
                ("Windows MediaFoundation (h264_mf)", "h264_mf"),
                ("macOS VideoToolbox (h264_videotoolbox)", "h264_videotoolbox"),
            ]
            saved_video_codec = config.app.get(
                "video_codec", DEFAULT_VIDEO_CODEC_OPTION
            )
            saved_video_codec_values = [item[1] for item in video_codec_options]
            if saved_video_codec not in saved_video_codec_values:
                # 旧版本或手工配置可能留下无效值。UI 回到“默认”而不是替用户
                # 固定某个编码器，后端仍会按稳定策略解析为 libx264。
                saved_video_codec = DEFAULT_VIDEO_CODEC_OPTION
            selected_video_codec = stable_selectbox(
                tr("Video Encoder"),
                options=saved_video_codec_values,
                default_value=saved_video_codec,
                key="video_encoder_select",
                format_func=lambda value: dict(
                    (v, label) for label, v in video_codec_options
                )[value],
                help=tr("Video Encoder Help"),
            )
            if selected_video_codec == DEFAULT_VIDEO_CODEC_OPTION:
                # 默认模式不持久化具体编码器，让配置表达“跟随项目默认值”。
                _delete_runtime_config("app", "video_codec")
            else:
                _set_runtime_config("app", "video_codec", selected_video_codec)

            if params.video_source == "loomloom":
                _render_loomloom_video_settings(params)

            if params.video_source == "wavespeed":
                _render_wavespeed_video_settings(params)
            if params.video_source == "volcengine_seedance":
                _render_seedance_video_settings(params)
            if params.video_source == "ofox":
                _render_ofox_video_settings(params)
            if params.video_source == "metaso_minimax":
                _render_metaso_minimax_video_settings(params)
            if params.video_source == "muapi":
                _render_muapi_video_settings(params)
    return uploaded_files


def _render_wavespeed_video_settings(params):
    """
    渲染 WaveSpeed 生成数量估算与计费确认。

    生成按条计费，提交前必须让用户看到大致会生成多少段。估算完全在本地
    完成：用配音时长估算区间除以片段时长得到需要覆盖的片段数。素材流程
    本身按需逐段生成、凑够所需时长即停，因此实际生成数以运行时为准，
    估算只用于量级提示，不参与任务执行。
    """
    clip_duration = max(int(params.video_clip_duration or 1), 1)
    video_count = max(int(params.video_count or 1), 1)
    estimated_range = _estimate_voiceover_duration_range(
        str(params.video_script or ""),
        params.voice_rate,
    )
    if estimated_range:
        min_clips = max(math.ceil(estimated_range[0] * video_count / clip_duration), 1)
        max_clips = max(
            math.ceil(estimated_range[1] * video_count / clip_duration), min_clips
        )
        st.warning(
            tr("WaveSpeed Billing Notice").format(min=min_clips, max=max_clips)
        )
    else:
        st.warning(tr("WaveSpeed Billing Notice Without Script"))
    st.checkbox(
        tr("Confirm WaveSpeed Charge"),
        key="wavespeed_confirm_charge",
        help=tr("Confirm WaveSpeed Charge Help"),
    )


def _render_seedance_video_settings(params):
    """展示预计付费任务数量，并要求用户明确确认方舟生成费用。"""
    clip_duration = max(int(params.video_clip_duration or 1), 1)
    video_count = max(int(params.video_count or 1), 1)
    estimated_range = _estimate_voiceover_duration_range(
        str(params.video_script or ""), params.voice_rate
    )
    if estimated_range:
        min_clips = max(math.ceil(estimated_range[0] * video_count / clip_duration), 1)
        max_clips = max(
            math.ceil(estimated_range[1] * video_count / clip_duration), min_clips
        )
        st.warning(
            tr("Volcano Engine Seedance Billing Notice").format(
                min=min_clips, max=max_clips
            )
        )
    else:
        st.warning(tr("Volcano Engine Seedance Billing Notice Without Script"))
    st.checkbox(
        tr("Confirm Volcano Engine Seedance Charge"),
        key="volcengine_seedance_confirm_charge",
        help=tr("Confirm Volcano Engine Seedance Charge Help"),
    )


def _render_ofox_video_settings(params):
    """展示预计付费任务数量，并要求用户明确确认 OFox 生成费用。"""
    clip_duration = max(int(params.video_clip_duration or 1), 1)
    video_count = max(int(params.video_count or 1), 1)
    estimated_range = _estimate_voiceover_duration_range(
        str(params.video_script or ""), params.voice_rate
    )
    if estimated_range:
        min_clips = max(math.ceil(estimated_range[0] * video_count / clip_duration), 1)
        max_clips = max(
            math.ceil(estimated_range[1] * video_count / clip_duration), min_clips
        )
        st.warning(
            tr("OFox Billing Notice").format(min=min_clips, max=max_clips)
        )
    else:
        st.warning(tr("OFox Billing Notice Without Script"))
    st.checkbox(
        tr("Confirm OFox Charge"),
        key="ofox_confirm_charge",
        help=tr("Confirm OFox Charge Help"),
    )


def _render_metaso_minimax_video_settings(params):
    """展示预计付费任务数量，并要求用户确认秘塔 MiniMax 生成费用。"""
    clip_duration = max(int(params.video_clip_duration or 1), 1)
    video_count = max(int(params.video_count or 1), 1)
    voice_mode = st.session_state.get(
        localized_widget_key("voice_mode_control"),
        config.ui.get("voice_mode"),
    )
    if voice_mode == VOICE_MODE_UPLOAD:
        # 视频设置渲染在音频设置之前，此时无法可靠读取本轮新上传文件的实际
        # 时长。上传模式不再展示按脚本文字推算的数字，避免用户误以为一个
        # 5 秒音频也会按较长文案创建多个付费任务；运行时仍以文件真实时长为准。
        st.warning(
            tr("Metaso MiniMax Billing Notice Uploaded Audio").format(
                resolution=str(
                    config.app.get(
                        "metaso_minimax_resolution",
                        metaso_minimax.DEFAULT_RESOLUTION,
                    )
                    or metaso_minimax.DEFAULT_RESOLUTION
                ),
                duration=clip_duration,
                count=video_count,
            )
        )
    elif estimated_range := _estimate_voiceover_duration_range(
        str(params.video_script or ""), params.voice_rate
    ):
        min_clips = max(math.ceil(estimated_range[0] * video_count / clip_duration), 1)
        max_clips = max(
            math.ceil(estimated_range[1] * video_count / clip_duration), min_clips
        )
        st.warning(
            tr("Metaso MiniMax Billing Notice").format(
                min=min_clips,
                max=max_clips,
                resolution=str(
                    config.app.get(
                        "metaso_minimax_resolution",
                        metaso_minimax.DEFAULT_RESOLUTION,
                    )
                    or metaso_minimax.DEFAULT_RESOLUTION
                ),
            )
        )
    else:
        st.warning(tr("Metaso MiniMax Billing Notice Without Script"))
    st.checkbox(
        tr("Confirm Metaso MiniMax Charge"),
        key="metaso_minimax_confirm_charge",
        help=tr("Confirm Metaso MiniMax Charge Help"),
    )


def _render_muapi_video_settings(params):
    """Show an estimated MuAPI task count and require explicit billing consent."""
    clip_duration = max(int(params.video_clip_duration or 1), 1)
    video_count = max(int(params.video_count or 1), 1)
    if estimated_range := _estimate_voiceover_duration_range(
        str(params.video_script or ""), params.voice_rate
    ):
        min_clips = max(math.ceil(estimated_range[0] * video_count / clip_duration), 1)
        max_clips = max(
            math.ceil(estimated_range[1] * video_count / clip_duration), min_clips
        )
        st.warning(
            tr("MuAPI Billing Notice").format(min=min_clips, max=max_clips)
        )
    else:
        st.warning(tr("MuAPI Billing Notice Without Script"))
    st.checkbox(
        tr("Confirm MuAPI Charge"),
        key="muapi_confirm_charge",
        help=tr("Confirm MuAPI Charge Help"),
    )


def _estimate_voiceover_duration_range(
    text: str, voice_rate: float
) -> tuple[float, float] | None:
    """
    在本地估算完整配音时长，返回保守的上下界秒数。

    该估算只用于帮助用户在调用付费 TTS 前判断文案量级，不参与任务执行。
    中文、日文和韩文按字符速度估算，其它使用空格分词的语言按单词速度估算，
    再计入常见标点停顿。不同 Provider、音色和语气会造成实际偏差，因此界面
    必须展示区间而不是伪精确的单一结果。
    """
    normalized_text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not normalized_text:
        return None

    script_chars = re.findall(
        r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]",
        normalized_text,
    )
    remaining_text = re.sub(
        r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]",
        " ",
        normalized_text,
    )
    words = re.findall(r"\b[\w]+(?:[-'’][\w]+)*\b", remaining_text, re.UNICODE)
    punctuation_count = len(re.findall(r"[,，.。!?！？;；:：]", normalized_text))

    # 4.2 字/秒和 2.6 词/秒接近日常解说语速；标点按 0.12 秒加入轻微停顿。
    # voice_rate 只作为估算修正项。部分生成式 TTS 不严格执行倍率，所以最终
    # 仍保留 ±15% 区间，避免让用户误以为该值等同于服务端真实结果。
    base_seconds = len(script_chars) / 4.2 + len(words) / 2.6 + punctuation_count * 0.12
    if base_seconds <= 0:
        return None

    normalized_rate = max(float(voice_rate or 1.0), 0.1)
    estimated_seconds = base_seconds / normalized_rate
    return (
        round(max(estimated_seconds * 0.85, 1.0), 1),
        round(max(estimated_seconds * 1.15, 1.0), 1),
    )


def _get_voice_preview_sample(voice_name: str) -> str:
    """返回适合当前音色的短试听文案，不使用用户的完整视频文案。"""
    # ElevenLabs 音色缺少明确语言字段时，根据展示名称中的越南语字符选择
    # 试听文案，避免用明显不匹配的语言判断音色效果。
    if voice.is_elevenlabs_voice(voice_name):
        parts = voice_name.split(":", 2)
        display = parts[2] if len(parts) >= 3 else ""
        vietnamese_chars = set("àáâãèéêìíòóôõùúýăđơưÀÁÂÃÈÉÊÌÍÒÓÔÕÙÚÝĂĐƠƯ")
        if any(char in vietnamese_chars for char in display):
            return "Xin chào, đây là đoạn âm thanh thử nghiệm giọng nói."
    return tr("Voice Example")


def _voice_preview_fingerprint(
    *,
    preview_type: str,
    content: str,
    tts_server: str,
    voice_name: str,
    voice_rate: float,
    voice_volume: float,
    provider_signature: dict,
) -> str:
    """生成试听缓存指纹，任一配音参数变化后自动让旧试听结果失效。"""
    payload = {
        "preview_type": preview_type,
        "content": content,
        "tts_server": tts_server,
        "voice_name": voice_name,
        "voice_rate": voice_rate,
        "voice_volume": voice_volume,
        "provider_signature": provider_signature,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _credential_signature(value: str) -> str:
    """
    生成只用于缓存失效判断的凭证摘要。

    摘要不会写入配置、日志或任务文件。用户修改 API Key 后摘要会变化，从而
    强制重新调用当前配音服务，避免旧试听缓存让无效的新凭证看起来可用。
    """
    normalized_value = str(value or "")
    if not normalized_value:
        return ""
    return hashlib.sha256(normalized_value.encode("utf-8")).hexdigest()


def _get_voxcpm_reference_audio() -> bytes | None:
    """Return the current session's normalized reference audio, if any."""
    payload = st.session_state.get(VOXCPM_REFERENCE_AUDIO_SESSION_KEY)
    if not isinstance(payload, dict):
        return None
    audio_bytes = payload.get("audio_bytes")
    return bytes(audio_bytes) if isinstance(audio_bytes, bytes) else None


def _get_voxcpm_reference_audio_digest() -> str:
    payload = st.session_state.get(VOXCPM_REFERENCE_AUDIO_SESSION_KEY)
    if not isinstance(payload, dict):
        return ""
    digest = payload.get("audio_digest")
    return str(digest) if isinstance(digest, str) else ""


def _get_voxcpm_prompt_audio() -> bytes | None:
    payload = st.session_state.get(VOXCPM_PROMPT_AUDIO_SESSION_KEY)
    if not isinstance(payload, dict):
        return None
    audio_bytes = payload.get("audio_bytes")
    return bytes(audio_bytes) if isinstance(audio_bytes, bytes) else None


def _get_voxcpm_prompt_audio_digest() -> str:
    payload = st.session_state.get(VOXCPM_PROMPT_AUDIO_SESSION_KEY)
    if not isinstance(payload, dict):
        return ""
    digest = payload.get("audio_digest")
    return str(digest) if isinstance(digest, str) else ""


def _get_voxcpm_prompt_text() -> str:
    return str(st.session_state.get(VOXCPM_PROMPT_TEXT_SESSION_KEY, "") or "").strip()


def _clear_voxcpm_separate_prompt_audio() -> None:
    st.session_state.pop("voxcpm_prompt_audio_uploader", None)
    st.session_state.pop(VOXCPM_PROMPT_AUDIO_SESSION_KEY, None)
    st.session_state.pop(VOXCPM_PROMPT_AUDIO_ERROR_SESSION_KEY, None)


def _clear_voxcpm_prompt_state() -> None:
    _clear_voxcpm_separate_prompt_audio()
    _clear_voxcpm_prompt_transcript()
    st.session_state.pop(VOXCPM_SEPARATE_PROMPT_AUDIO_SESSION_KEY, None)
    st.session_state.pop(VOXCPM_PROMPT_EXAMPLE_MODE_SESSION_KEY, None)


def _clear_voxcpm_prompt_transcript() -> None:
    st.session_state.pop(VOXCPM_PROMPT_TEXT_SESSION_KEY, None)


def _sync_voxcpm_prompt_example_mode(use_separate_prompt_audio: bool) -> None:
    """Invalidate the transcript whenever its effective example changes mode."""
    previous_mode = st.session_state.get(VOXCPM_PROMPT_EXAMPLE_MODE_SESSION_KEY)
    current_mode = bool(use_separate_prompt_audio)
    if previous_mode is not None and bool(previous_mode) != current_mode:
        _clear_voxcpm_prompt_transcript()
    st.session_state[VOXCPM_PROMPT_EXAMPLE_MODE_SESSION_KEY] = current_mode


def _get_voxcpm_effective_prompt_audio() -> bytes | None:
    if not st.session_state.get(VOXCPM_HIGH_FIDELITY_SESSION_KEY, False):
        return None
    if st.session_state.get(VOXCPM_SEPARATE_PROMPT_AUDIO_SESSION_KEY, False):
        return _get_voxcpm_prompt_audio()
    return _get_voxcpm_reference_audio()


def _get_voxcpm_effective_prompt_audio_digest() -> str:
    if not st.session_state.get(VOXCPM_HIGH_FIDELITY_SESSION_KEY, False):
        return ""
    if st.session_state.get(VOXCPM_SEPARATE_PROMPT_AUDIO_SESSION_KEY, False):
        return _get_voxcpm_prompt_audio_digest()
    return _get_voxcpm_reference_audio_digest()


def _get_voxcpm_prompt_validation_error() -> str:
    if not st.session_state.get(VOXCPM_HIGH_FIDELITY_SESSION_KEY, False):
        return ""
    upload_error = st.session_state.get(VOXCPM_PROMPT_AUDIO_ERROR_SESSION_KEY)
    if upload_error:
        return str(upload_error)
    prompt_text = _get_voxcpm_prompt_text()
    if not prompt_text:
        return tr("VoxCPM Prompt Text Required")
    if (
        st.session_state.get(VOXCPM_SEPARATE_PROMPT_AUDIO_SESSION_KEY, False)
        and not _get_voxcpm_prompt_audio()
    ):
        return tr("VoxCPM Prompt Pair Required")
    return ""


def _get_voxcpm_preview_validation_error(
    selected_tts_server: str,
    voice_name: str,
) -> str:
    if selected_tts_server != "voxcpm" and not voice.is_voxcpm_voice(voice_name):
        return ""
    reference_error = st.session_state.get(VOXCPM_REFERENCE_AUDIO_ERROR_SESSION_KEY)
    if reference_error:
        return str(reference_error)
    return _get_voxcpm_prompt_validation_error()


def _sync_voxcpm_reference_audio(uploaded_file) -> bytes | None:
    """Normalize a new upload once and keep only bounded WAV bytes in session."""
    if uploaded_file is None:
        st.session_state.pop(VOXCPM_REFERENCE_AUDIO_SESSION_KEY, None)
        st.session_state.pop(VOXCPM_REFERENCE_AUDIO_ERROR_SESSION_KEY, None)
        _clear_voxcpm_prompt_state()
        st.session_state.pop(VOXCPM_HIGH_FIDELITY_SESSION_KEY, None)
        return None

    upload_size = int(getattr(uploaded_file, "size", 0) or 0)
    if upload_size <= 0:
        st.session_state.pop(VOXCPM_REFERENCE_AUDIO_SESSION_KEY, None)
        _clear_voxcpm_prompt_state()
        st.session_state[VOXCPM_REFERENCE_AUDIO_ERROR_SESSION_KEY] = tr(
            "VoxCPM Reference Audio Empty"
        )
        return None
    if upload_size > voice.VOXCPM_REFERENCE_AUDIO_MAX_UPLOAD_BYTES:
        st.session_state.pop(VOXCPM_REFERENCE_AUDIO_SESSION_KEY, None)
        _clear_voxcpm_prompt_state()
        st.session_state[VOXCPM_REFERENCE_AUDIO_ERROR_SESSION_KEY] = tr(
            "VoxCPM Reference Audio Upload Too Large"
        ).format(limit=voice.VOXCPM_REFERENCE_AUDIO_MAX_UPLOAD_BYTES // (1024 * 1024))
        return None

    previous_digest = _get_voxcpm_reference_audio_digest()
    raw_audio = uploaded_file.getvalue()
    upload_digest = hashlib.sha256(raw_audio).hexdigest()
    cached = st.session_state.get(VOXCPM_REFERENCE_AUDIO_SESSION_KEY)
    if isinstance(cached, dict) and cached.get("upload_digest") == upload_digest:
        st.session_state.pop(VOXCPM_REFERENCE_AUDIO_ERROR_SESSION_KEY, None)
        return _get_voxcpm_reference_audio()

    try:
        with st.spinner(tr("Validating VoxCPM Reference Audio")):
            wav_audio = voice.prepare_voxcpm_reference_audio(
                raw_audio,
                Path(str(getattr(uploaded_file, "name", ""))).suffix,
            )
    except ValueError as exc:
        # Do not retain a prior clip after the user selects a replacement that
        # fails validation. Otherwise preview and generation could silently use
        # a different person's voice than the one currently shown in the UI.
        st.session_state.pop(VOXCPM_REFERENCE_AUDIO_SESSION_KEY, None)
        _clear_voxcpm_prompt_state()
        st.session_state[VOXCPM_REFERENCE_AUDIO_ERROR_SESSION_KEY] = str(exc)
        return None

    st.session_state[VOXCPM_REFERENCE_AUDIO_SESSION_KEY] = {
        "upload_digest": upload_digest,
        "audio_digest": hashlib.sha256(wav_audio).hexdigest(),
        "audio_bytes": wav_audio,
    }
    if (
        previous_digest != hashlib.sha256(wav_audio).hexdigest()
        and not st.session_state.get(VOXCPM_SEPARATE_PROMPT_AUDIO_SESSION_KEY, False)
    ):
        _clear_voxcpm_prompt_transcript()
    st.session_state.pop(VOXCPM_REFERENCE_AUDIO_ERROR_SESSION_KEY, None)
    return bytes(wav_audio)


def _sync_voxcpm_prompt_audio(uploaded_file) -> bytes | None:
    """Normalize the optional delivery example without persisting its content."""
    if uploaded_file is None:
        st.session_state.pop(VOXCPM_PROMPT_AUDIO_SESSION_KEY, None)
        st.session_state.pop(VOXCPM_PROMPT_AUDIO_ERROR_SESSION_KEY, None)
        return None

    upload_size = int(getattr(uploaded_file, "size", 0) or 0)
    if upload_size <= 0:
        st.session_state.pop(VOXCPM_PROMPT_AUDIO_SESSION_KEY, None)
        st.session_state[VOXCPM_PROMPT_AUDIO_ERROR_SESSION_KEY] = tr(
            "VoxCPM Prompt Audio Empty"
        )
        return None
    if upload_size > voice.VOXCPM_REFERENCE_AUDIO_MAX_UPLOAD_BYTES:
        st.session_state.pop(VOXCPM_PROMPT_AUDIO_SESSION_KEY, None)
        st.session_state[VOXCPM_PROMPT_AUDIO_ERROR_SESSION_KEY] = tr(
            "VoxCPM Prompt Audio Upload Too Large"
        ).format(limit=voice.VOXCPM_REFERENCE_AUDIO_MAX_UPLOAD_BYTES // (1024 * 1024))
        return None

    previous_digest = _get_voxcpm_prompt_audio_digest()
    raw_audio = uploaded_file.getvalue()
    upload_digest = hashlib.sha256(raw_audio).hexdigest()
    cached = st.session_state.get(VOXCPM_PROMPT_AUDIO_SESSION_KEY)
    if isinstance(cached, dict) and cached.get("upload_digest") == upload_digest:
        st.session_state.pop(VOXCPM_PROMPT_AUDIO_ERROR_SESSION_KEY, None)
        return _get_voxcpm_prompt_audio()

    try:
        with st.spinner(tr("Validating VoxCPM Prompt Audio")):
            wav_audio = voice.prepare_voxcpm_reference_audio(
                raw_audio,
                Path(str(getattr(uploaded_file, "name", ""))).suffix,
            )
    except ValueError as exc:
        st.session_state.pop(VOXCPM_PROMPT_AUDIO_SESSION_KEY, None)
        st.session_state[VOXCPM_PROMPT_AUDIO_ERROR_SESSION_KEY] = str(exc)
        return None

    st.session_state[VOXCPM_PROMPT_AUDIO_SESSION_KEY] = {
        "upload_digest": upload_digest,
        "audio_digest": hashlib.sha256(wav_audio).hexdigest(),
        "audio_bytes": wav_audio,
    }
    if previous_digest != hashlib.sha256(wav_audio).hexdigest():
        _clear_voxcpm_prompt_transcript()
    st.session_state.pop(VOXCPM_PROMPT_AUDIO_ERROR_SESSION_KEY, None)
    return bytes(wav_audio)


def _get_voice_preview_provider_signature(tts_server: str) -> dict:
    """
    返回会影响试听结果的非敏感 Provider 配置。

    API Key 只以单向摘要参与缓存指纹，原始凭证不会进入缓存或日志。模型、
    服务地址、区域或凭证发生变化时都必须重新生成试听，否则界面可能继续播放
    旧 Provider 配置下的音频，让用户误判当前设置已经生效。
    """
    if tts_server == "azure-tts-v2":
        return {
            "speech_region": config.azure.get("speech_region", ""),
            "credential": _credential_signature(config.azure.get("speech_key", "")),
        }
    if tts_server == "siliconflow":
        return {
            "credential": _credential_signature(config.siliconflow.get("api_key", ""))
        }
    if tts_server == "gemini-tts":
        return {
            "credential": _credential_signature(config.app.get("gemini_api_key", ""))
        }
    if tts_server == "mimo-tts":
        return {"credential": _credential_signature(config.app.get("mimo_api_key", ""))}
    if tts_server == "minimax-tts":
        return {
            "base_url": voice.get_minimax_tts_endpoint(),
            "model_id": config.minimax_tts.get("model_id", ""),
            "voice_id": config.minimax_tts.get("voice_id", ""),
            "credential": _credential_signature(voice.get_minimax_tts_api_key()),
        }
    if tts_server == "json2video":
        return {
            "credential": _credential_signature(config.json2video.get("api_key", "")),
            "split_long_audio": bool(config.json2video.get("split_long_audio", True)),
            "use_cloudconvert": bool(config.json2video.get("use_cloudconvert", False)),
            "cc_credential": _credential_signature(config.json2video.get("cloudconvert_api_key", "")),
        }
    if tts_server == "elevenlabs":
        return {
            "model_id": config.elevenlabs.get("model_id", ""),
            "credential": _credential_signature(config.elevenlabs.get("api_key", "")),
        }
    if tts_server == "chatterbox":
        return {
            "base_url": config.chatterbox.get("base_url", ""),
            "model_id": config.chatterbox.get("model_id", ""),
            "credential": _credential_signature(config.chatterbox.get("api_key", "")),
        }
    if tts_server == "kokoro":
        return {
            "base_url": config.kokoro.get("base_url", ""),
            "model_id": config.kokoro.get("model_id", ""),
            "credential": _credential_signature(config.kokoro.get("api_key", "")),
        }
    if tts_server == "voxcpm":
        return {
            "base_url": config.voxcpm.get("base_url", ""),
            "model_id": config.voxcpm.get("model_id", ""),
            "voice_id": config.voxcpm.get("voice_id", "default"),
            "credential": _credential_signature(config.voxcpm.get("api_key", "")),
            "reference_audio": _get_voxcpm_reference_audio_digest(),
            "prompt_audio": _get_voxcpm_effective_prompt_audio_digest(),
            "prompt_text": _credential_signature(
                _get_voxcpm_prompt_text()
                if st.session_state.get(VOXCPM_HIGH_FIDELITY_SESSION_KEY, False)
                else ""
            ),
        }
    return {}


def _synthesize_voice_preview(
    *,
    content: str,
    preview_type: str,
    selected_tts_server: str,
    voice_name: str,
    voice_rate: float,
    voice_volume: float,
    voxcpm_reference_audio: bytes | None = None,
    voxcpm_prompt_audio: bytes | None = None,
    voxcpm_prompt_text: str = "",
) -> dict | None:
    """生成一次试听并转为内存缓存，临时文件不会跨会话长期保留。"""
    if selected_tts_server == "chatterbox":
        _sync_chatterbox_config_from_session_state()
    if selected_tts_server == "kokoro":
        _sync_kokoro_config_from_session_state()

    temp_dir = utils.storage_dir("temp", create=True)
    audio_file = os.path.join(temp_dir, f"tmp-voice-{str(uuid4())}.mp3")
    logger.info(
        f"generating {preview_type} voice preview: "
        f"voice={voice_name}, rate={voice_rate}, volume={voice_volume}, "
        f"text_length={len(content)}"
    )
    try:
        with config.try_runtime_config_lock() as lock_acquired:
            if not lock_acquired:
                return {"busy": True}
            tts_kwargs = {
                "text": content,
                "voice_name": voice_name,
                "voice_rate": voice_rate,
                "voice_file": audio_file,
                "voice_volume": voice_volume,
            }
            if voxcpm_reference_audio is not None:
                tts_kwargs["voxcpm_reference_audio"] = voxcpm_reference_audio
            if voxcpm_prompt_audio is not None:
                tts_kwargs["voxcpm_prompt_audio"] = voxcpm_prompt_audio
                tts_kwargs["voxcpm_prompt_text"] = voxcpm_prompt_text
            sub_maker = voice.tts(**tts_kwargs)
        if not sub_maker or not os.path.exists(audio_file):
            logger.error(f"{preview_type} voice preview did not produce an audio file")
            return None

        with open(audio_file, "rb") as file:
            audio_bytes = file.read()
        if not audio_bytes:
            logger.error(f"voice preview audio file is empty: {audio_file}")
            return None

        duration = voice.get_audio_duration(audio_file)
        if (
            not isinstance(duration, (int, float))
            or not math.isfinite(duration)
            or duration <= 0
        ):
            logger.warning(
                f"voice preview duration is unavailable: "
                f"preview_type={preview_type}, voice={voice_name}"
            )
            duration = None

        return {
            "audio_bytes": audio_bytes,
            "mime_type": _detect_audio_mime(audio_file, audio_bytes),
            "duration": duration,
            "preview_type": preview_type,
            "sub_maker": sub_maker,
            # 让位于音频面板之前的视频面板只采用与当前设置完全匹配的
            # 完整试听时长；短试听或旧文案绝不能改变推荐素材数。
            "content_digest": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "tts_server": selected_tts_server,
            "voice_name": voice_name,
            "voice_rate": float(voice_rate),
        }
    finally:
        # 浏览器播放器使用内存字节，文件读取完即可清理，避免频繁试听积累临时文件。
        try:
            os.remove(audio_file)
        except FileNotFoundError:
            pass
        except OSError as exc:
            # 清理失败不应覆盖真正的 TTS 响应或异常，但需要保留路径和系统错误，
            # 方便排查权限、只读文件系统等环境问题。
            logger.warning(
                f"failed to delete voice preview file {audio_file}: {str(exc)}"
            )


def _render_voice_preview(params, friendly_names, selected_tts_server, voice_name):
    """渲染低成本短试听、完整文案时长估算和按需完整配音预览。"""
    if not friendly_names:
        return

    script_content = str(params.video_script or "").strip()
    estimated_range = _estimate_voiceover_duration_range(
        script_content,
        params.voice_rate,
    )
    if estimated_range:
        st.caption(
            tr("Estimated Voiceover Duration").format(
                min=estimated_range[0],
                max=estimated_range[1],
            )
        )
    else:
        st.caption(tr("Voiceover Script Required"))

    sample_content = _get_voice_preview_sample(voice_name)
    provider_signature = _get_voice_preview_provider_signature(selected_tts_server)
    preview_validation_error = _get_voxcpm_preview_validation_error(
        selected_tts_server,
        voice_name,
    )
    preview_columns = st.columns(2)
    short_preview_requested = preview_columns[0].button(
        tr("Play Voice"),
        key="play_voice_button",
        icon=":material/graphic_eq:",
        use_container_width=True,
        disabled=bool(preview_validation_error),
    )
    full_preview_requested = preview_columns[1].button(
        tr("Generate Full Voiceover Preview"),
        key="generate_full_voiceover_preview_button",
        icon=":material/article:",
        help=tr("Full Voiceover Preview Cost Hint"),
        use_container_width=True,
        disabled=not bool(script_content) or bool(preview_validation_error),
    )

    preview_type = ""
    preview_content = ""
    if short_preview_requested:
        preview_type = "sample"
        preview_content = sample_content
    elif full_preview_requested:
        preview_type = "full"
        preview_content = script_content

    sample_fingerprint = _voice_preview_fingerprint(
        preview_type="sample",
        content=sample_content,
        tts_server=selected_tts_server,
        voice_name=voice_name,
        voice_rate=params.voice_rate,
        voice_volume=params.voice_volume,
        provider_signature=provider_signature,
    )
    full_fingerprint = (
        _voice_preview_fingerprint(
            preview_type="full",
            content=script_content,
            tts_server=selected_tts_server,
            voice_name=voice_name,
            voice_rate=params.voice_rate,
            voice_volume=params.voice_volume,
            provider_signature=provider_signature,
        )
        if script_content
        else ""
    )

    if preview_type:
        requested_fingerprint = (
            sample_fingerprint if preview_type == "sample" else full_fingerprint
        )
        cached_preview = st.session_state.get("voice_preview_audio")
        if (
            not cached_preview
            or cached_preview.get("fingerprint") != requested_fingerprint
        ):
            try:
                with st.spinner(tr("Synthesizing Voice")):
                    preview_result = _synthesize_voice_preview(
                        content=preview_content,
                        preview_type=preview_type,
                        selected_tts_server=selected_tts_server,
                        voice_name=voice_name,
                        voice_rate=params.voice_rate,
                        voice_volume=params.voice_volume,
                        voxcpm_reference_audio=(
                            _get_voxcpm_reference_audio()
                            if selected_tts_server == "voxcpm"
                            else None
                        ),
                        voxcpm_prompt_audio=(
                            _get_voxcpm_effective_prompt_audio()
                            if selected_tts_server == "voxcpm"
                            else None
                        ),
                        voxcpm_prompt_text=(
                            _get_voxcpm_prompt_text()
                            if selected_tts_server == "voxcpm"
                            else ""
                        ),
                    )
            except Exception as exc:
                logger.exception(f"failed to generate {preview_type} voice preview")
                st.error(tr("Voice Preview Failed").format(error=str(exc)))
            else:
                if preview_result and preview_result.get("busy"):
                    st.warning(tr("Voice Preview Busy"))
                elif preview_result:
                    preview_result["fingerprint"] = requested_fingerprint
                    st.session_state["voice_preview_audio"] = preview_result
                    if (
                        preview_type == "full"
                        and params.video_source == "loomloom"
                        and isinstance(preview_result.get("duration"), (int, float))
                        and math.isfinite(preview_result["duration"])
                        and preview_result["duration"] > 0
                    ):
                        # 视频设置先于音频设置渲染。完整试听成功后触发一次 rerun，
                        # 让上方素材数立刻按真实旁白时长重新推荐并刷新覆盖提示。
                        st.session_state["loomloom_video_scene_autofill_digest"] = (
                            preview_result["content_digest"]
                        )
                        st.rerun()
                else:
                    st.error(tr("Voice Preview No Audio"))

    cached_preview = st.session_state.get("voice_preview_audio")
    valid_fingerprints = {sample_fingerprint, full_fingerprint}
    if (
        cached_preview
        and cached_preview.get("fingerprint") in valid_fingerprints
        and cached_preview.get("audio_bytes")
    ):
        # 只在用户本次明确点击“试听音色”时自动播放。Streamlit 的其它控件
        # 也会触发页面 rerun；如果对缓存音频永久开启 autoplay，修改任意设置
        # 都可能让旧试听从头播放。完整试听继续保留手动播放，避免较长音频在
        # 生成完成后意外打断用户。
        should_autoplay = bool(
            short_preview_requested
            and cached_preview.get("preview_type") == "sample"
            and cached_preview.get("fingerprint") == sample_fingerprint
        )
        st.audio(
            cached_preview["audio_bytes"],
            format=cached_preview.get("mime_type", "audio/mp3"),
            autoplay=should_autoplay,
        )
        if cached_preview.get("preview_type") == "full":
            duration = cached_preview.get("duration")
            if isinstance(duration, (int, float)) and duration > 0:
                st.caption(
                    tr("Actual Voiceover Duration").format(duration=f"{duration:.1f}")
                )
            else:
                st.warning(tr("Voice Preview Duration Unavailable"))


def _get_reusable_full_voice_preview(params, voice_mode: str) -> dict | None:
    """
    返回与当前生成参数完全匹配的完整试听缓存。

    只复用完整文案试听，短音色样例永远不能进入正式任务。指纹统一覆盖文案、
    Provider、音色、语速、音量和非敏感配置摘要；任何参数变化都会自然回退到
    正常 TTS 流程。字幕时间轴和有效时长同样是必需条件，避免只复用音频后让
    Edge 字幕链路失去 SubMaker。
    """
    if voice_mode != VOICE_MODE_TTS:
        return None

    script_content = str(params.video_script or "").strip()
    selected_tts_server = config.ui.get("tts_server", "azure-tts-v1")
    if (
        not script_content
        or not params.voice_name
        # 正式视频会在 MoviePy 合成阶段统一应用配音音量；部分 Provider 又会
        # 在 TTS 阶段直接写入音量增益。非默认音量下复用试听可能造成二次增益，
        # 因此先保守回退原流程，避免为少量场景引入 Provider 特判。
        or not math.isclose(float(params.voice_volume), 1.0)
    ):
        return None

    expected_fingerprint = _voice_preview_fingerprint(
        preview_type="full",
        content=script_content,
        tts_server=selected_tts_server,
        voice_name=params.voice_name,
        voice_rate=params.voice_rate,
        voice_volume=params.voice_volume,
        provider_signature=_get_voice_preview_provider_signature(selected_tts_server),
    )
    cached_preview = st.session_state.get("voice_preview_audio")
    if (
        not cached_preview
        or cached_preview.get("fingerprint") != expected_fingerprint
        or cached_preview.get("preview_type") != "full"
        or not cached_preview.get("audio_bytes")
        or cached_preview.get("sub_maker") is None
    ):
        return None

    duration = cached_preview.get("duration")
    if (
        not isinstance(duration, (int, float))
        or not math.isfinite(duration)
        or duration <= 0
    ):
        return None

    return {
        "audio_bytes": bytes(cached_preview["audio_bytes"]),
        "duration": float(duration),
        "sub_maker": cached_preview["sub_maker"],
        "script": script_content,
        "voice_name": params.voice_name,
        "voice_rate": float(params.voice_rate),
        "voice_volume": float(params.voice_volume),
    }


def _sync_minimax_tts_api_key_input():
    """
    同步 MiniMax TTS 密码控件，并返回当前有效 Key。

    TTS 专用 Key 为空时允许复用 MiniMax LLM Key。共享 Key 只用于当前控件和
    请求，不自动复制到 [minimax_tts]，避免同一凭证在配置文件中重复维护。
    """
    widget_key = "minimax_tts_api_key_input"
    configured_key = str(config.minimax_tts.get("api_key", "") or "").strip()
    shared_key = str(
        config.app.get("minimax_api_key", "") or os.getenv("MINIMAX_API_KEY", "") or ""
    ).strip()
    effective_key = configured_key or shared_key
    had_widget_state = widget_key in st.session_state
    entered_key = str(st.session_state.get(widget_key, "") or "").strip()

    if not entered_key and effective_key:
        # 浏览器重连可能重放空密码状态。恢复已配置凭证，防止空值覆盖配置，
        # 同时确保当前 rerun 的试听请求可以直接使用有效 Key。
        st.session_state[widget_key] = effective_key
        entered_key = effective_key
        if had_widget_state:
            logger.debug("restored MiniMax TTS API key after empty session replay")
    elif not had_widget_state:
        st.session_state[widget_key] = effective_key
        entered_key = effective_key

    if entered_key and entered_key != effective_key:
        _set_runtime_config("minimax_tts", "api_key", entered_key)

    return entered_key


def _get_cached_minimax_voices(api_key: str, endpoint: str) -> list[dict[str, str]]:
    """按站点和凭证摘要读取当前会话中的 MiniMax 音色查询结果。"""
    cache = st.session_state.get("minimax_tts_voice_catalog_cache", {})
    cache_key = f"{endpoint}|{_credential_signature(api_key)}"
    cached_voices = cache.get(cache_key, [])
    return cached_voices if isinstance(cached_voices, list) else []


def _cache_minimax_voices(
    api_key: str,
    endpoint: str,
    voices: list[dict[str, str]],
):
    """缓存主动查询到的音色，避免普通控件 rerun 后重复请求 MiniMax。"""
    cache = st.session_state.setdefault("minimax_tts_voice_catalog_cache", {})
    cache_key = f"{endpoint}|{_credential_signature(api_key)}"
    cache[cache_key] = voices


def _render_minimax_tts_settings() -> tuple[list[str], dict[str, str]]:
    """渲染 MiniMax TTS 配置，并返回统一音色选择器使用的选项和文案。"""
    effective_api_key = _sync_minimax_tts_api_key_input()
    effective_api_key = st.text_input(
        tr("MiniMax TTS API Key"),
        type="password",
        key="minimax_tts_api_key_input",
    ).strip()

    dedicated_key = str(config.minimax_tts.get("api_key", "") or "").strip()
    minimax_tts_endpoints = [voice.MINIMAX_TTS_GLOBAL_URL, voice.MINIMAX_TTS_CN_URL]
    effective_endpoint = voice.get_minimax_tts_endpoint()
    if effective_endpoint not in minimax_tts_endpoints:
        effective_endpoint = voice.MINIMAX_TTS_GLOBAL_URL
    minimax_tts_base_url = stable_selectbox(
        tr("MiniMax TTS Endpoint"),
        options=minimax_tts_endpoints,
        default_value=effective_endpoint,
        key="minimax_tts_endpoint_select",
        # 复用 LLM Key 时必须跟随 LLM 所在区域，避免界面允许选择一个实际
        # 不会生效的地址；填写独立 TTS Key 后即可单独选择站点。
        disabled=not dedicated_key,
    )
    if dedicated_key:
        _set_runtime_config("minimax_tts", "base_url", minimax_tts_base_url)

    configured_model = config.minimax_tts.get(
        "model_id", voice.MINIMAX_TTS_DEFAULT_MODEL
    )
    if configured_model not in voice.MINIMAX_TTS_MODELS:
        configured_model = voice.MINIMAX_TTS_DEFAULT_MODEL
    minimax_tts_model = stable_selectbox(
        tr("MiniMax TTS Model"),
        options=list(voice.MINIMAX_TTS_MODELS),
        default_value=configured_model,
        key="minimax_tts_model_select",
    )
    _set_runtime_config("minimax_tts", "model_id", minimax_tts_model)

    if st.button(
        tr("Load MiniMax Voices"),
        key="load_minimax_voices_button",
        icon=":material/refresh:",
        use_container_width=True,
    ):
        try:
            available_voices = voice.get_minimax_voice_catalog(
                api_key=effective_api_key,
                endpoint=minimax_tts_base_url,
                voice_type="all",
            )
        except Exception as exc:
            # 这里必须把异常暴露给用户并记录日志。账号区域不匹配、Key 权限不足
            # 或网络失败都很常见，静默返回空列表会让用户误以为账号没有音色。
            logger.warning(f"load MiniMax voices failed: {exc}")
            st.error(tr("MiniMax Voices Load Failed").format(error=str(exc)))
        else:
            _cache_minimax_voices(
                effective_api_key,
                minimax_tts_base_url,
                available_voices,
            )
            st.success(tr("MiniMax Voices Loaded").format(count=len(available_voices)))

    available_voices = _get_cached_minimax_voices(
        effective_api_key,
        minimax_tts_base_url,
    )
    voice_labels = {
        f"minimax:{item['voice_id']}": (
            f"{item['voice_name']} ({item['voice_id']})"
            if item["voice_name"] != item["voice_id"]
            else item["voice_id"]
        )
        for item in available_voices
    }
    configured_voice_id = str(
        config.minimax_tts.get("voice_id", voice.MINIMAX_TTS_DEFAULT_VOICE)
        or voice.MINIMAX_TTS_DEFAULT_VOICE
    ).strip()
    configured_voice = f"minimax:{configured_voice_id}"
    # 尚未点击获取音色、接口暂时不可用或配置使用列表外克隆音色时，仍保留
    # 当前 Voice ID，确保原有生成流程不依赖远端音色查询结果。
    voice_labels.setdefault(configured_voice, configured_voice_id)
    return list(voice_labels), voice_labels


def _sync_elevenlabs_api_key_input():
    """
    同步 ElevenLabs 密码控件、持久化配置和环境变量，并返回当前有效 Key。

    Streamlit 在浏览器标签页连接到重启后的服务时，可能重放一个空的密码控件
    状态。这个空值无法与用户主动清空可靠区分，因此当配置文件或环境变量仍有
    Key 时，优先恢复有效值，防止空状态覆盖配置并确保本次 rerun 能立即加载
    音色。需要彻底删除 Key 时应修改配置文件或环境变量，避免重连误判。
    """
    widget_key = "elevenlabs_api_key_input"
    configured_key = str(config.elevenlabs.get("api_key", "") or "").strip()
    env_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    effective_key = configured_key or env_key
    had_widget_state = widget_key in st.session_state
    entered_key = str(st.session_state.get(widget_key, "") or "").strip()

    if not entered_key and effective_key:
        # 重连后的空状态不能覆盖有效凭证，同时必须在渲染音色列表之前恢复，
        # 否则配置文件虽然没有被清空，当前页面仍会使用空 Key 请求 ElevenLabs。
        st.session_state[widget_key] = effective_key
        entered_key = effective_key
        if had_widget_state:
            logger.debug("restored ElevenLabs API key after empty session replay")
    elif not had_widget_state:
        # 先初始化再创建控件，避免同时传 value 和 session_state 触发 Streamlit
        # 的默认值冲突警告；没有任何 Key 时初始化为空即可。
        st.session_state[widget_key] = entered_key

    if entered_key and entered_key != effective_key:
        # 用户主动输入的新值才落入 config.toml。环境变量作为有效值回填时不会
        # 被复制到文件，容器或部署平台注入的密钥仍只保留在运行环境中。
        for cache_key in list(st.session_state.keys()):
            if str(cache_key).startswith("elevenlabs_voices_"):
                del st.session_state[cache_key]
        _set_runtime_config("elevenlabs", "api_key", entered_key)

    return entered_key


def _sync_voxcpm_api_key_input():
    """恢复 VoxCPM 密码控件在重连时被 Streamlit 重放的空状态。"""
    widget_key = "voxcpm_api_key_input"
    configured_key = str(config.voxcpm.get("api_key", "") or "").strip()
    had_widget_state = widget_key in st.session_state
    entered_key = str(st.session_state.get(widget_key, "") or "").strip()

    if not entered_key and configured_key:
        # 浏览器重连可能重放空密码状态。保留已保存凭据，避免本次 rerun
        # 通过 _set_runtime_config 把 config.toml 中的有效 Key 覆盖为空。
        st.session_state[widget_key] = configured_key
        entered_key = configured_key
        if had_widget_state:
            logger.debug("restored VoxCPM API key after empty session replay")
    elif not had_widget_state:
        st.session_state[widget_key] = entered_key

    return entered_key


def _render_elevenlabs_api_key_input(label_key):
    """
    渲染 ElevenLabs TTS 与配乐共用的唯一 API Key 输入状态。

    同一页面若为 TTS 和配乐分别使用两个 widget key，Streamlit 会各自保留旧值，
    后渲染的输入框还会覆盖共享配置。这里统一使用一个 key，并集中处理环境变量
    回填、配置更新和音色缓存失效，确保界面显示与后台任务始终读取同一个值。
    """
    _sync_elevenlabs_api_key_input()
    return st.text_input(
        tr(label_key),
        type="password",
        key="elevenlabs_api_key_input",
    ).strip()


def _render_background_music_settings(params, elevenlabs_api_key_rendered=False):
    """渲染背景音乐来源与音量设置，并返回本次待保存的上传文件。"""
    uploaded_bgm_file = None
    previous_bgm_type = st.session_state.get("last_rendered_bgm_type")
    st.divider()
    bgm_options = [
        (tr("No Background Music"), ""),
        (tr("Random Background Music"), "random"),
        (tr("Preset Song"), "preset"),
        (tr("Custom Background Music"), "custom"),
        (tr("Sonilo Background Music"), "sonilo"),
        (tr("ElevenLabs Background Music"), "elevenlabs"),
    ]
    selected_bgm_type = stable_selectbox(
        tr("Background Music Source"),
        options=[value for _, value in bgm_options],
        default_value=_saved_ui_choice(
            "bgm_type",
            [value for _, value in bgm_options],
            "random",
        ),
        key="bgm_type_select",
        format_func=lambda value: dict((v, label) for label, v in bgm_options)[value],
    )
    params.bgm_type = selected_bgm_type
    _set_runtime_config("ui", "bgm_type", params.bgm_type)
    if params.bgm_type == "sonilo":
        configured_key = str(config.app.get("sonilo_api_key", "") or "").strip()
        effective_key = configured_key or os.getenv("SONILO_API_KEY", "").strip()
        entered_key = st.text_input(
            tr("Sonilo API Key"),
            value=effective_key,
            type="password",
            key="sonilo_api_key_input",
        ).strip()
        # 用户要求已配置的 Key 直接回填到密码输入框。配置值优先于环境变量；
        # 仅当用户确实修改输入或本来就使用配置时写回，避免把环境变量中的 Key
        # 在无操作的情况下复制进 config.toml。
        if configured_key or entered_key != effective_key:
            _set_runtime_config("app", "sonilo_api_key", entered_key)
    elif params.bgm_type == "elevenlabs":
        if elevenlabs_api_key_rendered:
            # TTS 区域已经渲染共享输入框时不再创建第二个 widget，避免两个独立
            # session_state 值互相覆盖。说明文字帮助用户定位上方的共用配置。
            st.caption(tr("ElevenLabs API Key Help"))
        else:
            _render_elevenlabs_api_key_input("ElevenLabs Music API Key")

    bgm_volume_options = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]
    params.bgm_volume = stable_selectbox(
        tr("Background Music Volume"),
        options=bgm_volume_options,
        default_value=_saved_ui_choice("bgm_volume", bgm_volume_options, 0.2),
        key="bgm_volume_select",
        format_func=lambda value: f"{int(value * 100)}%",
        disabled=not params.bgm_type,
    )
    _set_runtime_config("ui", "bgm_volume", params.bgm_volume)
    bgm_enabled = bgm_service.should_use_bgm(params.bgm_type, params.bgm_volume)

    if params.bgm_type == "custom":
        uploaded_bgm_file = st.file_uploader(
            tr("Upload Background Music"),
            type=[
                extension.removeprefix(".")
                for extension in bgm_service.SUPPORTED_BGM_EXTENSIONS
            ],
            accept_multiple_files=False,
            key="custom_bgm_uploader",
            help=tr("Upload Background Music Help"),
            # Streamlit 默认会在控件上展示全局 200MB 上限。这里必须与服务层
            # 30MB 硬限制保持一致，避免界面允许选择、提交时才被服务端拒绝。
            max_upload_size=bgm_service.MAX_BGM_UPLOAD_BYTES // (1024 * 1024),
        )
        if uploaded_bgm_file is not None and bgm_enabled:
            try:
                safe_name = bgm_service.sanitize_upload_filename(uploaded_bgm_file.name)
                # Streamlit 在调整音量等任意控件后都会重新执行页面。使用内容哈希
                # 区分上传文件，并在当前会话内缓存完整解码结果，既不能只凭同名、
                # 同大小文件误用旧结果，也避免每次 rerun 都重复调用 FFmpeg。
                validation_key = (
                    safe_name,
                    uploaded_bgm_file.size,
                    hashlib.sha256(uploaded_bgm_file.getbuffer()).hexdigest(),
                )
                cached_validation = st.session_state.get("custom_bgm_validation")
                if (
                    not cached_validation
                    or cached_validation.get("key") != validation_key
                ):
                    try:
                        bgm_service.validate_bgm_upload(
                            uploaded_bgm_file.name, uploaded_bgm_file
                        )
                    except bgm_service.BgmUploadError as exc:
                        cached_validation = {
                            "key": validation_key,
                            "error": str(exc),
                            "error_type": "upload",
                        }
                        # 同一个文件指纹的失败结果会进入会话缓存，因此这里只在
                        # 首次真实执行校验时记录一次，避免普通控件 rerun 刷屏。
                        logger.warning(
                            "WebUI background music validation rejected: "
                            f"name={safe_name}, error={str(exc)}"
                        )
                    except bgm_service.BgmServiceError as exc:
                        cached_validation = {
                            "key": validation_key,
                            "error": str(exc),
                            "error_type": "service",
                        }
                        logger.error(
                            "WebUI background music validation failed: "
                            f"name={safe_name}, error={str(exc)}"
                        )
                    else:
                        cached_validation = {
                            "key": validation_key,
                            "error": "",
                            "error_type": "",
                        }
                    st.session_state["custom_bgm_validation"] = cached_validation

                if cached_validation.get("error"):
                    if cached_validation.get("error_type") == "service":
                        raise bgm_service.BgmServiceError(cached_validation["error"])
                    raise bgm_service.BgmUploadError(cached_validation["error"])
            except bgm_service.BgmUploadError:
                # 非法文件不能沿用上一次有效上传的名称，否则任务参数可能仍指向
                # 历史 BGM。保留 UploadedFile 返回值，让用户点击生成时仍会被最终
                # 服务端校验拦截，而不是静默生成一条没有背景音乐的视频。
                params.bgm_file = ""
                st.error(tr("Invalid Background Music"))
            except bgm_service.BgmServiceError:
                params.bgm_file = ""
                st.error(tr("Background Music Validation Failed"))
            else:
                # 完整解码校验通过后才展示播放器和“已就绪”。文件仍只在点击
                # 生成时持久化，用户仅预览或随后移除文件不会污染 storage/bgm。
                uploaded_mime_type = str(getattr(uploaded_bgm_file, "type", "") or "")
                preview_mime_type = (
                    uploaded_mime_type
                    if uploaded_mime_type.startswith("audio/")
                    else mimetypes.guess_type(safe_name)[0] or "audio/mpeg"
                )
                st.audio(uploaded_bgm_file, format=preview_mime_type)
                st.info(f"{tr('Background Music Ready')}: {safe_name}")
                params.bgm_file = safe_name

        # Streamlit 会在条件控件暂时不渲染时清理其 widget state。
        # 从其它 BGM 来源切回时用已持久化值恢复；同一来源下
        # 用户主动清空时 previous_bgm_type 不变，因此不会被旧值反弹。
        if previous_bgm_type != "custom":
            st.session_state["custom_bgm_file_input"] = _saved_ui_text(
                "custom_bgm_file"
            )
        custom_bgm_file = st.text_input(
            tr("Custom Background Music File"),
            key="custom_bgm_file_input",
            disabled=uploaded_bgm_file is not None,
        )
        _set_runtime_config(
            "ui", "custom_bgm_file", custom_bgm_file.strip()
        )
        if uploaded_bgm_file is None and custom_bgm_file and bgm_enabled:
            # 文件名由服务层映射到 storage/bgm 或 resource/songs 后校验，
            # UI 不接受两个白名单目录之外的任意路径。
            params.bgm_file = custom_bgm_file.strip()
        elif not bgm_enabled:
            # 上传控件继续保留用户已选择的文件，调高音量后的下一次 rerun 会自动
            # 完整校验；当前任务参数必须清空，避免 0 音量任务保存或解析该文件。
            params.bgm_file = ""

    if params.bgm_type == "preset":
        # 服务层已经统一完成扩展名、临时文件和符号链接校验。这里直接复用其
        # 结果，避免 UI 维护第二套枚举规则，后续新增格式时也不会出现差异。
        available_song_paths = bgm_service.list_builtin_bgm_files()
        songs_by_name = {
            os.path.basename(song_path): song_path for song_path in available_song_paths
        }
        available_songs = list(songs_by_name)
        if not available_songs:
            st.warning(tr("No Background Music Available"))
            params.bgm_file = ""
        else:
            default_preset_song = _saved_ui_text("preset_song", available_songs[0])
            requested_preset_song = st.session_state.get(
                localized_widget_key("preset_song_select"), default_preset_song
            )
            if requested_preset_song not in available_songs:
                # 历史任务或其它版本导出的设置可能引用当前安装中不存在的歌曲。
                # 明确提示后由 stable_selectbox 回退第一首，避免静默换歌。
                st.warning(tr("Selected Background Music Unavailable"))
            selected_song = stable_selectbox(
                tr("Preset Song"),
                options=available_songs,
                default_value=(
                    default_preset_song
                    if default_preset_song in available_songs
                    else available_songs[0]
                ),
                key="preset_song_select",
            )
            _set_runtime_config("ui", "preset_song", selected_song)
            # 用户选择歌曲后立即提供在线试听。播放器读取的是刚刚通过服务层
            # 白名单校验得到的真实路径，不接受页面输入的任意文件路径。
            selected_song_path = songs_by_name[selected_song]
            preview_mime_type = (
                mimetypes.guess_type(selected_song_path)[0] or "audio/mpeg"
            )
            preview_available = True
            try:
                # Streamlit 读取路径失败时会把 OSError 包装成内部异常，导致下面
                # 无法按文件错误处理。先自行读取字节，既保持播放器行为，也让
                # Docker 挂载短暂失效、权限变化等情况稳定落入可控分支。
                selected_song_bytes = Path(selected_song_path).read_bytes()
            except OSError as exc:
                preview_available = False
                # 文件可能在枚举后被其它进程删除。试听失败不能中断页面或视频
                # 参数编辑，但需要保留日志以便定位运行环境和挂载问题。
                logger.warning(
                    "failed to preview preset background music: "
                    f"name={selected_song}, error={str(exc)}"
                )
                st.warning(tr("Background Music Preview Failed"))
            else:
                st.audio(selected_song_bytes, format=preview_mime_type)
            if bgm_enabled and preview_available:
                params.bgm_file = selected_song
            else:
                params.bgm_file = ""

    if params.bgm_type == "sonilo":
        if previous_bgm_type != "sonilo":
            st.session_state["sonilo_bgm_prompt_input"] = _saved_ui_text(
                "sonilo_bgm_prompt",
                max_length=sonilo_service.MAX_PROMPT_LENGTH,
            )
        params.video_music_prompt = st.text_input(
            tr("Sonilo Music Prompt"),
            key="sonilo_bgm_prompt_input",
            max_chars=sonilo_service.MAX_PROMPT_LENGTH,
            help=tr("Sonilo Music Prompt Help"),
        ).strip()
        _set_runtime_config(
            "ui", "sonilo_bgm_prompt", params.video_music_prompt
        )
        if params.video_count > 1:
            st.warning(tr("Sonilo Multiple Videos Warning"))
        if st.button(
            tr("Test Sonilo Connection"),
            key="test_sonilo_connection_button",
            use_container_width=True,
        ):
            try:
                sonilo_service.test_connection()
            except sonilo_service.SoniloError as exc:
                logger.warning(f"Sonilo connection test failed: {exc}")
                st.error(tr("Sonilo Connection Test Failed").format(error=str(exc)))
            else:
                st.success(tr("Sonilo Connection Test Succeeded"))
    elif params.bgm_type == "elevenlabs":
        if previous_bgm_type != "elevenlabs":
            st.session_state["elevenlabs_music_prompt_input"] = _saved_ui_text(
                "elevenlabs_music_prompt",
                max_length=elevenlabs_music_service.MAX_PROMPT_LENGTH,
            )
        params.video_music_prompt = st.text_input(
            tr("ElevenLabs Music Prompt"),
            key="elevenlabs_music_prompt_input",
            max_chars=elevenlabs_music_service.MAX_PROMPT_LENGTH,
            help=tr("ElevenLabs Music Prompt Help"),
        ).strip()
        _set_runtime_config(
            "ui", "elevenlabs_music_prompt", params.video_music_prompt
        )
        if params.video_count > 1:
            st.warning(tr("ElevenLabs Multiple Videos Warning"))
        if st.button(
            tr("Test ElevenLabs Connection"),
            key="test_elevenlabs_music_connection_button",
            use_container_width=True,
        ):
            try:
                elevenlabs_music_service.test_connection()
            except elevenlabs_music_service.ElevenLabsPaidPlanRequiredError:
                st.error(tr("ElevenLabs Paid Plan Required"))
            except elevenlabs_music_service.ElevenLabsMusicError as exc:
                logger.warning(f"ElevenLabs connection test failed: {exc}")
                st.error(tr("ElevenLabs Connection Test Failed").format(error=str(exc)))
            else:
                st.success(tr("ElevenLabs Connection Test Succeeded"))
    if params.bgm_type == "sonilo" and bgm_enabled and not sonilo_service.is_enabled():
        # 音量为 0 时任务层不会生成或混合 Sonilo 配乐，因此无需提示 Key；
        # 该判断与任务入口共用服务层规则，避免界面提示和实际执行条件分叉。
        st.warning(tr("Sonilo API Key Required"))
    elif (
        params.bgm_type == "elevenlabs"
        and bgm_enabled
        and not elevenlabs_music_service.is_enabled()
    ):
        st.warning(tr("ElevenLabs API Key Required"))
    st.session_state["last_rendered_bgm_type"] = params.bgm_type
    return uploaded_bgm_file


def _render_audio_settings(panel, params):
    """渲染音频设置并返回上传音频与当前配音模式。"""
    with panel:
        with st.container(border=True):
            st.write(tr("Audio Settings"))
            if config.bangai_credits.get("use_bang_voice_credits", False) or config.bangai_credits.get("use_bang_j2v_credits", False):
                st.info("⚡ **Bang API Credits Active** (Personal key bypassed)")

            # 配音方式是音频设置的一级状态，负责明确区分自动配音、用户上传和无配音。
            # 旧配置没有 voice_mode 时，根据原 tts_server 的无配音哨兵保持兼容。
            saved_tts_server = config.ui.get("tts_server", "azure-tts-v1")
            saved_voice_mode = config.ui.get("voice_mode")
            if saved_voice_mode not in {
                VOICE_MODE_TTS,
                VOICE_MODE_UPLOAD,
                VOICE_MODE_NONE,
            }:
                saved_voice_mode = (
                    VOICE_MODE_NONE
                    if saved_tts_server == voice.NO_VOICE_NAME
                    else VOICE_MODE_TTS
                )
            voice_mode_options = [VOICE_MODE_TTS, VOICE_MODE_UPLOAD, VOICE_MODE_NONE]
            voice_mode_labels = {
                VOICE_MODE_TTS: tr("Automatic Voiceover"),
                VOICE_MODE_UPLOAD: tr("Upload Voiceover"),
                VOICE_MODE_NONE: tr("No Voiceover"),
            }
            voice_mode = stable_segmented_control(
                tr("Voiceover Mode"),
                options=voice_mode_options,
                default_value=saved_voice_mode,
                key="voice_mode_control",
                format_func=lambda value: voice_mode_labels[value],
                width="stretch",
            )
            _set_runtime_config("ui", "voice_mode", voice_mode)
            tts_mode_enabled = voice_mode == VOICE_MODE_TTS

            # Provider 下拉只负责选择自动配音服务；无配音已经由上方模式控制，
            # 不再作为 TTS Provider 混入列表，避免两个入口表达同一状态。
            tts_servers = [
                ("azure-tts-v1", "Azure TTS V1 (Edge TTS)"),
                ("azure-tts-v2", "Azure TTS V2"),
                ("siliconflow", "SiliconFlow TTS"),
                ("gemini-tts", "Google Gemini TTS"),
                ("mimo-tts", "Xiaomi MiMo TTS"),
                ("minimax-tts", "MiniMax TTS"),
                ("json2video", "json2video (ElevenLabs Premium)"),
                ("elevenlabs", "ElevenLabs TTS"),
                ("chatterbox", "Chatterbox TTS"),
                ("kokoro", "Kokoro TTS"),
                ("fish_audio", "Fish Audio TTS"),
                ("voxcpm", "VoxCPM TTS"),
            ]

            tts_server_values = [server_value for server_value, _ in tts_servers]
            if saved_tts_server not in tts_server_values:
                saved_tts_server = "azure-tts-v1"

            if tts_mode_enabled:
                selected_tts_server = stable_selectbox(
                    tr("Voiceover Service"),
                    options=tts_server_values,
                    default_value=saved_tts_server,
                    key="tts_server_select",
                    format_func=lambda value: dict(
                        (v, label) for v, label in tts_servers
                    )[value],
                )
            else:
                # 非自动配音模式不渲染 TTS 控件，但保留上次选择，切回后可以继续使用。
                selected_tts_server = saved_tts_server

            _set_runtime_config("ui", "tts_server", selected_tts_server)

            # 服务说明紧跟 Provider 选择，先告诉用户需要准备什么，再进入音色和
            # 凭证配置。没有说明的 Provider 不渲染空提示块。
            if tts_mode_enabled:
                provider_tips = get_tts_provider_tips(selected_tts_server)
                if provider_tips:
                    st.info(provider_tips)

            # MiniMax 只复用下方通用“配音声音”选择器。Provider 配置函数负责
            # 刷新远端音色并返回友好文案，不再额外渲染 Voice ID 和音色下拉框。
            minimax_voices = []
            minimax_voice_labels = {}
            if tts_mode_enabled and selected_tts_server == "minimax-tts":
                minimax_voices, minimax_voice_labels = _render_minimax_tts_settings()

            # 根据选择的TTS服务器获取声音列表
            filtered_voices = []
            saved_voice_name = config.ui.get("voice_name", "")
            elevenlabs_api_key_rendered = False

            if not tts_mode_enabled:
                # 上传音频和无配音模式不加载远程音色，减少无意义的网络请求和界面噪音。
                filtered_voices = []
            elif selected_tts_server == "siliconflow":
                # 获取硅基流动的声音列表
                filtered_voices = voice.get_siliconflow_voices()
            elif selected_tts_server == "gemini-tts":
                # 获取Gemini TTS的声音列表
                filtered_voices = voice.get_gemini_voices()
            elif selected_tts_server == "mimo-tts":
                # 获取 Xiaomi MiMo TTS 的预置音色列表
                filtered_voices = voice.get_mimo_voices()
            elif selected_tts_server == "minimax-tts":
                filtered_voices = minimax_voices
            elif selected_tts_server == "elevenlabs":
                # 音色列表位于 Key 输入框之前渲染，必须先统一恢复重连状态并读取
                # 配置/环境变量，否则页面会用空 Key 加载并缓存空音色列表。
                saved_elevenlabs_api_key = _sync_elevenlabs_api_key_input()
                cache_key = f"elevenlabs_voices_{saved_elevenlabs_api_key}"
                if cache_key not in st.session_state:
                    st.session_state[cache_key] = voice.get_elevenlabs_voices(
                        saved_elevenlabs_api_key
                    )
                filtered_voices = st.session_state[cache_key]
            elif selected_tts_server == "chatterbox":
                # 自托管 Chatterbox 服务的预置音色（来自 [chatterbox] voices 配置）
                _sync_chatterbox_config_from_session_state()
                filtered_voices = voice.get_chatterbox_voices()
            elif selected_tts_server == "kokoro":
                # 自托管 Kokoro 服务的音色：[kokoro] voices 为空时从服务端 /audio/voices 读取
                _sync_kokoro_config_from_session_state()
                filtered_voices = _get_kokoro_voice_options(saved_voice_name)
            elif selected_tts_server == "fish_audio":
                filtered_voices = voice.get_fish_audio_voices()
            elif selected_tts_server == "voxcpm":
                filtered_voices = voice.get_voxcpm_voices()
            elif selected_tts_server == "json2video":
                j2v_lang_options = voice.get_json2video_languages()
                j2v_cat_options = voice.get_json2video_categories()
                filter_cols = st.columns(2)
                with filter_cols[0]:
                    selected_j2v_lang = stable_selectbox(
                        tr("Voice Language"),
                        options=j2v_lang_options,
                        default_value="All",
                        key="json2video_lang_filter",
                    )
                with filter_cols[1]:
                    selected_j2v_cat = stable_selectbox(
                        tr("Voice Category"),
                        options=j2v_cat_options,
                        default_value="All",
                        key="json2video_cat_filter",
                        format_func=lambda c: c.capitalize() if c != "All" else tr("All Categories"),
                    )
                filtered_voices = voice.get_json2video_voices(
                    filter_language=selected_j2v_lang,
                    filter_category=selected_j2v_cat,
                )
                if not filtered_voices:
                    filtered_voices = voice.get_json2video_voices(
                        filter_language=selected_j2v_lang,
                        filter_category="All",
                    )
                if not filtered_voices:
                    filtered_voices = voice.get_json2video_voices()
            else:
                # 获取Azure的声音列表
                all_voices = voice.get_all_azure_voices(filter_locals=None)

                # 根据选择的TTS服务器筛选声音
                for v in all_voices:
                    if selected_tts_server == "azure-tts-v2":
                        # V2版本的声音名称中包含"v2"
                        if "V2" in v:
                            filtered_voices.append(v)
                    else:
                        # V1版本的声音名称中不包含"v2"
                        if "V2" not in v:
                            filtered_voices.append(v)

            def _friendly(v):
                if voice.is_no_voice(v):
                    return tr("No Voice Selected")
                if voice.is_json2video_voice(v):
                    parts = v.split(":", 2)
                    return parts[2] if len(parts) >= 3 else v
                if voice.is_elevenlabs_voice(v):
                    parts = v.split(":", 2)
                    return parts[2] if len(parts) >= 3 else v
                if voice.is_chatterbox_voice(v) or voice.is_kokoro_voice(v):
                    name = v.split(":", 1)[1] if ":" in v else v
                    return name.replace("-Female", "").replace("-Male", "")
                if voice.is_minimax_voice(v):
                    return minimax_voice_labels.get(v, v.split(":", 1)[1])
                if voice.is_fish_audio_voice(v):
                    parts = v.split(":", 2)
                    display_name = parts[2] if len(parts) >= 3 else v
                    return (
                        display_name.replace("Female", tr("Female"))
                        .replace("Male", tr("Male"))
                    )
                if voice.is_voxcpm_voice(v):
                    return v.split(":", 1)[1] or DEFAULT_VOXCPM_VOICE
                return (
                    v.replace("Female", tr("Female"))
                    .replace("Male", tr("Male"))
                    .replace("Neural", "")
                )

            friendly_names = {v: _friendly(v) for v in filtered_voices}

            # Gemini 旧目录把推测的性别放在值里（例如 Charon-Male）。按基础
            # voice name 映射到新的官方风格值，升级后继续保留用户原来的音色。
            if (
                selected_tts_server == "gemini-tts"
                and saved_voice_name not in friendly_names
            ):
                saved_gemini_voice = voice.parse_gemini_voice_name(saved_voice_name)
                saved_voice_name = next(
                    (
                        candidate
                        for candidate in filtered_voices
                        if voice.parse_gemini_voice_name(candidate)
                        == saved_gemini_voice
                    ),
                    saved_voice_name,
                )

            saved_voice_name_index = 0

            # 检查保存的声音是否在当前筛选的声音列表中
            if saved_voice_name in friendly_names:
                saved_voice_name_index = list(friendly_names.keys()).index(
                    saved_voice_name
                )
            else:
                # 如果不在，则根据当前UI语言选择一个默认声音
                for i, v in enumerate(filtered_voices):
                    if v.lower().startswith(st.session_state["ui_language"].lower()):
                        saved_voice_name_index = i
                        break

            # 如果没有找到匹配的声音，使用第一个声音
            if saved_voice_name_index >= len(friendly_names) and friendly_names:
                saved_voice_name_index = 0

            # 确保有声音可选
            if tts_mode_enabled and friendly_names:
                voice_name = stable_selectbox(
                    tr("Voiceover Voice"),
                    options=list(friendly_names.keys()),
                    default_value=list(friendly_names.keys())[saved_voice_name_index],
                    key=f"speech_synthesis_select_{selected_tts_server}",
                    format_func=lambda value: friendly_names.get(
                        value,
                        str(value).removeprefix("minimax:"),
                    ),
                    # MiniMax 支持用户直接输入列表外的克隆或生成音色 ID；其它
                    # Provider 维持原选择器行为，不扩大本次修改的影响范围。
                    accept_new_options=selected_tts_server == "minimax-tts",
                )

                if selected_tts_server == "minimax-tts":
                    custom_voice_id = str(voice_name or "").strip()
                    if custom_voice_id and not voice.is_minimax_voice(custom_voice_id):
                        voice_name = f"minimax:{custom_voice_id}"
                    if voice.is_minimax_voice(voice_name):
                        _set_runtime_config(
                            "minimax_tts",
                            "voice_id",
                            voice_name.split(":", 1)[1],
                        )

                params.voice_name = voice_name
                if not voice.is_no_voice(voice_name):
                    # 占位 sentinel 仅用于非自动模式的禁用展示，不覆盖用户上一次
                    # 真正选择的音色，切回自动配音后可以恢复原设置。
                    _set_runtime_config("ui", "voice_name", voice_name)
            elif tts_mode_enabled:
                # 如果没有声音可选，显示提示信息
                st.warning(
                    tr(
                        "No voices available for the selected TTS server. Please select another server."
                    )
                )
                voice_name = ""
                params.voice_name = ""
                _set_runtime_config("ui", "voice_name", "")
            else:
                # 非自动配音模式不显示音色控件，只复用保存值维持参数结构稳定。
                voice_name = saved_voice_name or voice.NO_VOICE_NAME
                params.voice_name = voice_name

            # 当选择V2版本或者声音是V2声音时，显示服务区域和API key输入框
            if tts_mode_enabled and (
                selected_tts_server == "azure-tts-v2"
                or (voice_name and voice.is_azure_v2_voice(voice_name))
            ):
                saved_azure_speech_region = config.azure.get("speech_region", "")
                saved_azure_speech_key = config.azure.get("speech_key", "")
                azure_speech_region = st.text_input(
                    tr("Speech Region"),
                    value=saved_azure_speech_region,
                    key="azure_speech_region_input",
                )
                azure_speech_key = st.text_input(
                    tr("Speech Key"),
                    value=saved_azure_speech_key,
                    type="password",
                    key="azure_speech_key_input",
                )
                _set_runtime_config("azure", "speech_region", azure_speech_region)
                _set_runtime_config("azure", "speech_key", azure_speech_key)

            if tts_mode_enabled and selected_tts_server == "gemini-tts":
                # Gemini TTS 与 Gemini LLM 共用同一份密钥；在音频面板提供直接入口，
                # 用户无需先切换 LLM Provider 才能完成语音配置。
                gemini_tts_api_key = st.text_input(
                    tr("Gemini API Key"),
                    value=config.app.get("gemini_api_key", ""),
                    type="password",
                    key="gemini_tts_api_key_input",
                )
                _set_runtime_config("app", "gemini_api_key", gemini_tts_api_key)

            # 当选择硅基流动时，显示API key输入框和说明信息
            if tts_mode_enabled and (
                selected_tts_server == "siliconflow"
                or (voice_name and voice.is_siliconflow_voice(voice_name))
            ):
                saved_siliconflow_api_key = config.siliconflow.get("api_key", "")

                siliconflow_api_key = st.text_input(
                    tr("SiliconFlow API Key"),
                    value=saved_siliconflow_api_key,
                    type="password",
                    key="siliconflow_api_key_input",
                )

                _set_runtime_config("siliconflow", "api_key", siliconflow_api_key)

            # 当选择 Xiaomi MiMo TTS 时，复用 MiMo LLM provider 的 API Key。
            # 这样用户如果同时使用 MiMo 生成文案和语音，只需要维护一份密钥。
            if tts_mode_enabled and (
                selected_tts_server == "mimo-tts"
                or (voice_name and voice.is_mimo_voice(voice_name))
            ):
                saved_mimo_api_key = config.app.get("mimo_api_key", "")

                mimo_api_key = st.text_input(
                    tr("MiMo API Key"),
                    value=saved_mimo_api_key,
                    type="password",
                    key="mimo_tts_api_key_input",
                )

                _set_runtime_config("app", "mimo_api_key", mimo_api_key)

            # ElevenLabs API key section
            if tts_mode_enabled and (
                selected_tts_server == "elevenlabs"
                or (voice_name and voice.is_elevenlabs_voice(voice_name))
            ):
                _render_elevenlabs_api_key_input(
                    "ElevenLabs API Key",
                )
                elevenlabs_api_key_rendered = True

                _elevenlabs_models = [
                    "eleven_multilingual_v2",
                    "eleven_flash_v2_5",
                    "eleven_v3",
                ]
                saved_elevenlabs_model = config.elevenlabs.get(
                    "model_id", "eleven_multilingual_v2"
                )
                if saved_elevenlabs_model not in _elevenlabs_models:
                    saved_elevenlabs_model = "eleven_multilingual_v2"
                elevenlabs_model = stable_selectbox(
                    tr("ElevenLabs Model"),
                    options=_elevenlabs_models,
                    default_value=saved_elevenlabs_model,
                    key="elevenlabs_model_select",
                )
                _set_runtime_config("elevenlabs", "model_id", elevenlabs_model)

            # Fish Audio API settings section
            if tts_mode_enabled and (
                selected_tts_server == "fish_audio"
                or (voice_name and voice.is_fish_audio_voice(voice_name))
            ):
                saved_fish_api_key = (
                    config.fish_audio.get("api_key", "")
                    if hasattr(config, "fish_audio") and isinstance(config.fish_audio, dict)
                    else ""
                )
                fish_audio_api_key = st.text_input(
                    tr("Fish Audio API Key"),
                    value=saved_fish_api_key,
                    type="password",
                    key="fish_audio_api_key_input",
                )
                _set_runtime_config("fish_audio", "api_key", fish_audio_api_key)

                _fish_audio_models = [
                    "s2.1-pro-free",
                    "s2.1-pro",
                    "s2-pro",
                ]
                saved_fish_model = (
                    config.fish_audio.get("model", "s2.1-pro-free")
                    if hasattr(config, "fish_audio") and isinstance(config.fish_audio, dict)
                    else "s2.1-pro-free"
                )
                if saved_fish_model not in _fish_audio_models:
                    saved_fish_model = "s2.1-pro-free"
                fish_model = stable_selectbox(
                    tr("Fish Audio Model"),
                    options=_fish_audio_models,
                    default_value=saved_fish_model,
                    key="fish_audio_model_select",
                )
                _set_runtime_config("fish_audio", "model", fish_model)

            # ModelBest hosts VoxCPM behind its streaming Audio Speech API.
            # The fixed provider endpoint is still editable for compatible
            # gateways, while the user only has to supply an API key and a
            # speech_synthesis-capable model id for the standard platform.
            if tts_mode_enabled and (
                selected_tts_server == "voxcpm"
                or (voice_name and voice.is_voxcpm_voice(voice_name))
            ):
                _sync_voxcpm_api_key_input()
                voxcpm_api_key = st.text_input(
                    tr("VoxCPM API Key"),
                    type="password",
                    key="voxcpm_api_key_input",
                )
                _set_runtime_config("voxcpm", "api_key", voxcpm_api_key)

                voxcpm_model = st.text_input(
                    tr("VoxCPM Model ID"),
                    value=config.voxcpm.get("model_id", ""),
                    key="voxcpm_model_id_input",
                    placeholder=tr("VoxCPM Model ID Placeholder"),
                )
                _set_runtime_config("voxcpm", "model_id", voxcpm_model.strip())

                voxcpm_base_url = st.text_input(
                    tr("VoxCPM Base URL"),
                    value=config.voxcpm.get("base_url") or DEFAULT_VOXCPM_BASE_URL,
                    key="voxcpm_base_url_input",
                    placeholder=DEFAULT_VOXCPM_BASE_URL,
                )
                _set_runtime_config(
                    "voxcpm",
                    "base_url",
                    (voxcpm_base_url or DEFAULT_VOXCPM_BASE_URL).strip().rstrip("/"),
                )

                uploaded_reference_audio = st.file_uploader(
                    tr("VoxCPM Reference Audio"),
                    type=list(voice.VOXCPM_REFERENCE_AUDIO_FILE_TYPES),
                    key="voxcpm_reference_audio_uploader",
                    help=tr("VoxCPM Reference Audio Help"),
                )
                reference_audio = _sync_voxcpm_reference_audio(
                    uploaded_reference_audio
                )
                st.caption(tr("VoxCPM Reference Audio Notice"))
                reference_audio_error = st.session_state.get(
                    VOXCPM_REFERENCE_AUDIO_ERROR_SESSION_KEY
                )
                if reference_audio_error:
                    st.error(
                        tr("VoxCPM Reference Audio Invalid").format(
                            error=reference_audio_error
                        )
                    )

                if reference_audio:
                    high_fidelity_enabled = st.toggle(
                        tr("VoxCPM High Fidelity Delivery"),
                        key=VOXCPM_HIGH_FIDELITY_SESSION_KEY,
                        help=tr("VoxCPM High Fidelity Delivery Help"),
                    )
                    if high_fidelity_enabled:
                        use_separate_prompt_audio = st.toggle(
                            tr("VoxCPM Separate Prompt Audio"),
                            key=VOXCPM_SEPARATE_PROMPT_AUDIO_SESSION_KEY,
                            help=tr("VoxCPM Separate Prompt Audio Help"),
                        )
                        _sync_voxcpm_prompt_example_mode(use_separate_prompt_audio)
                        if use_separate_prompt_audio:
                            prompt_audio_file = st.file_uploader(
                                tr("VoxCPM Prompt Audio"),
                                type=list(voice.VOXCPM_REFERENCE_AUDIO_FILE_TYPES),
                                key="voxcpm_prompt_audio_uploader",
                                help=tr("VoxCPM Prompt Audio Help"),
                            )
                            _sync_voxcpm_prompt_audio(prompt_audio_file)
                        else:
                            _clear_voxcpm_separate_prompt_audio()
                        effective_prompt_audio = _get_voxcpm_effective_prompt_audio()
                        if st.button(
                            tr("Transcribe VoxCPM Prompt Audio"),
                            key="transcribe_voxcpm_prompt_audio_button",
                            icon=":material/transcribe:",
                            help=tr("Transcribe VoxCPM Prompt Audio Help"),
                            use_container_width=True,
                            disabled=not bool(effective_prompt_audio),
                        ):
                            try:
                                with st.spinner(tr("Transcribing VoxCPM Prompt Audio")):
                                    if effective_prompt_audio is not None:
                                        recognized_text = subtitle.transcribe_audio_bytes(
                                            effective_prompt_audio
                                        )
                                    else:
                                        recognized_text = ""
                            except Exception:
                                logger.exception(
                                    "failed to transcribe VoxCPM prompt audio"
                                )
                                recognized_text = ""
                            if recognized_text:
                                st.session_state[VOXCPM_PROMPT_TEXT_SESSION_KEY] = (
                                    recognized_text
                                )
                                st.toast(tr("VoxCPM Prompt Audio Transcribed"))
                            else:
                                st.error(tr("VoxCPM Prompt Audio Transcription Failed"))
                        st.text_area(
                            tr("VoxCPM Prompt Text"),
                            key=VOXCPM_PROMPT_TEXT_SESSION_KEY,
                            help=tr("VoxCPM Prompt Text Help"),
                            height=100,
                        )
                        st.caption(tr("VoxCPM Prompt Transcript Review"))
                        prompt_error = _get_voxcpm_prompt_validation_error()
                        if prompt_error:
                            st.error(
                                tr("VoxCPM Prompt Invalid").format(
                                    error=prompt_error
                                )
                            )
                    else:
                        _clear_voxcpm_prompt_state()

            # Chatterbox API settings section (self-hosted, OpenAI-compatible)
            if tts_mode_enabled and (
                selected_tts_server == "chatterbox"
                or (voice_name and voice.is_chatterbox_voice(voice_name))
            ):
                chatterbox_base_url = st.text_input(
                    tr("Chatterbox Base URL"),
                    value=config.chatterbox.get("base_url")
                    or DEFAULT_CHATTERBOX_BASE_URL,
                    key="chatterbox_base_url_input",
                    placeholder=tr("Chatterbox Base URL Placeholder"),
                )
                _set_runtime_config(
                    "chatterbox", "base_url", (chatterbox_base_url or "").strip()
                )

                chatterbox_api_key = st.text_input(
                    tr("Chatterbox API Key"),
                    value=config.chatterbox.get("api_key", ""),
                    type="password",
                    key="chatterbox_api_key_input",
                )
                _set_runtime_config("chatterbox", "api_key", chatterbox_api_key)

                chatterbox_model = st.text_input(
                    tr("Chatterbox Model"),
                    value=config.chatterbox.get("model_id") or DEFAULT_CHATTERBOX_MODEL,
                    key="chatterbox_model_input",
                )
                _set_runtime_config(
                    "chatterbox",
                    "model_id",
                    (chatterbox_model or DEFAULT_CHATTERBOX_MODEL).strip(),
                )

                _saved_chatterbox_voices = (
                    _parse_chatterbox_voices(config.chatterbox.get("voices"))
                    or DEFAULT_CHATTERBOX_VOICES
                )
                if isinstance(_saved_chatterbox_voices, list):
                    _saved_chatterbox_voices = ", ".join(_saved_chatterbox_voices)
                chatterbox_voices = st.text_input(
                    tr("Chatterbox Voices"),
                    value=str(_saved_chatterbox_voices or ""),
                    key="chatterbox_voices_input",
                    placeholder=tr("Chatterbox Voices Placeholder"),
                )
                _set_runtime_config(
                    "chatterbox",
                    "voices",
                    _parse_chatterbox_voices(chatterbox_voices),
                )

            # Kokoro API settings section (self-hosted, OpenAI-compatible; voices listed from the server when left empty)
            if tts_mode_enabled and (
                selected_tts_server == "kokoro"
                or (voice_name and voice.is_kokoro_voice(voice_name))
            ):
                kokoro_base_url = st.text_input(
                    tr("Kokoro Base URL"),
                    value=config.kokoro.get("base_url")
                    or DEFAULT_KOKORO_BASE_URL,
                    key="kokoro_base_url_input",
                    placeholder=tr("Kokoro Base URL Placeholder"),
                )
                _set_runtime_config(
                    "kokoro", "base_url", (kokoro_base_url or "").strip()
                )

                kokoro_api_key = st.text_input(
                    tr("Kokoro API Key"),
                    value=config.kokoro.get("api_key", ""),
                    type="password",
                    key="kokoro_api_key_input",
                )
                _set_runtime_config("kokoro", "api_key", kokoro_api_key)

                kokoro_model = st.text_input(
                    tr("Kokoro Model"),
                    value=config.kokoro.get("model_id") or DEFAULT_KOKORO_MODEL,
                    key="kokoro_model_input",
                )
                _set_runtime_config(
                    "kokoro",
                    "model_id",
                    (kokoro_model or DEFAULT_KOKORO_MODEL).strip(),
                )

                _saved_kokoro_voices = (
                    _parse_chatterbox_voices(config.kokoro.get("voices"))
                    or DEFAULT_KOKORO_VOICES
                )
                if isinstance(_saved_kokoro_voices, list):
                    _saved_kokoro_voices = ", ".join(_saved_kokoro_voices)
                kokoro_voices = st.text_input(
                    tr("Kokoro Voices"),
                    value=str(_saved_kokoro_voices or ""),
                    key="kokoro_voices_input",
                    placeholder=tr("Kokoro Voices Placeholder"),
                )
                _set_runtime_config(
                    "kokoro",
                    "voices",
                    _parse_chatterbox_voices(kokoro_voices),
                )

            # json2video (ElevenLabs Premium) settings section
            if tts_mode_enabled and (
                selected_tts_server == "json2video"
                or (voice_name and voice.is_json2video_voice(voice_name))
            ):
                saved_json2video_api_key = _sync_json2video_api_key_input("json2video_api_key_input")
                key_col1, key_col2 = st.columns([0.84, 0.16], gap="small", vertical_alignment="bottom")
                with key_col1:
                    json2video_api_key = st.text_input(
                        tr("json2video API Key"),
                        type="password",
                        key="json2video_api_key_input",
                        help="Your json2video API Key (from json2video.com dashboard). Stored permanently in Settings.",
                    )
                    entered_main_j2v = json2video_api_key.strip()
                    if entered_main_j2v and (entered_main_j2v.startswith("5RBJDXZf") or entered_main_j2v.startswith("qGkUqZ4r")):
                        entered_main_j2v = ""
                        st.session_state["json2video_api_key_input"] = ""

                    current_j2v_key = str(config.json2video.get("api_key", "") or "").strip()
                    if entered_main_j2v != current_j2v_key:
                        new_key = entered_main_j2v
                        _set_runtime_config("json2video", "api_key", new_key)
                        _save_runtime_config()
                        st.session_state["settings_json2video_api_key_input"] = new_key
                        saved_json2video_api_key = new_key
                    else:
                        saved_json2video_api_key = current_j2v_key
                with key_col2:
                    st.button(
                        "⚙️",
                        key="open_voice_settings_btn",
                        help=tr("Voice & Audio API Tab"),
                        on_click=_open_voice_settings_dialog,
                    )

                if saved_json2video_api_key:
                    st.caption(":green[✓ API Key saved & active]")
                else:
                    st.caption("Tip: Enter your key above, or save it permanently in **Settings -> Voice & Audio APIs** so you never have to re-enter it.")

                split_col, cc_col = st.columns(2)
                with split_col:
                    saved_split_long = config.json2video.get("split_long_audio", True)
                    split_long_audio = st.checkbox(
                        tr("Auto Multi-Chunk Splitter (>60s for 2m, 5m, 10m+ Audio)"),
                        value=saved_split_long,
                        key="json2video_split_long_input",
                        help="ElevenLabs limits audio to 60s per render. When enabled, long scripts (60s, 2m, 5m, 10m+) are automatically split into ~45-50s consecutive parts and seamlessly stitched. (Optional for <=60s videos)",
                    )
                    if split_long_audio != saved_split_long:
                        _set_runtime_config("json2video", "split_long_audio", split_long_audio)
                        _save_runtime_config()

                with cc_col:
                    saved_use_cc = config.json2video.get("use_cloudconvert", False)
                    use_cloudconvert = st.checkbox(
                        tr("Use CloudConvert Service (.mp4 to .mp3)"),
                        value=saved_use_cc,
                        key="json2video_use_cloudconvert_input",
                        help="Convert json2video rendered voice from .mp4 to pure .mp3 using CloudConvert sync job API. If disabled or omitted, local FFmpeg is used automatically. (Optional)",
                    )
                    if use_cloudconvert != saved_use_cc:
                        _set_runtime_config("json2video", "use_cloudconvert", use_cloudconvert)
                        _save_runtime_config()

                if use_cloudconvert:
                    saved_cc_api_key = config.json2video.get("cloudconvert_api_key", "")
                    cloudconvert_api_key = st.text_input(
                        tr("CloudConvert API Key"),
                        value=saved_cc_api_key,
                        type="password",
                        key="json2video_cloudconvert_api_key_input",
                        help="Your CloudConvert API Key (for converting MP4 voiceover to MP3)",
                    )
                    if cloudconvert_api_key.strip() != saved_cc_api_key:
                        _set_runtime_config("json2video", "cloudconvert_api_key", cloudconvert_api_key.strip())
                        _save_runtime_config()

            # 三种模式只渲染当前任务真正需要的控件。自动配音可调音量和语速；
            # 上传音频只需要文件和音量；无配音不再展示无效设置。
            params.voice_name = (
                voice.NO_VOICE_NAME if voice_mode == VOICE_MODE_NONE else voice_name
            )
            params.voice_volume = 1.0
            params.voice_rate = 1.0
            uploaded_audio_file = None
            voice_volume_options = [0.6, 0.8, 1.0, 1.2, 1.5, 2.0, 3.0, 4.0, 5.0]
            voice_rate_options = [0.8, 0.9, 1.0, 1.1, 1.2, 1.3, 1.5, 1.8, 2.0]

            if tts_mode_enabled:
                voice_control_cols = st.columns(2)
                with voice_control_cols[0]:
                    params.voice_volume = stable_selectbox(
                        tr("Voiceover Volume"),
                        options=voice_volume_options,
                        default_value=_saved_ui_choice(
                            "voice_volume", voice_volume_options, 1.0
                        ),
                        key="voice_volume_select",
                        format_func=lambda value: f"{int(value * 100)}%",
                        help=tr("Voiceover Volume Help"),
                    )

                with voice_control_cols[1]:
                    is_voxcpm = bool(
                        selected_tts_server == "voxcpm"
                        or (voice_name and voice.is_voxcpm_voice(voice_name))
                    )
                    params.voice_rate = stable_selectbox(
                        tr("Voiceover Speed"),
                        options=voice_rate_options,
                        default_value=_saved_ui_choice(
                            "voice_rate", voice_rate_options, 1.0
                        ),
                        key="voice_rate_select",
                        format_func=lambda value: f"{value:.1f}×",
                        help=(
                            tr("VoxCPM Speed Not Supported")
                            if is_voxcpm
                            else tr("Voiceover Speed Help")
                        ),
                        disabled=is_voxcpm,
                    )
                _set_runtime_config("ui", "voice_volume", params.voice_volume)
                _set_runtime_config("ui", "voice_rate", params.voice_rate)

                # 试听必须位于音量和语速控件之后，确保调用使用当前控件值。
                _render_voice_preview(
                    params,
                    friendly_names,
                    selected_tts_server,
                    voice_name,
                )
            elif voice_mode == VOICE_MODE_UPLOAD:
                custom_audio_file_types = sorted(
                    extension.removeprefix(".") for extension in CUSTOM_AUDIO_EXTENSIONS
                )
                uploaded_audio_file = st.file_uploader(
                    tr("Upload Voiceover File"),
                    type=custom_audio_file_types
                    + [file_type.upper() for file_type in custom_audio_file_types],
                    accept_multiple_files=False,
                    key="custom_audio_file_uploader",
                    help=tr("Upload Voiceover File Help"),
                )
                params.voice_volume = stable_selectbox(
                    tr("Voiceover Volume"),
                    options=voice_volume_options,
                    default_value=_saved_ui_choice(
                        "voice_volume", voice_volume_options, 1.0
                    ),
                    key="voice_volume_select",
                    format_func=lambda value: f"{int(value * 100)}%",
                    help=tr("Voiceover Volume Help"),
                )
                _set_runtime_config("ui", "voice_volume", params.voice_volume)
                if uploaded_audio_file:
                    st.audio(uploaded_audio_file, format="audio/mp3")
                    st.info(
                        tr(
                            "Custom audio will be used directly. TTS synthesis will be skipped for this task."
                        )
                    )
            uploaded_bgm_file = _render_background_music_settings(
                params,
                elevenlabs_api_key_rendered=elevenlabs_api_key_rendered,
            )
    return uploaded_audio_file, uploaded_bgm_file, voice_mode


def _render_subtitle_settings(panel, params):
    """渲染字幕设置并更新生成参数。"""
    with panel:
        with st.container(border=True):
            st.write(tr("Subtitle Settings"))
            st.session_state.setdefault(
                "subtitle_enabled_checkbox",
                _saved_ui_bool(
                    "subtitle_enabled",
                    DEFAULT_SUBTITLE_SETTINGS["subtitle_enabled"],
                ),
            )
            params.subtitle_enabled = st.checkbox(
                tr("Enable Subtitles"),
                key="subtitle_enabled_checkbox",
            )
            _set_runtime_config("ui", "subtitle_enabled", params.subtitle_enabled)
            subtitle_settings_disabled = not params.subtitle_enabled
            font_names = get_all_fonts()
            saved_font_name = config.ui.get(
                "font_name", DEFAULT_SUBTITLE_SETTINGS["font_name"]
            )
            saved_font_name_index = 0
            if saved_font_name in font_names:
                saved_font_name_index = font_names.index(saved_font_name)
            params.font_name = stable_selectbox(
                tr("Font"),
                options=font_names,
                default_value=font_names[saved_font_name_index] if font_names else "",
                key="font_name_select",
                disabled=subtitle_settings_disabled,
            )
            _set_runtime_config("ui", "font_name", params.font_name)

            subtitle_positions = [
                (tr("Top"), "top"),
                (tr("Center"), "center"),
                (tr("Bottom"), "bottom"),
                (tr("2/3 from Bottom"), "two_thirds_bottom"),
                (tr("Custom"), "custom"),
            ]
            saved_subtitle_position = config.ui.get(
                "subtitle_position", DEFAULT_SUBTITLE_SETTINGS["subtitle_position"]
            )
            saved_position_index = 2
            for i, (_, pos_value) in enumerate(subtitle_positions):
                if pos_value == saved_subtitle_position:
                    saved_position_index = i
                    break
            selected_subtitle_position = stable_selectbox(
                tr("Position"),
                options=[value for _, value in subtitle_positions],
                default_value=subtitle_positions[saved_position_index][1],
                key="subtitle_position_select",
                format_func=lambda value: dict(
                    (v, label) for label, v in subtitle_positions
                ).get(value, value),
                disabled=subtitle_settings_disabled,
            )
            params.subtitle_position = selected_subtitle_position
            _set_runtime_config("ui", "subtitle_position", params.subtitle_position)

            # Subtitle Display Mode (Sentence vs Single Word)
            subtitle_display_modes = [
                (tr("Sentence by Sentence"), "sentence"),
                (tr("Single Word (Word by Word)"), "word_by_word"),
            ]
            saved_display_mode = config.ui.get(
                "subtitle_display_mode",
                DEFAULT_SUBTITLE_SETTINGS["subtitle_display_mode"],
            )
            saved_mode_idx = 0
            for i, (_, mode_val) in enumerate(subtitle_display_modes):
                if mode_val == saved_display_mode:
                    saved_mode_idx = i
                    break
            selected_display_mode = stable_selectbox(
                tr("Display Mode"),
                options=[val for _, val in subtitle_display_modes],
                default_value=subtitle_display_modes[saved_mode_idx][1],
                key="subtitle_display_mode_select",
                format_func=lambda value: dict(
                    (v, label) for label, v in subtitle_display_modes
                ).get(value, value),
                help=tr("Word-by-word Timing Help"),
                disabled=subtitle_settings_disabled,
            )
            params.subtitle_display_mode = selected_display_mode
            _set_runtime_config(
                "ui", "subtitle_display_mode", params.subtitle_display_mode
            )

            # Subtitle Animation (None vs Pop Spring)
            subtitle_animations = [
                (tr("None (Animation)"), "none"),
                (tr("Pop Up (Spring)"), "pop_spring"),
            ]
            saved_anim = config.ui.get(
                "subtitle_animation",
                DEFAULT_SUBTITLE_SETTINGS["subtitle_animation"],
            )
            saved_anim_idx = 0
            for i, (_, anim_val) in enumerate(subtitle_animations):
                if anim_val == saved_anim:
                    saved_anim_idx = i
                    break
            selected_anim = stable_selectbox(
                tr("Subtitle Animation"),
                options=[val for _, val in subtitle_animations],
                default_value=subtitle_animations[saved_anim_idx][1],
                key="subtitle_animation_select",
                format_func=lambda value: dict(
                    (v, label) for label, v in subtitle_animations
                ).get(value, value),
                disabled=subtitle_settings_disabled,
            )
            params.subtitle_animation = selected_anim
            _set_runtime_config(
                "ui", "subtitle_animation", params.subtitle_animation
            )

            if params.subtitle_position == "custom":
                saved_custom_position = config.ui.get(
                    "custom_position", DEFAULT_SUBTITLE_SETTINGS["custom_position"]
                )
                st.session_state.setdefault(
                    "custom_position_input", str(saved_custom_position)
                )
                custom_position = st.text_input(
                    tr("Custom Position (% from top)"),
                    key="custom_position_input",
                    disabled=subtitle_settings_disabled,
                )
                try:
                    params.custom_position = float(custom_position)
                    if params.custom_position < 0 or params.custom_position > 100:
                        st.error(tr("Please enter a value between 0 and 100"))
                    else:
                        _set_runtime_config(
                            "ui", "custom_position", params.custom_position
                        )
                except ValueError:
                    st.error(tr("Please enter a valid number"))

            # 非中文语言的颜色标签通常比中文更长。为颜色选择器保留适当宽度，
            # 避免标签换行，同时仍给字号滑块保留足够的可操作空间。
            font_cols = st.columns([0.42, 0.58])
            with font_cols[0]:
                saved_text_fore_color = config.ui.get(
                    "text_fore_color", DEFAULT_SUBTITLE_SETTINGS["text_fore_color"]
                )
                st.session_state.setdefault("font_color_picker", saved_text_fore_color)
                params.text_fore_color = st.color_picker(
                    tr("Font Color"),
                    key="font_color_picker",
                    disabled=subtitle_settings_disabled,
                )
                _set_runtime_config("ui", "text_fore_color", params.text_fore_color)

            with font_cols[1]:
                saved_font_size = config.ui.get(
                    "font_size", DEFAULT_SUBTITLE_SETTINGS["font_size"]
                )
                st.session_state.setdefault("font_size_slider", saved_font_size)
                params.font_size = st.slider(
                    tr("Font Size"),
                    30,
                    100,
                    key="font_size_slider",
                    disabled=subtitle_settings_disabled,
                )
                _set_runtime_config("ui", "font_size", params.font_size)

            stroke_cols = st.columns([0.42, 0.58])
            with stroke_cols[0]:
                st.session_state.setdefault(
                    "stroke_color_picker",
                    _saved_ui_color(
                        "stroke_color", DEFAULT_SUBTITLE_SETTINGS["stroke_color"]
                    ),
                )
                params.stroke_color = st.color_picker(
                    tr("Stroke Color"),
                    key="stroke_color_picker",
                    disabled=subtitle_settings_disabled,
                )
                _set_runtime_config("ui", "stroke_color", params.stroke_color)
            with stroke_cols[1]:
                st.session_state.setdefault(
                    "stroke_width_slider",
                    _saved_ui_number(
                        "stroke_width",
                        DEFAULT_SUBTITLE_SETTINGS["stroke_width"],
                        0.0,
                        10.0,
                    ),
                )
                params.stroke_width = st.slider(
                    tr("Stroke Width"),
                    0.0,
                    10.0,
                    key="stroke_width_slider",
                    disabled=subtitle_settings_disabled,
                )
                _set_runtime_config("ui", "stroke_width", params.stroke_width)

            # 背景开关的本地化名称普遍比颜色标签更长，因此让开关占据略多空间。
            subtitle_bg_cols = st.columns([0.55, 0.45])
            saved_subtitle_background_enabled = config.ui.get(
                "subtitle_background_enabled",
                DEFAULT_SUBTITLE_SETTINGS["subtitle_background_enabled"],
            )
            st.session_state.setdefault(
                "subtitle_background_enabled_checkbox",
                saved_subtitle_background_enabled,
            )
            with subtitle_bg_cols[0]:
                subtitle_background_enabled = st.checkbox(
                    tr("Enable Subtitle Background"),
                    key="subtitle_background_enabled_checkbox",
                    disabled=subtitle_settings_disabled,
                )
            _set_runtime_config(
                "ui",
                "subtitle_background_enabled",
                subtitle_background_enabled,
            )

            # 背景颜色和圆角样式都从属于字幕背景开关。子控件始终保留在页面中，
            # 父开关关闭时统一禁用，避免一个控件消失而另一个控件禁用造成布局跳动。
            # 颜色值仍保存在 UI 配置中，重新启用背景后可以恢复用户之前的选择；
            # 传给生成服务的参数则设为 False，确保关闭状态不会实际渲染背景。
            saved_subtitle_background_color = config.ui.get(
                "subtitle_background_color",
                DEFAULT_SUBTITLE_SETTINGS["subtitle_background_color"],
            )
            st.session_state.setdefault(
                "subtitle_background_color_picker",
                saved_subtitle_background_color,
            )
            with subtitle_bg_cols[1]:
                selected_subtitle_background_color = st.color_picker(
                    tr("Subtitle Background Color"),
                    key="subtitle_background_color_picker",
                    disabled=subtitle_settings_disabled
                    or not subtitle_background_enabled,
                )
            _set_runtime_config(
                "ui",
                "subtitle_background_color",
                selected_subtitle_background_color,
            )
            params.text_background_color = (
                selected_subtitle_background_color
                if subtitle_background_enabled
                else False
            )

            saved_rounded_subtitle_background = config.ui.get(
                "rounded_subtitle_background",
                DEFAULT_SUBTITLE_SETTINGS["rounded_subtitle_background"],
            )
            # 背景关闭时，圆角背景没有可渲染的底色。这里禁用控件但保留原配置，
            # 用户下次重新开启字幕背景后，可以继续使用之前保存的圆角偏好。
            rounded_background_disabled = (
                subtitle_settings_disabled or not subtitle_background_enabled
            )
            st.session_state.setdefault(
                "rounded_subtitle_background_checkbox",
                saved_rounded_subtitle_background,
            )
            selected_rounded_subtitle_background = st.checkbox(
                tr("Rounded Subtitle Background"),
                help=tr("Rounded Subtitle Background Help"),
                disabled=rounded_background_disabled,
                key="rounded_subtitle_background_checkbox",
            )
            params.rounded_subtitle_background = (
                selected_rounded_subtitle_background
                if subtitle_background_enabled
                else False
            )
            if not subtitle_settings_disabled and subtitle_background_enabled:
                _set_runtime_config(
                    "ui",
                    "rounded_subtitle_background",
                    selected_rounded_subtitle_background,
                )

            if video.subtitle_colors_are_indistinguishable(params):
                # 同色配置仍然是合法的用户选择，因此只在字幕设置区域就近提示，
                # 不阻止生成。用户可以根据实际视觉需求决定是否继续。
                st.warning(tr("Subtitle Colors Are Indistinguishable"))

            subtitle_preview_text = params.video_script or params.video_subject
            selected_font_path = os.path.join(font_dir, params.font_name)
            if (
                params.subtitle_enabled
                and subtitle_preview_text
                and not video.subtitle_font_supports_text(
                    selected_font_path, subtitle_preview_text
                )
            ):
                st.warning(tr("Subtitle Font Does Not Support Text"))

            if st.button(
                tr("Restore Default Subtitle Settings"),
                key="restore_default_subtitle_settings",
                icon=":material/restart_alt:",
                on_click=reset_subtitle_settings,
                use_container_width=True,
            ):
                st.toast(tr("Default Subtitle Settings Restored"))


def _render_generation_controls(
    params, uploaded_files, uploaded_audio_file, uploaded_bgm_file, voice_mode
):
    """
    校验生成依赖、提交任务，并渲染日志与成片结果。

    返回本次页面执行是否成功提交了新任务。提交前已经请求非阻塞保存，调用方
    据此跳过页面末尾的重复请求。主脚本必须及时结束，定时 Fragment 才能持续
    刷新进度和任务日志。
    """
    restore_upload_requirements = st.session_state.get(
        "task_restore_upload_requirements", {}
    )
    has_local_materials = bool(
        uploaded_files or st.session_state.get("local_video_materials", [])
    )
    has_custom_audio = bool(uploaded_audio_file)
    unmet_restore_requirements = _get_unmet_restore_upload_requirements(
        restore_upload_requirements,
        video_source=params.video_source,
        voice_name=params.voice_name or "",
        has_local_materials=has_local_materials,
        has_custom_audio=has_custom_audio,
        voice_mode=voice_mode,
    )
    if "local_materials" in unmet_restore_requirements:
        st.warning(tr("Task Restore Local Materials Warning"))
    if "custom_audio" in unmet_restore_requirements:
        st.warning(tr("Task Restore Custom Audio Warning"))
    if restore_upload_requirements and not unmet_restore_requirements:
        # 用户已重新上传文件，或主动切换了素材来源/音色。此时历史任务的上传依赖
        # 已经得到明确处理，清除标记，避免后续普通生成继续显示旧提示。
        st.session_state.pop("task_restore_upload_requirements", None)

    _render_settings_transfer(params)

    start_button = st.button(
        tr("Generate Video"),
        use_container_width=True,
        type="primary",
        key="generate_video_button",
        on_click=_prepare_generation_task,
    )
    render_onboarding_tour()
    if start_button:
        _save_runtime_config()
        task_id = st.session_state.get("pending_generation_task_id") or str(uuid4())
        _add_active_generation_task(
            task_id,
            subject=params.video_subject or params.video_script or task_id,
        )
        if not params.video_subject and not params.video_script:
            _remove_active_generation_task(task_id)
            st.error(tr("Video Script and Subject Cannot Both Be Empty"))
            st.stop()

        voxcpm_reference_audio = None
        voxcpm_prompt_audio = None
        voxcpm_prompt_text = ""
        if voice.is_voxcpm_voice(params.voice_name or ""):
            reference_audio_error = st.session_state.get(
                VOXCPM_REFERENCE_AUDIO_ERROR_SESSION_KEY
            )
            if reference_audio_error:
                _remove_active_generation_task(task_id)
                st.error(
                    tr("VoxCPM Reference Audio Invalid").format(
                        error=reference_audio_error
                    )
                )
                st.stop()
            voxcpm_reference_audio = _get_voxcpm_reference_audio()
            prompt_validation_error = _get_voxcpm_prompt_validation_error()
            if prompt_validation_error:
                _remove_active_generation_task(task_id)
                st.error(
                    tr("VoxCPM Prompt Invalid").format(
                        error=prompt_validation_error
                    )
                )
                st.stop()
            voxcpm_prompt_audio = _get_voxcpm_effective_prompt_audio()
            voxcpm_prompt_text = _get_voxcpm_prompt_text()

        if params.video_source not in [
            "pexels",
            "pixabay",
            "coverr",
            "wavespeed",
            "volcengine_seedance",
            "ofox",
            "metaso_minimax",
            "muapi",
            "loomloom",
            "openai_image",
            "local",
        ]:
            _remove_active_generation_task(task_id)
            st.error(tr("Please Select a Valid Video Source"))
            st.stop()

        # Ensure KeyRotator is fresh and runtime config is populated from Bang API Credits pools
        from app.services.key_rotator import key_rotator
        key_rotator.ensure_fresh_keys(15.0)
        key_rotator.sync_to_runtime_config()
        use_bang_material = bool(config.bangai_credits.get("use_bang_material_credits", False))
        use_bang_voice = bool(config.bangai_credits.get("use_bang_voice_credits", False))
        use_bang_j2v = bool(config.bangai_credits.get("use_bang_j2v_credits", False))

        if params.video_source == "pexels":
            has_user_key = bool(config.app.get("pexels_api_keys", ""))
            has_env_key = bool(os.getenv("PEXELS_API_KEY", "").strip() or os.getenv("PEXELS_API_KEYS", "").strip())
            has_rot_key = key_rotator.has_keys("pexels") or bool(key_rotator.get_key("stock_footage", provider="pexels")[0])
            if not (has_user_key or has_env_key or (use_bang_material and has_rot_key)):
                _remove_active_generation_task(task_id)
                st.error(tr("Please Enter the Pexels API Key"))
                st.stop()

        if params.video_source == "pixabay":
            has_user_key = bool(config.app.get("pixabay_api_keys", ""))
            has_env_key = bool(os.getenv("PIXABAY_API_KEY", "").strip() or os.getenv("PIXABAY_API_KEYS", "").strip())
            has_rot_key = key_rotator.has_keys("pixabay") or bool(key_rotator.get_key("stock_footage", provider="pixabay")[0])
            if not (has_user_key or has_env_key or (use_bang_material and has_rot_key)):
                _remove_active_generation_task(task_id)
                st.error(tr("Please Enter the Pixabay API Key"))
                st.stop()

        if params.video_source == "coverr":
            has_user_key = bool(config.app.get("coverr_api_keys", ""))
            has_env_key = bool(os.getenv("COVERR_API_KEY", "").strip() or os.getenv("COVERR_API_KEYS", "").strip())
            has_rot_key = key_rotator.has_keys("coverr") or bool(key_rotator.get_key("stock_footage", provider="coverr")[0])
            if not (has_user_key or has_env_key or (use_bang_material and has_rot_key)):
                _remove_active_generation_task(task_id)
                st.error(tr("Please Enter the Coverr API Key"))
                st.stop()

        if params.video_source == "wavespeed" and not config.app.get(
            "wavespeed_api_keys", ""
        ):
            _remove_active_generation_task(task_id)
            st.error(tr("Please Enter the WaveSpeed API Key"))
            st.stop()

        if params.video_source == "wavespeed" and not st.session_state.get(
            "wavespeed_confirm_charge", False
        ):
            _remove_active_generation_task(task_id)
            st.error(tr("Confirm WaveSpeed Charge Required"))
            st.stop()

        if params.video_source == "volcengine_seedance" and not (
            volcengine_seedance.is_enabled(
                config.snapshot_config_with_pending(config.app)
            )
        ):
            _remove_active_generation_task(task_id)
            st.error(tr("Please Enter the Volcano Engine Ark API Key"))
            st.stop()

        if params.video_source == "volcengine_seedance" and not st.session_state.get(
            "volcengine_seedance_confirm_charge", False
        ):
            _remove_active_generation_task(task_id)
            st.error(tr("Confirm Volcano Engine Seedance Charge Required"))
            st.stop()

        if params.video_source == "ofox" and not (
            ofox.is_enabled(config.snapshot_config_with_pending(config.app))
        ):
            _remove_active_generation_task(task_id)
            st.error(tr("Please Enter the OFox API Key"))
            st.stop()

        if params.video_source == "ofox" and not st.session_state.get(
            "ofox_confirm_charge", False
        ):
            _remove_active_generation_task(task_id)
            st.error(tr("Confirm OFox Charge Required"))
            st.stop()

        if params.video_source == "metaso_minimax" and not (
            metaso_minimax.is_enabled(
                config.snapshot_config_with_pending(config.app)
            )
        ):
            _remove_active_generation_task(task_id)
            st.error(tr("Please Enter the Metaso MiniMax API Key"))
            st.stop()

        if params.video_source == "metaso_minimax" and not st.session_state.get(
            "metaso_minimax_confirm_charge", False
        ):
            _remove_active_generation_task(task_id)
            st.error(tr("Confirm Metaso MiniMax Charge Required"))
            st.stop()

        if params.video_source == "muapi" and not (
            muapi.is_enabled(config.snapshot_config_with_pending(config.app))
        ):
            _remove_active_generation_task(task_id)
            st.error(tr("Please Enter the MuAPI API Key"))
            st.stop()

        if params.video_source == "muapi" and not st.session_state.get(
            "muapi_confirm_charge", False
        ):
            _remove_active_generation_task(task_id)
            st.error(tr("Confirm MuAPI Charge Required"))
            st.stop()

        if params.video_source == "openai_image" and not material.is_openai_image_enabled(
            config.snapshot_config_with_pending(config.app)
        ):
            _remove_active_generation_task(task_id)
            st.error(tr("Please Configure the OpenAI Image Source"))
            st.stop()

        loomloom_video_request = None
        if params.video_source == "loomloom":
            current_batch, current_signature = _current_loomloom_video_quote_context(
                params
            )
            quoted_batch = st.session_state.get("loomloom_video_batch")
            quote_result = st.session_state.get("loomloom_video_quote")
            quote_is_current = bool(
                current_batch is not None
                and isinstance(quoted_batch, loomloom.LoomLoomVideoBatch)
                and quote_result is not None
                and st.session_state.get("loomloom_video_input_signature")
                == current_signature
            )
            if not quote_is_current or current_batch is None or quote_result is None:
                _remove_active_generation_task(task_id)
                st.error(tr("AI Video Quote Required"))
                st.stop()
            if not st.session_state.get("loomloom_video_confirm_charge", False):
                _remove_active_generation_task(task_id)
                st.error(tr("Confirm AI Video Charge Required"))
                st.stop()
            try:
                video_backend = _create_loomloom_video_backend()
                loomloom_video_request = loomloom.LoomLoomConfirmedVideoRequest(
                    settings=video_backend.settings,
                    batch=current_batch,
                    listing_version_id=quote_result.listing_version_id,
                    client_request_id=st.session_state[
                        "loomloom_video_client_request_id"
                    ],
                )
                loomloom_video_request.validate()
            except (loomloom.LoomLoomError, ValueError) as exc:
                _remove_active_generation_task(task_id)
                st.error(str(exc))
                st.stop()

        if (
            params.bgm_type == "sonilo"
            and bgm_service.should_use_bgm(params.bgm_type, params.bgm_volume)
            and not sonilo_service.is_enabled()
        ):
            _remove_active_generation_task(task_id)
            st.error(tr("Sonilo API Key Required"))
            st.stop()

        if (
            params.bgm_type == "elevenlabs"
            and bgm_service.should_use_bgm(params.bgm_type, params.bgm_volume)
        ):
            has_user_el = bool(elevenlabs_music_service.is_enabled())
            has_rot_el = key_rotator.has_keys("elevenlabs") or bool(key_rotator.get_key("voice_tts", provider="elevenlabs")[0])
            if not (has_user_el or (use_bang_voice and has_rot_el)):
                _remove_active_generation_task(task_id)
                st.error(tr("ElevenLabs API Key Required"))
                st.stop()

        if (
            voice_mode == VOICE_MODE_TTS
            and voice.is_json2video_voice(params.voice_name)
        ):
            has_user_j2v = bool(config.json2video.get("api_key", "").strip() or os.getenv("JSON2VIDEO_API_KEY", "").strip())
            has_rot_j2v = key_rotator.has_keys("json2video") or bool(key_rotator.get_key("json2video")[0])
            if not (has_user_j2v or ((use_bang_j2v or use_bang_voice) and has_rot_j2v)):
                _remove_active_generation_task(task_id)
                st.error("json2video API Key is required when using json2video (ElevenLabs Premium) voice.")
                st.stop()

        if params.video_source == "local" and not has_local_materials:
            # 本地素材为空时继续执行会先产生 TTS/字幕，最后才在素材预处理阶段失败。
            # 在任务启动前拦截，可以避免无意义的 API 调用和中间文件。
            _remove_active_generation_task(task_id)
            st.error(tr("Please Upload Local Materials First"))
            st.stop()

        if voice_mode == VOICE_MODE_UPLOAD and not uploaded_audio_file:
            # 上传音频是用户显式选择的配音方式，缺少文件时不能静默退回 TTS。
            # 在任务启动前拦截，避免产生与用户选择不一致的成片。
            _remove_active_generation_task(task_id)
            st.error(tr("Please Upload Voiceover File First"))
            st.stop()

        if "custom_audio" in unmet_restore_requirements:
            # 历史自定义音频不能自动回填。用户尚未重新上传且也没有主动更换音色时，
            # 必须阻止静默退回 TTS，否则重新生成的结果会与原任务语音不一致。
            _remove_active_generation_task(task_id)
            st.error(tr("Task Restore Custom Audio Warning"))
            st.stop()

        if uploaded_bgm_file and bgm_service.should_use_bgm(
            params.bgm_type, params.bgm_volume
        ):
            try:
                saved_bgm_name = bgm_service.save_bgm_upload(
                    uploaded_bgm_file.name, uploaded_bgm_file
                )
            except bgm_service.BgmUploadError as exc:
                _remove_active_generation_task(task_id)
                logger.warning(f"WebUI background music upload rejected: {str(exc)}")
                st.error(tr("Invalid Background Music"))
                st.stop()
            except bgm_service.BgmServiceError as exc:
                _remove_active_generation_task(task_id)
                logger.error(f"WebUI background music upload failed: {str(exc)}")
                st.error(tr("Background Music Validation Failed"))
                st.stop()
            # 保存成功后只把文件名写入任务参数。视频服务会在两个 BGM 白名单
            # 目录中重新解析，避免把服务器绝对路径持久化或展示给用户。
            params.bgm_file = saved_bgm_name
        elif uploaded_bgm_file:
            # 0 音量时视频服务不会使用任何 BGM，因此不再把已经预览的上传文件
            # 持久化到 storage。用户之后调高音量时可直接再次点击生成完成保存。
            params.bgm_file = ""

        if uploaded_audio_file:
            task_dir = utils.task_dir(task_id)
            try:
                custom_audio_path = _build_uploaded_file_path(
                    uploaded_audio_file,
                    task_dir,
                    CUSTOM_AUDIO_EXTENSIONS,
                    "custom-audio",
                )
            except ValueError:
                _remove_active_generation_task(task_id)
                st.error(tr("Unsupported Upload File Type"))
                st.stop()
            with open(custom_audio_path, "wb") as f:
                f.write(uploaded_audio_file.getbuffer())
            params.custom_audio_file = custom_audio_path

        if uploaded_files:
            local_videos_dir = utils.storage_dir("local_videos", create=True)
            # 每次重新上传时都以本次选择的素材为准，避免旧素材不断重复追加。
            params.video_materials = []
            persisted_local_materials = []
            for file in uploaded_files:
                try:
                    file_path = _build_uploaded_file_path(
                        file,
                        local_videos_dir,
                        LOCAL_MATERIAL_EXTENSIONS,
                        "material",
                    )
                except ValueError:
                    _remove_active_generation_task(task_id)
                    st.error(tr("Unsupported Upload File Type"))
                    st.stop()
                with open(file_path, "wb") as f:
                    f.write(file.getbuffer())
                    m = MaterialInfo()
                    m.provider = "local"
                    m.url = file_path
                    params.video_materials.append(m)
                    persisted_local_materials.append(
                        {
                            "provider": m.provider,
                            "url": m.url,
                            "duration": m.duration,
                        }
                    )
            # 将已上传并保存到本地的视频素材写入会话，供后续只改文案时直接复用。
            st.session_state["local_video_materials"] = persisted_local_materials
        elif (
            params.video_source == "local" and st.session_state["local_video_materials"]
        ):
            # 当用户没有重新上传文件时，复用最近一次已经保存到磁盘的本地素材列表。
            params.video_materials = []
            for material_entry in st.session_state["local_video_materials"]:
                m = MaterialInfo()
                m.provider = material_entry.get("provider", "local")
                m.url = material_entry.get("url", "")
                m.duration = material_entry.get("duration", 0)
                if m.url:
                    params.video_materials.append(m)

        reusable_voice_preview = _get_reusable_full_voice_preview(
            params,
            voice_mode,
        )
        if reusable_voice_preview:
            # 试听缓存只存在当前 Streamlit 会话。提交前把音频写入目标任务目录，
            # 后台线程随后只读取任务自己的文件；即使页面 rerun、浏览器关闭或
            # 用户试听其它音色，也不会影响已经入队的生成任务。
            preview_audio_file = os.path.join(
                utils.task_dir(task_id),
                "audio.mp3",
            )
            with open(preview_audio_file, "wb") as file:
                file.write(reusable_voice_preview.pop("audio_bytes"))
            reusable_voice_preview["audio_file"] = preview_audio_file
            logger.info(
                f"reuse full voice preview for task: "
                f"task_id={task_id}, duration={reusable_voice_preview['duration']:.2f}s"
            )

        try:
            # Enforce BangAI plan tier, maxParagraphs, BYOK quota, and credits for interactive renders
            auth_tok = str(st.session_state.get("bangai_token") or "").strip()
            auth_uid = str((auth_user or {}).get("userId") or st.session_state.get("bangai_user_id") or "").strip()
            auth_email = str((auth_user or {}).get("email") or st.session_state.get("bangai_email") or "").strip()
            if auth_tok or (auth_uid and auth_uid not in ("guest", "default_user")):
                try:
                    import requests as _bang_req
                    is_bang_mode = any([
                        bool(config.bangai_credits.get("use_bang_llm_credits", False)),
                        bool(config.bangai_credits.get("use_bang_j2v_credits", False)),
                        bool(config.bangai_credits.get("use_bang_material_credits", False)),
                        bool(config.bangai_credits.get("use_bang_voice_credits", False)),
                    ])
                    authz_payload = {
                        "action": "authorize-interactive",
                        "taskId": task_id,
                        "userId": auth_uid,
                        "email": auth_email,
                        "creditMode": "bang_credits" if is_bang_mode else "byok",
                        "topic": params.video_subject or (params.video_script or "")[:120],
                        "settings": {
                            "paragraph_number": int(getattr(params, "paragraph_number", 2) or 2),
                            "voice_name": str(getattr(params, "voice_name", "") or ""),
                        },
                    }
                    authz_raw = json.dumps(authz_payload)
                    authz_headers = {"Content-Type": "application/json"}
                    authz_headers.update(
                        youtube_oauth.youtube_oauth_service._build_hmac_headers(authz_raw)
                    )
                    if auth_tok:
                        authz_headers["Authorization"] = f"Bearer {auth_tok}"
                    authz_res = _bang_req.post(
                        "https://bangai.netlify.app/.netlify/functions/stock-studio-automation",
                        data=authz_raw,
                        headers=authz_headers,
                        timeout=8,
                    )
                    if not authz_res.ok:
                        err_info = {}
                        try:
                            err_info = authz_res.json()
                        except Exception:
                            pass
                        err_msg = err_info.get("message") or err_info.get("error") or f"Billing check failed ({authz_res.status_code})"
                        _remove_active_generation_task(task_id)
                        st.error(f"⚡ {err_msg}")
                        st.stop()
                except Exception as authz_exc:
                    if type(authz_exc).__name__ in ("StopException", "RerunException"):
                        raise
                    logger.warning(f"[BangAI] Interactive billing pre-flight warning: {authz_exc}")

            st.toast(tr("Generating Video"))
            logger.info(tr("Start Generating Video"))
            params.user_id = current_uid
            logger.info(utils.to_json(params))
            webui_task.submit_generation(
                task_id=task_id,
                params=params,
                capture_logs=not config.ui.get("hide_log", False),
                voice_preview=reusable_voice_preview,
                loomloom_video_request=loomloom_video_request,
                voxcpm_reference_audio=voxcpm_reference_audio,
                voxcpm_prompt_audio=voxcpm_prompt_audio,
                voxcpm_prompt_text=voxcpm_prompt_text,
            )
            if loomloom_video_request is not None:
                # 一个报价只允许提交一次。后台请求自带稳定幂等 ID；提交成功后
                # 清除页面报价，下一次生成必须重新询价和确认。
                st.session_state["loomloom_video_batch"] = None
                st.session_state["loomloom_video_quote"] = None
                st.session_state["loomloom_video_input_signature"] = ""
                st.session_state["loomloom_video_client_request_id"] = ""
        except Exception:
            _remove_active_generation_task(task_id)
            st.error(tr("Video Generation Failed"))
            st.stop()

        st.session_state["current_generation_task_id"] = task_id
        logger.info(f"WebUI generation task submitted: task_id={task_id}")

    _render_current_generation_task()
    return start_button


def _render_application():
    """按固定顺序渲染顶部栏、弹窗、生成表单和任务结果。"""
    _render_top_bar()

    if st.session_state.get("settings_dialog_open", False):
        _render_settings_dialog()

    if st.session_state.get("automation_dialog_open", False):
        _render_automation_dialog()

    if _apply_pending_settings_preset():
        st.success(tr("Settings Preset Imported"))

    restore_applied = _apply_pending_task_restore()
    restore_candidate_id = st.session_state.get("task_restore_candidate_id")
    if restore_candidate_id:
        _render_task_restore_dialog(restore_candidate_id)
    restore_succeeded = st.session_state.pop("task_restore_succeeded", False)
    if restore_applied or restore_succeeded:
        st.success(tr("Task Configuration Loaded"))

    # Active Bang API Credits visual status banner across Stock Studio
    active_bang_credits = []
    if config.bangai_credits.get("use_bang_llm_credits", False):
        active_bang_credits.append("🧠 AI LLM Script & Keywords")
    if config.bangai_credits.get("use_bang_j2v_credits", False):
        active_bang_credits.append("⚡ JSON2Video Cloud Render")
    if config.bangai_credits.get("use_bang_material_credits", False):
        active_bang_credits.append("🎬 HD Stock Footage")
    if config.bangai_credits.get("use_bang_voice_credits", False):
        active_bang_credits.append("🎙️ Neural Voice & TTS")

    if active_bang_credits:
        services_text = ' &nbsp;•&nbsp; '.join(active_bang_credits)
        st.markdown(
            f"""
            <div style="background: rgba(6, 182, 212, 0.09); border: 1.5px solid rgba(6, 182, 212, 0.45); border-radius: 10px; padding: 10px 16px; margin-bottom: 14px; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px;">
                <div style="display: flex; align-items: center; gap: 8px;">
                    <span style="font-size: 17px;">⚡</span>
                    <div>
                        <strong style="color: #0284c7; font-size: 13px; font-weight: 800;">Bang API Credits Active:</strong>
                        <span style="font-size: 13px; font-weight: 600; color: #0f172a; margin-left: 6px;">{services_text}</span>
                    </div>
                </div>
                <span style="background: rgba(6, 182, 212, 0.18); color: #0284c7; border: 1px solid rgba(6, 182, 212, 0.45); padding: 2px 10px; border-radius: 16px; font-size: 11px; font-weight: 700; letter-spacing: 0.3px;">
                    MANAGED POOL
                </span>
            </div>
            """,
            unsafe_allow_html=True,
        )

    with st.container(key="main_settings_grid"):
        panel = st.columns(4)
    left_panel = panel[0]
    middle_panel = panel[1]
    audio_panel = panel[2]
    right_panel = panel[3]

    params = VideoParams(video_subject="")
    params.match_materials_to_script = bool(
        st.session_state.get("match_materials_to_script", False)
    )
    params.auto_timeline_sync = bool(
        st.session_state.get("auto_timeline_sync", True)
    )
    _render_script_settings(left_panel, params)

    uploaded_files = _render_video_settings(middle_panel, params)
    uploaded_audio_file, uploaded_bgm_file, voice_mode = _render_audio_settings(
        audio_panel, params
    )

    _render_subtitle_settings(right_panel, params)
    try:
        st.session_state["latest_ui_video_params"] = params.model_dump(mode="json")
    except Exception:
        pass

    generation_submitted = _render_generation_controls(
        params,
        uploaded_files,
        uploaded_audio_file,
        uploaded_bgm_file,
        voice_mode,
    )

    # Render YouTube upload dialog if triggered
    active_yt_task = st.session_state.get("active_yt_task_dialog")
    if active_yt_task:
        _render_youtube_upload_dialog(active_yt_task)

    # 生成分支在启动后台线程前已经请求过保存。普通控件交互继续请求非阻塞保存；
    # 如果后台任务正在使用配置，配置层会在任务结束时自动应用并落盘最新值。
    if not generation_submitted:
        _save_runtime_config()


_render_application()

