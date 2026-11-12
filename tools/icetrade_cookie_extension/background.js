// ICETRADE Courier — по сигналу от бота (GET http://127.0.0.1:9339/need)
// сам запрашивает страницы аукционов icetrade и отдаёт их HTML боту.
// Вся сеть к icetrade — из реального браузера: куки и сессия нативные,
// поэтому WAF пропускает. Права: alarms + host_permissions icetrade/localhost.
const HOST = "http://127.0.0.1:9339";
const ALARM = "icetrade-ticks";
const SEARCH_URL = "https://icetrade.by/search/auctions";
const MAX_PAGES = 5;
const PUSH_INTERVAL_MINUTES = 1;

function fields(page) {
  return {
    search_text: "", search: "Найти",
    "zakup_type[1]": "1", "zakup_type[2]": "1",
    auc_num: "", okrb: "", company_title: "", establishment: "0",
    created_from: "", created_to: "", request_end_from: "", request_end_to: "",
    "t[Trade]": "1", "t[eTrade]": "1", "t[Request]": "1", "t[singleSource]": "1",
    "t[Auction]": "1", "t[Other]": "1", "t[contractingTrades]": "1",
    "t[negotiations]": "1", "t[Limited]": "1", "t[twoStageFirst]": "1",
    "t[twoStageSecond]": "1", "t[Marketing]": "1", "t[MarketingForPrice]": "1",
    "r[1]": "1", "r[2]": "2", "r[7]": "7", "r[3]": "3", "r[4]": "4",
    "r[6]": "6", "r[5]": "5",
    sort: "num:desc", onPage: "20", page: String(page),
  };
}

async function needFlag() {
  try {
    const r = await fetch(HOST + "/need", { method: "GET" });
    if (!r.ok) return false;
    const j = await r.json();
    return !!(j && j.need);
  } catch (_e) {
    return false;
  }
}

async function fetchPageHtml(page) {
  const body = new URLSearchParams(fields(page)).toString();
  const r = await fetch(SEARCH_URL, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" },
    body: body,
  });
  if (!r.ok) throw new Error("status " + r.status);
  return await r.text();
}

async function tick() {
  if (!(await needFlag())) return;
  for (let page = 1; page <= MAX_PAGES; page++) {
    try {
      const html = await fetchPageHtml(page);
      const ok = await sendPage(page, html);
      if (!ok) break;
      // обычная пагинация: если в выдаче меньше 20 — дальше нечего
      if (/не найдено|ничего|0 закупок/.test(html)) break;
    } catch (_e) {
      break;
    }
  }
  try {
    await fetch(HOST + "/need", { method: "DELETE" });
  } catch (_e) {}
}

async function sendPage(page, html) {
  try {
    const r = await fetch(HOST + "/pages", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ page: page, html: html, length: html.length }),
    });
    return r.ok;
  } catch (_e) {
    return false;
  }
}

chrome.runtime.onInstalled.addListener(async () => {
  await chrome.alarms.create(ALARM, { periodInMinutes: PUSH_INTERVAL_MINUTES });
  tick();
});
chrome.runtime.onStartup.addListener(() => tick());
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM) tick();
});