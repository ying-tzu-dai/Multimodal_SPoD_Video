"""
用 Gemini 分類被 @ 的 IG 帳號：是不是品牌、類別、brand_entity

用法（在專案根目錄執行）：
  python scripts/classify_brands_gemini.py --limit 25   # 試跑前 25 個帳號
  python scripts/classify_brands_gemini.py              # 全部跑；中斷後重跑會自動跳過已完成的批次
"""
import argparse
import enum
import json
import time
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel

# ===== 設定 =====
PROJECT = Path("/home/yingtzudai/Multimodal_SPoD_Video")
INPUT_CSV = PROJECT / "data/ig_brand_info.csv"
PROMPT_FILE = PROJECT / "prompts/brand_classification_v3.md"
PROMPT_VERSION = "v3"
OUT_DIR = PROJECT / "data/brand_classification"
RAW_DIR = OUT_DIR / f"raw_{PROMPT_VERSION}"   # 不同版本的原始回覆分開存，避免誤用舊結果
MODEL = "gemini-3.5-flash-lite"
BATCH_SIZE = 25                      # 一次請求送幾個帳號
SLEEP_SEC = 1                        # 每次請求間隔，避免太快被限流
MAX_TRIES = 3
KEEP_COLS = ["brand_id", "followers", "followees", "posts",
             "profile_name", "profile_text", "category"]
PRICE_IN, PRICE_OUT = 0.30, 2.50     # 每百萬 token 美元（請以官方價格頁為準）


# ===== 輸出格式（API 會強制 Gemini 照這個格式回答）=====
class AccountType(str, enum.Enum):
    brand = "brand"
    ip = "ip"
    government = "government"
    nonprofit = "nonprofit"
    media_or_event = "media_or_event"
    individual_creator = "individual_creator"
    individual_business = "individual_business"
    other = "other"
    unknown = "unknown"


class Category(str, enum.Enum):
    beauty = "Beauty & Personal Care"
    fashion = "Fashion & Luxury"
    food = "Food & Beverage"
    restaurant = "Restaurant & Cafe"
    retail = "Retail & E-commerce"
    electronics = "Consumer Electronics & Tech"
    telecom = "Telecom & Internet Services"
    gaming = "Gaming"
    entertainment = "Entertainment & Media"
    toys = "Toys & Collectibles"
    finance = "Finance & Insurance"
    travel = "Travel & Hospitality"
    automotive = "Automotive & Mobility"
    home = "Home & Living"
    health = "Health & Fitness"
    baby = "Baby & Kids"
    pets = "Pets"
    education = "Education"
    arts = "Arts, Events & Experiences"
    other = "Other"
    ip = "IP & Character Franchise"
    government = "Government"
    nonprofit = "Nonprofit / NGO"
    none = "None"


class EntityMethod(str, enum.Enum):
    standard_name = "standard_name"
    merged_regional_variant = "merged_regional_variant"
    separated_product_line = "separated_product_line"
    official_organization_name = "official_organization_name"
    media_event_name = "media_event_name"
    business_name = "business_name"
    not_applicable = "not_applicable"


class Confidence(str, enum.Enum):
    high = "high"
    medium = "medium"
    low = "low"


class AccountResult(BaseModel):
    brand_id: str
    account_type: AccountType
    is_brand: bool
    brand_category: Category
    brand_entity: str
    brand_entity_method: EntityMethod
    parent_company: str
    confidence: Confidence
    evidence: str


# ===== 讀資料 =====
def load_accounts(limit=None):
    df = pd.read_csv(INPUT_CSV, dtype={"brand_id": str})
    missing_cols = [c for c in KEEP_COLS if c not in df.columns]
    if missing_cols:
        raise SystemExit(f"CSV 缺少欄位：{missing_cols}\n現有欄位：{list(df.columns)}")
    df = df.drop_duplicates("brand_id").reset_index(drop=True)
    # 完全沒抓到資料的帳號不送給 Gemini（送了也只會得到 unknown）
    has_data = (df["profile_name"].notna() | df["profile_text"].notna()
                | df["followers"].notna())
    df["has_data"] = has_data
    if limit:
        df = df.head(limit)
    return df


# ===== 呼叫 Gemini =====
def call_gemini(client, prompt, batch_df):
    csv_text = batch_df[KEEP_COLS].to_csv(index=False)
    resp = client.models.generate_content(
        model=MODEL,
        contents=csv_text,
        config=types.GenerateContentConfig(
            system_instruction=prompt,
            response_mime_type="application/json",
            response_schema=list[AccountResult],
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.MINIMAL),
        ),
    )
    results = json.loads(resp.text)
    u = resp.usage_metadata
    usage = {
        "input_tokens": u.prompt_token_count or 0,
        "output_tokens": u.candidates_token_count or 0,
        "thinking_tokens": u.thoughts_token_count or 0,
    }
    return results, usage


def run_batch(client, prompt, batch_df, out_path):
    input_ids = batch_df["brand_id"].tolist()
    # 已經跑過、輸入相同、而且沒有漏的批次就跳過
    if out_path.exists():
        saved = json.loads(out_path.read_text(encoding="utf-8"))
        if saved["input_ids"] == input_ids and not saved["missing_ids"]:
            return saved

    for attempt in range(1, MAX_TRIES + 1):
        try:
            results, usage = call_gemini(client, prompt, batch_df)
            got = {r["brand_id"] for r in results}
            missing = [i for i in input_ids if i not in got]
            results = [r for r in results if r["brand_id"] in set(input_ids)]
            if not missing or attempt == MAX_TRIES:
                break
            print(f"  漏了 {len(missing)} 個帳號，重試第 {attempt + 1} 次")
        except Exception as e:  # 網路錯誤、限流、格式錯誤等
            print(f"  第 {attempt} 次失敗：{e}")
            if attempt == MAX_TRIES:
                results, usage, missing = [], {}, input_ids
            time.sleep(10 * attempt)

    saved = {"model": MODEL, "prompt_version": PROMPT_VERSION,
             "input_ids": input_ids, "missing_ids": missing,
             "usage": usage, "results": results}
    out_path.write_text(json.dumps(saved, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    time.sleep(SLEEP_SEC)
    return saved

# ===== 決定代表帳號 =====
def add_entity_account(out):
    """同一個 brand_entity 的帳號中，取粉絲數最多的當代表帳號（只在 ig_brand_info 內選）"""
    out = out.copy()
    valid = (out["gemini_status"].eq("ok")
             & out["brand_entity"].notna()
             & out["brand_entity"].ne("None"))
    # 統一大小寫、去掉空白和符號，避免 "SK-II" 和 "SKII" 被當成兩個品牌
    out["brand_entity_key"] = (out["brand_entity"].where(valid)
                               .str.casefold()
                               .str.replace(r"[\W_]+", "", regex=True))
    fol = pd.to_numeric(out["followers"], errors="coerce").fillna(-1)
    rep = (out[valid].assign(_fol=fol[valid])
           .sort_values(["brand_entity_key", "_fol"], ascending=[True, False])
           .drop_duplicates("brand_entity_key")
           .set_index("brand_entity_key")["brand_id"])
    out["brand_entity_account"] = out["brand_entity_key"].map(rep)
    out["entity_n_accounts"] = (out.groupby("brand_entity_key")["brand_id"]
                                .transform("count"))
    return out

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None,
                        help="只跑前 N 個帳號（試跑用）")
    args = parser.parse_args()

    load_dotenv(PROJECT / ".env")
    client = genai.Client()  # 自動讀取環境變數 GEMINI_API_KEY
    prompt = PROMPT_FILE.read_text(encoding="utf-8")
    RAW_DIR.mkdir(parents=True, exist_ok=True)

    df = load_accounts(args.limit)
    todo = df[df["has_data"]].reset_index(drop=True)
    print(f"帳號 {len(df)} 個，有資料要送 Gemini 的 {len(todo)} 個，"
          f"沒資料略過 {len(df) - len(todo)} 個")

    all_results, all_missing = [], []
    tok_in = tok_out = 0
    n_batches = (len(todo) + BATCH_SIZE - 1) // BATCH_SIZE
    for b in range(n_batches):
        batch_df = todo.iloc[b * BATCH_SIZE:(b + 1) * BATCH_SIZE]
        print(f"批次 {b + 1}/{n_batches}")
        saved = run_batch(client, prompt, batch_df,
                          RAW_DIR / f"batch_{b:04d}.json")
        all_results += saved["results"]
        all_missing += saved["missing_ids"]
        tok_in += saved["usage"].get("input_tokens", 0)
        tok_out += (saved["usage"].get("output_tokens", 0)
                    + saved["usage"].get("thinking_tokens", 0))

    # ===== 合併成一張表 =====
    res_df = pd.DataFrame(all_results).drop_duplicates("brand_id")
    out = df.drop(columns="has_data").merge(res_df, on="brand_id", how="left")
    out["gemini_status"] = "ok"
    out.loc[~df["has_data"].values, "gemini_status"] = "no_profile_data"
    out.loc[out["brand_id"].isin(all_missing), "gemini_status"] = "missing"
    out["model"] = MODEL
    out["prompt_version"] = PROMPT_VERSION
    BRAND_TYPES = ["brand", "ip", "government", "nonprofit", "individual_business"]
    out["is_brand"] = out["account_type"].isin(BRAND_TYPES)      # 依類型重新計算，不完全依賴 Gemini 填的 is_brand
    out = add_entity_account(out)

    suffix = f"_limit{args.limit}" if args.limit else ""
    out_csv = OUT_DIR / f"ig_brand_classified_{PROMPT_VERSION}{suffix}.csv"
    out.to_csv(out_csv, index=False, encoding="utf-8-sig")

    cost = tok_in / 1e6 * PRICE_IN + tok_out / 1e6 * PRICE_OUT
    print(f"\n完成，結果存到 {out_csv}")
    print(out["gemini_status"].value_counts().to_string())
    print(f"token：輸入 {tok_in:,}、輸出（含思考）{tok_out:,}，估計約 US${cost:.3f}")


if __name__ == "__main__":
    main()
