"""跨境领域确定性护栏：UTF-8 字节校验、严格 10 位 ASIN 识别、词边界匹配与 CSV 公式注入防护。"""

import re
from typing import Any

_ASIN_PATTERN = re.compile(r"^(?:B0[A-Z0-9]{8}|[0-9]{9}[0-9X])$", re.IGNORECASE)
_NEGATIVE_NUMBER_RE = re.compile(r"^-\d+(?:[.,]\d+)?%?$")
_CJK_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_LATIN_CHARS = r"a-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f"
_WORD_TOKEN_RE = re.compile(
    rf"[{_LATIN_CHARS}]+(?:\.[0-9]+[{_LATIN_CHARS}]*)*|[\u3040-\u30ff\u4e00-\u9fff]+"
)

_JP_KANJI_TRANS = str.maketrans(
    "聴齢伝売変実専対気発経続総観訳証読軽連運関電頭類騒験黒歯広図圧価仮児円剣効単厳囲団増帰庁応廃弾当従戦払抜択拠拡挙挿換揺摂撃斉暁栄桜桟検権歓残毎沢浄浅満済渋渓滞滝潜焼煙熱独狭獣画畳疎痩癒県砕礼穀穂穏窃竜粋糸絵継緑緒線縁縄縦繊缶罰脳臓舎舗茎菓蔵薬蛍処号装補襲覚覧触諸謹譲豊賛践転辞辺逓遅選還郷酔醸釈鉄鉱銭鋳録鎮鑑闘陥険隠雑難霊響頼顔顕駅駆髄髪鶏塩麦黙点亀",
    "听龄传卖变实专对气发经续总观译证读轻连运关电头类骚验黑齿广图压价假儿元剑效单严围团增归厅应废弹当从战付拔择据扩举插换摇摄击齐晓荣樱栈检权欢残每泽净浅满济涩溪滞瀑潜烧烟热独狭兽画叠疏瘦愈县碎礼谷穗稳窃龙粹丝绘继绿绪线缘绳纵纤罐罚脑脏舍铺茎果藏药萤处号装补袭觉览触诸谨让丰赞践转辞边递迟选还乡醉酿释铁矿钱铸录镇鉴斗陷险隐杂难灵响赖颜显站驱髓发鸡盐麦默点龟",
)

_FALLBACK_TRAD_TRANS = str.maketrans(
    "無線藍牙耳機保護殼鍵盤替換塞寵物餵食器買家純相容電頭類傳賣變實專對氣發經續總觀譯證讀輕連運關騷驗齒廣圖壓價假兒圓劍效單嚴圍團增歸廳應廢彈當從戰抜擇據擴舉插換搖攝擊齊曉榮櫻棧檢權歡殘澤淨淺滿濟澀溪滯瀧潛燒煙熱獨狹獸畫疊疏瘦癒縣碎禮穀穗穩竊龍粹絲繪繼綠緒線緣繩縱纖罐罰腦臟舍鋪莖菓藏藥螢處號裝補襲覺覽觸諸謹讓豐贊踐轉辭邊遞遲選還鄉醉釀釋鐵礦錢鑄錄鎮鑑鬥陷險隱雜難靈響賴顏顯驛驅髓髮雞鹽麥默點龜",
    "无线蓝牙耳机保护壳键盘替换塞宠物喂食器买家纯相容电头类传卖变实专对气发经续总观译证读轻连运关骚验齿广图压价假儿圆剑效单严围团增归厅应废弹当从战拔择据扩举插换摇摄击齐晓荣樱栈检权欢残泽净浅满济涩溪滞瀑潜烧烟热独狭兽画叠疏瘦愈县碎礼谷穗稳窃龙粹丝绘继绿绪线缘绳纵纤罐罚脑脏舍铺茎果藏药萤处号装补袭觉览触诸谨让丰赞践转辞边递迟选还乡醉酿释铁矿钱铸录镇鉴斗陷险隐杂难灵响赖颜显站驱髓发鸡盐麦默点龟",
)


def utf8_byte_length(text: str) -> int:
    """计算文本的严格 UTF-8 字节长度。"""
    return len(text.encode("utf-8"))


def validate_search_term_bytes(text: str, max_bytes: int = 249) -> tuple[bool, int]:
    """校验 Search Term 是否满足亚马逊 UTF-8 字节上限（默认 249 Bytes）。"""
    byte_len = utf8_byte_length(text)
    return byte_len <= max_bytes, byte_len


def is_asin_term(term: str) -> bool:
    """判断搜索词是否为严格 10 位亚马逊 ASIN（如 B09X8899AA 或 10 位 ISBN ASIN）。"""
    return bool(_ASIN_PATTERN.match(term.strip()))


def normalize_term(term: str) -> str:
    """规范化搜索词用于精确匹配与去重（保留词序，合并多余空白并转小写）。"""
    return " ".join(term.strip().lower().split())


def matches_token_phrase(norm_text: str, norm_phrase: str) -> bool:
    """基于词边界的连续短语匹配（避免短品牌词子串误伤普通英文单词）。"""
    text = normalize_term(norm_text)
    phrase = normalize_term(norm_phrase)
    if not text or not phrase:
        return False
    if text == phrase:
        return True
    if _CJK_CHAR_RE.search(phrase):
        return phrase in text
    text_tokens = _WORD_TOKEN_RE.findall(text)
    phrase_tokens = _WORD_TOKEN_RE.findall(phrase)
    if not text_tokens or not phrase_tokens or len(phrase_tokens) > len(text_tokens):
        return False
    plen = len(phrase_tokens)
    return any(
        text_tokens[i : i + plen] == phrase_tokens for i in range(len(text_tokens) - plen + 1)
    )


def escape_csv_formula(value: Any) -> str:
    """防 CSV 公式注入转义：对危险前缀（=, +, -, @, \\t, \\r）非纯负数单元格前置单引号。"""
    txt = "" if value is None else str(value)
    if not txt:
        return txt
    first = txt[0]
    if first in {"=", "+", "@", "\t", "\r"}:
        return f"'{txt}"
    if first == "-" and not _NEGATIVE_NUMBER_RE.match(txt.strip()):
        return f"'{txt}"
    return txt


def to_simplified_chinese(text: str) -> str:
    """将文本中的繁体中文与日文新字体汉字统一转换为中国大陆规范简体中文。"""
    if not text:
        return text
    normalized = text.translate(_JP_KANJI_TRANS)
    try:
        import zhconv

        return str(zhconv.convert(normalized, "zh-cn"))
    except ImportError:
        return normalized.translate(_FALLBACK_TRAD_TRANS)
