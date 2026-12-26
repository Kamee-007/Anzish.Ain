import json
import os
import random
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from flask import (
    Flask,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.utils import secure_filename

try:
    from google import genai
    from google.genai import types as genai_types
except Exception:
    genai = None
    genai_types = None

app = Flask(__name__)
app.secret_key = os.environ.get(
    "SECRET_KEY", "anzish-tutor-secret-key-change-in-production"
)

UPLOAD_FOLDER = os.path.join(app.root_path, "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # 25 MB max upload

ALLOWED_IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".heic",
    ".heif",
}
ALLOWED_PDF_EXTENSIONS = {".pdf"}

# ==============================================================================
# FREE AI QUOTA + AUTOMATIC STOP CONFIGURATION
# ==============================================================================
GEMINI_MODEL = (os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
FREE_DAILY_LIMIT = max(1, int(os.environ.get("FREE_DAILY_LIMIT", "120")))
_QUOTA_LOCK = threading.Lock()
_QUOTA_STATE = {
    "day": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    "used": 0,
}

_GEMINI_API_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip()
_GEMINI_CLIENT = None
if _GEMINI_API_KEY and genai is not None:
    try:
        _GEMINI_CLIENT = genai.Client(api_key=_GEMINI_API_KEY)
    except Exception as exc:
        app.logger.error("Failed to initialize Gemini client: %s", exc)
        _GEMINI_CLIENT = None
elif not _GEMINI_API_KEY:
    app.logger.warning("GEMINI_API_KEY is not set in environment variables.")
elif genai is None:
    app.logger.warning("google-genai SDK is not installed.")


def _refresh_quota_day_locked():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _QUOTA_STATE["day"] != today:
        _QUOTA_STATE["day"] = today
        _QUOTA_STATE["used"] = 0


def get_quota_status():
    with _QUOTA_LOCK:
        _refresh_quota_day_locked()
        used = _QUOTA_STATE["used"]
        limit = FREE_DAILY_LIMIT
        remaining = max(0, limit - used)
        return {
            "day": _QUOTA_STATE["day"],
            "used": used,
            "limit": limit,
            "remaining": remaining,
            "stopped": used >= limit,
            "ai_configured": bool(_GEMINI_CLIENT),
            "model": GEMINI_MODEL,
        }


def consume_free_quota():
    """Atomically reserve 1 free AI request; returns (allowed, status_dict)."""
    with _QUOTA_LOCK:
        _refresh_quota_day_locked()
        if _QUOTA_STATE["used"] >= FREE_DAILY_LIMIT:
            return False, {
                "day": _QUOTA_STATE["day"],
                "used": _QUOTA_STATE["used"],
                "limit": FREE_DAILY_LIMIT,
                "remaining": 0,
                "stopped": True,
                "ai_configured": bool(_GEMINI_CLIENT),
                "model": GEMINI_MODEL,
            }
        _QUOTA_STATE["used"] += 1
        used = _QUOTA_STATE["used"]
        return True, {
            "day": _QUOTA_STATE["day"],
            "used": used,
            "limit": FREE_DAILY_LIMIT,
            "remaining": max(0, FREE_DAILY_LIMIT - used),
            "stopped": used >= FREE_DAILY_LIMIT,
            "ai_configured": bool(_GEMINI_CLIENT),
            "model": GEMINI_MODEL,
        }


def refund_free_quota():
    """Refund 1 unit if a call failed before completing."""
    with _QUOTA_LOCK:
        _refresh_quota_day_locked()
        if _QUOTA_STATE["used"] > 0:
            _QUOTA_STATE["used"] -= 1


def _quota_stopped_response():
    q = get_quota_status()
    msg = (
        f"Aaj ki free AI limit ({q['limit']} requests) poori ho gayi hai. "
        "Automatic stop active hai—kal dubara try karein."
    )
    return jsonify(
        {
            "stopped": True,
            "error": msg,
            "reply": msg,
            "feedback": msg,
            "result": msg,
            "translation": "",
            "quota": q,
        }
    ), 429


def _call_gemini_text(prompt, system_instruction=None, pdf_path=None):
    """Call Gemini API with automatic fallback model on 503 high demand."""
    if not _GEMINI_CLIENT:
        return "", {"stopped": False, "ai_configured": False, "quota": get_quota_status()}

    allowed, q_after = consume_free_quota()
    if not allowed:
        return "", {"stopped": True, "ai_configured": True, "quota": q_after}

    contents = []
    if pdf_path and genai_types is not None and os.path.isfile(pdf_path):
        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()
        contents.append(
            genai_types.Part.from_bytes(
                data=pdf_bytes,
                mime_type="application/pdf",
            )
        )
    contents.append(prompt)

    config = None
    if system_instruction and genai_types is not None:
        config = genai_types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=0.5,
        )

    fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash").strip()
    models_to_try = [GEMINI_MODEL]
    if fallback_model and fallback_model != GEMINI_MODEL:
        models_to_try.append(fallback_model)

    for model_name in models_to_try:
        kwargs = {
            "model": model_name,
            "contents": contents if len(contents) > 1 else prompt,
        }
        if config is not None:
            kwargs["config"] = config

        try:
            resp = _GEMINI_CLIENT.models.generate_content(**kwargs)
            text = (getattr(resp, "text", None) or "").strip()
            if text:
                return text, {"stopped": False, "ai_configured": True, "quota": get_quota_status()}
        except Exception as exc:
            app.logger.error("Gemini API call failed (%s): %s", model_name, exc)
            continue

    refund_free_quota()
    return "", {"stopped": False, "ai_configured": True, "quota": get_quota_status()}
ZODIAC_SIGNS = [
    {
        "slug": "aries", "name_en": "Aries", "name_ur": "حمل", "symbol": "♈",
        "date_range": "Mar 21 – Apr 19", "element": "Fire", "ruler": "Mars",
        "stone": "Bloodstone / Diamond (عقیقِ احمر / ہیرا)",
        "temperament": "Joshiila, seedhi baat karne wala, jaldi faisla karne wala.",
        "loyalty": "Wafadar aur protect karne wala, lekin gusse mein jaldi react kar sakta hai.",
        "personality": "Energetic, bold, and action-oriented.",
        "strengths": "Leadership, courage, initiative, wafadari.",
        "challenges": "Impatience, impulsiveness, jaldbazi.",
        "boy_img": "/static/images/zodiac/aries-boy.png",
        "girl_img": "/static/images/zodiac/aries-girl.png",
    },
    {
        "slug": "taurus", "name_en": "Taurus", "name_ur": "ثور", "symbol": "♉",
        "date_range": "Apr 20 – May 20", "element": "Earth", "ruler": "Venus",
        "stone": "Emerald / Jade (زمرد / یشب)",
        "temperament": "Pur-sakoon, zameeni, bharosemand.",
        "loyalty": "Intehai wafadar aur qaim rehne wala; dhoka pasand nahi.",
        "personality": "Grounded, practical, and dependable.",
        "strengths": "Patience, loyalty, consistency.",
        "challenges": "Stubbornness, resistance to change.",
        "boy_img": "/static/images/zodiac/taurus-boy.png",
        "girl_img": "/static/images/zodiac/taurus-girl.png",
    },
    {
        "slug": "gemini", "name_en": "Gemini", "name_ur": "جوزا", "symbol": "♊",
        "date_range": "May 21 – Jun 20", "element": "Air", "ruler": "Mercury",
        "stone": "Agate / Pearl (عقیق / موتی)",
        "temperament": "Tez-zehan, baatoni, har mahol mein dhalne wala.",
        "loyalty": "Dil se acha, lekin boriyat ho to focus badal sakta hai.",
        "personality": "Curious, adaptable, and communicative.",
        "strengths": "Quick learning, wit, versatility.",
        "challenges": "Indecision, scattered focus, double-mindedness.",
        "boy_img": "/static/images/zodiac/gemini-boy.png",
        "girl_img": "/static/images/zodiac/gemini-girl.png",
    },
    {
        "slug": "cancer", "name_en": "Cancer", "name_ur": "سرطان", "symbol": "♋",
        "date_range": "Jun 21 – Jul 22", "element": "Water", "ruler": "Moon",
        "stone": "Moonstone / Pearl (چندرا مانی / موتی)",
        "temperament": "Jazbati, ghar-parivar se jura, khayal rakhne wala.",
        "loyalty": "Bohat wafadar; chot lage to khol mein band ho jata hai.",
        "personality": "Protective, intuitive, and caring.",
        "strengths": "Empathy, devotion, memory.",
        "challenges": "Moodiness, over-sensitivity, narazgi.",
        "boy_img": "/static/images/zodiac/cancer-boy.png",
        "girl_img": "/static/images/zodiac/cancer-girl.png",
    },
    {
        "slug": "leo", "name_en": "Leo", "name_ur": "اسد", "symbol": "♌",
        "date_range": "Jul 23 – Aug 22", "element": "Fire", "ruler": "Sun",
        "stone": "Ruby / Peridot (یاقوت / زبرجد)",
        "temperament": "Pur-aitmad, shandar, leader type.",
        "loyalty": "Izzat aur wafadari par qaim, bas tareef aur tawajjo chahta hai.",
        "personality": "Confident, warm, and expressive.",
        "strengths": "Generosity, charisma, pride in craft.",
        "challenges": "Ego, seeking approval, zid.",
        "boy_img": "/static/images/zodiac/leo-boy.png",
        "girl_img": "/static/images/zodiac/leo-girl.png",
    },
    {
        "slug": "virgo", "name_en": "Virgo", "name_ur": "سنبلہ", "symbol": "♍",
        "date_range": "Aug 23 – Sep 22", "element": "Earth", "ruler": "Mercury",
        "stone": "Sapphire / Sardonyx (نیلم / سلیمانی عقیق)",
        "temperament": "Munazzam, barik-been, madadgar.",
        "loyalty": "Amali aur sache dil se wafadar; choti ghalti bhi yaad rakhta hai.",
        "personality": "Analytical, organized, and helpful.",
        "strengths": "Precision, problem-solving, diligence.",
        "challenges": "Perfectionism, overthinking, tanqeed.",
        "boy_img": "/static/images/zodiac/virgo-boy.png",
        "girl_img": "/static/images/zodiac/virgo-girl.png",
    },
    {
        "slug": "libra", "name_en": "Libra", "name_ur": "میزان", "symbol": "♎",
        "date_range": "Sep 23 – Oct 22", "element": "Air", "ruler": "Venus",
        "stone": "Opal / Diamond (دودھیا پتھر / ہیرا)",
        "temperament": "Muwazin, narm-mizaj, insaf pasand.",
        "loyalty": "Rishton ko bachane wala, lekin faisle mein dair kar sakta hai.",
        "personality": "Balanced, diplomatic, and aesthetic.",
        "strengths": "Fairness, harmony, teamwork.",
        "challenges": "Avoidance of conflict, delay.",
        "boy_img": "/static/images/zodiac/libra-boy.png",
        "girl_img": "/static/images/zodiac/libra-girl.png",
    },
    {
        "slug": "scorpio", "name_en": "Scorpio", "name_ur": "عقرب", "symbol": "♏",
        "date_range": "Oct 23 – Nov 21", "element": "Water", "ruler": "Pluto / Mars",
        "stone": "Topaz / Aquamarine (پکھراج / زبرجدِ بحری)",
        "temperament": "Gehra, khamosh-taba, mazboot irade wala.",
        "loyalty": "Aakhri had tak wafadar; dhoka mile to kabhi maaf nahi karta.",
        "personality": "Focused, intense, and resilient.",
        "strengths": "Determination, depth, loyalty.",
        "challenges": "Secrecy, suspicion, badla lene ka rujhan.",
        "boy_img": "/static/images/zodiac/scorpio-boy.png",
        "girl_img": "/static/images/zodiac/scorpio-girl.png",
    },
    {
        "slug": "sagittarius", "name_en": "Sagittarius", "name_ur": "قوس", "symbol": "♐",
        "date_range": "Nov 22 – Dec 21", "element": "Fire", "ruler": "Jupiter",
        "stone": "Turquoise / Topaz (فیروزہ / پکھراج)",
        "temperament": "Khush-mizaj, safar pasand, be-baak.",
        "loyalty": "Dil ka saaf aur sach bolne wala; pabandi pasand nahi.",
        "personality": "Optimistic, adventurous, and honest.",
        "strengths": "Vision, humor, open-mindedness.",
        "challenges": "Restlessness, bluntness, waade bhoolna.",
        "boy_img": "/static/images/zodiac/sagittarius-boy.png",
        "girl_img": "/static/images/zodiac/sagittarius-girl.png",
    },
    {
        "slug": "capricorn", "name_en": "Capricorn", "name_ur": "جدی", "symbol": "♑",
        "date_range": "Dec 22 – Jan 19", "element": "Earth", "ruler": "Saturn",
        "stone": "Garnet / Onyx (لعل / جزع)",
        "temperament": "Sanjeeda, mehnat-kash, zimmedar.",
        "loyalty": "Lambe arsay tak qaim rehne wala; bharosa jeetne mein waqt leta hai.",
        "personality": "Ambitious, disciplined, and structured.",
        "strengths": "Responsibility, endurance, planning.",
        "challenges": "Rigidity, overwork, jazbat chhupana.",
        "boy_img": "/static/images/zodiac/capricorn-boy.png",
        "girl_img": "/static/images/zodiac/capricorn-girl.png",
    },
    {
        "slug": "aquarius", "name_en": "Aquarius", "name_ur": "دلو", "symbol": "♒",
        "date_range": "Jan 20 – Feb 18", "element": "Air", "ruler": "Uranus / Saturn",
        "stone": "Amethyst / Sapphire (جامنی پتھر / نیلم)",
        "temperament": "Alag soch wala, azaad-khayal, insaniyat dost.",
        "loyalty": "Dosti mein mukhlis, lekin zaati space zaroori samajhta hai.",
        "personality": "Independent, inventive, and humane.",
        "strengths": "Originality, fairness, foresight.",
        "challenges": "Detachment, contrarianism, zid.",
        "boy_img": "/static/images/zodiac/aquarius-boy.png",
        "girl_img": "/static/images/zodiac/aquarius-girl.png",
    },
    {
        "slug": "pisces", "name_en": "Pisces", "name_ur": "حوت", "symbol": "♓",
        "date_range": "Feb 19 – Mar 20", "element": "Water", "ruler": "Neptune / Jupiter",
        "stone": "Aquamarine / Moonstone (زبرجدِ بحری / چندرا مانی)",
        "temperament": "Narm-dil, takhayyulati, hamdard.",
        "loyalty": "Qurbani dene wala aur wafadar; asani se dhoka kha sakta hai.",
        "personality": "Imaginative, gentle, and perceptive.",
        "strengths": "Compassion, creativity, adaptability.",
        "challenges": "Escapism, boundaries, kamzor faisle.",
        "boy_img": "/static/images/zodiac/pisces-boy.png",
        "girl_img": "/static/images/zodiac/pisces-girl.png",
    },
]
ZODIAC_BY_SLUG = {z["slug"]: z for z in ZODIAC_SIGNS}


children = []

LISTENING_PROMPT = {
    "passage": (
        "Reading is a great habit. It builds strong vocabulary, sharpens focus, "
        "and opens new worlds of knowledge every day."
    ),
    "question": "",
    "answer": "",
}

TABLE_LIST = [
    {"num": i, "title": f"Table of {i}", "url": f"/table/{i}"}
    for i in range(1, 21)
]

TABLE_THEMES = [
    {"bg": "#1a237e", "fg": "#fff59d", "texture": "none", "tex_size": "auto"},
    {"bg": "#004d40", "fg": "#84ffff", "texture": "none", "tex_size": "auto"},
    {"bg": "#4a148c", "fg": "#ea80fc", "texture": "none", "tex_size": "auto"},
    {"bg": "#880e4f", "fg": "#ffe082", "texture": "none", "tex_size": "auto"},
    {"bg": "#1b5e20", "fg": "#ccff90", "texture": "none", "tex_size": "auto"},
]
DEFAULT_TABLE_THEME = {
    "bg": "#263238",
    "fg": "#ffe082",
    "texture": "none",
    "tex_size": "auto",
}

HEADING_COLOR_PALETTE = {
    "addition_default": "#00e5ff",
    "grammar_section": "#ffeb3b",
    "present_tense_ref": "#69f0ae",
}

SCIENCE_TOPICS_DATA = {
    "living-things": {
        "slug": "living-things",
        "title": "Living Things & Cells (جاندار اور خلیات)",
        "heading_color": HEADING_COLOR_PALETTE["grammar_section"],
        "image": "/static/images/science/living-things.png",
        "def_en": (
            "All living organisms—plants, animals, and humans—are made up of tiny building blocks called cells. "
            "Living things grow, breathe, need food and water, respond to their environment, and reproduce."
        ),
        "def_ur": (
            "تمام جاندار اشیاء (پودے، جانور اور انسان) چھوٹے بنیادی حصوں سے مل کر بنی ہیں جنہیں خلیات (Cells) کہتے ہیں۔ "
            "جاندار سانس لیتے ہیں، بڑھتے ہیں، خوراک اور پانی استعمال کرتے ہیں اور نسل بڑھاتے ہیں۔"
        ),
        "key_points": [
            "Cell is the basic structural and functional unit of life.",
            "Plants make their own food using sunlight, water, and carbon dioxide (Photosynthesis).",
            "Animals and humans depend on plants and other food sources for energy.",
            "Five sense organs (eyes, ears, nose, tongue, skin) help us sense our surroundings.",
        ],
    },
    "matter-energy": {
        "slug": "matter-energy",
        "title": "Matter & Energy (مادہ اور توانائی)",
        "heading_color": HEADING_COLOR_PALETTE["grammar_section"],
        "image": "/static/images/science/matter-energy.png",
        "def_en": (
            "Anything that has mass and occupies space is called matter. Matter exists in three main states: "
            "Solid, Liquid, and Gas. Energy is the ability to do work and exists in forms like heat, light, sound, and electricity."
        ),
        "def_ur": (
            "ہر وہ چیز جو وزن رکھتی ہے اور جگہ گھیرتی ہے مادہ (Matter) کہلاتی ہے۔ مادہ کی تین بڑی حالتیں ہیں: "
            "ٹھوس، مائع اور گیس۔ کام کرنے کی صلاحیت کو توانائی (Energy) کہتے ہیں جیسے حرارت، روشنی اور بجلی۔"
        ),
        "key_points": [
            "Solid: Fixed shape and fixed volume (e.g., ice, wood, stone).",
            "Liquid: Fixed volume but takes the shape of its container (e.g., water, milk).",
            "Gas: Neither fixed shape nor fixed volume (e.g., air, oxygen, steam).",
            "The Sun is the primary source of heat and light energy on Earth.",
        ],
    },
    "solar-system": {
        "slug": "solar-system",
        "title": "Solar System & Earth (نظامِ شمسی اور زمین)",
        "heading_color": HEADING_COLOR_PALETTE["grammar_section"],
        "image": "/static/images/science/solar-system.png",
        "def_en": (
            "Our Solar System consists of the Sun at the center and eight planets revolving around it in fixed paths called orbits. "
            "Earth is the third planet from the Sun and the only known planet that supports life."
        ),
        "def_ur": (
            "ہمارا نظامِ شمسی سورج اور اس کے گرد مخصوص مداروں میں گھومنے والے آٹھ سیاروں پر مشتمل ہے۔ "
            "زمین سورج سے تیسرے نمبر پر ہے اور واحد سیارہ ہے جہاں زندگی موجود ہے۔"
        ),
        "key_points": [
            "Eight Planets in order: Mercury, Venus, Earth, Mars, Jupiter, Saturn, Uranus, Neptune.",
            "Earth completes one rotation on its axis in 24 hours, causing day and night.",
            "Earth completes one revolution around the Sun in 365¼ days, causing seasons.",
            "The Moon is Earth's natural satellite and reflects sunlight at night.",
        ],
    },
    "digestive-system": {
        "slug": "digestive-system",
        "title": "Digestive System (نظامِ ہضم)",
        "heading_color": HEADING_COLOR_PALETTE["grammar_section"],
        "image": "/static/images/science/digestive-system.png",
        "def_en": (
            "The digestive system breaks down the food we eat into smaller nutrients so the body can absorb "
            "energy, grow, and repair tissues. Key organs include the mouth, food pipe (esophagus), stomach, small intestine, and large intestine."
        ),
        "def_ur": (
            "نظامِ ہضم (Digestive System) ہماری کھائی ہوئی خوراک کو چھوٹے اجزاء میں توڑتا ہے تاکہ جسم توانائی حاصل کر سکے، "
            "بڑھ سکے اور ٹشوز کی مرمت ہو سکے۔ اس کے اہم اعضاء منہ، خوراک کی نالی، معدہ، چھوٹی آنت اور بڑی آنت ہیں۔"
        ),
        "key_points": [
            "Digestion starts in the mouth where teeth chew food and saliva begins breaking it down.",
            "The stomach mixes food with digestive juices to form a semi-liquid mixture.",
            "Most nutrient absorption takes place in the small intestine.",
            "The large intestine absorbs remaining water and removes waste from the body.",
        ],
    },
    "respiratory-system": {
        "slug": "respiratory-system",
        "title": "Respiratory System (نظامِ تنفس)",
        "heading_color": HEADING_COLOR_PALETTE["grammar_section"],
        "image": "/static/images/science/respiratory-system.png",
        "def_en": (
            "The respiratory system helps the body take in oxygen and breathe out carbon dioxide. "
            "It includes the nose, windpipe (trachea), lungs, and diaphragm."
        ),
        "def_ur": (
            "نظامِ تنفس (Respiratory System) جسم کو آکسیجن اندر لینے اور کاربن ڈائی آکسائیڈ باہر نکالنے میں مدد دیتا ہے۔ "
            "اس میں ناک، سانس کی نالی، پھیپھڑے اور ڈایافرام شامل ہیں۔"
        ),
        "key_points": [
            "Inhalation brings oxygen-rich air into the lungs.",
            "Exhalation removes carbon dioxide waste gas from the body.",
            "Inside the lungs, tiny air sacs pass oxygen into the blood.",
            "Healthy breathing keeps cells supplied with oxygen for energy.",
        ],
    },
    "circulatory-system": {
        "slug": "circulatory-system",
        "title": "Circulatory System (نظامِ گردشِ خون)",
        "heading_color": HEADING_COLOR_PALETTE["grammar_section"],
        "image": "/static/images/science/circulatory-system.png",
        "def_en": (
            "The circulatory system pumps blood throughout the body to carry oxygen, nutrients, and heat to cells "
            "and remove waste products. Its main parts are the heart, blood, and blood vessels (arteries and veins)."
        ),
        "def_ur": (
            "نظامِ گردشِ خون (Circulatory System) دل کے ذریعے پورے جسم میں خون پہنچاتا ہے جو خلیات کو آکسیجن، غذائیت اور حرارت دیتا ہے "
            "اور فاضل مواد کو باہر نکالتا ہے۔ اس کے اہم حصے دل، خون اور خون کی نالیاں (شریانیں اور وریدیں) ہیں۔"
        ),
        "key_points": [
            "The heart acts as a muscular pump beating continuously day and night.",
            "Arteries mostly carry oxygenated blood away from the heart.",
            "Veins mostly carry blood back toward the heart.",
            "Blood delivers energy and helps protect the body against diseases.",
        ],
    },
    "plants-and-ecosystem": {
        "slug": "plants-and-ecosystem",
        "title": "Plants & Ecosystem (پودے اور ماحولیاتی نظام)",
        "heading_color": HEADING_COLOR_PALETTE["grammar_section"],
        "image": "/static/images/science/plants-ecosystem.png",
        "def_en": (
            "An ecosystem is a community of living organisms (plants, animals, microorganisms) interacting with non-living elements "
            "like sunlight, air, water, and soil. Plants form the base of most ecosystems as producers."
        ),
        "def_ur": (
            "ماحولیاتی نظام (Ecosystem) جانداروں (پودے، جانور، خوردبینی جاندار) اور بے جان عناصر جیسے سورج کی روشنی، ہوا، پانی اور مٹی کے باہمی تعلق کو کہتے ہیں۔ "
            "پودے زیادہ تر ماحولیاتی نظام کی بنیاد ہیں کیونکہ وہ خوراک تیار کرتے ہیں۔"
        ),
        "key_points": [
            "Producers (like green plants) make food; consumers eat plants or other animals; decomposers recycle nutrients.",
            "Roots absorb water and minerals from soil; stems support and transport; leaves make food.",
            "Balanced ecosystems keep air, water, and food chains healthy.",
            "Cutting trees or polluting water harms the ecosystem.",
        ],
    },
    "photosynthesis-chemical-change": {
        "slug": "photosynthesis-chemical-change",
        "title": "Photosynthesis & Chemical Change (ضیائی تالیف اور کیمیائی تبدیلی)",
        "heading_color": HEADING_COLOR_PALETTE["grammar_section"],
        "image": "/static/images/science/photosynthesis-chemical-change.png",
        "def_en": (
            "Photosynthesis is the chemical process by which green plants use sunlight, water, and carbon dioxide to make glucose (food) "
            "and release oxygen. A chemical change forms one or more new substances with new properties, whereas a physical change keeps "
            "the same substance (such as melting ice or tearing paper)."
        ),
        "def_ur": (
            "ضیائی تالیف (Photosynthesis) وہ کیمیائی عمل ہے جس میں سبز پودے سورج کی روشنی، پانی اور کاربن ڈائی آکسائیڈ استعمال کر کے خوراک (گلوکوز) بناتے ہیں "
            "اور آکسیجن خارج کرتے ہیں۔ کیمیائی تبدیلی (Chemical Change) میں نئی چیز بنتی ہے، جبکہ طبعی تبدیلی (Physical Change) میں اصل مادہ وہی رہتا ہے جیسے برف کا پگھلنا۔"
        ),
        "key_points": [
            "Photosynthesis Equation/Idea: Carbon Dioxide + Water + Sunlight (Chlorophyll) → Glucose + Oxygen.",
            "Chemical Change examples: burning wood, rusting of iron, baking a cake, cooking food (new substance formed).",
            "Physical Change examples: melting ice, boiling water, folding paper, dissolving sugar in water (reversible / same substance).",
            "Chemical changes usually create new properties such as heat, gas, color change, or ash.",
        ],
    },
}

SCIENCE_EXTRA_HEADINGS = [
    {"slug": "digestive-system", "title": "Digestive System (نظامِ ہضم)", "url": "/science/digestive-system"},
    {"slug": "respiratory-system", "title": "Respiratory System (نظامِ تنفس)", "url": "/science/respiratory-system"},
    {"slug": "circulatory-system", "title": "Circulatory System (نظامِ گردشِ خون)", "url": "/science/circulatory-system"},
    {"slug": "plants-and-ecosystem", "title": "Plants & Ecosystem (پودے اور ماحولیاتی نظام)", "url": "/science/plants-and-ecosystem"},
    {
        "slug": "photosynthesis-chemical-change",
        "title": "Photosynthesis & Chemical Change (ضیائی تالیف اور کیمیائی تبدیلی)",
        "url": "/science/photosynthesis-chemical-change",
    },
]

COMPUTER_TOPICS_DATA = {
    "history": {
        "slug": "history",
        "title": "History of Computer (کمپیوٹر کی تاریخ)",
        "heading_color": HEADING_COLOR_PALETTE["addition_default"],
        "image": "/static/images/computer/history-abacus.png",
        "def_en": (
            "Computers evolved from simple counting tools like the Abacus to powerful modern electronic machines. "
            "Charles Babbage is known as the 'Father of the Computer' for designing the Analytical Engine."
        ),
        "def_ur": (
            "کمپیوٹر سادہ گنتی کے آلے اباکس (Abacus) سے ترقی کرتے ہوئے آج کی جدید تیز رفتار مشینوں تک پہنچا ہے۔ "
            "چارلس بیبیج (Charles Babbage) کو کمپیوٹر کا بانی کہا جاتا ہے۔"
        ),
        "key_points": [
            "Abacus: The earliest manual calculating device used thousands of years ago.",
            "1st Generation (1940s–1950s): Used Vacuum Tubes; very large and generated high heat.",
            "2nd & 3rd Generations: Used Transistors and Integrated Circuits (ICs), making computers smaller and faster.",
            "4th & 5th Generations: Use Microprocessors and Artificial Intelligence (AI) in laptops and smartphones.",
        ],
    },
    "hardware": {
        "slug": "hardware",
        "title": "Computer Hardware (کمپیوٹر ہارڈویئر)",
        "heading_color": HEADING_COLOR_PALETTE["addition_default"],
        "image": "/static/images/computer/hardware.png",
        "def_en": (
            "Hardware refers to all the physical, tangible parts of a computer that you can see and touch, "
            "including input devices, processing unit, storage, and output devices."
        ),
        "def_ur": (
            "ہارڈویئر کمپیوٹر کے ان تمام ظاہری اور مادی حصوں کو کہتے ہیں جنہیں ہم دیکھ اور چھو سکتے ہیں، "
            "جیسے کی بورڈ، ماؤس، مانیٹر اور سی پی یو۔"
        ),
        "key_points": [
            "Input Devices: Keyboard, Mouse, Microphone, Scanner (used to enter data into the computer).",
            "CPU (Central Processing Unit): The 'Brain of the Computer' that processes all instructions.",
            "Output Devices: Monitor, Printer, Speakers (show results to the user).",
            "Storage Devices: Hard Drive, SSD, USB Flash Drive, RAM (store data and programs).",
        ],
    },
    "software": {
        "slug": "software",
        "title": "Computer Software (کمپیوٹر سافٹ ویئر)",
        "heading_color": HEADING_COLOR_PALETTE["addition_default"],
        "image": "/static/images/computer/software.png",
        "def_en": (
            "Software is a set of instructions or programs that tells computer hardware what to do and how to perform tasks. "
            "Without software, hardware cannot work."
        ),
        "def_ur": (
            "سافٹ ویئر ہدایات اور پروگراموں کا مجموعہ ہے جو کمپیوٹر ہارڈویئر کو بتاتا ہے کہ کیا کام کرنا ہے۔ "
            "سافٹ ویئر کے بغیر کمپیوٹر ہارڈویئر کام نہیں کر سکتا۔"
        ),
        "key_points": [
            "System Software: Manages computer hardware and runs the system (e.g., Windows, macOS, Android, Linux).",
            "Application Software: Programs designed for specific user tasks (e.g., MS Word, Chrome Browser, Paint, Games).",
            "Utility Software: Helps protect and maintain the computer (e.g., Antivirus, Disk Cleanup).",
            "Hardware and Software work together like body and mind.",
        ],
    },
    "input-devices": {
        "slug": "input-devices",
        "title": "Input Devices (ان پٹ ڈیوائسز)",
        "heading_color": HEADING_COLOR_PALETTE["addition_default"],
        "image": "/static/images/computer/input-devices.png",
        "def_en": (
            "Input devices are hardware tools used to send data, text, clicks, voice, or images into a computer "
            "for processing. Examples include Keyboard, Mouse, Scanner, Microphone, and Webcam."
        ),
        "def_ur": (
            "ان پٹ ڈیوائسز (Input Devices) وہ ہارڈویئر آلات ہیں جن کے ذریعے ہم ڈیٹا، تحریر، کلکس، آواز یا تصاویر "
            "کمپیوٹر میں داخل کرتے ہیں۔ مثلاً کی بورڈ، ماؤس، سکینر، مائیکروفون اور ویب کیم۔"
        ),
        "key_points": [
            "Keyboard: Used for typing letters, numbers, and commands.",
            "Mouse: Pointing device used to select, click, drag, and open items.",
            "Scanner & Webcam: Convert physical documents or live video into digital data.",
            "Microphone: Captures voice and sound for recording or voice commands.",
        ],
    },
    "output-devices": {
        "slug": "output-devices",
        "title": "Output Devices (آؤٹ پٹ ڈیوائسز)",
        "heading_color": HEADING_COLOR_PALETTE["addition_default"],
        "image": "/static/images/computer/output-devices.png",
        "def_en": (
            "Output devices are hardware components that display, print, or play the processed results from a computer "
            "to the user. Common examples are Monitor, Printer, Speakers, and Headphones."
        ),
        "def_ur": (
            "آؤٹ پٹ ڈیوائسز (Output Devices) وہ ہارڈویئر حصے ہیں جو کمپیوٹر کے پروسیس شدہ نتائج صارف کو "
            "دکھاتے، پرنٹ کرتے یا سناتے ہیں۔ عام مثالیں مانیٹر، پرنٹر، سپیکرز اور ہیڈ فونز ہیں۔"
        ),
        "key_points": [
            "Monitor: Displays text, images, and videos as soft copy on screen.",
            "Printer: Produces text and pictures on paper as hard copy.",
            "Speakers & Headphones: Play audio, music, and system sounds.",
            "Projector: Enlarges screen output onto a wall or big display for groups.",
        ],
    },
}

INPUT_DEVICES_LIST = [
    {"slug": "input-devices", "name": "Keyboard (کی بورڈ)", "url": "/computer/input-devices"},
    {"slug": "input-devices", "name": "Mouse (ماؤس)", "url": "/computer/input-devices"},
    {"slug": "input-devices", "name": "Scanner (سکینر)", "url": "/computer/input-devices"},
    {"slug": "input-devices", "name": "Microphone (مائیکروفون)", "url": "/computer/input-devices"},
    {"slug": "input-devices", "name": "Webcam (ویب کیم)", "url": "/computer/input-devices"},
]

OUTPUT_DEVICES_LIST = [
    {"slug": "output-devices", "name": "Monitor (مانیٹر)", "url": "/computer/output-devices"},
    {"slug": "output-devices", "name": "Printer (پرنٹر)", "url": "/computer/output-devices"},
    {"slug": "output-devices", "name": "Speakers (سپیکرز)", "url": "/computer/output-devices"},
    {"slug": "output-devices", "name": "Headphones (ہیڈ فونز)", "url": "/computer/output-devices"},
    {"slug": "output-devices", "name": "Projector (پروجیکٹر)", "url": "/computer/output-devices"},
]

COMPUTER_EXTRA_SECTIONS = [
    {"slug": "hardware", "title": "Computer Hardware (کمپیوٹر ہارڈویئر)", "url": "/computer/hardware"},
    {"slug": "software", "title": "Computer Software (کمپیوٹر سافٹ ویئر)", "url": "/computer/software"},
]

MAIN_TENSES = {
    "present-tense": {
        "title": "Present Tense (فعلِ حال)",
        "heading_color": HEADING_COLOR_PALETTE["present_tense_ref"],
        "def_en": (
            "Present Tense describes an action happening now, a habit, "
            "or a general truth."
        ),
        "def_ur": (
            "فعلِ حال وہ زمانہ ہے جو موجودہ وقت میں ہونے والے کام، "
            "روزمرہ عادت یا کسی سچائی کو ظاہر کرتا ہے۔"
        ),
        "examples": [
            "Ali reads a book daily. — علی روزانہ کتاب پڑھتا ہے۔",
            "The sun rises in the east. — سورج مشرق سے نکلتا ہے۔",
            "She is writing a letter now. — وہ ابھی خط لکھ رہی ہے۔",
        ],
        "kinds": [
            {"label": "Present Indefinite Tense", "url": "/tenses/present-tense/indefinite"},
            {"label": "Present Continuous Tense", "url": "/tenses/present-tense/continuous"},
            {"label": "Present Perfect Tense", "url": "/tenses/present-tense/perfect"},
            {"label": "Present Perfect Continuous Tense", "url": "/tenses/present-tense/perfect-continuous"},
        ],
    },
    "past-tense": {
        "title": "Past Tense (فعلِ ماضی)",
        "heading_color": HEADING_COLOR_PALETTE["addition_default"],
        "def_en": (
            "Past Tense describes an action or event that already happened "
            "in the past."
        ),
        "def_ur": (
            "فعلِ ماضی وہ زمانہ ہے جو گزرے ہوئے وقت میں ہونے والے کام یا "
            "واقعے کو ظاہر کرتا ہے۔"
        ),
        "examples": [
            "They played cricket yesterday. — انہوں نے کل کرکٹ کھیلی۔",
            "Sara went to school. — سارہ اسکول گئی۔",
            "He had finished his work. — وہ اپنا کام مکمل کر چکا تھا۔",
        ],
        "kinds": [
            {"label": "Past Indefinite Tense", "url": "/tenses/past-tense/indefinite"},
            {"label": "Past Continuous Tense", "url": "/tenses/past-tense/continuous"},
            {"label": "Past Perfect Tense", "url": "/tenses/past-tense/perfect"},
            {"label": "Past Perfect Continuous Tense", "url": "/tenses/past-tense/perfect-continuous"},
        ],
    },
    "future-tense": {
        "title": "Future Tense (فعلِ مستقبل)",
        "heading_color": HEADING_COLOR_PALETTE["addition_default"],
        "def_en": (
            "Future Tense describes an action or event that will happen in "
            "the time to come."
        ),
        "def_ur": (
            "فعلِ مستقبل وہ زمانہ ہے جو آنے والے وقت میں ہونے والے کام یا "
            "فیصلے کو ظاہر کرتا ہے۔"
        ),
        "examples": [
            "I will visit Lahore tomorrow. — میں کل لاہور جاؤں گا۔",
            "We shall win the match. — ہم میچ جیت لیں گے۔",
            "She will be studying at 6 PM. — وہ شام 6 بجے پڑھ رہی ہوگی۔",
        ],
        "kinds": [
            {"label": "Future Indefinite Tense", "url": "/tenses/future-tense/indefinite"},
            {"label": "Future Continuous Tense", "url": "/tenses/future-tense/continuous"},
            {"label": "Future Perfect Tense", "url": "/tenses/future-tense/perfect"},
            {"label": "Future Perfect Continuous Tense", "url": "/tenses/future-tense/perfect-continuous"},
        ],
    },
}

TENSE_KINDS_DATA = {
    ("present-tense", "indefinite"): {
        "title": "Present Indefinite Tense (فعلِ حال مطلق)",
        "def_en": "Used for daily habits, routines, and universal facts.",
        "def_ur": "اردو فقرے کے آخر میں تا ہے، تی ہے، تے ہیں، تا ہوں آتا ہے۔",
        "helping_verb": "Do / Does (in Negative & Interrogative)",
        "verb_form": "1st Form of Verb (+ s/es with He, She, It, Singular)",
        "pattern_aff": "Subject + V1 (s/es) + Object",
        "pattern_neg": "Subject + do/does + not + V1 + Object",
        "pattern_int": "Do/Does + Subject + V1 + Object ?",
        "examples": [
            "He plays football. — وہ فٹ بال کھیلتا ہے۔",
            "They do not make noise. — وہ شور نہیں مچاتے ہیں۔",
            "Does she cook food? — کیا وہ کھانا پکاتی ہے؟",
        ],
    },
    ("present-tense", "continuous"): {
        "title": "Present Continuous Tense (فعلِ حال جاری)",
        "def_en": "Used for an action continuing right now at the time of speaking.",
        "def_ur": "اردو فقرے کے آخر میں رہا ہے، رہی ہے، رہے ہیں، رہا ہوں آتا ہے۔",
        "helping_verb": "Is, Am, Are",
        "verb_form": "1st Form + ing (Present Participle)",
        "pattern_aff": "Subject + is/am/are + V1+ing + Object",
        "pattern_neg": "Subject + is/am/are + not + V1+ing + Object",
        "pattern_int": "Is/Am/Are + Subject + V1+ing + Object ?",
        "examples": [
            "I am reading a story. — میں کہانی پڑھ رہا ہوں۔",
            "The boys are running. — لڑکے دوڑ رہے ہیں۔",
            "Is he sleeping? — کیا وہ سو رہا ہے؟",
        ],
    },
    ("present-tense", "perfect"): {
        "title": "Present Perfect Tense (فعلِ حال مکمل)",
        "def_en": "Used for an action completed recently with its effect present now.",
        "def_ur": "اردو فقرے کے آخر میں چکا ہے، چکی ہے، چکے ہیں یا لیا ہے، دیا ہے آتا ہے۔",
        "helping_verb": "Has, Have",
        "verb_form": "3rd Form of Verb (Past Participle)",
        "pattern_aff": "Subject + has/have + V3 + Object",
        "pattern_neg": "Subject + has/have + not + V3 + Object",
        "pattern_int": "Has/Have + Subject + V3 + Object ?",
        "examples": [
            "She has done her homework. — وہ اپنا ہوم ورک کر چکی ہے۔",
            "We have bought a new car. — ہم نے نئی کار خرید لی ہے۔",
            "Have you eaten lunch? — کیا آپ کھانا کھا چکے ہیں؟",
        ],
    },
    ("present-tense", "perfect-continuous"): {
        "title": "Present Perfect Continuous Tense (فعلِ حال مکمل جاری)",
        "def_en": "Used for an action started in the past and still continuing with time.",
        "def_ur": "اردو فقرے میں وقت کے ساتھ رہا ہے، رہی ہے، رہے ہیں آتا ہے (Since / For کا استعمال)۔",
        "helping_verb": "Has been, Have been (with Since / For)",
        "verb_form": "1st Form + ing",
        "pattern_aff": "Subject + has/have + been + V1+ing + Object + since/for + time",
        "pattern_neg": "Subject + has/have + not + been + V1+ing + Object + since/for + time",
        "pattern_int": "Has/Have + Subject + been + V1+ing + Object + since/for + time ?",
        "examples": [
            "It has been raining since morning. — صبح سے بارش ہو رہی ہے۔",
            "I have been studying for two hours. — میں دو گھنٹے سے پڑھ رہا ہوں۔",
            "Has he been waiting for you? — کیا وہ آپ کا انتظار کر رہا ہے؟",
        ],
    },
    ("past-tense", "indefinite"): {
        "title": "Past Indefinite Tense (فعلِ ماضی مطلق)",
        "def_en": "Used for a completed action in the past at a definite or implied time.",
        "def_ur": "اردو فقرے کے آخر میں الف، چھوٹی یہ، بڑی یہ یا تا تھا، تی تھی، تے تھے آتا ہے۔",
        "helping_verb": "Did (in Negative & Interrogative)",
        "verb_form": "2nd Form in Affirmative; 1st Form with Did",
        "pattern_aff": "Subject + V2 + Object",
        "pattern_neg": "Subject + did + not + V1 + Object",
        "pattern_int": "Did + Subject + V1 + Object ?",
        "examples": [
            "He wrote a letter. — اس نے خط لکھا۔",
            "She did not go to market. — وہ بازار نہیں گئی۔",
            "Did they win the race? — کیا وہ دوڑ جیت گئے؟",
        ],
    },
    ("past-tense", "continuous"): {
        "title": "Past Continuous Tense (فعلِ ماضی جاری)",
        "def_en": "Used for an action that was going on at some point in the past.",
        "def_ur": "اردو فقرے کے آخر میں رہا تھا، رہی تھی، رہے تھے آتا ہے۔",
        "helping_verb": "Was, Were",
        "verb_form": "1st Form + ing",
        "pattern_aff": "Subject + was/were + V1+ing + Object",
        "pattern_neg": "Subject + was/were + not + V1+ing + Object",
        "pattern_int": "Was/Were + Subject + V1+ing + Object ?",
        "examples": [
            "We were watching TV. — ہم ٹی وی دیکھ رہے تھے۔",
            "He was not driving fast. — وہ تیز گاڑی نہیں چلا رہا تھا۔",
            "Were you sleeping? — کیا آپ سو رہے تھے؟",
        ],
    },
    ("past-tense", "perfect"): {
        "title": "Past Perfect Tense (فعلِ ماضی مکمل)",
        "def_en": "Used for an action completed before another past action took place.",
        "def_ur": "اردو فقرے کے آخر میں چکا تھا، چکی تھی، چکے تھے آتا ہے۔",
        "helping_verb": "Had",
        "verb_form": "3rd Form of Verb",
        "pattern_aff": "Subject + had + V3 + Object",
        "pattern_neg": "Subject + had + not + V3 + Object",
        "pattern_int": "Had + Subject + V3 + Object ?",
        "examples": [
            "The train had left the station. — ٹرین اسٹیشن سے جا چکی تھی۔",
            "They had not finished dinner. — وہ رات کا کھانا نہیں کھا چکے تھے۔",
            "Had she arrived on time? — کیا وہ وقت پر پہنچ چکی تھی؟",
        ],
    },
    ("past-tense", "perfect-continuous"): {
        "title": "Past Perfect Continuous Tense (فعلِ ماضی مکمل جاری)",
        "def_en": "Used for an action continuing up to a point in the past with duration.",
        "def_ur": "اردو فقرے میں وقت کے ساتھ رہا تھا، رہی تھی، رہے تھے آتا ہے۔",
        "helping_verb": "Had been (with Since / For)",
        "verb_form": "1st Form + ing",
        "pattern_aff": "Subject + had + been + V1+ing + Object + since/for + time",
        "pattern_neg": "Subject + had + not + been + V1+ing + Object + since/for + time",
        "pattern_int": "Had + Subject + been + V1+ing + Object + since/for + time ?",
        "examples": [
            "He had been working there for five years. — وہ وہاں پانچ سال سے کام کر رہا تھا۔",
            "It had been snowing since noon. — دوپہر سے برف باری ہو رہی تھی۔",
            "Had they been practicing long? — کیا وہ کافی دیر سے مشق کر رہے تھے؟",
        ],
    },
    ("future-tense", "indefinite"): {
        "title": "Future Indefinite Tense (فعلِ مستقبل مطلق)",
        "def_en": "Used for an action or decision that will take place in the future.",
        "def_ur": "اردو فقرے کے آخر میں گا، گی، گے آتا ہے۔",
        "helping_verb": "Will, Shall",
        "verb_form": "1st Form of Verb",
        "pattern_aff": "Subject + will/shall + V1 + Object",
        "pattern_neg": "Subject + will/shall + not + V1 + Object",
        "pattern_int": "Will/Shall + Subject + V1 + Object ?",
        "examples": [
            "I will help you. — میں آپ کی مدد کروں گا۔",
            "She will not come today. — وہ آج نہیں آئے گی۔",
            "Will they attend the class? — کیا وہ کلاس میں آئیں گے؟",
        ],
    },
    ("future-tense", "continuous"): {
        "title": "Future Continuous Tense (فعلِ مستقبل جاری)",
        "def_en": "Used for an action that will be in progress at a future time.",
        "def_ur": "اردو فقرے کے آخر میں رہا ہوگا، رہی ہوگی، رہے ہوں گے آتا ہے۔",
        "helping_verb": "Will be, Shall be",
        "verb_form": "1st Form + ing",
        "pattern_aff": "Subject + will/shall + be + V1+ing + Object",
        "pattern_neg": "Subject + will/shall + not + be + V1+ing + Object",
        "pattern_int": "Will/Shall + Subject + be + V1+ing + Object ?",
        "examples": [
            "They will be playing in the evening. — وہ شام کو کھیل رہے ہوں گے۔",
            "I shall not be sleeping then. — میں اس وقت سو نہیں رہا ہوں گا۔",
            "Will she be singing a song? — کیا وہ گانا گا رہی ہوگی؟",
        ],
    },
    ("future-tense", "perfect"): {
        "title": "Future Perfect Tense (فعلِ مستقبل مکمل)",
        "def_en": "Used for an action that will be completed before a specific future time.",
        "def_ur": "اردو فقرے کے آخر میں چکا ہوگا، چکی ہوگی، چکے ہوں گے آتا ہے۔",
        "helping_verb": "Will have, Shall have",
        "verb_form": "3rd Form of Verb",
        "pattern_aff": "Subject + will/shall + have + V3 + Object",
        "pattern_neg": "Subject + will/shall + not + have + V3 + Object",
        "pattern_int": "Will/Shall + Subject + have + V3 + Object ?",
        "examples": [
            "He will have completed the task. — وہ کام مکمل کر چکا ہوگا۔",
            "We shall have reached home. — ہم گھر پہنچ چکے ہوں گے۔",
            "Will they have left by noon? — کیا وہ دوپہر تک جا چکے ہوں گے؟",
        ],
    },
    ("future-tense", "perfect-continuous"): {
        "title": "Future Perfect Continuous Tense (فعلِ مستقبل مکمل جاری)",
        "def_en": "Used for an action continuing up to a future moment with duration.",
        "def_ur": "اردو فقرے میں وقت کے ساتھ رہا ہوگا، رہی ہوگی، رہے ہوں گے آتا ہے۔",
        "helping_verb": "Will have been, Shall have been (with Since / For)",
        "verb_form": "1st Form + ing",
        "pattern_aff": "Subject + will/shall + have + been + V1+ing + Object + since/for + time",
        "pattern_neg": "Subject + will/shall + not + have + been + V1+ing + Object + since/for + time",
        "pattern_int": "Will/Shall + Subject + have + been + V1+ing + Object + since/for + time ?",
        "examples": [
            "She will have been teaching here for ten years. — وہ یہاں دس سال سے پڑھا رہی ہوں گی۔",
            "They will have been living here since 2022. — وہ 2022 سے یہاں رہ رہے ہوں گے۔",
            "Will he have been studying all night? — کیا وہ ساری رات پڑھتا رہا ہوگا؟",
        ],
    },
}

GRAMMAR_TOPICS_DATA = {
    "active-voice": {
        "title": "Active Voice (معروف)",
        "heading_color": HEADING_COLOR_PALETTE["present_tense_ref"],
        "pehchan": "جب فقرے میں Subject (فاعل) خود کام کر رہا ہو تو وہ Active Voice کہلاتا ہے۔",
        "helping_verb": "Tense کے مطابق (do/does, is/am/are, has/have, did, was/were, had, will/shall)",
        "verb_form": "Tense کے مطابق 1st, 2nd یا ing فارم استعمال ہوتی ہے۔",
        "examples": [
            "Ali eats an apple. (علی سیب کھاتا ہے)",
            "Sara writes a letter. (سارہ خط لکھتی ہے)",
            "They play hockey. (وہ ہاکی کھیلتے ہیں)",
            "I read a book. (میں کتاب پڑھتا ہوں)",
        ],
    },
    "passive-voice": {
        "title": "Passive Voice (مجہول)",
        "heading_color": HEADING_COLOR_PALETTE["present_tense_ref"],
        "pehchan": "جب فقرے میں Object (مفعول) پر زور ہو یا کام کرنے والا اہم نہ ہو تو وہ Passive Voice کہلاتا ہے۔",
        "helping_verb": "is/am/are + being, has/have + been, was/were, was/were + being, had + been, will/shall + be",
        "verb_form": "ہمیشہ 3rd Form of Verb (Past Participle) اور Object سے پہلے by آتا ہے۔",
        "examples": [
            "An apple is eaten by Ali.",
            "A letter is written by Sara.",
            "Hockey is played by them.",
            "A book is read by me.",
        ],
    },
    "direct-speech": {
        "title": "Direct Speech (براہِ راست کلام)",
        "heading_color": HEADING_COLOR_PALETTE["present_tense_ref"],
        "pehchan": 'جب بولنے والے کے اصل الفاظ بغیر تبدیلی کے Quotation Marks (" ") میں بیان کیے جائیں۔',
        "helping_verb": "Reporting Verb (says, said, tells, asked) کے بعد عام طور پر comma (,) آتا ہے۔",
        "verb_form": "Reported Speech کے اندر اصل جملے کی verb form برقرار رہتی ہے۔",
        "examples": [
            'He said, "I am busy."',
            'Ali said to me, "Where do you live?"',
            'She said, "I have finished my work."',
            'Teacher said, "Open your books."',
        ],
    },
    "indirect-speech": {
        "title": "Indirect Speech (بالواسطہ کلام)",
        "heading_color": HEADING_COLOR_PALETTE["present_tense_ref"],
        "pehchan": "جب کسی کی بات کا مفہوم اپنے الفاظ میں بیان کیا جائے اور Quotation Marks ہٹا دیے جائیں۔",
        "helping_verb": "that / if / whether اور Reporting Verb past میں ہو تو tense بھی past میں بدلتا ہے۔",
        "verb_form": "Pronoun, Tense اور Time/Place words قاعدے کے مطابق تبدیل ہوتے ہیں۔",
        "examples": [
            "He said that he was busy.",
            "Ali asked me where I lived.",
            "She said that she had finished her work.",
            "Teacher ordered to open the books.",
        ],
    },
}

ALGEBRA_SUBTOPICS = [
    {"slug": "formulas", "title": "Formulas", "url": "/math/algebra/formulas"},
    {"slug": "hcf", "title": "HCF", "url": "/math/algebra/hcf"},
    {"slug": "factorization", "title": "Factorization", "url": "/math/algebra/factorization"},
]

ALGEBRA_FORMULAS_DATA = [
    {
        "num": 1,
        "title": "Square of a Sum",
        "formula": "(a + b)² = a² + 2ab + b²",
        "proof": [
            "LHS = (a + b)²",
            "= (a + b)(a + b)",
            "= a(a + b) + b(a + b)",
            "= a² + ab + ba + b²",
            "= a² + 2ab + b² = RHS (Proved)",
        ],
    },
    {
        "num": 2,
        "title": "Square of a Difference",
        "formula": "(a - b)² = a² - 2ab + b²",
        "proof": [
            "LHS = (a - b)²",
            "= (a - b)(a - b)",
            "= a(a - b) - b(a - b)",
            "= a² - ab - ba + b²",
            "= a² - 2ab + b² = RHS (Proved)",
        ],
    },
    {
        "num": 3,
        "title": "Difference of Two Squares",
        "formula": "a² - b² = (a + b)(a - b)",
        "proof": [
            "RHS = (a + b)(a - b)",
            "= a(a - b) + b(a - b)",
            "= a² - ab + ba - b²",
            "= a² - b² = LHS (Proved)",
        ],
    },
    {
        "num": 4,
        "title": "Sum of Two Squares (Form 1)",
        "formula": "a² + b² = (a + b)² - 2ab",
        "proof": [
            "We know: (a + b)² = a² + 2ab + b²",
            "Subtract 2ab from both sides:",
            "(a + b)² - 2ab = a² + b²",
            "Therefore, a² + b² = (a + b)² - 2ab (Proved)",
        ],
    },
    {
        "num": 5,
        "title": "Sum of Two Squares (Form 2)",
        "formula": "a² + b² = (a - b)² + 2ab",
        "proof": [
            "We know: (a - b)² = a² - 2ab + b²",
            "Add 2ab to both sides:",
            "(a - b)² + 2ab = a² + b²",
            "Therefore, a² + b² = (a - b)² + 2ab (Proved)",
        ],
    },
    {
        "num": 6,
        "title": "Addition of Squares of Sum & Difference",
        "formula": "(a + b)² + (a - b)² = 2(a² + b²)",
        "proof": [
            "LHS = (a² + 2ab + b²) + (a² - 2ab + b²)",
            "= a² + a² + 2ab - 2ab + b² + b²",
            "= 2a² + 2b²",
            "= 2(a² + b²) = RHS (Proved)",
        ],
    },
    {
        "num": 7,
        "title": "Subtraction of Squares of Sum & Difference",
        "formula": "(a + b)² - (a - b)² = 4ab",
        "proof": [
            "LHS = (a² + 2ab + b²) - (a² - 2ab + b²)",
            "= a² + 2ab + b² - a² + 2ab - b²",
            "= 2ab + 2ab",
            "= 4ab = RHS (Proved)",
        ],
    },
    {
        "num": 8,
        "title": "Cube of a Sum",
        "formula": "(a + b)³ = a³ + 3a²b + 3ab² + b³",
        "proof": [
            "LHS = (a + b)³ = (a + b)(a + b)²",
            "= (a + b)(a² + 2ab + b²)",
            "= a(a² + 2ab + b²) + b(a² + 2ab + b²)",
            "= a³ + 2a²b + ab² + a²b + 2ab² + b³",
            "= a³ + 3a²b + 3ab² + b³ = RHS (Proved)",
        ],
    },
    {
        "num": 9,
        "title": "Cube of a Difference",
        "formula": "(a - b)³ = a³ - 3a²b + 3ab² - b³",
        "proof": [
            "LHS = (a - b)³ = (a - b)(a - b)²",
            "= (a - b)(a² - 2ab + b²)",
            "= a(a² - 2ab + b²) - b(a² - 2ab + b²)",
            "= a³ - 2a²b + ab² - a²b + 2ab² - b³",
            "= a³ - 3a²b + 3ab² - b³ = RHS (Proved)",
        ],
    },
    {
        "num": 10,
        "title": "Sum of Two Cubes",
        "formula": "a³ + b³ = (a + b)(a² - ab + b²)",
        "proof": [
            "RHS = (a + b)(a² - ab + b²)",
            "= a(a² - ab + b²) + b(a² - ab + b²)",
            "= a³ - a²b + ab² + a²b - ab² + b³",
            "= a³ + b³ = LHS (Proved)",
        ],
    },
    {
        "num": 11,
        "title": "Difference of Two Cubes",
        "formula": "a³ - b³ = (a - b)(a² + ab + b²)",
        "proof": [
            "RHS = (a - b)(a² + ab + b²)",
            "= a(a² + ab + b²) - b(a² + ab + b²)",
            "= a³ + a²b + ab² - a²b - ab² - b³",
            "= a³ - b³ = LHS (Proved)",
        ],
    },
    {
        "num": 12,
        "title": "Square of a Trinomial",
        "formula": "(a + b + c)² = a² + b² + c² + 2ab + 2bc + 2ca",
        "proof": [
            "Let x = (a + b), then LHS = (x + c)²",
            "= x² + 2xc + c²",
            "= (a + b)² + 2(a + b)c + c²",
            "= a² + 2ab + b² + 2ac + 2bc + c²",
            "= a² + b² + c² + 2ab + 2bc + 2ca = RHS (Proved)",
        ],
    },
]

GEOMETRY_ANGLES_DATA = [
    {
        "name": "Zero Angle",
        "urdu_name": "صفر زاویہ",
        "degree": "0°",
        "shape": "zero",
        "definition_en": "An angle measuring exactly 0° where both rays lie on top of each other.",
        "definition_ur": "ایسا زاویہ جو بالکل 0 درجے کا ہو اور دونوں شعاعیں ایک ہی سمت میں ہوں۔",
    },
    {
        "name": "Acute Angle",
        "urdu_name": "حادہ زاویہ",
        "degree": "Less than 90°",
        "shape": "acute",
        "definition_en": "An angle measuring greater than 0° and less than 90°.",
        "definition_ur": "ایسا زاویہ جو 0 درجے سے بڑا اور 90 درجے سے کم ہو۔",
    },
    {
        "name": "Right Angle",
        "urdu_name": "قائمہ زاویہ",
        "degree": "Exactly 90°",
        "shape": "right",
        "definition_en": "An angle measuring exactly 90°, forming a square corner.",
        "definition_ur": "ایسا زاویہ جو بالکل 90 درجے کا ہو۔",
    },
    {
        "name": "Obtuse Angle",
        "urdu_name": "منفرجہ زاویہ",
        "degree": "90° to 180°",
        "shape": "obtuse",
        "definition_en": "An angle measuring greater than 90° and less than 180°.",
        "definition_ur": "ایسا زاویہ جو 90 درجے سے بڑا اور 180 درجے سے کم ہو۔",
    },
    {
        "name": "Straight Angle",
        "urdu_name": "مستقیم زاویہ",
        "degree": "Exactly 180°",
        "shape": "straight",
        "definition_en": "An angle measuring exactly 180°, forming a straight line.",
        "definition_ur": "ایسا زاویہ جو بالکل 180 درجے کا ہو اور ایک سیدھی لکیر بنائے۔",
    },
    {
        "name": "Reflex Angle",
        "urdu_name": "منعکس زاویہ",
        "degree": "180° to 360°",
        "shape": "reflex",
        "definition_en": "An angle measuring greater than 180° and less than 360°.",
        "definition_ur": "ایسا زاویہ جو 180 درجے سے بڑا اور 360 درجے سے کم ہو۔",
    },
    {
        "name": "Complete Angle",
        "urdu_name": "مکمل زاویہ",
        "degree": "Exactly 360°",
        "shape": "complete",
        "definition_en": "An angle formed by one full rotation measuring 360°.",
        "definition_ur": "ایک مکمل چکر سے بننے والا زاویہ جو 360 درجے کا ہوتا ہے۔",
    },
    {
        "name": "Complementary Angles",
        "urdu_name": "متمم زاوئیے",
        "degree": "Sum = 90°",
        "shape": "complementary",
        "definition_en": "Two angles whose sum is equal to 90°.",
        "definition_ur": "ایسے دو زاویے جن کا مجموعہ 90 درجے کے برابر ہو۔",
    },
    {
        "name": "Supplementary Angles",
        "urdu_name": "تکمیلی زاوئیے",
        "degree": "Sum = 180°",
        "shape": "supplementary",
        "definition_en": "Two angles whose sum is equal to 180°.",
        "definition_ur": "ایسے دو زاویے جن کا مجموعہ 180 درجے کے برابر ہو۔",
    },
]

GEOM_SHAPES = [
    {"slug": "square", "name": "Square"},
    {"slug": "rectangle", "name": "Rectangle"},
    {"slug": "triangle", "name": "Triangle"},
    {"slug": "circle", "name": "Circle"},
    {"slug": "parallelogram", "name": "Parallelogram"},
    {"slug": "trapezium", "name": "Trapezium"},
]

GRAPH_CHARTS_DATA = {
    "single-chart": {
        "slug": "single-chart",
        "name": "Single Chart",
        "guide": "Enter numbers or label:value pairs separated by commas to calculate total, average, min, max, and bars.",
        "placeholder": "e.g. Math:85, English:78, Science:92, Urdu:80",
    },
    "graph-chart": {
        "slug": "graph-chart",
        "name": "Graph Chart",
        "guide": "Enter data points separated by commas to inspect values, total, average, and visual bars.",
        "placeholder": "e.g. Mon:15, Tue:25, Wed:20, Thu:35, Fri:30",
    },
    "double-graph-chart": {
        "slug": "double-graph-chart",
        "name": "Double Graph Chart",
        "guide": "Enter two or more values to compare total, average, and difference between highest and lowest values.",
        "placeholder": "e.g. TeamA:45, TeamB:30, TeamC:55, TeamD:25",
    },
    "circle-chart": {
        "slug": "circle-chart",
        "name": "Circle Chart",
        "guide": "Enter category values separated by commas to see percentage shares.",
        "placeholder": "e.g. Food:40, Books:25, Travel:20, Savings:15",
    },
    "pie-chart": {
        "slug": "pie-chart",
        "name": "Pie Chart",
        "guide": "Enter slice values separated by commas to calculate percentage share of each slice.",
        "placeholder": "e.g. Apples:30, Mangoes:50, Bananas:20",
    },
    "bar-chart": {
        "slug": "bar-chart",
        "name": "Bar Chart",
        "guide": "Enter bar values separated by commas to compare bar lengths, total, and average.",
        "placeholder": "e.g. Class5:35, Class6:42, Class7:38, Class8:40",
    },
}

SHAPE_SOLVER_CONFIG = {
    ("area", "square"): {
        "name": "Square",
        "formula": "Area = side × side (s²)",
        "pattern": "Square کی ایک side کی لمبائی کو اسی سے ضرب دیں: Area = side × side.",
        "fields": [{"key": "side", "label": "Side"}],
    },
    ("area", "rectangle"): {
        "name": "Rectangle",
        "formula": "Area = length × width",
        "pattern": "Rectangle کی length اور width کو آپس میں ضرب دیں: Area = length × width.",
        "fields": [
            {"key": "length", "label": "Length"},
            {"key": "width", "label": "Width"},
        ],
    },
    ("area", "triangle"): {
        "name": "Triangle",
        "formula": "Area = ½ × base × height",
        "pattern": "Base اور height کو ضرب دے کر 2 پر تقسیم کریں: Area = 0.5 × base × height.",
        "fields": [
            {"key": "base", "label": "Base"},
            {"key": "height", "label": "Height"},
        ],
    },
    ("area", "circle"): {
        "name": "Circle",
        "formula": "Area = π × r²",
        "pattern": "Radius (r) کا مربع لے کر π (≈ 3.1416) سے ضرب دیں: Area = π × r².",
        "fields": [{"key": "radius", "label": "Radius (r)"}],
    },
    ("area", "parallelogram"): {
        "name": "Parallelogram",
        "formula": "Area = base × height",
        "pattern": "Base اور perpendicular height کو ضرب دیں: Area = base × height.",
        "fields": [
            {"key": "base", "label": "Base"},
            {"key": "height", "label": "Height"},
        ],
    },
    ("area", "trapezium"): {
        "name": "Trapezium",
        "formula": "Area = ½ × (a + b) × h",
        "pattern": "دونوں متوازی اضلاع (a + b) کو جمع کریں، height (h) سے ضرب دیں اور 2 پر تقسیم کریں۔",
        "fields": [
            {"key": "a", "label": "Side a"},
            {"key": "b", "label": "Side b"},
            {"key": "height", "label": "Height (h)"},
        ],
    },
    ("perimeter", "square"): {
        "name": "Square",
        "formula": "Perimeter = 4 × side",
        "pattern": "Square کی چاروں سائیڈز برابر ہوتی ہیں، اس لیے ایک سائیڈ کو 4 سے ضرب دیں۔",
        "fields": [{"key": "side", "label": "Side"}],
    },
    ("perimeter", "rectangle"): {
        "name": "Rectangle",
        "formula": "Perimeter = 2 × (length + width)",
        "pattern": "Length اور width کو جمع کر کے حاصل شدہ رقم کو 2 سے ضرب دیں۔",
        "fields": [
            {"key": "length", "label": "Length"},
            {"key": "width", "label": "Width"},
        ],
    },
    ("perimeter", "triangle"): {
        "name": "Triangle",
        "formula": "Perimeter = a + b + c",
        "pattern": "Triangle کی تینوں سائیڈز کی لمبائی کو جمع کریں: a + b + c.",
        "fields": [
            {"key": "side1", "label": "Side a"},
            {"key": "side2", "label": "Side b"},
            {"key": "side3", "label": "Side c"},
        ],
    },
    ("perimeter", "circle"): {
        "name": "Circle",
        "formula": "Circumference = 2 × π × r",
        "pattern": "Radius (r) کو 2 اور π (≈ 3.1416) سے ضرب دیں۔",
        "fields": [{"key": "radius", "label": "Radius (r)"}],
    },
    ("perimeter", "parallelogram"): {
        "name": "Parallelogram",
        "formula": "Perimeter = 2 × (a + b)",
        "pattern": "دو ساتھ والی سائیڈز (a + b) کو جمع کر کے 2 سے ضرب دیں۔",
        "fields": [
            {"key": "sideA", "label": "Side a"},
            {"key": "sideB", "label": "Side b"},
        ],
    },
    ("perimeter", "trapezium"): {
        "name": "Trapezium",
        "formula": "Perimeter = a + b + c + d",
        "pattern": "Trapezium کی چاروں سائیڈز کو جمع کریں: a + b + c + d.",
        "fields": [
            {"key": "s1", "label": "Side a"},
            {"key": "s2", "label": "Side b"},
            {"key": "s3", "label": "Side c"},
            {"key": "s4", "label": "Side d"},
        ],
    },
}

WORD_RELATIONS_BANK = {
    "happy": {
        "en": "Feeling or showing pleasure or contentment.",
        "ur": "خوش / مسرور",
        "syn": ["joyful", "cheerful", "delighted", "glad", "content"],
        "ant": ["sad", "unhappy", "sorrowful", "gloomy", "miserable"],
    },
    "sad": {
        "en": "Feeling or showing sorrow or unhappiness.",
        "ur": "اداس / غمگین",
        "syn": ["unhappy", "sorrowful", "gloomy", "melancholy", "downcast"],
        "ant": ["happy", "joyful", "cheerful", "glad", "delighted"],
    },
    "big": {
        "en": "Of considerable size, extent, or intensity.",
        "ur": "بڑا / جسیم",
        "syn": ["large", "huge", "enormous", "giant", "massive"],
        "ant": ["small", "little", "tiny", "mini", "petite"],
    },
    "large": {
        "en": "Greater than average in size or quantity.",
        "ur": "بڑا / وسیع",
        "syn": ["big", "huge", "enormous", "vast", "massive"],
        "ant": ["small", "little", "tiny", "compact", "minute"],
    },
    "small": {
        "en": "Of a size that is less than normal or usual.",
        "ur": "چھوٹا / ننھا",
        "syn": ["little", "tiny", "mini", "compact", "petite"],
        "ant": ["big", "large", "huge", "enormous", "giant"],
    },
    "little": {
        "en": "Small in size, amount, or degree.",
        "ur": "تھوڑا / چھوٹا",
        "syn": ["small", "tiny", "mini", "petite", "minute"],
        "ant": ["big", "large", "huge", "giant", "enormous"],
    },
    "tiny": {
        "en": "Very small in size.",
        "ur": "ننھا سا / بہت چھوٹا",
        "syn": ["little", "small", "minute", "mini", "microscopic"],
        "ant": ["huge", "giant", "enormous", "massive", "big"],
    },
    "fast": {
        "en": "Moving or capable of moving at high speed.",
        "ur": "تیز / تیز رفتار",
        "syn": ["quick", "swift", "rapid", "speedy", "brisk"],
        "ant": ["slow", "sluggish", "gradual", "unhurried", "leisurely"],
    },
    "quick": {
        "en": "Moving fast or done with speed.",
        "ur": "تیز / فوری",
        "syn": ["fast", "swift", "rapid", "speedy", "prompt"],
        "ant": ["slow", "sluggish", "delayed", "gradual", "unhurried"],
    },
    "slow": {
        "en": "Moving or operating at a low speed.",
        "ur": "آہستہ / سست",
        "syn": ["unhurried", "gradual", "leisurely", "sluggish", "crawling"],
        "ant": ["fast", "quick", "swift", "rapid", "speedy"],
    },
    "smart": {
        "en": "Having or showing quick intelligence and good judgment.",
        "ur": "ذہین / سمجھدار",
        "syn": ["clever", "bright", "intelligent", "sharp", "wise"],
        "ant": ["dull", "foolish", "unwise", "ignorant", "silly"],
    },
    "intelligent": {
        "en": "Having or showing the ability to learn and understand easily.",
        "ur": "ذہین / عقلمند",
        "syn": ["smart", "clever", "bright", "brilliant", "wise"],
        "ant": ["foolish", "dull", "ignorant", "unwise", "dense"],
    },
    "good": {
        "en": "To be desired or approved of; of high quality.",
        "ur": "اچھا / بہترین",
        "syn": ["great", "fine", "nice", "excellent", "wonderful"],
        "ant": ["bad", "poor", "awful", "terrible", "inferior"],
    },
    "bad": {
        "en": "Of poor quality or low standard; unpleasant.",
        "ur": "برا / خراب",
        "syn": ["poor", "awful", "terrible", "harmful", "dreadful"],
        "ant": ["good", "great", "excellent", "wonderful", "fine"],
    },
    "strong": {
        "en": "Having great physical power or strength.",
        "ur": "مضبوط / طاقتور",
        "syn": ["powerful", "sturdy", "mighty", "tough", "solid"],
        "ant": ["weak", "frail", "feeble", "fragile", "delicate"],
    },
    "weak": {
        "en": "Lacking the power to perform physically demanding tasks.",
        "ur": "کمزور",
        "syn": ["frail", "feeble", "fragile", "delicate", "faint"],
        "ant": ["strong", "powerful", "sturdy", "mighty", "tough"],
    },
    "hot": {
        "en": "Having a high degree of heat or a high temperature.",
        "ur": "گرم",
        "syn": ["warm", "fiery", "scorching", "boiling", "heated"],
        "ant": ["cold", "chilly", "icy", "freezing", "cool"],
    },
    "cold": {
        "en": "Of or at a low temperature.",
        "ur": "ٹھنڈا / سرد",
        "syn": ["chilly", "icy", "freezing", "cool", "frigid"],
        "ant": ["hot", "warm", "heated", "boiling", "scorching"],
    },
    "start": {
        "en": "Begin or be reckoned from a particular point in time.",
        "ur": "شروع کرنا / آغاز",
        "syn": ["begin", "commence", "launch", "open", "initiate"],
        "ant": ["end", "finish", "stop", "conclude", "close"],
    },
    "begin": {
        "en": "Start; perform or undergo the first part of an action.",
        "ur": "شروع کرنا",
        "syn": ["start", "commence", "initiate", "launch", "open"],
        "ant": ["end", "finish", "conclude", "stop", "terminate"],
    },
    "end": {
        "en": "A final part of something, especially a period of time or an activity.",
        "ur": "ختم کرنا / انجام",
        "syn": ["finish", "stop", "conclude", "close", "complete"],
        "ant": ["start", "begin", "commence", "open", "launch"],
    },
    "love": {
        "en": "An intense feeling of deep affection.",
        "ur": "محبت / پیار",
        "syn": ["adore", "cherish", "treasure", "care for", "admire"],
        "ant": ["hate", "dislike", "detest", "loathe", "abhor"],
    },
    "hate": {
        "en": "Feel intense or passionate dislike for someone or something.",
        "ur": "نفرت کرنا",
        "syn": ["dislike", "detest", "loathe", "abhor", "despise"],
        "ant": ["love", "adore", "cherish", "like", "admire"],
    },
    "rich": {
        "en": "Having wealth or great resources.",
        "ur": "امیر / دولت مند",
        "syn": ["wealthy", "affluent", "prosperous", "well-off", "opulent"],
        "ant": ["poor", "needy", "impoverished", "destitute", "penniless"],
    },
    "poor": {
        "en": "Lacking sufficient money to live at a standard considered comfortable.",
        "ur": "غریب / نادار",
        "syn": ["needy", "impoverished", "destitute", "penniless", "underprivileged"],
        "ant": ["rich", "wealthy", "affluent", "prosperous", "well-off"],
    },
    "clean": {
        "en": "Free from dirt, marks, or unwanted matter.",
        "ur": "صاف / ستھرا",
        "syn": ["neat", "tidy", "spotless", "pure", "fresh"],
        "ant": ["dirty", "messy", "filthy", "soiled", "unclean"],
    },
    "dirty": {
        "en": "Covered or marked with an unclean substance.",
        "ur": "گندا / میلا",
        "syn": ["messy", "filthy", "soiled", "grimy", "unclean"],
        "ant": ["clean", "neat", "tidy", "spotless", "pure"],
    },
    "easy": {
        "en": "Achieved without great effort; presenting few difficulties.",
        "ur": "آسان",
        "syn": ["simple", "effortless", "plain", "clear", "smooth"],
        "ant": ["hard", "difficult", "tough", "challenging", "complex"],
    },
    "hard": {
        "en": "Solid, firm, and rigid; requiring a great deal of endurance or effort.",
        "ur": "سخت / محنت",
        "syn": ["difficult", "tough", "challenging", "firm", "solid"],
        "ant": ["easy", "simple", "soft", "effortless", "gentle"],
    },
    "difficult": {
        "en": "Needing much effort or skill to accomplish or understand.",
        "ur": "مشکل",
        "syn": ["hard", "tough", "challenging", "complex", "demanding"],
        "ant": ["easy", "simple", "effortless", "clear", "smooth"],
    },
}

EN_EXACT_PHRASES = {
    "what is your name": "آپ کا نام کیا ہے؟",
    "what is your name?": "آپ کا نام کیا ہے؟",
    "what's your name": "آپ کا نام کیا ہے؟",
    "what's your name?": "آپ کا نام کیا ہے؟",
    "how are you": "آپ کیسے ہیں؟",
    "how are you?": "آپ کیسے ہیں؟",
    "where do you live": "آپ کہاں رہتے ہیں؟",
    "where do you live?": "آپ کہاں رہتے ہیں؟",
    "what is this": "یہ کیا ہے؟",
    "what is this?": "یہ کیا ہے؟",
    "what is that": "وہ کیا ہے؟",
    "what is that?": "وہ کیا ہے؟",
    "who are you": "آپ کون ہیں؟",
    "who are you?": "آپ کون ہیں؟",
    "good morning": "صبح بخیر",
    "good afternoon": "سہ پہر بخیر",
    "good evening": "شام بخیر",
    "good night": "شب بخیر",
    "thank you": "شکریہ",
    "i love pakistan": "مجھے پاکستان سے پیار ہے",
    "i am a student": "میں ایک طالب علم ہوں",
    "i am a girl": "میں ایک لڑکی ہوں",
    "i am a boy": "میں ایک لڑکا ہوں",
}

EN_TO_UR_WORDS = {
    "what": "کیا",
    "is": "ہے",
    "are": "ہیں",
    "am": "ہوں",
    "was": "تھا",
    "were": "تھے",
    "your": "آپ کا",
    "my": "میرا",
    "his": "اس کا",
    "her": "اس کا",
    "our": "ہمارا",
    "their": "ان کا",
    "name": "نام",
    "i": "میں",
    "we": "ہم",
    "you": "آپ",
    "he": "وہ",
    "she": "وہ",
    "it": "یہ",
    "this": "یہ",
    "that": "وہ",
    "how": "کیسے",
    "where": "کہاں",
    "when": "کب",
    "why": "کیوں",
    "who": "کون",
    "hello": "السلام علیکم",
    "hi": "ہیلو",
    "good": "اچھا",
    "morning": "صبح",
    "evening": "شام",
    "night": "رات",
    "book": "کتاب",
    "books": "کتابیں",
    "school": "اسکول",
    "college": "کالج",
    "teacher": "استاد",
    "student": "طالب علم",
    "students": "طلباء",
    "water": "پانی",
    "food": "کھانا",
    "mother": "ماں",
    "father": "باپ",
    "brother": "بھائی",
    "sister": "بہن",
    "friend": "دوست",
    "friends": "دوست",
    "sun": "سورج",
    "moon": "چاند",
    "star": "ستارہ",
    "stars": "ستارے",
    "tree": "درخت",
    "trees": "درخت",
    "garden": "باغ",
    "house": "گھر",
    "home": "گھر",
    "city": "شہر",
    "country": "ملک",
    "pakistan": "پاکستان",
    "islamabad": "اسلام آباد",
    "lahore": "لاہور",
    "karachi": "کراچی",
    "pen": "قلم",
    "paper": "کاغذ",
    "class": "جماعت",
    "grade": "درجہ",
    "read": "پڑھنا",
    "write": "لکھنا",
    "play": "کھیلنا",
    "eat": "کھانا",
    "drink": "پینا",
    "go": "جانا",
    "come": "آنا",
    "sleep": "سونا",
    "run": "دوڑنا",
    "walk": "چلنا",
    "learn": "سیکھنا",
    "teach": "پڑھانا",
    "listen": "سننا",
    "speak": "بولنا",
    "happy": "خوش",
    "sad": "اداس",
    "big": "بڑا",
    "small": "چھوٹا",
    "hot": "گرم",
    "cold": "ٹھنڈا",
    "new": "نیا",
    "old": "پرانا",
    "today": "آج",
    "tomorrow": "کل",
    "yesterday": "گزشتہ کل",
    "love": "محبت",
    "like": "پسند",
    "peace": "امن",
    "truth": "سچ",
    "honesty": "ایمانداری",
    "hardwork": "محنت",
    "hard": "محنت",
    "work": "کام",
    "time": "وقت",
    "day": "دن",
    "week": "ہفتہ",
    "month": "مہینہ",
    "year": "سال",
    "boy": "لڑکا",
    "boys": "لڑکے",
    "girl": "لڑکی",
    "girls": "لڑکیاں",
    "man": "آدمی",
    "woman": "عورت",
    "child": "بچہ",
    "children": "بچے",
    "bird": "پرندہ",
    "birds": "پرندے",
    "cat": "بلی",
    "dog": "کتا",
    "apple": "سیب",
    "mango": "آم",
    "flower": "پھول",
    "flowers": "پھول",
    "river": "دریا",
    "mountain": "پہاڑ",
    "sky": "آسمان",
    "earth": "زمین",
    "light": "روشنی",
    "dark": "اندھیرا",
    "fine": "ٹھیک",
    "nice": "اچھا",
    "sweet": "میٹھا",
    "live": "رہنا",
    "do": "کرتے",
}

UR_TO_EN_WORDS = {v: k.capitalize() for k, v in EN_TO_UR_WORDS.items()}
UR_TO_EN_WORDS.update(
    {
        "میرا": "My",
        "میرے": "My",
        "میری": "My",
        "میں": "I",
        "ہم": "We",
        "تم": "You",
        "تمہارا": "Your",
        "آپ": "You",
        "آپ کا": "Your",
        "وہ": "He / She / They",
        "یہ": "This",
        "کیا": "What",
        "کون": "Who",
        "کہاں": "Where",
        "کب": "When",
        "کیوں": "Why",
        "کیسے": "How",
        "ہے": "is",
        "ہیں": "are",
        "ہوں": "am",
        "تھا": "was",
        "تھی": "was",
        "تھے": "were",
        "گا": "will",
        "گی": "will",
        "گے": "will",
        "اور": "and",
        "یا": "or",
        "لیکن": "but",
        "نہیں": "no / not",
        "ہاں": "yes",
        "شکریہ": "Thank you",
        "مہربانی": "Please",
        "پڑھتا": "reads",
        "پڑھتی": "reads",
        "پڑھتے": "read",
        "لکھتا": "writes",
        "لکھتی": "writes",
        "لکھتے": "write",
        "کھیلتا": "plays",
        "کھیلتی": "plays",
        "کھیلتے": "play",
        "جاتا": "goes",
        "جاتی": "goes",
        "جاتے": "go",
        "آتا": "comes",
        "آتی": "comes",
        "آتے": "come",
        "کھاتا": "eats",
        "کھاتی": "eats",
        "کھاتے": "eat",
        "پیتا": "drinks",
        "پیتی": "drinks",
        "پیتے": "drink",
        "سوتا": "sleeps",
        "سوتی": "sleeps",
        "سوتے": "sleep",
        "خوبصورت": "beautiful",
        "ذہین": "intelligent / smart",
        "محنتی": "hardworking",
        "سبز": "green",
        "لال": "red",
        "نیلا": "blue",
        "سفید": "white",
        "کالا": "black",
        "پیلا": "yellow",
        "دنیا": "world",
        "علم": "knowledge",
        "تعلیم": "education",
        "سبق": "lesson",
        "امتحان": "exam",
        "سوال": "question",
        "جواب": "answer",
        "نام": "name",
    }
)

GK_ESSAYS_BANK = {
    "quaid": (
        "Quaid-e-Azam Muhammad Ali Jinnah (قائدِ اعظم محمد علی جناح)\n\n"
        "1. Introduction (تعارف):\n"
        "Quaid-e-Azam Muhammad Ali Jinnah was the founder of Pakistan and a great statesman. "
        "He was born on 25 December 1876 in Karachi.\n\n"
        "2. Education & Early Career (تعلیم اور ابتدائی زندگی):\n"
        "He received his early education in Karachi and Bombay, and later studied law at Lincoln's Inn in London. "
        "He became a brilliant barrister known for his honesty, discipline, and sharp legal mind.\n\n"
        "3. Struggle for Pakistan (تحریکِ پاکستان):\n"
        "He led the All-India Muslim League and united the Muslims of South Asia under the motto "
        "'Unity, Faith, and Discipline' (اتحاد، یقین، تنظیم). His tireless leadership made the creation of Pakistan possible on 14 August 1947.\n\n"
        "4. Conclusion (نتیجہ):\n"
        "Quaid-e-Azam became the first Governor-General of Pakistan and passed away on 11 September 1948. "
        "We should follow his principles of hard work, integrity, and unity to build a strong Pakistan."
    ),
    "pakistan": (
        "Pakistan (پاکستان)\n\n"
        "1. Introduction:\n"
        "Pakistan is an independent country in South Asia, founded on 14 August 1947 under the leadership of Quaid-e-Azam Muhammad Ali Jinnah.\n\n"
        "2. Key Facts:\n"
        "• Capital: Islamabad\n"
        "• National Language: Urdu\n"
        "• Provinces: Punjab, Sindh, Khyber Pakhtunkhwa, and Balochistan (plus Gilgit-Baltistan and Azad Kashmir)\n\n"
        "3. Geography & Culture:\n"
        "Pakistan has snow-capped mountains in the north, fertile plains along the Indus River, deserts, and a coastline along the Arabian Sea."
    ),
    "islamabad": (
        "Islamabad (اسلام آباد)\n\n"
        "1. Introduction:\n"
        "Islamabad is the capital city of Pakistan, situated near the scenic Margalla Hills.\n\n"
        "2. Key Details:\n"
        "It is known as a clean, green, and well-planned city with landmarks like Faisal Mosque, Pakistan Monument, and Daman-e-Koh."
    ),
    "lahore": (
        "Lahore (لاہور)\n\n"
        "1. Introduction:\n"
        "Lahore is the provincial capital of Punjab and a historic cultural hub of Pakistan.\n\n"
        "2. Key Details:\n"
        "Famous for Badshahi Mosque, Lahore Fort, Minar-e-Pakistan, gardens, and rich food and literature."
    ),
    "karachi": (
        "Karachi (کراچی)\n\n"
        "1. Introduction:\n"
        "Karachi is the largest city and main economic and port hub of Pakistan along the Arabian Sea.\n\n"
        "2. Key Details:\n"
        "It is also the birthplace of Quaid-e-Azam Muhammad Ali Jinnah and home to his mausoleum (Mazar-e-Quaid)."
    ),
}


def _safe_file_path(filename):
    """Ensure resolved path stays strictly inside UPLOAD_FOLDER."""
    if not filename or not isinstance(filename, str):
        return None
    clean_name = os.path.basename(filename)
    if clean_name != filename or clean_name in {"", ".", ".."}:
        return None
    full_path = os.path.abspath(os.path.join(UPLOAD_FOLDER, clean_name))
    base_path = os.path.abspath(UPLOAD_FOLDER)
    if os.path.commonpath([base_path, full_path]) != base_path:
        return None
    return full_path


def _extract_input_value(field_name, payload=None):
    """Safely read string input from form data or JSON payload."""
    form_val = request.form.get(field_name)
    if isinstance(form_val, str) and form_val.strip():
        return form_val.strip()
    if isinstance(payload, dict):
        json_val = payload.get(field_name)
        if isinstance(json_val, str) and json_val.strip():
            return json_val.strip()
        if isinstance(json_val, (int, float)):
            return str(json_val)
    return ""


def get_uploaded_files():
    if not os.path.isdir(UPLOAD_FOLDER):
        return []
    files = []
    for f in sorted(os.listdir(UPLOAD_FOLDER)):
        path = _safe_file_path(f)
        if path and os.path.isfile(path):
            files.append(f)
    return files


def pop_current_session_uploads():
    current_files = session.pop("just_uploaded", [])
    if not isinstance(current_files, list):
        return []
    valid_files = []
    for f in current_files:
        path = _safe_file_path(f)
        if path and os.path.isfile(path):
            valid_files.append(os.path.basename(f))
    return valid_files


def get_active_upload_file(uploaded_files):
    active = session.get("active_upload_file")
    path = _safe_file_path(active)
    if path and os.path.isfile(path):
        return os.path.basename(active)
    if uploaded_files:
        return uploaded_files[-1]
    return None


def is_clean_readable_text(text):
    if not text:
        return False
    printable = sum(1 for ch in text if ch.isprintable())
    return (printable / max(len(text), 1)) > 0.85


def extract_pdf_text(file_path):
    try:
        from pypdf import PdfReader

        reader = PdfReader(file_path)
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
        joined = "\n".join(p for p in pages if p)
        return joined if is_clean_readable_text(joined) else ""
    except Exception:
        return ""


def get_listening_source_text(uploaded_files):
    active_file = get_active_upload_file(uploaded_files)
    if active_file and active_file.lower().endswith(".pdf"):
        safe_path = _safe_file_path(active_file)
        if safe_path:
            extracted = extract_pdf_text(safe_path)
            if extracted:
                return extracted[:1500]
    return LISTENING_PROMPT["passage"]


def answer_from_context_text(query, context_text):
    clean_ctx = re.sub(r"\s+", " ", context_text or "").strip()
    if not clean_ctx:
        return ""
    sents = [
        s.strip()
        for s in re.split(r"(?<=[.!?।])\s+", clean_ctx)
        if len(s.strip()) >= 10
    ]
    if not sents:
        return clean_ctx[:400]
    summary_lines = sents[:4]
    return "Uploaded File Summary:\n• " + "\n• ".join(summary_lines)


def summarize_uploaded_file(uploaded_files):
    active_file = get_active_upload_file(uploaded_files)
    if not active_file:
        return "Abhi koi file upload nahi hui."
    latest_path = _safe_file_path(active_file)
    if not latest_path:
        return "Uploaded file ka path invalid hai."
    if active_file.lower().endswith(".pdf"):
        ai_summary, _ = _call_gemini_text(
            "Summarize this uploaded PDF clearly in bullet points with simple English and easy Urdu notes.",
            system_instruction="You are a helpful school tutor summarizing study PDFs.",
            pdf_path=latest_path,
        )
        if ai_summary:
            return ai_summary

        extracted = extract_pdf_text(latest_path)
        if extracted:
            ans = answer_from_context_text("summary", extracted)
            if ans:
                return ans
        return (
            f"'{active_file}' se plain text nahi parha ja saka. "
            "Terminal mein `pip install pypdf` chala kar server restart karein."
        )
    return "Yeh ek image file hai."


def build_listening_mistake_feedback(
    student_answer, spoken_transcript, uploaded_files
):
    combined = " ".join(
        x.strip() for x in [spoken_transcript, student_answer] if x and x.strip()
    ).strip()
    source_text = get_listening_source_text(uploaded_files)
    reference_lines = [
        re.sub(r"\s+", " ", s).strip(" -•*")
        for s in re.split(r"(?<=[.!?।])\s+|\n+", source_text)
        if len(s.strip()) >= 8 and is_clean_readable_text(s.strip())
    ][:2]

    if combined:
        ai_fb, _ = _call_gemini_text(
            f"Reference text: {source_text[:800]}\nStudent spoken/typed attempt: {combined}\n"
            "Give brief, encouraging mistake/pronunciation/grammar feedback and show the correct reference.",
            system_instruction="You are a friendly English listening & speaking tutor.",
        )
        if ai_fb:
            return ai_fb

    if not combined:
        base_msg = (
            "Error / Mistake Report:\n"
            "• Mic sunane ke dauran koi awaaz ya alfaaz darj nahi huay.\n"
            "• Mic dabane ke baad saaf aur thori tez awaaz mein bolen ya "
            "parhein, phir Stop dabayein."
        )
    else:
        issues = []
        if len(combined.split()) < 3:
            issues.append(
                "Bolne ya sunane ke dauran alfaaz bohat kam darj huay—poora "
                "jumla wazeh bol kar dobara koshish karein."
            )
        if re.search(r"\b(um+|uh+|er+|ah+)\b", combined.lower()):
            issues.append(
                "Bolne ke dauran 'um/uh' jaisay rukawat wale alfaaz aaye—bina "
                "rukawat saaf bolne ki mashq karein."
            )
        if reference_lines:
            ref_tokens = {
                re.sub(r"[^\w]+", "", w.lower())
                for w in " ".join(reference_lines).split()
                if len(w) >= 4
            }
            user_tokens = {
                re.sub(r"[^\w]+", "", w.lower())
                for w in combined.split()
                if len(w) >= 3
            }
            if ref_tokens and not (user_tokens & ref_tokens):
                issues.append(
                    "Sunaye gaye text ke alfaaz aur aap ke bolay gaye alfaaz "
                    "mein farq aaya hai—pronunciation aur alfaaz check karein."
                )
        if not issues:
            issues.append(
                "Koi bara error nahi mila; aakhri alfaaz ki pronunciation aur "
                "stress ko thora aur wazeh kar ke dobara mashq karein."
            )
        base_msg = "Error / Mistake Report:\n• " + "\n• ".join(issues)

    if reference_lines:
        base_msg += "\n\nReference Text:\n• " + " ".join(reference_lines)
    return base_msg


def _format_study_qa_block(num, question, answer_en, answer_ur):
    return (
        f"Question {num}: {question}\n"
        f"Answer:\n"
        f"English: {answer_en}\n"
        f"Urdu: {answer_ur}"
    )


def generate_study_material_text(
    mode, quantity, topic, source_label, uploaded_files
):
    try:
        qty = max(1, min(15, int(quantity)))
    except Exception:
        qty = 4

    raw_mode = (mode or "short").strip().lower()
    mode_map = {
        "short": "short",
        "short_q": "short",
        "short_qa": "short",
        "long": "long",
        "long_q": "long",
        "long_qa": "long",
        "mcq": "mcqs",
        "mcqs": "mcqs",
        "true_false": "truefalse",
        "truefalse": "truefalse",
        "tf": "truefalse",
    }
    clean_mode = mode_map.get(raw_mode, "short")

    active_file = get_active_upload_file(uploaded_files)
    clean_topic = (
        (topic or "").strip()
        or (source_label or "").strip()
        or (active_file or "General Study")
    )
    src_note = f" ({active_file})" if active_file else ""

    pdf_arg = None
    extracted_preview = ""
    if active_file and active_file.lower().endswith(".pdf"):
        p = _safe_file_path(active_file)
        if p and os.path.isfile(p):
            pdf_arg = p
            extracted_preview = (extract_pdf_text(p) or "")[:2500]

    mode_instructions = {
        "short": "Write concise Short Questions and short Answers.",
        "long": "Write detailed Long Questions with structured Answers.",
        "mcqs": "Write Multiple Choice Questions (include A, B, C, D options inside the Question text) and state the correct option in the Answer.",
        "truefalse": "Write True/False statements as Questions and state True or False with a short reason in the Answer.",
    }

    prompt = (
        f"Create {qty} items for topic '{clean_topic}'{src_note}. {mode_instructions[clean_mode]}\n"
        "STRICT FORMAT — repeat this exact structure for every item:\n"
        "Question 1: <question text>\n"
        "Answer:\n"
        "English: <clear English answer>\n"
        "Urdu: <clear Urdu script answer>\n\n"
        "Do NOT add extra headings, markdown **, or intro/outro lines.\n"
        + (f"Reference text:\n{extracted_preview}" if extracted_preview else "")
    )

    ai_text, _ = _call_gemini_text(
        prompt,
        system_instruction="You are a bilingual English-Urdu school tutor. Follow the exact output template strictly.",
        pdf_path=pdf_arg,
    )
    if ai_text and "Question " in ai_text and "English:" in ai_text:
        return ai_text.strip()

    blocks = []
    for i in range(1, qty + 1):
        if clean_mode == "mcqs":
            q = (
                f"Which statement best describes {clean_topic}{src_note}? "
                f"A) Core concept  B) Unrelated item  C) Opposite rule  D) None"
            )
            ans_en = f"Option A is correct because it reflects the main idea of {clean_topic}."
            ans_ur = f"درست جواب A ہے کیونکہ یہ {clean_topic} کے بنیادی مفہوم کو ظاہر کرتا ہے۔"
        elif clean_mode == "truefalse":
            is_true = (i % 2 == 1)
            q = (
                f"{clean_topic}{src_note} is useful for exam preparation. (True / False)"
                if is_true
                else f"{clean_topic}{src_note} has no educational value. (True / False)"
            )
            ans_en = (
                f"True — reviewing {clean_topic} strengthens understanding."
                if is_true
                else f"False — {clean_topic} helps build core knowledge."
            )
            ans_ur = (
                f"درست — {clean_topic} کے مطالعے سے سمجھ مضبوط ہوتی ہے۔"
                if is_true
                else f"غلط — {clean_topic} بنیادی علم بڑھانے میں مدد دیتا ہے۔"
            )
        elif clean_mode == "long":
            q = f"Explain the main concepts, key points, and importance of {clean_topic}{src_note} in detail."
            ans_en = (
                f"{clean_topic} covers core definitions, practical examples, and structured revision points."
            )
            ans_ur = (
                f"{clean_topic} میں بنیادی تعریفات، عملی مثالیں اور امتحان کی تیاری کے اہم نکات شامل ہیں۔"
            )
        else:
            q = f"What is a key point to remember about {clean_topic}{src_note}?"
            ans_en = f"Focus on the main definition and examples of {clean_topic}."
            ans_ur = f"{clean_topic} کی بنیادی تعریف اور مثالوں پر توجہ دیں۔"

        blocks.append(_format_study_qa_block(i, q, ans_en, ans_ur))

    return "\n\n".join(blocks)


def _fetch_datamuse_words(word, is_opposite=False):
    try:
        rel = "ant" if is_opposite else "ml"
        url = (
            f"https://api.datamuse.com/words?rel_{rel}="
            f"{urllib.parse.quote(word)}&max=10"
        )
        req = urllib.request.Request(
            url, headers={"User-Agent": "AnzishTutorApp/1.0"}
        )
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return [
            (item.get("word") or "").strip()
            for item in data
            if isinstance(item, dict) and (item.get("word") or "").strip()
        ]
    except Exception:
        return []


def _fetch_nltk_wordnet_words(word, is_opposite=False):
    try:
        from nltk.corpus import wordnet as wn

        found = []
        for syn in wn.synsets(word):
            for lemma in syn.lemmas():
                if is_opposite:
                    for ant in lemma.antonyms():
                        name = ant.name().replace("_", " ").strip()
                        if name and name not in found:
                            found.append(name)
                else:
                    name = lemma.name().replace("_", " ").strip()
                    if name and name not in found:
                        found.append(name)
        return found
    except Exception:
        return []


def get_five_word_matches(word, mode):
    w = (word or "").strip().lower()
    if not w:
        return ["", "", "", "", ""]
    is_opposite = mode in {"antonymous", "opposite", "antonym"}
    results = []

    entry = WORD_RELATIONS_BANK.get(w)
    if entry:
        source_list = entry["ant"] if is_opposite else entry["syn"]
        for item in source_list:
            if item.lower() != w and item not in results:
                results.append(item)

    if len(results) < 5:
        relation_label = "opposite words (antonyms)" if is_opposite else "similar words (synonyms)"
        ai_words, _ = _call_gemini_text(
            f"Give 5 single English {relation_label} for the word '{w}'. "
            "Return only the 5 words separated by commas, no numbers or explanations.",
            system_instruction="You are a concise English vocabulary helper.",
        )
        if ai_words:
            for part in re.split(r"[,\n]+", ai_words):
                cleaned = re.sub(r"^[\d\-\*\•\)\.\s]+", "", part).strip()
                if cleaned and cleaned.lower() != w and cleaned not in results:
                    results.append(cleaned)
                if len(results) >= 5:
                    break

    if len(results) < 5:
        for item in _fetch_datamuse_words(w, is_opposite=is_opposite):
            if item.lower() != w and item not in results:
                results.append(item)
            if len(results) >= 5:
                break

    if len(results) < 5:
        for item in _fetch_nltk_wordnet_words(w, is_opposite=is_opposite):
            if item.lower() != w and item not in results:
                results.append(item)
            if len(results) >= 5:
                break

    while len(results) < 5:
        results.append("")
    return results[:5]


def generate_five_level_sentences(word):
    w = (word or "").strip()
    if not w:
        return ["", "", "", "", ""]

    ai_out, _ = _call_gemini_text(
        f"Write 5 grammatically correct, natural English sentences using '{w}', one per line, graded from easy to advanced. No numbering or extra text.",
        system_instruction="You are an English grammar teacher.",
    )
    if ai_out:
        lines = [
            re.sub(r"^\s*[\d\-\*\•\)\.]+\s*", "", ln).strip()
            for ln in ai_out.splitlines()
            if ln.strip()
        ]
        if len(lines) >= 5:
            return lines[:5]

    low = w.lower()
    if low in {"sun", "moon", "sky", "rain", "tree", "water", "book", "school"}:
        return [
            f"I see the {low} today.",
            f"The {low} looks bright in the morning.",
            f"Every student learns about the {low} in class.",
            f"When the {low} appears, the whole scene changes.",
            f"Observing the {low} carefully helps us understand nature better.",
        ]

    return [
        f"The word '{w}' is easy to learn.",
        f"She shared a helpful example with '{w}' in class today.",
        f"We practiced using '{w}' during our English grammar lesson.",
        f"Using '{w}' in the right context makes your sentence clear.",
        f"Practicing '{w}' in daily conversation improves both grammar and fluency.",
    ]


def build_word_meaning_payload(word):
    clean = (word or "").strip()
    low = clean.lower()
    if not clean:
        return {
            "word": "",
            "meaning_en": "",
            "meaning_ur": "",
            "similar": ["", "", "", "", ""],
            "opposite": ["", "", "", "", ""],
            "sentences": ["", "", "", "", ""],
        }

    bank_entry = WORD_RELATIONS_BANK.get(low)
    meaning_en = bank_entry["en"] if bank_entry and bank_entry.get("en") else ""
    meaning_ur = (
        bank_entry["ur"]
        if bank_entry and bank_entry.get("ur")
        else EN_TO_UR_WORDS.get(low, "")
    )

    if _GEMINI_CLIENT and not get_quota_status()["stopped"]:
        ai_json_raw, _ = _call_gemini_text(
            f"For the word '{clean}', return ONLY a valid JSON object with keys: "
            '"meaning_en" (short simple English definition), '
            '"meaning_ur" (clear Urdu meaning/translation), '
            '"similar" (list of 5 single English synonyms), '
            '"opposite" (list of 5 single English antonyms), '
            '"sentences" (list of 5 grammatically correct English example sentences from easy to advanced).',
            system_instruction="Output strictly valid JSON without markdown code fences.",
        )
        if ai_json_raw:
            cleaned_json = re.sub(r"^```(?:json)?\s*|\s*```$", "", ai_json_raw.strip())
            match = re.search(r"\{.*\}", cleaned_json, re.DOTALL)
            json_candidate = match.group(0) if match else cleaned_json
            try:
                parsed = json.loads(json_candidate)
                if isinstance(parsed, dict):
                    en_val = (parsed.get("meaning_en") or "").strip()
                    ur_val = (parsed.get("meaning_ur") or "").strip()
                    sim_val = [
                        str(x).strip()
                        for x in (parsed.get("similar") or [])
                        if str(x).strip()
                    ][:5]
                    opp_val = [
                        str(x).strip()
                        for x in (parsed.get("opposite") or [])
                        if str(x).strip()
                    ][:5]
                    sent_val = [
                        str(x).strip()
                        for x in (parsed.get("sentences") or [])
                        if str(x).strip()
                    ][:5]

                    while len(sim_val) < 5:
                        sim_val.append(f"related to {low}")
                    while len(opp_val) < 5:
                        opp_val.append(f"opposite of {low}")
                    while len(sent_val) < 5:
                        sent_val.append(f"I can use '{clean}' correctly in a sentence.")

                    return {
                        "word": clean,
                        "meaning_en": en_val or meaning_en or f"A word with the sense of '{clean}'.",
                        "meaning_ur": ur_val or meaning_ur or f"'{clean}' کا مفہوم",
                        "similar": sim_val,
                        "opposite": opp_val,
                        "sentences": sent_val,
                    }
            except Exception as exc:
                app.logger.warning("Failed to parse Gemini JSON for word '%s': %s", clean, exc)

    if not meaning_ur and clean:
        translated_ur = translate_text_live(clean, "en-to-ur")
        if translated_ur and translated_ur.lower() != low:
            meaning_ur = translated_ur

    if not meaning_en:
        meaning_en = f"A word or expression with the sense of '{clean}'."

    if not meaning_ur:
        meaning_ur = f"'{clean}' کا مفہوم"

    sim_list = []
    opp_list = []
    if bank_entry:
        sim_list = list(bank_entry.get("syn") or [])[:5]
        opp_list = list(bank_entry.get("ant") or [])[:5]

    sim_fallbacks = ["alike", "comparable", "equivalent", "related", "matching"]
    opp_fallbacks = ["contrary", "opposite sense", "reverse", "unlike", "antonym"]
    for i in range(5):
        if i >= len(sim_list) or not sim_list[i]:
            if i < len(sim_list):
                sim_list[i] = f"{sim_fallbacks[i]} to {low}"
            else:
                sim_list.append(f"{sim_fallbacks[i]} to {low}")
        if i >= len(opp_list) or not opp_list[i]:
            if i < len(opp_list):
                opp_list[i] = f"{opp_fallbacks[i]} of {low}"
            else:
                opp_list.append(f"{opp_fallbacks[i]} of {low}")

    low_clean = clean.lower()
    if low_clean in {"sun", "moon", "sky", "rain", "tree", "water", "book", "school"}:
        fallback_sentences = [
            f"I see the {low_clean} today.",
            f"The {low_clean} looks bright in the morning.",
            f"Every student learns about the {low_clean} in class.",
            f"When the {low_clean} appears, the whole scene changes.",
            f"Observing the {low_clean} carefully helps us understand nature better.",
        ]
    else:
        fallback_sentences = [
            f"The word '{clean}' is easy to learn.",
            f"She shared a helpful example with '{clean}' in class today.",
            f"We practiced using '{clean}' during our English grammar lesson.",
            f"Using '{clean}' in the right context makes your sentence clear.",
            f"Practicing '{clean}' in daily conversation improves both grammar and fluency.",
        ]

    return {
        "word": clean,
        "meaning_en": meaning_en,
        "meaning_ur": meaning_ur,
        "similar": sim_list[:5],
        "opposite": opp_list[:5],
        "sentences": fallback_sentences[:5],
    }


def _translate_via_mymemory(text, langpair):
    try:
        q = urllib.parse.quote(text)
        url = (
            f"https://api.mymemory.translated.net/get?q={q}&langpair={langpair}"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        translated = (
            (data.get("responseData") or {}).get("translatedText") or ""
        ).strip()
        if translated and "MYMEMORY WARNING" not in translated.upper():
            return translated
    except Exception:
        pass
    return ""


def _en_to_ur_rule_sentence(raw):
    clean = re.sub(r"\s+", " ", (raw or "").strip())
    low = clean.lower().strip()
    has_q = clean.endswith("?")
    low_no_q = low.rstrip("?.!").strip()

    if low_no_q in EN_EXACT_PHRASES:
        return EN_EXACT_PHRASES[low_no_q]

    words = re.findall(r"[a-zA-Z']+", low_no_q)
    if words:
        mapped = [EN_TO_UR_WORDS.get(tok, tok) for tok in words]
        out = " ".join(mapped)
        if has_q and not out.endswith("؟"):
            out += "؟"
        return out
    return clean


def _ur_to_en_rule_sentence(raw):
    clean = re.sub(r"\s+", " ", (raw or "").strip())
    if not clean:
        return ""
    if clean in UR_TO_EN_WORDS:
        return UR_TO_EN_WORDS[clean]

    tokens = clean.split()
    mapped = []
    i = 0
    while i < len(tokens):
        if i + 1 < len(tokens):
            pair = f"{tokens[i]} {tokens[i + 1]}"
            if pair in UR_TO_EN_WORDS:
                mapped.append(UR_TO_EN_WORDS[pair])
                i += 2
                continue
        tok = tokens[i]
        mapped.append(UR_TO_EN_WORDS.get(tok, tok))
        i += 1
    return " ".join(mapped)


def translate_text_live(text, direction):
    clean = (text or "").strip()
    if not clean:
        return ""
    d = (direction or "en-to-ur").strip().lower()
    if d == "ur-to-en":
        rule_out = _ur_to_en_rule_sentence(clean)
        if rule_out and rule_out != clean:
            return rule_out
        api_out = _translate_via_mymemory(clean, "ur|en")
        return api_out or rule_out

    rule_out = _en_to_ur_rule_sentence(clean)
    if rule_out and rule_out != clean:
        return rule_out
    api_out = _translate_via_mymemory(clean, "en|ur")
    return api_out or rule_out


def explain_future_indefinite():
    return (
        "Future Indefinite Tense (Simple Future):\n"
        "• Kab istemal hota hai: Aane wale waqt mein kisi aam kaam, waade, ya irade ke liye.\n"
        "• Positive Formula: Subject + will/shall + 1st form of verb + Object\n"
        "  - I will help you tomorrow. (Main kal aapki madad karunga.)\n"
        "• Negative Formula: Subject + will/shall + not + 1st form of verb + Object\n"
        "  - He will not come today. (Wo aaj nahi aayega.)\n"
        "• Interrogative Formula: Will/Shall + Subject + 1st form of verb + Object + ?\n"
        "  - Will they play the match? (Kya wo match khelenge?)"
    )


def explain_future_tense():
    return (
        "Future Tense (Aane Wala Waqt):\n"
        "• Kab istemal hota hai: Jo kaam aage hoga ya karne ka irada/waada ho.\n"
        "• Formula (Simple): Subject + will/shall + Verb (1st form) + Object\n"
        "• Misaal: I will study for the test tonight. (Main aaj raat test ke liye parhunga.)\n"
        "• Misaal: It will rain tomorrow. (Kal barish hogi.)"
    )


def explain_past_tense():
    return (
        "Past Tense (Guzra Hua Waqt):\n"
        "• Kab istemal hota hai: Jo kaam pehle ho chuka ho ya kal/kuch waqt pehle hua ho.\n"
        "• Formula (Simple): Subject + Verb (2nd form) + Object\n"
        "• Misaal: He finished his homework. (Us ne apna homework mukammal kar liya.)\n"
        "• Misaal: We visited the zoo yesterday. (Hum kal zoo gaye thay.)"
    )


def explain_present_tense():
    return (
        "Present Tense (Maujooda Waqt):\n"
        "• Kab istemal hota hai: Jo kaam abhi hota hai, rozana ki aadat ho, ya haqeeqat ho.\n"
        "• Formula (Simple): Subject + Verb (1st form + s/es for he/she/it) + Object\n"
        "• Misaal: She writes neatly. (Wo saaf likhti hai.)\n"
        "• Misaal: They play football every evening. (Wo har shaam football khelte hain.)"
    )


def explain_tenses():
    return (
        "English mein Tenses ka matlab hai waqt (time)—ke kaam kab hua:\n"
        "1. Present Tense: Jo kaam abhi hota hai ya aadat ho (I read daily).\n"
        "2. Past Tense: Jo kaam pehle ho chuka ho (I read yesterday).\n"
        "3. Future Tense: Jo kaam aage hoga (I will read tomorrow)."
    )


def provinces_culture_guide():
    return (
        "Pakistan ke Soobay aur Saqafat:\n"
        "• Punjab: Bhangra, Dhamal, Basant/mela culture, Punjabi & Saraiki.\n"
        "• Sindh: Ajrak, Sindhi Topi, Sufi traditions, Sindhi.\n"
        "• Khyber Pakhtunkhwa (KPK): Khattak dance, hospitality, Pashto & Hindko.\n"
        "• Balochistan: Balochi/Brahvi traditions, handicrafts, rich landscapes."
    )


def reply_by_topic(topic_key, uploaded_files):
    if topic_key == "future_indefinite":
        return explain_future_indefinite()
    if topic_key == "future_tense":
        return explain_future_tense()
    if topic_key == "past_tense":
        return explain_past_tense()
    if topic_key == "present_tense":
        return explain_present_tense()
    if topic_key == "tenses":
        return explain_tenses()
    if topic_key == "summary":
        return summarize_uploaded_file(uploaded_files)
    if topic_key == "urdu":
        return (
            "Urdu Grammar:\n"
            "• Ism (Noun): Kisi shakhs, jagah ya cheez ka naam (kitab, Lahore, Ali).\n"
            "• Fail (Verb): Kisi kaam ka hona ya karna (parhna, likhna, khelna).\n"
            "• Harf: Jo ism aur fail ya do jumlon ko milaye (mein, par, se, aur)."
        )
    if topic_key == "english":
        return (
            "English Grammar Basics:\n"
            "• Noun: Name of a person, place, or thing (book, school, bird).\n"
            "• Verb: An action or state word (run, write, listen).\n"
            "• Adjective: Describes a noun (tall jar, smart student)."
        )
    if topic_key == "maths":
        return (
            "Maths Solving Steps:\n"
            "• Pehle sawal ko chhote hisson mein baantein.\n"
            "• Multiply/divide pehle aur add/subtract baad mein hal karein.\n"
            "• Aakhir mein calculation dobara check karein."
        )
    return None


def _fetch_wikipedia_summary(query):
    try:
        search_q = urllib.parse.quote(query)
        search_url = (
            f"https://en.wikipedia.org/w/api.php?action=opensearch&search="
            f"{search_q}&limit=1&namespace=0&format=json"
        )
        req = urllib.request.Request(
            search_url, headers={"User-Agent": "AnzishTutorApp/1.0"}
        )
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            arr = json.loads(resp.read().decode("utf-8"))
        titles = arr[1] if len(arr) > 1 else []
        if not titles:
            return ""
        best_title = urllib.parse.quote(titles[0])
        sum_url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{best_title}"
        req2 = urllib.request.Request(
            sum_url, headers={"User-Agent": "AnzishTutorApp/1.0"}
        )
        with urllib.request.urlopen(req2, timeout=3.0) as resp2:
            data2 = json.loads(resp2.read().decode("utf-8"))
        extract = (data2.get("extract") or "").strip()
        title = (data2.get("title") or titles[0]).strip()
        if extract:
            sents = [
                s.strip()
                for s in re.split(r"(?<=[.!?])\s+", extract)
                if s.strip()
            ][:3]
            short_ext = " ".join(sents)
            return f"{title}:\n• {short_ext}"
    except Exception:
        pass
    return ""


def _build_structured_gk_response(topic_query, wiki_raw):
    clean_title = topic_query.title()
    return (
        f"AI Tutor Notice for '{clean_title}':\n\n"
        "Live AI response is currently unavailable (temporary high demand or server busy). "
        "Please wait 3–5 seconds and click 'Click for AI Essay / Answer' again."
    )


def generate_ai_teacher_reply(question, uploaded_files):
    q = (question or "").strip()
    q_lower = re.sub(r"\s+", " ", q.lower()).strip()
    last_topic = session.get("last_topic", "")

    short_confirmations = {
        "do",
        "haan",
        "han",
        "yes",
        "ok",
        "okay",
        "btao",
        "batao",
        "summary do",
    }
    if q_lower in short_confirmations:
        if last_topic:
            specific = reply_by_topic(last_topic, uploaded_files)
            if specific:
                return specific
        return summarize_uploaded_file(uploaded_files)

    active_file = get_active_upload_file(uploaded_files)
    pdf_path = None
    if active_file and active_file.lower().endswith(".pdf"):
        p = _safe_file_path(active_file)
        if p and os.path.isfile(p):
            pdf_path = p

    if any(k in q_lower for k in ["pdf", "file", "chapter", "book", "summary", "khulasa", "upload"]):
        ai_doc_ans, _ = _call_gemini_text(
            f"Student question about study/PDF: {q}",
            system_instruction="You are a clear school tutor. Answer in simple English with brief Urdu help when useful.",
            pdf_path=pdf_path,
        )
        if ai_doc_ans:
            return ai_doc_ans

    ai_gk_ans, _ = _call_gemini_text(
        f"Student General Knowledge / Study Question: {q}\n"
        "Give a clear, well-structured answer with key points in simple English and easy Urdu notes where helpful.",
        system_instruction="You are a helpful general knowledge and school teacher.",
    )
    if ai_gk_ans:
        return ai_gk_ans

    if any(
        w in q_lower
        for w in [
            "province",
            "provinces",
            "culture",
            "sooba",
            "soobon",
            "punjab",
            "sindh",
            "balochistan",
            "kpk",
        ]
    ):
        return provinces_culture_guide()

    if "future" in q_lower and (
        "indefinite" in q_lower or "indifinite" in q_lower or "simple" in q_lower
    ):
        session["last_topic"] = "future_indefinite"
        return explain_future_indefinite()
    if "future" in q_lower and "tense" in q_lower:
        session["last_topic"] = "future_tense"
        return explain_future_tense()
    if "past" in q_lower and "tense" in q_lower:
        session["last_topic"] = "past_tense"
        return explain_past_tense()
    if "present" in q_lower and "tense" in q_lower:
        session["last_topic"] = "present_tense"
        return explain_present_tense()

    summary_keywords = [
        "summary",
        "summarize",
        "sumary",
        "khulasa",
        "chapter",
        "file",
        "book",
        "pdf",
        "jo upload",
        "upload kia",
        "upload ki",
    ]
    if any(k in q_lower for k in summary_keywords):
        session["last_topic"] = "summary"
        return summarize_uploaded_file(uploaded_files)

    if "tense" in q_lower or "tenses" in q_lower:
        session["last_topic"] = "tenses"
        return explain_tenses()

    for key, essay in GK_ESSAYS_BANK.items():
        if re.search(r"\b" + re.escape(key) + r"\b", q_lower):
            return essay

    if any(
        k in q_lower
        for k in [
            "urdu",
            "lafz",
            "maayne",
            "mani",
            "meaning",
            "ism",
            "fail",
            "harf",
        ]
    ):
        session["last_topic"] = "urdu"
        return reply_by_topic("urdu", uploaded_files)

    if any(
        k in q_lower
        for k in [
            "english",
            "grammar",
            "noun",
            "verb",
            "adjective",
            "adverb",
            "preposition",
            "spell",
            "spelling",
        ]
    ):
        session["last_topic"] = "english"
        return reply_by_topic("english", uploaded_files)

    if any(
        k in q_lower
        for k in [
            "math",
            "maths",
            "plus",
            "minus",
            "multiply",
            "divide",
            "table",
            "jamah",
            "taqseem",
            "zarb",
        ]
    ):
        session["last_topic"] = "maths"
        return reply_by_topic("maths", uploaded_files)

    cleaned_topic = re.sub(
        r"\b(who is|who was|what is|what are|tell me about|batao|btao|kya hai|"
        r"kon hai|kaun hai|ke mutaliq|ke bare mein|about|the|a|an|of|in|essay|on)\b",
        " ",
        q_lower,
    )
    cleaned_topic = re.sub(r"\s+", " ", cleaned_topic).strip()
    search_target = cleaned_topic or q

    wiki_ans = _fetch_wikipedia_summary(search_target)
    if wiki_ans:
        return _build_structured_gk_response(search_target, wiki_ans)

    return _build_structured_gk_response(search_target, "")


def generate_voice_chat_reply(spoken_text):
    q = (spoken_text or "").strip()
    if not q:
        return "Please speak clearly."

    q_lower = re.sub(r"[^\w\s']", "", q.lower()).strip()
    detail_triggers = [
        "in detail", "more detail", "details", "detail mein", "tafseel",
        "tafseel se", "explain fully", "elaborate", "long answer", "step by step",
    ]
    wants_detail = any(phrase in q_lower for phrase in detail_triggers)

    if wants_detail:
        style_instruction = (
            "Give a clear, well-structured, detailed answer (4 to 6 sentences) "
            "in the same language the user spoke."
        )
    else:
        style_instruction = (
            "STRICT RULE: Reply in ONLY ONE short, direct, to-the-point sentence "
            "(max 15-18 words). No greetings, no filler, no follow-up question."
        )

    ai_voice, _ = _call_gemini_text(
        f"User said: {q}\n{style_instruction}",
        system_instruction="You are a concise voice AI tutor.",
    )
    if ai_voice:
        if not wants_detail:
            first_sent = re.split(r"(?<=[.!?।])\s+", ai_voice.strip())[0]
            return first_sent.strip()
        return ai_voice.strip()

    if wants_detail:
        return (
            f"You asked about '{q}'. In short, it is an important topic, "
            "and breaking it into key points, examples, and practical use makes it easier to understand."
        )
    return "Please try again in one short phrase."


def render_dashboard(
    active_module=None,
    math_op=None,
    table_num=None,
    table_rows_left=None,
    table_rows_right=None,
    table_theme=None,
    main_tense_data=None,
    kind_data=None,
    grammar_info=None,
    science_info=None,
    computer_info=None,
    word_mode=None,
    geometry_angles=None,
    geom_metric=None,
    geom_shapes=None,
    shape_detail=None,
    graph_charts=None,
    chart_detail=None,
    algebra_subtopics=None,
    algebra_formulas=None,
    selected_formula=None,
    translation_dir=None,
    listening_source_text="",
    listening_result=None,
    submitted_answer="",
    asked_question="",
    ai_reply=None,
):
    return render_template(
        "index.html",
        active_module=active_module,
        math_op=math_op,
        table_list=TABLE_LIST,
        table_num=table_num,
        table_rows_left=table_rows_left or [],
        table_rows_right=table_rows_right or [],
        table_theme=table_theme,
        heading_colors=HEADING_COLOR_PALETTE,
        main_tense_data=main_tense_data,
        kind_data=kind_data,
        grammar_info=grammar_info,
        science_info=science_info,
        science_extra_headings=SCIENCE_EXTRA_HEADINGS,
        computer_info=computer_info,
        input_devices_list=INPUT_DEVICES_LIST,
        output_devices_list=OUTPUT_DEVICES_LIST,
        computer_extra_sections=COMPUTER_EXTRA_SECTIONS,
        word_mode=word_mode,
        geometry_angles=geometry_angles or GEOMETRY_ANGLES_DATA,
        geom_metric=geom_metric,
        geom_shapes=geom_shapes or GEOM_SHAPES,
        shape_detail=shape_detail,
        graph_charts=graph_charts or list(GRAPH_CHARTS_DATA.values()),
        chart_detail=chart_detail,
        algebra_subtopics=algebra_subtopics or ALGEBRA_SUBTOPICS,
        algebra_formulas=algebra_formulas or ALGEBRA_FORMULAS_DATA,
        selected_formula=selected_formula,
        translation_dir=translation_dir,
        children=children,
        uploaded_files=pop_current_session_uploads(),
        listening=LISTENING_PROMPT,
        listening_source_text=listening_source_text,
        listening_result=listening_result,
        submitted_answer=submitted_answer,
        asked_question=asked_question,
        ai_reply=ai_reply,
        quota_status=get_quota_status(),
    )
@app.route("/special-features")
def special_features_page():
    return render_dashboard(active_module="special-features")


@app.route("/health")
def health_check():
    return jsonify({"status": "ok", "quota": get_quota_status()}), 200


@app.route("/api/quota", methods=["GET"])
def api_quota():
    return jsonify(get_quota_status()), 200


@app.route("/")
def home():
    return render_dashboard(active_module=None)


@app.route("/page/<subject>")
def open_subject(subject):
    clean = (subject or "").strip().lower()
    return render_dashboard(active_module=clean or None)


@app.route("/science/<topic>")
def science_topic_page(topic):
    info = SCIENCE_TOPICS_DATA.get((topic or "").strip().lower())
    if not info:
        return redirect(url_for("home"))
    return render_dashboard(active_module="science", science_info=info)


@app.route("/computer/<topic>")
def computer_topic_page(topic):
    info = COMPUTER_TOPICS_DATA.get((topic or "").strip().lower())
    if not info:
        return redirect(url_for("home"))
    return render_dashboard(active_module="computer", computer_info=info)


@app.route("/speak-ai")
@app.route("/speak-with-ai")
@app.route("/speak-in-english-with-ai")
def speak_with_ai_page():
    return render_dashboard(active_module="speak-ai")


@app.route("/api/speak-ai", methods=["POST"])
def api_speak_ai():
    if get_quota_status()["stopped"]:
        return _quota_stopped_response()
    payload = request.get_json(silent=True) or {}
    spoken_text = _extract_input_value("spoken_text", payload)
    reply = generate_voice_chat_reply(spoken_text)
    return jsonify({"reply": reply, "quota": get_quota_status()})


@app.route("/child-profile")
def child_profile_page():
    return render_dashboard(active_module="child")


@app.route("/add-child", methods=["POST"])
def add_child():
    name = (request.form.get("child_name") or "").strip()
    grade = (request.form.get("child_grade") or "").strip()
    if name and grade:
        children.append(
            {"id": len(children) + 1, "name": name, "grade": grade}
        )
    return redirect(url_for("child_profile_page"))


@app.route("/upload-book", methods=["GET", "POST"])
def upload_book():
    if request.method == "GET":
        return render_dashboard(active_module="upload")

    return_to = (request.form.get("return_to") or "").strip().lower()
    file = request.files.get("book_file")
    saved_name = None

    if file and file.filename:
        ext = os.path.splitext(file.filename)[1].lower()
        if ext in ALLOWED_PDF_EXTENSIONS:
            safe_name = secure_filename(file.filename)
            if not safe_name:
                safe_name = f"book_{int(time.time())}.pdf"
            save_path = _safe_file_path(safe_name)
            if save_path and os.path.exists(save_path):
                base, f_ext = os.path.splitext(safe_name)
                safe_name = f"{base}_{int(time.time())}{f_ext}"
                save_path = _safe_file_path(safe_name)
            if save_path:
                file.save(save_path)
                session["just_uploaded"] = [safe_name]
                session["active_upload_file"] = safe_name
                saved_name = safe_name

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({
            "ok": bool(saved_name),
            "filename": saved_name,
            "source_text": get_listening_source_text(get_uploaded_files()),
        })

    if return_to == "listening":
        return redirect(url_for("listening_test_page"))
    return redirect(url_for("upload_book"))


@app.route("/upload-photo", methods=["POST"])
def upload_photo():
    return_to = (
        request.form.get("return_to")
        or request.args.get("return_to")
        or ""
    ).strip().lower()
    if not return_to and request.referrer and "/listening-test" in request.referrer:
        return_to = "listening"

    file = request.files.get("photo_file")
    saved_name = None

    if file and file.filename:
        safe_name = secure_filename(file.filename)
        if not safe_name:
            safe_name = f"photo_{int(time.time())}.jpg"

        name, ext = os.path.splitext(safe_name)
        if not ext or ext.lower() not in ALLOWED_IMAGE_EXTENSIONS:
            ext = ".jpg"
            safe_name = f"{name}{ext}"

        save_path = _safe_file_path(safe_name)
        if save_path and os.path.exists(save_path):
            safe_name = f"{name}_{int(time.time())}{ext}"
            save_path = _safe_file_path(safe_name)

        if save_path:
            file.save(save_path)
            session["active_upload_file"] = safe_name
            if return_to != "listening":
                session["just_uploaded"] = [safe_name]
            else:
                session.pop("just_uploaded", None)
            saved_name = safe_name

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({
            "ok": bool(saved_name),
            "filename": saved_name,
            "source_text": get_listening_source_text(get_uploaded_files()),
        })

    if return_to == "listening":
        return redirect(url_for("listening_test_page"))
    return redirect(url_for("upload_book"))
@app.route("/api/listening-upload", methods=["POST"])
def api_listening_upload():
    file = request.files.get("book_file") or request.files.get("photo_file") or request.files.get("file")
    saved_name = None

    if file and file.filename:
        ext = os.path.splitext(file.filename)[1].lower()
        safe_name = secure_filename(file.filename)

        if ext in ALLOWED_PDF_EXTENSIONS:
            if not safe_name:
                safe_name = f"book_{int(time.time())}.pdf"
        else:
            if not safe_name:
                safe_name = f"photo_{int(time.time())}.jpg"
            base, f_ext = os.path.splitext(safe_name)
            if not f_ext or f_ext.lower() not in ALLOWED_IMAGE_EXTENSIONS:
                safe_name = f"{base}.jpg"

        save_path = _safe_file_path(safe_name)
        if save_path and os.path.exists(save_path):
            base, f_ext = os.path.splitext(safe_name)
            safe_name = f"{base}_{int(time.time())}{f_ext}"
            save_path = _safe_file_path(safe_name)

        if save_path:
            file.save(save_path)
            session["just_uploaded"] = [safe_name]
            session["active_upload_file"] = safe_name
            saved_name = safe_name

    if not saved_name:
        return jsonify({"ok": False, "error": "No valid PDF or image file received."}), 400

    source_text = get_listening_source_text(get_uploaded_files())
    return jsonify({
        "ok": True,
        "filename": saved_name,
        "source_text": source_text,
    })


@app.route("/listening-test")
def listening_test_page():
    src_text = get_listening_source_text(get_uploaded_files())
    return render_dashboard(
        active_module="listening", listening_source_text=src_text
    )


@app.route("/listening-feedback", methods=["POST"])
def listening_feedback():
    if get_quota_status()["stopped"]:
        return _quota_stopped_response()
    payload = request.get_json(silent=True) or {}
    student_answer = _extract_input_value("student_answer", payload)
    spoken_transcript = _extract_input_value("spoken_transcript", payload)
    uploaded = get_uploaded_files()
    feedback = build_listening_mistake_feedback(
        student_answer, spoken_transcript, uploaded
    )
    return jsonify({"feedback": feedback, "reply": feedback, "quota": get_quota_status()})


@app.route("/check-listening", methods=["POST"])
def check_listening():
    user_answer = (request.form.get("student_answer") or "").strip()
    feedback = build_listening_mistake_feedback(
        user_answer, "", get_uploaded_files()
    )
    return render_dashboard(
        active_module="listening",
        listening_source_text=get_listening_source_text(get_uploaded_files()),
        listening_result=feedback,
        submitted_answer=user_answer,
    )


@app.route("/generate-study-material", methods=["POST"])
def generate_study_material():
    if get_quota_status()["stopped"]:
        return _quota_stopped_response()
    payload = request.get_json(silent=True) or {}
    mode = _extract_input_value("mode", payload) or "short"
    quantity_raw = _extract_input_value("quantity", payload) or "5"
    topic = _extract_input_value("topic", payload)
    source_label = _extract_input_value("source", payload)
    uploaded = get_uploaded_files()
    result_text = generate_study_material_text(
        mode, quantity_raw, topic, source_label, uploaded
    )
    return jsonify({"result": result_text, "reply": result_text, "quota": get_quota_status()})
@app.route("/api/generate-study-items", methods=["POST"])
def api_generate_study_items():
    if get_quota_status()["stopped"]:
        return _quota_stopped_response()
    payload = request.get_json(silent=True) or {}
    mode = (
        _extract_input_value("item_type", payload)
        or _extract_input_value("mode", payload)
        or "short"
    )
    quantity_raw = _extract_input_value("quantity", payload) or "4"
    topic = _extract_input_value("topic", payload)
    source_label = (
        _extract_input_value("filename", payload)
        or _extract_input_value("source", payload)
    )
    uploaded = get_uploaded_files()
    result_text = generate_study_material_text(
        mode, quantity_raw, topic, source_label, uploaded
    )
    return jsonify({"result": result_text, "reply": result_text, "quota": get_quota_status()})


@app.route("/ask-ai-teacher")
@app.route("/general-knowledge")
def ask_ai_teacher_page():
    return render_dashboard(active_module="teacher")


@app.route("/ask-teacher", methods=["POST"])
def ask_teacher():
    if get_quota_status()["stopped"]:
        if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json:
            return _quota_stopped_response()
        q_text = _extract_input_value("student_question", request.get_json(silent=True) or {})
        stop_msg = "Aaj ki free AI limit poori ho gayi hai. Kal dubara try karein."
        return render_dashboard(
            active_module="teacher", asked_question=q_text, ai_reply=stop_msg
        )

    payload = request.get_json(silent=True) or {}
    question = _extract_input_value("student_question", payload)
    uploaded = get_uploaded_files()
    reply = generate_ai_teacher_reply(question, uploaded) if question else ""
    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json:
        return jsonify({"reply": reply, "quota": get_quota_status()})
    return render_dashboard(
        active_module="teacher", asked_question=question, ai_reply=reply
    )


@app.route("/tables")
def tables_list_page():
    return render_dashboard(active_module="tables-list")


@app.route("/table/<int:num>")
def table_page(num):
    if num < 1 or num > 20:
        return redirect(url_for("tables_list_page"))
    rows_left = [
        {"multiplier": i, "product": f"{num * i:,}"} for i in range(1, 11)
    ]
    rows_right = [
        {"multiplier": i, "product": f"{num * i:,}"} for i in range(11, 21)
    ]
    theme = TABLE_THEMES[(num - 1) % len(TABLE_THEMES)]
    return render_dashboard(
        active_module="table",
        table_num=num,
        table_rows_left=rows_left,
        table_rows_right=rows_right,
        table_theme=theme,
    )


@app.route("/math/puzzles")
def math_puzzles_page():
    return render_dashboard(active_module="puzzles")


@app.route("/math/algebra/formulas")
def algebra_formulas_page():
    return render_dashboard(
        active_module="algebra-formulas",
        algebra_formulas=ALGEBRA_FORMULAS_DATA,
    )


@app.route("/math/algebra/hcf")
def algebra_hcf_page():
    return render_dashboard(active_module="algebra-hcf")


@app.route("/math/algebra/factorization")
def algebra_factorization_page():
    return render_dashboard(active_module="algebra-factorization")


@app.route("/math/algebra/proof/<int:num>")
def algebra_proof_page(num):
    formula = next(
        (item for item in ALGEBRA_FORMULAS_DATA if item["num"] == num), None
    )
    if not formula:
        return redirect(url_for("algebra_formulas_page"))
    return render_dashboard(
        active_module="algebra-proof", selected_formula=formula
    )


@app.route("/math/geometry/angle-definition")
def geometry_angles_page():
    return render_dashboard(
        active_module="geometry-angles",
        geometry_angles=GEOMETRY_ANGLES_DATA,
    )


@app.route("/math/geometry/graph")
def geometry_graph_list_page():
    return render_dashboard(
        active_module="geometry-graph-list",
        graph_charts=list(GRAPH_CHARTS_DATA.values()),
    )


@app.route("/math/geometry/graph/<chart_slug>")
def geometry_graph_detail_page(chart_slug):
    clean_slug = (chart_slug or "").strip().lower()
    detail = GRAPH_CHARTS_DATA.get(clean_slug)
    if not detail:
        return redirect(url_for("geometry_graph_list_page"))
    return render_dashboard(
        active_module="geometry-graph-detail",
        chart_detail=detail,
    )


@app.route("/math/geometry/<metric>")
def geometry_shapes_list_page(metric):
    clean_metric = (metric or "").strip().lower()
    if clean_metric == "graph":
        return redirect(url_for("geometry_graph_list_page"))
    if clean_metric not in {"area", "perimeter"}:
        return redirect(url_for("home"))
    return render_dashboard(
        active_module="geometry-shapes-list",
        geom_metric=clean_metric,
        geom_shapes=GEOM_SHAPES,
    )


@app.route("/math/geometry/<metric>/<shape>")
def geometry_shape_detail_page(metric, shape):
    clean_metric = (metric or "").strip().lower()
    clean_shape = (shape or "").strip().lower()
    if clean_metric == "graph":
        return redirect(url_for("geometry_graph_detail_page", chart_slug=clean_shape))
    cfg = SHAPE_SOLVER_CONFIG.get((clean_metric, clean_shape))
    if not cfg:
        return redirect(url_for("home"))
    detail = {
        "metric": clean_metric,
        "slug": clean_shape,
        "name": cfg["name"],
        "formula": cfg["formula"],
        "pattern": cfg["pattern"],
        "fields": cfg["fields"],
    }
    return render_dashboard(
        active_module="geometry-shape-detail", shape_detail=detail
    )


@app.route("/math/<op>")
def math_function_page(op):
    clean_op = (op or "").strip().lower()
    if clean_op == "tables":
        return redirect(url_for("tables_list_page"))
    if clean_op == "puzzles":
        return redirect(url_for("math_puzzles_page"))
    if clean_op == "geometry":
        return render_dashboard(
            active_module="geometry", geometry_angles=GEOMETRY_ANGLES_DATA
        )
    if clean_op == "algebra":
        return render_dashboard(
            active_module="algebra", algebra_formulas=ALGEBRA_FORMULAS_DATA
        )
    valid_ops = {
        "addition",
        "subtraction",
        "minus",
        "multiply",
        "division",
        "lcm",
        "hcf",
    }
    if clean_op not in valid_ops:
        return redirect(url_for("home"))
    return render_dashboard(active_module="math", math_op=clean_op)


@app.route("/tenses/<main_tense>")
def main_tense_page(main_tense):
    data = MAIN_TENSES.get((main_tense or "").strip().lower())
    if not data:
        return redirect(url_for("home"))
    return render_dashboard(
        active_module="main-tense", main_tense_data=data
    )


@app.route("/tenses/<main_tense>/<kind>")
def tense_kind_page(main_tense, kind):
    data = TENSE_KINDS_DATA.get(
        ((main_tense or "").strip().lower(), (kind or "").strip().lower())
    )
    if not data:
        return redirect(url_for("home"))
    return render_dashboard(active_module="tense-kind", kind_data=data)


@app.route("/words-meanings")
def words_meanings_page():
    return render_dashboard(active_module="words-meanings")


MIND_GAME_BANK = [
    {"name": "Pakistan", "category": "Country", "hints": ["Located in South Asia", "Capital is Islamabad", "Founded in 1947", "Home to K2 mountain", "National language is Urdu"]},
    {"name": "Japan", "category": "Country", "hints": ["An island nation in East Asia", "Known as the Land of the Rising Sun", "Capital is Tokyo", "Famous for bullet trains and Mount Fuji", "Uses the Yen currency"]},
    {"name": "Egypt", "category": "Country", "hints": ["Located mostly in North Africa", "Famous for ancient pyramids and the Sphinx", "The Nile River flows through it", "Capital is Cairo", "Arabic is the official language"]},
    {"name": "Quaid-e-Azam", "category": "Famous Personality", "hints": ["Founder of Pakistan", "Born in Karachi on 25 December 1876", "A famous barrister and statesman", "Given the title Baba-e-Qaum", "Motto: Unity, Faith, Discipline"]},
    {"name": "Allama Iqbal", "category": "Famous Writer & Poet", "hints": ["National Poet of Pakistan", "Known as Shair-e-Mashriq (Poet of the East)", "Born in Sialkot in 1877", "Wrote Bang-e-Dra and Lab Pe Aati Hai Dua", "Presented the idea of a separate homeland in 1930"]},
    {"name": "William Shakespeare", "category": "Famous Writer", "hints": ["Famous English playwright and poet", "Born in Stratford-upon-Avon, England", "Wrote Hamlet, Macbeth, and Romeo and Juliet", "Lived during the 16th and 17th centuries", "Often called the Bard of Avon"]},
    {"name": "Albert Einstein", "category": "Famous Scientist", "hints": ["World-famous theoretical physicist", "Born in Germany in 1879", "Developed the Theory of Relativity (E = mc²)", "Won the Nobel Prize in Physics in 1921", "Known for his wild white hair"]},
    {"name": "Lahore", "category": "Famous City", "hints": ["Capital of Punjab province in Pakistan", "Known as the Heart of Pakistan", "Famous for Badshahi Mosque and Shalimar Gardens", "Located near the Ravi River", "Famous for its rich food and history"]},
    {"name": "Istanbul", "category": "Famous City", "hints": ["Largest city in Turkey", "Spans two continents: Europe and Asia", "Famous for Hagia Sophia and Blue Mosque", "Located on the Bosphorus Strait", "Formerly known as Constantinople"]},
    {"name": "Paris", "category": "Famous City", "hints": ["Capital city of France", "Known as the City of Light", "Home to the Eiffel Tower and Louvre Museum", "The Seine River flows through it", "Located in Western Europe"]},
]


@app.route("/api/word-guess-word", methods=["POST"])
def api_word_guess_word():
    if get_quota_status()["stopped"]:
        return _quota_stopped_response()

    payload = request.get_json(silent=True) or {}
    mode = (_extract_input_value("mode", payload) or "easy").strip().lower()
    if mode not in ("easy", "difficult"):
        mode = "easy"

    prompt = (
        "Generate ONE English vocabulary word for a Grade 5 student "
        + (
            "(4 to 6 letters, simple everyday word)"
            if mode == "easy"
            else "(8 to 14 letters, academic/science/GK word)"
        )
        + " and a short 1-line clue without using the word itself. "
        + 'Reply ONLY as JSON: {"word":"EXAMPLE","hint":"short clue"}'
    )
    try:
        raw, _ = _call_gemini_text(prompt)
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip()).strip()
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        data = json.loads(match.group(0) if match else cleaned)
        word = re.sub(r"[^A-Za-z]", "", str(data.get("word", ""))).upper()
        hint = str(data.get("hint", "")).strip()
        if word and hint:
            return jsonify({"word": word, "hint": hint, "source": "ai", "quota": get_quota_status()})
    except Exception:
        pass

    return jsonify({"source": "fallback", "quota": get_quota_status()}), 200


@app.route("/mind-game")
def mind_game_page():
    return render_dashboard(active_module="mind-game")


@app.route("/api/mind-game/new", methods=["POST", "GET"])
def api_mind_game_new():
    item = random.choice(MIND_GAME_BANK)
    try:
        prompt = (
            "Pick ONE random famous country, city, historical personality, scientist, or writer. "
            "Reply strictly in JSON with keys: name, category, hints (list of 5 short factual clues without saying the name). "
            'Example: {"name":"Turkey","category":"Country","hints":["Spans Europe and Asia","Capital is Ankara","Famous for Istanbul","Uses Turkish Lira","Flag has a white crescent and star"]}'
        )
        raw, _ = _call_gemini_text(prompt)
        match = re.search(r"\{.*\}", raw or "", re.DOTALL)
        if match:
            parsed = json.loads(match.group(0))
            raw_hints = parsed.get("hints")
            if parsed.get("name") and parsed.get("category") and isinstance(raw_hints, list):
                clean_hints = [str(h).strip() for h in raw_hints if str(h).strip()][:5]
                if clean_hints:
                    item = {
                        "name": str(parsed["name"]).strip(),
                        "category": str(parsed["category"]).strip(),
                        "hints": clean_hints,
                    }
    except Exception:
        pass

    return jsonify({
        "secret_name": item["name"],
        "category": item["category"],
        "hints": item.get("hints", []),
    })


@app.route("/api/mind-game/ask", methods=["POST"])
def api_mind_game_ask():
    secret_name = (request.form.get("secret_name") or "").strip()
    category = (request.form.get("category") or "").strip()
    question = (request.form.get("question") or "").strip()
    hints_raw = (request.form.get("hints") or "[]").strip()

    try:
        hints_list = json.loads(hints_raw)
    except Exception:
        hints_list = []

    if not secret_name or not question:
        return jsonify({"answer": "Please ask a question first."})

   # Pehle AI se short hint jawab try karein
    answer_text = ""
    try:
        prompt = (
            f"We are playing a 20-questions guessing game. The secret {category} is '{secret_name}'. "
            f"The player asked: '{question}'. "
            "Reply with a VERY BRIEF helpful hint (maximum 6 to 10 words, e.g. 'Yes, it is in Asia.' or 'No, he was a poet.'). "
            f"STRICT RULE: NEVER reveal or write '{secret_name}' or any part of its name in your answer."
        )
        reply = ""
        if "_call_gemini_text" in globals():
            res = _call_gemini_text(prompt)
            reply = (res[0] if isinstance(res, tuple) else res) or ""
        elif "generate_ai_teacher_reply" in globals():
            reply = generate_ai_teacher_reply(prompt, get_uploaded_files()) or ""

        reply = reply.strip()
        # Safety check: agar AI ne galti se exact naam likh diya to mask kar dein
        for part in re.split(r"[\s\-]+", secret_name):
            if len(part) >= 3:
                reply = re.sub(re.escape(part), "****", reply, flags=re.IGNORECASE)
        if reply:
            answer_text = reply
    except Exception:
        pass

    # Fallback agar AI offline/busy ho
    if not answer_text:
        if hints_list:
            answer_text = random.choice(hints_list)
        else:
            answer_text = f"It is a famous {category}."

    return jsonify({"answer": answer_text})


@app.route("/api/words-meanings", methods=["POST"])
def api_words_meanings():
    if get_quota_status()["stopped"]:
        return _quota_stopped_response()
    payload = request.get_json(silent=True) or {}
    word = _extract_input_value("word", payload)
    out = build_word_meaning_payload(word)
    out["quota"] = get_quota_status()
    return jsonify(out)


@app.route("/grammar/<slug>")
def grammar_detail_page(slug):
    clean_slug = (slug or "").strip().lower()
    if clean_slug == "make-sentences":
        return render_dashboard(active_module="make-sentences")
    word_modes = {
        "antonymous": "Antonymous Words",
        "synonymous": "Synonymous Words",
        "opposite": "Opposite Words",
        "similar": "Similar Words",
    }
    if clean_slug in word_modes:
        return render_dashboard(
            active_module="word-relation",
            word_mode={"slug": clean_slug, "label": word_modes[clean_slug]},
        )
    info = GRAMMAR_TOPICS_DATA.get(clean_slug)
    if not info:
        return redirect(url_for("home"))
    return render_dashboard(active_module="grammar", grammar_info=info)


@app.route("/api/make-sentences", methods=["POST"])
def api_make_sentences():
    if get_quota_status()["stopped"]:
        return _quota_stopped_response()
    payload = request.get_json(silent=True) or {}
    word = _extract_input_value("word", payload)
    return jsonify({
        "sentences": generate_five_level_sentences(word),
        "quota": get_quota_status(),
    })


@app.route("/api/word-relation", methods=["POST"])
def api_word_relation():
    if get_quota_status()["stopped"]:
        return _quota_stopped_response()
    payload = request.get_json(silent=True) or {}
    word = _extract_input_value("word", payload)
    mode = (_extract_input_value("mode", payload) or "similar").lower()
    matches = get_five_word_matches(word, mode)
    return jsonify({"answers": matches, "quota": get_quota_status()})


@app.route("/translate")
def translation_menu_page():
    return render_dashboard(active_module="translate", translation_dir=None)


@app.route("/translate/<direction>")
def translation_page(direction):
    clean_dir = (direction or "").strip().lower()
    if clean_dir not in {"en-to-ur", "ur-to-en"}:
        return redirect(url_for("home"))
    return render_dashboard(
        active_module="translate", translation_dir=clean_dir
    )


@app.route("/api/translate", methods=["POST"])
def api_translate():
    payload = request.get_json(silent=True) or {}
    text = _extract_input_value("text", payload)
    direction = _extract_input_value("direction", payload) or "en-to-ur"
    translated = translate_text_live(text, direction)
    return jsonify({"translation": translated, "quota": get_quota_status()})


@app.route("/your-stars")
def your_stars_page():
    return render_dashboard(active_module="your-stars")


@app.route("/word-guess-game")
def word_guess_game_page():
    return render_dashboard(active_module="word-guess")
@app.route("/games")
def games_hub_page():
    return render_dashboard(active_module="games-hub")
@app.route("/api/word-guess-batch", methods=["POST"])
def api_word_guess_batch():
    if get_quota_status()["stopped"]:
        return _quota_stopped_response()

    payload = request.get_json(silent=True) or {}
    mode = (_extract_input_value("mode", payload) or "easy").strip().lower()
    if mode not in {"easy", "difficult"}:
        mode = "easy"

    exclude_raw = payload.get("exclude") or []
    exclude_words = [
        str(w).strip().upper() for w in exclude_raw if str(w).strip()
    ][:60]

    level_desc = (
        "5 to 7 letter common school English words"
        if mode == "easy"
        else "7 to 10 letter challenging English vocabulary words"
    )
    exclude_note = (
        f"Do NOT repeat these words: {', '.join(exclude_words)}."
        if exclude_words
        else ""
    )

    prompt = (
        f"Generate 10 {level_desc} for a Word Guess game. {exclude_note} "
        "Return ONLY a valid JSON array of 10 objects. Each object must have: "
        '"word" (UPPERCASE single English word, A-Z only, no spaces/hyphens), '
        '"hint" (short clue), "meaning_ur" (short Urdu meaning), '
        '"example" (short English sentence using the word).'
    )
    ai_raw, _ = _call_gemini_text(
        prompt,
        system_instruction="Output strictly valid JSON array without markdown fences.",
    )

    words = []
    if ai_raw:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", ai_raw.strip())
        match = re.search(r"\[.*\]", cleaned, re.DOTALL)
        candidate = match.group(0) if match else cleaned
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, list):
                seen = set(exclude_words)
                for item in parsed:
                    if not isinstance(item, dict):
                        continue
                    w = re.sub(r"[^A-Za-z]", "", str(item.get("word") or "")).upper()
                    if len(w) < 4 or w in seen:
                        continue
                    seen.add(w)
                    words.append(
                        {
                            "word": w,
                            "hint": str(item.get("hint") or "Vocabulary clue").strip(),
                            "meaning_ur": str(item.get("meaning_ur") or "اردو معنی").strip(),
                            "example": str(item.get("example") or f"Use {w.lower()} in a sentence.").strip(),
                        }
                    )
        except Exception as exc:
            app.logger.warning("Word guess JSON parse failed: %s", exc)

    return jsonify({"mode": mode, "words": words[:10], "quota": get_quota_status()})


@app.route("/games/word-guess/easy")
def word_guess_easy_page():
    return render_dashboard(active_module="word-guess-easy")


@app.route("/games/word-guess/difficult")
def word_guess_difficult_page():
    return render_dashboard(active_module="word-guess-difficult")
@app.route("/your-zodiac-sign")
def your_zodiac_sign():
    return render_template("index.html", active_module="zodiac-list", zodiac_signs=ZODIAC_SIGNS)

@app.route("/zodiac/<slug>")
def zodiac_detail(slug):
    info = ZODIAC_BY_SLUG.get(slug.lower())
    if not info:
        return "Zodiac sign not found", 404
    return render_template("index.html", active_module="zodiac-detail", zodiac_info=info)

@app.route("/zodiac/<slug>/weekly")
def zodiac_weekly(slug):
    info = ZODIAC_BY_SLUG.get(slug.lower())
    if not info:
        return "Zodiac sign not found", 404
    return render_template("index.html", active_module="zodiac-weekly", zodiac_info=info)

@app.route("/api/zodiac-weekly/<slug>")
def api_zodiac_weekly(slug):
    info = ZODIAC_BY_SLUG.get((slug or "").lower())
    if not info:
        return jsonify({"error": "Not found"}), 404

    today = date.today()
    days_until_next_monday = (7 - today.weekday()) % 7 or 7
    next_mon = today + timedelta(days=days_until_next_monday)
    next_sun = next_mon + timedelta(days=6)
    range_str = f"{next_mon.strftime('%b %d, %Y')} – {next_sun.strftime('%b %d, %Y')}"

    prediction_text = ""
    try:
        url = f"https://ohmanda.com/api/horoscope/{info['slug']}/"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            raw_text = (payload.get("horoscope") or "").strip()
            if raw_text:
                prediction_text = f"Live Forecast ({info['name_en']}):\n{raw_text}\n\n"
    except Exception:
        prediction_text = ""

    prediction_text += (
        f"Next Week Summary ({range_str}) — {info['name_en']} ({info['name_ur']}):\n"
        f"• Mizaj: {info.get('temperament', info['personality'])}\n"
        f"• Wafadari: {info.get('loyalty', 'Bharosemand aur sanjeeda.')}\n"
        f"• Khubiyaan: {info['strengths']}\n"
        f"• Khamiyaan / Ehtiyat: {info['challenges']}\n"
        f"• Lucky Stone: {info.get('stone', 'N/A')}"
    )

    return jsonify({
        "slug": info["slug"],
        "next_week_range": range_str,
        "prediction": prediction_text,
    })
@app.errorhandler(413)
def file_too_large(_err):
    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json:
        return jsonify({"error": "File size 25 MB se zyada nahi honi chahiye."}), 413
    return redirect(url_for("upload_book"))
@app.route("/science")
def science_index_page():
    return redirect(url_for("science_topic_page", topic="living-things"))


@app.route("/computer")
def computer_index_page():
    return redirect(url_for("computer_topic_page", topic="history"))


@app.route("/tenses")
def tenses_index_page():
    return redirect(url_for("main_tense_page", main_tense="present-tense"))


@app.route("/grammar")
def grammar_index_page():
    return redirect(url_for("grammar_detail_page", slug="active-voice"))


@app.route("/tables/<int:num>")
def tables_num_redirect(num):
    return redirect(url_for("table_page", num=num))


@app.errorhandler(404)
def page_not_found(_err):
    if request.path.startswith("/api/") or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"error": "Endpoint not found", "path": request.path}), 404
    return render_dashboard(active_module=None), 404
@app.route("/upload-photo", methods=["GET"])
def upload_photo_get_redirect():
    return redirect(url_for("upload_book"))


@app.route("/add-child", methods=["GET"])
def add_child_get_redirect():
    return redirect(url_for("child_profile_page"))


@app.errorhandler(405)
def method_not_allowed(_err):
    if request.path.startswith("/api/") or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({
            "error": "Method not allowed",
            "method": request.method,
            "path": request.path,
        }), 405
    return redirect(url_for("home"))


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5000")),
        debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true",
    )