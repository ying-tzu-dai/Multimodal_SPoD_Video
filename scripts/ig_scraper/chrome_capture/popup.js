const button = document.getElementById("save");
const status = document.getElementById("status");

button.addEventListener("click", async () => {
  button.disabled = true;
  status.textContent = "正在讀取目前頁面…";
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab?.id || !/^https:\/\/(www\.)?instagram\.com\//i.test(tab.url ?? "")) {
      status.textContent = "請先切換到 Instagram 個人檔案頁。";
      return;
    }
    const [execution] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      files: ["capture.js"],
    });
    const snapshot = execution?.result;
    if (!snapshot || snapshot.error) {
      status.textContent = snapshot?.error ?? "目前頁面沒有可讀取的個人檔案。";
      return;
    }
    const download = document.createElement("a");
    const url = URL.createObjectURL(new Blob([snapshot.html], { type: "text/html;charset=utf-8" }));
    download.href = url;
    download.download = snapshot.filename;
    document.body.append(download);
    download.click();
    download.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    status.textContent = `已送出下載，請確認檔名是 ${snapshot.filename}。`;
  } catch {
    status.textContent = "讀取失敗。請確認個人檔案已載入，再從該分頁開啟擴充功能。";
  } finally {
    button.disabled = false;
  }
});
