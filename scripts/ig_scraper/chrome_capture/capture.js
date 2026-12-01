(() => {
  const instagramHosts = new Set(["instagram.com", "www.instagram.com"]);
  const handlePattern = /^\/?([a-z0-9_.]{1,30})\/?$/i;
  const textFields = [
    "full_name", "display_name", "biography", "biography_text",
    "business_category_name", "category_name", "category_label", "category",
  ];
  const countFields = [
    "follower_count", "followers_count", "following_count", "follows_count",
    "all_media_count", "media_count",
  ];
  const countEdges = ["edge_followed_by", "edge_follow", "edge_owner_to_timeline_media"];

  function profileHandle(href) {
    let url;
    try {
      url = new URL(href, location.href);
    } catch {
      return "";
    }
    const match = url.pathname.match(handlePattern);
    if (url.protocol === "https:" && instagramHosts.has(url.hostname) && match) {
      return match[1].toLowerCase();
    }
    return "";
  }

  if (/^\/(accounts|auth_platform|challenge|checkpoint)(\/|$)/i.test(location.pathname)
      || [...document.querySelectorAll('input[type="password"]')].some(input => input.getClientRects().length)) {
    return { error: "Instagram 顯示登入或驗證頁。請在一般瀏覽器完成登入後，再開啟品牌頁。" };
  }
  const brand = profileHandle(location.href);
  if (!brand || brand === "." || brand === "..") {
    return { error: "請開啟單一 Instagram 帳號的個人檔案頁。" };
  }

  const metaFields = [
    ["property", "og:url"], ["property", "og:title"], ["property", "og:description"], ["name", "description"],
  ];
  const meta = metaFields.map(([attribute, key]) => [
    attribute, key, document.querySelector(`meta[${attribute}="${key}"]`)?.content,
  ]);
  const url = meta[0][2] || document.querySelector('link[rel="canonical"]')?.href;
  if (url && profileHandle(url) && profileHandle(url) !== brand) {
    return { error: "頁面仍在切換帳號。請等個人檔案載入後重試。" };
  }

  const profiles = [];
  for (const script of document.querySelectorAll('script[type="application/json"], script[type="application/ld+json"]')) {
    if (!/"(?:username|Person|Organization)"/.test(script.textContent)) continue;
    let pending;
    try {
      pending = [JSON.parse(script.textContent)];
    } catch {
      continue;
    }
    while (pending.length) {
      const node = pending.pop();
      if (!node || typeof node !== "object") continue;
      if (Array.isArray(node)) {
        for (const item of node) pending.push(item);
        continue;
      }
      if (typeof node.username === "string" && node.username.toLowerCase() === brand) {
        const profile = { username: brand };
        for (const key of textFields) {
          if (typeof node[key] === "string" && node[key].trim()) profile[key] = node[key];
        }
        for (const key of countFields) {
          if (Number.isSafeInteger(node[key]) && node[key] >= 0) profile[key] = node[key];
        }
        for (const key of countEdges) {
          const count = node[key]?.count;
          if (Number.isSafeInteger(count) && count >= 0) profile[key] = { count };
        }
        if (Object.keys(profile).length > 1) profiles.push(profile);
      } else if (["Person", "Organization"].includes(node["@type"]) && typeof node.url === "string"
          && profileHandle(node.url) === brand) {
        const profile = { username: brand };
        if (typeof node.name === "string" && node.name.trim()) profile.full_name = node.name;
        if (typeof node.description === "string" && node.description.trim()) profile.biography = node.description;
        if (Object.keys(profile).length > 1) profiles.push(profile);
      }
      for (const value of Object.values(node)) pending.push(value);
    }
  }

  const hasMatchedMetadata = meta.slice(1).some(([, , value]) => (
    value?.toLowerCase().includes(`(@${brand})`)
  ));
  if (!profiles.length && !hasMatchedMetadata) {
    return { error: "找不到這個帳號的個人檔案資料。請確認頁面已載入，而且不是登入或錯誤頁。" };
  }
  const snapshot = document.implementation.createHTMLDocument("Instagram profile snapshot");
  const canonical = snapshot.createElement("link");
  canonical.rel = "canonical";
  canonical.href = `https://www.instagram.com/${brand}/`;
  snapshot.head.append(canonical);
  for (const [attribute, key, value] of meta.slice(1)) {
    if (!value?.toLowerCase().includes(`(@${brand})`)) continue;
    const tag = snapshot.createElement("meta");
    tag.setAttribute(attribute, key);
    tag.content = value;
    snapshot.head.append(tag);
  }
  if (profiles.length) {
    const script = snapshot.createElement("script");
    script.type = "application/json";
    script.textContent = JSON.stringify(profiles).replace(/</g, "\\u003c");
    snapshot.head.append(script);
  }
  return { filename: `${brand}.html`, html: `<!doctype html>\n${snapshot.documentElement.outerHTML}` };
})()
