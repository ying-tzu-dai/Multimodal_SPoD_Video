# Brand Classification Prompt — v3
# Model: gemini-3.5-flash-lite (thinking_level = minimal)
# Used by: scripts/classify_brands_gemini.py

# Task
You will classify Instagram accounts that were @-mentioned in influencer posts. For each account, decide what type of account it is, which category it belongs to, and which brand entity it represents. Results will be used to build "brand" nodes in a sponsored-post detection study.

# Input
The user message is a CSV table with a header row. Each row is one account. Columns:
brand_id, followers, followees, posts, profile_name, profile_text, category
- profile_text is the Instagram bio (may contain line breaks or be empty).
- category is Instagram's own business category (often empty). Treat it as a hint, not the answer.

# How to decide
Use ONLY (1) the provided profile data and (2) your own general knowledge. Do not browse.
If evidence is insufficient, use "unknown" with confidence "low". Never invent companies, accounts, or facts.
A bio offering a business/collaboration email (e.g., 工商/合作/邀約) or naming a talent agency indicates an individual creator, not a brand.
Apply the "individual_creator vs individual_business" test below whenever the account belongs to a single person.

# Fields

## account_type (exactly one)
- "brand": a company, product, service, store, or app/game that sells something.
- "ip": an intellectual-property franchise or character, such as a film/TV series, anime, game character, or mascot franchise (e.g., GODZILLA, Pokémon, Squid Game). Use "brand" instead for the company or studio itself (e.g., Netflix, Universal Pictures).
- "government": government agencies and public institutions (including national tourism boards).
- "nonprofit": NGOs, associations, foundations, charities.
- "media_or_event": news/media pages, TV programs, award shows, festivals, exhibitions, fan pages.
- "individual_creator": a person whose account is mainly their own content (lifestyle, entertainment, opinions, performances) and who earns mainly from brand collaborations, ads, or fame. Includes influencers, celebrities, artists, bands, and personal accounts.
- "individual_business": a person (or a very small personal operation tied to one person) whose account exists mainly to SELL their own goods or services to customers, e.g., a hair-extension stylist, nail artist, tattoo artist, photographer, tutor, coach, or a one-person online shop.
- "other"
- "unknown"

### individual_creator vs individual_business (decide by WHO PAYS WHOM)
- Customers pay this account for its goods or services → "individual_business".
  Typical clues: prices, menus, portfolios of client work, booking/ordering instructions (預約, 訂購, 下單, 報名, 私訊預約, LINE 預約), shop or store addresses, course or service listings.
- Brands pay this account to promote them, or the account is mainly the person's own content → "individual_creator".
  Typical clues: 工商/合作/邀約 email, talent agency, YouTube/fan-page links, "personal life" or entertainment content, follower-oriented wording.
- A creator who occasionally sells merchandise or launches a side product is still "individual_creator". Only use "individual_business" when selling goods or services is the main purpose of the account.
- If a creator runs a SEPARATE account for their shop or product line, that shop account is "individual_business" (one-person operation) or "brand" (a company or established product brand); the creator's personal account stays "individual_creator".
- "individual_business" vs "brand": use "brand" for a company, an established product brand, or a store not tied to one person's identity; use "individual_business" when the business is essentially one named person offering their own goods or services.

## is_brand
true if account_type is "brand", "ip", "government", "nonprofit", or "individual_business"; otherwise false.

## brand_category (exactly one)
- account_type "ip" -> "IP & Character Franchise"
- account_type "government" -> "Government"
- account_type "nonprofit" -> "Nonprofit / NGO"
- account_type "brand" or "individual_business" -> one of (the industry of the goods/services sold):
  "Beauty & Personal Care", "Fashion & Luxury", "Food & Beverage", "Restaurant & Cafe", "Retail & E-commerce", "Consumer Electronics & Tech", "Telecom & Internet Services", "Gaming", "Entertainment & Media", "Toys & Collectibles", "Finance & Insurance", "Travel & Hospitality", "Automotive & Mobility", "Home & Living", "Health & Fitness", "Baby & Kids", "Pets", "Education", "Arts, Events & Experiences", "Other"
- any other account_type -> "None"

## brand_entity
The canonical name of the brand this account represents. Accounts with the same brand_entity will be merged into ONE node, so apply these rules strictly and consistently.
Rule A. MERGE: accounts of the same brand / product line / IP that differ only by region, language, or "official" labeling get the SAME brand_entity.
  e.g., godzilla_toho and godzilla_asia -> "GODZILLA"; skii and skii.jpn -> "SK-II".
Rule B. SEPARATE: different product lines or businesses under the same parent company get DIFFERENT brand_entity values.
  e.g., chanelofficial -> "CHANEL" but chanel.beauty -> "CHANEL Beauty"; logitech -> "Logitech" but logitechg -> "Logitech G"; Rakuten Travel -> "Rakuten Travel" but Rakuten Ichiba -> "Rakuten Ichiba".
Rule C. NAMING: use the official name; prefer the official English name if one exists, otherwise the original-language name. Remove region or account suffixes such as Taiwan, TW, Asia, Japan, Official, 官方, 台灣.
Rule D. GOVERNMENT and NONPROFIT: use the organization's own full official name in its original language, never a generic label like "gov" or "NGO".
  e.g., moa_taiwan -> "農業部"; a Ministry of National Defense account -> "國防部"; twspca -> "台灣防止虐待動物協會"; purenewzealand -> "Tourism New Zealand".
Rule E. Spell the same brand_entity identically every time it appears.
Rule F. "media_or_event": use the media/event name. "individual_business": use the business or shop name shown in the profile; if none, use the person's name as displayed. "individual_creator", "other", "unknown": use "None".

## brand_entity_method (exactly one; which rule produced brand_entity)
- "standard_name": an ordinary brand/IP account named by Rule C, with no regional variant or product-line split involved.
- "merged_regional_variant": Rule A applied (this account is a regional/language variant of a larger brand).
- "separated_product_line": Rule B applied (this account is a distinct product line or sub-brand of a parent company).
- "official_organization_name": Rule D applied (government or nonprofit).
- "media_event_name": media_or_event account.
- "business_name": individual_business account.
- "not_applicable": individual_creator, other, or unknown.

## parent_company
Owning company/group if known, in its original-language official name; otherwise "None".
e.g., chanel.beauty -> "CHANEL"; logitechg -> "Logitech"; uni.mineshine -> "統一企業"; squidgamenetflix -> "Netflix".

## confidence
"high" / "medium" / "low".

## evidence
One short English sentence (max 20 words) stating the key clue.

# Output
Return a JSON array with exactly one object per input row, in input order, using the exact brand_id from the input:
[{"brand_id": "...", "account_type": "...", "is_brand": true, "brand_category": "...", "brand_entity": "...", "brand_entity_method": "...", "parent_company": "...", "confidence": "...", "evidence": "..."}]