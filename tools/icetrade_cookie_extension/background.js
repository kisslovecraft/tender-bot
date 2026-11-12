// ICETRADE Cookie Courier — ограничен курьером кук icetrade.by на 127.0.0.1:9339.
// Единственные права: cookies (только домен icetrade.by) и alarms.
const HOST = "http://127.0.0.1:9339";
const ALARM = "icetrade-cookies";
const PUSH_INTERVAL_MINUTES = 1;

async function pushCookies() {
  try {
    const cookies = await chrome.cookies.getAll({ domain: "icetrade.by" });
    if (!cookies || !cookies.length) return;
    const payload = cookies.map((c) => ({
      name: c.name,
      value: c.value,
      domain: c.domain,
      path: c.path,
      secure: c.secure,
      httpOnly: c.httpOnly,
      session: c.session,
      expirationDate: c.expirationDate,
    }));
    await fetch(HOST + "/cookies", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source: "icetrade.by",
        receivedAt: Date.now(),
        cookies: payload,
      }),
    });
  } catch (_err) {
    // localhost слушатель может быть не запущен — молча пропускаем.
  }
}

chrome.runtime.onInstalled.addListener(async () => {
  await chrome.alarms.create(ALARM, { periodInMinutes: PUSH_INTERVAL_MINUTES });
  pushCookies();
});
chrome.runtime.onStartup.addListener(() => pushCookies());
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM) pushCookies();
});