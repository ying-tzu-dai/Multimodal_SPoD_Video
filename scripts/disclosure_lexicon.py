"""揭露詞庫：caption 遮蔽、畫面 OCR 比對、graph 關鍵詞排除，三處共用同一份（單一來源、有版本號）。

詞庫 = Pilot_Model_v0 的揭露詞規則（事前固定）＋ 只從 train 網紅貼文收集的判定詞。
由 20261216_shared_split_lexicon.ipynb 建立；其他 notebook 只讀，不重建。
"""
import ast
import hashlib
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import numpy as np


def _pilot_rules(pilot_nb):
    nb = json.loads(Path(pilot_nb).read_text(encoding="utf-8"))
    for cell in nb["cells"]:
        src = "".join(cell["source"])
        if "def mask_sponsor_terms" in src:
            src = src.split('posts["text_norm"]')[0]           # 只取規則與函式
            ns = {"re": re, "unicodedata": unicodedata}
            exec(src, ns)
            return ns["normalize"], ns["mask_sponsor_terms"], hashlib.md5(src.encode()).hexdigest()[:10]
    raise RuntimeError("在 Pilot_Model_v0 找不到 mask_sponsor_terms")


def parse_terms(x):
    """欄位可能是 "['業配','合作']"、"業配, 合作" 或 True/False；只取出詞，布林值與數字忽略。"""
    if x is None or (isinstance(x, float) and np.isnan(x)) or isinstance(x, (bool, int, float, np.bool_)):
        return []
    s = str(x).strip()
    if s.lower() in ("", "[]", "{}", "nan", "none", "true", "false", "0", "1"):
        return []
    try:
        v = ast.literal_eval(s)
        if isinstance(v, dict):
            v = list(v.values())
        if isinstance(v, (list, tuple, set)):
            return [unicodedata.normalize("NFKC", str(t)).strip() for t in v if str(t).strip()]
    except (ValueError, SyntaxError):
        pass
    return [unicodedata.normalize("NFKC", t).strip() for t in re.split(r"[,;|、，]", s) if t.strip()]


def build_lexicon(posts, train_mask, term_cols, pilot_nb, out_json, exclude=(), min_len=2):
    """只用 train 網紅的貼文收集判定詞，寫成固定版本的 JSON。回傳 (詞庫內容, 詞頻)。"""
    _, _, pilot_hash = _pilot_rules(pilot_nb)
    cols = [c for c in term_cols if c in posts.columns]
    sub = posts.loc[np.asarray(train_mask, bool), cols]
    freq = Counter(t for c in cols for v in sub[c] for t in parse_terms(v))
    exclude = sorted(set(exclude))
    body = {"pilot_rules_hash": pilot_hash, "term_cols": cols, "built_from": "train persons only",
            "min_len": min_len, "exclude": exclude,
            "extra_terms": sorted(t for t in freq if len(t) >= min_len and t not in exclude)}
    body["version"] = hashlib.md5(json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:10]
    Path(out_json).parent.mkdir(parents=True, exist_ok=True)
    Path(out_json).write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
    return body, freq


def load_lexicon(lex_json, pilot_nb):
    """讀固定版本的詞庫。回傳 .match(文字)→命中的詞、.mask(文字)→遮蔽後文字、.banned(詞)→是否為揭露詞、.version。"""
    lex = json.loads(Path(lex_json).read_text(encoding="utf-8"))
    normalize, mask_rules, pilot_hash = _pilot_rules(pilot_nb)
    if pilot_hash != lex["pilot_rules_hash"]:
        raise RuntimeError("Pilot_Model_v0 的揭露詞規則改過了：請重跑 20261216_shared_split_lexicon 重建詞庫")
    cjk = sorted([t for t in lex["extra_terms"] if not t.isascii()], key=len, reverse=True)
    asc = sorted([t for t in lex["extra_terms"] if t.isascii()], key=len, reverse=True)
    find, cut = [], []                                      # find：比對用；cut：遮蔽用（連同整個 hashtag）
    if cjk:
        alt = "|".join(map(re.escape, cjk))
        find.append(re.compile(rf"(?:{alt})"))
        cut += [re.compile(rf"#[^\s#]*(?:{alt})[^\s#]*"), re.compile(rf"(?:{alt})")]
    if asc:
        alt = "|".join(map(re.escape, asc))
        p = re.compile(rf"#?(?<![A-Za-z0-9])(?:{alt})(?![A-Za-z0-9])", re.IGNORECASE)
        find.append(p); cut.append(p)

    def match(text):
        t = normalize(str(text))
        return mask_rules(t)[1] + [m for p in find for m in p.findall(t)]

    def mask(text):
        t, _ = mask_rules(normalize(str(text)))
        for p in cut:
            t = p.sub(" ", t)
        return re.sub(r"\s+", " ", t).strip()

    def banned(word):
        return bool(match(word))

    return SimpleNamespace(version=lex["version"], extra_terms=lex["extra_terms"], normalize=normalize,
                           match=match, mask=mask, banned=banned, info=lex)
